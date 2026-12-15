import os
import sys
import time
import json
import collections
import subprocess
import shutil
import threading
import webbrowser
import queue
import tkinter as tk
import numpy as np
import sounddevice as sd
import gc
import urllib.request 
import re
import socket
import smtplib
import ssl
import base64
import unicodedata
from email.utils import formatdate
from email.mime.text import MIMEText
from werkzeug.utils import secure_filename
from flask import Flask, render_template, request, session, redirect, url_for, send_file, jsonify, Response
from flask_socketio import SocketIO
import logging
from datetime import datetime, timedelta

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False

if getattr(sys, 'frozen', False):
    os.chdir(os.path.dirname(sys.executable))
else:
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

import uecp
import rtp_ingest

# --- 1. CONFIGURATION & LOGGING ---
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(levelname)s - %(message)s', datefmt='%d/%m/%Y - %H:%M')

CONFIG_FILE = 'config.json'
# Internal processing rate. Replaced at runtime by the rate the output device actually
# accepts (see BroadcastEngine.start_audio_stream), so a 96/192 kHz card is not forced to 48 kHz.
SAMPLE_RATE = 48000
CHANNELS = 2  # internal pipeline is always stereo; the output is mapped to the device's channel count
BLOCK_SIZE = 1024 
RTP_JITTER_SEC = 1.0   # playout cushion for sources fed by our own RTP receiver (bursty satellite/MPE feeds)

BACKUP_DIR = 'backup-audio-files'
os.makedirs(BACKUP_DIR, exist_ok=True)

DEFAULT_CONFIG = {
    'server': {'port': 8090, 'user': 'admin', 'password': 'admin', 'instance_name': '', 'op_user': 'operator', 'op_pass': 'operator', 'op_enabled': False, 'op_audio_access': False, 'op_fm_access': False, 'op_allow_restart': False, 'op_backup_access': False, 'hide_bg_on_login': False, 'peak_hold_enabled': False, 'peak_hold_time': 3, 'monitor_cpu_ram': False, 'language': 'en'},
    'audio': {'output_device': None, 'output_gain_db': 0.0, 'output_latency_ms': 1000},
    'sources': [
        {'name': 'Main Source', 'type': 'stream', 'url': 'http://stream.srg-ssr.ch/m/couleur3/mp3_128', 'icecast_url': '', 'icecast_mount': '', 'icecast_user': '', 'icecast_pass': '', 'rtp_uri': '', 'path': '', 'input_device': None, 'repeat': True, 'gain': 0.0, 'meta_enabled': False, 'meta_path': 'metadata-main.txt', 'meta_only_played': False, 'meta_normalize': True, 'meta_uppercase': False, 'meta_rtplus': False, 'meta_rtplus_format': 'artist_title', 'max_latency_ms': 6000, 'memorize_pos': False, 'alert_silent': False, 'alert_unreachable': False, 'tone_wave': 'sine', 'tone_freq': 1000, 'sid': '', 'service_name': '', 'uecp_enabled': False, 'uecp_output': 'tcp', 'uecp_host': '127.0.0.1', 'uecp_port': 8300, 'uecp_serial_port': '', 'uecp_serial_baud': 115200, 'uecp_sync_audio': True},
        {'name': 'Backup Source 1', 'type': 'stream', 'url': '', 'icecast_url': '', 'icecast_mount': '', 'icecast_user': '', 'icecast_pass': '', 'rtp_uri': '', 'path': '', 'repeat': True, 'gain': 0.0, 'meta_enabled': False, 'meta_path': 'metadata-backup1.txt', 'meta_only_played': False, 'meta_normalize': True, 'meta_uppercase': False, 'meta_rtplus': False, 'meta_rtplus_format': 'artist_title', 'max_latency_ms': 6000, 'memorize_pos': False, 'alert_silent': False, 'alert_unreachable': False, 'tone_wave': 'sine', 'tone_freq': 1000, 'sid': '', 'service_name': '', 'uecp_enabled': False, 'uecp_output': 'tcp', 'uecp_host': '127.0.0.1', 'uecp_port': 8300, 'uecp_serial_port': '', 'uecp_serial_baud': 115200, 'uecp_sync_audio': True},
        {'name': 'Backup Source 2', 'type': 'stream', 'url': '', 'icecast_url': '', 'icecast_mount': '', 'icecast_user': '', 'icecast_pass': '', 'rtp_uri': '', 'path': '', 'repeat': True, 'gain': 0.0, 'meta_enabled': False, 'meta_path': 'metadata-backup2.txt', 'meta_only_played': False, 'meta_normalize': True, 'meta_uppercase': False, 'meta_rtplus': False, 'meta_rtplus_format': 'artist_title', 'max_latency_ms': 6000, 'memorize_pos': False, 'alert_silent': False, 'alert_unreachable': False, 'tone_wave': 'sine', 'tone_freq': 1000, 'sid': '', 'service_name': '', 'uecp_enabled': False, 'uecp_output': 'tcp', 'uecp_host': '127.0.0.1', 'uecp_port': 8300, 'uecp_serial_port': '', 'uecp_serial_baud': 115200, 'uecp_sync_audio': True}
    ],
    'settings': {
        'loss_threshold_db': -45.0,
        'loss_timeout_sec': 10.0,
        'recovery_threshold_db': -35.0,
        'recovery_timeout_sec': 5.0,
        'selection_mode': 'auto',
        'unreachable_timeout_sec': 5
    },
    'fm': {
        'tilt': False,
        'tone_enabled': False,
        'tone_wave': 'sine',
        'tone_freq': 1000,
        'tone_gain': -10.0
    },
    'smtp': {
        'enabled': False,
        'host': '',
        'port': 587,
        'user': '',
        'pass': '',
        'from': '',
        'recipients': ['', '', '', ''],
        'spam_delay': 120,
        'trigger_delay': 30,
        'tls': False
    },
    'playlists': {},
    'schedules': {}
}

def load_config():
    if not os.path.exists(CONFIG_FILE):
        save_config(DEFAULT_CONFIG)
        return DEFAULT_CONFIG
    try:
        with open(CONFIG_FILE, 'r') as f:
            cfg = json.load(f)
            if 'instance_name' not in cfg['server']: cfg['server']['instance_name'] = ''
            
            # Operator account & Language
            for key in['op_user', 'op_pass', 'op_enabled', 'op_audio_access', 'op_fm_access', 'op_allow_restart', 'op_backup_access', 'hide_bg_on_login', 'peak_hold_enabled', 'peak_hold_time', 'monitor_cpu_ram', 'language']:
                if key not in cfg['server']:
                    cfg['server'][key] = DEFAULT_CONFIG['server'][key]
                    
            if 'fm' not in cfg: cfg['fm'] = DEFAULT_CONFIG['fm'].copy()
            if 'playlists' not in cfg: cfg['playlists'] = {}
            if 'schedules' not in cfg: cfg['schedules'] = {}
            if 'output_latency_ms' not in cfg['audio']: cfg['audio']['output_latency_ms'] = 1000
            if 'preemph' in cfg['fm']: del cfg['fm']['preemph']
            if 'smtp' not in cfg: cfg['smtp'] = DEFAULT_CONFIG['smtp'].copy()
            
            # SMTP recipients
            if 'recipients' not in cfg['smtp']:
                old_to = cfg['smtp'].get('to', '')
                cfg['smtp']['recipients'] = [old_to, '', '', '']
                if 'to' in cfg['smtp']: del cfg['smtp']['to']
            
            # Defaults for delays and tls
            if 'spam_delay' not in cfg['smtp']: cfg['smtp']['spam_delay'] = 120
            if 'trigger_delay' not in cfg['smtp']: cfg['smtp']['trigger_delay'] = 30
            if 'tls' not in cfg['smtp']: cfg['smtp']['tls'] = False

            for src in cfg['sources']:
                if 'type' not in src: src['type'] = 'stream'
                if src['type'] == 'rtp': src['type'] = 'rtp_mpegts'
                if 'path' not in src or src['path'] is None: src['path'] = ''
                if 'url' not in src or src['url'] is None: src['url'] = ''
                if 'icecast_url' not in src or src['icecast_url'] is None: src['icecast_url'] = ''
                if 'icecast_mount' not in src or src['icecast_mount'] is None: src['icecast_mount'] = ''
                if 'icecast_user' not in src or src['icecast_user'] is None: src['icecast_user'] = ''
                if 'icecast_pass' not in src or src['icecast_pass'] is None: src['icecast_pass'] = ''
                if 'backup_file' not in src: src['backup_file'] = ''
                if 'backup_playlist_name' not in src: src['backup_playlist_name'] = ''
                if 'backup_playlist_shuffle' not in src: src['backup_playlist_shuffle'] = False
                if 'schedule_name' not in src: src['schedule_name'] = ''
                if 'backup_mode' not in src: src['backup_mode'] = 'single'
                if 'rtp_uri' not in src: src['rtp_uri'] = ''
                if 'meta_export_method' not in src: src['meta_export_method'] = 'file'
                if 'meta_tcp_ip' not in src: src['meta_tcp_ip'] = '127.0.0.1'
                if 'meta_tcp_port' not in src: src['meta_tcp_port'] = 4001
                if 'meta_tcp_prefix_mode' not in src: src['meta_tcp_prefix_mode'] = 'pira'
                if 'meta_tcp_custom_prefix' not in src: src['meta_tcp_custom_prefix'] = ''
                if 'repeat' not in src: src['repeat'] = True
                if 'max_latency_ms' not in src: src['max_latency_ms'] = 6000
                if 'memorize_pos' not in src: src['memorize_pos'] = False
                if 'sid' not in src: src['sid'] = src.get('program_id', '')
                if 'service_name' not in src: src['service_name'] = ''
                if 'meta_enabled' not in src: src['meta_enabled'] = False
                if 'meta_path' not in src: src['meta_path'] = ''
                if 'pre_buffer' in src: del src['pre_buffer']
                if 'tone_wave' not in src: src['tone_wave'] = 'sine'
                if 'tone_freq' not in src: src['tone_freq'] = 1000
                if 'input_device' not in src: src['input_device'] = None
                if 'sat_ip' not in src: src['sat_ip'] = ''
                if 'sat_port' not in src: src['sat_port'] = 554
                if 'sat_src' not in src: src['sat_src'] = 1
                if 'sat_freq' not in src: src['sat_freq'] = 11515
                if 'sat_pol' not in src: src['sat_pol'] = 'v'
                if 'sat_msys' not in src: src['sat_msys'] = 'dvbs'
                if 'sat_sr' not in src: src['sat_sr'] = 4000
                if 'pid' not in src: src['pid'] = ''
                if 'meta_normalize' not in src: src['meta_normalize'] = False
                if 'meta_only_played' not in src: src['meta_only_played'] = False
                if 'meta_uppercase' not in src: src['meta_uppercase'] = False
                if 'meta_rtplus' not in src: src['meta_rtplus'] = False
                if 'meta_rtplus_format' not in src: src['meta_rtplus_format'] = 'artist_title'
                if 'meta_rtplus_separator' not in src: src['meta_rtplus_separator'] = ' - '
                if 'meta_max_64' not in src: src['meta_max_64'] = False
                if 'alert_silent' not in src: src['alert_silent'] = False
                if 'alert_unreachable' not in src: src['alert_unreachable'] = False
                
                if 'meta_switch_enabled' not in src: src['meta_switch_enabled'] = False
                if 'meta_switch_trigger' not in src: src['meta_switch_trigger'] = ''
                if 'meta_switch_target' not in src: src['meta_switch_target'] = 0
                if 'meta_switch_return' not in src: src['meta_switch_return'] = ''
                if 'meta_switch_delay' not in src: src['meta_switch_delay'] = 0
                if 'meta_switch_return_delay' not in src: src['meta_switch_return_delay'] = 0
                if 'uecp_enabled' not in src: src['uecp_enabled'] = False
                if 'uecp_output' not in src: src['uecp_output'] = 'tcp'
                if 'uecp_host' not in src: src['uecp_host'] = '127.0.0.1'
                if 'uecp_port' not in src: src['uecp_port'] = 8300
                if 'uecp_serial_port' not in src: src['uecp_serial_port'] = ''
                if 'uecp_serial_baud' not in src: src['uecp_serial_baud'] = 115200
                if 'uecp_sync_audio' not in src: src['uecp_sync_audio'] = True

            for k, v in DEFAULT_CONFIG['settings'].items():
                if k not in cfg['settings']: cfg['settings'][k] = v
            return cfg
    except: return DEFAULT_CONFIG

def save_config(cfg):
    try:
        with open(CONFIG_FILE, 'w') as f:
            json.dump(cfg, f, indent=4)
    except: pass

CONFIG = load_config()

# --- INTERNAL LOGS MANAGEMENT ---
INTERNAL_LOGS = []
LOGIN_ATTEMPTS = {}

def add_internal_log(event, level="INFO"):
    try:
        ip = request.remote_addr if request else "SYSTEM"
    except:
        ip = "SYSTEM"
        
    log_entry = {
        "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
        "ip": ip,
        "event": event,
        "level": level
    }
    INTERNAL_LOGS.append(log_entry)
    # Keep the last 1000 logs
    if len(INTERNAL_LOGS) > 1000:
        INTERNAL_LOGS.pop(0)
        
    current_time = datetime.now().strftime("%d/%m/%Y - %H:%M")
    print(f"[{current_time}] [{level}] {event}")

# --- 2. FLASK INIT & SOCKETIO ---
app = Flask(__name__)
app.config['SECRET_KEY'] = os.urandom(24)
app.config['SESSION_COOKIE_NAME'] = 'wb_streamer_session'
socketio = SocketIO(app, async_mode='threading', cors_allowed_origins='*')

@app.before_request
def check_auth():
    if request.path.startswith('/api/') and not session.get('logged_in'):
        return jsonify({"error": "Unauthorized"}), 401

DIALOG_QUEUE = queue.Queue()
DIALOG_RESULTS = {}

def get_restarting_page(message, redirect_url="'/'"):
    lang = CONFIG['server'].get('language', 'en')
    title = "Redémarrage du système" if lang == 'fr' else "System Restart"
    sub_txt = "Vous allez être automatiquement redirigé vers la page de connexion dans 5 secondes." if lang == 'fr' else "You will be automatically redirected to the login page in 5 seconds."
    
    if lang == 'fr':
        if "The decoder is restarting" in message:
            message = "Redémarrage du décodeur en cours... Veuillez patienter."
        elif "HTTP Port modified" in message:
            message = "Port HTTP modifié. Redémarrage du décodeur... Veuillez patienter."
        elif "Resetting the decoder to factory settings" in message:
            message = "Réinitialisation du décodeur aux paramètres d'usine... Veuillez patienter."
        elif "The configuration file has been imported successfully" in message:
            message = "Fichier de configuration importé avec succès. Redémarrage du décodeur..."

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{title} - WestBroadcast Streamer</title>
        <style>
            body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; text-align: center; padding-top: 100px; background: #eef2f5; color: #333; height: 100vh; margin: 0; }}
            .card {{ background: white; padding: 40px; border-radius: 8px; box-shadow: 0 4px 15px rgba(0,0,0,0.1); display: inline-block; min-width: 400px; }}
            h2 {{ color: #3c8dbc; margin-top: 0; font-weight: bold; font-size: 1.5rem; }}
            .loader {{ border: 4px solid #f3f3f3; border-top: 4px solid #3c8dbc; border-radius: 50%; width: 40px; height: 40px; animation: spin 1s linear infinite; margin: 20px auto; }}
            @keyframes spin {{ 0% {{ transform: rotate(0deg); }} 100% {{ transform: rotate(360deg); }} }}
        </style>
    </head>
    <body>
        <div class="card">
            <div class="loader"></div>
            <h2>{message}</h2>
            <p>{sub_txt}</p>
        </div>
        <script>
            setTimeout(function() {{ window.location.href = {redirect_url}; }}, 5000);
        </script>
    </body>
    </html>
    """

# --- 3. HELPERS ---
def app_dir():
    """Folder of the application (of the executable when frozen)."""
    if getattr(sys, 'frozen', False): return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def find_tool(name):
    """Full path of an external tool such as ffmpeg/ffprobe, or None if it can't be found.
    The copy next to the app wins (ffmpeg.exe on Windows), then the PATH (e.g. /usr/bin/ffmpeg on Linux).
    On Linux the bundled .exe files are ignored: they are Windows binaries."""
    exe = name + '.exe' if sys.platform == 'win32' else name
    local = os.path.join(app_dir(), exe)
    if os.path.isfile(local) and (sys.platform == 'win32' or os.access(local, os.X_OK)):
        return local
    return shutil.which(name)

IS_LINUX = sys.platform.startswith('linux')
UI_FONT = "Segoe UI" if sys.platform == 'win32' else "DejaVu Sans"  # Tk window font (Segoe UI is Windows-only)
# ALSA plugin PCMs that only clutter the device list (prefix match, so surround40/51/71 are all covered).
# 'default', 'pipewire', 'pulse', user-defined PCMs and the real "(hw:N,M)" devices are kept.
ALSA_HIDDEN_PCMS = ('sysdefault', 'front', 'surround', 'iec958', 'dmix', 'dsnoop', 'spdif', 'hdmi',
                    'lavrate', 'samplerate', 'speexrate', 'upmix', 'vdownmix')
# Named ALSA PCMs to fall back to when there is no default output or the chosen one won't open
ALSA_FALLBACK_PCMS = ('pipewire', 'pulse', 'default')
ALSA_MAX_LATENCY = 0.5  # seconds; ALSA can refuse very large period/buffer requests on hw: devices
_HW_SUFFIX_RE = re.compile(r'\s*\((?:plug)?hw:\d+,\d+\)$')

def alsa_pcm_hidden(dev_name):
    """True for ALSA plugin aliases that are hidden from the device list on Linux."""
    if '(hw:' in dev_name: return False
    base = dev_name.split(':')[0].strip().lower()
    return base.startswith(ALSA_HIDDEN_PCMS)

def strip_hw_suffix(label):
    """'[ALSA] USB Audio: - (hw:2,0)' -> '[ALSA] USB Audio: -': USB card numbers can change between boots."""
    return _HW_SUFFIX_RE.sub('', label)

def restart_process():
    """Restart the whole application from a background thread, 1 s later (so the HTTP response goes out first).
    Windows: start a new process and exit, as before.
    Linux/POSIX: free the audio device and ffmpeg children, then exec in place. The process keeps its PID
    and its terminal (the launcher exec's into the app), and a hw: device is closed before the new image opens it."""
    def worker():
        time.sleep(1)
        args = sys.argv[1:]
        if '--is-restart' not in args: args.append('--is-restart')
        if os.name != 'posix':
            subprocess.Popen([sys.executable] + sys.argv[:1] + args)
            os._exit(0)
        try:
            for ch in engine.channels: ch.stop()
        except Exception: pass
        if engine.stream is not None:
            try: engine.stream.stop()
            except Exception: pass
            try: engine.stream.close()
            except Exception: pass
            engine.stream = None
        try:
            sys.stdout.flush(); sys.stderr.flush()
        except Exception: pass
        # Werkzeug makes its listening socket inheritable (for its reloader): it would survive the exec and
        # keep the HTTP port busy, so the new web server can't bind. Close such descriptors on exec.
        try: fds = [int(f) for f in os.listdir('/proc/self/fd')]
        except (OSError, ValueError): fds = range(3, 4096)
        for fd in fds:
            if fd <= 2: continue
            try:
                if os.get_inheritable(fd): os.set_inheritable(fd, False)
            except OSError: pass
        os.environ.pop('WERKZEUG_SERVER_FD', None)
        if getattr(sys, 'frozen', False):
            os.execv(sys.executable, [sys.executable] + args)
        # argv[0] may be relative to the folder the app was started from: the cwd has changed since
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)] + args)
    threading.Thread(target=worker).start()

def get_audio_files_info():
    files = []
    if not os.path.exists(BACKUP_DIR): return files
    for f in os.listdir(BACKUP_DIR):
        p = os.path.abspath(os.path.join(BACKUP_DIR, f))
        if os.path.isfile(p):
            # Listing files names without calling an external tool
            files.append({'name': f})
    return files

def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        IP = s.getsockname()[0]
    except Exception:
        IP = '127.0.0.1'
    finally:
        s.close()
    return IP

def prepare_rtp_uri(uri):
    if not uri:
        return uri
    u = uri.strip()
    if u.lower().startswith('rtp://') and 'localrtcpport=' not in u.lower() and 'local_rtcpport=' not in u.lower():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.bind(('', 0))
                free_port = s.getsockname()[1]
            sep = '&' if '?' in u else '?'
            return f"{u}{sep}localrtcpport={free_port}"
        except Exception:
            pass
    return u

def build_icecast_auth_url(src):
    base = (src.get('icecast_url') or '').strip().rstrip('/')
    mount = (src.get('icecast_mount') or '').strip()
    if not base or not mount:
        return ''
    if not mount.startswith('/'):
        mount = '/' + mount
    return f"{base}{mount}"

def get_icecast_auth_b64(src):
    user = src.get('icecast_user') or ''
    pwd = src.get('icecast_pass') or ''
    if not user and not pwd:
        return ''
    token = f"{user}:{pwd}".encode('utf-8')
    return base64.b64encode(token).decode('ascii')

def normalize_text_content(text):
    if not text: return ""
    # NFD normalization in order to separate the characters with accents
    normalized = unicodedata.normalize('NFD', text)
    # Filtering the non-combinant character (remove the accents) and return the text as is (No forced capital letters)
    return "".join(c for c in normalized if not unicodedata.combining(c))

def extract_stream_title(url):
    try:
        # Forcing an unverified SSL context to ensure the stream can be read on any version of Windows
        ctx = ssl._create_unverified_context()
        req = urllib.request.Request(url, headers={'Icy-MetaData': '1', 'User-Agent': 'VLC/3.0.0'})
        with urllib.request.urlopen(req, timeout=5, context=ctx) as response:
            metaint_header = response.headers.get('icy-metaint')
            if not metaint_header: return None
            metaint = int(metaint_header)
            # Read 5 consecutive blocks to ensure the title isn't missed during a change
            for _ in range(5):
                response.read(metaint)
                length_byte = response.read(1)
                if not length_byte: break
                length = ord(length_byte) * 16
                if length > 0:
                    meta_data = response.read(length)
                meta_str = meta_data.decode('utf-8', errors='ignore').rstrip('\0')
                m = re.search(r"StreamTitle='(.*?)';", meta_str)
                if m and m.group(1).strip(): 
                    return m.group(1).strip()
    except: pass
    return None

def send_smtp_alert(subject, body):
    cfg_smtp = CONFIG['smtp']
    if not cfg_smtp['enabled'] or not cfg_smtp['host']:
        return

    # Filtering the empty recipients fields
    recipients = [r for r in cfg_smtp['recipients'] if r.strip()]
    if not recipients:
        return

    try:
        msg = MIMEText(body)
        instance = CONFIG['server']['instance_name']
        prefix = f"WestBroadcast Streamer - {instance}" if instance else "WestBroadcast Streamer"
        msg['Subject'] = f"[{prefix}] {subject}"
        msg['From'] = cfg_smtp['from']
        msg['To'] = ", ".join(recipients)
        msg['Date'] = formatdate(localtime=True)

        context = ssl.create_default_context()

        if cfg_smtp.get('tls'):
            # Implicit SSL configuration
            server = smtplib.SMTP_SSL(cfg_smtp['host'], cfg_smtp['port'], context=context, timeout=15)
        else:
            # Explicit STARTTLS configuration
            server = smtplib.SMTP(cfg_smtp['host'], cfg_smtp['port'], timeout=15)
            server.ehlo()  # Initial identification
            server.starttls(context=context)  # Securing the line
            server.ehlo()  # New identification after securing

        if cfg_smtp['user'] and cfg_smtp['pass']:
            server.login(cfg_smtp['user'], cfg_smtp['pass'])
            
        server.send_message(msg)
        server.quit()
        
        add_internal_log(f"Email sent: {subject}", "INFO")
    except Exception as e:
        add_internal_log(f"SMTP Error: {str(e)}", "ERROR")

def get_scheduled_target(schedule_name):
    schedule = CONFIG.get('schedules', {}).get(schedule_name, [])
    if not schedule: return None

    now = datetime.now()
    current_day = now.weekday() # 0 = Monday, 6 = Sunday
    current_minute = now.hour * 60 + now.minute
    current_abs_minute = current_day * 1440 + current_minute

    events = []
    for ev in schedule:
        day_str = ev.get('day', '')
        time_str = ev.get('time', '')
        target = ev.get('target', '')
        if not time_str or not target: continue
        
        ev_min = None
        time_clean = time_str.strip().upper()
        for fmt in ('%H:%M', '%H:%M:%S', '%I:%M %p', '%I:%M:%S %p', '%I:%M%p', '%I:%M:%S%p'):
            try:
                t_obj = datetime.strptime(time_clean, fmt)
                ev_min = t_obj.hour * 60 + t_obj.minute
                break
            except ValueError:
                pass

        if ev_min is None: continue

        days = []
        if day_str == 'Everyday': days = list(range(7))
        elif day_str == 'Monday': days = [0]
        elif day_str == 'Tuesday': days = [1]
        elif day_str == 'Wednesday': days = [2]
        elif day_str == 'Thursday': days = [3]
        elif day_str == 'Friday': days = [4]
        elif day_str == 'Saturday': days = [5]
        elif day_str == 'Sunday': days = [6]

        for d in days:
            events.append((d * 1440 + ev_min, target))

    if not events: return None
    events.sort(key=lambda x: x[0])

    best_target = events[-1][1]
    for ev_abs_min, target in reversed(events):
        if ev_abs_min <= current_abs_minute:
            best_target = target
            break

    return best_target

# --- 4. AUDIO CLASSES ---
UECP_CODEC_CACHE = {} # (ffmpeg input, map args) -> codec last seen on it, decides whether to add the UECP tap

_FFMPEG_ERR_WORDS = ('error', 'failed', 'invalid', 'refused', 'not found', 'unable', 'timed out', 'no such',
                     'forbidden', 'unauthorized', 'server returned', 'could not', 'cannot', 'denied')

class SourceChannel:
    def mark_unreachable(self, reason):
        """Set UNREACHABLE and log why (once per outage / distinct reason until the source plays again)."""
        self.status_text = "UNREACHABLE"
        detail = self.last_ffmpeg_error or (self.ffmpeg_tail[-1] if self.ffmpeg_tail else "")
        if detail and detail not in reason:
            reason = f"{reason} | ffmpeg: {detail[:300]}"
        last_reason, _ = self.last_unreachable_log
        if reason != last_reason:
            self.last_unreachable_log = (reason, time.time())
            try: name = CONFIG['sources'][self.index]['name']
            except Exception: name = f"Source {self.index + 1}"
            add_internal_log(f"{name} unreachable: {reason}", "ERROR")
            self._dump_ffmpeg_tail(reason)

    def _dump_ffmpeg_tail(self, reason):
        """Write the ffmpeg command and its last output to ffmpeg-error-source<N>.txt for diagnosis."""
        if not self.last_cmd: return
        try:
            mask = lambda a: re.sub(r'(//[^/:@\s]+:)[^@/\s]+@', r'\1****@', str(a))  # hide URL passwords
            path = f"ffmpeg-error-source{self.index + 1}.txt"
            with open(path, 'w', encoding='utf-8') as f:
                f.write(f"{datetime.now():%d/%m/%Y %H:%M:%S}  {reason}\n\n")
                f.write("COMMAND:\n" + " ".join(mask(a) for a in self.last_cmd) + "\n\n")
                f.write("LAST FFMPEG OUTPUT:\n" + "\n".join(mask(l) for l in list(self.ffmpeg_tail)) + "\n")
        except Exception:
            pass

    def __init__(self, index):
        self.index = index
        self.queue = uecp.FrameCountingQueue(maxsize=10000)
        self.running = False
        self.play_start_time = 0
        self.process = None
        self.thread = None
        self.last_vu = {'l': -90.0, 'r': -90.0}
        self.status_text = "STOPPED"
        self.status_color = "#999"
        self.codec_info = ""
        self.next_phantom_read = 0
        self.last_data_time = 0 
        self.is_reconnecting = False
        self.last_vu = {'l': -60.0, 'r': -60.0}
        self.saved_positions = {}  # Tracks playback positions for local files
        self.stream_title = ""     # Added for single-connection metadata extraction
        self.meta_delay_queue = [] # Delays titles to perfectly match actual audio output
        self.last_ffmpeg_error = ""  # last error-looking line from ffmpeg's stderr
        self.ffmpeg_tail = collections.deque(maxlen=60)  # last stderr lines of the current ffmpeg
        self.last_cmd = []
        self.last_unreachable_log = ("", 0.0)

        # UECP (RDS) passthrough
        self.detected_codec = None          # input codec of the played audio, from ffmpeg's "Stream mapping"
        self.uecp_tap = None                # uecp.UecpTap attached to the current ffmpeg process
        self.uecp_pending = uecp.UecpPending()
        self.uecp_frames = 0
        self.uecp_crc_errors = 0
        self.uecp_error = ""
        self.uecp_failed_inputs = set()     # inputs where ffmpeg rejected the copy output

        # SDP sources: our own RTP receiver (see rtp_ingest.py), for streams ffmpeg can't play from the SDP alone
        self.rtp_ingest = None              # rtp_ingest.RtpSdpIngest feeding the current ffmpeg process
        self.staged_rtp_ingest = None       # probed, waiting for its ffmpeg process to be spawned
        self.rtp_last_summary = {}          # sdp path -> last logged probe result (avoid log spam on reconnects)
        self.rtp_probe_error = ""           # why the last SDP probe failed (for mark_unreachable)
        # Playout jitter buffer (only for sources fed by our RTP receiver; 0 = play audio as it comes)
        self.jitter_target = 0              # frames to have buffered before (re)starting playback
        self.rebuffering = False
        self.depth_avg = 0.0                # slow average of the buffered frames, for clock drift correction
        self.drift_adjust = 0               # -1 / 0 / +1 frame per output block while correcting drift
        self.underruns = 0                  # times the buffer ran dry (counted by the audio callback)
        self.underruns_logged = 0
        self.underrun_log_time = 0

    def _probe_rtp_sdp(self, path):
        """Probe an SDP source and stage the receiver for _spawn(). Returns ffmpeg input args, or None."""
        self._close_rtp_ingest(staged_only=True)
        def log(msg, level='INFO'):
            if self.rtp_last_summary.get(path) != msg:
                self.rtp_last_summary[path] = msg
                add_internal_log(f"{CONFIG['sources'][self.index]['name']}: {msg}", level)
        # UECP in the RTP header extension (satellite feeds): reassembled from every packet so it's
        # ready the moment UECP is switched on; frames only enter the pipeline while it's enabled.
        ext_uecp = uecp.RtpExtUecpExtractor(self._on_uecp_frame)
        def on_extension(profile, data, rtp_ts):
            if not uecp.rtp_ext_may_carry_uecp(profile): return
            src = CONFIG['sources'][self.index]
            if src.get('uecp_enabled') and src['type'] in uecp.SOURCE_TYPES:
                ext_uecp.feed(data)
            else:
                ext_uecp.last_id = None   # resume cleanly when enabled
                ext_uecp.active = False
        self.rtp_probe_error = ""
        try:
            ing = rtp_ingest.RtpSdpIngest(path, log=log, on_extension=on_extension)
        except Exception as e:
            self.rtp_probe_error = f"invalid SDP file {path}: {e}"
            return None
        try:
            ok = ing.probe(should_continue=lambda: self.running)
        except OSError as e:
            ing.close()
            self.rtp_probe_error = f"cannot receive RTP on {ing.sdp.address}:{ing.sdp.port} ({e})"
            return None
        if not ok:
            self.rtp_probe_error = f"no RTP packets received on {ing.sdp.address}:{ing.sdp.port} within {rtp_ingest.PROBE_SECONDS:g}s"
            return None
        self.staged_rtp_ingest = ing
        if ing.codec_label: self.codec_info = ing.codec_label
        if ing.needs_stdin:
            # Satellite/MPE feeds arrive in bursts (gaps of several hundred ms): hold a cushion
            self.jitter_target = int(RTP_JITTER_SEC * SAMPLE_RATE)
            self.rebuffering = True
            self.drift_adjust = 0
        return ing.ffmpeg_input_args()

    def _spawn(self, cmd):
        """Start an ffmpeg process, connected to the staged RTP receiver if there is one."""
        ing, self.staged_rtp_ingest = self.staged_rtp_ingest, None
        stdin = subprocess.PIPE if ing and ing.needs_stdin else subprocess.DEVNULL
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=stdin)
        if ing: ing.start(proc)
        return proc, ing

    def _close_rtp_ingest(self, staged_only=False):
        for attr in (('staged_rtp_ingest',) if staged_only else ('staged_rtp_ingest', 'rtp_ingest')):
            ing = getattr(self, attr)
            setattr(self, attr, None)
            if ing:
                try: ing.close()
                except Exception: pass

    def _on_uecp_frame(self, wire):
        # Called from the tap's reader thread
        if not uecp.crc_ok(wire):
            self.uecp_crc_errors += 1
            return
        self.uecp_frames += 1
        self.uecp_pending.add(self.queue.frames_in, wire)

    def uecp_from_rtp_ext(self):
        """True if this source's UECP comes from the RTP header extension of our own RTP receiver
        (non-standard extension profile, as used by satellite radio feeds) rather than the audio."""
        ing = self.staged_rtp_ingest or self.rtp_ingest
        return bool(ing and ing.needs_stdin and uecp.rtp_ext_may_carry_uecp(ing.ext_profile))

    def _uecp_wanted_codec(self, codec):
        """Codec to tap for this source with the given input codec, or None (sets uecp_error)."""
        src = CONFIG['sources'][self.index]
        if not src.get('uecp_enabled') or src['type'] not in uecp.SOURCE_TYPES or not codec:
            return None
        if self.uecp_from_rtp_ext():
            return None   # taken from the RTP header extension instead (no ffmpeg audio tap needed)
        if codec not in uecp.SUPPORTED_CODECS:
            self.uecp_error = f"Codec is {uecp.codec_label(codec)} (MP2 or AAC required)"
            return None
        if codec != 'mp2':
            _, err = uecp.aac_library()
            if err:
                self.uecp_error = err
                return None
        return codec

    def start(self):
        if self.running: return
        self.running = True
        self.is_reconnecting = False # Reset
        self.playlist_idx = 0 # Position initialization
        
        src = CONFIG['sources'][self.index]
        max_lat_ms = src.get('max_latency_ms', 6000)
        # Allocate enough physical queue size to hold twice the max latency (Safety margin)
        q_size = max(200, int((max_lat_ms / 1000.0) * 2 * (SAMPLE_RATE / BLOCK_SIZE)))
        self.queue = uecp.FrameCountingQueue(maxsize=q_size)
        self.uecp_pending.clear()
        
        # PROBE LOOP
        if (src['type'] == 'stream' or src['type'] == 'rtp') and (src['url'] or src['rtp_uri']):
            threading.Thread(target=self._probe_loop, daemon=True).start()
        elif src['type'] == 'icecast_auth' and build_icecast_auth_url(src):
            threading.Thread(target=self._probe_loop, daemon=True).start()
        elif src['type'] == 'file' and src['path']:
            threading.Thread(target=self._probe_loop, daemon=True).start()
        elif src['type'] == 'backup_dir' and src.get('backup_file'):
            threading.Thread(target=self._probe_loop, daemon=True).start()

        self.thread = threading.Thread(target=self._read_loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.process:
            try: self.process.kill()
            except: pass
            try: self.process.wait(timeout=2)  # reap it, so killed ffmpeg processes don't pile up as zombies on Linux
            except: pass
        self._close_rtp_ingest()
        if self.thread:
            self.thread.join(timeout=0.5)
        with self.queue.mutex: self.queue.queue.clear()
        self.uecp_pending.clear()
        self.detected_codec = None
        self.status_text = "STOPPED"
        self.status_color = "#999"
        self.codec_info = ""
        self.is_reconnecting = False
        self.last_unreachable_log = ("", 0.0)

    def _probe_loop(self):
        while self.running:
            if not self.codec_info and self.status_text == "PLAYING":
                src = CONFIG['sources'][self.index]
                target = ""
                
                # IP Stream / Icecast Auth: Try fast path via HTTP/HTTPS Headers
                if (src['type'] == 'stream' and src['url']) or (src['type'] == 'icecast_auth' and build_icecast_auth_url(src)):
                    target = src['url'] if src['type'] == 'stream' else build_icecast_auth_url(src)
                    try:
                        req_headers = {'Icy-MetaData': '1', 'User-Agent': 'VLC/3.0.0'}
                        if src['type'] == 'icecast_auth':
                            b64 = get_icecast_auth_b64(src)
                            if b64:
                                req_headers['Authorization'] = f'Basic {b64}'
                        req = urllib.request.Request(target, headers=req_headers)
                        ctx = ssl._create_unverified_context()
                        with urllib.request.urlopen(req, timeout=3, context=ctx) as response:
                            headers = response.headers
                            c_type = headers.get('Content-Type', '').split(';')[0].replace('audio/', '').upper()
                            if c_type == 'MPEG':
                                c_type = '' # Check if the codec is MP2 or MP3
                            elif 'MPEG' in c_type: 
                                c_type = 'MP3'
                            br = headers.get('icy-br') or headers.get('ice-bitrate')
                            info_parts = []
                            if c_type and len(c_type) < 12: info_parts.append(c_type)
                            if br: info_parts.append(f"{br} Kbps")
                            if c_type and info_parts: self.codec_info = " - ".join(info_parts)
                    except: pass

                # Fallback to ffprobe (reliable) if fast path failed or missing bitrate
                if not self.codec_info or (src['type'] in ['stream', 'icecast_auth'] and 'Kbps' not in self.codec_info):
                    if src['type'] == 'rtp_mpegts': target = src['rtp_uri']
                    elif src['type'] == 'rtp_sdp': target = src['path']
                    elif src['type'] == 'file': target = src['path']
                    elif src['type'] == 'backup_dir':
                        if src.get('backup_mode', 'single') == 'single' and src.get('backup_file'):
                            target = os.path.join(BACKUP_DIR, src['backup_file'])
                        elif src.get('backup_mode', 'single') == 'playlist' and src.get('backup_playlist_name'):
                            playlist = CONFIG.get('playlists', {}).get(src['backup_playlist_name'], [])
                            p_idx = getattr(self, 'playlist_idx', 0)
                            if p_idx < len(playlist): target = os.path.join(BACKUP_DIR, playlist[p_idx])
                    elif src['type'] == 'scheduler':
                        target = get_scheduled_target(src.get('schedule_name', ''))
                        if target:
                            if target.startswith('url:'): target = target.split(':', 1)[1]
                            elif target.startswith('rtp_mpegts:'): target = target.split(':', 1)[1]
                            elif target.startswith('rtp_sdp:'): target = target.split(':', 1)[1]
                            elif target.startswith('file:'): target = target.split(':', 1)[1]
                            elif target.startswith('satip:'):
                                parts = target.split(':', 1)[1].split('|')
                                if len(parts) >= 7: target = f"rtsp://{parts[0]}:{parts[1]}/?src={parts[2]}&freq={parts[3]}&pol={parts[4]}&msys={parts[5]}&sr={parts[6]}&pids=all"
                            elif target.startswith('backup_file:'):
                                target = os.path.join(BACKUP_DIR, target.split(':', 1)[1])
                            elif target.startswith('playlist:'):
                                playlist = CONFIG.get('playlists', {}).get(target.split(':', 1)[1], [])
                                p_idx = getattr(self, 'playlist_idx', 0)
                                if p_idx < len(playlist): target = os.path.join(BACKUP_DIR, playlist[p_idx])
                                else: target = ""
                            elif target.startswith('device:') or target.startswith('tone:'):
                                target = ""
                    elif src['type'] == 'stream': target = src['url']
                    elif src['type'] == 'icecast_auth': target = build_icecast_auth_url(src)
                    
                    if target:
                        try:
                            ffprobe_path = find_tool('ffprobe')
                            if not ffprobe_path: raise FileNotFoundError("ffprobe not found")

                            header_args = []
                            if src['type'] == 'icecast_auth':
                                b64 = get_icecast_auth_b64(src)
                                if b64:
                                    header_args = ['-headers', f'Authorization: Basic {b64}\r\n']

                            cmd = [ffprobe_path, '-v', 'quiet', '-print_format', 'json', '-show_streams', '-show_format',
                                   '-analyzeduration', '5000000', '-probesize', '5000000', '-user_agent', 'VLC/3.0.0'] + header_args + [target]
                            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                            out, _ = proc.communicate(timeout=10)
                            data = json.loads(out)
                            c_name, b_rate = "", 0
                            for s in data.get('streams', []):
                                if s['codec_type'] == 'audio':
                                    c_name = s.get('codec_name', 'unk').upper()
                                    b_rate = int(s.get('bit_rate', 0))
                                    break
                            if b_rate == 0: b_rate = int(data.get('format', {}).get('bit_rate', 0))
                            if c_name:
                                self.codec_info = f"{c_name} - {b_rate // 1000} Kbps" if b_rate > 0 else c_name
                        except: pass
                
                # Safety: stop re-probing even if everything fails
                if not self.codec_info and self.status_text == "PLAYING":
                    self.codec_info = "IP STREAM" if src['type'] in ['stream', 'icecast_auth'] else "UNKNOWN"
            
            time.sleep(5)   

    def get_status_display(self, is_active, is_silence_detected):
        # 1ST PRIORITY: ffmpeg not installed (nothing can play), then unreachable stream
        if self.status_text == "FFMPEG MISSING":
            return "FFMPEG MISSING", "#8B0000"
        if self.status_text == "UNREACHABLE":
            return "UNREACHABLE", "#8B0000"

        src = CONFIG['sources'][self.index]
        
        is_hls = False
        if src['type'] == 'stream' and src.get('url') and '.m3u8' in src['url'].lower():
            is_hls = True
        elif src['type'] == 'icecast_auth' and '.m3u8' in build_icecast_auth_url(src).lower():
            is_hls = True
        elif src['type'] == 'scheduler':
            sched_t = get_scheduled_target(src.get('schedule_name', ''))
            if sched_t and sched_t.startswith('url:') and '.m3u8' in sched_t.lower():
                is_hls = True
                
        timeout_limit = 15.0 if is_hls else 5.0

        if self.running and (time.time() - self.last_data_time > timeout_limit):
             return "UNREACHABLE", "#8B0000"

        if self.is_reconnecting or self.status_text == "BUFFERING":
            return "BUFFERING...", "#e67e22"

        if src['type'] == 'stream' and not src['url']: return "NOT CONFIGURED", "#999"
        if src['type'] == 'icecast_auth' and not build_icecast_auth_url(src): return "NOT CONFIGURED", "#999"
        if src['type'] in ['rtp_mpegts', 'multiplex'] and not src['rtp_uri']: return "NOT CONFIGURED", "#999"
        if src['type'] == 'rtp_sdp' and not src['path']: return "NOT CONFIGURED", "#999"
        if src['type'] == 'rtp_sdp' and src['path'] and not os.path.exists(src['path']): return "FILE NOT FOUND", "#b00"
        if src['type'] == 'device' and src.get('input_device') is None: return "NOT CONFIGURED", "#999"
        if src['type'] == 'file' and not src['path']: return "NOT CONFIGURED", "#999"
        if src['type'] == 'backup_dir':
            if src.get('backup_mode', 'single') == 'single' and not src.get('backup_file'): return "NOT CONFIGURED", "#999"
            if src.get('backup_mode', 'single') == 'playlist' and not src.get('backup_playlist_name'): return "NOT CONFIGURED", "#999"
        
        if src['type'] == 'file' and src['path'] and not os.path.exists(src['path']): return "FILE NOT FOUND", "#b00"
        if src['type'] == 'scheduler' and not src.get('schedule_name'): return "NOT CONFIGURED", "#999"
        if src['type'] == 'backup_dir':
            if src.get('backup_mode', 'single') == 'single':
                if src.get('backup_file') and not os.path.exists(os.path.join(BACKUP_DIR, src['backup_file'])): return "FILE NOT FOUND", "#b00"
            else:
                p_idx = getattr(self, 'playlist_idx', 0)
                playlist = CONFIG.get('playlists', {}).get(src.get('backup_playlist_name', ''), [])
                if playlist and p_idx < len(playlist) and not os.path.exists(os.path.join(BACKUP_DIR, playlist[p_idx])): return "FILE NOT FOUND", "#b00"

        if self.running and self.status_text == "UNREACHABLE":
             return "UNREACHABLE", "#8B0000"

        # Active management
        if is_active:
            if self.status_text == "BUFFERING": return "BUFFERING...", "#e67e22"
            # Prevent "SILENT" status display if playback has just started
            if is_silence_detected and (time.time() - self.play_start_time > timeout_limit): 
                return "SILENT", "#8B0000"
            if self.status_text == "PLAYING": return "PLAYING", "#006400"
            return "UNREACHABLE", "#8B0000"

        # Inactive management (for backups when they're not being called upon)
        if self.running:
            if self.status_text == "BUFFERING": return "BUFFERING...", "#e67e22"
            if self.status_text == "PLAYING":
                if is_silence_detected: return "SILENT", "#8B0000" # Display SILENT status even if the source is not played
                return "READY TO PLAY", "#666"
        
        if self.status_text == "UNREACHABLE": return "UNREACHABLE", "#8B0000"
        return "READY TO PLAY", "#666"

    def _read_loop(self):
        while self.running:
            self.last_data_time = time.time()
            # Flag reset at every attempt
            self.is_reconnecting = False
            self.jitter_target = 0   # set again by _probe_rtp_sdp() if this attempt uses our RTP receiver
            
            src = CONFIG['sources'][self.index]
            
            sched_target = None
            active_type = src['type']
            if active_type == 'scheduler':
                sched_target = get_scheduled_target(src.get('schedule_name', ''))
                if sched_target and sched_target.startswith('device:'):
                    active_type = 'device'

            # --- FM Processing Filters ---
            af_filters = []
            if CONFIG['fm'].get('tilt'):
                af_filters.append("allpass=f=200:width_type=h:width=100")
                af_filters.append("allpass=f=400:width_type=h:width=100")
            
            filter_arg = []
            if af_filters:
                filter_arg = ['-af', ",".join(af_filters)]

            valid = False
            rw_timeout = '15000000' 

            def stderr_reader(proc, channel):
                # Read until EOF, not just while ffmpeg runs: when it dies at startup, the reason is
                # still sitting in the pipe and must be read after it has exited.
                while proc:
                    try:
                        line = proc.stderr.readline()
                        if not line: break
                        line_str = line.decode('utf-8', errors='ignore')
                        line_lower = line_str.lower()
                        if proc is channel.process and line_str.strip():
                            channel.ffmpeg_tail.append(line_str.rstrip())
                        if proc is channel.process and any(w in line_lower for w in _FFMPEG_ERR_WORDS) \
                                and 'error concealment' not in line_lower and 'err_detect' not in line_lower:
                            channel.last_ffmpeg_error = line_str.strip()[:300]
                        # "Stream #0:0 -> #0:0 (mp2 (native) -> pcm_s16le (native))": codec of the played audio
                        if ' -> #0:0 (' in line_str:
                            m_codec = re.search(r"Stream #\d+:\d+\S* -> #0:0 \((\w+)", line_str)
                            if m_codec and proc is channel.process:
                                channel.detected_codec = m_codec.group(1).lower()
                            continue
                        if "streamtitle" in line_lower or "title" in line_lower:
                            m1 = re.search(r"StreamTitle\s*=\s*['\"]?(.*?)['\"]?(?:;|$)", line_str, re.IGNORECASE)
                            m2 = re.search(r"StreamTitle\s*:\s*(.*)", line_str, re.IGNORECASE)
                            m3 = re.search(r"\btitle\s*:\s*(.*)", line_str, re.IGNORECASE)
                            val = m1.group(1).strip() if m1 else (m2.group(1).strip() if m2 else (m3.group(1).strip() if m3 else None))
                            
                            if val:
                                # Calculate actual audio buffer duration in seconds to delay the text display accordingly
                                buffered_sec = (channel.queue.qsize() * BLOCK_SIZE) / SAMPLE_RATE
                                target_time = time.time() + buffered_sec
                                channel.meta_delay_queue.append((target_time, val))
                    except: pass

            def build_sched_cmd(sched_target):
                c = []
                t_path = sched_target
                val = True
                if sched_target.startswith('url:'):
                    url = sched_target.split(':', 1)[1]
                    if '.m3u8' in url.lower():
                        c = [ffmpeg_path, '-hide_banner', '-loglevel', 'debug', '-nostats', '-re', '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5', '-rw_timeout', rw_timeout, '-user_agent', 'VLC/3.0.0', '-icy', '1', '-i', url] + filter_arg
                    else:
                        c = [ffmpeg_path, '-hide_banner', '-loglevel', 'debug', '-nostats', '-fflags', 'nobuffer', '-flags', 'low_delay', '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5', '-rw_timeout', rw_timeout, '-user_agent', 'VLC/3.0.0', '-icy', '1', '-i', url] + filter_arg
                elif sched_target.startswith('rtp_mpegts:'):
                    c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-fflags', 'nobuffer', '-flags', 'low_delay', '-analyzeduration', '1000000', '-probesize', '1000000', '-timeout', rw_timeout, '-i', prepare_rtp_uri(sched_target.split(':', 1)[1])] + filter_arg
                elif sched_target.startswith('rtp_sdp:'):
                    sdp_path = sched_target.split(':', 1)[1]
                    in_args = self._probe_rtp_sdp(sdp_path) if os.path.exists(sdp_path) else None
                    if in_args: c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error'] + in_args + filter_arg
                    else: val = False
                elif sched_target.startswith('satip:'):
                    parts = sched_target.split(':', 1)[1].split('|')
                    if len(parts) >= 7:
                        uri = f"rtsp://{parts[0]}:{parts[1]}/?src={parts[2]}&freq={parts[3]}&pol={parts[4]}&msys={parts[5]}&sr={parts[6]}&pids=all"
                        c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-fflags', 'nobuffer', '-flags', 'low_delay', '-analyzeduration', '1000000', '-probesize', '1000000', '-timeout', rw_timeout, '-i', uri] + filter_arg
                    else: val = False
                elif sched_target.startswith('tone:'):
                    parts = sched_target.split(':', 1)[1].split('|')
                    freq = parts[0] if len(parts) > 0 else "1000"
                    wave = parts[1] if len(parts) > 1 else "sine"
                    expr = f"sin(2*PI*t*{freq})" if wave == 'sine' else f"if(gt(sin(2*PI*t*{freq}),0),1,-1)"
                    lavfi_str = f"aevalsrc='{expr}|{expr}:s={SAMPLE_RATE}'"
                    c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re', '-f', 'lavfi', '-i', lavfi_str] + filter_arg
                elif sched_target.startswith('backup_file:'):
                    bpath = os.path.join(BACKUP_DIR, sched_target.split(':', 1)[1])
                    if os.path.exists(bpath):
                        start_pos = self.saved_positions.get(bpath, 0.0) if memorize else 0.0
                        ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                        c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', bpath] + filter_arg
                        t_path = bpath
                    else: val = False
                elif sched_target.startswith('playlist:'):
                    playlist = CONFIG.get('playlists', {}).get(sched_target.split(':', 1)[1], [])
                    if playlist:
                        if getattr(self, 'playlist_idx', 0) >= len(playlist): self.playlist_idx = 0
                        bpath = os.path.join(BACKUP_DIR, playlist[getattr(self, 'playlist_idx', 0)])
                        if os.path.exists(bpath):
                            start_pos = self.saved_positions.get(bpath, 0.0) if memorize else 0.0
                            ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                            c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', bpath] + filter_arg
                            t_path = bpath
                        else:
                            val = False
                            self.playlist_idx += 1
                    else: val = False
                elif sched_target.startswith('file:'):
                    fpath = sched_target.split(':', 1)[1]
                    if os.path.exists(fpath):
                        start_pos = self.saved_positions.get(fpath, 0.0) if memorize else 0.0
                        ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                        c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', fpath] + filter_arg
                        t_path = fpath
                    else: val = False
                else:
                    if os.path.exists(sched_target):
                        start_pos = self.saved_positions.get(sched_target, 0.0) if memorize else 0.0
                        ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                        c = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', sched_target] + filter_arg
                    else: val = False
                return c, t_path, val

            cmd = []
            if active_type == 'device':
                dev_id = None
                if src['type'] == 'device': dev_id = src.get('input_device')
                elif sched_target and sched_target.startswith('device:'): dev_id = sched_target.split(':', 1)[1]
                
                if dev_id is not None and dev_id != '':
                    self.status_text = "PLAYING"
                    self.play_start_time = time.time()
                    self.last_data_time = time.time()
                    self.codec_info = "INPUT DEVICE"
                    
                    def in_callback(indata, frames, time_info, status):
                        if not self.running or engine.channels[self.index] is not self: return
                        if indata.shape[1] == 1:
                            indata = np.repeat(indata, CHANNELS, axis=1)  # mono device -> stereo pipeline
                        elif indata.shape[1] > CHANNELS:
                            indata = indata[:, :CHANNELS]
                        if engine.current_source_idx == self.index:
                            # Target Buffer / Catch-up logic for live sources
                            if CONFIG['sources'][self.index]['type'] not in ['file', 'backup_dir', 'tone']:
                                target_ms = CONFIG['sources'][self.index].get('max_latency_ms', 6000)
                                max_items = int((target_ms / 1000.0) * SAMPLE_RATE / BLOCK_SIZE)
                                if max_items < 1: max_items = 1
                                
                                # Clean catch-up: bulk drop old data to avoid chipmunk stuttering
                                if self.queue.qsize() > max_items:
                                    drop_amount = max(1, int(max_items * 0.2))
                                    for _ in range(drop_amount):
                                        try: self.queue.get_nowait()
                                        except queue.Empty: break
                                    
                            if not self.queue.full(): self.queue.put(indata.copy())
                        else:
                            # Calculation of the VU meter data in background
                            gain_in = 10 ** (CONFIG['sources'][self.index]['gain'] / 20.0)
                            pk = np.max(np.abs(indata)) * gain_in
                            db = float(20 * np.log10(pk) if pk > 0.001 else -60.0)
                            engine.vu_data['sources'][self.index]['l'] = db
                            engine.vu_data['sources'][self.index]['r'] = db

                    try:
                        in_info = sd.query_devices(int(dev_id))
                        in_ch = max(1, min(CHANNELS, int(in_info.get('max_input_channels') or CHANNELS)))
                        in_api = sd.query_hostapis(in_info['hostapi'])['name'].upper()
                        in_attempts = [{}]
                        if 'WASAPI' in in_api:
                            try: in_attempts.append({'extra_settings': sd.WasapiSettings(auto_convert=True)})
                            except Exception: pass
                        in_stream, in_err = None, None
                        for extra in in_attempts:
                            try:
                                in_stream = sd.InputStream(device=int(dev_id), samplerate=SAMPLE_RATE, channels=in_ch, dtype='float32',
                                                           callback=in_callback, blocksize=BLOCK_SIZE, **extra)
                                break
                            except Exception as e:
                                in_err = e
                        if in_stream is None: raise in_err
                        with in_stream:
                            self.last_unreachable_log = ("", 0.0)
                            while self.running: 
                                self.last_data_time = time.time()
                                time.sleep(0.1)
                    except Exception as e:
                        self.mark_unreachable(f"Input device error: {e}")
                    
                    self.is_reconnecting = True
                    time.sleep(5)
                    continue
                else:
                    self.status_text = "NO CONFIG"
                    time.sleep(1)
                    continue

            # None if ffmpeg is missing: checked once the source is known to be configured (below)
            ffmpeg_path = find_tool('ffmpeg')

            target_path = None
            start_pos = 0.0
            
            # Check if user wants to resume playback
            memorize = src.get('memorize_pos', False)

            if active_type == 'scheduler':
                if sched_target:
                    cmd, target_path, valid = build_sched_cmd(sched_target)
                    if not valid: self.status_text = "FILE ERROR"
                    self.current_sched_target = sched_target
                else:
                    self.status_text = "NO CONFIG"
            elif src['type'] == 'file':
                if src['path'] and os.path.exists(src['path']):
                    valid = True
                    target_path = src['path']
                    start_pos = self.saved_positions.get(target_path, 0.0) if memorize else 0.0
                    ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                    cmd =[ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', src['path']] + filter_arg
                else:
                    self.status_text = "FILE ERROR"
            elif src['type'] == 'backup_dir':
                if src.get('backup_mode', 'single') == 'single':
                    bpath = os.path.join(BACKUP_DIR, src.get('backup_file', ''))
                    if src.get('backup_file') and os.path.exists(bpath):
                        valid = True
                        target_path = bpath
                        start_pos = self.saved_positions.get(target_path, 0.0) if memorize else 0.0
                        ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                        cmd =[ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', bpath] + filter_arg
                    else:
                        self.status_text = "FILE ERROR"
                else:
                    playlist = CONFIG.get('playlists', {}).get(src.get('backup_playlist_name', ''), [])
                    if playlist:
                        if src.get('backup_playlist_shuffle') and len(playlist) > 0:
                            self.playlist_idx = int(np.random.randint(0, len(playlist)))
                        elif getattr(self, 'playlist_idx', 0) >= len(playlist):
                            self.playlist_idx = 0
                        p_idx = self.playlist_idx
                        bpath = os.path.join(BACKUP_DIR, playlist[p_idx])
                        if os.path.exists(bpath):
                            valid = True
                            target_path = bpath
                            start_pos = self.saved_positions.get(target_path, 0.0) if memorize else 0.0
                            ss_arg = ['-ss', str(start_pos)] if start_pos > 0 else []
                            cmd =[ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re'] + ss_arg + ['-i', bpath] + filter_arg
                        else:
                            self.status_text = "FILE ERROR"
                            self.playlist_idx += 1
                    else:
                        self.status_text = "FILE ERROR"
            elif src['type'] in ['rtp_mpegts', 'multiplex']:
                if src['rtp_uri']:
                    valid = True
                    rtp_target = prepare_rtp_uri(src['rtp_uri']) if src['type'] == 'rtp_mpegts' else src['rtp_uri']
                    # 'info' (not 'error') so the "Stream mapping" line reports the codec for UECP
                    cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'info', '-nostats', '-fflags', 'nobuffer', '-flags', 'low_delay', '-analyzeduration', '1000000', '-probesize', '1000000', '-timeout', rw_timeout, '-i', rtp_target] + filter_arg
                else:
                    self.status_text = "NO CONFIG"
            elif src['type'] == 'rtp_sdp':
                if src['path'] and os.path.exists(src['path']):
                    # Look at the actual packets first: real feeds often don't match their SDP
                    # (wrong payload type, header extensions, raw ADTS...), see rtp_ingest.py
                    self.status_text = "BUFFERING"
                    in_args = self._probe_rtp_sdp(src['path'])
                    if in_args:
                        valid = True
                        cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'info', '-nostats'] + in_args + filter_arg
                    elif self.running:
                        # No ffmpeg ran for this attempt: don't attach the previous run's ffmpeg output
                        self.last_ffmpeg_error, self.last_cmd = "", []
                        self.ffmpeg_tail.clear()
                        self.mark_unreachable(self.rtp_probe_error or "RTP probe failed")
                else:
                    self.status_text = "FILE ERROR"
            elif src['type'] == 'tone':
                valid = True
                freq = src.get('tone_freq', 1000)
                wave = src.get('tone_wave', 'sine')
                expr = ""
                if wave == 'sine': expr = f"sin(2*PI*t*{freq})"
                else: expr = f"if(gt(sin(2*PI*t*{freq}),0),1,-1)"
                lavfi_str = f"aevalsrc='{expr}|{expr}:s={SAMPLE_RATE}'"
                cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'error', '-re', '-f', 'lavfi', '-i', lavfi_str] + filter_arg
            elif src['type'] == 'icecast_auth':
                target_url = build_icecast_auth_url(src)
                if target_url:
                    valid = True
                    b64 = get_icecast_auth_b64(src)
                    header_args = ['-headers', f'Authorization: Basic {b64}\r\n'] if b64 else []
                    if '.m3u8' in target_url.lower():
                        cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'debug', '-nostats',
                               '-re',
                               '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5',
                               '-rw_timeout', rw_timeout,
                               '-user_agent', 'VLC/3.0.0', '-icy', '1'] + header_args + ['-i', target_url] + filter_arg
                    else:
                        cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'debug', '-nostats',
                               '-fflags', 'nobuffer', '-flags', 'low_delay',
                               '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5',
                               '-rw_timeout', rw_timeout,
                               '-user_agent', 'VLC/3.0.0', '-icy', '1'] + header_args + ['-i', target_url] + filter_arg
                else:
                    self.status_text = "NO CONFIG"
            else: # stream
                if src['url']:
                    valid = True
                    if '.m3u8' in src['url'].lower():
                        cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'debug', '-nostats',
                               '-re',
                               '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5',
                               '-rw_timeout', rw_timeout,
                               '-user_agent', 'VLC/3.0.0', '-icy', '1',
                               '-i', src['url']] + filter_arg
                    else:
                        cmd = [ffmpeg_path, '-hide_banner', '-loglevel', 'debug', '-nostats',
                               '-fflags', 'nobuffer', '-flags', 'low_delay',
                               '-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5',
                               '-rw_timeout', rw_timeout,
                               '-user_agent', 'VLC/3.0.0', '-icy', '1',
                               '-i', src['url']] + filter_arg
                else:
                    self.status_text = "NO CONFIG"

            if not valid:
                time.sleep(1)
                continue

            if ffmpeg_path is None:
                # Report it once, instead of an UNREACHABLE loop that hides the real cause
                self._close_rtp_ingest(staged_only=True)
                if self.status_text != "FFMPEG MISSING":
                    add_internal_log(f"{src['name']}: ffmpeg not found (looked next to the app and on the PATH). "
                                     f"Install ffmpeg (e.g. 'sudo apt install ffmpeg') and restart.", "ERROR")
                self.status_text = "FFMPEG MISSING"
                time.sleep(5)
                continue

            map_arg = []
            if src['type'] in ['rtp_mpegts', 'multiplex']:
                if src.get('pid'): map_arg = ['-map', f"0:i:{src['pid']}"]
                elif src.get('sid'): map_arg = ['-map', f"0:p:{src['sid']}:a:0"]
            elif src['type'] == 'scheduler' and sched_target and sched_target.startswith('satip:'):
                parts = sched_target.split(':', 1)[1].split('|')
                if len(parts) >= 9:
                    if parts[8]: map_arg = ['-map', f"0:i:{parts[8]}"]
                    elif parts[7]: map_arg = ['-map', f"0:p:{parts[7]}:a:0"]

            # UECP: add a passthrough copy of the compressed audio for the tap once this input's codec
            # is known (from a previous run's "Stream mapping" line) to be one that can carry UECP.
            uecp_input = (src['rtp_uri'] if src['type'] == 'rtp_mpegts' else cmd[cmd.index('-i') + 1], tuple(map_arg))
            if self.staged_rtp_ingest and self.staged_rtp_ingest.needs_stdin:
                uecp_input = (self.staged_rtp_ingest.sdp_path, ('rtp-es',))  # input is 'pipe:0': key by SDP instead
            uecp_allowed = src['type'] in uecp.SOURCE_TYPES and uecp_input not in self.uecp_failed_inputs
            self.uecp_error = ""
            self.detected_codec = None
            tap_codec = self._uecp_wanted_codec(UECP_CODEC_CACHE.get(uecp_input)) if uecp_allowed else None
            tap = None
            if tap_codec:
                try:
                    tap = uecp.UecpTap(tap_codec, self._on_uecp_frame)
                    if not map_arg: map_arg = ['-map', '0:a:0'] # both outputs must use the same stream
                except Exception as e:
                    self.uecp_error = f"UECP tap failed: {e}"
            self.uecp_tap = tap
            uecp_checked = False
            restart_for_uecp = False
            got_audio = False
            exited_by_itself = False

            cmd.extend(map_arg + ['-f', 's16le', '-ac', str(CHANNELS), '-ar', str(SAMPLE_RATE), '-acodec', 'pcm_s16le', 'pipe:1'])
            if tap: cmd.extend(tap.output_args(map_arg[1]))
            self.status_text = "BUFFERING"

            try:
                self.last_ffmpeg_error = ""
                self.ffmpeg_tail.clear()
                self.last_cmd = list(cmd)
                self.process, self.rtp_ingest = self._spawn(cmd)
                err_thread = threading.Thread(target=stderr_reader, args=(self.process, self), daemon=True)
                err_thread.start()
                
                time.sleep(0.5)
                if self.process.poll() is not None:
                    err_thread.join(1.0)  # let stderr_reader read the reason
                    raise Exception(f"ffmpeg exited immediately (code {self.process.returncode})")
                
                self.last_data_time = time.time()

                while self.running:
                    raw = self.process.stdout.read(BLOCK_SIZE * 2 * CHANNELS)
                    if not raw:
                        if self.process.poll() is not None: break
                        time.sleep(0.01)
                        continue
                    
                    if self.status_text == "BUFFERING":
                        self.status_text = "PLAYING"
                        self.play_start_time = time.time()
                        self.last_unreachable_log = ("", 0.0)

                    self.last_data_time = time.time()
                    got_audio = True

                    if self.underruns != self.underruns_logged and time.time() - self.underrun_log_time > 60:
                        n = self.underruns - self.underruns_logged
                        self.underruns_logged, self.underrun_log_time = self.underruns, time.time()
                        ing = self.rtp_ingest
                        lost = f" ({ing.packets_lost} RTP packets lost so far, {ing.packets_concealed} concealed)" if ing else ""
                        add_internal_log(f"{CONFIG['sources'][self.index]['name']}: audio buffer ran dry {n} time(s), re-buffering {RTP_JITTER_SEC:g}s{lost}.", "WARNING")

                    # First time the codec is known: remember it, and relaunch ffmpeg if the UECP tap
                    # should be added or removed (normally only on the very first connection to an input)
                    if uecp_allowed and not uecp_checked and self.detected_codec:
                        uecp_checked = True
                        UECP_CODEC_CACHE[uecp_input] = self.detected_codec
                        if self._uecp_wanted_codec(self.detected_codec) != tap_codec:
                            restart_for_uecp = True
                            break

                    if active_type == 'scheduler':
                        if time.time() - getattr(self, 'last_schedule_check', 0) > 1.0:
                            self.last_schedule_check = time.time()
                            new_target = get_scheduled_target(src.get('schedule_name', ''))
                            if new_target and new_target != getattr(self, 'current_sched_target', ''):
                                n_cmd, n_tpath, n_valid = build_sched_cmd(new_target)
                                if n_valid:
                                    n_map = []
                                    if new_target.startswith('satip:'):
                                        parts = new_target.split(':', 1)[1].split('|')
                                        if len(parts) >= 9:
                                            if parts[8]: n_map = ['-map', f"0:i:{parts[8]}"]
                                            elif parts[7]: n_map = ['-map', f"0:p:{parts[7]}:a:0"]
                                    n_cmd.extend(n_map + ['-f', 's16le', '-ac', str(CHANNELS), '-ar', str(SAMPLE_RATE), '-acodec', 'pcm_s16le', 'pipe:1'])
                                    if self.process:
                                        try: self.process.kill()
                                        except: pass
                                    # Release the old RTP receiver before the new one is used (same port possible)
                                    old_ing, self.rtp_ingest = self.rtp_ingest, None
                                    if old_ing: old_ing.close()
                                    n_proc, self.rtp_ingest = self._spawn(n_cmd)
                                    threading.Thread(target=stderr_reader, args=(n_proc, self), daemon=True).start()
                                    self.process = n_proc
                                    target_path = n_tpath
                                    self.current_sched_target = new_target
                                    self.last_data_time = time.time()
                                    continue
                                else:
                                    break
                    
                    if target_path:
                        frames_read = len(raw) / (2 * CHANNELS)
                        start_pos += (frames_read / SAMPLE_RATE)
                        self.saved_positions[target_path] = start_pos
                    
                    frame_bytes = 2 * CHANNELS
                    if len(raw) % frame_bytes: raw = raw[:len(raw) - (len(raw) % frame_bytes)]  # drop a trailing partial frame
                    if not raw: continue
                    int16_data = np.frombuffer(raw, dtype=np.int16).reshape(-1, CHANNELS)
                    float_data = int16_data.astype(np.float32) / 32768.0
                    
                    # Live sources (no '-re' flag): apply catch-up logic
                    if '-re' not in cmd:
                        target_ms = src.get('max_latency_ms', 6000)
                        max_items = int((target_ms / 1000.0) * SAMPLE_RATE / BLOCK_SIZE)
                        if max_items < 1: max_items = 1
                        
                        if self.queue.qsize() > max_items:
                            drop_amount = max(1, int(max_items * 0.2))
                            for _ in range(drop_amount):
                                try: self.queue.get_nowait()
                                except queue.Empty: break

                        if not self.queue.full():
                            self.queue.put(float_data)
                        else:
                            time.sleep(0.005)
                    else:
                        # Files / Tones (with '-re' flag): Blocking put to prevent frame drops and stuttering
                        while self.queue.full() and self.running:
                            time.sleep(0.005)
                        if self.running:
                            self.queue.put(float_data)

            except Exception as e:
                self.mark_unreachable(str(e))
            finally:
                is_normal_eof = False
                if self.process:
                    exited_by_itself = self.process.poll() is not None
                    if self.process.poll() == 0: is_normal_eof = True
                    try: self.process.kill()
                    except: pass
                self._close_rtp_ingest()
                if tap:
                    # ffmpeg opened the copy output but exited before producing audio: it can't copy
                    # this input, so don't try again for it (until the engine restarts)
                    if tap.connected and exited_by_itself and not got_audio:
                        self.uecp_failed_inputs.add(uecp_input)
                        add_internal_log(f"UECP: ffmpeg could not copy the audio of {CONFIG['sources'][self.index]['name']}, UECP disabled for this input.", "ERROR")
                    self.uecp_tap = None
                    tap.close()

            if restart_for_uecp and self.running:
                continue

            if self.running and valid and is_normal_eof and src['type'] in ['file', 'backup_dir', 'scheduler']:
                if target_path:
                    self.saved_positions[target_path] = 0.0
                    
                if src['type'] == 'backup_dir' and src.get('backup_mode', 'single') == 'playlist':
                    self.playlist_idx = getattr(self, 'playlist_idx', 0) + 1
                elif src['type'] == 'scheduler':
                    sched_t = get_scheduled_target(src.get('schedule_name', ''))
                    if sched_t and sched_t.startswith('playlist:'):
                        self.playlist_idx = getattr(self, 'playlist_idx', 0) + 1
                    
                time.sleep(0.1)
                continue
                
            if self.status_text != "UNREACHABLE" or not self.last_unreachable_log[0]:
                code = self.process.returncode if self.process else None
                self.mark_unreachable(f"ffmpeg stopped (exit code {code})" if not got_audio else f"stream ended (exit code {code})")
            self.status_text = "UNREACHABLE"
            self.is_reconnecting = True
            
            for _ in range(100):
                if not self.running: break
                time.sleep(0.1)

class BroadcastEngine:
    def __init__(self):
        self.start_time = time.time()
        self.running = True
        self.run_id = time.time()
        self.stream = None
        
        # Restore forced source if manual mode is enabled
        mode = CONFIG['settings'].get('selection_mode', 'auto')
        if mode != 'auto':
            try: self.current_source_idx = int(mode)
            except: self.current_source_idx = 0
        else:
            self.current_source_idx = 0
            
        self.tone_phase = 0
        
        self.vu_data = {
            'out_l': -60.0, 'out_r': -60.0,
            'sources': [{'l': -60.0, 'r': -60.0} for _ in range(3)]
        }
        
        self.current_metadata_title = ""
        self.silence_start = 0
        self.is_silence = False
        self.manual_log_triggered = False
        self.auto_no_backup_logged = False
        self.recovery_timers = {0: 0, 1: 0, 2: 0}
        self.is_recovering = {0: False, 1: False, 2: False}
        
        # Flags for Metadata-Based Switching override
        self.metadata_override_active = False
        
        # SMTP alerts tracking
        self.last_notified_status = [None, None, None]
        # SMTP timers
        self.smtp_last_sent = [0, 0, 0] # Timestamp for the most recent sending
        self.smtp_trigger_start = [0, 0, 0] # Delay start for the trigger
        self.smtp_recovery_start = [0, 0, 0] # Delay before sending a recovery notification email
        self.smtp_active_error_type = [None, None, None] # Current error tracking
        self.smtp_alert_sent_for_current_fault = [False, False, False]
        
        self.channels = [SourceChannel(i) for i in range(3)]
        self.analysis_active = False
        self.uecp_router = uecp.UecpRouter(add_internal_log) # kept across engine restarts
        self.out_channels = CHANNELS

        # Open the output first: it decides SAMPLE_RATE, which the sources resample to.
        self.start_audio_stream()

        self.t_monitor = threading.Thread(target=self._monitor_loop, args=(self.run_id,), daemon=True)
        self.t_monitor.start()

        self.t_meta = threading.Thread(target=self._meta_loop, args=(self.run_id,), daemon=True)
        self.t_meta.start()

        self.t_uecp = threading.Thread(target=self._uecp_loop, args=(self.run_id,), daemon=True)
        self.t_uecp.start()

        if '--is-restart' in sys.argv:
            add_internal_log("Audio engine restarted.", "SYSTEM")
        else:
            add_internal_log("Audio engine started.", "SYSTEM")

    def get_uptime_string(self):
        delta = timedelta(seconds=int(time.time() - self.start_time))
        days = delta.days
        hours, remainder = divmod(delta.seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{days}d {hours:02}:{minutes:02}:{seconds:02}"

    def get_source_status(self, idx):
        is_active = (idx == self.current_source_idx)
        ch = self.channels[idx]

        # If the process is technically down, we don't count the downtime
        if ch.status_text == "UNREACHABLE":
            return ch.get_status_display(is_active, False)

        # Silence calculation only if the source is technically active
        vu_l = self.vu_data['sources'][idx]['l']
        vu_r = self.vu_data['sources'][idx]['r']
        threshold = CONFIG['settings']['loss_threshold_db']
        is_silent_now = (max(vu_l, vu_r) < threshold)
        
        return ch.get_status_display(is_active, is_silent_now)

    def get_codecs(self):
        return [ch.codec_info for ch in self.channels]

    def _alsa_fallback_outputs(self):
        """Device ids of the named ALSA PCMs in ALSA_FALLBACK_PCMS that exist, in that order."""
        found = {}
        try:
            host_apis = sd.query_hostapis()
            for i, d in enumerate(sd.query_devices()):
                if d['max_output_channels'] < 1: continue
                if 'ALSA' not in host_apis[d['hostapi']]['name'].upper(): continue
                if d['name'] in ALSA_FALLBACK_PCMS and d['name'] not in found:
                    found[d['name']] = i
        except Exception:
            pass
        return [(found[n], n) for n in ALSA_FALLBACK_PCMS if n in found]

    def _default_output_device(self):
        """The system default output. On Linux PortAudio often has none (-1): use a named ALSA PCM then."""
        try: dev = sd.default.device[1]
        except Exception: dev = -1
        if IS_LINUX and (dev is None or int(dev) < 0):
            for dev_id, name in self._alsa_fallback_outputs():
                add_internal_log(f"No default output device: using [ALSA] {name}.", "SYSTEM")
                return dev_id
        return dev

    def _find_output_device(self, label):
        """Device id for a saved '[HostAPI] name' label, or None. If there is no exact match, retry without
        the '(hw:N,M)' suffix, so a USB card that came back with another card number is still found."""
        query = sd.query_devices()
        host_apis = sd.query_hostapis()
        # Inputs and outputs often share a name (e.g. "Line 1/2"): only match outputs
        outputs = [(i, f"[{host_apis[d['hostapi']]['name']}] {d['name']}") for i, d in enumerate(query) if d['max_output_channels'] >= 1]
        for i, name in outputs:
            if name == label: return i
        stripped = strip_hw_suffix(label)
        if stripped != label:
            for i, name in outputs:
                if strip_hw_suffix(name) == stripped:
                    add_internal_log(f"Output device '{label}' not found, using '{name}' (same card, new ALSA number).", "WARNING")
                    return i
        return None

    def start_audio_stream(self):
        try:
            device = CONFIG['audio']['output_device']
            if device is not None:
                try:
                    if isinstance(device, int) or (isinstance(device, str) and device.isdigit()):
                        device = int(device)
                    else:
                        target_id = self._find_output_device(device)
                        if target_id is None:
                            add_internal_log(f"Output device '{device}' not found, using system default output.", "WARNING")
                        device = target_id if target_id is not None else self._default_output_device()
                except:
                    device = self._default_output_device()
            else:
                device = self._default_output_device()

            try:
                self._open_output_stream(device)
            except Exception as e:
                # Linux: if the chosen/default device won't open (e.g. a hw: card held by PipeWire),
                # fall back to the sound server's ALSA PCMs rather than staying silent
                fallbacks = [(i, n) for i, n in self._alsa_fallback_outputs() if i != device] if IS_LINUX else []
                if not fallbacks: raise
                add_internal_log(f"Audio Output Error: {str(e)}", "ERROR")
                logging.error(f"Audio Output Error: {e}")
                for dev_id, name in fallbacks:
                    try:
                        self._open_output_stream(dev_id)
                        add_internal_log(f"Falling back to output [ALSA] {name}.", "WARNING")
                        return
                    except Exception as e2:
                        e = e2
                raise e

        except Exception as e:
            add_internal_log(f"Audio Output Error: {str(e)}", "ERROR")
            logging.error(f"Audio Output Error: {e}")

    def _output_format_candidates(self, dev_info, host_api=''):
        """(samplerate, channels) pairs to try, best first. WASAPI shared mode and WDM-KS only
        accept the device's own format, so the device's native rate/channel count come first."""
        native_rate = int(round(dev_info.get('default_samplerate') or 48000))
        max_ch = int(dev_info.get('max_output_channels') or CHANNELS)

        rates = []
        forced = CONFIG['audio'].get('sample_rate')
        try:
            if forced and int(forced) > 0: rates.append(int(forced))
        except (TypeError, ValueError): pass
        # MME/DirectSound always report 44.1k and resample anything; keep the known-good 48k first there.
        # WASAPI (shared) and WDM-KS only take the device's own rate, so that goes first.
        exclusive_api = ('WASAPI' in host_api) or ('WDM-KS' in host_api)
        order = (native_rate, 48000) if exclusive_api else (48000, native_rate)
        for r in order + (44100, 96000, 88200, 192000, 176400):
            if r not in rates: rates.append(r)

        chans = []
        for c in (CHANNELS, max_ch, 1, 4, 6, 8):
            if 1 <= c <= max(max_ch, 1) and c not in chans: chans.append(c)

        return [(r, c) for r in rates for c in chans]

    def _open_output_stream(self, device):
        global SAMPLE_RATE
        base = {'device': device, 'dtype': 'float32', 'callback': self._audio_callback}

        dev_info, host_api = {}, ''
        try:
            dev_info = sd.query_devices(device)
            host_api = sd.query_hostapis(dev_info['hostapi'])['name'].upper()
        except Exception:
            pass

        if dev_info and int(dev_info.get('max_output_channels') or 0) < 1:
            add_internal_log(f"Device #{device} '{dev_info.get('name')}' has no output channels, using system default output.", "WARNING")
            device = self._default_output_device()
            base['device'] = device
            try:
                dev_info = sd.query_devices(device)
                host_api = sd.query_hostapis(dev_info['hostapi'])['name'].upper()
            except Exception:
                dev_info, host_api = {}, ''

        is_alsa = 'ALSA' in host_api
        if 'WDM-KS' in host_api or 'WASAPI' in host_api:
            base['blocksize'] = 0
            base['latency'] = 'low'
        else:
            base['blocksize'] = BLOCK_SIZE
            base['latency'] = float(CONFIG['audio'].get('output_latency_ms', 1000)) / 1000.0
            if is_alsa: base['latency'] = min(base['latency'], ALSA_MAX_LATENCY)

        attempts = [(r, c, None) for r, c in self._output_format_candidates(dev_info, host_api)]
        # Last resort on WASAPI: let Windows resample/remix from a plain 48 kHz stereo stream
        if 'WASAPI' in host_api:
            try: attempts.append((48000, CHANNELS, sd.WasapiSettings(auto_convert=True)))
            except Exception: pass

        # Settings changed for each round. WASAPI endpoints can be briefly busy after a close: retry the same.
        # ALSA may refuse the requested buffer size: retry with PortAudio's own 'high' latency.
        if 'WASAPI' in host_api: rounds = [{}, {}, {}]
        elif is_alsa: rounds = [{}, {'latency': 'high'}]
        else: rounds = [{}]
        last_err = None
        busy = False
        for rnd, override in enumerate(rounds):
            for rate, ch, extra in attempts:
                kwargs = dict(base, samplerate=rate, channels=ch, **override)
                if extra is not None: kwargs['extra_settings'] = extra
                try:
                    stream = sd.OutputStream(**kwargs)
                except Exception as e:
                    last_err = e
                    # ALSA "Device unavailable": the card is held by another process. Every format will fail the same way.
                    if is_alsa and ('-9985' in str(e) or 'unavailable' in str(e).lower()):
                        busy = True
                        break
                    continue
                # Commit the format before the callback can run
                SAMPLE_RATE = int(rate)
                self.out_channels = int(ch)
                self.tone_phase = 0
                for attr in ('audio_buffer', 'vu_delay_queue'):
                    if hasattr(self, attr): delattr(self, attr)
                try:
                    stream.start()
                except Exception as e:
                    last_err = e
                    try: stream.close()
                    except Exception: pass
                    continue
                self.stream = stream
                note = " (Windows auto-convert)" if extra is not None else ""
                add_internal_log(f"Audio output opened at {SAMPLE_RATE} Hz, {self.out_channels} ch{note}.", "SYSTEM")
                return
            if busy: break
            if rnd < len(rounds) - 1 and 'WASAPI' in host_api:
                time.sleep(1.0)

        desc = f"#{device} [{host_api or '?'}] {dev_info.get('name', '?')} (reports {dev_info.get('max_output_channels', '?')} out ch, {dev_info.get('default_samplerate', '?')} Hz)"
        if busy:
            hint = ("card is in use (PipeWire/PulseAudio?) -- choose [ALSA] pipewire/default or stop the sound server"
                    if '(hw:' in str(dev_info.get('name', '')) else "device is in use by another program")
            raise RuntimeError(f"{last_err} -- {desc}: {hint}")
        raise RuntimeError(f"{last_err} -- no rate/channel combination accepted by {desc}")

    def _write_output(self, outdata, stereo):
        """Map the internal stereo signal onto however many channels the device was opened with."""
        n = outdata.shape[1]
        if n == stereo.shape[1]:
            outdata[:] = stereo
        elif n == 1:
            outdata[:, 0] = stereo.mean(axis=1)
        else:
            outdata[:, :2] = stereo
            outdata[:, 2:] = 0

    def restart_engine(self, hardware_changed=True):
        # ID change to invalidate and force the termination of old threads
        self.run_id = time.time() 
        
        for ch in self.channels: ch.stop()
        
        if hardware_changed:
            if self.stream: 
                try: self.stream.stop() # Cleanly wait for audio buffers to finish, prevents WASAPI zombie states
                except: pass
                
                try: self.stream.close() # Release the hardware endpoint
                except: pass
                
                self.stream = None
            
            gc.collect()
            time.sleep(1.5)
            
            try:
                sd._terminate()
                sd._initialize()
            except:
                pass
            
        self.channels = [SourceChannel(i) for i in range(3)]
        
        # Preserve forced source across engine restarts
        mode = CONFIG['settings'].get('selection_mode', 'auto')
        if mode != 'auto':
            try: self.current_source_idx = int(mode)
            except: self.current_source_idx = 0
        else:
            self.current_source_idx = 0 
            
        self.current_metadata_title = "" # Reset title to prevent visual ghosting on restart

        # Open the output before the sources start, so they resample to the negotiated rate
        if hardware_changed:
            self.start_audio_stream()
        
        # Restarting new threads
        self.t_monitor = threading.Thread(target=self._monitor_loop, args=(self.run_id,), daemon=True)
        self.t_monitor.start()
        
        self.t_meta = threading.Thread(target=self._meta_loop, args=(self.run_id,), daemon=True)
        self.t_meta.start()

        self.t_uecp = threading.Thread(target=self._uecp_loop, args=(self.run_id,), daemon=True)
        self.t_uecp.start()

        add_internal_log("Audio engine restarted.", "SYSTEM")

    def _meta_loop(self, current_run_id):
        last_titles =["", "", ""]
        raw_titles = ["", "", ""] # Saves the raw "current song" metadata to prevent songs titles from being deleted 
        last_stream_poll = [0, 0, 0] # Tracks last polling time to prevent server spam
        tcp_sockets = {0: None, 1: None, 2: None} # Keeping the connection alive
        
        while self.running and self.run_id == current_run_id:
            now = time.time()
            for i in range(3):
                src = CONFIG['sources'][i]
                title = ""
                
                # Pop expired delayed metadata to actual stream_title
                ch = self.channels[i]
                while len(ch.meta_delay_queue) > 0 and ch.meta_delay_queue[0][0] <= now:
                    _, val = ch.meta_delay_queue.pop(0)
                    ch.stream_title = val
                
                # Check stream URL first
                if src['type'] == 'stream' and src['url']:
                    extracted = self.channels[i].stream_title
                    if extracted:
                        title = extracted
                        raw_titles[i] = extracted
                    else:
                        title = raw_titles[i]
                elif src['type'] == 'icecast_auth' and build_icecast_auth_url(src):
                    extracted = self.channels[i].stream_title
                    if extracted:
                        title = extracted
                        raw_titles[i] = extracted
                    else:
                        title = raw_titles[i]
                elif src['type'] == 'file' and src['path']:
                    title = os.path.basename(src['path'])
                    raw_titles[i] = title
                elif src['type'] == 'backup_dir':
                    if src.get('backup_mode', 'single') == 'single' and src.get('backup_file'):
                        title = src['backup_file']
                        raw_titles[i] = title
                    elif src.get('backup_mode', 'single') == 'playlist' and src.get('backup_playlist_name'):
                        playlist = CONFIG.get('playlists', {}).get(src['backup_playlist_name'], [])
                        p_idx = getattr(self.channels[i], 'playlist_idx', 0)
                        if p_idx < len(playlist):
                            title = playlist[p_idx]
                            raw_titles[i] = title
                elif src['type'] == 'tone':
                    title = "Test Tone Generator"
                    raw_titles[i] = title
                elif src['type'] == 'scheduler':
                    sched_target = get_scheduled_target(src.get('schedule_name', ''))
                    if sched_target:
                        if sched_target.startswith('url:') or sched_target.startswith('http') or sched_target.startswith('rtmp') or sched_target.startswith('rtsp'):
                            extracted = self.channels[i].stream_title
                            if extracted:
                                title = extracted
                                raw_titles[i] = extracted
                            else:
                                title = raw_titles[i]
                        elif sched_target.startswith('satip:'):
                            parts = sched_target.split(':', 1)[1].split('|')
                            if len(parts) >= 9:
                                ssid = parts[7]
                                spid = parts[8]
                                if spid: title = f"PID {spid}"
                                elif ssid: title = f"SID {ssid}"
                                else: title = "SAT>IP"
                            else: title = "SAT>IP"
                            raw_titles[i] = title
                        elif sched_target.startswith('rtp_mpegts:'):
                            title = "RTP MPEG-TS"
                            raw_titles[i] = title
                        elif sched_target.startswith('rtp_sdp:'):
                            title = "RTP SDP"
                            raw_titles[i] = title
                        elif sched_target.startswith('tone:'):
                            title = "Test Tone Generator"
                            raw_titles[i] = title
                        elif sched_target.startswith('device:'):
                            title = "Audio Input Device"
                            raw_titles[i] = title
                        elif sched_target.startswith('backup_file:'):
                            title = sched_target.split(':', 1)[1]
                            raw_titles[i] = title
                        elif sched_target.startswith('playlist:'):
                            pname = sched_target.split(':', 1)[1]
                            playlist = CONFIG.get('playlists', {}).get(pname, [])
                            p_idx = getattr(self.channels[i], 'playlist_idx', 0)
                            if p_idx < len(playlist): title = playlist[p_idx]
                            else: title = ""
                            raw_titles[i] = title
                        elif sched_target.startswith('file:'):
                            title = os.path.basename(sched_target.split(':', 1)[1])
                            raw_titles[i] = title
                        else:
                            title = os.path.basename(sched_target)
                            raw_titles[i] = title
                    else:
                        title = ""
                elif src['type'] == 'device':
                    title = "Audio Input Device"
                    raw_titles[i] = title
                elif src['type'] == 'multiplex':
                    # Format multiplex metadata with service name and SID (Service ID)
                    s_name = src.get('service_name', '')
                    sid = src.get('sid', '')
                    if s_name and sid:
                        title = f"{s_name} [SID {sid}]"
                    elif sid:
                        title = f"SID {sid}"
                    elif s_name:
                        title = s_name
                    else:
                        title = ""
                    raw_titles[i] = title
                else:
                    raw_titles[i] = ""
                
                if i == self.current_source_idx:
                    self.current_metadata_title = title

                # --- METADATA SWITCHING LOGIC ---
                if src.get('meta_switch_enabled') and CONFIG['settings'].get('selection_mode', 'auto') == 'auto':
                    trigger_meta = src.get('meta_switch_trigger', '').strip()
                    return_meta = src.get('meta_switch_return', '').strip()
                    target_idx = int(src.get('meta_switch_target', 0))
                    delay_out = int(src.get('meta_switch_delay', 0))
                    delay_return = int(src.get('meta_switch_return_delay', 0))

                    if trigger_meta and trigger_meta.lower() == title.strip().lower():
                        if self.current_source_idx == i and target_idx != i and getattr(self, 'meta_trigger_active', -1) != i:
                            self.meta_trigger_active = i
                            
                            def do_meta_switch(orig, tgt):
                                if CONFIG['settings'].get('selection_mode', 'auto') == 'auto' and self.current_source_idx == orig:
                                    add_internal_log(f"Metadata trigger '{trigger_meta}' detected on {CONFIG['sources'][orig]['name'].upper()}. Switching to {CONFIG['sources'][tgt]['name'].upper()}.", "INFO")
                                    self.current_source_idx = tgt
                                    self.current_metadata_title = ""
                                    self.is_silence = False
                                    self.meta_switched_from = orig
                                    self.metadata_override_active = True
                                self.meta_trigger_active = -1

                            if delay_out > 0:
                                threading.Timer(delay_out, do_meta_switch, args=[i, target_idx]).start()
                            else:
                                do_meta_switch(i, target_idx)

                    if return_meta and return_meta.lower() == title.strip().lower():
                        if getattr(self, 'meta_switched_from', -1) == i and self.current_source_idx == target_idx and getattr(self, 'meta_return_active', -1) != i:
                            self.meta_return_active = i
                            
                            def do_meta_return(orig, tgt):
                                if CONFIG['settings'].get('selection_mode', 'auto') == 'auto' and self.current_source_idx == tgt:
                                    add_internal_log(f"Metadata return trigger '{return_meta}' detected on {CONFIG['sources'][orig]['name'].upper()}. Switching back.", "INFO")
                                    self.current_source_idx = orig
                                    self.current_metadata_title = ""
                                    self.is_silence = False
                                    self.meta_switched_from = -1
                                    self.metadata_override_active = False
                                self.meta_return_active = -1

                            if delay_return > 0:
                                threading.Timer(delay_return, do_meta_return, args=[i, target_idx]).start()
                            else:
                                do_meta_return(i, target_idx)

                if src['meta_enabled'] and title:
                    # Check "Export only when played" option
                    if src.get('meta_only_played') and i != self.current_source_idx:
                        continue

                    # Normalization logic
                    final_title = title
                    if src.get('meta_normalize'):
                        final_title = normalize_text_content(title)
                        
                    # Uppercase logic (applied AFTER the characters normalization / accents removal)
                    if src.get('meta_uppercase'):
                        final_title = final_title.upper()

                    # Apply a strict limit on the output TXT to 64 characters for the Radiotext function (RDS)
                    if src.get('meta_max_64') and len(final_title) > 64:
                        final_title = final_title[:61] + "..."

                    # Radiotext+ / StereoTool formatting
                    if src.get('meta_rtplus'):
                        separator = src.get('meta_rtplus_separator', ' - ')
                        if separator in final_title:
                            parts = final_title.split(separator, 1)
                            if src.get('meta_rtplus_format') == 'title_artist':
                                final_title = f"\\+Ti{parts[0]}\\-{separator}\\+Ar{parts[1]}\\-"
                            else:
                                final_title = f"\\+Ar{parts[0]}\\-{separator}\\+Ti{parts[1]}\\-"

                    export_method = src.get('meta_export_method', 'file')
                    target_file = src.get('meta_path', '')
                    
                    if export_method == 'file' and target_file:
                        if not os.path.isabs(target_file):
                            if getattr(sys, 'frozen', False):
                                base_dir = os.path.dirname(sys.executable)
                            else:
                                base_dir = os.path.dirname(os.path.abspath(__file__))
                            target_file = os.path.join(base_dir, target_file)

                    if export_method == 'file' and target_file and (final_title != last_titles[i] or not os.path.exists(target_file)):
                        try:
                            dir_name = os.path.dirname(target_file)
                            if dir_name:
                                os.makedirs(dir_name, exist_ok=True)
                            with open(target_file, 'w', encoding='utf-8-sig') as f:
                                f.write(final_title)
                        except Exception as e:
                            add_internal_log(f"Metadata file export error: {str(e)}", "ERROR")

                    if final_title != last_titles[i]:
                        last_titles[i] = final_title
                        
                        if export_method == 'tcp':
                            tcp_ip = src.get('meta_tcp_ip', '127.0.0.1')
                            tcp_port = int(src.get('meta_tcp_port', 4001))
                            try:
                                prefix = ""
                                mode = src.get('meta_tcp_prefix_mode', 'pira')
                                if mode == 'pira1': prefix = "RT="
                                elif mode == 'pira2': prefix = "RT1="
                                elif mode == 'pira3': prefix = "RT2="
                                elif mode == 'audematdeva': prefix = "TEXT="
                                elif mode == 'audemat': prefix = "RT_TEXT="
                                elif mode == 'stereotool': prefix = "THIMEORT="
                                elif mode == 'custom': prefix = src.get('meta_tcp_custom_prefix', '')
                                
                                payload_title = final_title
                                if mode == 'stereotool':
                                    if src.get('meta_rtplus'):
                                        escaped_parts = []
                                        matches = list(re.finditer(r'\\\+(?:Ar|Ti).*?\\\-', payload_title))
                                        last_idx = 0
                                        for m in matches:
                                            part = payload_title[last_idx:m.start()]
                                            for c in ['/', '|', ':', '>', '<']:
                                                part = part.replace(c, f"\\{c}")
                                            escaped_parts.append(part)
                                            escaped_parts.append(m.group(0))
                                            last_idx = m.end()
                                        part = payload_title[last_idx:]
                                        for c in ['/', '|', ':', '>', '<']:
                                            part = part.replace(c, f"\\{c}")
                                        escaped_parts.append(part)
                                        payload_title = "".join(escaped_parts)
                                    else:
                                        for c in ['/', '|', ':', '>', '<']:
                                            payload_title = payload_title.replace(c, f"\\{c}")
                                
                                payload_str = f"{prefix}{payload_title}\r\n"
                                payload = payload_str.encode('ascii', errors='ignore')
                                
                                def connect_and_flush(ip, port):
                                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                                    s.settimeout(2.0)
                                    s.connect((ip, port))
                                    s.settimeout(0.1)
                                    try: s.recv(1024)
                                    except: pass
                                    return s
                                    
                                if tcp_sockets[i] is None:
                                    tcp_sockets[i] = connect_and_flush(tcp_ip, tcp_port)
                                    
                                s = tcp_sockets[i]
                                
                                try:
                                    s.settimeout(2.0)
                                    s.sendall(payload)
                                    s.settimeout(0.1)
                                    try: s.recv(1024)
                                    except: pass
                                except Exception:
                                    try: s.close()
                                    except: pass
                                    tcp_sockets[i] = connect_and_flush(tcp_ip, tcp_port)
                                    s = tcp_sockets[i]
                                    s.settimeout(2.0)
                                    s.sendall(payload)
                                    s.settimeout(0.1)
                                    try: s.recv(1024)
                                    except: pass
                                    
                            except Exception as e:
                                if tcp_sockets[i]:
                                    try: tcp_sockets[i].close()
                                    except: pass
                                    tcp_sockets[i] = None
                                add_internal_log(f"TCP Metadata failed for {tcp_ip}:{tcp_port} - Error: {str(e)}", "ERROR")
            
            # Fast loop to update local files and "Now Playing" display almost instantly (1 second)
            time.sleep(1)
            
        for s in tcp_sockets.values():
            if s:
                try: s.close()
                except: pass

    def _output_latency_sec(self):
        try:
            if self.stream is not None: return float(self.stream.latency)
        except: pass
        return float(CONFIG['audio'].get('output_latency_ms', 1000)) / 1000.0

    def _uecp_loop(self, current_run_id):
        # With "delay to match the audio" (default), each validated UECP frame is released once the
        # audio it arrived with has left the source's buffer, plus the output device latency, and
        # only if that source was on air at that moment. Without it, frames go out as soon as they
        # are extracted, if their source is on air.
        scheduled = collections.deque() # (due_time, src_idx, frame)
        last_prune = 0
        while self.running and self.run_id == current_run_id:
            try:
                now = time.time()
                latency = None
                for i, ch in enumerate(self.channels):
                    sync = CONFIG['sources'][i].get('uecp_sync_audio', True)
                    played = ch.uecp_pending.pop_played(ch.queue.frames_out if sync else float('inf'))
                    if not played: continue
                    if i != self.current_source_idx or not CONFIG['sources'][i].get('uecp_enabled'): continue
                    if not sync:
                        for frame in played:
                            self.uecp_router.send(CONFIG['sources'][i], frame)
                        continue
                    if latency is None: latency = self._output_latency_sec()
                    for frame in played:
                        scheduled.append((now + latency, i, frame))

                while scheduled and scheduled[0][0] <= now:
                    _, i, frame = scheduled.popleft()
                    self.uecp_router.send(CONFIG['sources'][i], frame)

                if now - last_prune > 5:
                    last_prune = now
                    self.uecp_router.prune({uecp.output_key(s) for s in CONFIG['sources'] if s.get('uecp_enabled')})
            except Exception as e:
                logging.error(f"UECP loop error: {e}")
            time.sleep(0.01)

    def get_uecp_status(self):
        result = []
        for i, ch in enumerate(self.channels):
            src = CONFIG['sources'][i]
            codec = ch.detected_codec
            from_ext = ch.uecp_from_rtp_ext()
            info = {
                'type_ok': src['type'] in uecp.SOURCE_TYPES,
                'codec': uecp.codec_label(codec),
                'supported': True if from_ext else ((codec in uecp.SUPPORTED_CODECS) if codec else None),
                'via': uecp.RTP_EXT_SOURCE_LABEL if from_ext else '',
                'enabled': bool(src.get('uecp_enabled')),
                'active': ch.uecp_tap is not None or (from_ext and bool(src.get('uecp_enabled'))),
                'frames': ch.uecp_frames,
                'crc_errors': ch.uecp_crc_errors,
                'error': ch.uecp_error,
                'output': '',
                'sent': 0,
            }
            if info['enabled']:
                info['output'], info['sent'] = self.uecp_router.status(src)
            result.append(info)
        return result

    def _monitor_loop(self, current_run_id):
        block_duration = BLOCK_SIZE / SAMPLE_RATE
        
        while self.running and self.run_id == current_run_id:
            now = time.time()
            for i in range(3):
                src_cfg = CONFIG['sources'][i]
                ch = self.channels[i]
                
                # 1. Start / Stop managmeent
                should_run = False
                if src_cfg['type'] in ['stream', 'icecast_auth']: should_run = True
                elif src_cfg['type'] in ['rtp_mpegts', 'rtp_sdp', 'multiplex']: should_run = True 
                elif src_cfg['type'] == 'tone': should_run = True
                elif src_cfg['type'] == 'device': should_run = True
                elif src_cfg['type'] in ['file', 'backup_dir', 'scheduler']: 
                     # Only run file if it IS the current source
                     if self.current_source_idx == i: should_run = True
                
                if should_run:
                    if src_cfg['type'] == 'scheduler' and not src_cfg.get('schedule_name'): should_run = False
                    if src_cfg['type'] in ['file', 'rtp_sdp'] and not src_cfg['path']: should_run = False
                    if src_cfg['type'] == 'backup_dir':
                        if src_cfg.get('backup_mode', 'single') == 'single' and not src_cfg.get('backup_file'): should_run = False
                        if src_cfg.get('backup_mode', 'single') == 'playlist' and not src_cfg.get('backup_playlist_name'): should_run = False
                    if src_cfg['type'] == 'stream' and not src_cfg['url']: should_run = False
                    if src_cfg['type'] == 'icecast_auth' and not build_icecast_auth_url(src_cfg): should_run = False
                    if src_cfg['type'] in ['rtp_mpegts', 'multiplex'] and not src_cfg['rtp_uri']: should_run = False
                    if src_cfg['type'] == 'device' and src_cfg.get('input_device') is None: should_run = False

                if should_run and not ch.running: ch.start()
                elif not should_run and ch.running: ch.stop()

                # 2. Technical timeout (FFmpeg failure scenario)
                is_hls = False
                if src_cfg['type'] == 'stream' and src_cfg.get('url') and '.m3u8' in src_cfg['url'].lower():
                    is_hls = True
                elif src_cfg['type'] == 'icecast_auth' and '.m3u8' in build_icecast_auth_url(src_cfg).lower():
                    is_hls = True
                elif src_cfg['type'] == 'scheduler':
                    sched_t = get_scheduled_target(src_cfg.get('schedule_name', ''))
                    if sched_t and sched_t.startswith('url:') and '.m3u8' in sched_t.lower():
                        is_hls = True
                
                tech_timeout = 15.0 if is_hls else 5.0

                if ch.running and ch.status_text in ["PLAYING", "BUFFERING"] and (time.time() - ch.last_data_time > tech_timeout):
                     if ch.process:
                         try: ch.process.kill()
                         except: pass
                     ch.mark_unreachable(f"no audio data for {tech_timeout:.0f}s")

                # 3. VU-Meters update
                if i != self.current_source_idx:
                    if not ch.running or ch.status_text == "UNREACHABLE":
                        self.vu_data['sources'][i]['l'] = -60.0
                        self.vu_data['sources'][i]['r'] = -60.0
                    elif ch.running:
                        # Backup sources playback
                        try:
                            max_lat_sec = src_cfg.get('max_latency_ms', 6000) / 1000.0
                            pre_buf = min(1.5, max_lat_sec * 0.5) 
                            
                            target_qsize = int(pre_buf * (SAMPLE_RATE / BLOCK_SIZE))
                            if target_qsize < 1: target_qsize = 1
                            q_sz = ch.queue.qsize()
                            
                            if q_sz > target_qsize and now >= ch.next_phantom_read:
                                data = ch.queue.get_nowait()
                                
                                if ch.next_phantom_read == 0: ch.next_phantom_read = now
                                ch.next_phantom_read += block_duration
                                if ch.next_phantom_read < now: ch.next_phantom_read = now + block_duration

                                gain_in = 10 ** (src_cfg['gain'] / 20.0)
                                data = data * gain_in
                                
                                pk_l = np.max(np.abs(data[:, 0])) if len(data) > 0 else 0
                                pk_r = np.max(np.abs(data[:, 1])) if len(data) > 0 else 0
                                self.vu_data['sources'][i]['l'] = float(20 * np.log10(pk_l) if pk_l > 0.00001 else -60.0)
                                self.vu_data['sources'][i]['r'] = float(20 * np.log10(pk_r) if pk_r > 0.00001 else -60.0)
                        except: pass

                # 4. SMTP Alerts logic
                current_status_str, _ = self.get_source_status(i)
                status_key = current_status_str
                
                # Treating the BUFFERING status as a potential stream failure
                if status_key == "BUFFERING..." or ch.status_text == "UNREACHABLE":
                    status_key = "UNREACHABLE"
                
                is_problem_state = False
                if status_key == "SILENT" and src_cfg['alert_silent']: is_problem_state = True
                if status_key == "UNREACHABLE" and src_cfg['alert_unreachable']: is_problem_state = True
                
                smtp_settings = CONFIG['smtp']
                trigger_wait = float(smtp_settings.get('trigger_delay', 30))
                spam_wait_sec = float(smtp_settings.get('spam_delay', 120)) * 60.0

                if is_problem_state:
                    # Chronometer reset in case of a status update (e.g. UNREACHABLE > SILENT)
                    if status_key != self.smtp_active_error_type[i]:
                        self.smtp_trigger_start[i] = now
                        self.smtp_active_error_type[i] = status_key

                    elapsed_trigger = now - self.smtp_trigger_start[i]
                    
                    if elapsed_trigger >= trigger_wait:
                        # Send the email only if the lock is open AND the anti-spam delay has expired
                        if not self.smtp_alert_sent_for_current_fault[i] and (now - self.smtp_last_sent[i]) > spam_wait_sec:
                            lang = CONFIG['server'].get('language', 'en')
                            mode = CONFIG['settings'].get('selection_mode', 'auto')
                            
                            if lang == 'fr':
                                fr_names = {
                                    "MAIN SOURCE": "SOURCE PRINCIPALE",
                                    "BACKUP SOURCE 1": "SOURCE DE SECOURS 1",
                                    "BACKUP SOURCE 2": "SOURCE DE SECOURS 2"
                                }
                                raw_name = src_cfg['name'].upper()
                                source_name = fr_names.get(raw_name, raw_name)
                                
                                fr_status = {"SILENT": "ABSENCE AUDIO DÉTECTÉE", "UNREACHABLE": "PERTE DE CONNEXION DÉTECTÉE"}
                                status_str = fr_status.get(status_key, status_key)
                                msg_subject = f"Alerte : {status_str} sur {source_name}"
                                mode_warn = "\n\nRappel : Le mode automatique est désactivé. Le décodeur ne basculera vers aucune source de secours." if mode != 'auto' else ""
                                msg_body = f"{status_str} sur \"{source_name}\" !\nAnomalie détectée le : {datetime.now().strftime('%d/%m/%Y à %H:%M:%S')}\n\nUn nouveau mail vous sera envoyé lors du rétablissement de la source.\n\n{mode_warn}"
                            else:
                                msg_subject = f"Alert: {src_cfg['name'].upper()} is {status_key}"
                                mode_warn = "\n\nReminder: Automatic mode is disabled. The decoder won't switch to any backup source." if mode != 'auto' else ""
                                msg_body = f"{src_cfg['name'].upper()} is currently {status_key}!\nAnomaly detected on: {datetime.now().strftime('%d/%m/%Y at %H:%M:%S')}\n\nYou will be notified as soon as the source is recovered.\n\n{mode_warn}"
                            
                            send_smtp_alert(msg_subject, msg_body)
                            
                            self.last_notified_status[i] = status_key
                            self.smtp_last_sent[i] = now
                            self.smtp_alert_sent_for_current_fault[i] = True
                else:
                    self.smtp_trigger_start[i] = 0 
                    self.smtp_active_error_type[i] = None # Error type status reset
                    
                    # Audio recovery logic
                    if self.last_notified_status[i] in ["SILENT", "UNREACHABLE"] and status_key in ["PLAYING", "READY TO PLAY"]:
                        if self.smtp_recovery_start[i] == 0:
                            self.smtp_recovery_start[i] = now
                        
                        elapsed_recovery = now - self.smtp_recovery_start[i]
                        recovery_wait = float(CONFIG['settings'].get('recovery_timeout_sec', 5.0))

                        if elapsed_recovery >= recovery_wait:
                            lang = CONFIG['server'].get('language', 'en')
                            mode = CONFIG['settings'].get('selection_mode', 'auto')
                            
                            if lang == 'fr':
                                fr_names = {
                                    "MAIN SOURCE": "SOURCE PRINCIPALE",
                                    "BACKUP SOURCE 1": "SOURCE DE SECOURS 1",
                                    "BACKUP SOURCE 2": "SOURCE DE SECOURS 2"
                                }
                                raw_name = src_cfg['name'].upper()
                                source_name = fr_names.get(raw_name, raw_name)
                                
                                msg_subject = f"Notification de rétablissement pour {source_name}"
                                mode_warn = "\n\nRappel : Le mode automatique est désactivé." if mode != 'auto' else ""
                                msg_body = f"Rétablissement de la source \"{source_name}\".\nLa diffusion habituelle vient de reprendre.\n\nNotification envoyée le : {datetime.now().strftime('%d/%m/%Y à %H:%M:%S')}\n\n{mode_warn}"
                            else:
                                msg_subject = f"Recovery Notification for {src_cfg['name'].upper()}"
                                mode_warn = "\n\nReminder: Automatic mode is disabled." if mode != 'auto' else ""
                                msg_body = f"{src_cfg['name'].upper()} is working properly again.\nNormal broadcasting has resumed.\n\nNotification sent on: {datetime.now().strftime('%d/%m/%Y at %H:%M:%S')}\n\n{mode_warn}"
                            
                            send_smtp_alert(msg_subject, msg_body)
                            
                            self.last_notified_status[i] = status_key
                            self.smtp_recovery_start[i] = 0
                            self.smtp_alert_sent_for_current_fault[i] = False # Unlocking for the next event
                    else:
                        self.smtp_recovery_start[i] = 0
            
            # 5. Failover logic
            mode = CONFIG['settings'].get('selection_mode', 'auto')
            
            if mode == 'auto':
                if self.metadata_override_active:
                    time.sleep(0.005)
                    continue

                active_ch = self.channels[self.current_source_idx]
                current_max_db = max(self.vu_data['sources'][self.current_source_idx]['l'], 
                                     self.vu_data['sources'][self.current_source_idx]['r'])
                
                is_active_unreachable = (active_ch.status_text == "UNREACHABLE")
                
                if current_max_db < CONFIG['settings'].get('loss_threshold_db', -60.0) or is_active_unreachable:
                    if not self.is_silence:
                        self.silence_start = time.time()
                        self.is_silence = True
                    
                    unreachable_to = float(CONFIG['settings'].get('unreachable_timeout_sec', 5))
                    timeout = unreachable_to if is_active_unreachable else CONFIG['settings'].get('loss_timeout_sec', 10.0)
                    
                    if (time.time() - self.silence_start) > timeout:
                       old_idx = self.current_source_idx
                       old_name = CONFIG['sources'][old_idx]['name'].upper()
                       reason_msg = f"{old_name} unreachable" if is_active_unreachable else f"Silence detected on {old_name}"
                    
                       candidate_idx = self.current_source_idx
                       found_backup = False

                       for _ in range(2):
                           candidate_idx = (candidate_idx + 1) % 3
                           s = CONFIG['sources'][candidate_idx]
                           is_conf = False
                           if s['type'] == 'stream' and s['url']: is_conf = True
                           elif s['type'] == 'icecast_auth' and build_icecast_auth_url(s): is_conf = True
                           elif s['type'] in ['rtp_mpegts', 'multiplex'] and s['rtp_uri']: is_conf = True
                           elif s['type'] == 'rtp_sdp' and s['path'] and os.path.exists(s['path']): is_conf = True
                           elif s['type'] == 'file' and s['path']: is_conf = True
                           elif s['type'] == 'backup_dir':
                               if s.get('backup_mode', 'single') == 'single' and s.get('backup_file'): is_conf = True
                               elif s.get('backup_mode', 'single') == 'playlist' and s.get('backup_playlist_name'): is_conf = True
                           elif s['type'] == 'scheduler' and s.get('schedule_name'): is_conf = True
                           elif s['type'] == 'tone': is_conf = True
                           elif s['type'] == 'device' and s.get('input_device') is not None: is_conf = True
                        
                           if is_conf:
                               self.current_source_idx = candidate_idx
                               self.current_metadata_title = "" # Reset title to prevent visual ghosting
                               found_backup = True
                               break
                       
                       new_idx = self.current_source_idx
                       new_name = CONFIG['sources'][new_idx]['name'].upper()
                       
                       if old_idx != new_idx:
                           add_internal_log(f"{reason_msg}. Switching to {new_name}.", "WARNING")
                           self.auto_no_backup_logged = False
                       elif not self.auto_no_backup_logged:
                           add_internal_log(f"{reason_msg}.", "WARNING")
                           self.auto_no_backup_logged = True
                       
                       self.silence_start = time.time()
                else:
                    self.is_silence = False
                    self.auto_no_backup_logged = False

                # 6. Recovery logic
                if self.current_source_idx != 0:
                    for prio_idx in range(self.current_source_idx):
                        prio_ch = self.channels[prio_idx]
                        prio_db = max(self.vu_data['sources'][prio_idx]['l'], self.vu_data['sources'][prio_idx]['r'])
                        
                        if prio_ch.status_text not in ["UNREACHABLE", "BUFFERING"] and prio_db > CONFIG['settings']['recovery_threshold_db']:
                            if not self.is_recovering[prio_idx]:
                                self.recovery_timers[prio_idx] = time.time()
                                self.is_recovering[prio_idx] = True
                            elif (time.time() - self.recovery_timers[prio_idx]) > CONFIG['settings']['recovery_timeout_sec']:
                                rec_name = CONFIG['sources'][prio_idx]['name'].upper()
                                add_internal_log(f"Audio recovery triggered. Switching back to {rec_name}.", "RECOVERY")
                                self.current_source_idx = prio_idx
                                self.current_metadata_title = "" # Reset title to prevent visual ghosting
                                self.is_recovering[prio_idx] = False
                                self.is_silence = False
                                break
                        else:
                            self.is_recovering[prio_idx] = False
            else:
                # In manual mode, we force the anomaly log on the played source
                active_idx = self.current_source_idx
                ch = self.channels[active_idx]
                db = max(self.vu_data['sources'][active_idx]['l'], self.vu_data['sources'][active_idx]['r'])
                is_active_unreachable = (ch.status_text == "UNREACHABLE")
                
                if db < CONFIG['settings'].get('loss_threshold_db', -60.0) or is_active_unreachable:
                    if not self.is_silence:
                        self.silence_start = time.time()
                        self.is_silence = True
                        self.manual_log_triggered = False # Ready to log a potential new failure
                    
                    unreachable_to = float(CONFIG['settings'].get('unreachable_timeout_sec', 5))
                    timeout = unreachable_to if is_active_unreachable else CONFIG['settings'].get('loss_timeout_sec', 10.0)
                    
                    # Unique log: We check that the timeout has expired AND that the log has not yet been generated
                    if (time.time() - self.silence_start) > timeout and not self.manual_log_triggered:
                        name = CONFIG['sources'][active_idx]['name'].upper()
                        reason_msg = f"{name} unreachable" if is_active_unreachable else f"Silence detected on {name}"
                        add_internal_log(f"{reason_msg}.", "WARNING")
                        self.manual_log_triggered = True # Lock the log for this anomaly
                else:
                    # When recovered
                    if self.manual_log_triggered:
                        name = CONFIG['sources'][active_idx]['name'].upper()
                        add_internal_log(f"Normal broadcasting has resumed on {name}.", "RECOVERY")
                    
                    self.is_silence = False
                    self.manual_log_triggered = False # Lock reset

            time.sleep(0.005)

    def _jitter_control(self, ch, frames):
        """Returns (hold, frames to take) for a channel with a jitter buffer. Called from the audio callback."""
        depth = len(self.audio_buffer) + ch.queue.frames_in - ch.queue.frames_out
        target = ch.jitter_target
        if ch.rebuffering:
            if depth < target:
                return True, frames
            ch.rebuffering = False
            ch.depth_avg = float(depth)
            ch.drift_adjust = 0
        # ~30 s average: bursts average out, a slow clock difference between sender and sound card doesn't.
        # Outside 0.6x-1.6x the target, take one frame more/less per block (~0.1%) until back at the target.
        ch.depth_avg += (depth - ch.depth_avg) * min(1.0, frames / (30.0 * SAMPLE_RATE))
        if ch.drift_adjust == 0:
            if ch.depth_avg > target * 1.6: ch.drift_adjust = 1
            elif ch.depth_avg < target * 0.6: ch.drift_adjust = -1
        elif (ch.drift_adjust > 0) == (ch.depth_avg <= target):
            ch.drift_adjust = 0
        return False, frames + ch.drift_adjust

    def _audio_callback(self, outdata, frames, time_info, status):
        # Override logic for the Test Tone Generator (Enabled from the FM Settings)
        if CONFIG['fm'].get('tone_enabled'):
            freq = float(CONFIG['fm'].get('tone_freq', 1000))
            gain = float(CONFIG['fm'].get('tone_gain', -10))
            wave = CONFIG['fm'].get('tone_wave', 'sine')
            
            t = (np.arange(frames) + self.tone_phase) / SAMPLE_RATE
            self.tone_phase += frames
            
            if wave == 'sine': sig = np.sin(2 * np.pi * freq * t)
            else: sig = np.sign(np.sin(2 * np.pi * freq * t))
            
            sig = sig * (10 ** (gain / 20.0))
            sig = sig.reshape(-1, 1).astype(np.float32)
            self._write_output(outdata, np.hstack([sig] * CHANNELS))
            return

        ch = self.channels[self.current_source_idx]

        # Dynamic initialization of the local buffer to handle asynchronous blocks (WASAPI/WDM-KS)
        if not hasattr(self, 'audio_buffer'):
            self.audio_buffer = np.zeros((0, CHANNELS), dtype=np.float32)
            self.last_played_idx = self.current_source_idx

        # Buffer clearing during a source switch to prevent audio overlap
        if self.last_played_idx != self.current_source_idx:
            self.audio_buffer = np.zeros((0, CHANNELS), dtype=np.float32)
            self.last_played_idx = self.current_source_idx

        # Jitter buffer (sources fed by our RTP receiver only): hold until the cushion is built,
        # and take one frame more/less per block to follow the sender's clock
        hold, need = False, frames
        if ch.jitter_target:
            hold, need = self._jitter_control(ch, frames)

        # Smart accumulation to meet the exact frame demand
        while not hold and len(self.audio_buffer) < need:
            try:
                data = ch.queue.get_nowait()
                if len(self.audio_buffer) == 0:
                    self.audio_buffer = data
                else:
                    self.audio_buffer = np.vstack((self.audio_buffer, data))
            except queue.Empty:
                break

        # If the buffer is still insufficient, clean silence is returned to avoid a NumPy crash.
        if hold or len(self.audio_buffer) < need:
            if not hold and ch.jitter_target:
                ch.underruns += 1        # ran dry: rebuild the whole cushion rather than stutter
                ch.rebuffering = True
            outdata.fill(0)
            pk_src_l, pk_src_r, peak_l, peak_r = 0.0, 0.0, 0.0, 0.0
        else:
            # Extraction of the exact block size (Adapts to 441, 480, 1024, 2048, 4096, etc.)
            data_to_process = self.audio_buffer[:need]
            self.audio_buffer = self.audio_buffer[need:]
            if need != frames:
                # Drift correction: stretch/squeeze the block by one frame (linear interpolation)
                pos = np.linspace(0, need - 1, frames)
                src_pos = np.arange(need)
                data_to_process = np.column_stack([np.interp(pos, src_pos, data_to_process[:, c]) for c in range(data_to_process.shape[1])]).astype(np.float32)

            gain_in = 10 ** (CONFIG['sources'][self.current_source_idx]['gain'] / 20.0)
            input_sig = data_to_process * gain_in
            
            pk_src_l = np.max(np.abs(input_sig[:, 0])) if len(input_sig) > 0 else 0
            pk_src_r = np.max(np.abs(input_sig[:, 1])) if len(input_sig) > 0 else 0

            gain_out = 10 ** (CONFIG['audio']['output_gain_db'] / 20.0)
            output_sig = input_sig * gain_out
            np.clip(output_sig, -1.0, 1.0, out=output_sig)
            
            peak_l = np.max(np.abs(output_sig[:, 0])) if len(output_sig) > 0 else 0
            peak_r = np.max(np.abs(output_sig[:, 1])) if len(output_sig) > 0 else 0
            
            if self.analysis_active:
                socketio.emit('audio_analysis_data', {'samples': output_sig[:, 0].tolist()})
                
            self._write_output(outdata, output_sig)

        # Delay VU meters update by the exact output buffer latency to perfectly sync UI with physical speakers
        if not hasattr(self, 'vu_delay_queue'):
            self.vu_delay_queue = []
            
        latency_sec = float(CONFIG['audio'].get('output_latency_ms', 1000)) / 1000.0
        self.vu_delay_queue.append((time.time() + latency_sec, self.current_source_idx, pk_src_l, pk_src_r, peak_l, peak_r))
        
        now = time.time()
        while len(self.vu_delay_queue) > 0 and self.vu_delay_queue[0][0] <= now:
            _, src_idx, delayed_src_l, delayed_src_r, delayed_out_l, delayed_out_r = self.vu_delay_queue.pop(0)
            self.vu_data['sources'][src_idx]['l'] = float(20 * np.log10(delayed_src_l) if delayed_src_l > 0.00001 else -60.0)
            self.vu_data['sources'][src_idx]['r'] = float(20 * np.log10(delayed_src_r) if delayed_src_r > 0.00001 else -60.0)
            self.vu_data['out_l'] = float(20 * np.log10(delayed_out_l) if delayed_out_l > 0.00001 else -60.0)
            self.vu_data['out_r'] = float(20 * np.log10(delayed_out_r) if delayed_out_r > 0.00001 else -60.0)

# --- 5. ENGINE INITIALISATION ---
engine = BroadcastEngine()

# --- 6. FLASK ROUTES ---
def get_perm_err():
    return "Vous n'avez pas les permissions nécessaires pour effectuer cette opération." if CONFIG['server'].get('language', 'en') == 'fr' else "You do not have the necessary permissions to perform this operation."

@app.route('/', methods=['GET', 'POST'])
def index():
    client_ip = request.remote_addr
    now = time.time()
    if client_ip not in LOGIN_ATTEMPTS:
        LOGIN_ATTEMPTS[client_ip] = {"count": 0, "lock_until": 0}

    login_lockout = (not session.get('logged_in') and LOGIN_ATTEMPTS[client_ip]["lock_until"] > now)
    login_error = False if login_lockout else session.pop('login_error', False)
    
    if not session.get('logged_in'): 
        # Always hide all passwords (admin, operator, SMTP) from the rendered HTML source code
        safe_cfg = json.loads(json.dumps(CONFIG))
        safe_cfg['server']['password'] = ''
        safe_cfg['server']['op_pass'] = ''
        safe_cfg['smtp']['pass'] = ''
        for s in safe_cfg['sources']: s['icecast_pass'] = ''
        return render_template('index.html', login_needed=True, cfg=safe_cfg, login_error=login_error, login_lockout=login_lockout)
        
    if request.method == 'POST':
        try:
            needs_restart = False
            needs_hardware_restart = False
                
            new_dev = request.form.get('audio_device')
            new_latency = int(float(request.form.get('out_latency', 1000)))
                
            # Forcing engine restart in case of a major change in the configuration
            if str(CONFIG['audio'].get('output_device')) != str(new_dev) or CONFIG['audio'].get('output_latency_ms') != new_latency:
                needs_hardware_restart = True
                needs_restart = True
                    
            CONFIG['audio']['output_device'] = new_dev
            CONFIG['audio']['output_latency_ms'] = new_latency
                
            CONFIG['audio']['output_gain_db'] = float(request.form.get('out_gain', 0))
            CONFIG['settings']['loss_threshold_db'] = float(request.form.get('loss_thresh'))
            CONFIG['settings']['loss_timeout_sec'] = int(float(request.form.get('loss_time', 10)))
            CONFIG['settings']['recovery_threshold_db'] = float(request.form.get('rec_thresh'))
            CONFIG['settings']['recovery_timeout_sec'] = int(float(request.form.get('rec_time', 5)))
            CONFIG['settings']['unreachable_timeout_sec'] = int(float(request.form.get('unreachable_timeout_sec', 5)))

            for i in range(3):
                new_type = request.form.get(f'type{i}')
                new_url = request.form.get(f'url{i}', '')
                new_icecast_url = request.form.get(f'icecast_url{i}', '').strip()
                new_icecast_mount = request.form.get(f'icecast_mount{i}', '').strip()
                new_icecast_user = request.form.get(f'icecast_user{i}', '').strip()
                new_icecast_pass = request.form.get(f'icecast_pass{i}', '')
                new_uri = request.form.get(f'rtp_uri{i}', '')
                new_path = request.form.get(f'path{i}', '')
                new_backup_file = request.form.get(f'backup_file{i}', '')
                new_backup_mode = request.form.get(f'backup_mode{i}', 'single')
                new_playlist_name = request.form.get(f'backup_playlist_name{i}', '')
                new_schedule_name = request.form.get(f'schedule_name{i}', '')
                new_playlist_shuffle = (request.form.get(f'backup_playlist_shuffle{i}') == 'on')
                new_memorize_pos = (request.form.get(f'memorize_pos{i}') == 'on')
                new_max_latency = int(request.form.get(f'max_latency_ms{i}', 6000))
                new_sid = request.form.get(f'sid{i}', '')
                new_pid = request.form.get(f'pid{i}', '')
                new_service_name = request.form.get(f'service_name{i}', '')
                new_in_dev = request.form.get(f'input_device{i}')
                
                new_sat_ip = request.form.get(f'sat_ip{i}', '')
                new_sat_port = int(request.form.get(f'sat_port{i}', 554))
                new_sat_src = int(request.form.get(f'sat_src{i}', 1))
                new_sat_freq = int(request.form.get(f'sat_freq{i}', 11515))
                new_sat_pol = request.form.get(f'sat_pol{i}', 'v')
                new_sat_msys = request.form.get(f'sat_msys{i}', 'dvbs')
                new_sat_sr = int(request.form.get(f'sat_sr{i}', 4000))
                
                if new_type == 'multiplex':
                    new_uri = f"rtsp://{new_sat_ip}:{new_sat_port}/?src={new_sat_src}&freq={new_sat_freq}&pol={new_sat_pol}&msys={new_sat_msys}&sr={new_sat_sr}&pids=all"
                
                src = CONFIG['sources'][i]
                src['input_device'] = int(new_in_dev) if (new_in_dev and new_in_dev != 'None') else None
                
                if (src['type'] != new_type or src['url'] != new_url or src.get('icecast_url', '') != new_icecast_url or src.get('icecast_mount', '') != new_icecast_mount or src.get('icecast_user', '') != new_icecast_user or src.get('icecast_pass', '') != new_icecast_pass or src['rtp_uri'] != new_uri or src['path'] != new_path or src.get('backup_file') != new_backup_file or src.get('backup_mode') != new_backup_mode or src.get('backup_playlist_name') != new_playlist_name or src.get('schedule_name') != new_schedule_name or src.get('max_latency_ms') != new_max_latency or src.get('sid') != new_sid or src.get('pid') != new_pid or
                    src.get('sat_ip') != new_sat_ip or src.get('sat_port') != new_sat_port or src.get('sat_src') != new_sat_src or src.get('sat_freq') != new_sat_freq or src.get('sat_pol') != new_sat_pol or src.get('sat_msys') != new_sat_msys or src.get('sat_sr') != new_sat_sr or
                    src.get('meta_export_method') != request.form.get(f'meta_export_method{i}', 'file') or
                    src.get('meta_tcp_ip') != request.form.get(f'meta_tcp_ip{i}', '127.0.0.1') or
                    str(src.get('meta_tcp_port', 4001)) != request.form.get(f'meta_tcp_port{i}', '4001') or
                    src.get('meta_tcp_prefix_mode') != request.form.get(f'meta_tcp_prefix_mode{i}', 'pira') or
                    src.get('meta_tcp_custom_prefix') != request.form.get(f'meta_tcp_custom_prefix{i}', '')):
                    needs_restart = True
                
                src['type'] = new_type
                src['url'] = new_url
                src['icecast_url'] = new_icecast_url
                src['icecast_mount'] = new_icecast_mount
                src['icecast_user'] = new_icecast_user
                src['icecast_pass'] = new_icecast_pass
                src['rtp_uri'] = new_uri
                src['path'] = new_path
                src['sat_ip'] = new_sat_ip
                src['sat_port'] = new_sat_port
                src['sat_src'] = new_sat_src
                src['sat_freq'] = new_sat_freq
                src['sat_pol'] = new_sat_pol
                src['sat_msys'] = new_sat_msys
                src['sat_sr'] = new_sat_sr
                src['backup_file'] = new_backup_file
                src['backup_mode'] = new_backup_mode
                src['backup_playlist_name'] = new_playlist_name
                src['schedule_name'] = new_schedule_name
                src['backup_playlist_shuffle'] = new_playlist_shuffle
                src['memorize_pos'] = new_memorize_pos
                src['max_latency_ms'] = new_max_latency
                src['sid'] = new_sid
                src['pid'] = new_pid
                src['service_name'] = new_service_name
                
                if new_type in ['file', 'backup_dir', 'scheduler']:
                    src['repeat'] = True
                else:
                    src['repeat'] = (request.form.get(f'repeat{i}') == 'on')
                src['gain'] = float(request.form.get(f'gain{i}', 0))
                src['meta_enabled'] = (request.form.get(f'meta_enabled{i}') == 'on')
                src['meta_path'] = request.form.get(f'meta_path{i}', '')

                src['meta_normalize'] = (request.form.get(f'meta_normalize{i}') == 'on')
                src['meta_only_played'] = (request.form.get(f'meta_only_played{i}') == 'on')
                src['meta_uppercase'] = (request.form.get(f'meta_uppercase{i}') == 'on')
                src['meta_rtplus'] = (request.form.get(f'meta_rtplus{i}') == 'on')
                src['meta_rtplus_format'] = request.form.get(f'meta_rtplus_format{i}', 'artist_title')
                
                # Separator management (listed or customized)
                sep_val = request.form.get(f'meta_rtplus_separator{i}', ' - ')
                if sep_val == 'custom':
                    sep_val = request.form.get(f'meta_rtplus_custom_sep{i}', ' - ')
                src['meta_rtplus_separator'] = sep_val
                
                src['meta_max_64'] = (request.form.get(f'meta_max_64{i}') == 'on')
                
                src['meta_switch_enabled'] = (request.form.get(f'meta_switch_enabled{i}') == 'on')
                src['meta_switch_trigger'] = request.form.get(f'meta_switch_trigger{i}', '').strip()
                src['meta_switch_target'] = int(request.form.get(f'meta_switch_target{i}', 0))
                src['meta_switch_return'] = request.form.get(f'meta_switch_return{i}', '').strip()
                src['meta_switch_delay'] = int(float(request.form.get(f'meta_switch_delay{i}', 0)))
                src['meta_switch_return_delay'] = int(float(request.form.get(f'meta_switch_return_delay{i}', 0)))
                
                # TCP ASCII parameters
                src['meta_export_method'] = request.form.get(f'meta_export_method{i}', 'file')
                src['meta_tcp_ip'] = request.form.get(f'meta_tcp_ip{i}', '127.0.0.1')
                src['meta_tcp_port'] = int(request.form.get(f'meta_tcp_port{i}', 4001))
                src['meta_tcp_prefix_mode'] = request.form.get(f'meta_tcp_prefix_mode{i}', 'pira')
                src['meta_tcp_custom_prefix'] = request.form.get(f'meta_tcp_custom_prefix{i}', '')
                src['alert_silent'] = (request.form.get(f'alert_silent{i}') == 'on')
                src['alert_unreachable'] = (request.form.get(f'alert_unreachable{i}') == 'on')

                # UECP forwarding. Enabling changes the ffmpeg command, so restart; the output
                # settings are read live by the UECP router and need no restart.
                new_uecp_enabled = (request.form.get(f'uecp_enabled{i}') == 'on') and new_type in uecp.SOURCE_TYPES
                if bool(src.get('uecp_enabled')) != new_uecp_enabled:
                    needs_restart = True
                src['uecp_enabled'] = new_uecp_enabled
                new_uecp_output = request.form.get(f'uecp_output{i}', 'tcp')
                src['uecp_output'] = new_uecp_output if new_uecp_output in uecp.OUTPUT_METHODS else 'tcp'
                src['uecp_host'] = request.form.get(f'uecp_host{i}', src.get('uecp_host', '127.0.0.1')).strip()
                try: src['uecp_port'] = int(request.form.get(f'uecp_port{i}', src.get('uecp_port', 8300)))
                except ValueError: pass
                src['uecp_sync_audio'] = (request.form.get(f'uecp_sync_audio{i}') == 'on')
                src['uecp_serial_port'] = request.form.get(f'uecp_serial_port{i}', src.get('uecp_serial_port', '')).strip()
                try: src['uecp_serial_baud'] = int(request.form.get(f'uecp_serial_baud{i}', src.get('uecp_serial_baud', 115200)))
                except ValueError: pass
                
                # Test Tone parameters
                src['tone_wave'] = request.form.get(f'tone_wave{i}', 'sine')
                src['tone_freq'] = int(request.form.get(f'tone_freq{i}', 1000))
            
            save_config(CONFIG)
            
            if needs_restart:
                engine.restart_engine(hardware_changed=needs_hardware_restart)
        except Exception as e:
            add_internal_log(f"Config POST Error: {str(e)}", "ERROR")
            logging.error(f"POST Error: {e}")
            
    devs = []
    in_devs = []
    try:
        query = sd.query_devices()
        host_apis = sd.query_hostapis()
        current_out = CONFIG['audio'].get('output_device')
        current_ins = {s.get('input_device') for s in CONFIG['sources']}
        for i, d in enumerate(query):
            api_name = host_apis[d['hostapi']]['name']
            # Linux: hide ALSA plugin aliases (but never a device that is currently selected)
            if IS_LINUX and 'ALSA' in api_name.upper() and alsa_pcm_hidden(d['name']) \
                    and f"[{api_name}] {d['name']}" != current_out and i not in current_ins:
                continue
            if d['max_output_channels'] > 0:
                devs.append({'id': i, 'name': f"[{api_name}] {d['name']}"})
            if d['max_input_channels'] > 0:
                in_devs.append({'id': i, 'name': f"[{api_name}] {d['name']}"})
        
        devs.sort(key=lambda x: x['name'])
        in_devs.sort(key=lambda x: x['name'])
    except: pass
    
    # Always hide all passwords (admin, operator, SMTP) from the rendered HTML source code
    safe_cfg = json.loads(json.dumps(CONFIG))
    safe_cfg['server']['password'] = ''
    safe_cfg['server']['op_pass'] = ''
    safe_cfg['smtp']['pass'] = ''
    for s in safe_cfg['sources']: s['icecast_pass'] = ''

    audio_files = get_audio_files_info()
    return render_template('index.html', login_needed=False, cfg=safe_cfg, devices=devs, in_devices=in_devs, audio_files=audio_files, serial_ports=uecp.list_serial_ports(), uecp_source_types=uecp.SOURCE_TYPES)

@app.route('/probe_programs', methods=['POST'])
def probe_programs():
    if not session.get('logged_in'): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    url = request.form.get('url')
    if not url: return jsonify({'status': 'error', 'message': 'No URL/URI provided'})
    try:
        ffprobe_path = find_tool('ffprobe')
        if not ffprobe_path:
            return jsonify({'status': 'error', 'message': 'ffprobe not found (install ffmpeg)'})

        # Uses FFprobe to read the multiplex table and extract specific program IDs and names
        cmd = [ffprobe_path, '-v', 'quiet', '-print_format', 'json', '-show_programs', '-analyzeduration', '5000000', '-probesize', '5000000', url]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = proc.communicate(timeout=15)
        data = json.loads(out)

        programs = []
        for p in data.get('programs', []):
            sid = p.get('program_id')
            tags = p.get('tags', {})
            name = tags.get('service_name') or tags.get('SERVICE_NAME') or f"Service {sid}"
            
            # Detect if it's a TV service by checking if any associated stream is a video codec
            is_tv = False
            for s in p.get('streams', []):
                if s.get('codec_type') == 'video':
                    is_tv = True
                    break
            
            programs.append({'id': sid, 'name': name, 'is_tv': is_tv})

        return jsonify({'status': 'ok', 'programs': programs})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})

@app.route('/upload_audio', methods=['POST'])
def upload_audio():
    if not session.get('logged_in'): return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    if session.get('role') != 'admin' and not CONFIG['server'].get('op_backup_access'): return jsonify({'status': 'error', 'message': 'Forbidden'}), 403
    if 'file' not in request.files: return jsonify({'status': 'error', 'message': 'No files selected'})
    
    files = request.files.getlist('file')
    if not files or files[0].filename == '': return jsonify({'status': 'error', 'message': 'No files selected'})
    
    # Formats whitelist for the backup audio files uploader
    allowed_ext = {'.mp3', '.wav', '.ogg', '.aac', '.flac', '.m4a'}
    uploaded_count = 0
    
    for file in files:
        if file and file.filename:
            # Custom sanitation to keep spaces, dots, dashes and underscores
            base_name = os.path.basename(file.filename)
            safe_name = "".join(c for c in base_name if c.isalnum() or c in (' ', '.', '-', '_')).strip()
            
            ext = os.path.splitext(safe_name)[1].lower()
            if ext in allowed_ext:
                file.save(os.path.join(BACKUP_DIR, safe_name))
                uploaded_count += 1
                add_internal_log(f"Backup audio file uploaded: {safe_name}", "SYSTEM")
                
    if uploaded_count > 0:
        file_str = "file" if uploaded_count == 1 else "files"
        return jsonify({'status': 'ok', 'message': f'{uploaded_count} {file_str} added to the directory.'})
    else:
        return jsonify({'status': 'error', 'message': 'No valid files were uploaded (check file types).'})

@app.route('/delete_audio', methods=['POST'])
def delete_audio():
    if not session.get('logged_in'): return jsonify({'status': 'error'}), 403
    if session.get('role') != 'admin' and not CONFIG['server'].get('op_backup_access'): return jsonify({'status': 'error'}), 403
    filename = request.form.get('filename')
    if filename:
        p = os.path.join(BACKUP_DIR, secure_filename(filename))
        if os.path.exists(p):
            os.remove(p)
            add_internal_log(f"Audio file deleted: {filename}", "SYSTEM")
            return jsonify({'status': 'ok'})
    return jsonify({'status': 'error'})

@app.route('/update_playlists', methods=['POST'])
def update_playlists():
    if not session.get('logged_in'): return jsonify({'status': 'error'})
    if session.get('role') != 'admin' and not CONFIG['server'].get('op_backup_access'): return jsonify({'status': 'error'})
    CONFIG['playlists'] = request.json.get('playlists', {})
    save_config(CONFIG)
    add_internal_log("Playlists updated.", "SYSTEM")
    return jsonify({'status': 'ok'})

@app.route('/update_schedules', methods=['POST'])
def update_schedules():
    if not session.get('logged_in'): return jsonify({'status': 'error'})
    if session.get('role') != 'admin': return jsonify({'status': 'error'})
    CONFIG['schedules'] = request.json.get('schedules', {})
    save_config(CONFIG)
    add_internal_log("Scheduler updated.", "SYSTEM")
    return jsonify({'status': 'ok'})

@app.route('/api/audio_files')
def api_audio_files():
    if not session.get('logged_in'): return jsonify([])
    return jsonify(get_audio_files_info())

@app.route('/update_fm', methods=['POST'])
def update_fm():
    if not session.get('logged_in'): return get_perm_err(), 403
    try:
        CONFIG['fm']['tilt'] = (request.form.get('fm_tilt') == 'on')
        CONFIG['fm']['tone_enabled'] = (request.form.get('tone_enabled') == 'on')
        CONFIG['fm']['tone_wave'] = request.form.get('tone_wave', 'sine')
        CONFIG['fm']['tone_freq'] = int(request.form.get('tone_freq', 1000))
        CONFIG['fm']['tone_gain'] = float(request.form.get('tone_gain', -10.0))
        save_config(CONFIG)
        engine.restart_engine(hardware_changed=False)
        add_internal_log("FM/Tone settings updated.", "INFO")
        return redirect(url_for('index'))
    except: return "Error"

@app.route('/update_smtp', methods=['POST'])
def update_smtp():
    if not session.get('logged_in') or session.get('role') != 'admin': return get_perm_err(), 403
    try:
        CONFIG['smtp']['enabled'] = (request.form.get('smtp_enabled') == 'on')
        CONFIG['smtp']['host'] = request.form.get('smtp_host')
        CONFIG['smtp']['port'] = int(request.form.get('smtp_port'))
        CONFIG['smtp']['user'] = request.form.get('smtp_user')
        CONFIG['smtp']['pass'] = request.form.get('smtp_pass')
        CONFIG['smtp']['from'] = request.form.get('smtp_from')
        CONFIG['smtp']['spam_delay'] = int(float(request.form.get('smtp_spam_delay', 120)))
        CONFIG['smtp']['trigger_delay'] = int(float(request.form.get('smtp_trigger_delay', 30)))
        CONFIG['smtp']['tls'] = (request.form.get('smtp_tls') == 'on')
        
        # Multiple recipients management
        recipients = []
        for i in range(4):
            val = request.form.get(f'smtp_to_{i}', '').strip()
            recipients.append(val)
        CONFIG['smtp']['recipients'] = recipients
        
        save_config(CONFIG)
        add_internal_log("SMTP settings updated.", "INFO")
        return redirect(url_for('index'))
    except: return "Error"

@app.route('/smtp_test', methods=['POST'])
def smtp_test():
    if not session.get('logged_in') or session.get('role') != 'admin': return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    
    cfg_smtp = CONFIG['smtp']
    if not cfg_smtp['host']:
        return jsonify({'status': 'error', 'message': 'SMTP Host not configured.\n\nIf you have just configured the service, you must click on "Save changes" BEFORE performing a test.'})

    recipients = [r for r in cfg_smtp['recipients'] if r.strip()]
    if not recipients:
        return jsonify({'status': 'error', 'message': 'No recipients configured.\nPlease verify your configuration and try again.'})

    lang = CONFIG['server'].get('language', 'en')
    if lang == 'fr':
        subject = "Mail de test"
        body = ("Ceci est un mail de test envoyé par WestBroadcast Streamer.\n\n"
                "Cela confirme que la configuration SMTP a été réalisée correctement.\n"
                "Vous pouvez désormais recevoir des alertes en cas de panne ou de silence sur vos sources audio.")
    else:
        subject = "Test Email"
        body = ("This is a test email from WestBroadcast Streamer.\n\n"
                "This confirms that the SMTP configuration has been set up correctly.\n"
                "You can now receive alerts in the event of a failure or silence on your audio sources.")

    try:
        msg = MIMEText(body)
        instance = CONFIG['server']['instance_name']
        prefix = f"WestBroadcast Streamer - {instance}" if instance else "WestBroadcast Streamer"
        msg['Subject'] = f"[{prefix}] {subject}"
        msg['From'] = cfg_smtp['from']
        msg['To'] = ", ".join(recipients)
        msg['Date'] = formatdate(localtime=True)

        context = ssl.create_default_context()

        if cfg_smtp.get('tls'):
            # TLS Logic
            server = smtplib.SMTP_SSL(cfg_smtp['host'], cfg_smtp['port'], context=context, timeout=15)
        else:
            # STARTTLS Logic
            server = smtplib.SMTP(cfg_smtp['host'], cfg_smtp['port'], timeout=15)
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()

        if cfg_smtp['user'] and cfg_smtp['pass']:
            server.login(cfg_smtp['user'], cfg_smtp['pass'])
            
        server.send_message(msg)
        server.quit()
        
        return jsonify({'status': 'ok', 'message': 'Test OK. The connection to the SMTP server was successful.'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': f"The connection to the SMTP server has failed. Please check your configuration and try again.\n\nError details: {str(e)}"})

@app.route('/api/logs')
def api_logs():
    if not session.get('logged_in') or session.get('role') != 'admin': return jsonify({'logs': [], 'total': 0, 'page': 1, 'total_pages': 1}), 403   
    
    # Retrieving pagination and filter settings
    try: page = int(request.args.get('page', 1))
    except: page = 1
    
    log_filter = request.args.get('filter', 'ALL')
    per_page = 50

    # 1. Filtering
    filtered_logs = []
    # We go through the list in reverse order to see the most recent entries
    for log in reversed(INTERNAL_LOGS):
        if log_filter == "ALL" or log['level'] == log_filter:
            filtered_logs.append(log)
    
    # 2. Pagination
    total_logs = len(filtered_logs)
    total_pages = (total_logs + per_page - 1) // per_page
    if total_pages < 1: total_pages = 1
    
    if page > total_pages: page = total_pages
    if page < 1: page = 1

    start = (page - 1) * per_page
    end = start + per_page
    
    # Cutting
    logs_slice = filtered_logs[start:end]

    return jsonify({
        'logs': logs_slice,
        'total': total_logs,
        'page': page,
        'total_pages': total_pages
    })

@app.route('/logs_export')
def logs_export():
    if not session.get('logged_in') or session.get('role') != 'admin': return get_perm_err(), 403
    
    lang = CONFIG['server'].get('language', 'en')
    date_str = datetime.now().strftime('%d-%m-%Y')
    filename = f"WB-Streamer_Logs_{date_str}.txt"
    
    def generate():
        if lang == 'fr':
            yield "Horodatage | Type | Événement\n"
            yield "--------------------------\n"
            
            fr_dict_py = {
                "Audio engine restarted.": "Moteur audio redémarré.",
                "Audio engine started.": "Moteur audio démarré.",
                "Playlists updated.": "Playlists mises à jour.",
                "Scheduler updated.": "Planificateur mis à jour.",
                "FM/Tone settings updated.": "Paramètres FM/Tonalité mis à jour.",
                "SMTP settings updated.": "Paramètres SMTP mis à jour.",
                "Logs cleared by user.": "Journaux effacés par l'utilisateur.",
                "Automatic mode enabled.": "Mode automatique activé.",
                "System restart requested.": "Redémarrage du système demandé.",
                "Factory restore requested.": "Restauration d'usine demandée.",
                "Configuration imported.": "Configuration importée."
            }
            
            fr_regex_py = [
                (r"3 failed login attempts from IP (.+)", r"3 tentatives de connexion échouées depuis l'IP \1"),
                (r"Successful login from IP (.+) as Administrator\.", r"Connexion réussie depuis l'IP \1 (Administrateur)."),
                (r"Successful login from IP (.+) as Operator\.", r"Connexion réussie depuis l'IP \1 (Opérateur)."),
                (r"Failed login attempt from IP (.+)", r"Tentative de connexion échouée depuis l'IP \1"),
                (r"Manual mode enabled\. Forcing playback of MAIN SOURCE\.", r"Mode manuel activé. Lecture forcée de SOURCE PRINCIPALE."),
                (r"Manual mode enabled\. Forcing playback of BACKUP SOURCE 1\.", r"Mode manuel activé. Lecture forcée de SOURCE DE SECOURS 1."),
                (r"Manual mode enabled\. Forcing playback of BACKUP SOURCE 2\.", r"Mode manuel activé. Lecture forcée de SOURCE DE SECOURS 2."),
                (r"Manual mode enabled\. Forcing playback of (.+)\.", r"Mode manuel activé. Lecture forcée de \1."),
                (r"HTTP Port changed from (\d+) to (\d+)\. System restart requested\.", r"Port HTTP modifié de \1 vers \2. Redémarrage demandé."),
                (r"Audio Analysis engine started\.", r"Moteur d'analyse audio démarré."),
                (r"Audio Analysis engine stopped\.", r"Moteur d'analyse audio arrêté."),
                (r"Backup audio file uploaded: (.+)", r"Fichier de secours importé : \1"),
                (r"Audio file deleted: (.+)", r"Fichier audio supprimé : \1"),
                (r"Silence detected on MAIN SOURCE\. Switching to BACKUP SOURCE 1\.", r"Silence détecté sur SOURCE PRINCIPALE. Bascule vers SOURCE DE SECOURS 1."),
                (r"Silence detected on MAIN SOURCE\. Switching to BACKUP SOURCE 2\.", r"Silence détecté sur SOURCE PRINCIPALE. Bascule vers SOURCE DE SECOURS 2."),
                (r"Silence detected on BACKUP SOURCE 1\. Switching to MAIN SOURCE\.", r"Silence détecté sur SOURCE DE SECOURS 1. Bascule vers SOURCE PRINCIPALE."),
                (r"Silence detected on BACKUP SOURCE 1\. Switching to BACKUP SOURCE 2\.", r"Silence détecté sur SOURCE DE SECOURS 1. Bascule vers SOURCE DE SECOURS 2."),
                (r"Silence detected on BACKUP SOURCE 2\. Switching to MAIN SOURCE\.", r"Silence détecté sur SOURCE DE SECOURS 2. Bascule vers SOURCE PRINCIPALE."),
                (r"Silence detected on BACKUP SOURCE 2\. Switching to BACKUP SOURCE 1\.", r"Silence détecté sur SOURCE DE SECOURS 2. Bascule vers SOURCE DE SECOURS 1."),
                (r"MAIN SOURCE unreachable\. Switching to BACKUP SOURCE 1\.", r"SOURCE PRINCIPALE inaccessible. Bascule vers SOURCE DE SECOURS 1."),
                (r"MAIN SOURCE unreachable\. Switching to BACKUP SOURCE 2\.", r"SOURCE PRINCIPALE inaccessible. Bascule vers SOURCE DE SECOURS 2."),
                (r"BACKUP SOURCE 1 unreachable\. Switching to MAIN SOURCE\.", r"SOURCE DE SECOURS 1 inaccessible. Bascule vers SOURCE PRINCIPALE."),
                (r"BACKUP SOURCE 1 unreachable\. Switching to BACKUP SOURCE 2\.", r"SOURCE DE SECOURS 1 inaccessible. Bascule vers SOURCE DE SECOURS 2."),
                (r"BACKUP SOURCE 2 unreachable\. Switching to MAIN SOURCE\.", r"SOURCE DE SECOURS 2 inaccessible. Bascule vers SOURCE PRINCIPALE."),
                (r"BACKUP SOURCE 2 unreachable\. Switching to BACKUP SOURCE 1\.", r"SOURCE DE SECOURS 2 inaccessible. Bascule vers SOURCE DE SECOURS 1."),
                (r"Normal broadcasting has resumed on MAIN SOURCE\.", r"SOURCE PRINCIPALE : Diffusion rétablie."),
                (r"Normal broadcasting has resumed on BACKUP SOURCE 1\.", r"SOURCE DE SECOURS 1 : Diffusion rétablie."),
                (r"Normal broadcasting has resumed on BACKUP SOURCE 2\.", r"SOURCE DE SECOURS 2 : Diffusion rétablie."),
                (r"Silence detected on (.+)\. Switching to (.+)\.", r"Silence détecté sur \1. Bascule vers \2."),
                (r"Silence detected on (.+)\.", r"Silence détecté sur \1."),
                (r"(.+) unreachable\. Switching to (.+)\.", r"\1 inaccessible. Bascule vers \2."),
                (r"(.+) unreachable\.", r"\1 inaccessible."),
                (r"^Main Source unreachable: (.+)", r"Source Principale inaccessible : \1"),
                (r"^Backup Source 1 unreachable: (.+)", r"Source de Secours 1 inaccessible : \1"),
                (r"^Backup Source 2 unreachable: (.+)", r"Source de Secours 2 inaccessible : \1"),
                (r"^(.+) unreachable: (.+)", r"\1 inaccessible : \2"),
                (r"Audio recovery triggered\. Switching back to (.+)\.", r"Rétablissement audio détecté. Bascule sur \1."),
                (r"Normal broadcasting has resumed on (.+)\.", r"\1 : Diffusion rétablie."),
                (r"Email sent: (.+)", r"Mail envoyé : \1"),
                (r"SMTP Error: (.+)", r"Erreur SMTP : \1"),
                (r"UECP: ffmpeg could not copy the audio of (.+), UECP disabled for this input\.", r"UECP : ffmpeg n'a pas pu copier l'audio de \1, UECP désactivé pour cette entrée."),
                (r"Audio Output Error: (.+)", r"\1 : Erreur sortie audio"),
                (r"TCP Metadata failed for (.+)", r"\1 : Erreur métadonnées TCP"),
                (r"Metadata file export error: (.+)", r"Erreur d'export du fichier de métadonnées : \1"),
                (r"Config POST Error: (.+)", r"Erreur d'enregistrement de la configuration : \1"),
                (r"Metadata trigger '(.+)' detected on (.+)\. Switching to (.+)\.", r"Déclencheur métadonnées '\1' détecté sur \2. Basculement vers \3."),
                (r"Metadata return trigger '(.+)' detected on (.+)\. Switching back\.", r"Déclencheur de retour '\1' détecté sur \2. Retour à la source d'origine.")
            ]
            
            for log in INTERNAL_LOGS:
                evt = log['event']
                if evt in fr_dict_py:
                    evt = fr_dict_py[evt]
                else:
                    for rx, rep in fr_regex_py:
                        new_evt = re.sub(rx, rep, evt)
                        if new_evt != evt:
                            evt = new_evt
                            break
                    evt = evt.replace("MAIN SOURCE", "SOURCE PRINCIPALE").replace("BACKUP SOURCE 1", "SOURCE DE SECOURS 1").replace("BACKUP SOURCE 2", "SOURCE DE SECOURS 2")
                            
                yield f"{log['timestamp']} | {log['level']} | {evt}\n"
        else:
            yield "Timestamp | Type | Event\n"
            yield "--------------------------\n"
            for log in INTERNAL_LOGS:
                yield f"{log['timestamp']} | {log['level']} | {log['event']}\n"
                
    return Response(generate(), mimetype="text/plain", headers={"Content-Disposition": f"attachment;filename={filename}"})
@app.route('/api/logs/clear', methods=['POST'])
def clear_logs():
    if not session.get('logged_in') or session.get('role') != 'admin': return jsonify({'status': 'error', 'message': 'Unauthorized'}), 403
    INTERNAL_LOGS.clear()
    add_internal_log("Logs cleared by user.", "SYSTEM")
    return jsonify({'status': 'ok'})

@app.route('/login', methods=['POST'])
def login():
    ip = request.remote_addr
    now = time.time()
    
    if ip not in LOGIN_ATTEMPTS:
        LOGIN_ATTEMPTS[ip] = {"count": 0, "lock_until": 0}
        
    # Bruteforce protection: Temporary access block for 90 seconds after 3 failed attempts
    if LOGIN_ATTEMPTS[ip]["lock_until"] > now:
        add_internal_log(f"3 failed login attempts from IP {ip}", "AUTH")
        return redirect(url_for('index'))

    # Credentials verification
    if request.form.get('username') == CONFIG['server']['user'] and request.form.get('password') == CONFIG['server']['password']:
        session['logged_in'] = True
        session['role'] = 'admin' # Administrator role attribution
        LOGIN_ATTEMPTS[ip] = {"count": 0, "lock_until": 0}
        add_internal_log(f"Successful login from IP {ip} as Administrator.", "AUTH")
        return redirect(url_for('index'))
        
    elif CONFIG['server'].get('op_enabled') and request.form.get('username') == CONFIG['server'].get('op_user') and request.form.get('password') == CONFIG['server'].get('op_pass'):
        session['logged_in'] = True
        session['role'] = 'operator' # Operator role attribution
        LOGIN_ATTEMPTS[ip] = {"count": 0, "lock_until": 0}
        add_internal_log(f"Successful login from IP {ip} as Operator.", "AUTH")
        return redirect(url_for('index'))
    else:
        # Logging failed attempt(s)
        LOGIN_ATTEMPTS[ip]["count"] += 1
        if LOGIN_ATTEMPTS[ip]["count"] >= 3:
            LOGIN_ATTEMPTS[ip]["lock_until"] = now + 90
            LOGIN_ATTEMPTS[ip]["count"] = 0
            add_internal_log(f"3 failed login attempts from IP {ip}", "AUTH")
        else:
            session['login_error'] = True
            add_internal_log(f"Failed login attempt from IP {ip}", "AUTH")
        return redirect(url_for('index'))

@app.route('/logout')
def logout():
    session.pop('logged_in', None)
    session.pop('role', None)
    return redirect(url_for('index'))

@app.route('/api/credentials', methods=['GET'])
def get_credentials():
    if not session.get('logged_in') or session.get('role') != 'admin':
        return jsonify({"error": "Forbidden"}), 403
    resp = jsonify({
        'srv_pass': CONFIG['server'].get('password', ''),
        'op_pass': CONFIG['server'].get('op_pass', ''),
        'smtp_pass': CONFIG['smtp'].get('pass', '')
    })
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp

@app.route('/api/source_credentials', methods=['GET'])
def get_source_credentials():
    if not session.get('logged_in'):
        return jsonify({"error": "Unauthorized"}), 401
    resp = jsonify({
        'icecast_passes': [src.get('icecast_pass', '') for src in CONFIG['sources']]
    })
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp

@app.route('/set_mode', methods=['POST'])
def set_mode():
    if not session.get('logged_in'): return get_perm_err(), 403
    
    mode = request.form.get('mode', 'auto')
    CONFIG['settings']['selection_mode'] = mode
    save_config(CONFIG)
    
    if mode != 'auto':
        try:
            forced_idx = int(mode)
            if engine.current_source_idx != forced_idx:
                engine.current_source_idx = forced_idx
                engine.current_metadata_title = "" # Reset title to prevent visual ghosting
            engine.is_silence = False
            src_name = CONFIG['sources'][forced_idx]['name'].upper()
            add_internal_log(f"Manual mode enabled. Forcing playback of {src_name}.", "SYSTEM")
        except: pass
    else:
        add_internal_log("Automatic mode enabled.", "SYSTEM")
        best_idx = engine.current_source_idx
        for i in range(3):
            s = CONFIG['sources'][i]
            is_conf = False
            if s['type'] == 'stream' and s['url']: is_conf = True
            elif s['type'] == 'icecast_auth' and build_icecast_auth_url(s): is_conf = True
            elif s['type'] in ['rtp_mpegts', 'multiplex'] and s['rtp_uri']: is_conf = True
            elif s['type'] == 'rtp_sdp' and s['path'] and os.path.exists(s['path']): is_conf = True
            elif s['type'] == 'file' and s['path'] and os.path.exists(s['path']): is_conf = True
            elif s['type'] == 'backup_dir':
                if s.get('backup_mode', 'single') == 'single' and s.get('backup_file') and os.path.exists(os.path.join(BACKUP_DIR, s.get('backup_file'))): is_conf = True
                elif s.get('backup_mode', 'single') == 'playlist' and s.get('backup_playlist_name'): is_conf = True
            elif s['type'] == 'scheduler' and s.get('schedule_name'): is_conf = True
            elif s['type'] == 'tone': is_conf = True
            elif s['type'] == 'device' and s.get('input_device') is not None: is_conf = True
            
            if not is_conf: continue
            
            if s['type'] in ['file', 'backup_dir', 'scheduler', 'tone']:
                best_idx = i
                break
            
            ch = engine.channels[i]
            vu = max(engine.vu_data['sources'][i]['l'], engine.vu_data['sources'][i]['r'])
            thresh = float(CONFIG['settings'].get('loss_threshold_db', -60.0))
            
            if ch.status_text == "PLAYING" and vu > thresh:
                best_idx = i
                break
        
        if engine.current_source_idx != best_idx:
            engine.current_source_idx = best_idx
            engine.current_metadata_title = "" # Reset title to prevent visual ghosting
        engine.is_silence = False
        
    return redirect(url_for('index'))

@app.route('/update_security', methods=['POST'])
def update_security():
    if not session.get('logged_in') or session.get('role') != 'admin': return get_perm_err(), 403
    try:
        old_port = CONFIG['server']['port']
        new_port = int(request.form.get('srv_port'))
        
        CONFIG['server']['port'] = new_port
        CONFIG['server']['user'] = request.form.get('srv_user')
        CONFIG['server']['instance_name'] = request.form.get('srv_name')
        CONFIG['server']['password'] = request.form.get('srv_pass')
        CONFIG['server']['hide_bg_on_login'] = (request.form.get('hide_bg') == 'on')
        CONFIG['server']['peak_hold_enabled'] = (request.form.get('peak_hold') == 'on')
        try: CONFIG['server']['peak_hold_time'] = int(request.form.get('peak_time', 3))
        except: CONFIG['server']['peak_hold_time'] = 3
        CONFIG['server']['monitor_cpu_ram'] = (request.form.get('monitor_cpu') == 'on')
        CONFIG['server']['language'] = request.form.get('language', 'en')
        CONFIG['server']['op_enabled'] = (request.form.get('op_enabled') == 'on')
        CONFIG['server']['op_user'] = request.form.get('op_user', 'operator')
        CONFIG['server']['op_pass'] = request.form.get('op_pass', 'operator')
        CONFIG['server']['op_audio_access'] = (request.form.get('op_audio') == 'on')
        CONFIG['server']['op_fm_access'] = (request.form.get('op_fm') == 'on')
        CONFIG['server']['op_allow_restart'] = (request.form.get('op_allow_restart') == 'on')
        CONFIG['server']['op_backup_access'] = (request.form.get('op_backup') == 'on')
        save_config(CONFIG)
        
        if old_port != new_port:
            add_internal_log(f"HTTP Port changed from {old_port} to {new_port}. System restart requested.", "SYSTEM")
            restart_process()
            redirect_js = f"window.location.protocol + '//' + window.location.hostname + ':{new_port}/'"
            return get_restarting_page("HTTP Port modified. The decoder is restarting... Please wait.", redirect_js)
            
        return redirect(url_for('index'))
    except: return "Error"

@app.route('/sys_restart')
def sys_restart():
    if not session.get('logged_in'): return get_perm_err(), 403
    if session.get('role') != 'admin' and not CONFIG['server'].get('op_allow_restart'):
        return get_perm_err(), 403
        
    add_internal_log("System restart requested.", "SYSTEM")
    restart_process()
    return get_restarting_page("The decoder is restarting... Please wait.")

@app.route('/sys_restore')
def sys_restore():
    if not session.get('logged_in') or session.get('role') != 'admin': return get_perm_err(), 403
    global CONFIG
    CONFIG = DEFAULT_CONFIG.copy() 
    save_config(DEFAULT_CONFIG)    
    add_internal_log("Factory restore requested.", "SYSTEM")
    restart_process()
    return get_restarting_page("Resetting the decoder to factory settings... Please wait.")

@app.route('/sys_export')
def sys_export():
    if not session.get('logged_in') or session.get('role') != 'admin': return get_perm_err(), 403
    save_config(CONFIG)
    return send_file(CONFIG_FILE, as_attachment=True, download_name='config.json')

@app.route('/browse_file', methods=['GET'])
def browse_file():
    if not session.get('logged_in'): return jsonify({"path": ""})
    req_id = str(time.time())
    # Retrieve the requested dialog type from the URL parameter (default is 'open')
    dialog_type = request.args.get('type', 'open')
    DIALOG_QUEUE.put((req_id, dialog_type))
    while req_id not in DIALOG_RESULTS:
        time.sleep(0.1)
    path = DIALOG_RESULTS.pop(req_id)
    return jsonify({"path": path})

@app.route('/sys_import', methods=['POST'])
def sys_import():
    if not session.get('logged_in') or session.get('role') != 'admin': return get_perm_err(), 403
    if 'config_file' not in request.files: return "No file"
    file = request.files['config_file']
    if file.filename == '': return "No filename"
    if file:
        file.save(CONFIG_FILE)
        add_internal_log("Configuration imported.", "SYSTEM")
        restart_process()
        return get_restarting_page("The configuration file has been imported successfully. Restarting the decoder...")
    return "Error"

@socketio.on('set_analysis_state')
def handle_analysis_state(data):
    if not session.get('logged_in'): return
    engine.analysis_active = data.get('active', False)
    add_internal_log(f"Audio Analysis engine {'started' if engine.analysis_active else 'stopped'}.", "SYSTEM")

# --- 7. LOOPS & MAIN ---
def socket_emit_loop():
    last_sys_check = 0
    cached_cpu = None
    cached_ram = None
    
    while True:
        try:
            now = time.time()
            if CONFIG['server'].get('monitor_cpu_ram') and PSUTIL_AVAILABLE:
                if now - last_sys_check >= 10:
                    try:
                        cached_cpu = psutil.cpu_percent(interval=None)
                        cached_ram = psutil.virtual_memory().percent
                    except:
                        pass
                    last_sys_check = now
            else:
                cached_cpu = None
                cached_ram = None

            statuses = [engine.get_source_status(i) for i in range(3)]
            codecs = engine.get_codecs()
            
            idx = engine.current_source_idx
            src = CONFIG['sources'][idx]
            np_str = ""
            if src['type'] == 'stream':
                if src['url']:
                    np_str = f"Now playing: {src['url']}"
                    if engine.current_metadata_title:
                        np_str += f" ({engine.current_metadata_title})"
                else: np_str = "Now playing: ..."
            elif src['type'] == 'icecast_auth':
                ice_url = build_icecast_auth_url(src)
                if ice_url:
                    np_str = f"Now playing: {ice_url}"
                    if engine.current_metadata_title:
                        np_str += f" ({engine.current_metadata_title})"
                else: np_str = "Now playing: ..."
            elif src['type'] == 'rtp_mpegts':
                if src['rtp_uri']:
                    # Format Now Playing string to include the service name and SID if available
                    if engine.current_metadata_title:
                        np_str = f"Now playing: {src['rtp_uri']} (MPEG-TS - {engine.current_metadata_title})"
                    else:
                        np_str = f"Now playing: {src['rtp_uri']} (MPEG-TS)"
                else: np_str = "Now playing: ..."
            elif src['type'] == 'multiplex':
                if src['rtp_uri']:
                    np_str = f"Now playing: {src['rtp_uri']} (SAT>IP / MPEG-TS)"
                else: np_str = "Now playing: ..."
            elif src['type'] == 'rtp_sdp':
                if src['path']:
                    np_str = f"Now playing: {src['path']} (SDP)"
                else: np_str = "Now playing: ..."
            elif src['type'] == 'tone':
                np_str = "Now playing: Test Tone Generator"
            elif src['type'] == 'scheduler':
                sched_target = get_scheduled_target(src.get('schedule_name', ''))
                t_str = ""
                if sched_target:
                    if sched_target.startswith('url:'): t_str = sched_target.split(':', 1)[1]
                    elif sched_target.startswith('rtp_mpegts:'): t_str = "MPEG-TS"
                    elif sched_target.startswith('rtp_sdp:'): t_str = "SDP"
                    elif sched_target.startswith('file:'): t_str = os.path.basename(sched_target.split(':', 1)[1])
                    elif sched_target.startswith('backup_file:'): t_str = sched_target.split(':', 1)[1]
                    elif sched_target.startswith('playlist:'): t_str = f"Playlist {sched_target.split(':', 1)[1]}"
                    elif sched_target.startswith('satip:'): t_str = "SAT>IP"
                    elif sched_target.startswith('device:'): t_str = "Input Device"
                    elif sched_target.startswith('tone:'): t_str = "Tone Generator"
                    else: t_str = sched_target
                
                if engine.current_metadata_title:
                    np_str = f"Now playing: SCHEDULED -> {t_str} ({engine.current_metadata_title})"
                else:
                    np_str = f"Now playing: SCHEDULED -> {t_str}" if t_str else "Now playing: ..."
            elif src['type'] == 'backup_dir':
                # Fetch the filename directly from the metadata engine
                if engine.current_metadata_title:
                    np_str = f"Now playing: {engine.current_metadata_title}"
                else:
                    np_str = "Now playing: ..."
            else:
                if src.get('path'):
                    np_str = f"Now playing: {src['path']}"
                else:
                    np_str = "Now playing: ..."

            socketio.emit('status_update', {
                'vu': engine.vu_data,
                'active_idx': engine.current_source_idx,
                'uptime': engine.get_uptime_string(),
                'cpu': cached_cpu,
                'ram': cached_ram,
                'src_statuses': statuses,
                'codecs': codecs,
                'uecp': engine.get_uecp_status(),
                'now_playing': np_str
            })
        except: pass
        time.sleep(0.1)

def start_gui():
    root = tk.Tk()
    root.title("WestBroadcast Streamer")
    
    try:
        if sys.platform == 'win32':
            icon_path = os.path.join('static', 'favicon.ico')
            if os.path.exists(icon_path):
                root.iconbitmap(icon_path)
        else:
            # X11/Wayland can't use .ico files: use the PNG copy (kept referenced so Tk doesn't drop it)
            icon_path = os.path.join('static', 'favicon.png')
            if os.path.exists(icon_path):
                root._icon_img = tk.PhotoImage(file=icon_path)
                root.iconphoto(True, root._icon_img)
    except:
        pass
        
    # Locking the software window's resize capability
    root.resizable(False, False)
    win_w, win_h = 620, 240
    
    # Restoration of the last position or automatic initial centering
    saved_x = CONFIG['server'].get('window_x')
    saved_y = CONFIG['server'].get('window_y')
    
    if saved_x is not None and saved_y is not None:
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        pos_x = max(0, min(int(saved_x), screen_w - win_w))
        pos_y = max(0, min(int(saved_y), screen_h - win_h))
        root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
    else:
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        pos_x = (screen_w - win_w) // 2
        pos_y = (screen_h - win_h) // 2
        root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        
    root.configure(bg="#eef2f5")
    
    # Continuous recording of coordinates while moving the window
    def on_window_move(event):
        if event.widget == root:
            CONFIG['server']['window_x'] = root.winfo_x()
            CONFIG['server']['window_y'] = root.winfo_y()
            
    root.bind("<Configure>", on_window_move)
    
    lang = CONFIG['server'].get('language', 'en')
    ip = get_local_ip()
    port = CONFIG['server']['port']
    
    txt_running = f"SERVEUR WEB ACTIF SUR LE PORT {port}" if lang == 'fr' else f"WEBSERVER IS RUNNING ON PORT {port}"
    txt_keep_open = "PENSEZ À GARDER CETTE FENÊTRE OUVERTE POUR LA SORTIE AUDIO !" if lang == 'fr' else "PLEASE KEEP THIS WINDOW OPEN FOR THE AUDIO OUTPUT!"
    txt_btn = "CLIQUEZ ICI POUR ACCÉDER À L'INTERFACE WEB\n(Identifiants par défaut : admin/admin)" if lang == 'fr' else "CLICK HERE TO ACCESS THE WEBSERVER INTERFACE\n(Default credentials: admin/admin)"
    txt_ip = f"IP : {ip}" if lang == 'fr' else f"IP: {ip}"
    
    tk.Label(root, text=txt_running, fg="#198754", bg="#eef2f5", font=(UI_FONT, 13, "bold")).pack(pady=(20, 5))
    tk.Label(root, text=txt_keep_open, fg="#dc3545", bg="#eef2f5", font=(UI_FONT, 9)).pack(pady=(0, 10))
    tk.Label(root, text=txt_ip, fg="#555", bg="#eef2f5", font=(UI_FONT, 11)).pack(pady=(0, 15))
    
    btn = tk.Button(root, text=txt_btn, bg="#3c8dbc", fg="white", activebackground="#337ab7", activeforeground="white", font=(UI_FONT, 9, "bold"), relief=tk.FLAT, cursor="hand2", command=lambda: webbrowser.open(f"http://localhost:{port}"))
    btn.pack(fill=tk.X, padx=40, pady=(0, 20), ipadx=10, ipady=6)
    
    ind_frame = tk.Frame(root, bg="#eef2f5")
    ind_frame.pack(fill=tk.X, pady=(0, 10))
    
    indicators = []
    for i in range(3):
        f = tk.Frame(ind_frame, bg="#eef2f5")
        f.pack(side=tk.LEFT, expand=True)
        c = tk.Canvas(f, width=14, height=14, bg="#eef2f5", highlightthickness=0)
        c.pack(side=tk.LEFT, padx=(0, 5))
        oval = c.create_oval(1, 1, 13, 13, fill="#adb5bd", outline="#adb5bd")
        l = tk.Label(f, text="", bg="#eef2f5", fg="#444", font=(UI_FONT, 8, "bold"))
        l.pack(side=tk.LEFT)
        indicators.append((c, oval, l))

    def update_gui_status():
        for i in range(3):
            try:
                raw_name = CONFIG['sources'][i]['name'].upper()
                if lang == 'fr':
                    fr_names = {
                        "MAIN SOURCE": "SOURCE PRINCIPALE",
                        "BACKUP SOURCE 1": "SOURCE DE SECOURS 1",
                        "BACKUP SOURCE 2": "SOURCE DE SECOURS 2"
                    }
                    raw_name = fr_names.get(raw_name, raw_name)
                    
                if len(raw_name) > 23: raw_name = raw_name[:21] + "..."
                indicators[i][2].config(text=raw_name)
                
                status_str, color = engine.get_source_status(i)
                
                # Status Indicators: Black for unconfigured sources, bright colors for other statuses
                if status_str in ["NOT CONFIGURED", "NO CONFIG"]:
                    display_color = "#000000"
                elif color == "#006400": display_color = "#28a745"
                elif color == "#8B0000" or color == "#b00": display_color = "#dc3545"
                elif color == "#e67e22": display_color = "#fd7e14"
                elif color == "#666" or color == "#999": display_color = "#adb5bd"
                else: display_color = color
                
                indicators[i][0].itemconfig(indicators[i][1], fill=display_color, outline=display_color)
            except: pass
        root.after(1000, update_gui_status)
        
    update_gui_status()
    
    def check_dialog_queue():
        try:
            req_data = DIALOG_QUEUE.get_nowait()
            # Handle tuple unpacking to support both 'open' and 'save' dialogs
            if isinstance(req_data, tuple):
                req_id, dialog_type = req_data
            else:
                req_id = req_data
                dialog_type = 'open'
                
            from tkinter import filedialog
            root.attributes('-topmost', True)
            
            # Trigger the appropriate Windows dialog based on the request
            if dialog_type == 'save':
                path = filedialog.asksaveasfilename(parent=root, title="Save Export File As", defaultextension=".txt")
            else:
                path = filedialog.askopenfilename(parent=root, title="Select a File")
                
            root.attributes('-topmost', False)
            DIALOG_RESULTS[req_id] = path
        except queue.Empty:
            pass
        root.after(200, check_dialog_queue)
        
    check_dialog_queue()
    
    from tkinter import messagebox
    def on_closing():
        if lang == 'fr':
            title = "Demande de confirmation"
            msg = "Êtes-vous sûr de vouloir arrêter WestBroadcast Streamer ?\n\nATTENTION : La fermeture de cette fenêtre occasionnera l'arrêt de la sortie audio."
        else:
            title = "Confirmation Request"
            msg = "Are you sure you want to stop WestBroadcast Streamer?\n\nWARNING: Closing this window will cause the audio output to stop."
                
        if messagebox.askyesno(title, msg):
            CONFIG['server']['window_x'] = root.winfo_x()
            CONFIG['server']['window_y'] = root.winfo_y()
            save_config(CONFIG)
            root.destroy()
            
    root.protocol("WM_DELETE_WINDOW", on_closing)
    root.mainloop()

if __name__ == '__main__':
    for _tool in ('ffmpeg', 'ffprobe'):
        _path = find_tool(_tool)
        if _path:
            add_internal_log(f"Using {_tool}: {_path}", "SYSTEM")
        else:
            add_internal_log(f"{_tool} not found next to the app or on the PATH: sources will not play. Install ffmpeg and restart.", "ERROR")
            logging.error(f"{_tool} not found next to the app or on the PATH")
    threading.Thread(target=socket_emit_loop, daemon=True).start()
    threading.Thread(target=lambda: socketio.run(app, host='0.0.0.0', port=CONFIG['server']['port'], debug=False, use_reloader=False), daemon=True).start()
    print(f"--- WEBSERVER NOW READY ON PORT {CONFIG['server']['port']} ---")
    start_gui()
