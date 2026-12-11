"""Streamer-style view: the game, a status strip, and a chat feed of the brains.

No buttons, no touch deck. Layout is computed from the actual screen so the same
file works on any display:

    +--------------------------------------------------------------+
    | status strip: location, money, party levels, step, model     |
    +------------------------------------+-------------------------+
    |                                    |                         |
    |         GBA viewport               |   LIVE CHAT             |
    |         (integer scaled)           |   strategist/executor   |
    |                                    |   reasoning stream      |
    +------------------------------------+-------------------------+

Run:  python3 stream.py          (fullscreen)
      STREAM_PAUSED=1 python3 stream.py    (renders, agent paused)
      python3 stream.py --window   (not fullscreen, for testing over SSH)
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QImage, QPixmap, QFont, QTextCursor
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import config
from .agent_loop import AgentWorker
from .embedded_mgba import EmbeddedMGBAClient

GBA_W, GBA_H = 240, 160

# Chat identity per log tag. The agent emits (level, title, detail).
TAG_STYLE = {
    "PLAN":      ("Strategist", "#c792ea"),
    "ACT":       ("Executor",   "#7ee787"),
    "GUARD":     ("Guard",      "#ffab70"),
    "SWITCH":    ("Switch",     "#ffab70"),
    "ROUTE":     ("Route",      "#79c0ff"),
    "HINT":      ("Operator",   "#ffd866"),
    "SYS":       ("System",     "#8b949e"),
    "ERR":       ("Error",      "#ff7b72"),
    "VIS":       ("Vision",     "#56d4dd"),
}

STYLESHEET = """
QWidget#root { background: #0b0d10; }
QLabel#statusStrip {
    background: #12151a; color: #e6edf3;
    border-bottom: 2px solid #21262d;
    padding: 6px 18px; font-family: "DejaVu Sans Mono", monospace;
}
QLabel#objective {
    background: #12151a; color: #c9d1d9;
    border-bottom: 1px solid #21262d;
    padding: 8px 14px; font-family: "DejaVu Sans Mono", monospace; font-size: 15px;
}
QTextEdit#chat {
    background: #0b0d10; color: #d6dee6; border: none;
    font-family: "DejaVu Sans Mono", monospace; font-size: 16px;
    padding: 10px 14px;
}
QLabel#game { background: #000000; }
QFrame#divider { background: #21262d; }
"""


class StreamWindow(QMainWindow):
    def __init__(self, emu: EmbeddedMGBAClient, worker: AgentWorker, fullscreen: bool = True):
        super().__init__()
        self.emu = emu
        self.worker = worker
        self._scale = 4
        self._last_state: Optional[Any] = None
        self._objective = "starting"
        self._status: dict = {}
        self._started = time.time()

        self.setWindowTitle("Pokemon LeafGreen AI")
        self.setStyleSheet(STYLESHEET)

        screen = QApplication.primaryScreen()
        geom = screen.geometry() if screen else None
        sw = geom.width() if geom else 1920
        sh = geom.height() if geom else 1080
        self.resize(sw, sh)

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.status_lbl = QLabel("booting")
        self.status_lbl.setObjectName("statusStrip")
        nf = QFont("DejaVu Sans Mono")
        nf.setPixelSize(max(15, min(28, sh // 38)))
        self.status_lbl.setFont(nf)
        outer.addWidget(self.status_lbl)

        self.obj_lbl = QLabel("objective: --")
        self.obj_lbl.setObjectName("objective")
        outer.addWidget(self.obj_lbl)

        body = QWidget()
        body_row = QHBoxLayout(body)
        body_row.setContentsMargins(0, 0, 0, 0)
        body_row.setSpacing(0)
        outer.addWidget(body, 1)

        # Game viewport, integer scaled to the tallest fit that leaves room for chat.
        chat_w = max(420, int(sw * 0.30))
        avail_h = sh - self.status_lbl.sizeHint().height() - self.obj_lbl.sizeHint().height() - 8
        avail_w = sw - chat_w
        self._scale = max(1, min(avail_h // GBA_H, avail_w // GBA_W))
        gw, gh = GBA_W * self._scale, GBA_H * self._scale

        left = QWidget()
        left_row = QVBoxLayout(left)
        left_row.setContentsMargins(0, 0, 0, 0)
        left_row.addStretch(1)
        self.game_view = QLabel()
        self.game_view.setObjectName("game")
        self.game_view.setFixedSize(gw, gh)
        self.game_view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        left_row.addWidget(self.game_view, 0, Qt.AlignmentFlag.AlignCenter)
        left_row.addStretch(1)
        body_row.addWidget(left, 1)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedWidth(2)
        body_row.addWidget(divider)

        self.chat = QTextEdit()
        self.chat.setObjectName("chat")
        self.chat.setReadOnly(True)
        self.chat.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chat.document().setMaximumBlockCount(400)
        self.chat.setFixedWidth(chat_w)
        body_row.addWidget(self.chat)

        self._append("SYS", "System", f"viewport {gw}x{gh} at {self._scale}x, chat {chat_w}px")

        # 60 fps emulator tick
        self._emu_timer = QTimer(self)
        self._emu_timer.timeout.connect(self.step_and_render)
        self._emu_timer.start(16)

        # 1 s status refresh (step count and telemetry live on the worker)
        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self.refresh_status)
        self._status_timer.start(1000)
        self.refresh_status()

        if fullscreen:
            self.showFullScreen()
        else:
            self.show()

    # ---------- emulator ----------
    def step_and_render(self) -> None:
        self.emu.tick_frames(1)
        raw = self.emu.copy_frame_bytes()
        qimg = QImage(raw, GBA_W, GBA_H, GBA_W * 4, QImage.Format.Format_RGBX8888)
        pix = QPixmap.fromImage(qimg).scaled(
            GBA_W * self._scale,
            GBA_H * self._scale,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
        self.game_view.setPixmap(pix)

    # ---------- status ----------
    def refresh_status(self) -> None:
        st = self._last_state
        step = getattr(self.worker, "step_count", 0)
        stuck = getattr(self.worker, "stuck_count", 0)
        model = getattr(getattr(self.worker, "brain", None), "executor_model", "?")
        planner = getattr(getattr(self.worker, "brain", None), "planner_model", "?")
        bits = []
        if st is not None:
            bits.append(f"{st.map_name} ({st.x},{st.y})")
            bits.append(f"${st.money:,}" if isinstance(st.money, int) else f"${st.money}")
            party = " ".join(
                f"{p.nickname or p.species}:{p.level}" for p in st.party
            ) or "no party"
            bits.append(party)
            bits.append("BATTLE " + str(st.battle_type) if st.in_battle else "overworld")
        bits.append(f"step {step}")
        if stuck:
            bits.append(f"stuck {stuck}")
        bits.append(f"{planner} / {model}")
        self.status_lbl.setText("   |   ".join(bits))

    # ---------- signals ----------
    def on_state(self, state: Any) -> None:
        self._last_state = state

    def on_plan(self, plan: Any) -> None:
        objective = str(getattr(plan, "objective", "") or "").strip()
        if objective and objective != self._objective:
            self._objective = objective
            self.obj_lbl.setText("objective: " + objective)
            self._append("PLAN", "Strategist", objective)

    def on_status(self, payload: dict) -> None:
        self._status = payload or {}

    def on_log(self, level: str, title: str, detail: str) -> None:
        self._append(level, title, detail)

    # ---------- chat ----------
    def _append(self, level: str, title: str, detail: str) -> None:
        name, color = TAG_STYLE.get(str(level).upper(), (str(level).title() or "Log", "#8b949e"))
        ts = time.strftime("%H:%M:%S")
        head = f'<span style="color:#4d5560">[{ts}]</span> '
        body = f"{title} — {detail}" if detail else str(title)
        body = (
            body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        self.chat.append(
            head + f'<span style="color:{color};font-weight:bold">{name}</span> '
            f'<span style="color:#c9d1d9">{body}</span>'
        )
        self.chat.moveCursor(QTextCursor.MoveOperation.End)


def run_stream() -> None:
    import sys

    fullscreen = "--window" not in sys.argv
    paused = str(__import__("os").environ.get("STREAM_PAUSED", "")).strip() in ("1", "true", "yes")

    app = QApplication([])
    emu = EmbeddedMGBAClient(config.ROM_PATH, config.AUTOSAVE_PATH)
    worker = AgentWorker(emu_client=emu)
    win = StreamWindow(emu, worker, fullscreen=fullscreen)

    worker.state_updated.connect(win.on_state)
    worker.plan_updated.connect(win.on_plan)
    worker.status_updated.connect(win.on_status)
    worker.log_entry.connect(win.on_log)

    if paused:
        worker.set_paused(True)

    worker.start()
    try:
        app.exec()
    finally:
        try:
            if emu.connected:
                emu.close()
        except Exception:
            pass
