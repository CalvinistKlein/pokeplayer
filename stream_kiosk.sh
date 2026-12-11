#!/bin/bash
# Kiosk launcher: start the headless streamer if it is not up, then show the page
# fullscreen in Firefox. Used by ~/.config/autostart on the display box.
set -uo pipefail
cd "$(dirname "$0")"

PORT="${WEB_STREAM_PORT:-8780}"
export WEB_STREAM_PORT="$PORT"

# Launched from SSH there is no DISPLAY; on the box's own autostart there is.
export DISPLAY="${DISPLAY:-:0}"
if [ -z "${XAUTHORITY:-}" ] && [ -f "$HOME/.Xauthority" ]; then
  export XAUTHORITY="$HOME/.Xauthority"
fi

if ! curl -sf -m 2 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then
  mkdir -p state
  nohup ./webstream.sh >> state/webstream.log 2>&1 &
fi

for _ in $(seq 1 40); do
  if curl -sf -m 1 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then break; fi
  sleep 1
done

POS="--window-position=1920,0"
MON_NAME="DVI-I-1"
if [ -f state/kiosk_monitor.txt ]; then
    read -r _NAME KX KY < state/kiosk_monitor.txt || true
    if [ -n "${KX:-}" ] && [ -n "${KY:-}" ]; then
        POS="--window-position=${KX},${KY}"
    fi
    if [ -n "${_NAME:-}" ]; then
        MON_NAME="$_NAME"
    fi
fi

# Firefox kiosk fullscreens wherever it likes and ignores --window-position, so the
# window is moved afterwards with wmctrl using the monitor's real xrandr offsets.
mon_geom() {
    xrandr --query 2>/dev/null | awk -v m="$MON_NAME" '
        $1 == m && $3 ~ /^[0-9]+x[0-9]+\+/ {
            split($3, a, "x"); w = a[1];
            split(a[2], b, "+"); h = b[1]; x = b[2]; y = b[3];
            printf "%s %s %s %s\n", x, y, w, h; exit
        }'
}

read -r MX MY MW MH <<EOF2
$(mon_geom)
EOF2
MX="${MX:-1920}"; MY="${MY:-0}"; MW="${MW:-1368}"; MH="${MH:-768}"

if command -v wmctrl >/dev/null 2>&1; then
    (
        for _ in $(seq 1 15); do
            sleep 2
            if wmctrl -r "LeafGreen" -e 0,"$MX","$MY","$MW","$MH" 2>/dev/null; then
                break
            fi
        done
    ) &
fi

exec firefox --kiosk "http://127.0.0.1:${PORT}/?kiosk=1"
