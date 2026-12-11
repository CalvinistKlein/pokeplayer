"""Central configuration for Pokemon LeafGreen AI on Surface Go + Remote P5000 Ollama.

CODE QUALITY NOTE:
- Runtime paths, model names, budgets, and intervals are centralized here with env overrides.
- Network defaults (`10.42.1.233:11434`) assume a local LAN Ollama server; override via
  `OLLAMA_HOST`, `OLLAMA_FALLBACK_HOST`, or `state/runtime_config.json` in other environments.
- Consider migrating runtime-mutable settings into a typed config dataclass/schema
  so `runtime_config.json` overrides and env vars share one validation path.
"""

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
ROUTE_PATH = STATE_DIR / "route.json"
AUTOSAVE_PATH = STATE_DIR / "autosave.ss1"

# Remote 16GB Quadro P5000 Ollama Server (Tailscale / LAN)
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://10.42.1.233:11434").rstrip("/")
OLLAMA_FALLBACK_HOST = os.environ.get("OLLAMA_FALLBACK_HOST", "http://10.42.1.233:11434").rstrip("/")
PLANNER_MODEL = os.environ.get("PLANNER_MODEL", "gemma4:12b")
EXECUTOR_MODEL = os.environ.get("EXECUTOR_MODEL", "gemma4:12b")
EMERGENCY_MODEL = os.environ.get("EMERGENCY_MODEL", "gemma4:12b")

# Keep context compact for fast prompt prefill on Pascal P5000 (no Tensor Cores)
PLANNER_NUM_CTX = 20480
EXECUTOR_NUM_CTX = 20480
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
STUCK_THRESHOLD_STEPS = 3
VISION_FALLBACK_STUCK_STEPS = 4
DOOR_BOUNCE_COOLDOWN_STEPS = 3
AUTOSAVE_EVERY_N_STEPS = 12

# Fresh-context brief, run journal, snapshot & metrics
JOURNAL_PATH = STATE_DIR / "journal.json"
SNAPSHOT_PATH = STATE_DIR / "game_snapshot.json"
LLM_METRICS_PATH = STATE_DIR / "llm_metrics.jsonl"
BRIEF_MODE = os.environ.get("BRIEF_MODE", "1").strip() not in ("0", "false", "False")
PLANNER_PROMPT_BUDGET = int(os.environ.get("PLANNER_PROMPT_BUDGET", "2600"))
EXECUTOR_PROMPT_BUDGET = int(os.environ.get("EXECUTOR_PROMPT_BUDGET", "2200"))
PLANNER_BACKSTOP_STEPS = int(os.environ.get("PLANNER_BACKSTOP_STEPS", "25"))
RUN_LOG_MAX_BYTES = int(os.environ.get("RUN_LOG_MAX_BYTES", "5000000"))
