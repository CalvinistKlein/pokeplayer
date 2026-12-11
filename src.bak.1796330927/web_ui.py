"""Lightweight stdlib web UI for reviewing JSON state, plan flowchart, editing steps, and sending nudges."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

from . import config

WEB_HINT_PATH = config.STATE_DIR / "web_hint.txt"
_LIVE_FRAME_LOCK = threading.Lock()
_LIVE_FRAME_PNG: bytes = b""


def update_live_frame(png_bytes: bytes) -> None:
    """Update in-memory latest GBA frame PNG for the Web UI live feed."""
    global _LIVE_FRAME_PNG
    with _LIVE_FRAME_LOCK:
        _LIVE_FRAME_PNG = png_bytes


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
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }
  header { padding: 14px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }
  h1 { margin: 0; font-size: 18px; color: var(--accent); }
  .status { font-size: 13px; color: var(--muted); }
  .grid { display: grid; grid-template-columns: 1.1fr 1fr; gap: 16px; padding: 16px; max-width: 1500px; margin: 0 auto; }
  @media (max-width: 960px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }
  .card h2 { margin: 0 0 10px; font-size: 15px; color: var(--accent); display: flex; justify-content: space-between; align-items: center; }
  .flow { display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 6px 0; }
  .node { width: 100%; max-width: 520px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); background: #0f172a; font-size: 13px; }
  .node.milestone { border-color: var(--accent); text-align: center; font-weight: 600; }
  .node.done { border-color: var(--ok); color: #bbf7d0; }
  .node.active { border-color: var(--warn); background: #1c1917; }
  .arrow { color: var(--muted); font-size: 14px; line-height: 1; }
  label { display: block; font-size: 12px; color: var(--muted); margin: 8px 0 4px; }
  input[type=text], textarea { width: 100%; padding: 8px 10px; border-radius: 6px; border: 1px solid var(--border); background: #0f172a; color: var(--text); font-size: 13px; }
  textarea { min-height: 64px; resize: vertical; }
  .step-row { display: flex; gap: 6px; align-items: center; margin-bottom: 6px; }
  .step-row input[type=text] { flex: 1; }
  button { background: #2563eb; color: #fff; border: 0; border-radius: 6px; padding: 7px 11px; font-size: 12px; cursor: pointer; font-weight: 600; }
  button:hover { opacity: 0.9; }
  button.sec { background: #334155; }
  button.ok { background: #16a34a; }
  button.del { background: #dc2626; }
  .row { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; align-items: center; }
  .tabs { display: flex; gap: 6px; margin-bottom: 8px; flex-wrap: wrap; }
  .tabs button.active { background: var(--accent); color: #0f172a; }
  pre { background: #0b1120; border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-size: 12px; overflow: auto; max-height: 440px; margin: 0; white-space: pre-wrap; word-break: break-word; }
  .toast { font-size: 12px; color: var(--ok); }
  .map-graph { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .map-chip { font-size: 12px; padding: 5px 8px; border-radius: 6px; border: 1px solid var(--border); background: #0f172a; }
  .map-chip.cur { border-color: var(--ok); color: #86efac; font-weight: 600; }
</style>
</head>
<body>
<header>
  <h1>Pokemon LeafGreen AI — Flowchart &amp; Control</h1>
  <div class="status" id="statusLine">Loading...</div>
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
  <div class="card" style="grid-column: 1 / -1; display:flex; flex-direction:column; align-items:center;">
    <h2 style="width:100%;">Live Game Screen</h2>
    <img id="liveScreen" src="/api/screen" alt="Live Screen Feed" style="width:100%;max-width:960px;border:1px solid var(--border);border-radius:6px;background:#000;">
  </div>

  <div class="card">
    <h2>Plan Flowchart <span class="toast" id="flowHint"></span></h2>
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
      <input type="text" id="ollamaHostInput" placeholder="http://thinkbox:11434" style="flex:1;">
      <button class="ok" onclick="saveSettings()">Save Ollama Host</button>
    </div>
    <label>Display Output Mode (live switch)</label>
    <div class="row" style="margin-top:4px;">
      <select id="displayModeSelect" style="flex:1;padding:8px 10px;border-radius:6px;border:1px solid var(--border);background:#0f172a;color:var(--text);font-size:13px;">
        <option value="stream">Primary: Fullscreen Game + Stream Chat</option>
        <option value="hud_primary_game_ext">Primary: HUD | External: Game Only</option>
        <option value="hud_ext_game_primary">Primary: Game Only | External: HUD</option>
        <option value="hud_only">Primary: HUD Only (External Off)</option>
        <option value="hud_ext_only">External: HUD Only (Primary Off)</option>
      </select>
      <button class="ok" onclick="saveDisplayMode()">Apply Display</button>
    </div>
    <div class="status" id="screensInfo" style="margin-top:6px;"></div>
    <div class="toast" id="saveToast" style="margin-top:8px;"></div>
  </div>

  <div class="card" style="grid-column: 1 / -1;">
    <h2>JSON &amp; Log Inspector</h2>
    <div class="tabs">
      <button class="active" onclick="showTab('logs', this)">Recent Steps</button>
      <button onclick="showTab('plan', this)">plan_state.json</button>
      <button onclick="showTab('world', this)">world_memory.json</button>
      <button onclick="showTab('milestones', this)">milestones.json</button>
      <button onclick="showTab('errors', this)">Errors</button>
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
  renderFlowchart();
  renderMapGraph();
  renderTab();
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

function renderTab() {
  if (!stateData) return;
  const view = document.getElementById('jsonView');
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
function refreshScreen() {
  const el = document.getElementById('liveScreen');
  if (!el) return;
  const nxt = new Image();
  nxt.onload = () => { el.src = nxt.src; };
  nxt.src = '/api/screen?t=' + Date.now();
}
setInterval(refreshScreen, 200);
</script>
</body>
</html>
"""


class _WebUIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, data: Any) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
        if path == "/api/screen":
            with _LIVE_FRAME_LOCK:
                frame = _LIVE_FRAME_PNG
            if not frame and config.SCREENSHOT_PATH.exists():
                try:
                    frame = config.SCREENSHOT_PATH.read_bytes()
                except OSError:
                    frame = b""
            if not frame:
                self._send_json(404, {"error": "no frame yet"})
                return
            ctype = "image/png" if frame[:4] == b"\x89PNG" else "image/jpeg"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(frame)))
            self.end_headers()
            try:
                self.wfile.write(frame)
            except (BrokenPipeError, ConnectionResetError):
                pass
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
        self._send_json(404, {"error": "not found"})


def start_web_server(host: str = config.WEB_UI_HOST, port: int = config.WEB_UI_PORT) -> ThreadingHTTPServer:
    """Start the non-blocking Web UI HTTP server on a daemon thread."""
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), _WebUIHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True, name="LeafGreenWebUI")
    t.start()
    return server
