#!/bin/bash
# Headless streamer launcher. Runs the emulator and the agent on THIS box and
# publishes the page on WEB_STREAM_PORT.
#
#   ./webstream.sh                 # agent active
#   WEB_STREAM_PAUSED=1 ./webstream.sh   # render only
#   WEB_STREAM_PORT=9000 ./webstream.sh
set -euo pipefail
cd "$(dirname "$0")"

export OLLAMA_HOST="${OLLAMA_HOST:-http://10.42.1.233:11434}"
export PLANNER_MODEL="${PLANNER_MODEL:-gemma4:12b}"
export EXECUTOR_MODEL="${EXECUTOR_MODEL:-gemma4:12b}"
export EMERGENCY_MODEL="${EMERGENCY_MODEL:-gemma4:12b}"
export WEB_STREAM_PORT="${WEB_STREAM_PORT:-8780}"
export DISPLAY="${DISPLAY:-:0}"

exec /usr/bin/python3 webstream.py
