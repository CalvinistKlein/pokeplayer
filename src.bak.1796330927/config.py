"""Central configuration for Pokemon LeafGreen AI on Surface Go + Remote P5000 Ollama."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
ROM_PATH = BASE_DIR / "roms" / "leafgreen.gba"
LUA_BRIDGE_PATH = BASE_DIR / "lua" / "mgba_bridge.lua"
MILESTONES_PATH = BASE_DIR / "walkthrough" / "milestones.json"
STATE_DIR = BASE_DIR / "state"
SCREENSHOT_PATH = STATE_DIR / "latest_screen.png"
RUN_LOG_PATH = STATE_DIR / "run_log.jsonl"
PLAN_STATE_PATH = STATE_DIR / "plan_state.json"
WORLD_MEMORY_PATH = STATE_DIR / "world_memory.json"
RUNTIME_CONFIG_PATH = STATE_DIR / "runtime_config.json"
AUTOSAVE_PATH = STATE_DIR / "autosave.ss1"

# Remote 16GB Quadro P5000 Ollama Server (LAN / Tailscale)
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://thinkbox:11434").rstrip("/")
OLLAMA_FALLBACK_HOST = os.environ.get("OLLAMA_FALLBACK_HOST", "http://thinkbox:11434").rstrip("/")
PLANNER_MODEL = os.environ.get("PLANNER_MODEL", "gemma4:12b")
EXECUTOR_MODEL = os.environ.get("EXECUTOR_MODEL", "qwen3.5:4b")
EMERGENCY_MODEL = os.environ.get("EMERGENCY_MODEL", "qwen3.5:9b")

# Balanced multi-turn context on 16GB Quadro P5000 + RAM emergency model
PLANNER_NUM_CTX = 12288
EXECUTOR_NUM_CTX = 6144
EMERGENCY_NUM_CTX = 12288
OLLAMA_TIMEOUT_SEC = 90
EMERGENCY_TIMEOUT_SEC = 180
EMERGENCY_STUCK_STEPS = 5

# mGBA Lua TCP bridge (legacy fallback; primary mode uses embedded libmgba)
MGBA_HOST = "127.0.0.1"
MGBA_PORT = 8765
WEB_UI_HOST = "0.0.0.0"
WEB_UI_PORT = int(os.environ.get("WEB_UI_PORT", "8770"))

# Surface Go 1st Gen: 1800x1200 (3:2) — 4x Balanced Layout
SCREEN_W = 1800
SCREEN_H = 1200
GAME_W = 960   # 240 * 4
GAME_H = 640   # 160 * 4

# Agent loop & spatial memory tuning
EXECUTOR_INTERVAL_SEC = 0.45
PLANNER_EVERY_N_STEPS = 14
STUCK_THRESHOLD_STEPS = 4
VISION_FALLBACK_STUCK_STEPS = 3
DOOR_BOUNCE_COOLDOWN_STEPS = 3
AUTOSAVE_EVERY_N_STEPS = 12
AUTOSAVE_INTERVAL_SEC = 300
