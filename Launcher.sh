#!/usr/bin/env bash
# WestBroadcast Streamer - Linux launcher (port of Launcher.bat)
# Python packages are installed locally in ./.venv (nothing system-wide, no sudo needed for them).
# Only system libraries that pip cannot provide are checked for: Tk, PortAudio and ffmpeg.

cd "$(dirname "$(readlink -f "$0")")" || exit 1

VENV=".venv"
PY_PACKAGES=(flask "flask-socketio>=5.3.6,<6.0.0" numpy sounddevice psutil pyserial)
PY_IMPORTS="import flask, flask_socketio, numpy, sounddevice, serial, psutil"

IS_FR=0
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in fr*|FR*) IS_FR=1 ;; esac
say() { if [ "$IS_FR" = 1 ]; then echo -e "$2"; else echo -e "$1"; fi; }

# System package names for each family of distributions: debian | fedora | arch
if command -v apt-get >/dev/null 2>&1; then PM="debian"
elif command -v dnf >/dev/null 2>&1; then PM="fedora"
elif command -v pacman >/dev/null 2>&1; then PM="arch"
else PM=""; fi

pkg_hint() {  # $1 = debian names, $2 = fedora names, $3 = arch names
    case "$PM" in
        debian) echo "    sudo apt install $1" ;;
        fedora) echo "    sudo dnf install $2" ;;
        arch)   echo "    sudo pacman -S $3" ;;
        *)      echo "    Debian/Ubuntu: sudo apt install $1"
                echo "    Fedora:        sudo dnf install $2"
                echo "    Arch:          sudo pacman -S $3" ;;
    esac
}

fail() { echo; exit 1; }

say "======================================================\n   PREPARING THE DECODER AND VERIFYING REQUIREMENTS\n======================================================\n" \
    "=====================================================\n   PRÉPARATION DU DÉCODEUR ET VÉRIFICATION REQUISE\n=====================================================\n"
say "Verification of required files... and if missing, installation of dependencies in $VENV/.\n(This step may take a few moments when launching for the first time.)\n" \
    "Vérification des fichiers requis... et si manquants, installation des dépendances dans $VENV/.\n(Cette étape peut prendre quelques instants lors du tout premier lancement.)\n"

# --- 1. Python 3.10+ ---
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    say "[ERROR] Python 3.10 or newer is required. Install it with:" \
        "[ERREUR] Python 3.10 ou supérieur est requis. Installez-le avec :"
    pkg_hint "python3" "python3" "python"
    fail
fi

# --- 2. System libraries (cannot be installed by pip) ---
missing=0
if ! python3 -c "import tkinter" >/dev/null 2>&1; then
    say "[ERROR] Tkinter (Tk for Python) is missing. Install it with:" \
        "[ERREUR] Tkinter (Tk pour Python) est manquant. Installez-le avec :"
    pkg_hint "python3-tk" "python3-tkinter" "tk"
    missing=1
fi
if [ ! -x "./ffmpeg" ] && ! command -v ffmpeg >/dev/null 2>&1; then
    say "[ERROR] ffmpeg was not found (neither ./ffmpeg nor on the PATH). Install it with:" \
        "[ERREUR] ffmpeg est introuvable (ni ./ffmpeg, ni dans le PATH). Installez-le avec :"
    pkg_hint "ffmpeg" "ffmpeg-free" "ffmpeg"
    missing=1
fi
[ "$missing" = 1 ] && fail

# --- 3. Local virtual environment in ./.venv ---
if [ ! -x "$VENV/bin/python" ]; then
    rm -rf "$VENV"
    if ! python3 -m venv "$VENV" >/dev/null 2>&1; then
        # No ensurepip (python3-venv not installed): make the venv without pip and
        # install into it with the system pip instead (pip >= 22.3 supports --python).
        rm -rf "$VENV"
        python3 -m venv --without-pip "$VENV" >/dev/null 2>&1
    fi
fi
if [ ! -x "$VENV/bin/python" ]; then
    say "[ERROR] Could not create the local Python environment ($VENV). Install venv support with:" \
        "[ERREUR] Impossible de créer l'environnement Python local ($VENV). Installez le support venv avec :"
    pkg_hint "python3-venv" "python3" "python"
    fail
fi

pip_install() {
    if "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
        "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check "$@"
    elif python3 -m pip --python "$VENV/bin/python" --version >/dev/null 2>&1; then
        python3 -m pip --python "$VENV/bin/python" install --quiet --disable-pip-version-check "$@"
    else
        say "[ERROR] pip is not available to install the Python packages. Install it with:" \
            "[ERREUR] pip n'est pas disponible pour installer les paquets Python. Installez-le avec :"
        pkg_hint "python3-venv python3-pip" "python3-pip" "python-pip"
        return 1
    fi
}

if ! "$VENV/bin/python" -c "$PY_IMPORTS" >/dev/null 2>&1; then
    pip_install "${PY_PACKAGES[@]}" || fail
fi

# sounddevice imports but raises OSError when the PortAudio library itself is missing
if ! err=$("$VENV/bin/python" -c "$PY_IMPORTS" 2>&1); then
    if echo "$err" | grep -qi portaudio; then
        say "[ERROR] The PortAudio library is missing. Install it with:" \
            "[ERREUR] La bibliothèque PortAudio est manquante. Installez-la avec :"
        pkg_hint "libportaudio2" "portaudio" "portaudio"
    else
        say "[ERROR] The Python packages could not be loaded:" "[ERREUR] Les paquets Python n'ont pas pu être chargés :"
        echo "$err" | tail -3
    fi
    fail
fi

say "\n================================================\n   DECODER LAUNCH IN PROGRESS... PLEASE WAIT.\n================================================\n" \
    "\n===========================================================\n   LANCEMENT DU DÉCODEUR EN COURS... VEUILLEZ PATIENTEZ.\n===========================================================\n"
say "IMPORTANT: You must keep this terminal open, otherwise the software will close!\n" \
    "IMPORTANT : Vous devez garder ce terminal ouvert, sinon le logiciel se fermera !\n"

# exec: the app replaces this script, so an in-app restart stays in this terminal
exec "$VENV/bin/python" app.py
