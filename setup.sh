#!/usr/bin/env bash
set -euo pipefail

BASE="$(cd "$(dirname "$0")" && pwd)"
echo "Setting up Pokemon LeafGreen AI in $BASE..."

if command -v apk >/dev/null 2>&1; then
    echo "Alpine Linux detected — installing dependencies via apk..."
    sudo apk add --no-cache bash python3 py3-qt6 py3-requests py3-pillow mgba || {
        echo "Note: ensure Alpine 'community' repository is enabled in /etc/apk/repositories."
        exit 1
    }
elif command -v apt-get >/dev/null 2>&1; then
    echo "Debian/Ubuntu detected — installing dependencies via apt..."
    sudo apt-get update
    if apt-cache show libmgba0.10t64 >/dev/null 2>&1; then
        sudo apt-get install -y libmgba0.10t64 python3-pyqt6 python3-requests python3-pil
    else
        sudo apt-get install -y libmgba0.10 python3-pyqt6 python3-requests python3-pil
    fi
else
    echo "Unknown package manager. Install libmgba 0.10.x manually, then:"
    python3 -m pip install --user -r "$BASE/requirements.txt"
fi

if ! ldconfig -p 2>/dev/null | grep -q libmgba && [ ! -e /usr/lib/libmgba.so ] && [ ! -e /usr/lib/libmgba.so.0.10 ] && [ ! -e /usr/lib/x86_64-linux-gnu/libmgba.so.0.10.2 ]; then
    echo "WARNING: libmgba shared library not found in standard paths!"
fi

if [ ! -f "$BASE/roms/leafgreen.gba" ]; then
    echo "WARNING: ROM missing at $BASE/roms/leafgreen.gba"
fi

mkdir -p "$BASE/state"
chmod +x "$BASE/launch.sh" "$BASE/run.py"

# Install XDG autostart (works on Alpine X11 desktops and Ubuntu/Debian)
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
mkdir -p "$AUTOSTART_DIR"
cat > "$AUTOSTART_DIR/pokemon-leafgreen-ai.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Pokemon LeafGreen AI
Exec=$BASE/launch.sh
Path=$BASE
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
echo "Installed XDG autostart at $AUTOSTART_DIR/pokemon-leafgreen-ai.desktop"

# Install systemd user service if systemd is active
if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/pokemon-leafgreen-ai.service" <<EOF
[Unit]
Description=Pokemon LeafGreen AI Tabletop HUD
After=graphical-session.target

[Service]
Type=simple
WorkingDirectory=$BASE
Environment=DISPLAY=:0
Environment=QT_ENABLE_HIGHDPI_SCALING=0
Environment=QT_SCALE_FACTOR=1
Environment=QT_FONT_DPI=96
ExecStart=/usr/bin/python3 $BASE/run.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable pokemon-leafgreen-ai.service
    echo "Enabled systemd user service: pokemon-leafgreen-ai.service"
fi

echo ""
echo "Setup complete!"
echo "1. Start now: $BASE/launch.sh"
echo "2. Open Web UI on port 8770 to enter Player & Rival names and configure display/Ollama."
