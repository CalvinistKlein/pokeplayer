"""Headless streamer view served as a web page.

The box runs its own emulator and its own agent. Nothing is rendered locally:
this process owns libmgba, ticks it, and publishes three URLs.

    GET /            -> the page (game, status strip, chat)
    GET /frame.png   -> latest emulator frame
    GET /state.json  -> status + chat lines

Open it in any browser on the LAN, or fullscreen kiosk on the box itself.

    python3 web_stream.py            # http://0.0.0.0:8780
    WEB_STREAM_PORT=9000 python3 web_stream.py

CODE QUALITY NOTE:
- 820 LOC mixing Qt emulator loop (`QTimer`), `ThreadingHTTPServer` handlers, X11/wmctrl
  kiosk management (`move_kiosk`), and inline HTML/JS UI.
- Contains 11 broad `except Exception` blocks; narrow catch clauses and log failures
  explicitly when modifying HTTP or X11 integration paths.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from PyQt6.QtCore import QCoreApplication, QTimer

from . import config
from .agent_loop import AgentWorker
from .embedded_mgba import EmbeddedMGBAClient
from .mgba_client import KEY_BITS

GBA_W, GBA_H = 240, 160
PORT = int(os.environ.get("WEB_STREAM_PORT", "8780"))
SPRITE_DIR = Path(config.STATE_DIR).parent / "assets" / "sprites"
SPRITE_URL = "https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon/{}.png"

CHAT_NAMES = {
    "PLAN": ("Strategist", "#c792ea"),
    "ACT": ("Executor", "#7ee787"),
    "GUARD": ("Guard", "#ffab70"),
    "SWITCH": ("Switch", "#ffab70"),
    "ROUTE": ("Route", "#79c0ff"),
    "HINT": ("Operator", "#ffd866"),
    "SYS": ("System", "#8b949e"),
    "ERR": ("Error", "#ff7b72"),
    "VIS": ("Vision", "#56d4dd"),
}


def sprite_path(species_id: int) -> Path:
    return SPRITE_DIR / f"{int(species_id)}.png"


def list_monitors() -> List[Dict[str, Any]]:
    """Connected xrandr outputs, so the page can offer a real monitor switcher."""
    try:
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":0")
        res = subprocess.run(
            ["xrandr", "--query"], capture_output=True, text=True, timeout=5, env=env
        )
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[1] != "connected":
            continue
        geo = next((p for p in parts if re.match(r"^\d+x\d+\+\d+\+\d+$", p)), "")
        if not geo:
            continue
        x, y = geo.split("+")[1:3]
        out.append({
            "name": parts[0],
            "primary": "primary" in parts,
            "geometry": geo,
            "size": geo.split("+")[0],
            "x": int(x), "y": int(y),
        })
    return out


def sprite_bytes(species_id: int) -> bytes:
    """Party sprite, cached on disk. Empty bytes mean 'not available'."""
    if not species_id:
        return b""
    p = sprite_path(species_id)
    if p.exists():
        try:
            return p.read_bytes()
        except OSError:
            return b""
    try:
        req = urllib.request.Request(
            SPRITE_URL.format(int(species_id)), headers={"User-Agent": "leafgreen-ai"}
        )
        with urllib.request.urlopen(req, timeout=6) as r:
            data = r.read()
        SPRITE_DIR.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return data
    except (urllib.error.URLError, OSError, TimeoutError):
        return b""

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>LeafGreen AI</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  html, body { margin:0; height:100%; background:#0b0d10; color:#d6dee6;
               font-family: "DejaVu Sans Mono", ui-monospace, monospace; overflow:hidden; }
  #wrap { display:flex; flex-direction:column; height:100%; }
  #status { padding:10px 18px; background:#12151a; border-bottom:2px solid #21262d;
            font-size:15px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  #status b { color:#e6edf3; }
  .bdg-wrap { display:inline-flex; align-items:center; gap:5px; }
  .bdg { padding:1px 7px; border-radius:10px; font-size:12px; font-weight:600; }
  .bdg.on { background:#3a2f0b; color:#f2cc60; border:1px solid #d29922; }
  .bdg.none { color:#6e7681; }
  #body { flex:1; display:flex; min-height:0; }
  #stage { flex:1; display:flex; align-items:center; justify-content:center;
           background:#000; min-width:0; outline:none; cursor:pointer; border:2px solid transparent; }
  body.tk-on #stage { border-color:#238636; }
  body.tk-on #chat { overflow-y:hidden; }
  body.kiosk #tkbar, body.kiosk #ctrlpad { display:none !important; }
  #frame { width:100%; height:100%; object-fit:contain; image-rendering: pixelated; }
  #side { width:34%; min-width:460px; display:flex; flex-direction:column;
          border-left:2px solid #21262d; background:#0b0d10; }
  #chat { flex:1; overflow-y:auto; padding:14px 16px; font-size:16px; line-height:1.5; }
  .line { margin:0 0 12px 0; padding-bottom:10px; word-wrap:break-word;
          border-bottom:1px solid #161b22; }
  .line .hdr { font-size:12px; letter-spacing:.02em; margin-bottom:4px; opacity:.95; }
  .line .ts { color:#6e7681; font-variant-numeric:tabular-nums; }
  .line .who { font-weight:600; }
  .line .model { color:#7d8590; font-size:11px; padding:1px 5px; border:1px solid #30363d;
                 border-radius:4px; margin-left:4px; }
  .line .dur { color:#3fb950; font-size:11px; margin-left:4px; font-variant-numeric:tabular-nums; }
  .line .tok { color:#79c0ff; font-size:11px; margin-left:4px; font-variant-numeric:tabular-nums; }
  .line .trunc { background:#da3633; color:#fff; font-size:10px; font-weight:700; padding:1px 5px; border-radius:4px; margin-left:4px; }
  .line .body { font-size:16px; color:#c9d1d9; }
  .ts { color:#4d5560; }
  .who { font-weight:bold; }
  .msg { color:#c9d1d9; }
  #foot { padding:6px 14px; border-top:1px solid #21262d; color:#4d5560; font-size:12px; }
  #party { display:flex; gap:10px; padding:10px 14px; background:#0f1216;
           border-top:2px solid #21262d; height:148px; }
  .card { flex:1; display:flex; gap:10px; align-items:center; background:#12151a;
          border:1px solid #21262d; border-radius:8px; padding:8px 12px; min-width:0; }
  .card.empty { opacity:.35; }
  .card img { width:76px; height:76px; image-rendering:pixelated; flex:0 0 auto; }
  .card .ph { width:76px; height:76px; border-radius:8px; background:#1b2029;
              display:flex; align-items:center; justify-content:center;
              color:#57606a; font-size:12px; flex:0 0 auto; }
  .card .meta { min-width:0; flex:1; }
  .card .nm { font-weight:bold; color:#e6edf3; font-size:15px; white-space:nowrap;
              overflow:hidden; text-overflow:ellipsis; }
  .card .lv { color:#79c0ff; font-size:13px; }
  .bar { height:9px; background:#21262d; border-radius:5px; overflow:hidden; margin-top:5px; }
  .bar > i { display:block; height:100%; }
  .card .moves { color:#8b949e; font-size:11px; margin-top:5px; white-space:nowrap;
                 overflow:hidden; text-overflow:ellipsis; }
  ::-webkit-scrollbar { width:10px; }
  ::-webkit-scrollbar-thumb { background:#21262d; border-radius:5px; }
  #tkbar { position:fixed; top:6px; right:14px; z-index:50; display:flex; gap:8px;
           align-items:center; background:#12151a; border:1px solid #21262d;
           border-radius:6px; padding:4px 10px; font-size:13px; color:#c9d1d9; }
  .switch { position:relative; display:inline-block; width:44px; height:22px; }
  .switch input { opacity:0; width:0; height:0; }
  .slider { position:absolute; inset:0; background:#21262d; border-radius:22px;
            transition:background .15s; cursor:pointer; }
  .slider:before { content:""; position:absolute; height:16px; width:16px; left:3px; top:3px;
                   background:#8b949e; border-radius:50%; transition:transform .15s, background .15s; }
  .switch input:checked + .slider { background:#238636; }
  .switch input:checked + .slider:before { transform:translateX(22px); background:#e6edf3; }
  #tkbar.on { border-color:#238636; }
  #tklabel { font-weight:600; color:#8b949e; }
  #tkbar.on #tklabel { color:#3fb950; }
  #ctrlpad { display:none; padding:10px 14px; border-top:1px solid #21262d; background:#0f1216;
             gap:14px; align-items:center; justify-content:space-between; }
  #ctrlpad.on { display:flex; }
  .dpad { display:grid; grid-template-columns:repeat(3,34px); grid-template-rows:repeat(3,30px); gap:3px; }
  .dpad button, .abtn { background:#1b2029; color:#e6edf3; border:1px solid #30363d; border-radius:6px;
                         font-family:inherit; font-size:12px; font-weight:600; cursor:pointer; user-select:none; }
  .dpad button:active, .abtn:active { background:#238636; border-color:#3fb950; }
  .abbtns { display:flex; flex-direction:column; gap:6px; align-items:flex-end; }
  .abrow { display:flex; gap:8px; }
  .abtn { padding:6px 12px; }
  .keyhint { color:#7d8590; font-size:11px; }
</style></head>
<body><div id="wrap">
  <div id="status"><b>connecting</b></div>
  <div id="body">
    <div id="stage" tabindex="0" title="Click to focus / toggle manual control"><img id="frame" alt="game" src="/frame.png"></div>
    <div id="side">
      <div id="chat"></div>
      <div id="ctrlpad">
        <div class="dpad">
          <div></div><button data-k="UP">▲</button><div></div>
          <button data-k="LEFT">◀</button><div></div><button data-k="RIGHT">▶</button>
          <div></div><button data-k="DOWN">▼</button><div></div>
        </div>
        <div class="abbtns">
          <div class="abrow">
            <button class="abtn" data-k="B">B (X)</button>
            <button class="abtn" data-k="A">A (Z)</button>
          </div>
          <div class="abrow">
            <button class="abtn" data-k="SELECT">SELECT</button>
            <button class="abtn" data-k="START">START</button>
          </div>
          <div class="keyhint">WASD/Arrows · Z=A · X=B · Enter=Start</div>
        </div>
      </div>
      <div id="foot">/?  —  frame + chat stream</div>
    </div>
  </div>
  <div id="party"></div>
</div>
<div id="tkbar">
  <select id="mon" title="kiosk monitor"></select>
  <span id="tklabel">Takeover</span>
  <label class="switch" title="manual keyboard & button takeover">
    <input type="checkbox" id="tk">
    <span class="slider"></span>
  </label>
</div>
<script>
if (new URLSearchParams(location.search).get('kiosk') === '1') document.body.classList.add('kiosk');
let lastChat = 0, lastChatId = -1, lastBootId = '', lastParty = '';
const chat = document.getElementById('chat');
const statusEl = document.getElementById('status');
const frameEl = document.getElementById('frame');
const partyEl = document.getElementById('party');

function hpColor(p){ return p>50 ? '#3fb950' : (p>20 ? '#d29922' : '#f85149'); }

function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

function renderParty(list){
  const sig = JSON.stringify(list);
  if (sig === lastParty) return;
  lastParty = sig;
  partyEl.innerHTML = '';
  for (let i = 0; i < 6; i++){
    const p = list[i];
    const card = document.createElement('div');
    card.className = 'card' + (p ? '' : ' empty');
    if (!p){
      card.innerHTML = '<div class="ph">—</div><div class="meta"><div class="nm">[ empty slot ]</div></div>';
    } else {
      const img = p.sprite
        ? '<img src="/sprite/' + p.species_id + '.png" alt="">'
        : '<div class="ph">' + esc(String(p.species).slice(0,8)) + '</div>';
      const bar = '<div class="bar"><i style="width:' + p.pct + '%;background:' + hpColor(p.pct) + '"></i></div>';
      card.innerHTML = img +
        '<div class="meta"><div class="nm">' + esc(p.name) + '</div>' +
        '<div class="lv">Lv.' + p.level + '   ' + p.hp + '/' + p.max_hp + '</div>' + bar +
        '<div class="moves">' + esc(p.moves || '') + '</div></div>';
    }
    partyEl.appendChild(card);
  }
}

const tk = document.getElementById('tk');
const tkbar = document.getElementById('tkbar');
const monSel = document.getElementById('mon');
let monLoaded = false;

async function loadMonitors(){
  try {
    const r = await fetch('/monitors', {cache:'no-store'});
    const list = await r.json();
    if (monLoaded || !list.length) return;
    monSel.innerHTML = '';
    for (const m of list){
      const o = document.createElement('option');
      o.value = m.name;
      o.textContent = m.name + ' ' + m.size + (m.primary ? ' *' : '');
      monSel.appendChild(o);
    }
    monLoaded = true;
  } catch(e){}
}
monSel.addEventListener('change', () => postJSON('/monitor', {name: monSel.value}));
loadMonitors();

const ctrlpad = document.getElementById('ctrlpad');
const tklabel = document.getElementById('tklabel');
const stageEl = document.getElementById('stage');
function paintTk(){
  tkbar.classList.toggle('on', tk.checked);
  ctrlpad.classList.toggle('on', tk.checked);
  document.body.classList.toggle('tk-on', tk.checked);
  tklabel.textContent = tk.checked ? 'Takeover ON' : 'Takeover';
  if (tk.checked) stageEl.focus();
}
stageEl.addEventListener('click', () => {
  if (!tk.checked) {
    tk.checked = true;
    tkLockUntil = Date.now() + 2500;
    paintTk();
    postJSON('/takeover', {on: true});
  } else {
    stageEl.focus();
  }
});
for (const btn of document.querySelectorAll('#ctrlpad button[data-k]')){
  const k = btn.dataset.k;
  const down = e => { e.preventDefault(); if (tk.checked) postJSON('/key', {key:k, down:true}); };
  const up = e => { e.preventDefault(); if (tk.checked) postJSON('/key', {key:k, down:false}); };
  btn.addEventListener('pointerdown', down);
  btn.addEventListener('pointerup', up);
  btn.addEventListener('pointerleave', up);
  btn.addEventListener('pointercancel', up);
}
async function postJSON(url, obj){
  try { await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(obj)}); } catch(e){}
}
let tkLockUntil = 0;
tk.addEventListener('change', () => {
  tkLockUntil = Date.now() + 2500;
  tk.blur();
  paintTk();
  postJSON('/takeover', {on: tk.checked});
});
monSel.addEventListener('change', () => monSel.blur());

const KEYMAP = {w:'UP',W:'UP',ArrowUp:'UP', s:'DOWN',S:'DOWN',ArrowDown:'DOWN',
                a:'LEFT',A:'LEFT',ArrowLeft:'LEFT', d:'RIGHT',D:'RIGHT',ArrowRight:'RIGHT',
                z:'A',Z:'A', x:'B',X:'B', Enter:'START', Shift:'SELECT'};

window.addEventListener('keydown', e => {
  if (!tk.checked) return;
  const k = KEYMAP[e.key];
  if (k || e.key === ' ') {
    e.preventDefault();
    e.stopPropagation();
  }
  if (!k || e.repeat) return;
  postJSON('/key', {key:k, down:true});
}, {capture: true});
window.addEventListener('keyup', e => {
  if (!tk.checked) return;
  const k = KEYMAP[e.key];
  if (k || e.key === ' ') {
    e.preventDefault();
    e.stopPropagation();
  }
  if (!k) return;
  postJSON('/key', {key:k, down:false});
}, {capture: true});
window.addEventListener('blur', () => {
  if (!tk.checked) return;
  for (const k of new Set(Object.values(KEYMAP))) postJSON('/key', {key:k, down:false});
});
paintTk();

async function tickState() {
  try {
    const r = await fetch('/state.json', {cache:'no-store'});
    const d = await r.json();
    statusEl.innerHTML = d.status;
    renderParty(d.party || []);
    if (Date.now() > tkLockUntil && !!d.takeover !== tk.checked) { tk.checked = !!d.takeover; paintTk(); }
    if (d.monitor && monSel.value !== d.monitor) { monSel.value = d.monitor; }
    const chatList = d.chat || [];
    const maxId = chatList.length ? (chatList[chatList.length - 1].id ?? 0) : -1;
    if ((d.boot_id && lastBootId && d.boot_id !== lastBootId) || (maxId >= 0 && maxId < lastChatId)) {
      lastChatId = -1;
    }
    if (d.boot_id) lastBootId = d.boot_id;
    const fresh = chatList.filter(c => (c.id ?? 0) > lastChatId);
    if (fresh.length) {
      for (const c of fresh) {
        const div = document.createElement('div');
        div.className = 'line';
        const head = '<span class="ts">' + c.t + '</span> ' +
          '<span class="who" style="color:' + c.color + '">' + c.who + '</span>' +
          (c.model ? '<span class="model">' + c.model + '</span>' : '') +
          (c.ms ? '<span class="dur">' + (c.ms / 1000).toFixed(1) + 's</span>' : '') +
          (c.tok ? '<span class="tok">' + c.tok + '</span>' : '') +
          (c.trunc ? '<span class="trunc">TRUNC</span>' : '');
        div.innerHTML = '<div class="hdr">' + head + '</div>' +
          '<div class="body">' + c.msg + '</div>';
        chat.appendChild(div);
        if ((c.id ?? 0) > lastChatId) lastChatId = c.id ?? 0;
      }
      while (chat.children.length > 200) chat.removeChild(chat.firstChild);
      chat.scrollTop = chat.scrollHeight;
    }
  } catch (e) {}
}
setInterval(tickState, 700);
tickState();
setInterval(() => { frameEl.src = '/frame.png?t=' + Date.now(); }, 120);
</script></body></html>
"""


class Snapshot:
    """Everything the page needs, built in the Qt thread and read in HTTP threads."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.png: bytes = b""
        self.status: str = "booting"
        self.objective: str = "--"
        self.chat: List[Dict[str, str]] = []
        self.party: List[Dict[str, Any]] = []
        self.takeover: bool = False
        self.monitor: str = ""
        self.boot_id: str = str(int(time.time() * 1000))
        self._chat: Deque[Dict[str, Any]] = deque(maxlen=200)
        # Start chat sequence at epoch-ms so already-open browser tabs always accept new entries after restart
        self._chat_seq: int = int(time.time() * 1000)

    def push_chat(self, level: str, title: str, detail: str) -> None:
        who, color = CHAT_NAMES.get(str(level).upper(), (str(level).title(), "#8b949e"))
        msg = f"{title} — {detail}" if detail else str(title)
        # The model tag and the latency are buried in the detail text; lift them out so
        # the page can show them on their own line instead of one dense paragraph.
        model = ""
        ms: Optional[int] = None
        m = re.search(r"\[\s*([A-Za-z0-9_.:\-]+)\s*\]", msg)
        if m:
            model = m.group(1)
            msg = msg[:m.start()] + msg[m.end():]
        m = re.search(r"\(\s*(\d+)\s*ms\s*\)", msg)
        if m:
            ms = int(m.group(1))
            msg = msg[:m.start()] + msg[m.end():]
        tok = ""
        m_tok = re.search(r"\bp=(\d+/\d+)\b", msg)
        if m_tok:
            tok = "p=" + m_tok.group(1)
            msg = msg[:m_tok.start()] + msg[m_tok.end():]
        trunc = False
        if "[TRUNC]" in msg:
            trunc = True
            msg = msg.replace("[TRUNC]", "")
        msg = re.sub(r"\s*(—|-)\s*(?=—|$)", " ", msg)
        msg = re.sub(r"\s{2,}", " ", msg).strip(" —-|")
        esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        with self.lock:
            self._chat_seq += 1
            seq_id = self._chat_seq
        item = {
            "id": seq_id,
            "t": time.strftime("%M:%S"),
            "who": who,
            "color": color,
            "msg": esc(msg),
            "model": esc(model),
            "ms": ms,
            "tok": esc(tok),
            "trunc": trunc,
        }
        with self.lock:
            self._chat.append(item)
            self.chat = list(self._chat)

    def set_frame(self, png: bytes) -> None:
        with self.lock:
            self.png = png

    def set_status(self, status: str, objective: str, party: Optional[List[Dict[str, Any]]] = None) -> None:
        with self.lock:
            self.status = status
            self.objective = objective
            if party is not None:
                self.party = party

    def read_frame(self) -> bytes:
        with self.lock:
            return self.png

    def read_state(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "boot_id": self.boot_id,
                "status": self.status,
                "objective": self.objective,
                "chat": self.chat,
                "party": self.party,
                "takeover": self.takeover,
                "monitor": self.monitor,
            }

    def set_monitor(self, name: str) -> None:
        with self.lock:
            self.monitor = name

    def set_takeover(self, on: bool) -> None:
        with self.lock:
            self.takeover = on


class Handler(BaseHTTPRequestHandler):
    snapshot: Snapshot = None  # type: ignore[assignment]
    server_ref: "Streamer" = None  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:  # silence access log
        return

    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
        elif path == "/frame.png":
            png = self.snapshot.read_frame()
            if png:
                self._send(200, "image/png", png)
            else:
                self._send(204, "image/png", b"")
        elif path == "/state.json":
            self._send(200, "application/json", json.dumps(self.snapshot.read_state()).encode())
        elif path == "/monitors":
            self._send(200, "application/json", json.dumps(list_monitors()).encode())
        elif path.startswith("/sprite/"):
            try:
                sid = int(path.rsplit("/", 1)[-1].split(".")[0])
            except ValueError:
                self._send(404, "text/plain", b"bad sprite id")
                return
            data = sprite_bytes(sid)
            if data:
                self._send(200, "image/png", data)
            else:
                self._send(204, "image/png", b"")
        else:
            self._send(404, "text/plain", b"not found")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        if path == "/takeover":
            on = bool(payload.get("on"))
            self.server_ref.set_takeover(on)
            self._send(200, "application/json", json.dumps({"takeover": on}).encode())
        elif path == "/key":
            self.server_ref.key(str(payload.get("key", "")), bool(payload.get("down")))
            self._send(200, "application/json", b'{"ok":true}')
        elif path == "/monitor":
            name = str(payload.get("name", ""))
            self.server_ref.move_kiosk(name)
            self._send(200, "application/json", json.dumps({"monitor": name}).encode())
        else:
            self._send(404, "text/plain", b"not found")


class Streamer:
    def __init__(self) -> None:
        self.emu = EmbeddedMGBAClient(config.ROM_PATH, config.AUTOSAVE_PATH)
        self.worker = AgentWorker(emu_client=self.emu)
        self.snap = Snapshot()
        self._state: Optional[Any] = None
        self._tick = 0
        self._last_obj = "--"
        self._webui = None
        self.takeover = False
        self._held: set = set()

        self.worker.state_updated.connect(self.on_state)
        self.worker.plan_updated.connect(self.on_plan)
        self.worker.log_entry.connect(self.on_log)

        # 60 fps emulator tick: nothing else advances the core headless.
        self._timer = QTimer()
        self._timer.timeout.connect(self.step)
        self._timer.start(16)

        self._status_timer = QTimer()
        self._status_timer.timeout.connect(self.refresh_status)
        self._status_timer.start(1000)

    def step(self) -> None:
        self.emu.tick_frames(1)
        self._tick += 1
        if self._tick % 4 == 0:  # ~15 fps to the page, PNG cost is small
            try:
                from PIL import Image

                raw = self.emu.copy_frame_bytes()
                img = Image.frombytes("RGBA", (GBA_W, GBA_H), raw)
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="PNG", compress_level=1)
                png = buf.getvalue()
                self.snap.set_frame(png)
                if self._webui is not None:
                    try:
                        self._webui[0](png)
                    except Exception:
                        pass
            except Exception as exc:  # never kill the tick loop
                self.snap.push_chat("ERR", "Frame", str(exc))

    def refresh_status(self) -> None:
        st = self._state
        bits: List[str] = []
        party_payload: List[Dict[str, Any]] = []
        if st is not None:
            bits.append(f"<b>{st.map_name}</b> ({st.x},{st.y})")
            money = f"${st.money:,}" if isinstance(st.money, int) else f"${st.money}"
            bits.append(money)
            earned = list(getattr(st, "badges", []) or [])
            bdgs = " ".join(f'<span class="bdg on">{b}</span>' for b in earned) if earned else '<span class="bdg none">None</span>'
            bits.append(f'<span class="bdg-wrap">Badges ({len(earned)}/8): {bdgs}</span>')
            if st.in_battle:
                bits.append("<b>BATTLE " + str(st.battle_type) + "</b>")
            else:
                bits.append("overworld")
            for p in st.party:
                party_payload.append({
                    "name": p.nickname or p.species,
                    "species": p.species,
                    "species_id": int(getattr(p, "species_id", 0) or 0),
                    "level": int(p.level),
                    "hp": int(p.hp),
                    "max_hp": int(p.max_hp),
                    "pct": int(p.hp_pct),
                    "moves": " ".join(
                        f"{m}({pp})" for m, pp in zip(p.moves, p.pp) if m != "-"
                    ),
                    "sprite": bool(getattr(p, "species_id", 0)),
                })
        bits.append(f"step {getattr(self.worker, 'step_count', 0)}")
        stuck = getattr(self.worker, "stuck_count", 0)
        if stuck:
            bits.append(f"stuck {stuck}")
        brain = getattr(self.worker, "brain", None)
        if brain is not None:
            pm = getattr(brain, "planner_model", "?")
            em = getattr(brain, "executor_model", "?")
            bits.append(pm if pm == em else f"{pm} / {em}")
        self.snap.set_status("   |   ".join(bits), self._last_obj, party_payload)

    def on_state(self, state: Any) -> None:
        self._state = state

    # ---------- monitor switcher ----------
    def move_kiosk(self, name: str) -> None:
        """Move the kiosk browser to a connected output by relaunching it there."""
        mons = list_monitors()
        target = next((m for m in mons if m["name"] == name), None)
        if target is None:
            self.snap.push_chat("ERR", "Monitor", f"no connected output named {name!r}")
            return
        self.snap.set_monitor(name)
        try:
            (Path(config.STATE_DIR) / "kiosk_monitor.txt").write_text(
                f"{name} {target['x']} {target['y']}\n"
            )
        except OSError:
            pass
        self.snap.push_chat(
            "SYS", "Monitor",
            f"kiosk -> {name} {target['size']} at ({target['x']},{target['y']})",
        )
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":0")
        env.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))
        w, h = str(target.get("size", "1368x768")).split("x")[:2]
        tx, ty = int(target["x"]), int(target["y"])

        def _wmctrl_place() -> bool:
            try:
                chk = subprocess.run(["wmctrl", "-l"], env=env, capture_output=True, text=True, timeout=3)
                if "LeafGreen" not in chk.stdout:
                    return False
                subprocess.run(["wmctrl", "-r", "LeafGreen", "-b", "remove,fullscreen,maximized_vert,maximized_horz"], env=env, timeout=3)
                time.sleep(0.2)
                subprocess.run(["wmctrl", "-r", "LeafGreen", "-e", f"0,{tx},{ty},{w},{h}"], env=env, timeout=3)
                time.sleep(0.2)
                subprocess.run(["wmctrl", "-r", "LeafGreen", "-b", "add,fullscreen"], env=env, timeout=3)
                return True
            except Exception:
                return False

        if _wmctrl_place():
            return

        try:
            subprocess.Popen(
                [
                    "/usr/lib/firefox/firefox",
                    "--kiosk",
                    f"--window-position={tx},{ty}",
                    f"http://127.0.0.1:{PORT}/?kiosk=1",
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            self.snap.push_chat("ERR", "Monitor", str(exc))
            return

        def _wait_and_place() -> None:
            for _ in range(15):
                time.sleep(1.5)
                if _wmctrl_place():
                    break

        threading.Thread(target=_wait_and_place, daemon=True).start()

    # ---------- keyboard takeover ----------
    def set_takeover(self, on: bool) -> None:
        self.takeover = bool(on)
        self.snap.set_takeover(self.takeover)
        if self.takeover:
            self.worker.set_paused(True)
            self.snap.push_chat("SYS", "Takeover", "keyboard control ON — agent paused")
        else:
            self._held.clear()
            try:
                self.emu.set_manual_keys(0)
            except Exception:
                pass
            # Turning takeover off must resume the brain, otherwise the agent stays
            # paused and the run looks frozen after any manual intervention.
            self.worker.set_paused(False)
            self.snap.push_chat("SYS", "Takeover", "keyboard control OFF — agent resumed")

    def key(self, key: str, down: bool) -> None:
        if not self.takeover:
            return
        k = str(key).upper()
        if k not in KEY_BITS:
            return
        if down:
            self._held.add(k)
        else:
            self._held.discard(k)
        mask = 0
        for held in self._held:
            mask |= KEY_BITS[held]
        try:
            self.emu.set_manual_keys(mask)
        except Exception:
            pass

    def on_plan(self, plan: Any) -> None:
        obj = str(getattr(plan, "objective", "") or "").strip()
        if obj:
            self._last_obj = obj

    def on_log(self, level: str, title: str, detail: str) -> None:
        self.snap.push_chat(level, title, detail)
        if self._webui is not None:
            try:
                self._webui[1](str(level), str(title), str(detail))
            except Exception:
                pass

    def start(self) -> None:
        Handler.snapshot = self.snap
        Handler.server_ref = self
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.snap.push_chat("SYS", "Server", f"listening on 0.0.0.0:{PORT}")
        try:
            mons = list_monitors()
            current = next((m for m in mons if m["primary"]), mons[0] if mons else None)
            if current:
                self.snap.set_monitor(current["name"])
                self.snap.push_chat("SYS", "Monitor", f"current {current['name']} {current['size']}")
        except Exception:
            pass
        if str(os.environ.get("WEB_STREAM_PAUSED", "")).strip() in ("1", "true", "yes"):
            self.worker.set_paused(True)
            self.snap.push_chat("SYS", "Agent", "started paused (WEB_STREAM_PAUSED)")
        # Keep the original web UI alive on its own port.
        try:
            from .web_ui import add_live_feed_entry, set_latest_frame_png, start_web_server

            start_web_server(config.WEB_UI_HOST, config.WEB_UI_PORT)
            self._webui = (set_latest_frame_png, add_live_feed_entry)
            self.snap.push_chat("SYS", "WebUI", f"original web ui on :{config.WEB_UI_PORT}")
        except Exception as exc:
            self._webui = None
            self.snap.push_chat("ERR", "WebUI", str(exc))
        self.worker.start()


def run_web_stream() -> None:
    app = QCoreApplication([])
    streamer = Streamer()
    streamer.start()
    app.exec()


if __name__ == "__main__":
    run_web_stream()
