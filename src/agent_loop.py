"""Background AI agent loop connecting mGBA RAM state, WorldMemory, A* pathfinder, and dual Ollama models.

CODE QUALITY NOTE:
- Hotspot module (2,820 LOC; 12 broad `except Exception` handlers).
- `AgentWorker._run_iteration` (~768 LOC) and `AgentWorker._execute_tool` (~863 LOC) combine
  loop orchestration, battle dispatch, menu/UI recovery, pathfinding, and tool execution.
- Refactoring target: split battle/menu handlers, movement/warp tools, and planner/executor
  dispatch into dedicated helper modules while keeping `AgentWorker` as a thin coordinator.
- Guard invariant: non-LLM steps (battles, deterministic handlers) leave `eres = None`;
  always guard `eres` before reading attributes.
"""

from __future__ import annotations

import json
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QThread, pyqtSignal

from . import config
from .gen3_charset import LeafGreenRomTables
from .gen3_battle import Gen3BattleEngine
from .leafgreen_ram import (
    BAG_MENU_CB2S,
    GameState,
    LeafGreenRAMReader,
    PARTY_MENU_CB2S,
    ROM_CB2_BATTLE_MAIN,
    ROM_CB2_BUY_MENU,
    ROM_CB2_OVERWORLD,
    ROM_CB2_OVERWORLD_BASIC,
    ROM_CB2_POKE_STORAGE,
)
from .run_journal import RunJournal
from .state_snapshot import write_snapshot
from .mgba_client import MGBAClient
from .ollama_brain import LLMResult, OllamaBrain, PlanState
from .world_memory import WorldMemory

DIR_DELTA = {
    "UP": (0, -1),
    "DOWN": (0, 1),
    "LEFT": (-1, 0),
    "RIGHT": (1, 0),
}

# Moves that do no damage. battle_move prefers a damaging slot so fights end fast.
STATUS_MOVES = {
    "tail whip", "withdraw", "harden", "string shot", "splash", "growl", "leer",
    "sand attack", "sweet scent", "charm", "defense curl", "focus energy",
    "screech", "supersonic", "thunder wave", "sleep powder", "stun spore",
    "poison powder", "confuse ray", "double team", "minimize", "agility",
    "swords dance", "calm mind", "rest", "recover", "growth", "hypnosis",
    "sing", "flash", "teleport", "whirlwind", "roar", "safeguard", "mist",
}

ELECTRICAL_COMPONENT_NAMES = [
    "Resistor", "Capacitor", "Inductor", "Diode", "Triode",
    "Mosfet", "Relay", "Fuse", "Coil", "Varistor",
    "Zener", "Solenoid", "Shunt", "Ferrite", "Buzzer",
    "Choke", "Crystal", "Jumper", "OpAmp", "Thyristor",
    "Breaker", "Contactor", "Busbar", "Rectifier", "Inverter",
    "Regulator", "Harness", "Heatsink", "Backplane", "Snubber",
]


class AgentWorker(QThread):
    """Runs the emulator polling + spatial memory + dual-model AI loop without blocking PyQt6."""

    state_updated = pyqtSignal(object)            # GameState
    plan_updated = pyqtSignal(object)             # PlanState
    status_updated = pyqtSignal(dict)             # connection & telemetry metrics
    log_entry = pyqtSignal(str, str, str)         # level/tag, title, detail

    def __init__(self, emu_client=None, parent=None):
        super().__init__(parent)
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)

        self.tables = LeafGreenRomTables(config.ROM_PATH)
        self._embedded = emu_client is not None
        self.client = emu_client if emu_client is not None else MGBAClient(config.MGBA_HOST, config.MGBA_PORT)
        self.reader = LeafGreenRAMReader(self.client, self.tables)
        self.brain = OllamaBrain()
        self.memory = WorldMemory(config.WORLD_MEMORY_PATH)
        self.battle_engine = Gen3BattleEngine(config.ROM_PATH)

        self.plan = self._load_plan_state()
        self.journal = RunJournal.load(config.JOURNAL_PATH, seed_plan=self.plan, step=0)
        self._journal_mtime: float = (
            config.JOURNAL_PATH.stat().st_mtime if config.JOURNAL_PATH.exists() else 0.0
        )
        self._prev_state: Optional[GameState] = None
        self._last_obj_status: str = "continue"
        self._stop_flag = False
        self._paused = False
        self._single_step_requested = False
        self._force_replan_requested = False
        self._force_vision_requested = False
        self._save_state_requested = False
        self._load_state_requested = False
        self._pending_hint = ""

        self.step_count = 0
        self.stuck_count = 0
        self._last_sig: Optional[Tuple[Any, ...]] = None
        self._last_progress_sig: Optional[Tuple[Any, ...]] = None
        self._pos_stagnant_count: int = 0
        self._battle_plan: Optional[Dict[str, Any]] = None
        self._battle_switches_by_enemy: Dict[Tuple[int, int], List[int]] = {}
        self._last_map_key: Optional[Tuple[int, int]] = None
        self._last_in_game: bool = False
        self._last_badge_count: int = 0
        self._last_in_battle: bool = False
        self._last_party_sig: Tuple[Any, ...] = ()
        self._last_key_items: Tuple[str, ...] = ()
        self._last_pokedex: bool = False
        self._last_move_dir: str = ""

        self._recent_actions: List[str] = []
        # (map, x, y) -> count of interact_at presses that produced no new dialogue.
        # Three repeats of a dead tile was the Oak's Lab loop.
        self._dead_targets: Dict[Any, int] = {}
        self._recent_events: List[str] = []
        self._recent_positions: List[Tuple[int, int, int, int]] = []
        self._recent_maps: List[str] = []
        self._warp_attempts: Dict[Tuple[int, int, int, int], int] = {}
        self._blocked_edges: Dict[Tuple[int, int], Any] = {}
        self._edge_weights: Dict[Tuple[int, int], Dict[Tuple[Tuple[int, int], Tuple[int, int]], float]] = {}
        self._last_action_sig: Optional[Tuple[Any, ...]] = None
        self._repeat_action_count: int = 0
        self._last_emergency_step: int = -100
        self._disabled_moves: set = set()
        self._run_failed_in_battle: bool = False
        self._last_failed_sig: Optional[Tuple[Any, ...]] = None
        self._failed_sig_count: int = 0
        self._plan_mtime: float = 0.0
        self._runtime_cfg_mtime: float = 0.0
        self._player_name: str = "Hugo"
        self._rival_name: str = "Clank"
        self._names_confirmed: bool = False

        self._ollama_ok = False
        self._ollama_models: List[str] = []
        self._ollama_msg = "Checking..."
        self._last_health_check = 0.0
        self._active_role = "IDLE"
        self._last_tps = 0.0
        self._last_latency_ms = 0

    def _load_plan_state(self) -> PlanState:
        """Start fresh from RAM state on boot; only preserve milestone_id if saved."""
        mid = "00_pallet_to_parcel"
        if config.PLAN_STATE_PATH.exists():
            try:
                self._plan_mtime = config.PLAN_STATE_PATH.stat().st_mtime
                d = json.loads(config.PLAN_STATE_PATH.read_text(encoding="utf-8"))
                if d.get("milestone_id"):
                    mid = str(d["milestone_id"])
            except Exception:
                pass
        return PlanState(
            milestone_id=mid,
            milestone_title="",
            objective="Build fresh plan from live RAM state.",
            checklist=[],
            tactical_advice="",
            reasoning="Fresh startup state.",
        )
        return PlanState()

    def _save_plan_state(self) -> None:
        try:
            config.PLAN_STATE_PATH.write_text(json.dumps(self.plan.to_dict(), indent=2), encoding="utf-8")
            self._plan_mtime = config.PLAN_STATE_PATH.stat().st_mtime
        except OSError:
            pass

    def _sync_web_overrides(self) -> None:
        """Pick up live plan edits or nudges submitted from the Web UI."""
        try:
            if config.PLAN_STATE_PATH.exists():
                mtime = config.PLAN_STATE_PATH.stat().st_mtime
                if mtime > self._plan_mtime + 1e-6:
                    self.plan = self._load_plan_state()
                    if self.plan.objective and self.plan.objective != "Build fresh plan from live RAM state.":
                        self.journal.set_objective(self.plan.objective, self.step_count)
                        self._save_journal()
                    self.plan_updated.emit(self.plan)
                    self.log_entry.emit("SYS", "Plan Updated (Web UI)", self.plan.objective)
        except OSError:
            pass
        hint_path = config.STATE_DIR / "web_hint.txt"
        try:
            if hint_path.exists():
                hint_txt = hint_path.read_text(encoding="utf-8").strip()
                hint_path.unlink(missing_ok=True)
                if hint_txt:
                    self._pending_hint = hint_txt
                    self._force_replan_requested = True
                    self.log_entry.emit("HINT", "Web UI Nudge", hint_txt)
        except OSError:
            pass
        try:
            if config.RUNTIME_CONFIG_PATH.exists():
                cmtime = config.RUNTIME_CONFIG_PATH.stat().st_mtime
                if cmtime > self._runtime_cfg_mtime + 1e-6:
                    self._runtime_cfg_mtime = cmtime
                    cfg = json.loads(config.RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
                    new_host = str(cfg.get("ollama_host", "")).strip().rstrip("/")
                    if new_host and new_host != self.brain.host:
                        self.brain.host = new_host
                        self._last_health_check = 0.0
                        self.log_entry.emit("SYS", "Ollama Host Updated (Web UI)", new_host)
                    for k_attr, k_json in (("planner_model", "planner_model"), ("executor_model", "executor_model"), ("emergency_model", "emergency_model")):
                        mv = str(cfg.get(k_json, "")).strip()
                        if mv and mv != getattr(self.brain, k_attr, ""):
                            setattr(self.brain, k_attr, mv)
                    pn = "".join(ch for ch in str(cfg.get("player_name", "")) if ch.isalpha())[:7]
                    rn = "".join(ch for ch in str(cfg.get("rival_name", "")) if ch.isalpha())[:7]
                    if pn:
                        self._player_name = pn
                    if rn:
                        self._rival_name = rn
                    if cfg.get("names_confirmed"):
                        self._names_confirmed = True
        except Exception:
            pass
        self._sync_journal_override()
        ctrl_path = config.STATE_DIR / "web_control.txt"
        try:
            if ctrl_path.exists():
                cmd = ctrl_path.read_text(encoding="utf-8").strip().lower()
                ctrl_path.unlink(missing_ok=True)
                if cmd == "pause":
                    self.set_paused(True)
                    self.log_entry.emit("SYS", "Remote Pause (Web UI)", "AI paused")
                elif cmd == "resume":
                    self.set_paused(False)
                    self.log_entry.emit("SYS", "Remote Resume (Web UI)", "AI resumed")
                elif cmd == "step":
                    self.request_single_step()
                elif cmd == "replan":
                    self.request_replan()
                elif cmd == "save":
                    self.request_save_state()
                elif cmd == "load":
                    self.request_load_state()
        except OSError:
            pass

    def _save_journal(self) -> None:
        self.journal.save(config.JOURNAL_PATH)
        try:
            if config.JOURNAL_PATH.exists():
                self._journal_mtime = config.JOURNAL_PATH.stat().st_mtime
        except OSError:
            pass

    def _sync_journal_override(self) -> None:
        try:
            if config.JOURNAL_PATH.exists():
                jmtime = config.JOURNAL_PATH.stat().st_mtime
                if jmtime > self._journal_mtime + 1e-6:
                    self._journal_mtime = jmtime
                    self.journal = RunJournal.load(config.JOURNAL_PATH)
                    if self.journal.objective and self.journal.objective != self.plan.objective:
                        self.plan.objective = self.journal.objective
                        self._save_plan_state()
                        self.plan_updated.emit(self.plan)
                    self.log_entry.emit("SYS", "Journal Updated (Web UI)", self.journal.objective)
        except OSError:
            pass

    def _append_run_log(self, entry: Dict[str, Any]) -> None:
        try:
            if config.RUN_LOG_PATH.exists() and config.RUN_LOG_PATH.stat().st_size >= config.RUN_LOG_MAX_BYTES:
                for idx in (2, 1):
                    src_r = config.RUN_LOG_PATH.with_name(f"run_log.{idx}.jsonl")
                    dst_r = config.RUN_LOG_PATH.with_name(f"run_log.{idx + 1}.jsonl")
                    if src_r.exists():
                        src_r.replace(dst_r)
                config.RUN_LOG_PATH.replace(config.RUN_LOG_PATH.with_name("run_log.1.jsonl"))
            with config.RUN_LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # --- Thread-safe HUD controls ---
    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        if paused and self.client.connected:
            try:
                self.client.clear_keys()
            except Exception:
                pass
        self.log_entry.emit("SYS", "Agent Paused" if paused else "Agent Running", "")

    def request_single_step(self) -> None:
        self._single_step_requested = True

    def request_replan(self) -> None:
        self._force_replan_requested = True
        self.log_entry.emit("PLAN", "Manual Replan Queued", f"Will invoke {self.brain.planner_model}")

    def request_vision(self) -> None:
        self._force_vision_requested = True
        self.log_entry.emit("VIS", "Vision Check Queued", "Next turn will capture and inspect GBA screen")

    def request_save_state(self) -> None:
        self._save_state_requested = True
        self.log_entry.emit("SYS", "Save State Queued", f"Saving to {config.AUTOSAVE_PATH.name}...")

    def request_load_state(self) -> None:
        self._load_state_requested = True
        self.log_entry.emit("SYS", "Load State Queued", f"Loading {config.AUTOSAVE_PATH.name}...")

    def set_user_hint(self, hint: str) -> None:
        self._pending_hint = hint.strip()
        if self._pending_hint:
            self._force_replan_requested = True
            self.log_entry.emit("HINT", "Note", self._pending_hint)

    # --- Scripted route override (state/route.json) ---
    # Format: [{"map":"MtMoon_B2F","x":14,"y":8},{"op":"press","button":"A"}]
    # A step with x/y = walk_to that tile. {"op":"press"} taps a button once.
    # Steps whose "map" != current map are held until the map matches.
    def _reload_route(self) -> None:
        path = config.ROUTE_PATH
        try:
            mtime = path.stat().st_mtime
        except OSError:
            self._route = []
            self._route_mtime = None
            return
        if mtime == getattr(self, "_route_mtime", None):
            return
        self._route_mtime = mtime
        try:
            steps = json.loads(path.read_text())
        except Exception:
            steps = []
        self._route = steps if isinstance(steps, list) else []
        if self._route:
            self.log_entry.emit("ROUTE", "Route Loaded", f"{len(self._route)} steps from {path.name}")

    def _next_route_action(self, state: GameState) -> Optional[Dict[str, Any]]:
        self._reload_route()
        route = getattr(self, "_route", [])
        if not route:
            return None
        if state.in_battle or state.field_locked:
            return None  # battles and dialogue stay with the model
        while route:
            step = route[0]
            if not isinstance(step, dict):
                route.pop(0)
                continue
            step_map = step.get("map")
            if step_map and step_map != state.map_name:
                # Route is ordered; a step for another map is either already behind us or
                # not reachable yet. Drop it instead of freezing the whole route, which
                # used to hand control back to the model mid-route.
                route.pop(0)
                continue
            if "x" in step and "y" in step:
                if (state.x, state.y) == (int(step["x"]), int(step["y"])):
                    route.pop(0)
                    continue
                return {"tool": "walk_to", "x": int(step["x"]), "y": int(step["y"]), "avoid_warp_tiles": True}
            if str(step.get("op", "")).lower() == "press":
                route.pop(0)
                return {"tool": "press", "button": step.get("button", "A"), "times": int(step.get("times", 1))}
            if str(step.get("op", "")).lower() == "tool" and step.get("tool"):
                route.pop(0)
                payload = {"tool": step["tool"]}
                payload.update(step.get("args") or {})
                return payload
            route.pop(0)
        return None

    def _get_blocked_edges(self, mkey: Tuple[int, int]) -> set:
        """Return currently active (unexpired) temporary blocked edges for map key."""
        raw = self._blocked_edges.get(mkey)
        if not raw:
            return set()
        if isinstance(raw, set):
            return set(raw)
        if isinstance(raw, dict):
            now_step = int(getattr(self, "step_count", 0))
            expired = [e for e, exp in raw.items() if now_step >= exp]
            for e in expired:
                raw.pop(e, None)
            return set(raw.keys())
        return set()

    def _add_blocked_edge(self, mkey: Tuple[int, int], edge: Tuple[Tuple[int, int], Tuple[int, int]], ttl: int = 18) -> None:
        """Record a temporary blocked edge with step TTL so moving NPCs never permanently sever corridors."""
        raw = self._blocked_edges.get(mkey)
        if raw is None:
            raw = {}
            self._blocked_edges[mkey] = raw
        if isinstance(raw, set):
            if len(raw) < 128:
                raw.add(edge)
        elif isinstance(raw, dict):
            if len(raw) >= 128:
                oldest = min(raw.items(), key=lambda kv: kv[1])[0]
                raw.pop(oldest, None)
            raw[edge] = int(getattr(self, "step_count", 0)) + ttl

    def stop_worker(self) -> None:
        self._stop_flag = True

    # --- Main Loop ---
    def run(self) -> None:
        self.plan_updated.emit(self.plan)
        emu_mode = "Embedded libmgba 0.10.2" if self._embedded else f"TCP {config.MGBA_HOST}:{config.MGBA_PORT}"
        self.log_entry.emit(
            "SYS",
            "LeafGreen AI Ready",
            f"{emu_mode} | Planner={self.brain.planner_model} | Executor={self.brain.executor_model}",
        )

        while not self._stop_flag:
            try:
                self._run_iteration()
            except Exception as exc:
                import traceback
                tb = traceback.format_exc()
                print(f"[AgentWorker] Unhandled loop error:\n{tb}", flush=True)
                self.log_entry.emit("ERR", "AgentLoop Exception", str(exc))
                time.sleep(2.0)

    # CODE QUALITY: Long method (~768 LOC). Coordinates RAM polling, battle/UI dispatch,
    # planner/executor calls, journal/world-memory updates, autosave, and run logging.
    # Extract per-phase helpers (e.g. `_step_battle`, `_step_planner`, `_record_step`) carefully
    # while preserving `eres = None` guards on deterministic/non-LLM paths.
    def _run_iteration(self) -> None:
        while not self._stop_flag:
            self._sync_web_overrides()
            now = time.time()
            if now - self._last_health_check >= 6.0:
                self._ollama_ok, self._ollama_models, self._ollama_msg = self.brain.check_health()
                self._last_health_check = now

            if not self.client.connected:
                if self.client.connect():
                    self.log_entry.emit("SYS", "mGBA Bridge Connected", f"{config.MGBA_HOST}:{config.MGBA_PORT}")
                else:
                    self._emit_status(mgba_ok=False)
                    time.sleep(1.0)
                    continue

            try:
                state = self.reader.read_state()
                if state.in_battle:
                    targets: Dict[str, Any] = {}
                else:
                    trans_msg = self.memory.observe(state, self.reader, self.step_count, self._last_move_dir)
                    if trans_msg:
                        self._recent_events.append(trans_msg)
                        self.memory.save()
                    blocked_edges = self._get_blocked_edges((state.map_group, state.map_num))
                    targets = self.memory.find_frontiers_and_targets(
                        state, self.reader, self.step_count, self.plan.objective,
                        blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                    )
                    targets["map_routes"] = self.memory.find_map_routes(
                        state.map_name,
                        max_depth=6,
                        edge_penalties=self.journal.map_edge_penalties(),
                        reachable_exit_dirs={e["dir"] for e in targets.get("exits", [])},
                        reachable_warp_coords={(int(w["x"]), int(w["y"])) for w in targets.get("warps", [])},
                    )
                self._emit_hud_state(state, targets if not state.in_battle else None)
            except Exception as exc:
                self.log_entry.emit("ERR", "mGBA Read Failed", str(exc))
                if not self._embedded:
                    self.client.close()
                self._emit_status(mgba_ok=False)
                time.sleep(1.0)
                continue

            self._emit_status(mgba_ok=True)

            if self._save_state_requested:
                self._save_state_requested = False
                self._save_checkpoint("Manual save")

            if self._load_state_requested:
                self._load_state_requested = False
                self._load_checkpoint()

            should_step = (not self._paused) or self._single_step_requested
            if not should_step:
                time.sleep(0.30)
                continue

            self._single_step_requested = False

            if not self._ollama_ok:
                self._ollama_ok, self._ollama_models, self._ollama_msg = self.brain.check_health()
                if not self._ollama_ok:
                    self.log_entry.emit("ERR", "Remote Ollama Offline", f"{self.brain.host} — {self._ollama_msg}")
                    time.sleep(2.5)
                    continue

            # On a brand-new save (not in_game yet), wait for Player/Rival names in Web UI if not yet confirmed
            if not state.in_game and not self._names_confirmed and not config.AUTOSAVE_PATH.exists():
                self._active_role = "WAITING FOR NAMES (Web UI :8770)"
                self._emit_status(mgba_ok=True)
                time.sleep(0.5)
                continue

            # Stuck & oscillation tracking (catches both frozen tile and 2-3 tile pacing loops)
            pos_sig = (state.map_group, state.map_num, state.x, state.y)
            self._recent_positions.append(pos_sig)
            if len(self._recent_positions) > 12:
                self._recent_positions = self._recent_positions[-12:]
            oscillating = (
                state.in_game
                and not state.in_battle
                and not state.field_locked
                and len(self._recent_positions) >= 6
                and len(set(self._recent_positions[-6:])) <= 2
            )

            battle_sig = (
                (
                    state.enemy.species_id if state.enemy else 0,
                    state.enemy.hp if state.enemy else -1,
                    state.active_battle_slot,
                    tuple(p.hp for p in state.party),
                    tuple(tuple(p.pp) for p in state.party),
                )
                if state.in_battle
                else ()
            )
            sig = (
                state.in_game,
                state.in_battle,
                getattr(state, "ui_screen", "OVERWORLD"),
                state.field_locked,
                state.map_group,
                state.map_num,
                state.x,
                state.y,
                state.dialogue[:36],
                battle_sig,
            )
            progress_sig = (
                state.in_game,
                state.in_battle,
                state.map_group,
                state.map_num,
                state.x,
                state.y,
                battle_sig,
            )
            if progress_sig == self._last_progress_sig:
                self._pos_stagnant_count += 1
            else:
                self._pos_stagnant_count = 0
                self._last_progress_sig = progress_sig

            if sig == self._last_sig or oscillating:
                self.stuck_count += 1
            else:
                self.stuck_count = 0
                self._last_sig = sig
                self._last_failed_sig = None
                self._failed_sig_count = 0
            # Menu ping-pong guard (e.g. START_MENU <-> PARTY_MENU flips ui_screen every turn while pos never changes!)
            if state.in_game and not state.in_battle and self._pos_stagnant_count >= 5:
                self.stuck_count = max(self.stuck_count, self._pos_stagnant_count - 1)

            # Ground-truth milestone & inventory transition detection
            map_key = (state.map_group, state.map_num)
            party_sig = tuple((p.species_id, p.nickname, p.level >= 16, p.level >= 36) for p in state.party)
            key_sig = tuple(state.key_items)

            in_game_changed = state.in_game != self._last_in_game
            map_changed = self._last_map_key is not None and map_key != self._last_map_key
            if map_changed and state.in_game and not state.in_battle:
                self._recent_maps.append(state.map_name)
                if len(self._recent_maps) > 8:
                    self._recent_maps = self._recent_maps[-8:]
                if len(self._recent_maps) >= 6 and len(set(self._recent_maps[-6:])) <= 2:
                    self.stuck_count = max(self.stuck_count, config.STUCK_THRESHOLD_STEPS)
                    self._force_replan_requested = True
                    self._recent_events.append(f"Map ping-pong detected: {' <-> '.join(sorted(set(self._recent_maps[-6:])))}")
                    self._recent_maps = self._recent_maps[-2:]
            party_changed = self.step_count > 0 and party_sig != self._last_party_sig
            key_changed = self.step_count > 0 and key_sig != self._last_key_items
            dex_changed = self.step_count > 0 and state.has_pokedex != self._last_pokedex
            badge_changed = len(state.badges) != self._last_badge_count
            if badge_changed or party_changed or key_changed:
                self._recent_maps = []
            battle_ended = self._last_in_battle and not state.in_battle

            if party_changed and state.party:
                lead = state.party[0]
                self._recent_events.append(f"Party updated: {lead.species} Lv.{lead.level} (total {len(state.party)})")
            if key_changed and state.key_items:
                self._recent_events.append(f"Key Items now: {', '.join(state.key_items)}")
            if dex_changed and state.has_pokedex:
                self._recent_events.append("Obtained Pokedex from Prof. Oak!")
            if badge_changed:
                self._recent_events.append(f"Badges now: {', '.join(state.badges)}")
            if battle_ended:
                self._recent_events.append("Finished battle")
                self._disabled_moves.clear()
                self._run_failed_in_battle = False
                self._battle_plan = None
                self._battle_switches_by_enemy.clear()
            if len(self._recent_events) > 20:
                self._recent_events = self._recent_events[-20:]

            if map_changed:
                self.plan.checklist = []
                self.plan.tactical_advice = ""
                self._blocked_edges.pop(map_key, None)
            if map_changed or battle_ended or party_changed:
                self._repeat_action_count = 0
                self._last_action_sig = None
                self._last_failed_sig = None
                self._failed_sig_count = 0

            self._last_in_game = state.in_game
            self._last_map_key = map_key
            self._last_party_sig = party_sig
            self._last_key_items = key_sig
            self._last_pokedex = state.has_pokedex
            self._last_badge_count = len(state.badges)
            self._last_in_battle = state.in_battle

            prev_map_name = self._prev_state.map_name if self._prev_state is not None else ""
            local_ascii = "" if state.in_battle else self._local_map_ascii(state)
            snapshot = write_snapshot(state, targets=targets, step=self.step_count, local_ascii=local_ascii)
            if state.in_game and not self.journal.seen_maps:
                self.journal.seed_from_state(state, seed_plan=self.plan, step=self.step_count)
                self._save_journal()
            tx_tags = self.journal.record_transition(self._prev_state, state, self.step_count)
            if tx_tags:
                self._save_journal()
            self._prev_state = state

            map_mem_llm = {} if state.in_battle else self.memory.llm_summary(targets)
            if local_ascii:
                map_mem_llm["local_map_13x13"] = local_ascii
                map_mem_llm["local_map_legend"] = "P=you .=floor #=wall W=warp/door N=npc; rows are y, columns are x"

            # Capture screenshot ONLY on Title/Intro, genuine choice prompts (NOT routine "What will X do?"),
            # explicit demand, or genuine stuck >= VISION_FALLBACK_STUCK_STEPS.
            ui_scr_pre = str(getattr(state, "ui_screen", "OVERWORLD") or "OVERWORLD")
            dialogue_low = (state.dialogue or "").lower()
            is_routine_battle_prompt = (
                state.in_battle
                and ui_scr_pre in ("BATTLE_ACTION", "BATTLE_MOVE", "BATTLE_TARGET")
                and ("what will" in dialogue_low or not dialogue_low)
            )
            has_prompt_question = (
                not is_routine_battle_prompt
                and (
                    "?" in (state.dialogue or "")
                    or any(k in dialogue_low for k in ("nickname", "wants to learn", "delete a move", "about to use"))
                )
            )
            shot_path: Optional[Path] = None
            if (
                not state.in_game
                or has_prompt_question
                or self._force_vision_requested
                or self.stuck_count >= config.VISION_FALLBACK_STUCK_STEPS
            ):
                try:
                    if self.client.screenshot(str(config.SCREENSHOT_PATH)):
                        shot_path = config.SCREENSHOT_PATH
                        self._force_vision_requested = False
                except Exception as exc:
                    self.log_entry.emit("ERR", "Screenshot Failed", str(exc))

            # Region-level map transition (ignore routine Center/Mart indoor step-ins unless Gym or outdoor area changes)
            def _region_root(mn: str) -> str:
                return mn.split("_")[0] if mn else ""

            region_changed = bool(
                map_changed
                and (
                    _region_root(state.map_name) != _region_root(prev_map_name)
                    or "Gym" in state.map_name
                    or "Gym" in prev_map_name
                )
            )
            hard_event = (
                in_game_changed
                or badge_changed
                or dex_changed
                or key_changed
                or ("catch" in tx_tags)
                or ("whiteout" in tx_tags)
                or region_changed
            )

            if config.BRIEF_MODE:
                need_plan = (
                    not state.in_battle
                    and (
                        self._force_replan_requested
                        or self.step_count == 0
                        or hard_event
                        or (self.stuck_count == config.STUCK_THRESHOLD_STEPS)
                        or (self._last_obj_status in ("done", "blocked"))
                        or (self.step_count > 0 and self.step_count % config.PLANNER_BACKSTOP_STEPS == 0)
                    )
                )
            else:
                need_plan = (
                    self._force_replan_requested
                    or self.step_count == 0
                    or in_game_changed
                    or map_changed
                    or party_changed
                    or key_changed
                    or dex_changed
                    or badge_changed
                    or battle_ended
                    or (not state.in_battle and self.step_count % config.PLANNER_EVERY_N_STEPS == 0)
                    or (self.stuck_count == config.STUCK_THRESHOLD_STEPS)
                )
            loop_warning = ""
            if self._repeat_action_count >= 2 and self._last_action_sig is not None:
                alt_hint = (
                    "choose a different battle move, battle_run(), or press(A) to clear dialogue."
                    if state.in_battle
                    else "choose a different tool, direction, or explore()."
                )
                loop_warning = (
                    f"Action '{self._last_action_sig[2]}' repeated {self._repeat_action_count}x on {state.map_name} "
                    f"without progress. Do NOT repeat it; {alt_hint}"
                )
            elif self.stuck_count >= 2:
                last_act = self._recent_actions[-1] if self._recent_actions else "unknown"
                alt_hint = (
                    "try a different battle tool or press(A)."
                    if state.in_battle
                    else "try an alternate path or explore()."
                )
                loop_warning = (
                    f"Stuck for {self.stuck_count} steps (last: {last_act}). "
                    f"Do NOT repeat the same failed action; {alt_hint}"
                )

            need_emergency = (
                state.in_game
                and (
                    self.stuck_count >= config.EMERGENCY_STUCK_STEPS
                    or self._repeat_action_count >= config.EMERGENCY_STUCK_STEPS
                )
                and (self.step_count - self._last_emergency_step >= 6)
            )
            # Operator plan lock: state/plan_lock freezes the objective. The planner
            # rewrites the plan every PLANNER_EVERY_N_STEPS and silently discards an
            # operator override, so a lock is the only way to keep a human-set goal.
            if (config.STATE_DIR / "plan_lock").exists():
                need_emergency = False
                need_plan = False

            if loop_warning:
                self.journal.record_failure(loop_warning.split(".")[0], state.map_name, self.step_count)
                self._save_journal()

            if need_emergency:
                self._last_emergency_step = self.step_count
                self._force_replan_requested = False
                self._active_role = f"EMERGENCY ({self.brain.emergency_model} RAM)"
                self._emit_status(mgba_ok=True)
                e_plan, eres_em = self.brain.run_emergency_planner(
                    state=state,
                    current_plan=self.plan,
                    map_memory=map_mem_llm,
                    recent_events=self._recent_events,
                    recent_actions=self._recent_actions,
                    stuck_count=self.stuck_count,
                    loop_warning=loop_warning,
                    snapshot=snapshot,
                    journal=self.journal,
                    step=self.step_count,
                )
                self._record_telemetry(eres_em)
                if eres_em.error:
                    self.log_entry.emit("ERR", f"Emergency ({self.brain.emergency_model}) Error", eres_em.error)
                else:
                    self.plan = e_plan
                    self._last_obj_status = "continue"
                    self._repeat_action_count = 0
                    self._save_plan_state()
                    self._save_journal()
                    self.plan_updated.emit(self.plan)
                    tok_tag = f" p={eres_em.prompt_tokens}/{eres_em.num_ctx}" + (" [TRUNC]" if eres_em.truncated else "")
                    note_tag = f"Think: {self.plan.reasoning} | " if self.plan.reasoning else ""
                    self.log_entry.emit(
                        "PLAN",
                        f"[{self.brain.emergency_model}] EMERGENCY [{self.plan.milestone_id}] {self.plan.objective}",
                        f"{eres_em.tokens_per_sec} tok/s ({eres_em.latency_ms} ms){tok_tag} | {note_tag}Strategy: {self.plan.tactical_advice}",
                    )
                need_plan = False

            if need_plan and state.in_game:
                plan_trigger = (
                    "forced" if self._force_replan_requested
                    else ("init" if self.step_count == 0
                    else ("badge" if badge_changed
                    else ("whiteout" if "whiteout" in tx_tags
                    else ("region_changed" if region_changed
                    else ("stuck" if self.stuck_count >= config.STUCK_THRESHOLD_STEPS
                    else ("objective_" + self._last_obj_status if self._last_obj_status in ("done", "blocked")
                    else "backstop"))))))
                )
                allow_ovr = bool(
                    self.step_count == 0
                    or hard_event
                    or self._force_replan_requested
                    or bool(self._pending_hint)
                )
                self._force_replan_requested = False
                self._active_role = f"PLANNER ({self.brain.planner_model})"
                self._emit_status(mgba_ok=True)
                new_plan, pres = self.brain.run_planner(
                    state=state,
                    current_plan=self.plan,
                    map_memory=map_mem_llm,
                    recent_events=self._recent_events,
                    stuck_count=self.stuck_count,
                    user_hint=self._pending_hint,
                    screenshot_path=shot_path,
                    recent_actions=self._recent_actions,
                    loop_warning=loop_warning,
                    snapshot=snapshot,
                    journal=self.journal,
                    trigger=plan_trigger,
                    step=self.step_count,
                    allow_override=allow_ovr,
                )
                self._record_telemetry(pres)
                if pres.error:
                    self.log_entry.emit("ERR", f"Planner ({self.brain.planner_model}) Error", pres.error)
                else:
                    self.plan = new_plan
                    self._last_obj_status = "continue" if pres.objective_status in ("done", "blocked") else pres.objective_status
                    self._save_plan_state()
                    self._save_journal()
                    self.plan_updated.emit(self.plan)
                    vis_tag = " [VIS]" if pres.used_vision else ""
                    tok_tag = f" p={pres.prompt_tokens}/{pres.num_ctx}" + (" [TRUNC]" if pres.truncated else "")
                    note_tag = f"Think: {self.plan.reasoning} | " if self.plan.reasoning else ""
                    self.log_entry.emit(
                        "PLAN",
                        f"[{self.brain.planner_model}]{vis_tag} [{self.plan.milestone_id}] {self.plan.objective}",
                        f"{pres.tokens_per_sec} tok/s ({pres.latency_ms} ms){tok_tag} | {note_tag}Strategy: {self.plan.tactical_advice}",
                    )

            # --- Pure Mechanical Non-Decision UI Handlers (NO hardcoded gameplay decisions!) ---
            ui_scr = str(getattr(state, "ui_screen", "OVERWORLD") or "OVERWORLD")
            _dlow = str(getattr(state, "dialogue", "") or "").lower()

            if state.in_battle and "can't escape" in _dlow:
                self._run_failed_in_battle = True
            if state.in_battle and "disabled" in _dlow and state.party and 1 <= state.active_battle_slot <= len(state.party):
                for _dm in state.party[state.active_battle_slot - 1].moves:
                    if _dm != "-" and _dm.strip().lower() in _dlow:
                        self._disabled_moves.add(_dm.strip().lower())

            # Clear temporary blocked edges if stuck in overworld so stale edges never trap the agent
            if state.in_game and not state.in_battle and self.stuck_count >= 4:
                self._blocked_edges.pop((state.map_group, state.map_num), None)

            # 0. Evolution animation: NEVER press B (cancels evolution!); gently advance end text only
            if state.in_game and ui_scr == "EVOLUTION":
                if state.dialogue:
                    self.client.press_button("A", hold_frames=5, release_frames=12)
                    self.client.wait_until_idle(0.5)
                else:
                    time.sleep(0.25)
                continue

            # 0b. Unexpected open Start Menu in overworld (swap_party_lead / use_item open & close it atomically):
            #     close cleanly with B so it NEVER causes a Start Menu <-> Party Menu ping-pong loop!
            if state.in_game and not state.in_battle and ui_scr == "START_MENU":
                closed_taps = 0
                chk = state
                for _ in range(4):
                    self.client.press_button("B", hold_frames=5, release_frames=12)
                    self.client.wait_until_idle(0.8)
                    closed_taps += 1
                    chk = self.reader.read_state()
                    if not chk.in_game or chk.in_battle or (not chk.field_locked and getattr(chk, "ui_screen", "OVERWORLD") == "OVERWORLD"):
                        break
                self.step_count += 1
                self.state_updated.emit(chk)
                self.log_entry.emit("SYS", f"[UI-EXIT] #{self.step_count} close_start_menu(B x{closed_taps})", "Closed Start Menu cleanly to overworld")
                continue

            # 1. Accidental open Party/Bag menu in battle when active mon is ALIVE (not a forced switch):
            #    back out cleanly to BattleMainCB2 so the LLM gets the full battle menu!
            if state.in_game and state.in_battle and ui_scr == "PARTY_MENU":
                _lead_alive = bool(
                    state.party
                    and 1 <= state.active_battle_slot <= len(state.party)
                    and state.party[state.active_battle_slot - 1].hp > 0
                )
                if _lead_alive:
                    for _ in range(4):
                        self.client.press_button("B", hold_frames=6, release_frames=14)
                        self.client.wait_until_idle(1.2)
                        chk = self.reader.read_state()
                        if not chk.in_battle or getattr(chk, "ui_screen", "") != "PARTY_MENU":
                            break
                    self.step_count += 1
                    self.log_entry.emit("SYS", f"[UI-EXIT] #{self.step_count} exit_battle_party_menu(B)", "Returned from unexpected battle party menu to action menu")
                    continue

            if state.in_game and state.in_battle and ui_scr == "BAG_MENU" and self.stuck_count >= 2:
                for _ in range(4):
                    self.client.press_button("B", hold_frames=6, release_frames=14)
                    self.client.wait_until_idle(1.2)
                    chk = self.reader.read_state()
                    if not chk.in_battle or getattr(chk, "ui_screen", "") != "BAG_MENU":
                        break
                self.step_count += 1
                self.log_entry.emit("SYS", f"[UI-EXIT] #{self.step_count} exit_battle_bag_menu(B)", "Returned from stuck battle bag menu")
                continue

            # 2. Pure non-choice battle animation/text clearing (drains entire text/animation burst in ONE pass!)
            _battle_choice_prompt = self._is_battle_choice_prompt(state.dialogue)
            if state.in_game and state.in_battle and ui_scr == "BATTLE_TEXT" and not _battle_choice_prompt:
                taps, chk = self._drain_battle_text(state)
                self.step_count += 1
                self.state_updated.emit(chk)
                self.log_entry.emit("SYS", f"[BATTLE-TEXT] #{self.step_count} advance_battle_text(x{taps})", chk.dialogue[:70] or "Advanced battle animation/text")
                continue

            # 2b. Pure non-choice overworld narration dialogue clearing (never skips '?' or Yes/No/PC/Mart/Nurse choices!)
            if (
                state.in_game
                and not state.in_battle
                and ui_scr == "OVERWORLD"
                and state.field_locked
                and state.dialogue
                and not self._is_overworld_choice_dialogue(state.dialogue)
                and self.stuck_count < 3
            ):
                taps, chk = self._drain_overworld_dialogue(state)
                self.step_count += 1
                self.state_updated.emit(chk)
                self.log_entry.emit("SYS", f"[DIALOGUE] #{self.step_count} advance_narration(x{taps})", chk.dialogue[:70] or "Cleared overworld narration")
                continue

            # 3. Stuck in an orphaned overworld menu/dialogue loop (never press B during evolution!)
            if (
                state.in_game
                and not state.in_battle
                and (state.field_locked or ui_scr in ("START_MENU", "PARTY_MENU", "BAG_MENU", "BUY_MENU", "PC_STORAGE", "OTHER_MENU"))
                and self.stuck_count >= 4
                and ui_scr != "EVOLUTION"
                and "evolv" not in dialogue_low
            ):
                pressed_b = 0
                for _ in range(5):
                    self.client.press_button("B", hold_frames=6, release_frames=14)
                    self.client.wait_until_idle(1.2)
                    pressed_b += 1
                    chk = self.reader.read_state()
                    if (chk.in_game and not chk.field_locked and getattr(chk, "ui_screen", "OVERWORLD") == "OVERWORLD") or chk.in_battle:
                        break
                    if chk.in_game and "nickname" in chk.dialogue.lower():
                        break
                summary = f"auto_escape_b(x{pressed_b})"
                self.step_count += 1
                self._recent_actions.append(summary)
                self.log_entry.emit("SYS", f"[UI-ESCAPE] #{self.step_count} {summary}", "Exited stuck menu/dialogue with B")
                continue

            if state.naming_screen_type != "NONE":
                if state.naming_screen_type == "PLAYER":
                    target_name, mlen, tag_note = self._player_name, 7, f"Player={self._player_name}"
                elif state.naming_screen_type == "RIVAL":
                    target_name, mlen, tag_note = self._rival_name, 7, f"Rival={self._rival_name}"
                else:
                    # Ask Executor for an electrical component name on the fly, with strict validation fallback
                    eres_nick = self.brain.run_executor(
                        state=state,
                        plan=self.plan,
                        map_memory=map_mem_llm,
                        recent_actions=self._recent_actions,
                        stuck_count=self.stuck_count,
                        user_hint=self._pending_hint,
                        screenshot_path=shot_path,
                    )
                    self._record_telemetry(eres_nick)
                    cand = ""
                    if not eres_nick.error and str(eres_nick.data.get("tool", "")).lower() == "enter_name":
                        cand = "".join(ch for ch in str(eres_nick.data.get("name", "")) if ch.isalpha())
                    used_nicks = {p.nickname.lower() for p in state.party}
                    species_set = {p.species.lower() for p in state.party}
                    bad = {"", self._player_name.lower(), self._rival_name.lower(), "red", "green", "blue", "leaf", "boy", "girl"} | used_nicks | species_set
                    if cand.lower() in bad or len(cand) < 3:
                        avail = [n for n in ELECTRICAL_COMPONENT_NAMES if n.lower() not in used_nicks]
                        target_name = (avail[0] if avail else "Resistor")[:9]
                    else:
                        target_name = cand[:9]
                    mlen, tag_note = 10, f"Pokemon={target_name} (Electrical component)"

                time.sleep(0.5)  # allow CB2_NamingScreen fade-in to finish
                self._enter_name_on_keyboard(target_name, max_len=mlen)
                self.step_count += 1
                summary = f"enter_name({target_name!r}) [{tag_note}]"
                self._recent_actions.append(summary)
                self.log_entry.emit("ACT", f"[NAMING] #{self.step_count} {summary}", f"RAM detected {state.naming_screen_type} naming screen")
                self._append_run_log({
                    "ts": time.time(),
                    "step": self.step_count,
                    "map": state.map_name,
                    "pos": [state.x, state.y],
                    "explored_pct": targets.get("explored_pct", 0),
                    "action": {"tool": "enter_name", "name": target_name, "screen": state.naming_screen_type},
                    "summary": summary,
                    "tps": self._last_tps,
                    "ms": self._last_latency_ms,
                    "vision": bool(shot_path),
                })
                continue

            # Run Executor LLM for ALL Battle and Overworld decisions (model makes every choice!).
            # When the model previously committed a battle move strategy (repeat_until="ko"|"half_hp"),
            # execute that exact model-chosen move across turns with zero LLM wait until an interrupt fires.
            action = self._next_route_action(state)
            eres = None
            from_battle_plan = False
            if action is None and state.in_battle:
                bp_action = self._check_battle_plan_continuation(state)
                if bp_action is not None:
                    action = bp_action
                    from_battle_plan = True
                    self._active_role = "BATTLE PLAN"
                    self._emit_status(mgba_ok=True)
            if action is not None and not from_battle_plan:
                self._active_role = "ROUTE"
                self._emit_status(mgba_ok=True)
            elif action is None:
                self._active_role = f"EXECUTOR ({self.brain.executor_model})"
                self._emit_status(mgba_ok=True)
                battle_adv = (
                    self.battle_engine.build_battle_advisory(state.party, state.active_battle_slot, state.enemy)
                    if state.in_battle and state.enemy is not None
                    else None
                )
                enemy_key = (
                    (int(state.enemy.species_id), int(getattr(state, "enemy_battle_slot", 1)))
                    if state.in_battle and state.enemy is not None
                    else None
                )
                cur_switches = list(self._battle_switches_by_enemy.get(enemy_key, [])) if enemy_key else []
                # Keep battle_advisory.valid_switch_slots 100% consistent with _validate_action!
                if battle_adv and cur_switches and state.party and 1 <= state.active_battle_slot <= len(state.party):
                    ap_cur = state.party[state.active_battle_slot - 1]
                    has_atk = any(
                        m != "-"
                        and pp > 0
                        and m.strip().lower() not in STATUS_MOVES
                        and m.strip().lower() not in self._disabled_moves
                        for m, pp in zip(ap_cur.moves, ap_cur.pp)
                    )
                    if ap_cur.hp_pct >= 35 and has_atk:
                        if len(cur_switches) >= 2:
                            battle_adv["valid_switch_slots"] = []
                        else:
                            battle_adv["valid_switch_slots"] = [
                                s for s in battle_adv.get("valid_switch_slots", []) if s not in cur_switches
                            ]
                eres = self.brain.run_executor(
                    state=state,
                    plan=self.plan,
                    map_memory=map_mem_llm,
                    recent_actions=self._recent_actions,
                    stuck_count=self.stuck_count,
                    user_hint=self._pending_hint,
                    screenshot_path=shot_path,
                    loop_warning=loop_warning,
                    snapshot=snapshot,
                    journal=self.journal,
                    battle_advisory=battle_adv,
                    run_failed=self._run_failed_in_battle,
                    battle_switches=cur_switches or None,
                )
                self._pending_hint = ""
                self._record_telemetry(eres)

                if eres.error:
                    self.log_entry.emit("ERR", f"Executor ({self.brain.executor_model}) Error", eres.error)
                    time.sleep(1.2)
                    continue

                action = eres.data
            summary = self._execute_tool(state, action, targets)
            self.step_count += 1
            if from_battle_plan:
                self.log_entry.emit(
                    "ACT",
                    f"[BATTLE-PLAN] #{self.step_count} {summary}",
                    str(action.get("reason", "Continuing model-chosen battle strategy")),
                )

            # Track repeated/failed actions cleanly WITHOUT destructive auto-wander ping-pong!
            action_key = summary.split("[")[0].strip()
            action_sig = (state.map_group, state.map_num, action_key)
            is_fail_msg = (
                summary.startswith("reject(")
                or any(k in summary.lower() for k in ("blocked", "unreachable", "no frontier", "failed", "can't escape", "no response"))
            )
            if is_fail_msg:
                if action_sig == self._last_failed_sig:
                    self._failed_sig_count += 1
                else:
                    self._last_failed_sig = action_sig
                    self._failed_sig_count = 1
            else:
                self._last_failed_sig = None
                self._failed_sig_count = 0

            if state.in_battle and self.stuck_count == 0 and action_key.startswith("battle_move(") and not is_fail_msg:
                self._last_action_sig = action_sig
                self._repeat_action_count = 1
                self._run_failed_in_battle = False
            elif not state.in_battle and self.stuck_count == 0 and action_key.startswith("move(") and not is_fail_msg:
                self._last_action_sig = action_sig
                self._repeat_action_count = 1
            elif action_sig == self._last_action_sig:
                self._repeat_action_count += 1
            else:
                self._last_action_sig = action_sig
                self._repeat_action_count = 1

            if (self._repeat_action_count >= 3 and is_fail_msg) or self._repeat_action_count >= 4:
                self._force_vision_requested = True
                if not state.in_battle:
                    self._force_replan_requested = True

            self._recent_actions.append(summary)
            if len(self._recent_actions) > 16:
                self._recent_actions = self._recent_actions[-16:]

            if is_fail_msg:
                self.journal.record_failure(summary[:110], state.map_name, self.step_count)
                self._save_journal()
            elif getattr(self, "_repeat_action_count", 0) >= 2 and action_key:
                self.journal.add_weight(action_key, state.map_name, delta=10.0, step=self.step_count)
            if self.step_count > 0 and self.step_count % 10 == 0:
                self.journal.decay_weights(self.step_count)
                for _mk, _ew in list(self._edge_weights.items()):
                    for _e in list(_ew.keys()):
                        _nw = round(_ew[_e] * 0.95, 2)
                        if _nw < 1.0:
                            _ew.pop(_e, None)
                        else:
                            _ew[_e] = _nw

            eres_obj = eres if "eres" in locals() else None
            if action is not None and eres_obj is not None:
                vis_tag = " [VIS]" if eres_obj.used_vision else ""
                tok_tag = f" p={eres_obj.prompt_tokens}/{eres_obj.num_ctx}" + (" [TRUNC]" if eres_obj.truncated else "")
                reason = str(action.get("reason", ""))
                self.log_entry.emit(
                    "ACT",
                    f"[{self.brain.executor_model}] #{self.step_count} {summary}{vis_tag}",
                    f"{eres_obj.tokens_per_sec} tok/s ({eres_obj.latency_ms} ms){tok_tag} | {reason}",
                )
            self._append_run_log({
                "ts": time.time(),
                "step": self.step_count,
                "map": state.map_name,
                "pos": [state.x, state.y],
                "explored_pct": targets.get("explored_pct", 0),
                "action": action,
                "summary": summary,
                "tps": eres_obj.tokens_per_sec if eres_obj is not None else 0,
                "ms": eres_obj.latency_ms if eres_obj is not None else 0,
                "vision": eres_obj.used_vision if eres_obj is not None else False,
            })

            if state.in_game and (
                map_changed
                or party_changed
                or key_changed
                or dex_changed
                or badge_changed
                or battle_ended
                or (self.step_count % config.AUTOSAVE_EVERY_N_STEPS == 0)
            ):
                why = "progress" if (map_changed or party_changed or key_changed or dex_changed or badge_changed) else f"step {self.step_count}"
                self._save_checkpoint(f"Autosave ({why})")

            self._active_role = "IDLE"
            self._emit_status(mgba_ok=True)
            time.sleep(0.05 if state.in_battle else config.EXECUTOR_INTERVAL_SEC)

    def _save_checkpoint(self, reason: str) -> None:
        try:
            if config.AUTOSAVE_PATH.exists():
                import shutil
                bak = config.AUTOSAVE_PATH.with_suffix(".ss1.bak")
                shutil.copy2(config.AUTOSAVE_PATH, bak)
            ok = self.client.save_state(str(config.AUTOSAVE_PATH))
            self._save_plan_state()
            self.memory.save()
            if ok:
                self.log_entry.emit("SYS", f"Saved State ({reason})", config.AUTOSAVE_PATH.name)
        except Exception as exc:
            self.log_entry.emit("ERR", "Save State Error", str(exc))

    def _load_checkpoint(self) -> None:
        if not config.AUTOSAVE_PATH.exists():
            self.log_entry.emit("ERR", "No Savestate Found", f"Missing {config.AUTOSAVE_PATH}")
            return
        try:
            ok = self.client.load_state(str(config.AUTOSAVE_PATH))
            if ok:
                self.plan = self._load_plan_state()
                self.plan_updated.emit(self.plan)
                self.stuck_count = 0
                self.log_entry.emit("SYS", "Loaded State", config.AUTOSAVE_PATH.name)
        except Exception as exc:
            self.log_entry.emit("ERR", "Load State Error", str(exc))

    def _record_telemetry(self, res: LLMResult) -> None:
        if not res.error:
            self._last_tps = res.tokens_per_sec
            self._last_latency_ms = res.latency_ms

    def _emit_status(self, mgba_ok: bool) -> None:
        self.status_updated.emit({
            "mgba_ok": mgba_ok,
            "ollama_ok": self._ollama_ok,
            "ollama_msg": self._ollama_msg,
            "ollama_models": self._ollama_models,
            "paused": self._paused,
            "active_role": self._active_role,
            "step_count": self.step_count,
            "stuck_count": self.stuck_count,
            "last_tps": self._last_tps,
            "last_latency_ms": self._last_latency_ms,
            "planner_model": self.brain.planner_model,
            "executor_model": self.brain.executor_model,
        })

    def _emit_hud_state(self, state: GameState, targets: Optional[Dict[str, Any]] = None) -> None:
        if state.in_game:
            if targets is not None:
                state.map_memory_hud = self.memory.hud_summary(targets)
            vset = self.memory._visited_sets.get(self.memory.map_id(state.map_group, state.map_num), set())
            state.hud_grid_html = self.reader.render_hud_html(state, vset)
        self.state_updated.emit(state)

    def _wait_for_warp_transition(self, prev_group: int, prev_num: int, timeout: float = 2.0, min_wait: float = 0.0) -> GameState:
        """Poll until a door/stair fade animation completes (map changes & field unlocks) or timeout."""
        if min_wait > 0:
            time.sleep(min_wait)
        post = self.reader.read_state()
        if not getattr(post, "field_locked", False) and (post.map_group, post.map_num) == (prev_group, prev_num):
            return post
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            changed = (post.map_group, post.map_num) != (prev_group, prev_num)
            if changed and not getattr(post, "field_locked", False):
                return post
            if post.in_battle:
                return post
            if not changed and not getattr(post, "field_locked", False):
                return post
            # Don't spin on real text/dialogue boxes
            if not changed and getattr(post, "dialogue", ""):
                return post
            time.sleep(0.10)
            post = self.reader.read_state()
        return post

    # --- Interruptible Step-by-Step Navigation Runner ---
    def _run_step_sequence(self, start_state: GameState, dirs: List[str], max_steps: int = 24) -> Tuple[int, GameState, str]:
        """Execute movement one tile at a time, updating WorldMemory and stopping on battle/cutscene/map-change."""
        cur = start_state
        taken = 0
        stop_note = ""
        warp_coords = {(int(w["x"]), int(w["y"])) for w in getattr(start_state, "warps", []) or []}
        for d in dirs[:max_steps]:
            dx, dy = DIR_DELTA.get(d, (0, 0))
            step_dest = (cur.x + dx, cur.y + dy)
            if (dx or dy) and self.memory.is_bounce_locked(cur.map_group, cur.map_num, cur.x + dx, cur.y + dy, self.step_count):
                stop_note = "[cooldown-blocked]"
                break
            self._last_move_dir = d
            # Always use exact 1-tile walk timing (run=False, hold=12, rel=4 = 16f = 1 tile).
            # Running Shoes (run=True) moves at 8f/tile and overshoots 2 tiles per press, desyncing A*!
            self.client.press_button(d, hold_frames=12, release_frames=4, run=False)
            self.client.wait_until_idle(1.2)
            nxt = self.reader.read_state()
            # Stepping onto a warp tile (cave entrance/stairs/door) triggers fade ~5-15 frames later;
            # wait cleanly for the warp transition before checking for dialogue or next step!
            if (
                not nxt.in_battle
                and (
                    ((nxt.map_group, nxt.map_num) == (cur.map_group, cur.map_num) and (nxt.x, nxt.y) in warp_coords)
                    or (
                        nxt.field_locked
                        and not getattr(nxt, "dialogue", "")
                        and (step_dest in warp_coords or (nxt.map_group, nxt.map_num) != (cur.map_group, cur.map_num))
                    )
                )
            ):
                nxt = AgentWorker._wait_for_warp_transition(self, cur.map_group, cur.map_num, timeout=2.2, min_wait=0.35)
            trans = self.memory.observe(nxt, self.reader, self.step_count, d)
            if trans:
                if nxt.field_locked and not nxt.in_battle and not getattr(nxt, "dialogue", ""):
                    nxt = AgentWorker._wait_for_warp_transition(self, cur.map_group, cur.map_num, timeout=1.2)
                self._recent_events.append(trans)
                self.memory.save()
                self._emit_hud_state(nxt)
                taken += 1
                stop_note = f"-> {nxt.map_name}"
                cur = nxt
                break
            self._emit_hud_state(nxt)
            taken += 1
            if nxt.in_battle:
                stop_note = "[battle!]"
                cur = nxt
                break
            if nxt.field_locked:
                stop_note = "[event/dialogue!]"
                cur = nxt
                break
            if nxt.x == cur.x and nxt.y == cur.y:
                dx, dy = DIR_DELTA.get(d, (0, 0))
                if dx or dy:
                    mkey = (cur.map_group, cur.map_num)
                    edge = ((cur.x, cur.y), (cur.x + dx, cur.y + dy))
                    ew = self._edge_weights.setdefault(mkey, {})
                    ew[edge] = min(200.0, ew.get(edge, 0.0) + 25.0)
                    AgentWorker._add_blocked_edge(self, mkey, edge, ttl=18)
                stop_note = "[blocked]"
                cur = nxt
                break
            cur = nxt
        return taken, cur, stop_note

    # --- High-Level & Low-Level Tool Execution ---
    def _move_party_menu_cursor(self, target_slot: int, max_moves: int = 12) -> bool:
        """Move the Gen 3 Party Menu cursor to exact 1-based slot using RAM-verified gPartyMenu.slotId (0x0203B0A9)."""
        target_idx = max(0, min(5, int(target_slot) - 1))
        for _ in range(max_moves):
            cur_st = self.reader.read_state()
            cur_idx = int(getattr(cur_st, "party_menu_slot", -1))
            if cur_idx == target_idx:
                return True
            if target_idx == 0:
                btn = "UP" if cur_idx >= 6 else "LEFT"
            elif cur_idx == 0:
                btn = "RIGHT"
            elif cur_idx >= 6 or cur_idx < 0:
                btn = "UP"
            elif cur_idx < target_idx:
                btn = "DOWN"
            else:
                btn = "UP"
            self.client.press_button(btn, hold_frames=5, release_frames=10)
            self.client.wait_until_idle(0.45)
        return int(getattr(self.reader.read_state(), "party_menu_slot", -1)) == target_idx

    def _flee_wild(self) -> str:
        """Attempt to flee a wild battle cleanly and detect 'Can't escape!'."""
        self.client.wait_until_idle(0.6)
        for _ in range(4):
            cur = self.reader.read_state()
            if not cur.in_battle:
                return "battle_run()"
            if getattr(cur, "ui_screen", "") == "BATTLE_ACTION":
                break
            self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(1.2)
        # Clamp to FIGHT (top-left), then move to RUN (bottom-right)
        self.client.press_button("UP", hold_frames=5, release_frames=8)
        self.client.press_button("LEFT", hold_frames=5, release_frames=8)
        self.client.press_button("RIGHT", hold_frames=5, release_frames=8)
        self.client.press_button("DOWN", hold_frames=5, release_frames=8)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(3.0)
        post = self.reader.read_state()
        if post.in_battle and "can't escape" in str(getattr(post, "dialogue", "") or "").lower():
            self._run_failed_in_battle = True
            self.client.press_button("A", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(2.0)
            return "battle_run() [Can't escape!]"
        if post.in_battle and post.field_locked:
            self.client.press_button("A", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(2.0)
        return "battle_run()"

    @staticmethod
    def _tile_walkable(state: GameState, x: int, y: int) -> bool:
        """Read the live collision grid. Mirrors LeafGreenRAMReader._is_walkable."""
        tiles = getattr(state, "vmap_tiles", b"") or b""
        w = int(getattr(state, "vmap_w", 0) or 0)
        h = int(getattr(state, "vmap_h", 0) or 0)
        if not tiles or w <= 0 or h <= 0:
            return True  # no grid: never block on missing data
        vx, vy = x + 7, y + 7
        if vx < 0 or vy < 0 or vx >= w or vy >= h:
            return False
        idx = (vy * w + vx) * 2
        if idx + 2 > len(tiles):
            return False
        val = struct.unpack_from("<H", tiles, idx)[0]
        return ((val >> 10) & 0x03) == 0

    def _local_map_ascii(self, state: GameState, radius: int = 6) -> str:
        """ASCII crop around the player. Small models read a grid far better than
        a list of coordinates, which is where the walked-into-walls errors came from."""
        if not getattr(state, "vmap_tiles", b""):
            return ""
        warps = {(int(w["x"]), int(w["y"])) for w in getattr(state, "warps", []) or []}
        npc_kinds = {(int(n["x"]), int(n["y"])): str(n.get("kind", "npc")) for n in getattr(state, "nearby_npcs", []) or []}
        rows: List[str] = []
        for y in range(state.y - radius, state.y + radius + 1):
            row = ""
            for x in range(state.x - radius, state.x + radius + 1):
                if (x, y) == (state.x, state.y):
                    row += "P"
                elif (x, y) in warps:
                    row += "W"
                elif (x, y) in npc_kinds:
                    row += {"item_ball": "o", "cut_tree": "T", "rock": "R", "boulder": "B", "fossil": "F"}.get(npc_kinds[(x, y)], "N")
                elif not self._tile_walkable(state, x, y):
                    row += "#"
                else:
                    row += "."
            rows.append(row)
        return "\n".join(rows)

    @staticmethod
    def _is_battle_choice_prompt(dialogue: str) -> bool:
        """Return True if battle dialogue is a choice prompt (learn move, switch prompt, nickname, etc.)."""
        d = str(dialogue or "")
        dlow = d.lower()
        if "what will" in dlow:
            return False
        return (
            "?" in d
            or any(
                k in dlow
                for k in (
                    "nickname", "wants to learn", "stop learning", "give up", "delete a move",
                    "already knows", "about to use", "change pok", "use next", "choose a pok",
                    "do what", "no energy",
                )
            )
        )

    @staticmethod
    def _is_overworld_choice_dialogue(dialogue: str) -> bool:
        """Return True if overworld dialogue might require a player choice (Yes/No, PC, Mart, Nurse, Fossil)."""
        d = str(dialogue or "")
        dlow = d.lower()
        return (
            "?" in d
            or any(
                k in dlow
                for k in (
                    "yes", "no", "nickname", "want", "which", "choose", "buy", "sell",
                    "heal", "rest", "welcome", "pc", "someone", "bill", "deposit",
                    "withdraw", "save", "fossil", "dome", "helix", "trade", "learn",
                    "delete", "give", "evolv", "pick", "take",
                )
            )
        )

    def _drain_battle_text(self, state: GameState, max_wait_sec: float = 10.0, max_taps: int = 36) -> Tuple[int, GameState]:
        """Fast-advance pure non-choice battle animations/text in a single tight pass until a real decision appears."""
        taps = 0
        chk = state
        deadline = time.monotonic() + max_wait_sec
        while taps < max_taps and time.monotonic() < deadline:
            self.client.press_button("A", hold_frames=4, release_frames=8)
            self.client.wait_until_idle(0.35)
            taps += 1
            chk = self.reader.read_state()
            if (
                not chk.in_battle
                or getattr(chk, "ui_screen", "") != "BATTLE_TEXT"
                or self._is_battle_choice_prompt(chk.dialogue)
            ):
                break
        return taps, chk

    def _drain_overworld_dialogue(self, state: GameState, max_wait_sec: float = 6.0, max_taps: int = 16) -> Tuple[int, GameState]:
        """Fast-advance pure non-choice overworld narration until unlocked, battle starts, or a choice appears."""
        taps = 0
        chk = state
        deadline = time.monotonic() + max_wait_sec
        while taps < max_taps and time.monotonic() < deadline:
            self.client.press_button("A", hold_frames=4, release_frames=8)
            self.client.wait_until_idle(0.45)
            taps += 1
            chk = self.reader.read_state()
            if (
                not chk.in_game
                or chk.in_battle
                or not chk.field_locked
                or getattr(chk, "ui_screen", "OVERWORLD") != "OVERWORLD"
                or self._is_overworld_choice_dialogue(chk.dialogue)
            ):
                break
        return taps, chk

    def _check_battle_plan_continuation(self, state: GameState) -> Optional[Dict[str, Any]]:
        """Continue the LLM's committed battle move strategy at zero LLM latency unless a safety interrupt fires."""
        bp = getattr(self, "_battle_plan", None)
        if not bp:
            return None
        ui_scr = str(getattr(state, "ui_screen", "") or "")
        if (
            not state.in_battle
            or state.enemy is None
            or ui_scr not in ("BATTLE_ACTION", "BATTLE_MOVE")
            or self._is_battle_choice_prompt(state.dialogue)
        ):
            self._battle_plan = None
            return None
        cur_enemy_id = int(state.enemy.species_id)
        cur_enemy_slot = int(getattr(state, "enemy_battle_slot", 1))
        if cur_enemy_id != bp["enemy_id"] or cur_enemy_slot != bp["enemy_slot"]:
            self._battle_plan = None
            return None
        if not state.party or not (1 <= state.active_battle_slot <= len(state.party)):
            self._battle_plan = None
            return None
        if state.active_battle_slot != bp["active_slot"]:
            self._battle_plan = None
            return None
        ap = state.party[state.active_battle_slot - 1]
        if ap.hp <= 0:
            self._battle_plan = None
            return None
        # Danger HP drop or new status condition -> immediately re-consult LLM
        big_hit = (bp["prev_active_hp"] - ap.hp) >= max(1, int(ap.max_hp * 0.35))
        if ap.hp_pct < 35 or big_hit or ap.status != bp["prev_active_status"]:
            self._battle_plan = None
            return None
        # Catch target reached <=50% HP -> immediately re-consult LLM to throw Poke Ball
        if bp["repeat_until"] == "half_hp" and state.enemy.hp_pct <= 50:
            self._battle_plan = None
            return None
        # Check move PP / disabled
        mslot = int(bp["move_slot"])
        if not (1 <= mslot <= len(ap.moves)) or ap.moves[mslot - 1] == "-":
            self._battle_plan = None
            return None
        mname = ap.moves[mslot - 1]
        if ap.pp[mslot - 1] <= 0 or mname.strip().lower() in getattr(self, "_disabled_moves", set()):
            self._battle_plan = None
            return None
        # Zero-damage stall detection (e.g. immunity, Protect, misses)
        if state.enemy.hp >= bp["prev_enemy_hp"]:
            bp["zero_dmg_turns"] = int(bp.get("zero_dmg_turns", 0)) + 1
            if bp["zero_dmg_turns"] >= 2:
                self._battle_plan = None
                return None
        else:
            bp["zero_dmg_turns"] = 0
        # Safety turn cap before re-checking with LLM
        if int(bp.get("turns_used", 0)) >= 6:
            self._battle_plan = None
            return None

        bp["prev_active_hp"] = int(ap.hp)
        bp["prev_active_status"] = int(ap.status)
        bp["prev_enemy_hp"] = int(state.enemy.hp)
        bp["turns_used"] = int(bp.get("turns_used", 0)) + 1
        return {
            "tool": "battle_move",
            "slot": mslot,
            "repeat_until": bp["repeat_until"],
            "reason": f"Continue plan ({bp['repeat_until']}): {mname} vs {state.enemy.species} ({state.enemy.hp_pct}% HP)",
        }

    def _validate_action(self, state: GameState, tool: str, action: Dict[str, Any]) -> Optional[str]:
        """Reject impossible tool calls before any key is pressed so the model gets immediate factual feedback."""
        if state.in_battle:
            if tool == "battle_run":
                if state.battle_type == "TRAINER":
                    return "reject(battle_run: cannot flee trainer battle — attack, switch, or use_item)"
                if getattr(self, "_run_failed_in_battle", False):
                    return "reject(battle_run: escape already failed — attack, switch, or use_item)"
            if tool == "battle_catch":
                if state.battle_type == "TRAINER":
                    return "reject(battle_catch: cannot catch trainer Pokemon)"
                if not any("ball" in b.lower() for b in (state.bag_items or [])):
                    return "reject(battle_catch: no Poke Balls in bag)"
            if tool == "battle_switch":
                try:
                    slot = int(action.get("slot", 0))
                except (TypeError, ValueError):
                    return "reject(battle_switch: invalid slot)"
                if not state.party or not (1 <= slot <= len(state.party)):
                    return f"reject(battle_switch({slot}): slot out of range 1..{len(state.party)})"
                if state.party[slot - 1].hp <= 0:
                    return f"reject(battle_switch({slot}): {state.party[slot - 1].species} is fainted — pick a healthy slot or use Revive)"
                if slot == state.active_battle_slot and state.party[slot - 1].hp > 0:
                    return f"reject(battle_switch({slot}): already active in battle)"
                # Prevent infinite switch ping-pong ONLY when active Pokemon is healthy (>=35% HP)
                # AND actually has a usable damaging move (never trap a Harden-only Metapod!).
                if (
                    state.enemy is not None
                    and 1 <= state.active_battle_slot <= len(state.party)
                ):
                    ap_sw = state.party[state.active_battle_slot - 1]
                    has_usable_atk = any(
                        m != "-"
                        and pp > 0
                        and m.strip().lower() not in STATUS_MOVES
                        and m.strip().lower() not in getattr(self, "_disabled_moves", set())
                        for m, pp in zip(ap_sw.moves, ap_sw.pp)
                    )
                    if ap_sw.hp_pct >= 35 and has_usable_atk:
                        ekey = (int(state.enemy.species_id), int(getattr(state, "enemy_battle_slot", 1)))
                        sw_hist = getattr(self, "_battle_switches_by_enemy", {}).get(ekey, [])
                        if slot in sw_hist or len(sw_hist) >= 2:
                            return (
                                f"reject(battle_switch({slot}): already switched vs {state.enemy.species} "
                                f"(switched_from={sw_hist}) — attack, use_item, or battle_run instead of switch ping-pong)"
                            )
            if tool == "battle_move":
                try:
                    slot = int(action.get("slot", 1))
                except (TypeError, ValueError):
                    return "reject(battle_move: invalid move slot)"
                if state.party and 1 <= state.active_battle_slot <= len(state.party):
                    ap = state.party[state.active_battle_slot - 1]
                    if ap.hp <= 0:
                        return "reject(battle_move: active Pokemon fainted — call battle_switch to a healthy slot)"
                    if not (1 <= slot <= len(ap.moves)) or ap.moves[slot - 1] == "-":
                        return f"reject(battle_move({slot}): empty move slot)"
                    if ap.pp[slot - 1] <= 0 or ap.moves[slot - 1].strip().lower() in getattr(self, "_disabled_moves", set()):
                        return f"reject(battle_move({slot}): {ap.moves[slot - 1]} has 0 PP or is disabled)"
            return None

        if tool == "swap_party_lead":
            try:
                slot = int(action.get("slot", 0))
            except (TypeError, ValueError):
                return "reject(swap_party_lead: invalid slot)"
            if not state.party or not (2 <= slot <= len(state.party)):
                return f"reject(swap_party_lead({slot}): slot must be 2..{len(state.party)})"
            return None

        if tool == "pc_swap":
            if "pokemoncenter_1f" not in state.map_name.lower():
                return "reject(pc_swap: must be inside PokemonCenter_1F)"
            try:
                dep = int(action.get("deposit_slot", 0))
                wdr = int(action.get("withdraw_box_slot", 0))
            except (TypeError, ValueError):
                return "reject(pc_swap: bad slot numbers)"
            if not (1 <= dep <= len(state.party)):
                return f"reject(pc_swap: deposit_slot {dep} out of range 1..{len(state.party)})"
            if not (1 <= wdr <= 30):
                return f"reject(pc_swap: withdraw_box_slot {wdr} out of range 1..30)"
            box_slots = {int(m["slot"]) for m in (getattr(state, "pc_box_mons", []) or [])}
            if box_slots and wdr not in box_slots:
                return f"reject(pc_swap: box slot {wdr} is empty; occupied={sorted(box_slots)[:10]})"
            return None

        if tool not in ("walk_to", "interact_at", "enter_warp"):
            return None
        try:
            tx, ty = int(action.get("x", -1)), int(action.get("y", -1))
        except (TypeError, ValueError):
            return f"reject({tool}: bad coordinates)"
        width = max(1, int(getattr(state, "map_w", 0) or 0))
        height = max(1, int(getattr(state, "map_h", 0) or 0))
        if width > 1 and height > 1 and not (0 <= tx < width and 0 <= ty < height):
            return f"reject({tool}({tx},{ty}): outside {state.map_name} {width}x{height})"
        warp_tiles = {(int(w["x"]), int(w["y"])) for w in getattr(state, "warps", []) or []}
        if tool == "enter_warp":
            if warp_tiles and (tx, ty) not in warp_tiles:
                return f"reject(enter_warp({tx},{ty}): no warp on that tile in {state.map_name})"
            target_warp = next((w for w in getattr(state, "warps", []) or [] if int(w["x"]) == tx and int(w["y"]) == ty), None)
            if target_warp:
                dest = str(target_warp.get("to", "")).lower()
                if "_mart" in dest and state.money < 100 and not any("parcel" in k.lower() for k in state.key_items):
                    return f"reject(enter_warp({tx},{ty}): only ${state.money}, cannot afford Mart items)"
        if tool == "walk_to":
            if (tx, ty) not in warp_tiles and not self._tile_walkable(state, tx, ty):
                return f"reject(walk_to({tx},{ty}): wall tile in {state.map_name})"
            if abs(tx - state.x) + abs(ty - state.y) > 140:
                return f"reject(walk_to({tx},{ty}): too far from ({state.x},{state.y}))"
        return None

    # CODE QUALITY: Long method (~863 LOC). Dispatches all spatial, interaction, menu, and
    # party tools. Good candidate for a command-registry/handler-table refactor per tool group.
    def _execute_tool(self, state: GameState, action: Dict[str, Any], targets: Dict[str, Any]) -> str:
        tool = str(action.get("tool", "press")).lower()
        forbid_warps = self.memory.get_forbidden_warps(state, self.step_count, self.plan.objective)
        gate = self._validate_action(state, tool, action)
        if gate:
            return gate

        if state.field_locked and not state.in_battle and tool in (
            "go_to_exit", "enter_warp", "interact_at", "explore", "walk_to", "move"
        ):
            ui_cur = str(getattr(state, "ui_screen", "OVERWORLD") or "OVERWORLD")
            # NEVER convert movement into press(A) when Start Menu or another menu is open (causes Start<->Party deadlock!)
            if ui_cur in ("START_MENU", "PARTY_MENU", "BAG_MENU", "BUY_MENU", "PC_STORAGE", "OTHER_MENU") or getattr(self, "stuck_count", 0) >= 3:
                return self._execute_tool(state, {"tool": "press", "button": "B", "times": 2}, targets)
            if not state.dialogue:
                time.sleep(0.25)
                return f"wait_fade({tool})"
            return self._execute_tool(state, {"tool": "advance_dialogue", "times": 1}, targets)

        if state.in_battle and tool in ("go_to_exit", "enter_warp", "interact_at", "interact", "explore", "walk_to", "move", "swap_party_lead", "pc_swap", "heal_at_center", "buy_items"):
            return f"reject({tool}: cannot use overworld tool during battle — choose battle_move, battle_switch, battle_catch, use_item, or battle_run)"

        if tool == "swap_party_lead":
            slot = int(action.get("slot", 2))
            return self._swap_party_slot_to_front(state, slot)

        if tool == "pc_swap":
            dep = int(action.get("deposit_slot", 1))
            wdr = int(action.get("withdraw_box_slot", 1))
            return self._execute_pc_swap(state, dep, wdr, forbid_warps)

        if tool == "enter_name":
            # Only act if naming screen is genuinely open; otherwise advance intro/dialogue safely
            if state.naming_screen_type == "NONE":
                self.client.press_button("A", hold_frames=6, release_frames=12)
                self.client.wait_until_idle(1.5)
                return "press(A) [waiting for naming screen]"
            if state.naming_screen_type == "PLAYER":
                self._enter_name_on_keyboard("Hugo", max_len=7)
                return "enter_name('Hugo')"
            if state.naming_screen_type == "RIVAL":
                self._enter_name_on_keyboard("Clank", max_len=7)
                return "enter_name('Clank')"
            raw_name = "".join(ch for ch in str(action.get("name", "")) if ch.isalpha())
            used_nicks = {p.nickname.lower() for p in state.party}
            species_set = {p.species.lower() for p in state.party}
            bad = {"", "hugo", "clank", "red", "green", "blue", "leaf"} | used_nicks | species_set
            if raw_name.lower() in bad or len(raw_name) < 3:
                avail = [n for n in ELECTRICAL_COMPONENT_NAMES if n.lower() not in used_nicks]
                name = (avail[0] if avail else "Resistor")[:9]
            else:
                name = raw_name[:9]
            self._enter_name_on_keyboard(name, max_len=10)
            return f"enter_name({name!r}) [Electrical component]"

        if tool == "replan":
            self._force_replan_requested = True
            return "replan()"

        if tool == "advance_dialogue":
            if state.in_game and not state.in_battle and not state.field_locked:
                return self._execute_explore(state, "ANY", targets, forbid_warps, prefix="auto_explore_unlocked")
            times = max(1, min(5, int(action.get("times", 3))))
            for _ in range(times):
                self.client.press_button("A", hold_frames=6, release_frames=12)
                self.client.wait_until_idle(1.0)
                chk = self.reader.read_state()
                if chk.in_game and not chk.in_battle and not chk.field_locked:
                    break
                if chk.in_game and "nickname" in chk.dialogue.lower():
                    # Stop spam-pressing A once nickname prompt appears so next turn sees keyboard cleanly!
                    break
            return f"advance_dialogue(x{times})"

        if tool == "press":
            btn_raw = str(action.get("button", "A")).upper().strip()
            btn_map = {"CANCEL": "B", "BACK": "B", "ESC": "B", "ESCAPE": "B", "OK": "A", "CONFIRM": "A", "ENTER": "A"}
            btn = btn_map.get(btn_raw, btn_raw)
            times = max(1, min(5, int(action.get("times", 1))))
            done = 0
            for _ in range(times):
                self.client.press_button(btn, hold_frames=7, release_frames=11)
                done += 1
                if times > 1 and btn == "B":
                    self.client.wait_until_idle(0.5)
                    chk = self.reader.read_state()
                    if (chk.in_game and not chk.field_locked) or chk.in_battle:
                        break
            self.client.wait_until_idle(2.0)
            return f"press({btn} x{done})"

        if tool == "go_to_exit":
            direction = str(action.get("direction", "NORTH")).upper()
            dir_full = {"N": "NORTH", "UP": "NORTH", "S": "SOUTH", "DOWN": "SOUTH", "E": "EAST", "RIGHT": "EAST", "W": "WEST", "LEFT": "WEST"}
            direction = dir_full.get(direction, direction)
            conn = next((c for c in state.connections if c["dir"] == direction and c.get("target")), None)
            if conn is None or not conn.get("target"):
                avail_w = [
                    w for w in targets.get("warps", [])
                    if not w.get("just_exited_cooldown")
                    and not ("pokemoncenter_1f" in state.map_name.lower() and "_2f" in str(w.get("to", "")).lower())
                ]
                w_hints = ", ".join(f"enter_warp({w['x']},{w['y']})->{w['to']}" for w in avail_w[:4])
                e_hints = ", ".join(f"{e['dir']}->{e['to']}" for e in targets.get("exits", [])[:4])
                if state.is_indoors:
                    return f"reject(go_to_exit({direction}): indoors has no border exits — use {w_hints or 'enter_warp'})"
                extra = ""
                if e_hints:
                    extra += f" — reachable exits: {e_hints}"
                if w_hints:
                    extra += f"; reachable warps: {w_hints}"
                return f"reject(go_to_exit({direction}): no {direction} border exit on {state.map_name}{extra})"
            tx, ty = int(conn["target"][0]), int(conn["target"][1])
            reachable_dirs = {e["dir"] for e in targets.get("exits", [])}
            if targets.get("exits") is not None and conn["dir"] not in reachable_dirs and not state.is_indoors:
                # Border exit exists in ROM metadata but is unreachable from current side (e.g. Route 2 / Route 4 split by cave/forest).
                # NEVER silently hijack into a random warp (e.g. Pokemon Center); tell the model exact reachable alternatives!
                avail_w = [
                    w for w in targets.get("warps", [])
                    if not w.get("just_exited_cooldown") and "pokemoncenter" not in str(w.get("to", "")).lower()
                ] or [w for w in targets.get("warps", []) if not w.get("just_exited_cooldown")]
                w_hints = ", ".join(f"enter_warp({w['x']},{w['y']})->{w['to']}" for w in avail_w[:3])
                e_hints = ", ".join(f"{e['dir']}->{e['to']}" for e in targets.get("exits", [])[:3])
                extra = f" — reachable warps: {w_hints}" if w_hints else ""
                if e_hints:
                    extra += f"; reachable exits: {e_hints}"
                return f"reject(go_to_exit({conn['dir']}->{conn['to']}): unreachable from current side of {state.map_name}{extra})"
            blocked_edges = AgentWorker._get_blocked_edges(self, (state.map_group, state.map_num))
            path = self.reader.find_path(
                state, tx, ty, max_steps=240, avoid_warps=True,
                forbidden_tiles=forbid_warps, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
            )
            # Prevent immediate border ping-pong without hijacking into random warps or walking backwards
            _recent_b = getattr(self, "_recent_border_from", None)
            if _recent_b and _recent_b[0] == conn["to"] and (self.step_count - _recent_b[1]) < 2:
                return f"reject(go_to_exit({conn['dir']}->{conn['to']}): just crossed from {conn['to']})"
            # Append final border-crossing step!
            if (state.x, state.y) == (tx, ty) or path:
                cross_dir = {"NORTH": "UP", "SOUTH": "DOWN", "WEST": "LEFT", "EAST": "RIGHT"}.get(conn["dir"], "UP")
                path = list(path) + [cross_dir, cross_dir]
                taken, post, note = self._run_step_sequence(state, path, max_steps=24)
                if (post.map_group, post.map_num) != (state.map_group, state.map_num):
                    self._recent_border_from = (state.map_name, self.step_count)
                    if post.field_locked and not post.in_battle:
                        AgentWorker._wait_for_warp_transition(self, state.map_group, state.map_num, timeout=1.0)
                return f"go_to_exit({conn['dir']}->{conn['to']}) [{taken} steps {note}]".strip()
            return f"reject(go_to_exit({conn['dir']}->{conn['to']}): path blocked from ({state.x},{state.y}))"

        if tool == "enter_warp":
            to_sub = str(action.get("to", "")).strip().lower()
            wx = action.get("x")
            wy = action.get("y")
            chosen = None
            # When explicit (x, y) is given and on door-bounce cooldown, reject strictly without redirecting to a different warp!
            if wx is not None and wy is not None:
                try:
                    ex_x, ex_y = int(wx), int(wy)
                except (TypeError, ValueError):
                    ex_x, ex_y = -1, -1
                if ex_x >= 0 and ex_y >= 0 and self.memory.is_bounce_locked(state.map_group, state.map_num, ex_x, ex_y, self.step_count):
                    return f"enter_warp({ex_x},{ex_y}) [BLOCKED: door bounce cooldown — pick a different warp or explore]"
            if to_sub:
                avail_warps = [
                    w for w in targets.get("warps", [])
                    if not w.get("just_exited_cooldown")
                    and not (
                        "pokemoncenter_1f" in state.map_name.lower()
                        and "_2f" in str(w["to"]).lower()
                        and "2f" not in self.plan.objective.lower()
                    )
                ]
                exact = [w for w in avail_warps if to_sub == str(w["to"]).lower()]
                matches = exact or [w for w in avail_warps if to_sub in str(w["to"]).lower()]
                if matches:
                    if wx is not None and wy is not None:
                        coord_match = [w for w in matches if int(w["x"]) == int(wx) and int(w["y"]) == int(wy)]
                        chosen = coord_match[0] if coord_match else None
                    else:
                        chosen = matches[0]
            if chosen is None and wx is not None and wy is not None:
                tx, ty = int(wx), int(wy)
                if not self.memory.is_bounce_locked(state.map_group, state.map_num, tx, ty, self.step_count):
                    chosen = {"x": tx, "y": ty, "to": to_sub or "warp"}
                else:
                    return f"enter_warp({tx},{ty}) [BLOCKED: door bounce cooldown — do not re-enter just-exited building!]"
            if chosen is None and wx is None and wy is None and not to_sub and targets.get("warps"):
                non_cd = [w for w in targets["warps"] if not w.get("just_exited_cooldown")]
                if non_cd:
                    chosen = non_cd[0]
            if chosen is None:
                avail_str = ", ".join(f"{w['to']}({w['x']},{w['y']})" for w in targets.get("warps", [])[:4])
                return f"reject(enter_warp({to_sub or ''}): no matching reachable warp — available: {avail_str or 'none'})"

            if (
                "pokemoncenter_1f" in state.map_name.lower()
                and "_2f" in str(chosen.get("to", "")).lower()
                and "2f" not in self.plan.objective.lower()
            ):
                return f"enter_warp({chosen['x']},{chosen['y']}) [BLOCKED: PokemonCenter_2F is multiplayer-only — heal with Nurse Joy on 1F!]"

            tx, ty = int(chosen["x"]), int(chosen["y"])
            if self.memory.is_bounce_locked(state.map_group, state.map_num, tx, ty, self.step_count):
                return f"enter_warp({tx},{ty}) [BLOCKED: door bounce cooldown — do not re-enter just-exited building!]"
            reachable_warps = {(int(w["x"]), int(w["y"])) for w in targets.get("warps", [])}
            if reachable_warps and (tx, ty) not in reachable_warps and (state.x, state.y) != (tx, ty):
                blockers = self.reader.find_blocking_objects(state, tx, ty, forbidden_tiles=forbid_warps - {(tx, ty)}) if hasattr(self.reader, "find_blocking_objects") else []
                if blockers:
                    b_str = ", ".join(f"{b['kind']}({b['x']},{b['y']})" for b in blockers[:3])
                    return f"enter_warp({tx},{ty}) [unreachable: blocked by {b_str} — interact_at({blockers[0]['x']},{blockers[0]['y']}) first]"
                return f"enter_warp({tx},{ty}) [unreachable from current position]"
            mkey = (state.map_group, state.map_num)
            blocked_edges = AgentWorker._get_blocked_edges(self, mkey)
            other_forbid = forbid_warps - {(tx, ty)}
            learned_dir = self.memory.get_learned_warp_enter_dir(state.map_group, state.map_num, tx, ty)

            # If we know the exact entry direction (e.g. escalator entered via LEFT from (2,6)), route to approach tile first
            if learned_dir in DIR_DELTA and (state.x, state.y) != (tx, ty):
                ldx, ldy = DIR_DELTA[learned_dir]
                ax, ay = tx - ldx, ty - ldy
                if (state.x, state.y) != (ax, ay):
                    apath = self.reader.find_path(
                        state, ax, ay, max_steps=120, avoid_warps=True,
                        forbidden_tiles=other_forbid, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                    )
                    if apath:
                        taken, post, note = self._run_step_sequence(state, apath, max_steps=24)
                        if post.map_group != state.map_group or post.map_num != state.map_num or post.field_locked or post.in_battle:
                            return f"enter_warp({tx},{ty}->{chosen['to']}) [{taken} steps {note}]".strip()
                        state = post
                if (state.x, state.y) == (ax, ay):
                    self._last_move_dir = learned_dir
                    self.client.press_button(learned_dir, hold_frames=12, release_frames=4, run=False)
                    self.client.wait_until_idle(1.5)
                    post = AgentWorker._wait_for_warp_transition(self, state.map_group, state.map_num, timeout=2.2, min_wait=0.35)
                    trans = self.memory.observe(post, self.reader, self.step_count, learned_dir)
                    if trans:
                        self._recent_events.append(trans)
                        self.memory.save()
                        self.state_updated.emit(post)
                        return f"enter_warp({tx},{ty}) [entered via {learned_dir} -> {post.map_name}]"
                    if (post.x, post.y) == (state.x, state.y):
                        AgentWorker._add_blocked_edge(self, mkey, ((state.x, state.y), (tx, ty)), ttl=18)
                        blocked_edges = AgentWorker._get_blocked_edges(self, mkey)
                    state = post

            taken_approach = 0
            approach_note = ""
            if (state.x, state.y) != (tx, ty):
                path = self.reader.find_path(
                    state, tx, ty, max_steps=240, avoid_warps=True,
                    forbidden_tiles=other_forbid, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                    require_goal=True,
                )
                if path:
                    taken_approach, post, approach_note = self._run_step_sequence(state, path, max_steps=24)
                    if post.map_group != state.map_group or post.map_num != state.map_num or post.field_locked or post.in_battle:
                        return f"enter_warp({tx},{ty}->{chosen['to']}) [{taken_approach} steps {approach_note}]".strip()
                    state = post
                    blocked_edges = AgentWorker._get_blocked_edges(self, mkey)

            # Standing ON or right beside warp: trigger warp cleanly and wait for full fade transition!
            if (state.x, state.y) == (tx, ty):
                step_candidates: List[str] = []
                is_bottom_mat = bool(state.map_h > 0 and ty >= state.map_h - 2)
                if is_bottom_mat:
                    step_candidates.append("DOWN")
                learned = self.memory.get_learned_warp_enter_dir(state.map_group, state.map_num, tx, ty)
                if learned and learned not in step_candidates:
                    step_candidates.append(learned)
                for dname in ("DOWN", "UP", "LEFT", "RIGHT"):
                    if not state.walkable_dirs.get(dname, True) and dname not in step_candidates:
                        step_candidates.append(dname)
                for dname in ("DOWN", "UP", "LEFT", "RIGHT"):
                    if dname not in step_candidates:
                        step_candidates.append(dname)

                for sdir in step_candidates[:3]:
                    self._last_move_dir = sdir
                    self.client.press_button(sdir, hold_frames=12, release_frames=4, run=False)
                    self.client.wait_until_idle(1.5)
                    post = AgentWorker._wait_for_warp_transition(self, state.map_group, state.map_num, timeout=2.2, min_wait=0.35)
                    trans = self.memory.observe(post, self.reader, self.step_count, sdir)
                    if trans:
                        self._recent_events.append(trans)
                        self.memory.save()
                        self.state_updated.emit(post)
                        return f"enter_warp({tx},{ty}) [entered via {sdir} -> {post.map_name}]"
                    if (post.x, post.y) != (tx, ty):
                        break

                if not is_bottom_mat:
                    wkey = (state.map_group, state.map_num, tx, ty)
                    self._warp_attempts[wkey] = self._warp_attempts.get(wkey, 0) + 1
                    if self._warp_attempts[wkey] >= 2:
                        self.memory.mark_warp_failed(state.map_group, state.map_num, tx, ty)
                        self.memory.save()
                        return f"enter_warp({tx},{ty}) [marked dummy/failed warp — try alternate warp]"
            elif abs(state.x - tx) + abs(state.y - ty) == 1:
                sdir = "RIGHT" if tx > state.x else ("LEFT" if tx < state.x else ("DOWN" if ty > state.y else "UP"))
                edge = ((state.x, state.y), (tx, ty))
                if edge not in blocked_edges:
                    self._last_move_dir = sdir
                    self.client.press_button(sdir, hold_frames=12, release_frames=4, run=False)
                    self.client.wait_until_idle(1.5)
                    post = AgentWorker._wait_for_warp_transition(self, state.map_group, state.map_num, timeout=2.2, min_wait=0.35)
                    trans = self.memory.observe(post, self.reader, self.step_count, sdir)
                    if trans:
                        self._recent_events.append(trans)
                        self.memory.save()
                        self.state_updated.emit(post)
                        return f"enter_warp({tx},{ty}) [entered via {sdir} -> {post.map_name}]"
                    if (post.x, post.y) == (state.x, state.y):
                        AgentWorker._add_blocked_edge(self, mkey, edge, ttl=18)
                        blocked_edges = AgentWorker._get_blocked_edges(self, mkey)
                    state = post
                # Approach from this side was blocked: route to an alternate adjacent tile around (tx, ty)
                for adir, (adx, ady) in DIR_DELTA.items():
                    ax, ay = tx + adx, ty + ady
                    if (ax, ay) == (state.x, state.y) or ((ax, ay), (tx, ty)) in blocked_edges:
                        continue
                    alt_path = self.reader.find_path(
                        state, ax, ay, max_steps=40, avoid_warps=True,
                        forbidden_tiles=other_forbid, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                    )
                    if alt_path:
                        taken, _, note = self._run_step_sequence(state, alt_path, max_steps=16)
                        return f"enter_warp({tx},{ty}) [rerouted around blocked {sdir} -> {taken} steps {note}]".strip()
            if taken_approach > 0:
                return f"enter_warp({tx},{ty}) [approaching, {taken_approach} steps {approach_note}]".strip()
            blockers = self.reader.find_blocking_objects(state, tx, ty, forbidden_tiles=other_forbid) if hasattr(self.reader, "find_blocking_objects") else []
            if blockers:
                b_str = ", ".join(f"{b['kind']}({b['x']},{b['y']})" for b in blockers[:3])
                return f"enter_warp({tx},{ty}) [unreachable: blocked by {b_str} — interact_at({blockers[0]['x']},{blockers[0]['y']}) first]"
            return f"enter_warp({tx},{ty}) [unreachable from current position]"

        if tool == "interact_at":
            tx = int(action.get("x", state.x))
            ty = int(action.get("y", state.y))
            # Starter safety guard: in Oak's Lab with empty party, redirect accidental (8,4)/(10,4) ball clicks to (9,4) Squirtle!
            if state.map_name == "PalletTown_ProfessorOaksLab" and len(state.party) == 0 and (tx, ty) in ((8, 4), (10, 4)):
                tx, ty = 9, 4

            blocked_edges = AgentWorker._get_blocked_edges(self, (state.map_group, state.map_num))
            res = self.reader.find_adjacent_interaction_path(
                state, tx, ty, forbidden_tiles=forbid_warps, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
            )
            if res is None:
                return f"interact_at({tx},{ty}) [unreachable]"
            path, face_dir = res
            if path:
                taken, post, note = self._run_step_sequence(state, path, max_steps=14)
                if post.in_battle or post.field_locked or post.map_group != state.map_group:
                    return f"interact_at({tx},{ty}) [walked {taken} steps {note}]".strip()
                if (post.x, post.y) == (state.x, state.y) and note:
                    return f"interact_at({tx},{ty}) {note}".strip()
                if abs(post.x - tx) + abs(post.y - ty) > 2 or (
                    abs(post.x - tx) == 1 and abs(post.y - ty) == 1
                ):
                    return f"interact_at({tx},{ty}) [walking closer, {taken} steps {note}]".strip()
                state = post

            self.client.press_button(face_dir, hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=14)
            self.client.wait_until_idle(2.0)
            post = self.reader.read_state()
            self.memory.record_interaction(post, tx, ty, post.dialogue)
            self.memory.save()
            self.state_updated.emit(post)
            # A press that produces no dialogue and no menu means the tile is empty.
            # Report it loudly and count it, so the planner stops retrying it.
            key = (state.map_name, tx, ty)
            before = str(getattr(state, "dialogue", "") or "")
            after = str(getattr(post, "dialogue", "") or "")
            if not post.field_locked and (not after or after == before):
                n = self._dead_targets.get(key, 0) + 1
                self._dead_targets[key] = n
                if n >= 2:
                    return (
                        f"interact_at({tx},{ty}, face={face_dir}) [no response x{n}: "
                        f"nothing to talk to there — pick a different tile]"
                    )
            else:
                self._dead_targets.pop(key, None)
            return f"interact_at({tx},{ty}, face={face_dir})"

        dir_alias = {
            "NORTH": "UP", "N": "UP",
            "SOUTH": "DOWN", "S": "DOWN",
            "WEST": "LEFT", "W": "LEFT",
            "EAST": "RIGHT", "E": "RIGHT",
        }

        if tool == "interact":
            direction = str(action.get("direction", state.facing)).upper()
            direction = dir_alias.get(direction, direction)
            dx, dy = DIR_DELTA.get(direction, (0, 0))
            tx, ty = state.x + dx, state.y + dy
            if state.map_name == "PalletTown_ProfessorOaksLab" and len(state.party) == 0 and (tx, ty) in ((8, 4), (10, 4)):
                return self._execute_tool(state, {"tool": "interact_at", "x": 9, "y": 4}, targets)
            if direction in ("UP", "DOWN", "LEFT", "RIGHT"):
                self.client.press_button(direction, hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=14)
            self.client.wait_until_idle(2.0)
            post = self.reader.read_state()
            self.memory.record_interaction(post, tx, ty, post.dialogue)
            self.memory.save()
            return f"interact({direction})"

        if tool == "explore":
            pref = str(action.get("direction", "ANY")).upper()
            return self._execute_explore(state, pref, targets, forbid_warps)

        if tool == "walk_to":
            tx = int(action.get("x", state.x))
            ty = int(action.get("y", state.y))
            if (tx, ty) in forbid_warps:
                return f"walk_to({tx},{ty}) [BLOCKED: door bounce cooldown on ({tx},{ty})]"
            warp_coords = {(w["x"], w["y"]) for w in state.warps}
            blocked_edges = AgentWorker._get_blocked_edges(self, (state.map_group, state.map_num))
            forbidden = set(forbid_warps)
            if action.get("avoid_warp_tiles"):
                forbidden |= {c for c in warp_coords if c != (tx, ty)}
            path = self.reader.find_path(
                state, tx, ty, max_steps=(400 if action.get("avoid_warp_tiles") else 180), avoid_warps=True,
                forbidden_tiles=forbidden, blocked_edges=blocked_edges,
                edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                require_goal=True,
            )
            if not path:
                blockers = self.reader.find_blocking_objects(state, tx, ty, forbidden_tiles=forbidden) if hasattr(self.reader, "find_blocking_objects") else []
                if blockers:
                    b_str = ", ".join(f"{b['kind']}({b['x']},{b['y']})" for b in blockers[:3])
                    return f"walk_to({tx},{ty}) [unreachable: blocked by {b_str} — interact_at({blockers[0]['x']},{blockers[0]['y']}) first]"
                return f"walk_to({tx},{ty}) [unreachable from ({state.x},{state.y})]"
            taken, _, note = self._run_step_sequence(state, path, max_steps=20)
            return f"walk_to({tx},{ty}) [{taken}/{len(path)} steps {note}]".strip()

        if tool == "move":
            direction = str(action.get("direction", "UP")).upper()
            direction = dir_alias.get(direction, direction)
            if direction not in DIR_DELTA:
                direction = "UP"
            steps = max(1, min(4, int(action.get("steps", 1))))
            dx, dy = DIR_DELTA[direction]
            safe_dirs: List[str] = []
            cx, cy = state.x, state.y
            for _ in range(steps):
                nx, ny = cx + dx, cy + dy
                if (nx, ny) in forbid_warps:
                    break
                safe_dirs.append(direction)
                cx, cy = nx, ny
            if not safe_dirs:
                return f"move({direction}) [BLOCKED: prevents re-entering just-exited doorway!]"
            taken, _, note = self._run_step_sequence(state, safe_dirs, max_steps=steps)
            return f"move({direction} x{taken}) {note}".strip()

        if str(tool).startswith("battle_"):
            # The action was chosen from a state read ~2.5s old, before the model call.
            # Re-read now: a wild battle often ends inside that window, and battle key
            # sequences pressed in the overworld just walk the player into new encounters.
            fresh = self.reader.read_state()
            if not fresh.in_battle:
                self._last_state = fresh
                route_action = self._next_route_action(fresh)
                if route_action is not None:
                    return self._execute_tool(fresh, route_action, targets)
                return f"skip({tool}: not in battle)"
            state = fresh

        if tool == "battle_move":
            slot = max(1, min(4, int(action.get("slot", 1))))
            ui_scr = str(getattr(state, "ui_screen", "BATTLE_ACTION") or "BATTLE_ACTION")
            if ui_scr == "BATTLE_TEXT":
                self.client.press_button("A", hold_frames=6, release_frames=14)
                self.client.wait_until_idle(1.0)
                return "advance_battle_text()"
            if ui_scr in ("PARTY_MENU", "BAG_MENU"):
                for _ in range(4):
                    self.client.press_button("B", hold_frames=6, release_frames=14)
                    self.client.wait_until_idle(1.2)
                    chk_m = self.reader.read_state()
                    if not chk_m.in_battle or getattr(chk_m, "ui_screen", "") in ("BATTLE_ACTION", "BATTLE_MOVE"):
                        state = chk_m
                        ui_scr = str(getattr(state, "ui_screen", "BATTLE_ACTION") or "BATTLE_ACTION")
                        break
            if ui_scr != "BATTLE_MOVE":
                # Ensure we are at BATTLE_ACTION top-left (FIGHT) and press A to open move menu
                for _ in range(2):
                    if getattr(self.reader.read_state(), "ui_screen", "") == "BATTLE_MOVE":
                        break
                    self.client.press_button("UP", hold_frames=5, release_frames=10)
                    self.client.press_button("LEFT", hold_frames=5, release_frames=10)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.8)
            # Move grid: 1=top-left 2=top-right 3=bottom-left 4=bottom-right. Clamp to slot 1 first.
            self.client.press_button("LEFT", hold_frames=5, release_frames=10)
            self.client.press_button("UP", hold_frames=5, release_frames=10)
            if slot in (2, 4):
                self.client.press_button("RIGHT", hold_frames=5, release_frames=10)
            if slot in (3, 4):
                self.client.press_button("DOWN", hold_frames=5, release_frames=10)
            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(2.2)
            post = self.reader.read_state()
            post_dlow = str(getattr(post, "dialogue", "") or "").lower()
            if "no pp" in post_dlow or "disabled" in post_dlow:
                self._battle_plan = None
                self.client.press_button("B", hold_frames=5, release_frames=10)
                self.client.wait_until_idle(0.8)
                return f"battle_move(slot {slot}) [failed: {post.dialogue[:50]}]"
            # Commit model-chosen tactical continuation ("ko" or "half_hp") for zero-latency follow-up turns!
            if state.party and 1 <= state.active_battle_slot <= len(state.party) and state.enemy is not None:
                ap = state.party[state.active_battle_slot - 1]
                mname = ap.moves[slot - 1] if 1 <= slot <= len(ap.moves) else ""
                is_status_mv = mname.strip().lower() in STATUS_MOVES
                raw_rep = str(action.get("repeat_until", "") or "").strip().lower()
                if raw_rep not in ("ko", "half_hp", "once"):
                    raw_rep = "once" if is_status_mv else "ko"
                if raw_rep in ("ko", "half_hp") and not is_status_mv:
                    cur_bp = getattr(self, "_battle_plan", None)
                    if not (
                        cur_bp
                        and cur_bp.get("move_slot") == slot
                        and cur_bp.get("repeat_until") == raw_rep
                        and cur_bp.get("active_slot") == state.active_battle_slot
                        and cur_bp.get("enemy_id") == int(state.enemy.species_id)
                        and cur_bp.get("enemy_slot") == int(getattr(state, "enemy_battle_slot", 1))
                    ):
                        self._battle_plan = {
                            "move_slot": slot,
                            "repeat_until": raw_rep,
                            "enemy_id": int(state.enemy.species_id),
                            "enemy_slot": int(getattr(state, "enemy_battle_slot", 1)),
                            "active_slot": int(state.active_battle_slot),
                            "prev_active_hp": int(ap.hp),
                            "prev_active_status": int(ap.status),
                            "prev_enemy_hp": int(state.enemy.hp),
                            "zero_dmg_turns": 0,
                            "turns_used": 1,
                        }
                else:
                    self._battle_plan = None
            return f"battle_move(slot {slot})"

        if tool == "battle_catch":
            self._battle_plan = None
            if state.battle_type == "TRAINER":
                return "reject(battle_catch: cannot catch trainer Pokemon)"
            has_ball = any("ball" in b.lower() for b in state.bag_items)
            if not has_ball:
                return "reject(battle_catch: no Poke Balls in bag)"
            # Return to BATTLE_ACTION if in a submenu, then open BAG (top-right)
            if getattr(state, "ui_screen", "") in ("BATTLE_MOVE", "PARTY_MENU"):
                self.client.press_button("B", hold_frames=6, release_frames=12)
                self.client.wait_until_idle(1.2)
            self.client.press_button("UP", hold_frames=6, release_frames=8)
            self.client.press_button("LEFT", hold_frames=6, release_frames=8)
            self.client.press_button("RIGHT", hold_frames=6, release_frames=8)
            self.client.press_button("A", hold_frames=6, release_frames=24)
            self.client.wait_until_idle(2.0)
            # Switch to POKE BALLS pocket (2 rights from leftmost ITEMS pocket)
            for _ in range(3):
                self.client.press_button("LEFT", hold_frames=5, release_frames=9)
            for _ in range(2):
                self.client.press_button("RIGHT", hold_frames=5, release_frames=9)
            # Select first ball + USE
            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(0.8)
            self.client.press_button("A", hold_frames=6, release_frames=16)
            self.client.wait_until_idle(5.0)
            return "battle_catch(Poke Ball)"

        if tool == "heal_at_center":
            if "pokemoncenter_1f" not in state.map_name.lower():
                return "heal_at_center() [not in PokemonCenter_1F]"
            # Nurse Joy stands behind the top-center counter (lowest y NPC, typically (7, 2))
            nurse = min(state.nearby_npcs, key=lambda n: (int(n["y"]), abs(int(n["x"]) - 7))) if state.nearby_npcs else {"x": 7, "y": 2}
            nx, ny = int(nurse["x"]), int(nurse["y"])
            res = self.reader.find_adjacent_interaction_path(state, nx, ny, forbidden_tiles=forbid_warps)
            if res is None:
                return f"heal_at_center({nx},{ny}) [unreachable]"
            path, face_dir = res
            if path:
                taken, post, note = self._run_step_sequence(state, path, max_steps=14)
                if post.in_battle or post.field_locked or post.map_group != state.map_group:
                    return f"heal_at_center() [walked {taken} steps {note}]".strip()
                if abs(post.x - nx) + abs(post.y - ny) > 2 or (abs(post.x - nx) == 1 and abs(post.y - ny) == 1):
                    return f"heal_at_center() [walking to Nurse Joy, {taken} steps]"
                state = post

            self.client.press_button(face_dir, hold_frames=5, release_frames=8)
            for _ in range(14):
                self.client.press_button("A", hold_frames=7, release_frames=16)
                self.client.wait_until_idle(1.5)
                post = self.reader.read_state()
                if not post.field_locked and post.party and all(p.hp == p.max_hp and p.status == 0 for p in post.party):
                    break
            self.client.press_button("B", hold_frames=6, release_frames=10)
            self.client.wait_until_idle(1.0)
            self.state_updated.emit(self.reader.read_state())
            return f"heal_at_center({nx},{ny}) [healed party]"

        if tool == "buy_items":
            if "_mart" not in state.map_name.lower():
                return "buy_items() [not inside a Poke Mart]"
            want = str(action.get("item", "potion")).strip().lower()
            qty = max(1, min(10, int(action.get("qty", 4))))
            # Mart clerk stands behind the left counter (lowest x NPC, typically (2, 5))
            clerk = min(state.nearby_npcs, key=lambda n: (int(n["x"]), int(n["y"]))) if state.nearby_npcs else {"x": 2, "y": 5}
            cx, cy = int(clerk["x"]), int(clerk["y"])
            res = self.reader.find_adjacent_interaction_path(state, cx, cy, forbidden_tiles=forbid_warps)
            if res is None:
                return f"buy_items({want}) [clerk unreachable]"
            path, face_dir = res
            if path:
                taken, post, note = self._run_step_sequence(state, path, max_steps=14)
                if post.in_battle or post.field_locked or post.map_group != state.map_group:
                    return f"buy_items({want}) [walked {taken} steps {note}]".strip()
                if abs(post.x - cx) + abs(post.y - cy) > 2 or (abs(post.x - cx) == 1 and abs(post.y - cy) == 1):
                    return f"buy_items({want}) [walking to clerk, {taken} steps]"
                state = post

            # Open Mart BUY menu and read live sShopData item list from RAM (works in EVERY Kanto Mart!)
            self.client.press_button(face_dir, hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=16)  # Welcome!
            self.client.wait_until_idle(1.0)
            self.client.press_button("A", hold_frames=7, release_frames=18)  # BUY
            self.client.wait_until_idle(1.5)

            live_items = self.reader.read_active_shop_items() if hasattr(self.reader, "read_active_shop_items") else []
            offset = None
            if live_items:
                want_norm = want.replace(" ", "").replace("-", "")
                for idx_i, sname in enumerate(live_items):
                    sn = sname.lower().replace(" ", "").replace("-", "")
                    if want_norm == sn or want_norm in sn:
                        offset = idx_i
                        break
                if offset is None:
                    for _ in range(4):
                        self.client.press_button("B", hold_frames=6, release_frames=12)
                    self.client.wait_until_idle(1.0)
                    return f"reject(buy_items({want}): not sold here; stock={live_items[:8]})"
            else:
                item_offsets = {"pokeball": 0, "poke ball": 0, "potion": 1, "antidote": 2, "paralyz": 3}
                offset = next((v for k, v in item_offsets.items() if k in want), 1)

            for _ in range(offset):
                self.client.press_button("DOWN", hold_frames=5, release_frames=9)
            self.client.press_button("A", hold_frames=7, release_frames=14)  # Select item
            self.client.wait_until_idle(0.6)
            for _ in range(qty - 1):
                self.client.press_button("UP", hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=14)  # Confirm qty
            self.client.wait_until_idle(0.6)
            self.client.press_button("A", hold_frames=7, release_frames=18)  # Confirm YES
            self.client.wait_until_idle(1.0)
            for _ in range(5):
                self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(1.5)
            self.state_updated.emit(self.reader.read_state())
            return f"buy_items({want} x{qty})"

        if tool in ("use_item", "use_potion"):
            self._battle_plan = None
            want_item = str(action.get("item", "")).strip().lower()
            revive_keys = ("max revive", "revive")
            pp_keys = ("max elixir", "elixir", "max ether", "ether")
            status_keys = ("full restore", "full heal", "antidote", "awakening", "paralyz heal", "burn heal", "ice heal", "pecha berry", "chesto berry", "cheri berry")
            heal_keys = ("full restore", "max potion", "hyper potion", "super potion", "potion", "fresh water", "soda pop", "lemonade", "moomoo milk", "sitrus berry", "oran berry")

            item_idx = None
            item_name = ""
            # 1. Exact or substring match on explicitly requested item
            if want_item:
                for i, iname in enumerate(state.items_pocket):
                    if want_item in iname.lower():
                        item_idx = i
                        item_name = iname
                        break
            # 2. Category fallback if generic call (e.g. use_potion)
            if item_idx is None:
                is_revive_req = any(k in want_item for k in revive_keys)
                is_pp_req = any(k in want_item for k in pp_keys)
                is_status_req = any(k in want_item for k in status_keys)
                search_keys = (
                    revive_keys if is_revive_req
                    else (pp_keys if is_pp_req
                    else (status_keys if is_status_req else heal_keys))
                )
                for i, iname in enumerate(state.items_pocket):
                    if any(hk in iname.lower() for hk in search_keys):
                        item_idx = i
                        item_name = iname
                        break
            if item_idx is None:
                return f"reject({tool}({want_item or 'heal'}): item not in bag; items={state.items_pocket[:8]})"

            iname_low = item_name.lower()
            is_revive = any(k in iname_low for k in revive_keys)
            is_pp = any(k in iname_low for k in pp_keys)
            is_status_only = any(k in iname_low for k in ("antidote", "awakening", "paralyz", "burn heal", "ice heal", "full heal", "pecha", "chesto", "cheri"))

            slot = max(1, min(max(1, len(state.party)), int(action.get("slot", 1))))
            if state.party:
                target_mon = state.party[slot - 1]
                if is_revive and target_mon.hp > 0:
                    fainted_slots = [i + 1 for i, p in enumerate(state.party) if p.hp <= 0]
                    if fainted_slots:
                        slot = fainted_slots[0]
                    else:
                        return f"reject({tool}({item_name}): no fainted Pokemon to revive)"
                elif not is_revive and target_mon.hp <= 0:
                    return f"reject({tool}({item_name} -> slot {slot}): target is fainted — use Revive instead)"
                elif is_status_only and target_mon.status == 0:
                    needy = [i + 1 for i, p in enumerate(state.party) if p.hp > 0 and p.status != 0]
                    if needy:
                        slot = needy[0]

            if state.in_battle:
                if getattr(state, "ui_screen", "") in ("BATTLE_MOVE", "PARTY_MENU"):
                    self.client.press_button("B", hold_frames=6, release_frames=12)
                    self.client.wait_until_idle(1.2)
                self.client.press_button("UP", hold_frames=6, release_frames=8)
                self.client.press_button("LEFT", hold_frames=6, release_frames=8)
                self.client.press_button("RIGHT", hold_frames=6, release_frames=8)
                self.client.press_button("A", hold_frames=6, release_frames=24)
                self.client.wait_until_idle(2.0)
            else:
                bag_row = 2 if state.has_pokedex else 1
                self.client.press_button("START", hold_frames=7, release_frames=16)
                self.client.wait_until_idle(1.0)
                try:
                    cur_pos = int(self.client.read_bytes(0x020370F4, 1)[0])
                    num_items = max(1, int(self.client.read_bytes(0x020370F5, 1)[0]))
                    steps_down = (bag_row - cur_pos) % num_items
                except Exception:
                    steps_down = bag_row
                for _ in range(steps_down):
                    self.client.press_button("DOWN", hold_frames=5, release_frames=9)
                    self.client.wait_until_idle(0.4)
                self.client.press_button("A", hold_frames=6, release_frames=24)
                self.client.wait_until_idle(2.0)

            # Switch to leftmost ITEMS pocket (pocket 0) and select item_idx
            for _ in range(3):
                self.client.press_button("LEFT", hold_frames=5, release_frames=9)
            for _ in range(item_idx):
                self.client.press_button("DOWN", hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(0.8)
            self.client.press_button("A", hold_frames=6, release_frames=20)
            self.client.wait_until_idle(1.8)
            # Party screen: resolve visual slot in case battle menu reordered gPlayerParty, then use RAM-verified slotId!
            visual_slot = slot
            if state.party and 1 <= slot <= len(state.party):
                want_mon = state.party[slot - 1]
                pm_st = self.reader.read_state()
                for vi, vp in enumerate(getattr(pm_st, "party", []) or [], start=1):
                    if vp.species_id == want_mon.species_id and vp.level == want_mon.level and vp.hp == want_mon.hp and vp.nickname == want_mon.nickname:
                        visual_slot = vi
                        break
            self._move_party_menu_cursor(visual_slot)
            self.client.press_button("A", hold_frames=6, release_frames=22)
            self.client.wait_until_idle(1.5)
            # Ether asks which move slot to restore PP for
            if is_pp and "elixir" not in iname_low:
                self.client.press_button("A", hold_frames=6, release_frames=18)
                self.client.wait_until_idle(1.5)
            self.client.press_button("A", hold_frames=6, release_frames=14)
            if not state.in_battle:
                for _ in range(5):
                    self.client.press_button("B", hold_frames=6, release_frames=12)
                    self.client.wait_until_idle(0.5)
                    if not self.reader.read_state().field_locked:
                        break
            self.client.wait_until_idle(3.5)
            return f"use_item({item_name} -> slot {slot})"

        if tool == "battle_switch":
            self._disabled_moves.clear()
            self._run_failed_in_battle = False
            self._battle_plan = None
            prev_active_slot = int(state.active_battle_slot)
            slot = max(1, min(6, int(action.get("slot", 2))))
            if not state.party or slot > len(state.party) or state.party[slot - 1].hp <= 0:
                return f"reject(battle_switch({slot}): slot invalid or fainted)"
            if slot == state.active_battle_slot and state.party[slot - 1].hp > 0:
                return f"reject(battle_switch({slot}): already active in battle)"

            ui_scr = str(getattr(state, "ui_screen", "BATTLE_ACTION") or "BATTLE_ACTION")
            if ui_scr != "PARTY_MENU":
                if ui_scr == "BATTLE_MOVE":
                    self.client.press_button("B", hold_frames=5, release_frames=10)
                    self.client.wait_until_idle(1.0)
                # Open POKEMON menu (bottom-left of battle action menu)
                self.client.press_button("UP", hold_frames=5, release_frames=8)
                self.client.press_button("LEFT", hold_frames=5, release_frames=8)
                self.client.press_button("DOWN", hold_frames=5, release_frames=8)
                self.client.press_button("A", hold_frames=6, release_frames=20)
                for _ in range(10):
                    self.client.wait_until_idle(0.4)
                    if getattr(self.reader.read_state(), "ui_screen", "") == "PARTY_MENU":
                        break

            # Close any open "Do what with this POKeMON?" or error dialogue before moving cursor
            cur_pm = self.reader.read_state()
            cur_dlow = str(getattr(cur_pm, "dialogue", "") or "").lower()
            if any(k in cur_dlow for k in ("do what", "no energy", "already in")):
                self.client.press_button("B", hold_frames=5, release_frames=12)
                self.client.wait_until_idle(0.8)

            # Recompute visual slot index on the open Party Menu!
            # Note: Gen 3 battle party menu temporarily reorders gPlayerParty to match screen order,
            # so find the target Pokemon by species/nickname/hp in the fresh open-menu party list!
            want_mon = state.party[slot - 1]
            pm_state = self.reader.read_state()
            visual_slot = slot
            if pm_state.party:
                for vi, vp in enumerate(pm_state.party, start=1):
                    if vp.species_id == want_mon.species_id and vp.level == want_mon.level and vp.hp == want_mon.hp and vp.nickname == want_mon.nickname:
                        visual_slot = vi
                        break

            # Navigate to exact visual slot using RAM-verified gPartyMenu.slotId (zero wraparound bugs!)
            self._move_party_menu_cursor(visual_slot)
            # Confirm Pokemon -> SHIFT / SEND OUT (1st submenu option)
            self.client.press_button("A", hold_frames=7, release_frames=18)
            self.client.wait_until_idle(1.2)
            mid_sw = self.reader.read_state()
            if getattr(mid_sw, "ui_screen", "") == "PARTY_MENU":
                self.client.press_button("A", hold_frames=7, release_frames=18)
                self.client.wait_until_idle(2.0)
            post = self.reader.read_state()
            for _ in range(12):
                if not post.in_battle or getattr(post, "ui_screen", "") != "PARTY_MENU":
                    break
                time.sleep(0.2)
                post = self.reader.read_state()
            self.log_entry.emit(
                "SWITCH",
                f"switch -> {want_mon.species} (slot {slot}, visual {visual_slot})",
                f"active now slot {getattr(post, 'active_battle_slot', '?')} (in_battle={post.in_battle})",
            )
            if post.in_battle and getattr(post, "ui_screen", "") == "PARTY_MENU":
                return f"battle_switch(slot {slot}) [failed: remained in party menu]"
            if state.enemy is not None and prev_active_slot != slot:
                ekey = (int(state.enemy.species_id), int(getattr(state, "enemy_battle_slot", 1)))
                sw_map = getattr(self, "_battle_switches_by_enemy", None)
                if isinstance(sw_map, dict):
                    sw_map.setdefault(ekey, []).append(prev_active_slot)
            return f"battle_switch(slot {slot})"

        if tool == "battle_run":
            self._battle_plan = None
            if state.battle_type == "TRAINER":
                return "reject(battle_run: cannot flee trainer battle)"
            return self._flee_wild()

        self.client.press_button("A", hold_frames=6, release_frames=10)
        self.client.wait_until_idle(2.0)
        return f"fallback_A({tool})"

    def _execute_pc_swap(self, state: GameState, deposit_slot: int, withdraw_box_slot: int, forbid_warps: set) -> str:
        """Swap party slot (1-based) with PC Box 1 slot (1-based, 6 cols x 5 rows) at a PokemonCenter_1F PC."""
        if "pokemoncenter_1f" not in state.map_name.lower():
            return "pc_swap() [not in PokemonCenter_1F]"
        pc_x, pc_y = 13, 4
        if (state.x, state.y) != (pc_x, pc_y):
            path = self.reader.find_path(state, pc_x, pc_y, max_steps=60, avoid_warps=True, forbidden_tiles=forbid_warps)
            if not path:
                return f"pc_swap() [PC at ({pc_x},{pc_y}) unreachable]"
            taken, post, note = self._run_step_sequence(state, path, max_steps=16)
            if (post.x, post.y) != (pc_x, pc_y):
                return f"pc_swap() [walking to PC, {taken} steps {note}]".strip()
            state = post

        # Face PC, open SOMEONE'S PC / BILL'S PC -> DEPOSIT -> WITHDRAW
        self.client.press_button("UP", hold_frames=6, release_frames=10)
        self.client.press_button("A", hold_frames=6, release_frames=16)  # Booted up PC
        self.client.wait_until_idle(1.2)
        self.client.press_button("A", hold_frames=6, release_frames=16)  # Someone's/Bill's PC (row 0)
        self.client.wait_until_idle(1.2)
        self.client.press_button("A", hold_frames=6, release_frames=16)  # Accessed Pokemon Storage
        self.client.wait_until_idle(1.2)

        # DEPOSIT POKEMON (2nd option: WITHDRAW=0, DEPOSIT=1, MOVE=2)
        self.client.press_button("DOWN", hold_frames=5, release_frames=10)
        self.client.press_button("A", hold_frames=6, release_frames=18)
        self.client.wait_until_idle(1.8)
        for _ in range(deposit_slot - 1):
            self.client.press_button("DOWN", hold_frames=5, release_frames=10)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(0.8)
        self.client.press_button("A", hold_frames=6, release_frames=14)  # DEPOSIT
        self.client.wait_until_idle(0.8)
        self.client.press_button("A", hold_frames=6, release_frames=16)  # Confirm
        self.client.wait_until_idle(1.4)
        self.client.press_button("B", hold_frames=6, release_frames=14)  # Back to PC menu
        self.client.wait_until_idle(1.2)

        # WITHDRAW POKEMON (1st option)
        self.client.press_button("UP", hold_frames=5, release_frames=10)
        self.client.press_button("A", hold_frames=6, release_frames=18)
        self.client.wait_until_idle(1.8)
        # Box 1 grid: 6 columns x 5 rows (0-indexed from top-left slot 1)
        idx0 = max(0, withdraw_box_slot - 1)
        row, col = idx0 // 6, idx0 % 6
        for _ in range(row):
            self.client.press_button("DOWN", hold_frames=5, release_frames=10)
        for _ in range(col):
            self.client.press_button("RIGHT", hold_frames=5, release_frames=10)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(0.8)
        self.client.press_button("A", hold_frames=6, release_frames=16)  # WITHDRAW
        self.client.wait_until_idle(1.5)

        for _ in range(6):
            self.client.press_button("B", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(0.8)
            chk = self.reader.read_state()
            if not chk.field_locked and getattr(chk, "ui_screen", "OVERWORLD") == "OVERWORLD":
                break
        self.state_updated.emit(self.reader.read_state())
        return f"pc_swap(deposit={deposit_slot}, withdraw_box1={withdraw_box_slot})"

    def _swap_party_slot_to_front(self, state: GameState, slot: int) -> str:
        """Swap 1-based party slot (>=2) with slot 1 via START -> POKEMON -> SWITCH."""
        if slot < 2 or not state.party or slot > len(state.party):
            return f"swap_lead({slot}) [invalid slot]"
        pk_row = 1 if state.has_pokedex else 0
        self.client.press_button("START", hold_frames=7, release_frames=16)
        self.client.wait_until_idle(1.0)
        time.sleep(0.3)
        try:
            cur_pos = int(self.client.read_bytes(0x020370F4, 1)[0])
            num_items = max(1, int(self.client.read_bytes(0x020370F5, 1)[0]))
        except Exception:
            cur_pos, num_items = 0, 7
        steps_down = (pk_row - cur_pos) % num_items
        for _ in range(steps_down):
            self.client.press_button("DOWN", hold_frames=5, release_frames=10)
            self.client.wait_until_idle(0.5)
        try:
            chk_pos = int(self.client.read_bytes(0x020370F4, 1)[0])
            if chk_pos != pk_row:
                self.client.press_button("B", hold_frames=6, release_frames=12)
                self.client.wait_until_idle(0.5)
                return f"swap_lead({slot}) [aborted: start cursor={chk_pos} != {pk_row}]"
        except Exception:
            pass
        self.client.press_button("A", hold_frames=6, release_frames=18)
        self.client.wait_until_idle(2.0)
        time.sleep(0.6)
        self._move_party_menu_cursor(slot)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(1.2)
        self.client.press_button("DOWN", hold_frames=5, release_frames=10)
        self.client.wait_until_idle(0.8)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(1.2)
        self._move_party_menu_cursor(1)
        self.client.press_button("A", hold_frames=6, release_frames=16)
        self.client.wait_until_idle(2.0)
        time.sleep(0.4)
        for _ in range(6):
            if not self.reader.read_state().field_locked:
                break
            self.client.press_button("B", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(1.5)
            time.sleep(0.25)
        return f"swap_lead(slot {slot} <-> slot 1)"

    def _execute_explore(
        self,
        state: GameState,
        pref_dir: str,
        targets: Dict[str, Any],
        forbid_warps: set,
        prefix: str = "explore",
    ) -> str:
        """Autonomously navigate toward story triggers, unexplored frontiers, unread signs, or unvisited warps."""
        blocked_edges = AgentWorker._get_blocked_edges(self, (state.map_group, state.map_num))
        # 1. Active story triggers (e.g. Oak grass gap, Rival lab trigger)
        if targets.get("triggers"):
            tr = targets["triggers"][0]
            path = self.reader.find_path(
                state, tr["x"], tr["y"], max_steps=240, avoid_warps=True,
                forbidden_tiles=forbid_warps, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
            )
            if path:
                taken, _, note = self._run_step_sequence(state, path, max_steps=14)
                return f"{prefix}(trigger {tr['x']},{tr['y']}) [{taken} steps {note}]".strip()

        # 2. Unexplored frontiers (prefer matching direction if specified, fall back to others if blocked)
        frontiers = targets.get("frontiers", [])
        if frontiers:
            ordered = [f for f in frontiers if f["dir"] == pref_dir] + [f for f in frontiers if f["dir"] != pref_dir]
            for chosen_f in ordered:
                blocked_edges = AgentWorker._get_blocked_edges(self, (state.map_group, state.map_num))
                path = self.reader.find_path(
                    state, chosen_f["x"], chosen_f["y"], max_steps=240, avoid_warps=True,
                    forbidden_tiles=forbid_warps, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                )
                if path:
                    taken, post, note = self._run_step_sequence(state, path, max_steps=14)
                    if (post.x, post.y) != (state.x, state.y) or post.in_battle or post.field_locked or post.map_group != state.map_group:
                        return f"{prefix}({chosen_f['dir']} frontier {chosen_f['x']},{chosen_f['y']}) [{taken} steps {note}]".strip()
            return f"{prefix}({ordered[0]['dir']} frontier {ordered[0]['x']},{ordered[0]['y']}) [blocked]"

        # 3. Unread signs (learns building names!)
        if targets.get("unread_signs"):
            sg = targets["unread_signs"][0]
            return self._execute_tool(state, {"tool": "interact_at", "x": sg["x"], "y": sg["y"]}, targets)

        # 4. Reachable border exits matching pref_dir or any
        exits = targets.get("exits", [])
        if exits:
            ex = next((e for e in exits if e["dir"] == pref_dir), exits[0])
            return self._execute_tool(state, {"tool": "go_to_exit", "direction": ex["dir"]}, targets)

        # 5. Unvisited non-cooldown warps (never enter PokemonCenter_2F multiplayer floor)
        unvisited_w = [
            w for w in targets.get("warps", [])
            if w["visits"] == 0
            and not w.get("just_exited_cooldown")
            and not ("pokemoncenter_1f" in state.map_name.lower() and "_2f" in str(w.get("to", "")).lower())
        ]
        if unvisited_w:
            w0 = unvisited_w[0]
            return self._execute_tool(state, {"tool": "enter_warp", "x": w0["x"], "y": w0["y"], "to": w0["to"]}, targets)

        # 5b. Un-talked NPCs (especially Gym Leaders at the back of *_Gym maps)
        nearby = getattr(state, "nearby_npcs", []) or []
        if nearby:
            mid = self.memory.map_id(state.map_group, state.map_num)
            talked = self.memory.maps.get(mid, {}).get("npcs", {})
            untalked = [n for n in nearby if f"{int(n['x'])},{int(n['y'])}" not in talked]
            if untalked:
                if "_gym" in state.map_name.lower():
                    untalked.sort(key=lambda n: (int(n["y"]), abs(int(n["x"]) - state.x)))
                else:
                    untalked.sort(key=lambda n: abs(int(n["x"]) - state.x) + abs(int(n["y"]) - state.y))
                npc = untalked[0]
                return self._execute_tool(state, {"tool": "interact_at", "x": int(npc["x"]), "y": int(npc["y"])}, targets)

        # 6. Random reachable wander fallback
        fw = targets.get("fallback_wander")
        if fw:
            path = self.reader.find_path(
                state, int(fw[0]), int(fw[1]), max_steps=80, avoid_warps=True,
                forbidden_tiles=forbid_warps, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
            )
            if path:
                taken, _, note = self._run_step_sequence(state, path, max_steps=10)
                return f"{prefix}(wander {fw[0]},{fw[1]}) [{taken} steps {note}]".strip()

        return f"{prefix}() [no frontier]"

    def _enter_name_on_keyboard(self, name: str, max_len: int = 7) -> None:
        """Deterministically type a name on LeafGreen's naming screen and confirm."""
        upper_rows = ["ABCDEF .", "GHIJKL ,", "MNOPQRS", "TUVWXYZ"]
        lower_rows = ["abcdef .", "ghijkl ,", "mnopqrs", "tuvwxyz"]

        def find_char(ch: str):
            for r, row in enumerate(upper_rows):
                c = row.find(ch)
                if c != -1:
                    return "UPPER", r, c
            for r, row in enumerate(lower_rows):
                c = row.find(ch)
                if c != -1:
                    return "LOWER", r, c
            return None

        # Wait for CB2_NamingScreen fade-in before clearing any pre-filled text
        self.client.wait_until_idle(1.2)
        for _ in range(max_len):
            self.client.press_button("B", hold_frames=6, release_frames=10)
        self.client.wait_until_idle(0.6)

        cur_page = "UPPER"
        cur_r, cur_c = 0, 0

        for ch in name[:max_len]:
            loc = find_char(ch)
            if not loc:
                continue
            page, tr, tc = loc
            if page != cur_page:
                presses = 1 if (cur_page == "UPPER" and page == "LOWER") else 2
                for _ in range(presses):
                    self.client.press_button("SELECT", hold_frames=8, release_frames=32)
                    self.client.wait_until_idle(0.5)
                cur_page = page

            while cur_r < tr:
                self.client.press_button("DOWN", hold_frames=6, release_frames=10)
                cur_r += 1
            while cur_r > tr:
                self.client.press_button("UP", hold_frames=6, release_frames=10)
                cur_r -= 1
            while cur_c < tc:
                self.client.press_button("RIGHT", hold_frames=6, release_frames=10)
                cur_c += 1
            while cur_c > tc:
                self.client.press_button("LEFT", hold_frames=6, release_frames=10)
                cur_c -= 1

            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(0.25)

        # Jump to OK (START) and confirm (A), then verify naming screen closed
        self.client.wait_until_idle(0.5)
        self.client.press_button("START", hold_frames=8, release_frames=16)
        self.client.wait_until_idle(0.5)
        self.client.press_button("A", hold_frames=8, release_frames=16)
        self.client.wait_until_idle(4.0)
        chk = self.reader.read_state()
        if getattr(chk, "naming_screen_type", "NONE") != "NONE":
            self.client.press_button("START", hold_frames=8, release_frames=16)
            self.client.wait_until_idle(0.5)
            self.client.press_button("A", hold_frames=8, release_frames=16)
            self.client.wait_until_idle(4.0)
