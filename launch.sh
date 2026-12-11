#!/usr/bin/env bash
set -euo pipefail

export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-/run/user/1000/gdm/Xauthority}"

BASE="$(cd "$(dirname "$0")" && pwd)"
ROM="$BASE/roms/leafgreen.gba"

if [ ! -f "$ROM" ]; then
    echo "ERROR: ROM not found at $ROM"
    exit 1
fi

# Kill any previous emulator or HUD instance
pkill -f "$BASE/run.py" 2>/dev/null || true
pkill -x mgba-qt 2>/dev/null || true
sleep 0.4

mkdir -p "$BASE/state"
QT_ENABLE_HIGHDPI_SCALING=0 QT_SCALE_FACTOR=1 QT_FONT_DPI=96 \
    nohup python3 "$BASE/run.py" > "$BASE/state/hud.log" 2>&1 &
HUD_PID=$!

echo "Launched Pokemon LeafGreen AI Tabletop (PID $HUD_PID) in true fullscreen!"
echo "No Lua script loading required — mGBA is embedded directly."
