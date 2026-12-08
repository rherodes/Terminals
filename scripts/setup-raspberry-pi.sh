#!/usr/bin/env bash
# Ship Computer setup for Raspberry Pi OS (64-bit, Bookworm or newer).
#
#   ./scripts/setup-raspberry-pi.sh             interactive setup
#   ./scripts/setup-raspberry-pi.sh --yes       accept every default
#   ./scripts/setup-raspberry-pi.sh --dry-run   show what would be done, change nothing
#
# What it does, in order (each step is safe to run again):
#   1. Checks the system: 64-bit Raspberry Pi OS / Debian, Python 3.11+
#   2. Installs system packages: PortAudio, ALSA tools, Python venv
#   3. Creates a virtual environment in .venv and installs the app
#   4. Downloads the speech model and the voice
#   5. Optionally installs the Antonio display font (SIL Open Font License)
#   6. Finds USB microphones and speakers and saves them to config.toml
#   7. Optionally records and plays back a short test
#   8. Optionally links your Claude account (API key, stored privately)
#   9. Optionally starts the computer at boot, and the status display full screen
#
# Run it as your normal user, not with sudo; it asks for sudo only where needed.

set -euo pipefail

# ------------------------------------------------------------------ options --

ASSUME_YES=0
DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        -y|--yes) ASSUME_YES=1 ;;
        -n|--dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$REPO_DIR/.venv"
COMPUTER="$VENV/bin/computer"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/ship-computer"
CONFIG_FILE="$CONFIG_DIR/config.toml"
PORT=8047

# ------------------------------------------------------------------ helpers --

if [ -t 1 ]; then
    ORANGE=$'\e[38;5;214m'; LAV=$'\e[38;5;183m'; RED=$'\e[38;5;203m'; GREEN=$'\e[38;5;150m'; OFF=$'\e[0m'
else
    ORANGE=""; LAV=""; RED=""; GREEN=""; OFF=""
fi
STEP=0
step() { STEP=$((STEP + 1)); printf '\n%s== %02d  %s%s\n' "$ORANGE" "$STEP" "$*" "$OFF"; }
info() { printf '   %s\n' "$*"; }
ok()   { printf '   %s%s%s\n' "$GREEN" "$*" "$OFF"; }
warn() { printf '   %s%s%s\n' "$LAV" "$*" "$OFF"; }
die()  { printf '\n%sSetup stopped: %s%s\n' "$RED" "$*" "$OFF" >&2; exit 1; }

# run CMD...: run a command, or just print it in --dry-run mode.
run() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '   %s[dry run]%s %s\n' "$LAV" "$OFF" "$*"
    else
        "$@"
    fi
}

# ask "Question" default(y|n): returns 0 for yes.
ask() {
    local question="$1" default="${2:-y}" reply hint
    if [ "$ASSUME_YES" = 1 ] || [ ! -t 0 ]; then
        [ "$default" = y ]
        return
    fi
    hint=$([ "$default" = y ] && echo "Y/n" || echo "y/N")
    read -r -p "   $question [$hint] " reply || reply=""
    reply="${reply:-$default}"
    [[ "$reply" =~ ^[Yy] ]]
}

# write_file PATH MODE: write stdin to PATH (or show it in --dry-run mode).
write_file() {
    local path="$1" mode="${2:-644}" content
    content="$(cat)"
    if [ "$DRY_RUN" = 1 ]; then
        printf '   %s[dry run]%s would write %s:\n' "$LAV" "$OFF" "$path"
        printf '%s\n' "$content" | sed 's/^/      | /'
    else
        mkdir -p "$(dirname "$path")"
        printf '%s\n' "$content" > "$path"
        chmod "$mode" "$path"
    fi
}

[ "$(id -u)" -ne 0 ] || die "run this as your normal user, not as root or with sudo."

cat <<EOF
${ORANGE}
  ███ SHIP COMPUTER ███  Raspberry Pi setup
${OFF}  Repository: $REPO_DIR
EOF
[ "$DRY_RUN" = 1 ] && warn "Dry run: nothing will be changed."

# ------------------------------------------------------------ 1. the system --

step "Checking this system"

MODEL=""
[ -r /proc/device-tree/model ] && MODEL="$(tr -d '\0' < /proc/device-tree/model)"
if [[ "$MODEL" == *"Raspberry Pi"* ]]; then
    ok "$MODEL"
    case "$MODEL" in
        *"Pi 5"*|*"Pi 4"*|*"Compute Module 4"*|*"Compute Module 5"*) ;;
        *) warn "This model may be too slow. A Raspberry Pi 4 or 5 is recommended." ;;
    esac
else
    warn "This does not look like a Raspberry Pi. Continuing; the steps also suit Debian."
fi

# shellcheck disable=SC1091
. /etc/os-release 2>/dev/null || die "cannot read /etc/os-release."
case "${ID:-}:${ID_LIKE:-}" in
    *debian*|*raspbian*) ok "${PRETTY_NAME:-$ID}" ;;
    *) die "this script is for Raspberry Pi OS or Debian (found ${PRETTY_NAME:-unknown})." ;;
esac

ARCH="$(dpkg --print-architecture)"
# A 32-bit OS can run on a 64-bit kernel, so check the userland, not uname.
[ "$ARCH" = arm64 ] || [ "$ARCH" = amd64 ] || die "this is a 32-bit ($ARCH) system.
   The voice engine needs 64-bit. Reinstall with 'Raspberry Pi OS (64-bit)' using Raspberry Pi Imager."
ok "64-bit ($ARCH)"

command -v python3 >/dev/null || die "python3 is not installed."
PYVER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
    || die "Python $PYVER is too old; 3.11 or newer is needed (Raspberry Pi OS Bookworm has 3.11)."
ok "Python $PYVER"

MEM_MB=$(awk '/MemTotal/ {print int($2 / 1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 1800 ]; then
    warn "${MEM_MB} MB of memory. 2 GB or more is recommended; consider voice = \"en_US-ryan-low\"."
else
    ok "${MEM_MB} MB of memory"
fi

FREE_MB=$(df -Pm "$REPO_DIR" | awk 'NR==2 {print $4}')
[ "$FREE_MB" -ge 1200 ] || die "only ${FREE_MB} MB free on this disk; about 1.2 GB is needed."
ok "${FREE_MB} MB free disk space"

DESKTOP=0
if systemctl --user is-active --quiet pipewire.service 2>/dev/null \
    || pgrep -x pipewire >/dev/null 2>&1 \
    || [ -n "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ]; then
    DESKTOP=1
    ok "Desktop with PipeWire sound"
else
    info "No desktop detected (Raspberry Pi OS Lite): audio goes directly through ALSA."
fi

# ------------------------------------------------------- 2. system packages --

step "Installing system packages"
PKGS=(python3-venv python3-dev libportaudio2 alsa-utils fontconfig curl)
MISSING=()
for p in "${PKGS[@]}"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || MISSING+=("$p")
done
if [ "${#MISSING[@]}" -eq 0 ]; then
    ok "Already installed: ${PKGS[*]}"
else
    info "Installing: ${MISSING[*]}"
    run sudo apt-get update -qq
    run sudo apt-get install -y -qq "${MISSING[@]}"
fi

AUDIO_GROUP_ADDED=0
if ! id -nG "$USER" 2>/dev/null | grep -qw audio; then
    info "Adding $USER to the 'audio' group (takes effect after you log in again)."
    run sudo usermod -aG audio "$USER"
    AUDIO_GROUP_ADDED=1
fi

# ----------------------------------------------------------------- 3. app --

step "Installing Ship Computer into $VENV"
if [ ! -x "$VENV/bin/python" ]; then
    run python3 -m venv "$VENV"
fi
run "$VENV/bin/pip" install --quiet --upgrade pip
run "$VENV/bin/pip" install --quiet -e "$REPO_DIR"
[ "$DRY_RUN" = 1 ] || ok "Installed: $("$VENV/bin/pip" show ship-computer 2>/dev/null | awk '/^Version/ {print "version " $2}')"

# --------------------------------------------------------------- 4. models --

step "Downloading the speech model and voice (about 100 MB, one time)"
if [ "$DRY_RUN" = 1 ]; then
    run "$VENV/bin/python" -c "...download the Vosk speech model and Piper voice..."
else
    "$VENV/bin/python" - <<'PY'
from ship_computer.config import DATA_DIR, load_settings
from ship_computer.listener import ensure_vosk_model
from ship_computer.voice import resolve_style
from piper_tts.download_voices import download_voice

s = load_settings()
print("   Speech model:", ensure_vosk_model(s.vosk_model).name)
voices = DATA_DIR / "voices"
voices.mkdir(parents=True, exist_ok=True)
names = {resolve_style(s)[1]}
for style in ("officer", "ship"):  # both personas' voices, so switching works offline
    s.voice_style = style
    names.add(resolve_style(s)[1])
for name in sorted(names):
    if not (voices / f"{name}.onnx").exists():
        download_voice(name, voices)
    print("   Voice:", name)
PY
    ok "Models ready"
fi

# ----------------------------------------------------------------- 5. font --

step "Display font"
FONT_DIR="$HOME/.local/share/fonts"
FONT_FILE="$FONT_DIR/Antonio[wght].ttf"
if [ -f "$FONT_FILE" ] || fc-list 2>/dev/null | grep -qi antonio; then
    ok "Antonio is already installed"
elif ask "Install the Antonio font (open source) so the status display looks right?" y; then
    run mkdir -p "$FONT_DIR"
    if run curl -fsSL -o "$FONT_FILE" "https://github.com/google/fonts/raw/main/ofl/antonio/Antonio%5Bwght%5D.ttf"; then
        run fc-cache -f "$FONT_DIR" >/dev/null
        ok "Antonio installed"
    else
        warn "Could not download the font; the display will use a standard font."
    fi
fi

# --------------------------------------------------------------- 6. audio --

step "Finding USB microphones and speakers"
if [ "$DRY_RUN" = 0 ]; then
    info "Recording devices:"; arecord -l 2>/dev/null | grep '^card' | sed 's/^/     /' || info "     (none)"
    info "Playback devices:";  aplay -l 2>/dev/null | grep '^card' | sed 's/^/     /' || info "     (none)"
fi

if [ "$DESKTOP" = 1 ]; then
    info "With a desktop, sound goes through PipeWire. Choose your USB microphone and"
    info "speaker in the taskbar's volume menu (right-click it); the app follows those choices."
elif [ "$DRY_RUN" = 1 ]; then
    run "$VENV/bin/python" -c "...find USB audio devices and save them to $CONFIG_FILE..."
else
    # On Lite there is no sound server, and the default device is usually the Pi's own
    # headphone jack, so name the USB devices in config.toml.
    "$VENV/bin/python" - "$CONFIG_FILE" <<'PY'
import re, sys
from pathlib import Path
import sounddevice as sd

config = Path(sys.argv[1])
text = config.read_text() if config.exists() else ""
devices = sd.query_devices()

def usb(kind):
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    for d in devices:
        if d[key] > 0 and "usb" in d["name"].lower():
            # Drop "(hw:2,0)": card numbers can change between boots; the name does not.
            return re.sub(r"\s*\(hw:\d+,\d+\)\s*$", "", d["name"])
    return None

lines = []
for kind in ("input", "output"):
    key = f"{kind}_device"
    found = usb(kind)
    if re.search(rf"^\s*{key}\s*=", text, re.M):
        print(f"   {key} is already set in {config}; leaving it.")
    elif found:
        lines.append(f'{key} = "{found}"')
        print(f"   USB {kind}: {found}")
    else:
        print(f"   No USB {kind} device found; the system default will be used.")
if lines:
    config.parent.mkdir(parents=True, exist_ok=True)
    with config.open("a") as f:
        f.write(("\n" if text and not text.endswith("\n") else "") + "\n".join(lines) + "\n")
    print(f"   Saved to {config}")
PY
fi

# ---------------------------------------------------------- 7. sound test --

step "Sound test"
if [ "$DRY_RUN" = 0 ] && ask "Record 4 seconds from the microphone and play it back?" n; then
    TMP_WAV="$(mktemp --suffix=.wav)"
    info "Recording... say something."
    if arecord -q -d 4 -f S16_LE -r 16000 -c 1 "$TMP_WAV" && aplay -q "$TMP_WAV"; then
        if ask "Did you hear yourself?" y; then
            ok "Microphone and speaker work"
        else
            warn "Check the devices with:  $COMPUTER devices   and set them in $CONFIG_FILE"
        fi
    else
        warn "The test failed. Check the devices with:  $COMPUTER devices"
    fi
    rm -f "$TMP_WAV"
fi
if [ "$DRY_RUN" = 0 ] && ask "Play a sample of the computer's voice?" y; then
    "$COMPUTER" say "Setup is proceeding normally. All systems are functioning within normal parameters." \
        || warn "Could not play the voice; check the speaker setting."
fi

# ------------------------------------------------------- 8. Claude account --

step "Claude account"
if [ "$DRY_RUN" = 0 ] && "$COMPUTER" status >/dev/null 2>&1; then
    ok "Already linked: $("$COMPUTER" status 2>&1 | tail -1)"
elif [ "$DRY_RUN" = 1 ]; then
    run "$COMPUTER" link --api-key --file
elif [ "$ASSUME_YES" = 0 ] && [ -t 0 ] && ask "Link a Claude account now with an API key?" y; then
    info "Apps like this use a Claude Console account (platform.claude.com), billed per use."
    info "The key is stored in $CONFIG_DIR/api-key, readable only by you, so it works at boot."
    "$COMPUTER" link --api-key --file || warn "Not linked yet. Later, run:  $COMPUTER link --api-key --file"
else
    warn "Not linked. Later, run:  $COMPUTER link --api-key --file"
fi

# --------------------------------------------------------- 9. at startup --

step "Starting automatically"
SERVICE="$HOME/.config/systemd/user/ship-computer.service"
if ask "Start the computer automatically at boot?" y; then
    write_file "$SERVICE" 644 <<EOF
[Unit]
Description=Ship Computer voice assistant
After=pipewire.service sound.target
Wants=pipewire.service

[Service]
ExecStart=$COMPUTER run --no-browser
WorkingDirectory=$REPO_DIR
Restart=on-failure
RestartSec=30
# Let the network and sound devices come up after boot.
ExecStartPre=/bin/sleep 5

[Install]
WantedBy=default.target
EOF
    run systemctl --user daemon-reload
    run systemctl --user enable ship-computer.service
    # Linger: start the user's services at boot, before (or without) a login.
    run sudo loginctl enable-linger "$USER"
    ok "Service installed. Manage it with:  systemctl --user {start|stop|status} ship-computer"
    info "Logs:  journalctl --user -u ship-computer -f"
    if [ "$DESKTOP" = 0 ]; then
        info "The status display is at http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/ only if"
        info "display_host = \"0.0.0.0\" is set in $CONFIG_FILE (then anyone on your network can see it)."
    fi
fi

if [ "$DESKTOP" = 1 ] && ask "Show the status display full screen when the desktop starts?" y; then
    BROWSER="$(command -v chromium-browser || command -v chromium || true)"
    if [ -z "$BROWSER" ]; then
        warn "Chromium is not installed (sudo apt install chromium); skipping."
    else
        write_file "$HOME/.local/bin/ship-computer-kiosk" 755 <<EOF
#!/bin/sh
# Wait for the computer's status display, then show it full screen.
i=0
until curl -fs -o /dev/null http://127.0.0.1:$PORT/state; do
    i=\$((i + 1)); [ \$i -gt 90 ] && exit 1; sleep 2
done
exec "$BROWSER" --kiosk --noerrdialogs --disable-infobars --no-first-run \\
    --password-store=basic --app=http://127.0.0.1:$PORT/
EOF
        write_file "$HOME/.config/autostart/ship-computer-kiosk.desktop" 644 <<EOF
[Desktop Entry]
Type=Application
Name=Ship Computer status display
Exec=$HOME/.local/bin/ship-computer-kiosk
X-GNOME-Autostart-enabled=true
EOF
        ok "The status display will open full screen at login. Press Alt+F4 to close it."
        info "For a dedicated panel, turn on desktop auto-login: sudo raspi-config > System Options > Boot / Auto Login."
    fi
fi

# ----------------------------------------------------------------- done --

cat <<EOF

${ORANGE}== Setup complete${OFF}
   Run it now:          $COMPUTER
   Preview the display: $COMPUTER display
   Settings:            $CONFIG_FILE
   Check the link:      $COMPUTER status
EOF
if [ "$AUDIO_GROUP_ADDED" = 1 ] && [ "$DRY_RUN" = 0 ]; then
    warn "Log out and back in (or reboot) so the audio group change takes effect."
fi
