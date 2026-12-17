"""Tolerant RTP reception for SDP sources.

Real-world RTP feeds (satellite MPE/IP data services, broadcast contribution links...) often
don't match their SDP: wrong payload type number (e.g. "14" / MPA declared for AAC), header
extensions, duplicated or bursty packets, or audio framings that ffmpeg's RTP depacketizers
don't know about (raw ADTS in RTP). ffmpeg silently drops every packet whose PT doesn't match
the SDP, so such streams never play.

RtpSdpIngest looks at what is actually on the wire before choosing how to play it:

  * "elementary" mode: the RTP payloads concatenate into a self-framed audio elementary stream
    (AAC ADTS, AAC LATM/LOAS, MPEG audio, or MPEG audio with the RFC 2250 header). We receive
    the packets ourselves, strip RTP header / CSRCs / header extension / padding, drop
    duplicates, reorder by sequence number and pipe the bytes into ffmpeg's stdin.
    The SDP is only used for the address and port.
  * "native" mode: anything else (MPEG4-GENERIC, L16, Opus...) is left to ffmpeg's SDP demuxer.
    If the payload type seen on the wire differs from the SDP, ffmpeg gets a patched copy of
    the SDP with the real PT number.

In elementary mode, each packet's RTP header extension is handed to on_extension(profile, data,
rtp_ts) in sequence order, duplicates removed - used for the UECP (RDS) that some satellite radio
feeds carry there (see uecp.RtpExtUecpExtractor).
"""
import collections
import os
import re
import socket
import struct
import tempfile
import threading
import time

PROBE_SECONDS = 2.5          # max time spent looking at the stream before deciding
PROBE_PACKETS = 24           # stop probing once this many packets have been seen
REORDER_DEPTH = 32           # packets held while waiting for a missing one
REORDER_WAIT = 0.25          # seconds to wait for a missing packet before skipping it
MAX_CONCEAL = 48             # lost packets replaced by a repeat of the last frame (larger gaps: outage)

# ffmpeg demuxer for each elementary format we can feed through stdin
FORMATS = {
    'adts': ('aac', 'AAC (ADTS)'),
    'loas': ('loas', 'AAC (LATM/LOAS)'),
    'mpa': ('mp3', 'MPEG Audio'),
    'mpa_rfc2250': ('mp3', 'MPEG Audio (RFC 2250)'),
}

STATIC_PT_NAMES = {0: 'PCMU', 3: 'GSM', 8: 'PCMA', 9: 'G722', 10: 'L16/2ch', 11: 'L16/1ch',
                   14: 'MPA', 33: 'MP2T'}

ADTS_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
AAC_PROFILES = ['Main', 'LC', 'SSR', 'LTP']


# --- SDP ---

class SdpInfo:
    def __init__(self):
        self.address = None
        self.port = None
        self.pt = None
        self.encoding = ''
        self.source_filter = None   # (dest, source) from a=source-filter: incl
        self.text = ''


def parse_sdp(path):
    """Minimal SDP parsing: first audio m= line, its connection address and rtpmap."""
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        text = f.read()
    info = SdpInfo()
    info.text = text
    session_addr = None
    media_addr = None
    in_audio = False
    rtpmaps = {}
    for raw in text.splitlines():
        line = raw.strip()
        if len(line) < 2 or line[1] != '=':
            continue
        k, v = line[0], line[2:].strip()
        if k == 'm':
            parts = v.split()
            if info.port is None and len(parts) >= 4 and parts[0] == 'audio':
                in_audio = True
                info.port = int(parts[1].split('/')[0])
                try: info.pt = int(parts[3])
                except ValueError: info.pt = None
            else:
                in_audio = False
        elif k == 'c':
            parts = v.split()
            if len(parts) >= 3:
                addr = parts[2].split('/')[0]
                if in_audio: media_addr = addr
                elif info.port is None: session_addr = addr
        elif k == 'a':
            m = re.match(r'rtpmap:(\d+)\s+([^/\s]+)', v)
            if m: rtpmaps[int(m.group(1))] = m.group(2)
            m = re.match(r'source-filter:\s*incl\s+IN\s+IP4\s+(\S+)\s+(\S+)', v)
            if m: info.source_filter = (m.group(1), m.group(2))
    info.address = media_addr or session_addr
    if info.pt is not None:
        info.encoding = rtpmaps.get(info.pt) or STATIC_PT_NAMES.get(info.pt, '')
    if not info.address or not info.port:
        raise ValueError("SDP has no audio connection address/port")
    return info


def patch_sdp_pt(text, old_pt, new_pt):
    """Return SDP text with the audio payload type number changed from old_pt to new_pt."""
    out = []
    for line in text.splitlines():
        if line.startswith('m=audio '):
            parts = line.split()
            parts[3:] = [str(new_pt) if p == str(old_pt) else p for p in parts[3:]]
            line = ' '.join(parts)
        elif re.match(r'a=(rtpmap|fmtp):%d\b' % old_pt, line):
            line = re.sub(r'^a=(rtpmap|fmtp):%d\b' % old_pt, lambda m: 'a=%s:%d' % (m.group(1), new_pt), line)
        out.append(line)
    if old_pt == 14 and not any(l.startswith('a=rtpmap:%d' % new_pt) for l in out):
        # dynamic PTs need an rtpmap; carry over the static meaning of PT 14
        out.insert(next(i for i, l in enumerate(out) if l.startswith('m=audio')) + 1,
                   'a=rtpmap:%d MPA/90000' % new_pt)
    return '\r\n'.join(out) + '\r\n'


# --- RTP ---

def parse_rtp(data):
    """Returns (pt, seq, ts, ssrc, payload, ext_profile, ext_data) or None if not RTP v2."""
    if len(data) < 12 or (data[0] >> 6) != 2:
        return None
    b0, b1, seq, ts, ssrc = struct.unpack_from('>BBHII', data)
    off = 12 + 4 * (b0 & 0x0F)
    ext_profile, ext_data = None, b''
    if b0 & 0x10:
        if len(data) < off + 4:
            return None
        ext_profile, ext_len = struct.unpack_from('>HH', data, off)
        ext_data = data[off + 4: off + 4 + 4 * ext_len]
        off += 4 + 4 * ext_len
    end = len(data)
    if b0 & 0x20:
        end -= data[-1]
    if off > end:
        return None
    return b1 & 0x7F, seq, ts, ssrc, data[off:end], ext_profile, ext_data


# --- Elementary stream framing checks ---

def _adts_frame(buf, i):
    if i + 7 > len(buf) or buf[i] != 0xFF or (buf[i + 1] & 0xF6) != 0xF0:
        return 0
    if ((buf[i + 2] >> 2) & 0x0F) >= len(ADTS_RATES):
        return 0
    n = ((buf[i + 3] & 3) << 11) | (buf[i + 4] << 3) | (buf[i + 5] >> 5)
    return n if n >= 7 else 0


def _loas_frame(buf, i):
    if i + 3 > len(buf) or buf[i] != 0x56 or (buf[i + 1] & 0xE0) != 0xE0:
        return 0
    return 3 + (((buf[i + 1] & 0x1F) << 8) | buf[i + 2])


_MPA_BR = {  # (version_is_mpeg1, layer) -> kbps table (index 1..14)
    (True, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (True, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (True, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (False, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (False, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_MPA_BR[(False, 3)] = _MPA_BR[(False, 2)]
_MPA_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _mpa_frame(buf, i):
    if i + 4 > len(buf) or buf[i] != 0xFF or (buf[i + 1] & 0xE0) != 0xE0:
        return 0
    ver = (buf[i + 1] >> 3) & 3
    layer = 4 - ((buf[i + 1] >> 1) & 3)
    bri = buf[i + 2] >> 4
    sri = (buf[i + 2] >> 2) & 3
    if ver == 1 or layer == 4 or bri in (0, 15) or sri == 3:
        return 0
    mpeg1 = ver == 3
    br = _MPA_BR[(mpeg1, layer)][bri] * 1000
    sr = _MPA_SR[ver][sri]
    pad = (buf[i + 2] >> 1) & 1
    if layer == 1:
        return (12 * br // sr + pad) * 4
    if layer == 3 and not mpeg1:
        return 72 * br // sr + pad
    return 144 * br // sr + pad


def _chains(buf, frame_len, min_frames=4):
    """True if buf (concatenated payloads) is a chain of valid frames from offset 0."""
    i, frames = 0, 0
    while True:
        n = frame_len(buf, i)
        if not n:
            break
        if i + n > len(buf):
            frames += 1   # last frame may be incomplete
            i = len(buf)
            break
        i += n
        frames += 1
    return frames >= min_frames and i >= len(buf) * 0.9


FRAME_LEN = {'adts': _adts_frame, 'loas': _loas_frame, 'mpa': _mpa_frame, 'mpa_rfc2250': _mpa_frame}


def sniff_payloads(payloads):
    """Identify a self-framed elementary stream in consecutive RTP payloads, or None."""
    if not payloads:
        return None
    buf = b''.join(payloads)
    if _chains(buf, _adts_frame):
        return 'adts'
    if _chains(buf, _loas_frame):
        return 'loas'
    if _chains(buf, _mpa_frame):
        return 'mpa'
    # RFC 2250: 16 bits MBZ + 16 bits fragment offset before the MPEG audio data
    if all(len(p) > 4 and p[0] == 0 and p[1] == 0 for p in payloads):
        stripped = b''.join(p[4:] for p in payloads)
        if _chains(stripped, _mpa_frame):
            return 'mpa_rfc2250'
    # Some satellite feeds pad the start of each payload with zero bytes before the frame
    if any(p[:1] == b'\0' for p in payloads):
        stripped = b''.join(strip_leading_zeros(p, _adts_frame) for p in payloads)
        if _chains(stripped, _adts_frame):
            return 'adts'
    return None


def strip_leading_zeros(payload, frame_len):
    """Drop zero padding before a frame header (only if a valid header follows it)."""
    if payload[:1] != b'\0':
        return payload
    s = payload.lstrip(b'\0')
    return s if frame_len(s, 0) else payload


def whole_frames(buf, frame_len):
    """True if buf is exactly one or more complete frames (safe to repeat for loss concealment)."""
    i = 0
    while i < len(buf):
        n = frame_len(buf, i)
        if not n:
            return False
        i += n
    return i == len(buf) and i > 0


def describe_adts(payload):
    if _adts_frame(payload, 0):
        prof = AAC_PROFILES[payload[2] >> 6]
        sr = ADTS_RATES[(payload[2] >> 2) & 0x0F]
        ch = ((payload[2] & 1) << 2) | (payload[3] >> 6)
        return f"AAC-{prof} {sr // 1000 if sr % 1000 == 0 else sr / 1000} kHz {'stereo' if ch == 2 else ('mono' if ch == 1 else f'{ch}ch')}"
    return ''


# --- Ingest ---

class RtpSdpIngest:
    def __init__(self, sdp_path, log=None, on_extension=None):
        self.sdp_path = sdp_path
        self.log = log or (lambda msg, level='INFO': None)
        self.on_extension = on_extension
        self.sdp = parse_sdp(sdp_path)
        self.sock = None
        self.mode = None            # 'elementary' or 'native'
        self.es_format = None       # key of FORMATS in elementary mode
        self.native_sdp = sdp_path  # SDP given to ffmpeg in native mode (maybe patched)
        self.pt = None
        self.ssrc = None
        self.ext_profile = None     # RTP header extension profile seen while probing, if any
        self.summary = ''
        self.codec_label = ''
        self.bytes_in = 0
        self.packets_in = 0
        self.packets_lost = 0
        self.packets_dup = 0
        self.packets_concealed = 0
        self._last_frame = None     # last payload that is whole frames, repeated to conceal losses
        self._probe_packets = []
        self._thread = None
        self._stop = threading.Event()
        self._proc = None

    # -- socket --

    def _open_socket(self):
        addr, port = self.sdp.address, self.sdp.port
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try: s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        except OSError: pass
        is_mcast = False
        try: is_mcast = 224 <= int(addr.split('.')[0]) <= 239
        except ValueError: pass
        # Several feeds often share a port on different groups. Windows filters multicast per socket
        # (and can't bind to a group address); Linux/macOS deliver every joined group to a socket
        # bound to INADDR_ANY, so bind to the group there.
        s.bind((addr if is_mcast and os.name != 'nt' else '', port))
        if is_mcast:
            group = socket.inet_aton(addr)
            if self.sdp.source_filter and hasattr(socket, 'IP_ADD_SOURCE_MEMBERSHIP'):
                src = socket.inet_aton(self.sdp.source_filter[1])
                if os.name == 'nt':   # ip_mreq_source: multiaddr, sourceaddr, interface
                    mreq = group + src + socket.inet_aton('0.0.0.0')
                else:                 # Linux: multiaddr, interface, sourceaddr
                    mreq = group + socket.inet_aton('0.0.0.0') + src
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_SOURCE_MEMBERSHIP, mreq)
            else:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                             struct.pack('4s4s', group, socket.inet_aton('0.0.0.0')))
        s.settimeout(0.5)
        self.sock = s

    # -- probing --

    def probe(self, should_continue=lambda: True):
        """Listen to the stream and choose the playback mode. Returns False if nothing was received."""
        self._open_socket()
        deadline = time.time() + PROBE_SECONDS
        pkts = []
        while time.time() < deadline and len(pkts) < PROBE_PACKETS and should_continue():
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            p = parse_rtp(data)
            if p:
                pkts.append((time.time(), p))
        if not pkts:
            self.close()
            return False

        # Lock onto the dominant payload type / SSRC (ignore stray RTCP-ish or other traffic)
        pt_count = collections.Counter(p[0] for _, p in pkts)
        self.pt = pt_count.most_common(1)[0][0]
        ssrc_count = collections.Counter(p[3] for _, p in pkts if p[0] == self.pt)
        self.ssrc = ssrc_count.most_common(1)[0][0]
        mine = [(t, p) for t, p in pkts if p[0] == self.pt and p[3] == self.ssrc]

        # In sequence order, without duplicates, for framing detection
        by_seq = {}
        base = mine[0][1][1]
        for _, p in mine:
            by_seq.setdefault((p[1] - base + 0x8000) & 0xFFFF, p)
        ordered = [by_seq[k] for k in sorted(by_seq)]
        payloads = [p[4] for p in ordered]
        fmt = sniff_payloads(payloads)

        with_ext = [p for _, p in mine if p[5] is not None]
        self.ext_profile = with_ext[0][5] if with_ext else None
        declared = f"PT {self.sdp.pt}" + (f" ({self.sdp.encoding})" if self.sdp.encoding else '')
        notes = []
        if self.sdp.pt is not None and self.pt != self.sdp.pt:
            notes.append(f"SDP declares {declared} but stream uses PT {self.pt}")
        if with_ext:
            notes.append(f"RTP header extension 0x{self.ext_profile:04X} ({len(with_ext[0][6])} bytes)")

        if fmt:
            self.mode = 'elementary'
            self.es_format = fmt
            detail = describe_adts(strip_leading_zeros(payloads[0], _adts_frame)) if fmt == 'adts' else ''
            self.codec_label = detail or FORMATS[fmt][1]
            self.summary = f"payload is {FORMATS[fmt][1]}" + (f", {detail}" if detail else '') + " - using built-in RTP receiver"
            self._probe_packets = ordered
        else:
            self.mode = 'native'
            self.close()
            if self.sdp.pt is not None and self.pt != self.sdp.pt:
                self.native_sdp = self._write_patched_sdp()
                self.summary = f"unrecognised payload framing - ffmpeg will read a copy of the SDP patched to PT {self.pt}"
            else:
                self.summary = "standard RTP stream - handled by ffmpeg"
        self.log(f"RTP {self.sdp.address}:{self.sdp.port}: " + "; ".join(notes + [self.summary]) + ".",
                 'WARNING' if notes else 'INFO')
        return True

    def _write_patched_sdp(self):
        text = patch_sdp_pt(self.sdp.text, self.sdp.pt, self.pt)
        name = re.sub(r'[^\w.-]', '_', os.path.basename(self.sdp_path))
        path = os.path.join(tempfile.gettempdir(), f"wbs_pt{self.pt}_{name}")
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        return path

    # -- ffmpeg integration --

    def ffmpeg_input_args(self):
        if self.mode == 'elementary':
            demux = FORMATS[self.es_format][0]
            return ['-fflags', 'nobuffer', '-probesize', '32768', '-analyzeduration', '0',
                    '-f', demux, '-i', 'pipe:0']
        return ['-protocol_whitelist', 'file,udp,rtp', '-i', self.native_sdp]

    @property
    def needs_stdin(self):
        return self.mode == 'elementary'

    def start(self, proc):
        """Start feeding proc.stdin (elementary mode only)."""
        if self.mode != 'elementary':
            return
        self._proc = proc
        self._thread = threading.Thread(target=self._feed_loop, daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        if self.sock:
            try: self.sock.close()
            except OSError: pass
            self.sock = None
        if self._proc and self._proc.stdin:
            try: self._proc.stdin.close()
            except Exception: pass

    def _write(self, p):
        """Release one packet (in sequence order): header extension to the callback, audio to ffmpeg."""
        payload, ext_profile, ext_data = p[4], p[5], p[6]
        if ext_data and self.on_extension:
            try: self.on_extension(ext_profile, ext_data, p[2])
            except Exception: pass
        if self.es_format == 'mpa_rfc2250':
            payload = payload[4:]
        elif self.es_format == 'adts':
            payload = strip_leading_zeros(payload, _adts_frame)
        if payload:
            self._proc.stdin.write(payload)
            self.bytes_in += len(payload)
            fl = FRAME_LEN.get(self.es_format)
            self._last_frame = payload if fl and whole_frames(payload, fl) else None

    def _lost(self, n):
        """n packets are missing. A lost packet would otherwise just shorten the audio (the decoder
        never sees it), slowly draining the playout buffer, so keep the timeline by repeating the
        last frame - a simple concealment that's far less audible than a dropout."""
        self.packets_lost += n
        if self._last_frame and 0 < n <= MAX_CONCEAL:
            for _ in range(n):
                self._proc.stdin.write(self._last_frame)
            self.packets_concealed += n

    def _feed_loop(self):
        pending = {}          # seq -> (arrival, parsed packet)
        next_seq = None
        foreign = 0           # consecutive packets from another SSRC (sender restart detection)
        try:
            for p in self._probe_packets:
                gap = 0 if next_seq is None else (p[1] - next_seq) & 0xFFFF
                if gap < 0x8000:
                    if gap: self._lost(gap)
                    self._write(p)
                    next_seq = (p[1] + 1) & 0xFFFF
            self._proc.stdin.flush()
            self._probe_packets = []

            while not self._stop.is_set() and self._proc.poll() is None:
                try:
                    data = self.sock.recv(65536)
                except socket.timeout:
                    data = None
                except OSError:
                    break
                now = time.time()
                if data:
                    p = parse_rtp(data)
                    if p and p[0] == self.pt:
                        pt, seq, ts, ssrc, payload, ext_profile, ext_data = p
                        if ssrc != self.ssrc:
                            foreign += 1
                            if foreign < 8:
                                continue
                            self.ssrc, next_seq, foreign = ssrc, None, 0   # sender restarted
                            pending.clear()
                        else:
                            foreign = 0
                        self.packets_in += 1
                        if next_seq is None:
                            next_seq = seq
                        delta = (seq - next_seq) & 0xFFFF
                        if seq in pending or 0x10000 - 1000 <= delta:
                            self.packets_dup += 1          # duplicate, or too late to use
                            continue
                        if delta > 3000:
                            pending.clear()                # big jump either way: resync
                            next_seq = seq
                        pending[seq] = (now, p)

                # Release everything that is in order
                wrote = False
                while next_seq in pending:
                    self._write(pending.pop(next_seq)[1])
                    next_seq = (next_seq + 1) & 0xFFFF
                    wrote = True
                # Give up on a missing packet if we've waited long enough or hold too many
                if pending:
                    oldest = min(t for t, _ in pending.values())
                    if len(pending) > REORDER_DEPTH or now - oldest > REORDER_WAIT:
                        nxt = min(pending, key=lambda s: (s - next_seq) & 0xFFFF)
                        self._lost((nxt - next_seq) & 0xFFFF)
                        next_seq = nxt
                        while next_seq in pending:
                            self._write(pending.pop(next_seq)[1])
                            next_seq = (next_seq + 1) & 0xFFFF
                        wrote = True
                if wrote:
                    self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            self.close()
