# WestBroadcast Streamer on Linux (beta)

This page is for anyone setting up a Linux PC as a decoder (for example at a transmitter site), or carrying the Linux port further. It covers installation, choosing an audio output, serial UECP, building the AAC UECP library, and what was changed to make the app run on Linux.

## Supported setup

- A desktop Linux distribution on x86_64 or aarch64 (Raspberry Pi OS 64-bit), with a graphical session: the app opens a Tk window and needs a display.
- Python 3.10 or newer.
- Audio through PortAudio's **ALSA** host API, either directly to a card (`hw:`) or through PipeWire/PulseAudio via their ALSA plugins.

Tested on: Linux Mint 22.3 (Ubuntu 24.04 base), x86_64, PipeWire 1.0 / WirePlumber 0.4. Fedora, Arch and Raspberry Pi OS should work with the package names below but have not been tested yet. Feedback is welcome.

## Installation

### 1. System packages

Python packages are installed by the launcher in a local `.venv` folder inside the app folder: nothing is installed system-wide by pip. The packages below are system libraries and tools that pip cannot provide.

| Distribution | Command |
| --- | --- |
| Debian / Ubuntu / Linux Mint / Raspberry Pi OS | `sudo apt install python3 python3-venv python3-tk libportaudio2 ffmpeg` |
| Fedora | `sudo dnf install python3 python3-tkinter portaudio ffmpeg-free` |
| Arch | `sudo pacman -S python tk portaudio ffmpeg` |

For the AAC UECP library (optional, see below), also install `cmake` and a C++ compiler: `cmake g++` (Debian family), `cmake gcc-c++` (Fedora), `cmake gcc` (Arch).

Notes:
- `python3-venv` is optional on Debian-based systems. Without it, the launcher creates the venv without pip and installs into it with the system pip (needs `python3-pip`, version 22.3 or newer).
- On Fedora, `ffmpeg-free` leaves out some codecs. If a stream won't play, install the full `ffmpeg` from RPM Fusion.
- The bundled `ffmpeg.exe` / `ffprobe.exe` are Windows programs and are ignored on Linux. The app uses `./ffmpeg` and `./ffprobe` if you put Linux binaries in the app folder, otherwise the ones on the PATH.

### 2. Start the decoder

```bash
./Launcher.sh
```

On the first start, the launcher checks for Python, Tk, ffmpeg and PortAudio (and prints the exact install command for anything missing), creates `.venv` and installs the Python packages. The next starts reuse `.venv` and take about a second. The launcher speaks French if `$LANG` starts with `fr`.

Keep the terminal and the app window open: closing them stops the decoder. Then configure it from the web interface (default port 8090, login admin / admin, change it at first use), as described in the main README.

If the script was downloaded without its execute permission, run `chmod +x Launcher.sh` once, or start it with `bash Launcher.sh`.

## Audio output

On Linux the output device list shows `[ALSA] …` entries. There are two kinds of setup.

### PipeWire or PulseAudio desktop (simplest)

Choose **`[ALSA] pipewire`** (or `[ALSA] default`, which normally routes to PipeWire). The sound server shares the card with other programs and resamples as needed. On Debian-based systems this needs the `pipewire-alsa` package, which desktop installs normally include. On a PulseAudio system, use `[ALSA] pulse` or `[ALSA] default`.

If no output device is configured, or the configured one cannot be opened, the app falls back to `pipewire`, then `pulse`, then `default`, and says which one it used in the log.

### Direct ALSA (bit-exact, card's native rate)

Choose **`[ALSA] <card name> (hw:N,M)`**. The app then talks to the card directly, at a rate and channel count the card accepts natively (the log shows "Audio output opened at … Hz"). This is the best choice for a dedicated transmitter-site PC.

A `hw:` device can only be opened by one program at a time. If PipeWire or PulseAudio holds the card, opening it fails with:

```
Device unavailable [PaErrorCode -9985] ... card is in use (PipeWire/PulseAudio?) -- choose [ALSA] pipewire/default or stop the sound server
```

and the app falls back to `[ALSA] pipewire`/`default` so the program stays on air. To use the card directly, free it from the sound server in one of these ways:

- **Easiest:** in `pavucontrol` (PulseAudio Volume Control), tab *Configuration*, set the card's profile to **Off**. The setting is remembered.
- **Permanently, WirePlumber 0.5 or newer:** create `~/.config/wireplumber/wireplumber.conf.d/51-disable-card.conf`:
  ```
  monitor.alsa.rules = [
    {
      matches = [ { device.name = "alsa_card.usb-XXXX" } ]
      actions = { update-props = { device.disabled = true } }
    }
  ]
  ```
- **Permanently, WirePlumber 0.4** (Ubuntu 24.04, Linux Mint 22): create `~/.config/wireplumber/main.lua.d/51-disable-card.lua`:
  ```lua
  table.insert(alsa_monitor.rules, {
    matches = { { { "device.name", "equals", "alsa_card.usb-XXXX" } } },
    apply_properties = { ["device.disabled"] = true },
  })
  ```
- **Machine without a desktop sound server:** stop it entirely with `systemctl --user stop pipewire pipewire-pulse wireplumber` (add `disable` to make it permanent).

Find the card's `device.name` with `wpctl status` then `wpctl inspect <id>`, and check your WirePlumber version with `wireplumber --version`. Restart WirePlumber after a change: `systemctl --user restart wireplumber`.

Other things to know:
- Check which cards and PCMs exist with `aplay -l` (hardware cards) and `aplay -L` (all PCMs).
- Your user may need to be in the `audio` group for direct access on some distributions: `sudo usermod -aG audio $USER`, then log out and back in.
- USB card numbers can change between boots. The app saves the device by name and, if the exact `(hw:N,M)` is gone, picks the same card under its new number.
- The device list hides ALSA plugin aliases that only add noise (`sysdefault`, `front`, `surround*`, `iec958`, `dmix`, `dsnoop`, `spdif`, `hdmi`, and a few resampling plugins). `default`, `pipewire`, `pulse`, your own PCMs and every `(hw:N,M)` device stay visible. The list is `ALSA_HIDDEN_PCMS` in `app.py`.
- Input devices (the "audio input device" source type) are saved by their number in the list, not by name, so re-check the selection if you add or remove cards.

## Serial UECP

USB serial adapters appear as `/dev/ttyUSB0`, `/dev/ttyUSB1`… (or `/dev/ttyACM0` for some adapters) and are listed automatically. To open them, your user must be in the `dialout` group (`uucp` on Arch):

```bash
sudo usermod -aG dialout $USER
```

then log out and back in.

## AAC UECP library (`aac_uecp.so`)

UECP extraction from AAC audio needs a small native library. MP2 sources don't need it. On Linux it is built on the machine that runs the app, because the library only works on the CPU type it was built for (x86_64, aarch64…). For that reason no prebuilt `.so` is included.

From the app folder:

```bash
cmake -S native/aac_uecp -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
```

This writes `aac_uecp.so` next to `app.py`. Release is the default build type if you leave it out. The `build` folder can be deleted afterwards. If the library is missing, the source's UECP status shows "aac_uecp.so not found" with this command.

## Known limits

- A graphical session is required (no headless mode yet).
- Tk file dialogs (used by the "Browse" buttons) look different from Windows.
- Tested on one distribution so far (see "Supported setup").

## What was changed for Linux

Before this port the app started on Linux but played nothing. The main cause was that ffmpeg was never found: its path was built as `<app folder>/ffmpeg`, only `ffmpeg.exe` is shipped, and the PATH was never searched. Every source failed to start and showed UNREACHABLE, while the output stream itself opened fine and played silence.

| Area | Change | Files |
| --- | --- | --- |
| ffmpeg / ffprobe | `find_tool()` looks next to the app first (the `.exe` on Windows), then on the PATH. If ffmpeg is missing, sources show **FFMPEG MISSING** and one error is logged. Startup logs which ffmpeg/ffprobe is used. | `app.py` |
| Audio output | ALSA branch: buffer latency capped at 0.5 s, retry with PortAudio's `high` latency. Fallback to `pipewire` / `pulse` / `default` when there is no default device or the chosen one won't open. A busy `hw:` card (-9985) stops the retries at once and logs a hint. | `app.py` |
| Device names | Saved `(hw:N,M)` names still match after a USB card is renumbered. ALSA plugin aliases are hidden from the list (except the selected device). | `app.py` |
| AAC UECP | Loads `aac_uecp.so` on Linux. CMake writes it next to `app.py` and defaults to Release. No source changes were needed: the code compiles with GCC as is. | `uecp.py`, `native/aac_uecp/CMakeLists.txt` |
| Launcher | `Launcher.sh`: checks requirements, prints install commands per distribution, installs the Python packages in a local `.venv`, then `exec`s the app. `.gitattributes` keeps `*.sh` files with LF line endings. | `Launcher.sh`, `.gitattributes` |
| Window | PNG icon via `iconphoto` (X11 can't use `.ico`), "DejaVu Sans" instead of the Windows-only "Segoe UI". | `app.py`, `static/favicon.png` |
| Restart | The four copies of the restart code are one `restart_process()`. On Linux it stops the sources and closes the audio device, then re-runs the app in place with `os.execv`: same PID, same terminal, and a `hw:` card is free when the new instance opens it. Inheritable descriptors are closed first, because Werkzeug's listening socket would otherwise survive the exec and keep the web port busy. Windows keeps its old behaviour. | `app.py` |
| ffmpeg processes | Killed ffmpeg processes are waited for, so they don't stay behind as zombies. | `app.py` |

Code that needed no change: `rtp_ingest.py` (multicast handling already branches on the OS), the subprocess pipes, pySerial port listing, and file encodings (explicit UTF-8).

To check on Windows before merging: stream and file sources play, WASAPI output still opens after changing device, restart from the web UI works, and the bundled `ffmpeg.exe` is the one used ("Using ffmpeg: …" in the log).
