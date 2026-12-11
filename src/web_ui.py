"""Lightweight stdlib web UI for reviewing JSON state, plan flowchart, editing steps, and sending nudges."""

from __future__ import annotations

import datetime
import json
import os
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

from . import config

WEB_HINT_PATH = config.STATE_DIR / "web_hint.txt"
WEB_CTRL_PATH = config.STATE_DIR / "web_control.txt"

_FRAME_LOCK = threading.Lock()
_LATEST_FRAME_PNG: bytes = b""
_FEED_LOCK = threading.Lock()
_LIVE_FEED: deque[Dict[str, str]] = deque(maxlen=60)


def add_live_feed_entry(tag: str, title: str, detail: str = "") -> None:
    """Append a live HUD log entry to the in-memory feed for the Web UI."""
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    with _FEED_LOCK:
        _LIVE_FEED.append({"ts": ts, "tag": tag, "title": title, "detail": detail})


def get_live_feed() -> List[Dict[str, str]]:
    with _FEED_LOCK:
        return list(_LIVE_FEED)


def set_latest_frame_png(png_bytes: bytes) -> None:
    """Store latest GBA frame PNG bytes in memory for /api/screen.png."""
    global _LATEST_FRAME_PNG
    if png_bytes:
        with _FRAME_LOCK:
            _LATEST_FRAME_PNG = png_bytes


def get_latest_frame_png() -> bytes:
    with _FRAME_LOCK:
        return _LATEST_FRAME_PNG


def write_web_control(cmd: str) -> None:
    """Write a remote HUD control command (pause, resume, step, replan, save, load)."""
    clean = cmd.strip().lower()
    if clean not in {"pause", "resume", "step", "replan", "save", "load"}:
        return
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WEB_CTRL_PATH.with_suffix(".txt.tmp")
    tmp.write_text(clean, encoding="utf-8")
    os.replace(tmp, WEB_CTRL_PATH)


def _read_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _read_recent_jsonl(path: Path, limit: int = 25) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        out = []
        for ln in lines[-limit:]:
            ln = ln.strip()
            if ln:
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
        return out
    except OSError:
        return []


def _read_recent_errors(path: Path, limit: int = 12) -> List[str]:
    if not path.exists():
        return []
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if "[ERR]" in ln]
        return lines[-limit:]
    except OSError:
        return []




def _summarize_llm_metrics(path: Path) -> Dict[str, Any]:
    rows = _read_recent_jsonl(path, limit=80)
    last_planner = None
    last_exec = None
    trunc_count = 0
    p_m = config.PLANNER_MODEL.lower()
    for r in rows:
        if r.get("truncated"):
            trunc_count += 1
        mname = str(r.get("model", "")).lower()
        if p_m in mname:
            last_planner = r
        else:
            last_exec = r
    return {
        "planner": last_planner,
        "executor": last_exec,
        "last": rows[-1] if rows else None,
        "truncations_recent": trunc_count,
        "samples": len(rows),
    }

def build_api_state() -> Dict[str, Any]:
    """Collect current plan, world memory, milestones, runtime settings, and recent logs for the web UI."""
    rt = _read_json_safe(config.RUNTIME_CONFIG_PATH, {})
    if not isinstance(rt, dict):
        rt = {}
    return {
        "plan": _read_json_safe(config.PLAN_STATE_PATH, {}),
        "world_memory": _read_json_safe(config.WORLD_MEMORY_PATH, {"maps": {}}),
        "milestones": _read_json_safe(config.MILESTONES_PATH, {}),
        "settings": {
            "ollama_host": str(rt.get("ollama_host") or config.OLLAMA_HOST),
            "planner_model": str(rt.get("planner_model") or config.PLANNER_MODEL),
            "executor_model": str(rt.get("executor_model") or config.EXECUTOR_MODEL),
            "emergency_model": str(rt.get("emergency_model") or config.EMERGENCY_MODEL),
            "player_name": str(rt.get("player_name") or "Hugo"),
            "rival_name": str(rt.get("rival_name") or "Clank"),
            "names_confirmed": bool(rt.get("names_confirmed", False)),
            "display_mode": str(rt.get("display_mode") or "hud_primary_game_ext"),
        },
        "screens": _read_json_safe(config.STATE_DIR / "screens.json", []),
        "has_save": config.AUTOSAVE_PATH.exists(),
        "live_feed": get_live_feed(),
        "journal": _read_json_safe(config.JOURNAL_PATH, {}),
        "snapshot": _read_json_safe(config.SNAPSHOT_PATH, {}),
        "llm_metrics": _summarize_llm_metrics(config.LLM_METRICS_PATH),
        "recent_logs": _read_recent_jsonl(config.RUN_LOG_PATH, limit=25),
        "errors": _read_recent_errors(config.STATE_DIR / "hud.log", limit=12),
    }


def save_settings_from_api(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and atomically write runtime_config.json (Ollama host, models, and trainer names)."""
    cur = _read_json_safe(config.RUNTIME_CONFIG_PATH, {})
    if not isinstance(cur, dict):
        cur = {}
    host = str(payload.get("ollama_host", cur.get("ollama_host", config.OLLAMA_HOST))).strip().rstrip("/")
    if host and not host.startswith(("http://", "https://")):
        host = f"http://{host}"
    pn = "".join(ch for ch in str(payload.get("player_name", cur.get("player_name", "Hugo"))) if ch.isalpha())[:7]
    rn = "".join(ch for ch in str(payload.get("rival_name", cur.get("rival_name", "Clank"))) if ch.isalpha())[:7]
    updated = {
        "ollama_host": host or config.OLLAMA_HOST,
        "planner_model": str(payload.get("planner_model", cur.get("planner_model", config.PLANNER_MODEL))).strip() or config.PLANNER_MODEL,
        "executor_model": str(payload.get("executor_model", cur.get("executor_model", config.EXECUTOR_MODEL))).strip() or config.EXECUTOR_MODEL,
        "emergency_model": str(payload.get("emergency_model", cur.get("emergency_model", config.EMERGENCY_MODEL))).strip() or config.EMERGENCY_MODEL,
        "player_name": pn or "Hugo",
        "rival_name": rn or "Clank",
        "names_confirmed": bool(payload.get("names_confirmed", cur.get("names_confirmed", False))),
        "display_mode": str(payload.get("display_mode", cur.get("display_mode", "hud_primary_game_ext"))),
    }
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = config.RUNTIME_CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    os.replace(tmp, config.RUNTIME_CONFIG_PATH)
    return updated


def save_plan_from_api(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and atomically write updated plan_state.json."""
    cur = _read_json_safe(config.PLAN_STATE_PATH, {})
    if not isinstance(cur, dict):
        cur = {}

    checklist_in = payload.get("checklist", cur.get("checklist", []))
    checklist: List[Dict[str, Any]] = []
    if isinstance(checklist_in, list):
        for item in checklist_in[:16]:
            if isinstance(item, dict) and str(item.get("task", "")).strip():
                checklist.append({
                    "task": str(item["task"]).strip(),
                    "done": bool(item.get("done", False)),
                })

    updated = {
        "milestone_id": str(payload.get("milestone_id", cur.get("milestone_id", "01_viridian_forest_to_brock"))),
        "milestone_title": str(payload.get("milestone_title", cur.get("milestone_title", ""))),
        "objective": str(payload.get("objective", cur.get("objective", ""))).strip(),
        "checklist": checklist,
        "tactical_advice": str(payload.get("tactical_advice", cur.get("tactical_advice", ""))).strip(),
        "reasoning": str(payload.get("reasoning", cur.get("reasoning", "Edited via Web UI"))).strip(),
        "updated_at": float(payload.get("updated_at", cur.get("updated_at", 0.0))),
    }
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = config.PLAN_STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    os.replace(tmp, config.PLAN_STATE_PATH)
    return updated


def write_web_nudge(text: str) -> None:
    """Persist a user nudge so AgentWorker picks it up on the next tick."""
    clean = text.strip()
    if not clean:
        return
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WEB_HINT_PATH.with_suffix(".txt.tmp")
    tmp.write_text(clean, encoding="utf-8")
    os.replace(tmp, WEB_HINT_PATH)


HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pokemon LeafGreen AI — Plan Flowchart & JSON Inspector</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #e2e8f0;
    --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { touch-action: manipulation; }
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }
  header { padding: 14px 18px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }
  h1 { margin: 0; font-size: 18px; color: var(--accent); }
  .status { font-size: 13px; color: var(--muted); }
  .bdg-wrap { display: inline-flex; align-items: center; gap: 5px; margin-left: 10px; }
  .bdg { padding: 1px 7px; border-radius: 10px; font-size: 12px; font-weight: 600; }
  .bdg.on { background: #3a2f0b; color: #f2cc60; border: 1px solid #d29922; }
  .bdg.none { color: var(--muted); }
  .party-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px; margin-top: 10px; }
  .pm-card { background: #0b1220; border: 1px solid var(--border); border-radius: 6px; padding: 6px 8px; font-size: 12px; }
  .pm-top { display: flex; justify-content: space-between; font-weight: 600; }
  .pm-bar { height: 6px; background: #1e293b; border-radius: 4px; overflow: hidden; margin-top: 4px; }
  .pm-bar i { display: block; height: 100%; }
  .grid { display: grid; grid-template-columns: 1.1fr 1fr; gap: 16px; padding: 14px; max-width: 1500px; margin: 0 auto; }
  @media (max-width: 1024px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }
  .card h2 { margin: 0 0 10px; font-size: 15px; color: var(--accent); display: flex; justify-content: space-between; align-items: center; }
  .flow { display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 6px 0; }
  .node { width: 100%; max-width: 520px; padding: 12px 14px; border-radius: 8px; border: 1px solid var(--border); background: #0f172a; font-size: 14px; }
  .node.milestone { border-color: var(--accent); text-align: center; font-weight: 600; }
  .node.done { border-color: var(--ok); color: #bbf7d0; }
  .node.active { border-color: var(--warn); background: #1c1917; }
  .arrow { color: var(--muted); font-size: 14px; line-height: 1; }
  label { display: block; font-size: 13px; color: var(--muted); margin: 10px 0 4px; }
  input[type=text], textarea, select { width: 100%; min-height: 44px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: #0f172a; color: var(--text); font-size: 15px; }
  input[type=checkbox] { width: 24px; height: 24px; accent-color: var(--ok); flex-shrink: 0; }
  textarea { min-height: 72px; resize: vertical; }
  .step-row { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; }
  .step-row input[type=text] { flex: 1; }
  button { min-height: 44px; min-width: 44px; background: #2563eb; color: #fff; border: 0; border-radius: 8px; padding: 10px 14px; font-size: 14px; cursor: pointer; font-weight: 600; touch-action: manipulation; }
  button:active { transform: scale(0.97); }
  button:hover { opacity: 0.92; }
  button.sec { background: #334155; }
  button.ok { background: #16a34a; }
  button.del { background: #dc2626; }
  .row { display: flex; gap: 10px; margin-top: 10px; flex-wrap: wrap; align-items: center; }
  .ctrl-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 14px; }
  .tabs { display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
  .tabs button.active { background: var(--accent); color: #0f172a; }
  pre { background: #0b1120; border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-size: 12px; overflow: auto; max-height: 440px; margin: 0; white-space: pre-wrap; word-break: break-word; }
  .feed-box { background: #0b1120; border: 1px solid var(--border); border-radius: 8px; padding: 10px; max-height: 260px; overflow-y: auto; font-family: ui-monospace, monospace; font-size: 12px; line-height: 1.45; }
  .feed-item { padding: 4px 0; border-bottom: 1px solid #1e293b; }
  .feed-item:last-child { border-bottom: 0; }
  .tag-PLAN { color: #e879f9; font-weight: 700; }
  .tag-ACT { color: #4ade80; font-weight: 700; }
  .tag-ERR { color: #f87171; font-weight: 700; }
  .tag-HINT { color: #facc15; font-weight: 700; }
  .tag-SYS { color: #94a3b8; font-weight: 700; }
  @media (max-width: 640px) {
    body { overflow-x: hidden; }
    .grid { padding: 10px; gap: 12px; }
    .card { padding: 12px; }
    h1 { font-size: 16px; }
    input[type=text], textarea, select { font-size: 16px; }
    .ctrl-grid { grid-template-columns: repeat(2, 1fr); }
    .step-row { flex-wrap: wrap; background: #0b1120; padding: 8px; border-radius: 8px; border: 1px solid var(--border); }
    .step-row input[type=text] { min-width: calc(100% - 36px); }
  }
  .toast { font-size: 12px; color: var(--ok); }
  .map-graph { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .map-chip { font-size: 12px; padding: 5px 8px; border-radius: 6px; border: 1px solid var(--border); background: #0f172a; }
  .map-chip.cur { border-color: var(--ok); color: #86efac; font-weight: 600; }
  #tkbox { position:fixed; top:10px; right:14px; z-index:99; display:flex; gap:10px;
           align-items:center; background:#0f172a; border:1px solid var(--border);
           border-radius:999px; padding:6px 12px; }
  .tk-switch { position:relative; display:inline-block; width:42px; height:21px; }
  .tk-switch input { opacity:0; width:0; height:0; }
  .tk-slider { position:absolute; inset:0; background:#1e293b; border-radius:21px;
               cursor:pointer; transition:background .15s; }
  .tk-slider:before { content:""; position:absolute; width:15px; height:15px; left:3px; top:3px;
                      background:#94a3b8; border-radius:50%; transition:transform .15s, background .15s; }
  .tk-switch input:checked + .tk-slider { background:#16a34a; }
  .tk-switch input:checked + .tk-slider:before { transform:translateX(21px); background:#f8fafc; }
</style>
</head>
<body>
<div id="tkbox">
  <label class="tk-switch" title="keyboard takeover">
    <input type="checkbox" id="tkToggle">
    <span class="tk-slider"></span>
  </label>
</div>
<header>
  <h1>Pokemon LeafGreen AI — Flowchart &amp; Control</h1>
  <div class="status"><span id="statusLine">Loading...</span><span id="badgeBar" class="bdg-wrap"></span></div>
</header>

<div id="setupBanner" style="display:none;max-width:1500px;margin:14px auto 0;padding:0 16px;">
  <div class="card" style="border-color:var(--warn);background:#1c1917;">
    <h2 style="color:var(--warn);">New Game Setup — Enter Player &amp; Rival Names Before AI Begins</h2>
    <div class="row" style="margin-top:6px;">
      <div style="flex:1;min-width:160px;">
        <label style="margin-top:0;">Player Name (max 7 letters)</label>
        <input type="text" id="playerNameInput" maxlength="7" placeholder="Hugo">
      </div>
      <div style="flex:1;min-width:160px;">
        <label style="margin-top:0;">Rival Name (max 7 letters)</label>
        <input type="text" id="rivalNameInput" maxlength="7" placeholder="Clank">
      </div>
      <button class="ok" style="align-self:flex-end;padding:9px 16px;" onclick="confirmNames()">Confirm Names &amp; Begin AI</button>
    </div>
  </div>
</div>

<div class="grid">
  <div class="card">
    <h2>Live GBA Screen &amp; Remote Controls</h2>
    <div style="text-align:center;background:#000;border-radius:8px;padding:6px;margin-bottom:10px;">
      <img id="liveScreen" src="/api/screen.png" alt="Live GBA Screen" style="width:100%;max-width:480px;image-rendering:pixelated;border-radius:4px;">
    </div>
    <div class="ctrl-grid">
      <button class="sec" onclick="sendCtrl('pause')">⏸ Pause</button>
      <button class="ok" onclick="sendCtrl('resume')">▶ Resume</button>
      <button onclick="sendCtrl('step')">Step</button>
      <button onclick="sendCtrl('replan')">Replan</button>
      <button class="sec" onclick="sendCtrl('save')">Save</button>
      <button class="sec" onclick="sendCtrl('load')">Load</button>
      <button id="uiTkBtn" onclick="toggleUiTakeover()">Takeover: OFF</button>
    </div>
    <div id="llmTokensBar" style="margin:10px 0 4px;padding:7px 10px;border-radius:6px;background:#0f172a;border:1px solid var(--border);font-size:12px;color:#93c5fd;">LLM Tokens: --</div>
    <h2>Live AI Feed</h2>
    <div class="feed-box" id="liveFeed">Waiting for AI events...</div>
    <h2 style="margin-top:14px;">Plan Flowchart <span class="toast" id="flowHint"></span></h2>
    <div class="flow" id="flowchart"></div>
    <h2 style="margin-top:16px;">World Map Connections</h2>
    <div class="map-graph" id="mapGraph"></div>
  </div>

  <div class="card">
    <h2>Edit Plan Steps &amp; Send Nudge</h2>
    <label>Objective</label>
    <input type="text" id="objInput">
    <label>Tactical Advice</label>
    <textarea id="advInput"></textarea>
    <label>Checklist Steps (Reorder, Toggle, Add, Remove)</label>
    <div id="stepsList"></div>
    <div class="row">
      <input type="text" id="newStepInput" placeholder="New step task..." style="flex:1;">
      <button class="sec" onclick="addStep()">+ Add Step</button>
      <button class="ok" onclick="savePlan()">Save Plan</button>
    </div>
    <hr style="border:0;border-top:1px solid var(--border);margin:14px 0;">
    <label>Send Live Nudge / Hint (triggers immediate replan)</label>
    <div class="row" style="margin-top:4px;">
      <input type="text" id="nudgeInput" placeholder="e.g. Enter ViridianForest_NorthEntrance and head to Pewter Gym" style="flex:1;">
      <button onclick="sendNudge()">Send Nudge</button>
    </div>
    <hr style="border:0;border-top:1px solid var(--border);margin:14px 0;">
    <label>Ollama Server URL (live switch)</label>
    <div class="row" style="margin-top:4px;">
      <input type="text" id="ollamaHostInput" placeholder="http://10.42.1.233:11435" style="flex:1;">
      <button class="ok" onclick="saveSettings()">Save Ollama Host</button>
    </div>
    <label>Display Output Mode (live switch)</label>
    <div class="row" style="margin-top:4px;">
      <select id="displayModeSelect" style="flex:1;padding:8px 10px;border-radius:6px;border:1px solid var(--border);background:#0f172a;color:var(--text);font-size:13px;">
        <option value="hud_primary_game_ext">Primary: HUD | External: Game Only</option>
        <option value="hud_ext_game_primary">Primary: Game Only | External: HUD</option>
        <option value="hud_only">Primary: HUD Only (External Off)</option>
        <option value="hud_ext_only">External: HUD Only (Primary Off)</option>
      </select>
      <button class="ok" onclick="saveDisplayMode()">Apply Display</button>
    </div>
    <div id="partyPanel" class="party-grid"></div>
    <div class="status" id="screensInfo" style="margin-top:6px;"></div>
    <label style="margin-top:10px;display:block;">Kiosk Monitor (live switch)</label>
    <div class="row" style="margin-top:4px;">
      <select id="kioskMonitorSelect" style="flex:1;padding:8px 10px;border-radius:6px;border:1px solid var(--border);background:#0f172a;color:var(--text);font-size:13px;"></select>
      <button class="ok" onclick="switchKioskMonitor()">Move Kiosk</button>
    </div>
    <div class="toast" id="saveToast" style="margin-top:8px;"></div>
  </div>

  <div class="card" style="grid-column: 1 / -1;">
    <h2>JSON &amp; Log Inspector</h2>
    <div class="tabs">
      <button class="active" onclick="showTab('logs', this)">Recent Steps</button>
      <button onclick="showTab('journal', this)">Journal</button>
      <button onclick="showTab('snapshot', this)">game_snapshot.json</button>
      <button onclick="showTab('plan', this)">plan_state.json</button>
      <button onclick="showTab('world', this)">world_memory.json</button>
      <button onclick="showTab('milestones', this)">milestones.json</button>
      <button onclick="showTab('errors', this)">Errors</button>
    </div>
    <div id="journalControls" style="display:none;margin:8px 0;gap:8px;align-items:center;" class="row">
      <input type="text" id="jObjInput" placeholder="Committed objective..." style="flex:1;">
      <button class="ok" onclick="saveJournalObjective()">Set Objective</button>
      <button class="sec" onclick="clearJournalFailed()">Clear Failed</button>
    </div>
    <pre id="jsonView">Loading...</pre>
  </div>
</div>

<script>
let stateData = null;
let editPlan = null;
let dirty = false;
let currentTab = 'logs';

function esc(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

function markDirty() { dirty = true; }

async function fetchState() {
  const res = await fetch('/api/state');
  stateData = await res.json();
  const logs = stateData.recent_logs || [];
  const last = logs[logs.length - 1];
  document.getElementById('statusLine').textContent = last
    ? `Map: ${last.map} (${last.pos}) | Step #${last.step} | Explored: ${last.explored_pct}%`
    : 'Waiting for first step...';

  if (!dirty && stateData.plan) {
    editPlan = JSON.parse(JSON.stringify(stateData.plan));
    renderEditor();
  }
  const hostInp = document.getElementById('ollamaHostInput');
  if (document.activeElement !== hostInp && stateData.settings?.ollama_host) {
    hostInp.value = stateData.settings.ollama_host;
  }
  const dispSel = document.getElementById('displayModeSelect');
  if (document.activeElement !== dispSel && stateData.settings?.display_mode) {
    dispSel.value = stateData.settings.display_mode;
  }
  const scr = stateData.screens || [];
  document.getElementById('screensInfo').textContent = scr.length
    ? 'Attached displays: ' + scr.map(s => `${s.name} (${s.geom})`).join(' | ')
    : '';
  const banner = document.getElementById('setupBanner');
  if (stateData.settings && !stateData.settings.names_confirmed && !stateData.has_save) {
    banner.style.display = 'block';
    const pn = document.getElementById('playerNameInput');
    const rn = document.getElementById('rivalNameInput');
    if (document.activeElement !== pn && !pn.value) pn.value = stateData.settings.player_name || 'Hugo';
    if (document.activeElement !== rn && !rn.value) rn.value = stateData.settings.rival_name || 'Clank';
  } else {
    banner.style.display = 'none';
  }
  renderPartyAndBadges();
  renderFlowchart();
  renderLiveFeed();
  renderMapGraph();
  renderTab();
}

function renderPartyAndBadges() {
  const snap = stateData?.snapshot || {};
  const badges = snap.badges || [];
  const bEl = document.getElementById('badgeBar');
  if (bEl) {
    const pills = badges.length
      ? badges.map(b => `<span class="bdg on">${esc(b)}</span>`).join(' ')
      : '<span class="bdg none">None</span>';
    bEl.innerHTML = `| Badges (${badges.length}/8): ${pills}`;
  }
  const pEl = document.getElementById('partyPanel');
  if (pEl) {
    const party = snap.party || [];
    pEl.innerHTML = party.map(pm => {
      const pct = Math.max(0, Math.min(100, Number(pm.hp_pct ?? 0)));
      const col = pct > 50 ? '#22c55e' : (pct > 20 ? '#f59e0b' : '#ef4444');
      const nm = pm.nickname ? `${pm.nickname} (${pm.species})` : pm.species;
      const st = pm.status && pm.status !== 'OK' ? ` [${pm.status}]` : '';
      return `<div class="pm-card"><div class="pm-top"><span>${esc(nm)}</span><span>Lv.${pm.level}</span></div><div style="color:var(--muted);font-size:11px;">${pm.hp}/${pm.max_hp}${esc(st)}</div><div class="pm-bar"><i style="width:${pct}%;background:${col}"></i></div></div>`;
    }).join('');
  }
}

function renderLiveFeed() {
  const feed = stateData?.live_feed || [];
  const box = document.getElementById('liveFeed');
  if (!feed.length) {
    box.textContent = 'No live events yet.';
    return;
  }
  box.innerHTML = feed.slice().reverse().map(it =>
    `<div class="feed-item"><span style="color:#64748b;">[${esc(it.ts)}]</span> <span class="tag-${esc(it.tag)}">[${esc(it.tag)}]</span> <b>${esc(it.title)}</b>${it.detail ? ` <span style="color:#94a3b8;">${esc(it.detail)}</span>` : ''}</div>`
  ).join('');
}

function renderFlowchart() {
  const p = editPlan || stateData?.plan || {};
  const cl = p.checklist || [];
  let html = `<div class="node milestone">${esc(p.milestone_id || '')} — ${esc(p.objective || '')}</div>`;
  let foundActive = false;
  cl.forEach((item, idx) => {
    let cls = item.done ? 'done' : (!foundActive ? 'active' : '');
    if (!item.done && !foundActive) foundActive = true;
    const tag = item.done ? '[DONE]' : (cls === 'active' ? '[NEXT]' : '[TODO]');
    html += `<div class="arrow">↓</div><div class="node ${cls}"><b>${idx + 1}. ${tag}</b> ${esc(item.task)}</div>`;
  });
  document.getElementById('flowchart').innerHTML = html;
}

function renderMapGraph() {
  const logs = stateData?.recent_logs || [];
  const curMap = logs.length ? logs[logs.length - 1].map : '';
  const maps = Object.values(stateData?.world_memory?.maps || {});
  document.getElementById('mapGraph').innerHTML = maps.map(m => {
    const conns = Object.values(m.connections || {}).map(c => c.to).filter(Boolean);
    const warps = Object.values(m.warps || {}).filter(w => !w.failed).map(w => w.verified_to || w.to).filter(Boolean);
    const links = [...new Set([...conns, ...warps])].slice(0, 4).join(', ');
    const cls = m.name === curMap ? 'map-chip cur' : 'map-chip';
    return `<div class="${cls}"><b>${esc(m.name)}</b><br><span style="color:#94a3b8;">→ ${esc(links || 'none')}</span></div>`;
  }).join('');
}

function renderEditor() {
  if (!editPlan) return;
  document.getElementById('objInput').value = editPlan.objective || '';
  document.getElementById('advInput').value = editPlan.tactical_advice || '';
  const list = document.getElementById('stepsList');
  list.innerHTML = '';
  (editPlan.checklist || []).forEach((item, i) => {
    const row = document.createElement('div');
    row.className = 'step-row';
    row.innerHTML = `
      <input type="checkbox" ${item.done ? 'checked' : ''} onchange="editPlan.checklist[${i}].done=this.checked;markDirty();renderFlowchart()">
      <input type="text" value="${esc(item.task)}" oninput="editPlan.checklist[${i}].task=this.value;markDirty();renderFlowchart()">
      <button class="sec" onclick="moveStep(${i}, -1)">↑</button>
      <button class="sec" onclick="moveStep(${i}, 1)">↓</button>
      <button class="del" onclick="delStep(${i})">✕</button>
    `;
    list.appendChild(row);
  });
}

document.getElementById('objInput').addEventListener('input', e => { if (editPlan) { editPlan.objective = e.target.value; markDirty(); renderFlowchart(); } });
document.getElementById('advInput').addEventListener('input', e => { if (editPlan) { editPlan.tactical_advice = e.target.value; markDirty(); } });

function moveStep(i, d) {
  const cl = editPlan.checklist;
  const j = i + d;
  if (j < 0 || j >= cl.length) return;
  [cl[i], cl[j]] = [cl[j], cl[i]];
  markDirty(); renderEditor(); renderFlowchart();
}

function delStep(i) {
  editPlan.checklist.splice(i, 1);
  markDirty(); renderEditor(); renderFlowchart();
}

function addStep() {
  const inp = document.getElementById('newStepInput');
  const txt = inp.value.trim();
  if (!txt) return;
  editPlan.checklist = editPlan.checklist || [];
  editPlan.checklist.push({task: txt, done: false});
  inp.value = '';
  markDirty(); renderEditor(); renderFlowchart();
}

async function savePlan() {
  if (!editPlan) return;
  editPlan.objective = document.getElementById('objInput').value;
  editPlan.tactical_advice = document.getElementById('advInput').value;
  const res = await fetch('/api/plan', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(editPlan) });
  if (res.ok) {
    dirty = false;
    document.getElementById('saveToast').textContent = 'Plan saved & synced to live AI!';
    fetchState();
  }
}

async function sendNudge() {
  const inp = document.getElementById('nudgeInput');
  const text = inp.value.trim();
  if (!text) return;
  const res = await fetch('/api/nudge', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({text}) });
  if (res.ok) {
    inp.value = '';
    document.getElementById('saveToast').textContent = 'Nudge queued for immediate replan!';
  }
}

async function saveSettings() {
  const host = document.getElementById('ollamaHostInput').value.trim();
  if (!host) return;
  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ollama_host: host}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = `Ollama host updated to ${host}`;
    fetchState();
  }
}

async function saveDisplayMode() {
  const mode = document.getElementById('displayModeSelect').value;
  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({display_mode: mode}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = `Display mode set to ${mode}`;
    fetchState();
  }
}

async function sendCtrl(cmd) {
  const res = await fetch('/api/control', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({cmd}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = `Sent command: ${cmd}`;
  }
}

function refreshScreen() {
  const img = document.getElementById('liveScreen');
  if (!img) return;
  const next = new Image();
  next.onload = () => { img.src = next.src; setTimeout(refreshScreen, 250); };
  next.onerror = () => { setTimeout(refreshScreen, 800); };
  next.src = '/api/screen.png?t=' + Date.now();
}
async function loadKioskMonitors() {
  try {
    const res = await fetch('/api/monitors');
    if (!res.ok) return;
    const mons = await res.json();
    const sel = document.getElementById('kioskMonitorSelect');
    if (!sel || !mons.length) return;
    sel.innerHTML = '';
    for (const m of mons) {
      const o = document.createElement('option');
      o.value = m.name;
      o.textContent = `${m.name} (${m.size})${m.primary ? ' *' : ''}`;
      sel.appendChild(o);
    }
  } catch (e) {}
}

async function switchKioskMonitor() {
  const sel = document.getElementById('kioskMonitorSelect');
  if (!sel || !sel.value) return;
  const res = await fetch('/api/monitor', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({name: sel.value}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = `Moved kiosk to ${sel.value}`;
  }
}

loadKioskMonitors();
refreshScreen();
let uiTkOn = false;
async function toggleUiTakeover() {
  uiTkOn = !uiTkOn;
  const btn = document.getElementById('uiTkBtn');
  if (btn) {
    btn.textContent = uiTkOn ? 'Takeover: ON (WASD/Arrows Z=A X=B)' : 'Takeover: OFF';
    btn.className = uiTkOn ? 'ok' : '';
    btn.blur();
  }
  await fetch('/api/takeover', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({on: uiTkOn}),
  });
}
const UI_KEYMAP = {w:'UP',W:'UP',ArrowUp:'UP', s:'DOWN',S:'DOWN',ArrowDown:'DOWN',
                   a:'LEFT',A:'LEFT',ArrowLeft:'LEFT', d:'RIGHT',D:'RIGHT',ArrowRight:'RIGHT',
                   z:'A',Z:'A', x:'B',X:'B', Enter:'START', Shift:'SELECT'};
window.addEventListener('keydown', e => {
  if (!uiTkOn) return;
  const k = UI_KEYMAP[e.key];
  if (k || e.key === ' ') { e.preventDefault(); e.stopPropagation(); }
  if (!k || e.repeat) return;
  fetch('/api/key', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key:k, down:true})}).catch(()=>{});
}, {capture: true});
window.addEventListener('keyup', e => {
  if (!uiTkOn) return;
  const k = UI_KEYMAP[e.key];
  if (k || e.key === ' ') { e.preventDefault(); e.stopPropagation(); }
  if (!k) return;
  fetch('/api/key', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({key:k, down:false})}).catch(()=>{});
}, {capture: true});
setInterval(fetchState, 2000);

async function confirmNames() {
  const pn = document.getElementById('playerNameInput').value.trim() || 'Hugo';
  const rn = document.getElementById('rivalNameInput').value.trim() || 'Clank';
  const res = await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({player_name: pn, rival_name: rn, names_confirmed: true}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = `Names confirmed (${pn} / ${rn}) — AI starting!`;
    fetchState();
  }
}

function showTab(tab, btn) {
  currentTab = tab;
  document.querySelectorAll('.tabs button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  renderTab();
}

async function saveJournalObjective() {
  const inp = document.getElementById('jObjInput');
  if (!inp || !inp.value.trim()) return;
  const res = await fetch('/api/journal', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'set_objective', objective: inp.value.trim()}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = 'Committed objective updated';
    fetchState();
  }
}

async function clearJournalFailed() {
  const res = await fetch('/api/journal', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'clear_failed'}),
  });
  if (res.ok) {
    document.getElementById('saveToast').textContent = 'Cleared failed_recent in journal';
    fetchState();
  }
}

function updateTokensBar() {
  const bar = document.getElementById('llmTokensBar');
  if (!bar || !stateData || !stateData.llm_metrics) return;
  const m = stateData.llm_metrics;
  const s = stateData.settings || {};
  const pm = s.planner_model || '';
  const em = s.executor_model || '';
  const tr = m.truncations_recent || 0;
  bar.style.borderColor = tr > 0 ? '#ef4444' : 'var(--border)';
  if (pm && pm === em) {
    const last = m.last || m.planner || m.executor;
    const ls = last ? `p=${last.prompt_tokens}/${last.num_ctx} (${last.ms}ms)` : '--';
    bar.innerHTML = `<b>LLM (${esc(pm)})</b> — Last: ${esc(ls)} &nbsp;|&nbsp; Truncations: <b style="color:${tr>0?'#f87171':'#4ade80'}">${tr}</b>`;
    return;
  }
  const pl = m.planner ? `p=${m.planner.prompt_tokens}/${m.planner.num_ctx} (${m.planner.ms}ms)` : '--';
  const ex = m.executor ? `p=${m.executor.prompt_tokens}/${m.executor.num_ctx} (${m.executor.ms}ms)` : '--';
  bar.innerHTML = `<b>LLM Tokens</b> — Planner: ${esc(pl)} &nbsp;|&nbsp; Executor: ${esc(ex)} &nbsp;|&nbsp; Truncations: <b style="color:${tr>0?'#f87171':'#4ade80'}">${tr}</b>`;
}

function renderTab() {
  updateTokensBar();
  if (!stateData) return;
  const view = document.getElementById('jsonView');
  const jCtrl = document.getElementById('journalControls');
  if (jCtrl) jCtrl.style.display = (currentTab === 'journal') ? 'flex' : 'none';
  if (currentTab === 'journal') {
    const j = stateData.journal || {};
    const inp = document.getElementById('jObjInput');
    if (inp && document.activeElement !== inp) inp.value = j.objective || '';
    view.textContent = JSON.stringify(j, null, 2);
    return;
  }
  if (currentTab === 'snapshot') {
    view.textContent = JSON.stringify(stateData.snapshot || {}, null, 2);
    return;
  }
  if (currentTab === 'logs') {
    view.textContent = (stateData.recent_logs || []).slice().reverse().map(
      l => `#${l.step} [${l.map} ${JSON.stringify(l.pos)}] ${l.action?.tool}: ${l.summary}`
    ).join('\\n');
  } else if (currentTab === 'plan') {
    view.textContent = JSON.stringify(stateData.plan, null, 2);
  } else if (currentTab === 'world') {
    view.textContent = JSON.stringify(stateData.world_memory, null, 2);
  } else if (currentTab === 'milestones') {
    view.textContent = JSON.stringify(stateData.milestones, null, 2);
  } else if (currentTab === 'errors') {
    view.textContent = (stateData.errors || []).join('\\n') || 'No logged errors.';
  }
}

fetchState();
setInterval(fetchState, 4000);
</script>
</body>
</html>
"""


class _WebUIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, data: Any) -> None:
        body = json.dumps(data).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/state":
            self._send_json(200, build_api_state())
            return
        if path == "/api/monitors":
            import urllib.request
            try:
                stream_port = int(os.environ.get("WEB_STREAM_PORT", "8780"))
                with urllib.request.urlopen(f"http://127.0.0.1:{stream_port}/monitors", timeout=3) as r:
                    self._send_json(200, json.loads(r.read().decode()))
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        if path == "/api/screen.png":
            png = get_latest_frame_png()
            if not png:
                self.send_response(204)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(min(length, 1_000_000))
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid json"})
            return

        if path == "/api/journal":
            from .run_journal import RunJournal
            j = RunJournal.load(config.JOURNAL_PATH)
            act = str(payload.get("action", ""))
            if act == "clear_failed":
                j.clear_failed()
            elif act == "set_objective":
                obj = str(payload.get("objective", "")).strip()
                if obj:
                    j.set_objective(obj, step=0)
                    save_plan_from_api({"objective": obj})
            j.save(config.JOURNAL_PATH)
            self._send_json(200, {"ok": True, "journal": j.to_dict()})
            return
        if path == "/api/plan":
            updated = save_plan_from_api(payload)
            self._send_json(200, {"ok": True, "plan": updated})
            return
        if path == "/api/nudge":
            write_web_nudge(str(payload.get("text", "")))
            self._send_json(200, {"ok": True})
            return
        if path == "/api/settings":
            updated = save_settings_from_api(payload)
            self._send_json(200, {"ok": True, "settings": updated})
            return
        if path == "/api/control":
            write_web_control(str(payload.get("cmd", "")))
            self._send_json(200, {"ok": True})
            return
        if path == "/api/takeover":
            import urllib.request
            try:
                stream_port = int(os.environ.get("WEB_STREAM_PORT", "8780"))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{stream_port}/takeover",
                    data=json.dumps({"on": bool(payload.get("on"))}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self._send_json(200, json.loads(r.read().decode()))
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        if path == "/api/key":
            import urllib.request
            try:
                stream_port = int(os.environ.get("WEB_STREAM_PORT", "8780"))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{stream_port}/key",
                    data=json.dumps({"key": str(payload.get("key", "")), "down": bool(payload.get("down"))}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self._send_json(200, json.loads(r.read().decode()))
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        if path == "/api/monitor":
            import urllib.request
            try:
                stream_port = int(os.environ.get("WEB_STREAM_PORT", "8780"))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{stream_port}/monitor",
                    data=json.dumps({"name": str(payload.get("name", ""))}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self._send_json(200, json.loads(r.read().decode()))
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        self._send_json(404, {"error": "not found"})


def start_web_server(host: str = config.WEB_UI_HOST, port: int = config.WEB_UI_PORT) -> ThreadingHTTPServer:
    """Start the non-blocking Web UI HTTP server on a daemon thread."""
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), _WebUIHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True, name="LeafGreenWebUI")
    t.start()
    return server
