"""Unified Fullscreen 2002 GBA-Era PyQt6 Tabletop UI with Embedded mGBA 0.10.2."""

from __future__ import annotations

import datetime
import html as html_lib
import json
import subprocess
from typing import Any, Dict, List

from PyQt6.QtCore import QBuffer, QIODevice, Qt, QTimer
from PyQt6.QtGui import QFont, QImage, QKeyEvent, QPixmap, QTextOption
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import config
from .agent_loop import AgentWorker
from .embedded_mgba import EmbeddedMGBAClient, GBA_H, GBA_W
from .leafgreen_ram import BADGE_NAMES, GameState, PokemonInfo
from .mgba_client import KEY_BITS
from .ollama_brain import PlanState
from .web_ui import add_live_feed_entry, set_latest_frame_png, start_web_server

RETRO_2002_STYLESHEET = """
QWidget {
    background-color: #d4d0c8;
    color: #000000;
    font-family: "Verdana", "Tahoma", "DejaVu Sans", sans-serif;
    font-size: 15px;
}
QFrame#outerBevel {
    background-color: #d4d0c8;
    border-top: 2px solid #ffffff;
    border-left: 2px solid #ffffff;
    border-right: 2px solid #404040;
    border-bottom: 2px solid #404040;
}
QFrame#panelBox {
    background-color: #ece9d8;
    border-top: 2px solid #808080;
    border-left: 2px solid #808080;
    border-right: 2px solid #ffffff;
    border-bottom: 2px solid #ffffff;
}
QFrame#walkthroughBox {
    background-color: #ffffe1;
    border-top: 2px solid #808080;
    border-left: 2px solid #808080;
    border-right: 2px solid #ffffff;
    border-bottom: 2px solid #ffffff;
}
QFrame#partyCard {
    background-color: #e6e8f0;
    border-top: 2px solid #ffffff;
    border-left: 2px solid #ffffff;
    border-right: 2px solid #606060;
    border-bottom: 2px solid #606060;
}
QLabel#titleBar {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #000080, stop:1 #1084d0);
    color: #ffffff;
    font-family: "Tahoma", "Verdana", "DejaVu Sans", sans-serif;
    font-size: 17px;
    font-weight: bold;
    padding: 6px 10px;
    border-top: 1px solid #ffffff;
    border-left: 1px solid #ffffff;
    border-right: 2px solid #404040;
    border-bottom: 2px solid #404040;
}
QLabel#sectionHeader {
    background-color: #003366;
    color: #ffff00;
    font-family: "Verdana", "Tahoma", "DejaVu Sans", sans-serif;
    font-size: 14px;
    font-weight: bold;
    padding: 4px 8px;
    border-bottom: 2px solid #808080;
}
QLabel#pillOk {
    background-color: #006600;
    color: #ccffcc;
    border-top: 2px solid #66cc66;
    border-left: 2px solid #66cc66;
    border-right: 2px solid #003300;
    border-bottom: 2px solid #003300;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 14px;
}
QLabel#pillErr {
    background-color: #990000;
    color: #ffffcc;
    border-top: 2px solid #ff6666;
    border-left: 2px solid #ff6666;
    border-right: 2px solid #440000;
    border-bottom: 2px solid #440000;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 14px;
}
QLabel#pillInfo {
    background-color: #003399;
    color: #ffffff;
    border-top: 2px solid #6699ff;
    border-left: 2px solid #6699ff;
    border-right: 2px solid #001144;
    border-bottom: 2px solid #001144;
    padding: 4px 10px;
    font-weight: bold;
    font-size: 14px;
}
QPushButton {
    background-color: #d4d0c8;
    color: #000000;
    border-top: 2px solid #ffffff;
    border-left: 2px solid #ffffff;
    border-right: 2px solid #404040;
    border-bottom: 2px solid #404040;
    padding: 11px 10px;
    min-height: 28px;
    font-family: "Tahoma", "Verdana", "DejaVu Sans", sans-serif;
    font-size: 15px;
    font-weight: bold;
}
QPushButton:hover {
    background-color: #e4e0d8;
}
QPushButton:pressed {
    border-top: 2px solid #404040;
    border-left: 2px solid #404040;
    border-right: 2px solid #ffffff;
    border-bottom: 2px solid #ffffff;
    background-color: #c0bdb5;
}
QPushButton#startBtn {
    background-color: #2e8b57;
    color: #ffffff;
    border-top: 2px solid #98fb98;
    border-left: 2px solid #98fb98;
    border-right: 2px solid #14452b;
    border-bottom: 2px solid #14452b;
    font-size: 17px;
    padding: 14px 10px;
    min-height: 34px;
}
QPushButton#pauseBtn {
    background-color: #cc8800;
    color: #ffffff;
    border-top: 2px solid #ffee99;
    border-left: 2px solid #ffee99;
    border-right: 2px solid #664400;
    border-bottom: 2px solid #664400;
    font-size: 17px;
    padding: 14px 10px;
    min-height: 34px;
}
QPushButton#nudgeChip {
    background-color: #ccccff;
    color: #000066;
    border-top: 2px solid #ffffff;
    border-left: 2px solid #ffffff;
    border-right: 2px solid #444488;
    border-bottom: 2px solid #444488;
    padding: 7px 10px;
    font-size: 14px;
    text-decoration: underline;
}
QLineEdit {
    background-color: #ffffff;
    color: #000000;
    border-top: 2px solid #808080;
    border-left: 2px solid #808080;
    border-right: 2px solid #ffffff;
    border-bottom: 2px solid #ffffff;
    padding: 8px;
    font-size: 15px;
}
QTextEdit {
    background-color: #000022;
    color: #00ff66;
    border-top: 2px solid #808080;
    border-left: 2px solid #808080;
    border-right: 2px solid #ffffff;
    border-bottom: 2px solid #ffffff;
    font-family: "Courier New", "DejaVu Sans Mono", monospace;
    font-size: 14px;
}
QProgressBar {
    background-color: #ffffff;
    border-top: 2px solid #808080;
    border-left: 2px solid #808080;
    border-right: 2px solid #ffffff;
    border-bottom: 2px solid #ffffff;
    text-align: center;
    height: 18px;
    font-size: 12px;
    font-weight: bold;
    color: #000000;
}
QProgressBar::chunk {
    background-color: #00aa00;
}
"""

QT_TO_GBA_KEY = {
    Qt.Key.Key_Up: KEY_BITS["UP"],
    Qt.Key.Key_Down: KEY_BITS["DOWN"],
    Qt.Key.Key_Left: KEY_BITS["LEFT"],
    Qt.Key.Key_Right: KEY_BITS["RIGHT"],
    Qt.Key.Key_Z: KEY_BITS["A"],
    Qt.Key.Key_X: KEY_BITS["B"],
    Qt.Key.Key_Return: KEY_BITS["START"],
    Qt.Key.Key_Enter: KEY_BITS["START"],
    Qt.Key.Key_Backspace: KEY_BITS["SELECT"],
    Qt.Key.Key_Shift: KEY_BITS["SELECT"],
}


class PartySlotWidget(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("partyCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(7, 5, 7, 5)
        lay.setSpacing(3)

        top = QHBoxLayout()
        self.name_lbl = QLabel("[ Empty Slot ]")
        self.name_lbl.setStyleSheet("font-weight: bold; font-size: 15px; color: #666666; background: transparent;")
        self.lv_lbl = QLabel("")
        self.lv_lbl.setStyleSheet("font-size: 14px; color: #000080; font-weight: bold; background: transparent;")
        top.addWidget(self.name_lbl)
        top.addStretch()
        top.addWidget(self.lv_lbl)
        lay.addLayout(top)

        self.hp_bar = QProgressBar()
        self.hp_bar.setRange(0, 100)
        self.hp_bar.setValue(0)
        self.hp_bar.setFormat("")
        lay.addWidget(self.hp_bar)

        self.moves_lbl = QLabel("")
        self.moves_lbl.setStyleSheet("font-size: 12px; color: #333366; background: transparent;")
        self.moves_lbl.setWordWrap(True)
        lay.addWidget(self.moves_lbl)

    def update_mon(self, mon: PokemonInfo | None) -> None:
        if mon is None:
            self.name_lbl.setText("[ Empty Slot ]")
            self.name_lbl.setStyleSheet("font-weight: bold; font-size: 14px; color: #777777; background: transparent;")
            self.lv_lbl.setText("")
            self.hp_bar.setValue(0)
            self.hp_bar.setFormat("")
            self.moves_lbl.setText("")
            return

        if mon.nickname and mon.nickname.lower() != mon.species.lower():
            self.name_lbl.setText(f"{mon.nickname} ({mon.species})")
        else:
            self.name_lbl.setText(mon.species)
        self.name_lbl.setStyleSheet("font-weight: bold; font-size: 14px; color: #000000; background: transparent;")
        self.lv_lbl.setText(f"Lv.{mon.level}")
        pct = mon.hp_pct
        self.hp_bar.setValue(pct)
        self.hp_bar.setFormat(f"{mon.hp}/{mon.max_hp}")
        color = "#00aa00" if pct > 50 else ("#dd9900" if pct > 20 else "#cc0000")
        self.hp_bar.setStyleSheet(f"QProgressBar::chunk {{ background-color: {color}; }}")
        active_moves = [f"{m}({p})" for m, p in zip(mon.moves, mon.pp) if m != "-"]
        self.moves_lbl.setText(" | ".join(active_moves[:4]))


class MainTabletopWindow(QMainWindow):
    """Single true-fullscreen (1800x1200) 2002-themed tabletop window with embedded GBA."""

    def __init__(self, emu: EmbeddedMGBAClient, worker: AgentWorker):
        super().__init__()
        self.emu = emu
        self.worker = worker
        self._paused = False
        self._speed_mult = 1
        self._manual_mask = 0
        self._last_in_game = False
        self._ext_win: QWidget | None = None
        self._ext_view: QLabel | None = None
        self._web_frame_tick: int = 0

        self.setWindowTitle("Pokemon LeafGreen AI — Tabletop Edition")
        self.setStyleSheet(RETRO_2002_STYLESHEET)
        self.resize(config.SCREEN_W, config.SCREEN_H)

        central = QWidget()
        self.setCentralWidget(central)
        main_row = QHBoxLayout(central)
        main_row.setContentsMargins(0, 0, 0, 0)
        main_row.setSpacing(0)

        # ================= LEFT COLUMN (960px wide): 960x640 Game + 960x560 Deck =================
        left_col = QWidget()
        left_col.setFixedWidth(config.GAME_W)
        ll = QVBoxLayout(left_col)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)

        # Top-Left: Crisp 4x integer-scaled GBA viewport (960x640)
        self.game_view = QLabel()
        self.game_view.setFixedSize(config.GAME_W, config.GAME_H)
        self.game_view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.game_view.setStyleSheet("background-color: #000000;")
        ll.addWidget(self.game_view)

        # Bottom-Left: 2002 Trainer Card, Badges, Party, RAM Map & Touch Controls (960x560)
        deck = QWidget()
        dl = QVBoxLayout(deck)
        dl.setContentsMargins(6, 6, 6, 6)
        dl.setSpacing(6)

        top_card = QFrame()
        top_card.setObjectName("outerBevel")
        tl = QHBoxLayout(top_card)
        tl.setContentsMargins(8, 5, 8, 5)
        tl.setSpacing(8)
        self.loc_lbl = QLabel("LOCATION: Starting Embedded GBA...")
        self.loc_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #000080; background: transparent;")
        self.money_lbl = QLabel("$0")
        self.money_lbl.setStyleSheet("font-size: 16px; font-weight: bold; color: #006600; background: transparent;")
        self.mode_lbl = QLabel("INTRO / TITLE")
        self.mode_lbl.setObjectName("pillInfo")
        tl.addWidget(self.loc_lbl)
        tl.addStretch()
        tl.addWidget(self.money_lbl)
        tl.addWidget(self.mode_lbl)
        dl.addWidget(top_card)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(4)
        self.badge_labels: Dict[str, QLabel] = {}
        for bname in BADGE_NAMES:
            bl = QLabel(bname)
            bl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            bl.setStyleSheet(
                "background-color: #c0c0c0; color: #666666; "
                "border-top: 2px solid #808080; border-left: 2px solid #808080; "
                "border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; "
                "padding: 4px 6px; font-size: 13px; font-weight: bold;"
            )
            badge_row.addWidget(bl)
            self.badge_labels[bname] = bl
        dl.addLayout(badge_row)

        body = QHBoxLayout()
        body.setSpacing(6)

        ctrl_card = QFrame()
        ctrl_card.setObjectName("outerBevel")
        cl = QVBoxLayout(ctrl_card)
        cl.setContentsMargins(6, 5, 6, 5)
        cl.setSpacing(5)

        self.toggle_btn = QPushButton("⏸ PAUSE AI")
        self.toggle_btn.setObjectName("pauseBtn")
        self.toggle_btn.clicked.connect(self._toggle_pause)
        cl.addWidget(self.toggle_btn)

        step_btn = QPushButton("SINGLE STEP")
        step_btn.clicked.connect(self.worker.request_single_step)
        cl.addWidget(step_btn)

        replan_btn = QPushButton("REPLAN (12B)")
        replan_btn.clicked.connect(self.worker.request_replan)
        cl.addWidget(replan_btn)

        vis_btn = QPushButton("VISION CHECK")
        vis_btn.clicked.connect(self.worker.request_vision)
        cl.addWidget(vis_btn)

        screen_btn = QPushButton("SCREEN OFF")
        screen_btn.clicked.connect(self._turn_screen_off)
        cl.addWidget(screen_btn)

        sl_row = QHBoxLayout()
        sl_row.setSpacing(4)
        save_btn = QPushButton("SAVE")
        save_btn.clicked.connect(self.worker.request_save_state)
        load_btn = QPushButton("LOAD")
        load_btn.clicked.connect(self.worker.request_load_state)
        sl_row.addWidget(save_btn)
        sl_row.addWidget(load_btn)
        cl.addLayout(sl_row)

        bot_row = QHBoxLayout()
        bot_row.setSpacing(4)
        self.speed_btn = QPushButton("SPD: 1x")
        self.speed_btn.clicked.connect(self._cycle_speed)
        quit_btn = QPushButton("EXIT")
        quit_btn.setStyleSheet(
            "background-color: #aa2222; color: #ffffff; "
            "border-top: 2px solid #ff8888; border-left: 2px solid #ff8888; "
            "border-right: 2px solid #550000; border-bottom: 2px solid #550000;"
        )
        quit_btn.clicked.connect(self.close)
        bot_row.addWidget(self.speed_btn)
        bot_row.addWidget(quit_btn)
        cl.addLayout(bot_row)

        cl.addStretch()
        body.addWidget(ctrl_card, stretch=2)

        party_grid = QGridLayout()
        party_grid.setSpacing(5)
        self.party_slots: List[PartySlotWidget] = []
        for i in range(6):
            w_slot = PartySlotWidget()
            self.party_slots.append(w_slot)
            party_grid.addWidget(w_slot, i // 2, i % 2)
        body.addLayout(party_grid, stretch=5)

        map_card = QFrame()
        map_card.setObjectName("panelBox")
        ml = QVBoxLayout(map_card)
        ml.setContentsMargins(6, 5, 6, 5)
        ml.setSpacing(4)
        mt = QLabel("RAM COLLISION & SPATIAL MEMORY")
        mt.setObjectName("sectionHeader")
        ml.addWidget(mt)

        self.mem_lbl = QLabel("MEM: Learning map...")
        self.mem_lbl.setWordWrap(True)
        self.mem_lbl.setStyleSheet(
            "font-size: 12px; font-weight: bold; color: #003366; background-color: #dde8ff; "
            "border: 1px solid #6688bb; padding: 3px;"
        )
        ml.addWidget(self.mem_lbl)

        self.grid_lbl = QLabel("Loading ROM...")
        self.grid_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mono = QFont("Courier New", 12)
        mono.setBold(True)
        self.grid_lbl.setFont(mono)
        self.grid_lbl.setStyleSheet(
            "color: #00ff66; background-color: #001122; padding: 4px; "
            "border-top: 2px solid #808080; border-left: 2px solid #808080; "
            "border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff;"
        )
        ml.addWidget(self.grid_lbl, stretch=3)

        self.dialogue_lbl = QLabel("Text: —")
        self.dialogue_lbl.setWordWrap(True)
        self.dialogue_lbl.setStyleSheet(
            "font-size: 12px; color: #000000; background-color: #ffffe1; "
            "border: 1px solid #808080; padding: 3px;"
        )
        ml.addWidget(self.dialogue_lbl, stretch=1)
        body.addWidget(map_card, stretch=3)

        dl.addLayout(body, stretch=1)
        ll.addWidget(deck, stretch=1)
        main_row.addWidget(left_col)

        # ================= RIGHT COLUMN (840x1200): Brain, Walkthrough, Terminal, Nudge =================
        right_col = QWidget()
        right_col.setFixedWidth(config.SCREEN_W - config.GAME_W)
        rl = QVBoxLayout(right_col)
        rl.setContentsMargins(6, 6, 6, 6)
        rl.setSpacing(6)

        hdr_frame = QFrame()
        hdr_frame.setObjectName("outerBevel")
        hl = QVBoxLayout(hdr_frame)
        hl.setContentsMargins(4, 4, 4, 4)
        hl.setSpacing(4)

        title = QLabel("POKéMON LEAFGREEN AI  ::  NET-BRAIN v1.0")
        title.setObjectName("titleBar")
        hl.addWidget(title)

        badge_bar = QHBoxLayout()
        self.mgba_pill = QLabel("EMU: EMBEDDED")
        self.mgba_pill.setObjectName("pillOk")
        self.ollama_pill = QLabel("P5000: CHECKING")
        self.ollama_pill.setObjectName("pillErr")
        self.role_pill = QLabel("PAUSED")
        self.role_pill.setObjectName("pillInfo")
        self.stats_lbl = QLabel("Step: 0 | Stuck: 0 | 0.0 t/s")
        self.stats_lbl.setStyleSheet("font-size: 13px; color: #000066; font-weight: bold; background: transparent;")
        badge_bar.addWidget(self.mgba_pill)
        badge_bar.addWidget(self.ollama_pill)
        badge_bar.addWidget(self.role_pill)
        badge_bar.addStretch()
        badge_bar.addWidget(self.stats_lbl)
        hl.addLayout(badge_bar)
        rl.addWidget(hdr_frame)

        plan_card = QFrame()
        plan_card.setObjectName("walkthroughBox")
        pl = QVBoxLayout(plan_card)
        pl.setContentsMargins(6, 6, 6, 6)
        pl.setSpacing(5)

        self.milestone_lbl = QLabel("WALKTHROUGH :: 00_pallet_to_parcel")
        self.milestone_lbl.setObjectName("sectionHeader")
        pl.addWidget(self.milestone_lbl)

        self.objective_lbl = QLabel("<b>Current Goal:</b> Initializing AI Strategist...")
        self.objective_lbl.setWordWrap(True)
        self.objective_lbl.setStyleSheet("font-size: 16px; color: #000080; background: transparent;")
        pl.addWidget(self.objective_lbl)

        self.checklist_lbl = QLabel("")
        self.checklist_lbl.setWordWrap(True)
        self.checklist_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.checklist_lbl.setStyleSheet("font-size: 14px; color: #000000; background: transparent;")
        pl.addWidget(self.checklist_lbl)

        self.advice_lbl = QLabel("")
        self.advice_lbl.setWordWrap(True)
        self.advice_lbl.setStyleSheet(
            "font-size: 14px; color: #660066; background-color: #fff2cc; "
            "border: 1px solid #cc9933; padding: 6px;"
        )
        pl.addWidget(self.advice_lbl)
        rl.addWidget(plan_card, stretch=4)

        log_card = QFrame()
        log_card.setObjectName("outerBevel")
        logl = QVBoxLayout(log_card)
        logl.setContentsMargins(5, 5, 5, 5)
        logl.setSpacing(4)
        log_hdr = QLabel("LIVE AI TERMINAL :: 12B STRATEGIST + 4B EXECUTOR STREAM")
        log_hdr.setObjectName("sectionHeader")
        logl.addWidget(log_hdr)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.log_view.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        logl.addWidget(self.log_view)
        rl.addWidget(log_card, stretch=6)

        main_row.addWidget(right_col, stretch=1)

        for b in (self.toggle_btn, step_btn, replan_btn, vis_btn, screen_btn, save_btn, load_btn, self.speed_btn, quit_btn):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.log_view.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        # 60 FPS emulator tick & render timer
        self._emu_timer = QTimer(self)
        self._emu_timer.timeout.connect(self.step_and_render)
        self._emu_timer.start(16)

    def step_and_render(self) -> None:
        self.emu.tick_frames(self._speed_mult)
        raw = self.emu.copy_frame_bytes()
        qimg = QImage(raw, GBA_W, GBA_H, GBA_W * 4, QImage.Format.Format_RGBX8888)
        pix = QPixmap.fromImage(qimg).scaled(
            config.GAME_W,
            config.GAME_H,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
        self.game_view.setPixmap(pix)
        self._web_frame_tick += 1
        if self._web_frame_tick % 6 == 0:
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            qimg.save(buf, "PNG")
            set_latest_frame_png(bytes(buf.data()))
        if self._ext_view is not None:
            ext_pix = QPixmap.fromImage(qimg).scaled(
                self._ext_view.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
            self._ext_view.setPixmap(ext_pix)

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self.worker.set_paused(self._paused)
        if self._paused:
            self.toggle_btn.setText("▶ START AI")
            self.toggle_btn.setObjectName("startBtn")
        else:
            self.toggle_btn.setText("⏸ PAUSE AI")
            self.toggle_btn.setObjectName("pauseBtn")
        self.toggle_btn.style().polish(self.toggle_btn)

    def _cycle_speed(self) -> None:
        self._speed_mult = {1: 2, 2: 4, 4: 1}[self._speed_mult]
        self.speed_btn.setText(f"SPD: {self._speed_mult}x")

    def _turn_screen_off(self) -> None:
        """Turn off Surface display via X11 DPMS after touch release; any tap wakes it."""
        def _blank() -> None:
            try:
                subprocess.Popen(["xset", "dpms", "force", "off"])
            except Exception:
                pass
        QTimer.singleShot(500, _blank)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()
            return
        bit = QT_TO_GBA_KEY.get(event.key())
        if bit:
            self._manual_mask |= bit
            self.emu.set_manual_keys(self._manual_mask)
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        bit = QT_TO_GBA_KEY.get(event.key())
        if bit:
            self._manual_mask &= ~bit
            self.emu.set_manual_keys(self._manual_mask)
            return
        super().keyReleaseEvent(event)

    def on_status(self, st: Dict[str, Any]) -> None:
        if st["mgba_ok"]:
            self.mgba_pill.setText("EMU: EMBEDDED")
            self.mgba_pill.setObjectName("pillOk")
        else:
            self.mgba_pill.setText("EMU: ERROR")
            self.mgba_pill.setObjectName("pillErr")
        self.mgba_pill.style().polish(self.mgba_pill)

        if st["ollama_ok"]:
            self.ollama_pill.setText(f"P5000: {st['ollama_msg']}")
            self.ollama_pill.setObjectName("pillOk")
        else:
            self.ollama_pill.setText(f"P5000: {st['ollama_msg']}")
            self.ollama_pill.setObjectName("pillErr")
        self.ollama_pill.style().polish(self.ollama_pill)

        state_txt = "PAUSED" if st["paused"] else st["active_role"]
        self.role_pill.setText(state_txt)
        self.stats_lbl.setText(
            f"Step: {st['step_count']} | Stuck: {st['stuck_count']} | "
            f"{st['last_tps']} t/s ({st['last_latency_ms']}ms)"
        )

    def on_plan(self, plan: PlanState) -> None:
        self.milestone_lbl.setText(f"WALKTHROUGH :: {plan.milestone_id} — {plan.milestone_title}")
        self.objective_lbl.setText(f"<b>Current Goal:</b> {html_lib.escape(plan.objective)}")
        rows = []
        for item in plan.checklist:
            mark = "<font color='#008000'><b>[DONE]</b></font>" if item.get("done") else "<font color='#0000cc'><b>[TODO]</b></font>"
            rows.append(f"<tr><td width='58'>{mark}</td><td>{html_lib.escape(item.get('task', ''))}</td></tr>")
        if rows:
            self.checklist_lbl.setText(f"<table cellpadding='2' cellspacing='0'>{''.join(rows)}</table>")
        else:
            self.checklist_lbl.setText("<i>Building initial checklist...</i>")
        self.advice_lbl.setText(f"<b>Tip:</b> {html_lib.escape(plan.tactical_advice)}")

    def on_log(self, tag: str, title: str, detail: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        add_live_feed_entry(tag, title, detail)
        if tag == "ERR":
            print(f"[{ts}] [ERR] {title}: {detail}", flush=True)
        colors = {
            "PLAN": "#ff99ff",
            "ACT": "#00ff66",
            "ERR": "#ff5555",
            "HINT": "#ffcc00",
            "VIS": "#00ffff",
            "SYS": "#cccccc",
        }
        c = colors.get(tag, "#00ff66")
        t_esc = html_lib.escape(title)
        d_esc = html_lib.escape(detail)
        block = (
            f'<div style="margin-bottom:6px; line-height:1.25;">'
            f'<font color="#8888aa">[{ts}]</font> '
            f'<font color="{c}"><b>[{tag}] {t_esc}</b></font>'
        )
        if d_esc:
            block += f'<div style="margin-left:16px; color:#b0c4de;">&gt; {d_esc}</div>'
        block += "</div>"
        self.log_view.append(block)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def on_state(self, state: GameState) -> None:
        self._last_in_game = state.in_game
        self.loc_lbl.setText(f"LOCATION: {state.map_name} ({state.x}, {state.y}) [{state.facing}]")
        self.money_lbl.setText(f"${state.money:,}")
        mode = "INTRO / TITLE" if not state.in_game else (f"BATTLE ({state.battle_type})" if state.in_battle else "OVERWORLD")
        self.mode_lbl.setText(mode)

        earned = set(state.badges)
        for bname, lbl in self.badge_labels.items():
            if bname in earned:
                lbl.setStyleSheet(
                    "background-color: #ffcc00; color: #000080; "
                    "border-top: 2px solid #ffffaa; border-left: 2px solid #ffffaa; "
                    "border-right: 2px solid #996600; border-bottom: 2px solid #996600; "
                    "padding: 4px 6px; font-size: 13px; font-weight: bold;"
                )
            else:
                lbl.setStyleSheet(
                    "background-color: #c0c0c0; color: #666666; "
                    "border-top: 2px solid #808080; border-left: 2px solid #808080; "
                    "border-right: 2px solid #ffffff; border-bottom: 2px solid #ffffff; "
                    "padding: 4px 6px; font-size: 13px; font-weight: bold;"
                )

        for i in range(6):
            mon = state.party[i] if i < len(state.party) else None
            self.party_slots[i].update_mon(mon)

        if state.map_memory_hud:
            self.mem_lbl.setText(state.map_memory_hud)
        elif not state.in_game:
            self.mem_lbl.setText("MEM: Title / Intro Sequence")

        if state.in_battle and state.enemy:
            e = state.enemy
            self.grid_lbl.setTextFormat(Qt.TextFormat.PlainText)
            self.grid_lbl.setText(
                f"== BATTLE ==\n\n{e.species}\nLv.{e.level}\nHP: {e.hp}/{e.max_hp}\n({e.hp_pct}%)"
            )
        elif state.hud_grid_html:
            self.grid_lbl.setTextFormat(Qt.TextFormat.RichText)
            self.grid_lbl.setText(state.hud_grid_html)
        elif state.local_grid_ascii:
            self.grid_lbl.setTextFormat(Qt.TextFormat.PlainText)
            self.grid_lbl.setText(state.local_grid_ascii)
        else:
            self.grid_lbl.setTextFormat(Qt.TextFormat.PlainText)
            self.grid_lbl.setText("No Overworld Map\n(Title / Menu)")

        self.dialogue_lbl.setText(f"Text: {state.dialogue[:85]}" if state.dialogue else "Text: —")

    def closeEvent(self, event) -> None:
        self._emu_timer.stop()
        self.worker.stop_worker()
        self.worker.wait(2000)
        if self._last_in_game:
            try:
                self.emu.save_state(str(config.AUTOSAVE_PATH))
                self.worker._save_plan_state()
            except Exception:
                pass
        self.emu.close()
        if self._ext_win is not None:
            self._ext_win.close()
        super().closeEvent(event)


def _create_external_game_window(app: QApplication) -> tuple[QWidget, QLabel] | None:
    """Create a fullscreen game-only mirror window on the secondary display if attached."""
    screens = app.screens()
    if len(screens) < 2:
        return None
    primary = app.primaryScreen()
    ext_screen = next((s for s in screens if s != primary), screens[1])
    ext_win = QWidget()
    ext_win.setWindowTitle("Pokemon LeafGreen AI — External Display")
    ext_win.setStyleSheet("background-color: #000000;")
    layout = QVBoxLayout(ext_win)
    layout.setContentsMargins(0, 0, 0, 0)
    lbl = QLabel()
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setStyleSheet("background-color: #000000;")
    layout.addWidget(lbl)
    geom = ext_screen.geometry()
    ext_win.setGeometry(geom)
    ext_win.showFullScreen()
    return ext_win, lbl


def _write_screens_info(app: QApplication) -> None:
    """Record attached X11 screens for the Web UI."""
    try:
        info = []
        for idx, s in enumerate(app.screens()):
            g = s.geometry()
            info.append({"index": idx, "name": s.name(), "geom": f"{g.width()}x{g.height()}+{g.x()}+{g.y()}"})
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        (config.STATE_DIR / "screens.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    except OSError:
        pass


def _apply_display_mode(app: QApplication, win: MainTabletopWindow, mode: str) -> None:
    """Place HUD and external game-only mirror windows according to display_mode."""
    screens = app.screens()
    primary = app.primaryScreen() or (screens[0] if screens else None)
    secondary = next((s for s in screens if s != primary), None)
    if primary is None:
        return

    if mode == "hud_only" or secondary is None:
        if win._ext_win is not None:
            win._ext_win.hide()
        target = secondary if (mode == "hud_ext_only" and secondary is not None) else primary
        win.setGeometry(target.geometry())
        win.showFullScreen()
        return

    if mode == "hud_ext_only":
        if win._ext_win is not None:
            win._ext_win.hide()
        win.setGeometry(secondary.geometry())
        win.showFullScreen()
        return

    hud_scr, game_scr = (secondary, primary) if mode == "hud_ext_game_primary" else (primary, secondary)
    win.setGeometry(hud_scr.geometry())
    win.showFullScreen()
    if win._ext_win is not None:
        win._ext_win.setGeometry(game_scr.geometry())
        win._ext_win.showFullScreen()


def run_hud() -> None:
    app = QApplication([])
    _write_screens_info(app)
    emu = EmbeddedMGBAClient(config.ROM_PATH, config.AUTOSAVE_PATH)
    worker = AgentWorker(emu_client=emu)

    win = MainTabletopWindow(emu, worker)
    start_web_server(config.WEB_UI_HOST, config.WEB_UI_PORT)
    ext = _create_external_game_window(app)
    if ext is not None:
        win._ext_win, win._ext_view = ext
    worker.state_updated.connect(win.on_state)
    worker.plan_updated.connect(win.on_plan)
    worker.status_updated.connect(win.on_status)
    worker.log_entry.connect(win.on_log)

    last_mode = ["hud_primary_game_ext"]
    try:
        if config.RUNTIME_CONFIG_PATH.exists():
            rt = json.loads(config.RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
            last_mode[0] = str(rt.get("display_mode") or last_mode[0])
    except Exception:
        pass
    _apply_display_mode(app, win, last_mode[0])

    def _poll_display_mode() -> None:
        try:
            if config.RUNTIME_CONFIG_PATH.exists():
                rt = json.loads(config.RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
                m = str(rt.get("display_mode") or "hud_primary_game_ext")
                if m != last_mode[0]:
                    last_mode[0] = m
                    _apply_display_mode(app, win, m)
        except Exception:
            pass

    disp_timer = QTimer(win)
    disp_timer.timeout.connect(_poll_display_mode)
    disp_timer.start(1500)

    worker.start()

    try:
        app.exec()
    finally:
        if emu.connected:
            emu.close()
