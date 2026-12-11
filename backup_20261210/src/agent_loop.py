"""Background AI agent loop connecting mGBA RAM state, WorldMemory, A* pathfinder, and dual Ollama models."""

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
from .leafgreen_ram import GameState, LeafGreenRAMReader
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
        self._blocked_edges: Dict[Tuple[int, int], set] = {}
        self._edge_weights: Dict[Tuple[int, int], Dict[Tuple[Tuple[int, int], Tuple[int, int]], float]] = {}
        self._last_action_sig: Optional[Tuple[Any, ...]] = None
        self._repeat_action_count: int = 0
        self._last_emergency_step: int = -100
        self._switched_for_exp_in_battle: bool = False
        self._disabled_moves: set = set()
        self._pc_rock_caught: bool = False
        self._pc_swap_weedle: bool = False
        self._last_enemy_species: str = ""
        self._last_mart_stock_step: int = -200
        self._last_overworld_swap_step: int = -200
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
                if not state.in_battle:
                    self._switch_disabled = False
                trans_msg = self.memory.observe(state, self.reader, self.step_count, self._last_move_dir)
                if trans_msg:
                    self._recent_events.append(trans_msg)
                    self.memory.save()
                blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
                targets = self.memory.find_frontiers_and_targets(
                    state, self.reader, self.step_count, self.plan.objective,
                    blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
                )
                targets["map_routes"] = self.memory.find_map_routes(state.map_name, max_depth=5, edge_penalties=self.journal.map_edge_penalties())
                self._emit_hud_state(state, targets)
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
                state.field_locked,
                state.map_group,
                state.map_num,
                state.x,
                state.y,
                state.dialogue[:36],
                battle_sig,
            )
            if sig == self._last_sig or oscillating:
                self.stuck_count += 1
            else:
                self.stuck_count = 0
                self._last_sig = sig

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
                self._switched_for_exp_in_battle = False
                self._disabled_moves.clear()
                if self._last_enemy_species in ("geodude", "onix", "rhyhorn"):
                    _now_balls = sum(v for k, v in state.bag_items.items() if "ball" in k.lower()) if isinstance(state.bag_items, dict) else 0
                    if getattr(self, "_last_ball_count", 0) > _now_balls:
                        self._pc_rock_caught = True
                        self._pc_swap_weedle = True
                self._last_enemy_species = ""
                self._switch_disabled = False
                self._switch_fail_count = 0
            if len(self._recent_events) > 20:
                self._recent_events = self._recent_events[-20:]

            if map_changed:
                self.plan.checklist = []
                self.plan.tactical_advice = ""
            if map_changed or battle_ended or party_changed:
                self._repeat_action_count = 0
                self._last_action_sig = None

            self._last_in_game = state.in_game
            self._last_map_key = map_key
            self._last_party_sig = party_sig
            self._last_key_items = key_sig
            self._last_pokedex = state.has_pokedex
            self._last_badge_count = len(state.badges)
            self._last_in_battle = state.in_battle

            prev_map_name = self._prev_state.map_name if self._prev_state is not None else ""
            local_ascii = self._local_map_ascii(state)
            snapshot = write_snapshot(state, targets=targets, step=self.step_count, local_ascii=local_ascii)
            if state.in_game and not self.journal.seen_maps:
                self.journal.seed_from_state(state, seed_plan=self.plan, step=self.step_count)
                self._save_journal()
            tx_tags = self.journal.record_transition(self._prev_state, state, self.step_count)
            if tx_tags:
                self._save_journal()
            self._prev_state = state

            map_mem_llm = self.memory.llm_summary(targets)
            if local_ascii:
                map_mem_llm["local_map_13x13"] = local_ascii
                map_mem_llm["local_map_legend"] = "P=you .=floor #=wall W=warp/door N=npc; rows are y, columns are x"

            # Capture screenshot in Title/Intro, when field_locked with a choice/prompt, on demand, or when stuck
            dialogue_low = state.dialogue.lower()
            has_prompt_question = "?" in state.dialogue or "nickname" in dialogue_low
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
                    self.log_entry.emit(
                        "PLAN",
                        f"[EMERGENCY {self.brain.emergency_model}] [{self.plan.milestone_id}] {self.plan.objective}",
                        f"{eres_em.tokens_per_sec} tok/s ({eres_em.latency_ms} ms){tok_tag} | Strategy: {self.plan.tactical_advice}",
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
                    self.log_entry.emit(
                        "PLAN",
                        f"[{self.brain.planner_model}]{vis_tag} [{self.plan.milestone_id}] {self.plan.objective}",
                        f"{pres.tokens_per_sec} tok/s ({pres.latency_ms} ms){tok_tag} | Strategy: {self.plan.tactical_advice}",
                    )

            # Automatic stuck-breaker in overworld: if stuck >= 6 and free to walk, force autonomous frontier explore!
            if state.in_game and not state.in_battle and not state.field_locked and self.stuck_count >= 6:
                auto_action = {"tool": "explore", "direction": "ANY", "reason": "Auto-break oscillation via frontier exploration"}
                summary = self._execute_tool(state, auto_action, targets)
                self.step_count += 1
                self.stuck_count = 0
                self._recent_actions.append(summary)
                self.memory.save()
                self.log_entry.emit("ACT", f"[AUTO-EXPLORE] #{self.step_count} {summary}", "Broke local loop using WorldMemory frontier")
                continue

            # Automatic stuck-breaker in locked menus/dialogue loops: pressing A can loop forever
            # in shops/PCs/menus (e.g. "You don't have enough money"), so press B to back out.
            # Never press B during evolution text — that cancels evolution!
            if state.in_game and not state.in_battle and state.field_locked and self.stuck_count >= 3 and "evolv" not in dialogue_low:
                pressed_b = 0
                for _ in range(6):
                    self.client.press_button("B", hold_frames=6, release_frames=14)
                    self.client.wait_until_idle(1.5)
                    time.sleep(0.5)
                    pressed_b += 1
                    chk = self.reader.read_state()
                    if (chk.in_game and not chk.field_locked) or chk.in_battle:
                        break
                    if chk.in_game and "nickname" in chk.dialogue.lower():
                        break
                summary = f"auto_escape_b(x{pressed_b})"
                self.step_count += 1
                self.stuck_count = 0
                self._repeat_action_count = 0
                self._recent_actions.append(summary)
                self.memory.save()
                self.log_entry.emit("ACT", f"[AUTO-ESCAPE] #{self.step_count} {summary}", "Broke locked menu/dialogue loop with B")
                continue

            # Deterministic PC swap: replace Weedle with caught Rock-type when inside any PokemonCenter_1F
            if (
                state.in_game
                and not state.in_battle
                and not state.field_locked
                and "pokemoncenter_1f" in state.map_name.lower()
                and self._pc_swap_weedle
                and state.party
                and any(p.species.lower() == "weedle" for p in state.party)
            ):
                w_idx = next(i for i, p in enumerate(state.party) if p.species.lower() == "weedle")
                if (state.x, state.y) != (13, 4):
                    path = self.reader.find_path(state, 13, 4, max_steps=40, avoid_warps=True)
                    if path:
                        self._run_step_sequence(state, path, max_steps=16)
                cur = self.reader.read_state()
                if (cur.x, cur.y) == (13, 4):
                    self.client.press_button("UP", hold_frames=6, release_frames=10)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.2)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.0)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.0)
                    # DEPOSIT POKEMON (2nd option)
                    self.client.press_button("DOWN", hold_frames=5, release_frames=10)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.0)
                    for _ in range(w_idx):
                        self.client.press_button("DOWN", hold_frames=5, release_frames=10)
                    self.client.press_button("A", hold_frames=6, release_frames=14)
                    self.client.press_button("A", hold_frames=6, release_frames=14)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.2)
                    self.client.press_button("B", hold_frames=6, release_frames=14)
                    self.client.wait_until_idle(0.8)
                    # WITHDRAW POKEMON (1st option)
                    self.client.press_button("UP", hold_frames=5, release_frames=10)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.0)
                    self.client.press_button("A", hold_frames=6, release_frames=14)
                    self.client.press_button("A", hold_frames=6, release_frames=16)
                    self.client.wait_until_idle(1.2)
                    for _ in range(5):
                        self.client.press_button("B", hold_frames=5, release_frames=12)
                        self.client.wait_until_idle(0.4)
                    chk = self.reader.read_state()
                    if not any(p.species.lower() == "weedle" for p in chk.party):
                        self._pc_swap_weedle = False
                    self.step_count += 1
                    self.log_entry.emit("ACT", f"[PC-SWAP] #{self.step_count} Replaced Weedle with Box Rock-type", str([p.species for p in chk.party]))
                    continue

            # Deterministic low-PP guard: with no attacking PP left the executor loops on
            # "There's no PP left for this move!". Walk to the nearest Center instead.
            if state.in_game and state.party:
                if "PokemonCenter" in state.map_name:
                    self._heal_route_active = False
                elif not state.in_battle and not state.field_locked and not getattr(self, "_heal_route_active", False):
                    active = state.party[max(0, min(len(state.party) - 1, state.active_battle_slot - 1))]
                    atk_pp = sum(
                        p for m, p in zip(active.moves, active.pp)
                        if m != "-" and m.strip().lower() not in STATUS_MOVES
                    )
                    has_empty_atk = any(
                        p == 0 for m, p in zip(active.moves, active.pp)
                        if m != "-" and m.strip().lower() not in STATUS_MOVES
                    )
                    pc_warp = next(
                        (w for w in targets.get("warps", []) if "pokemoncenter_1f" in str(w.get("to", "")).lower()),
                        None,
                    )
                    if has_empty_atk and pc_warp is not None and "pokemoncenter" not in state.map_name.lower():
                        self._heal_route_active = True
                        pc_route = [
                            {"map": state.map_name, "x": int(pc_warp["x"]), "y": int(pc_warp["y"])},
                            {"map": str(pc_warp["to"]), "op": "tool", "tool": "heal_at_center"},
                        ]
                        try:
                            config.ROUTE_PATH.write_text(json.dumps(pc_route))
                        except OSError:
                            pass
                        self.log_entry.emit("GUARD", "Empty Attack PP", f"Routing to {pc_warp['to']} to restore PP")
                    elif atk_pp <= 3 and state.map_name == "MtMoon_1F":
                        self._heal_route_active = True
                        heal_route = [
                            {"map": "MtMoon_1F", "x": 18, "y": 37},
                            {"map": "Route4", "x": 12, "y": 5},
                            {"map": "Route4_PokemonCenter_1F", "op": "tool", "tool": "heal_at_center"},
                        ]
                        try:
                            config.ROUTE_PATH.write_text(json.dumps(heal_route))
                        except OSError:
                            pass
                        self.log_entry.emit("GUARD", "Low PP", "Walking to Route 4 Center to restore PP")
                    elif any(k in state.map_name.lower() for k in ("mtmoon", "cave", "tunnel", "forest", "tower", "silph", "hideout", "mansion", "road")):
                        has_potion = any(k in it.lower() for it in state.items_pocket for k in ("potion", "berry"))
                        dead_count = sum(1 for pm in state.party if pm.hp <= 0)
                        healthy_trainees = sum(1 for pm in state.party if pm.level < 20 and pm.hp_pct >= 60)
                        has_trainees = any(pm.level < 20 for pm in state.party)
                        if atk_pp <= 3 or (active.hp_pct < 25 and not has_potion) or (has_trainees and (dead_count >= 3 or healthy_trainees < 2)):
                            routes = self.memory.find_map_routes(state.map_name, max_depth=6)
                            pc_hop = next((hop for m, hop in routes.items() if "pokemoncenter_1f" in m.lower()), None)
                            if pc_hop:
                                if pc_hop.startswith("go_to_exit("):
                                    d = pc_hop.split("(", 1)[1].split(")", 1)[0]
                                    summary = self._execute_tool(state, {"tool": "go_to_exit", "direction": d}, targets)
                                    self.step_count += 1
                                    self._recent_actions.append(summary)
                                    self.log_entry.emit("GUARD", "Dungeon Low HP/PP", f"Routing toward Center via {pc_hop}")
                                    continue
                                if pc_hop.startswith("enter_warp("):
                                    coords = pc_hop.split("(", 1)[1].split("->", 1)[0].split(",")
                                    wx, wy = int(coords[0]), int(coords[1])
                                    dst_name = pc_hop.split("->", 1)[1].rstrip(")")
                                    reach_w = [w for w in targets.get("warps", []) if not w.get("just_exited_cooldown")]
                                    if reach_w and (wx, wy) not in {(int(w["x"]), int(w["y"])) for w in reach_w}:
                                        alt_w = next((w for w in reach_w if dst_name.lower() in str(w.get("to", "")).lower()), None)
                                        if alt_w is not None:
                                            wx, wy = int(alt_w["x"]), int(alt_w["y"])
                                    summary = self._execute_tool(state, {"tool": "enter_warp", "x": wx, "y": wy, "to": dst_name}, targets)
                                    self.step_count += 1
                                    self._recent_actions.append(summary)
                                    self.log_entry.emit("GUARD", "Dungeon Low HP/PP", f"Routing toward Center via {pc_hop}")
                                    continue

            # Deterministic Mart restock in towns when cash >= 000 and Potions or Balls are low
            if (
                state.in_game
                and not state.in_battle
                and not state.field_locked
                and state.money >= 1000
                and (self.step_count - self._last_mart_stock_step) >= 120
            ):
                bag_d = state.bag_items if isinstance(state.bag_items, dict) else {}
                n_potions = sum(v for k, v in bag_d.items() if "potion" in k.lower())
                n_balls = sum(v for k, v in bag_d.items() if "ball" in k.lower())
                if "_mart" in state.map_name.lower():
                    if n_potions < 3 and state.money >= 1200:
                        summary = self._execute_tool(state, {"tool": "buy_items", "item": "potion", "qty": 4}, targets)
                        self._last_mart_stock_step = self.step_count
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[MART-STOCK] #{self.step_count} {summary}", "Auto-stocked Potions")
                        continue
                    if n_balls < 5 and state.money >= 1000:
                        summary = self._execute_tool(state, {"tool": "buy_items", "item": "poke ball", "qty": 5}, targets)
                        self._last_mart_stock_step = self.step_count
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[MART-STOCK] #{self.step_count} {summary}", "Auto-stocked Poke Balls")
                        continue
                elif (n_potions < 3 and state.money >= 1500) or (n_balls < 5 and state.money >= 1500):
                    mart_w = next((w for w in targets.get("warps", []) if "_mart" in str(w.get("to", "")).lower() and not w.get("just_exited_cooldown")), None)
                    if mart_w is not None:
                        summary = self._execute_tool(state, {"tool": "enter_warp", "x": int(mart_w["x"]), "y": int(mart_w["y"]), "to": mart_w["to"]}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[MART-STOCK] #{self.step_count} {summary}", "Entering Poke Mart to restock supplies")
                        continue

            # Deterministic overworld party-order swap using RAM-verified sStartMenuCursorPos (0x020370f4):
            # put weakest healthy (<20) trainee in slot 1 so it switches to Resistor on turn 1 with 0 damage taken!
            if (
                state.in_game
                and not state.in_battle
                and not state.field_locked
                and not getattr(self, "_switch_disabled", False)
                and "_gym" not in state.map_name.lower()
                and state.party
                and len(state.party) > 1
                and any(pm.level >= 15 and pm.hp_pct >= 30 for pm in state.party)
                and (self.step_count - self._last_overworld_swap_step) >= 15
            ):
                trainees = [
                    (pm.level, slot_num)
                    for slot_num, pm in enumerate(state.party[1:], start=2)
                    if pm.hp > 0 and pm.level < 20 and pm.hp_pct >= 60
                ]
                min_lvl, min_slot = min(trainees) if trainees else (999, None)
                lead = state.party[0]
                need_swap = (lead.hp <= 0 or lead.level >= 20 or lead.hp_pct < 50 or min_lvl < lead.level)
                trainee_slot = min_slot if need_swap else None
                if trainee_slot is not None:
                    summary = self._swap_party_slot_to_front(state, trainee_slot)
                    self._last_overworld_swap_step = self.step_count
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[PARTY-SWAP] #{self.step_count} {summary}", "Moved Lv.10-19 trainee to slot 1 for EXP")
                    continue

            # Deterministic out-of-battle Poison / critical-HP item guard when healing items exist in bag
            if state.in_game and not state.in_battle and not state.field_locked and state.party and state.items_pocket:
                poisoned_slots = [i + 1 for i, p in enumerate(state.party) if p.hp > 0 and p.status != 0]
                has_status_cure = any(
                    k in it.lower() for it in state.items_pocket for k in ("antidote", "full heal", "pecha berry")
                )
                if poisoned_slots and has_status_cure:
                    summary = self._execute_tool(state, {"tool": "use_potion", "slot": poisoned_slots[0], "item": "antidote"}, targets)
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Auto-cured poisoned party Pokemon")
                    continue

            # Deterministic move-learning guard: never overwrite core moves with filler moves
            if state.in_game and state.field_locked and (
                "wants to learn" in dialogue_low
                or "stop learning" in dialogue_low
                or "give up" in dialogue_low
                or "delete a move" in dialogue_low
                or "already knows" in dialogue_low
            ):
                if "delete a move" in dialogue_low:
                    self.client.press_button("B", hold_frames=6, release_frames=12)
                else:
                    self.client.press_button("A", hold_frames=6, release_frames=14)
                self.client.wait_until_idle(1.5)
                self.step_count += 1
                self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} move_learn_guard", state.dialogue[:60])
                continue

            # Deterministic forced-switch guard ONLY when game asks for next Pokemon (avoid firing after switch-in!)
            if state.in_game and state.in_battle and state.party and (
                "use next" in dialogue_low or "no energy" in dialogue_low or "choose a pok" in dialogue_low
            ):
                healthy_slots = [i + 1 for i, p in enumerate(state.party) if p.hp > 0 and (i + 1) != state.active_battle_slot]
                if healthy_slots:
                    target_slot = healthy_slots[0]
                    summary = self._execute_tool(state, {"tool": "battle_switch", "slot": target_slot}, targets)
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Auto-switched to healthy party Pokemon")
                    continue

            # Deterministic wild catch + EXP-sharing switch guards
            if state.in_game and state.in_battle and state.battle_type == "WILD" and state.enemy and state.enemy.hp > 0:
                owned_species = {p.species.lower() for p in state.party}
                has_balls = any("ball" in b.lower() for b in state.bag_items)
                _sp_low = state.enemy.species.lower()
                self._last_enemy_species = _sp_low
                if isinstance(state.bag_items, dict):
                    self._last_ball_count = sum(v for k, v in state.bag_items.items() if "ball" in k.lower())
                if "transferred to" in dialogue_low or "someone's pc" in dialogue_low:
                    self._pc_rock_caught = True
                    self._pc_swap_weedle = True
                _want_rock_pc = (not self._pc_rock_caught) and (_sp_low in ("geodude", "onix", "rhyhorn")) and ("weedle" in owned_species)
                if (len(state.party) < 6 or _want_rock_pc) and has_balls and _sp_low not in owned_species and state.enemy.hp_pct <= 55:
                    summary = self._execute_tool(state, {"tool": "battle_catch"}, targets)
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", f"Auto-catching new species {state.enemy.species}")
                    continue
                if (not state.field_locked or ("what will " in dialogue_low and " do?" in dialogue_low)) and not self._switched_for_exp_in_battle and len(state.party) > 1 and state.party[max(0, min(len(state.party) - 1, state.active_battle_slot - 1))].level >= 20:
                    active_idx = max(0, min(len(state.party) - 1, state.active_battle_slot - 1))
                    active_p = state.party[active_idx]
                    train_slots = sorted(
                        [
                            i + 1 for i, p in enumerate(state.party)
                            if (i + 1) != state.active_battle_slot
                            and p.hp_pct >= 60
                            and (p.hp >= 22 or p.level + 4 >= state.enemy.level)
                            and p.level + 2 <= active_p.level
                            and p.level <= state.enemy.level + 3
                        ],
                        key=lambda s: state.party[s - 1].level,
                    )
                    if train_slots:
                        self._switched_for_exp_in_battle = True
                        summary = self._execute_tool(state, {"tool": "battle_switch", "slot": train_slots[0]}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Auto-switched lower-level teammate for EXP")
                        continue

            # Forced-switch guard: a fainted lead makes the game wait on "Choose a POKeMON".
            # The model answers that with press(A), which picks the fainted mon again and
            # restarts the prompt. Switch to a healthy slot ourselves.
            _menu_text = str(getattr(state, "dialogue", "") or "").lower()
            _in_menu = any(k in _menu_text for k in ("choose", "do what", "no energy"))
            if state.in_game and state.in_battle and _in_menu and getattr(state, "enemy", None) is None:
                # No enemy means the battle is over and the reader is holding a stale
                # battle flag. Back out of the start-menu party screen instead of
                # reordering the party with SWITCH.
                summary = self._execute_tool(
                    state, {"tool": "press", "button": "B", "times": 2}, targets
                )
                self.step_count += 1
                self._recent_actions.append(summary)
                self.log_entry.emit(
                    "GUARD", f"#{self.step_count} exit menu",
                    "Stale battle flag with a party menu open — backing out",
                )
                continue
            if (
                state.in_game
                and state.in_battle
                and state.field_locked
                and _in_menu
                and getattr(state, "enemy", None) is not None
            ):
                healthy = [
                    (getattr(p, "level", 0), i + 1) for i, p in enumerate(state.party)
                    if p.hp > 0 and (i + 1) != state.active_battle_slot
                ]
                if healthy:
                    # Send out the strongest healthy Pokemon, not the first one listed;
                    # in Pewter that is the difference between a wall and a wipe.
                    healthy.sort(reverse=True)
                    summary = self._execute_tool(
                        state, {"tool": "battle_switch", "slot": healthy[0][1]}, targets
                    )
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit(
                        "ACT", f"[GUARD] #{self.step_count} {summary}",
                        "Forced switch to a healthy Pokemon",
                    )
                    continue

            # The RAM dialogue string is frequently empty in this build, so dialogue-gated
            # guards never fired and the battle sat on A/text forever. Detect the forced
            # switch by behaviour: lead is fainted and the last three steps only pressed A.
            if (
                state.in_game
                and state.in_battle
                and state.party
                and 1 <= state.active_battle_slot <= len(state.party)
            ):
                _lead = state.party[state.active_battle_slot - 1]
                _recent = self._recent_actions[-3:]
                _a_spam = len(_recent) == 3 and all(
                    ("advance_battle_text" in a) or a.startswith("press(A") for a in _recent
                )
                if _lead.hp <= 0 and _a_spam:
                    _healthy = sorted(
                        (
                            (getattr(p, "level", 0), i + 1)
                            for i, p in enumerate(state.party)
                            if p.hp > 0 and (i + 1) != state.active_battle_slot
                        ),
                        reverse=True,
                    )
                    if _healthy:
                        summary = self._execute_tool(
                            state, {"tool": "battle_switch", "slot": _healthy[0][1]}, targets
                        )
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit(
                            "ACT", f"[GUARD] #{self.step_count} {summary}",
                            "Lead is fainted and A-to-text was spinning — forced a switch",
                        )
                        continue
            _dlow_menu = str(getattr(state, "dialogue", "") or "").lower()
            if state.in_battle and "disabled" in _dlow_menu and state.party and 1 <= state.active_battle_slot <= len(state.party):
                for _dm in state.party[state.active_battle_slot - 1].moves:
                    if _dm != "-" and _dm.strip().lower() in _dlow_menu:
                        self._disabled_moves.add(_dm.strip().lower())
            _battle_menu_ready = ("what will " in _dlow_menu and " do?" in _dlow_menu)
            # Deterministic battle text clearing (stops the instant HandleInputChooseAction opens!)
            if state.in_game and state.in_battle and state.field_locked and not _battle_menu_ready:
                _dlow = _dlow_menu
                _lead_alive = bool(state.party and 1 <= state.active_battle_slot <= len(state.party) and state.party[state.active_battle_slot - 1].hp > 0)
                # Trainer SHIFT prompt ('about to use X. Will player change POKeMON?') or accidental Party Menu while lead is alive -> press B!
                if _lead_alive and (
                    any(k in _dlow for k in ("about to use", "change pok", "already in bat"))
                    or (any(k in _dlow for k in ("choose a pok", "do what")))
                    or (len(self._recent_actions) >= 2 and all(a.startswith("advance_battle_text") for a in self._recent_actions[-2:]))
                ):
                    for _ in range(3):
                        self.client.press_button("B", hold_frames=5, release_frames=10)
                        self.client.wait_until_idle(0.4)
                        chk_b = self.reader.read_state()
                        if not chk_b.in_battle or not chk_b.field_locked:
                            break
                    summary = "cancel_shift_menu(B)"
                    self.step_count += 1
                    self.stuck_count = 0
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[BATTLE-TEXT] #{self.step_count} {summary}", "Declined shift / backed out of party menu")
                    continue
                _prompt = any(
                    k in _dlow
                    for k in ("nickname", "learn", "delete a move", "use next", "no energy", "choose a pok", "do what")
                )
                if not _prompt:
                    taps = 0
                    chk = state
                    for _ in range(6):
                        _cur_low = str(getattr(chk, "dialogue", "") or "").lower()
                        btn_t = "B" if (_lead_alive and any(k in _cur_low for k in ("about to use", "change pok", "already in bat"))) else "A"
                        self.client.press_button(btn_t, hold_frames=5, release_frames=10)
                        self.client.wait_until_idle(0.35)
                        taps += 1
                        chk = self.reader.read_state()
                        _clow = str(getattr(chk, "dialogue", "") or "").lower()
                        if (
                            not chk.in_battle
                            or not chk.field_locked
                            or ("what will " in _clow and " do?" in _clow)
                            or any(k in _clow for k in ("nickname", "learn", "delete a move", "use next", "no energy", "choose a pok", "do what"))
                        ):
                            break
                    summary = f"advance_battle_text(x{taps})"
                    self.step_count += 1
                    self.stuck_count = 0
                    self._recent_actions.append(summary)
                    self.state_updated.emit(chk)
                    self.log_entry.emit("ACT", f"[BATTLE-TEXT] #{self.step_count} {summary}", "Cleared battle text without LLM")
                    continue

            # Battle stuck-breaker: back out of submenus at stuck >= 3 so Resistor attacks; only flee wild at stuck >= 6
            if state.in_game and state.in_battle and self.stuck_count >= 3:
                for _ in range(5):
                    self.client.press_button("B", hold_frames=5, release_frames=10)
                    self.client.wait_until_idle(0.45)
                self.client.wait_until_idle(0.8)
                if state.battle_type == "WILD" and self.stuck_count >= 6:
                    summary = self._flee_wild()
                    self.step_count += 1
                    self.stuck_count = 0
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[BATTLE-STUCK] #{self.step_count} {summary}", "Broke persistent battle loop by fleeing wild battle")
                    continue

            # Deterministic fast Gen 3 ROM-backed battle AI when battle menu is open
            if state.in_game and state.in_battle and (not state.field_locked or _battle_menu_ready) and state.party:
                _eff_slot = state.active_battle_slot
                if _battle_menu_ready:
                    for _i, _pm in enumerate(state.party):
                        _nm = (_pm.nickname or _pm.species or "").strip().lower()
                        if _nm and f"what will {_nm} do?" in _dlow_menu:
                            _eff_slot = _i + 1
                            break
                _aidx = max(0, min(len(state.party) - 1, _eff_slot - 1))
                _ap = state.party[_aidx]
                _owned = {p.species.lower() for p in state.party}
                _has_balls = any("ball" in b.lower() for b in state.bag_items)
                _enemy_id = getattr(state.enemy, "species_id", 0) if state.enemy else 0
                _enemy_lvl = getattr(state.enemy, "level", 1) if state.enemy else 1
                _enemy_hp_pct = getattr(state.enemy, "hp_pct", 100) if state.enemy else 100
                _enemy_sp = state.enemy.species.lower() if state.enemy else ""
                _want_rock_pc_bf = (not self._pc_rock_caught) and (_enemy_sp in ("geodude", "onix", "rhyhorn")) and ("weedle" in _owned)
                _want_catch = (
                    state.battle_type == "WILD"
                    and state.enemy is not None
                    and (len(state.party) < 6 or _want_rock_pc_bf)
                    and _has_balls
                    and _enemy_sp not in _owned
                )
                _eff_pp = [0 if m.strip().lower() in self._disabled_moves else p for m, p in zip(_ap.moves, _ap.pp)]
                _best_slot, _best_score = self.battle_engine.best_move_slot(
                    _ap.species_id, _ap.level, _ap.moves, _eff_pp,
                    _enemy_id, _enemy_lvl, _enemy_hp_pct, want_catch=_want_catch,
                )
                _sw_slot, _sw_score = self.battle_engine.best_switch_slot(
                    state.party, _eff_slot, _enemy_id, _enemy_lvl, _enemy_hp_pct
                )
                _max_lvl = max((p.level for p in state.party), default=_ap.level)
                _needs_exp = any(p.level < 20 for p in state.party) or any(p.hp_pct >= 50 and (_max_lvl - p.level) >= 2 for p in state.party)
                _obj_low = str(getattr(self.plan, "objective", "") or "").lower()
                _grind_mode = any(k in _obj_low for k in ("train", "level", "grind", "exp"))
                _last_act_b = self._recent_actions[-1] if self._recent_actions else ""
                _fled_last = _last_act_b.startswith("battle_run")
                if _ap.hp > 0:
                    # Switch to counter teammate if active has 0 damaging moves OR (in Trainer battles) bench counter deals >=2.4x more
                    if not getattr(self, "_switch_disabled", False) and _sw_slot is not None and (
                        _best_slot is None
                        or (state.battle_type == "TRAINER" and _sw_score >= max(6.0, _best_score * 2.4))
                        or (state.battle_type == "WILD" and _ap.level < 15 and (_ap.level < _enemy_lvl + 2 or _ap.hp_pct < 60) and state.party[_sw_slot - 1].level >= _enemy_lvl)
                    ):
                        summary = self._execute_tool(state, {"tool": "battle_switch", "slot": _sw_slot}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", f"Switched to optimal counter vs {_enemy_sp or 'enemy'} (score={_sw_score:.1f})")
                        continue
                    if state.battle_type == "WILD" and _ap.hp_pct < 20:
                        if _sw_slot is not None and not getattr(self, "_switch_disabled", False):
                            summary = self._execute_tool(state, {"tool": "battle_switch", "slot": _sw_slot}, targets)
                        elif _needs_exp and _best_slot is not None:
                            summary = self._execute_tool(state, {"tool": "battle_move", "slot": _best_slot}, targets)
                        elif not _fled_last or _best_slot is None:
                            summary = self._execute_tool(state, {"tool": "battle_run"}, targets)
                        else:
                            summary = self._execute_tool(state, {"tool": "battle_move", "slot": _best_slot}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", "Low HP in wild battle — switched or attacked for EXP")
                        continue
                    if _ap.hp_pct >= 20 or state.battle_type == "TRAINER":
                        if state.battle_type == "WILD" and not _fled_last and not _needs_exp and (
                            _best_slot is None
                            or (not _want_catch and not _grind_mode and _ap.level >= _enemy_lvl + 4)
                        ):
                            summary = self._execute_tool(state, {"tool": "battle_run"}, targets)
                            self.step_count += 1
                            self._recent_actions.append(summary)
                            self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", "Auto-fled routine wild battle")
                            continue
                        if _best_slot is not None:
                            summary = self._execute_tool(state, {"tool": "battle_move", "slot": _best_slot}, targets)
                            self.step_count += 1
                            self._recent_actions.append(summary)
                            self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", f"Gen 3 optimal move vs {_enemy_sp or 'enemy'}: {_ap.moves[_best_slot - 1]} (score={_best_score:.1f})")
                            continue
                        # No damaging move or 0 PP: switch to any healthy teammate or use any PP/Struggle
                        _any_healthy = sorted(
                            ((getattr(p, "level", 0), i + 1) for i, p in enumerate(state.party) if p.hp > 0 and (i + 1) != _eff_slot),
                            reverse=True,
                        )
                        if _any_healthy and not getattr(self, "_switch_disabled", False):
                            summary = self._execute_tool(state, {"tool": "battle_switch", "slot": _any_healthy[0][1]}, targets)
                            self.step_count += 1
                            self._recent_actions.append(summary)
                            self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", "No damaging move left — switched to healthy teammate")
                            continue
                        _usable_slot = next((i + 1 for i, (m, pp) in enumerate(zip(_ap.moves, _ap.pp)) if m != "-" and pp > 0), 1)
                        summary = self._execute_tool(state, {"tool": "battle_move", "slot": _usable_slot}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", "Fallback move / Struggle without LLM")
                        continue
                else:
                    _any_healthy = sorted(
                        ((getattr(p, "level", 0), i + 1) for i, p in enumerate(state.party) if p.hp > 0 and (i + 1) != _eff_slot),
                        reverse=True,
                    )
                    if _any_healthy:
                        summary = self._execute_tool(state, {"tool": "battle_switch", "slot": _any_healthy[0][1]}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[BATTLE-FAST] #{self.step_count} {summary}", "Active mon fainted — switched immediately without LLM")
                        continue

            # Deterministic battle catch-all: never fall through to LLM during an active battle
            if state.in_game and state.in_battle and state.naming_screen_type == "NONE":
                _btn_fallback = "B" if ("nickname" in _dlow_menu or self.stuck_count >= 2) else "A"
                summary = self._execute_tool(state, {"tool": "press", "button": _btn_fallback, "times": 1}, targets)
                self.step_count += 1
                self._recent_actions.append(summary)
                self.log_entry.emit("ACT", f"[BATTLE-FALLBACK] #{self.step_count} {summary}", "Handled battle prompt deterministically without LLM")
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

            # Scripted route override (state/route.json) takes priority over the model
            action = self._next_route_action(state)
            if action is not None:
                self._active_role = "ROUTE"
                self._emit_status(mgba_ok=True)
            else:
                # Run Fast Executor (4B)
                self._active_role = f"EXECUTOR ({self.brain.executor_model})"
                self._emit_status(mgba_ok=True)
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

            # Track repeated identical/failed actions across steps (even if AUTO-EXPLORE moves us)
            action_key = summary.split("[")[0].strip()
            action_sig = (state.map_group, state.map_num, action_key)
            is_fail_msg = any(k in summary.lower() for k in ("blocked", "unreachable", "no frontier"))
            if state.in_battle and self.stuck_count == 0 and action_key.startswith("battle_move("):
                # Repeating an attack that is actively changing battle HP/PP is normal progress, not a loop
                self._last_action_sig = action_sig
                self._repeat_action_count = 1
            elif not state.in_battle and self.stuck_count == 0 and action_key.startswith("move(") and not is_fail_msg:
                # Step-by-step walking that actually changes (x, y) is normal progress, not a loop
                self._last_action_sig = action_sig
                self._repeat_action_count = 1
            elif action_sig == self._last_action_sig:
                self._repeat_action_count += 1
            else:
                self._last_action_sig = action_sig
                self._repeat_action_count = 1
            if (self._repeat_action_count >= 2 and is_fail_msg) or self._repeat_action_count >= 3:
                self._force_vision_requested = True
                self._force_replan_requested = True
                if state.in_game and not state.in_battle and not state.field_locked:
                    alt_dir = ("RIGHT", "LEFT", "UP", "DOWN")[self._repeat_action_count % 4]
                    forbid = self.memory.get_forbidden_warps(state, self.step_count, self.plan.objective)
                    is_dungeon = any(
                        k in state.map_name.lower()
                        for k in ("mtmoon", "cave", "tunnel", "forest", "tower", "silph", "hideout", "mansion", "road", "gym")
                    )
                    if state.is_indoors and not is_dungeon and not targets.get("frontiers") and targets.get("warps"):
                        outdoor_w = [
                            w for w in targets["warps"]
                            if not w.get("just_exited_cooldown") and "_2f" not in str(w["to"]).lower()
                        ]
                        if outdoor_w:
                            w0 = outdoor_w[0]
                            mix_summary = self._execute_tool(state, {"tool": "enter_warp", "x": w0["x"], "y": w0["y"], "to": w0["to"]}, targets)
                        else:
                            mix_summary = self._execute_explore(state, alt_dir, targets, forbid, prefix=f"repeat_mix({alt_dir})")
                    else:
                        mix_summary = self._execute_explore(state, alt_dir, targets, forbid, prefix=f"repeat_mix({alt_dir})")
                    summary = f"{summary} -> {mix_summary}"
                    self.log_entry.emit(
                        "ACT",
                        f"[MIX-UP] #{self.step_count} {mix_summary}",
                        f"Repeated/blocked '{action_key}' {self._repeat_action_count}x; auto-rerouted",
                    )

            self._recent_actions.append(summary)
            if len(self._recent_actions) > 16:
                self._recent_actions = self._recent_actions[-16:]

            if summary.startswith("reject(") or "BLOCKED" in summary or "[unreachable" in summary or "dummy/failed warp" in summary:
                self.journal.record_failure(summary[:100], state.map_name, self.step_count)
                self._save_journal()
            elif getattr(self, "_repeat_action_count", 0) >= 2 and "action_key" in locals() and action_key:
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
            time.sleep(config.EXECUTOR_INTERVAL_SEC)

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

    # --- Interruptible Step-by-Step Navigation Runner ---
    def _run_step_sequence(self, start_state: GameState, dirs: List[str], max_steps: int = 14) -> Tuple[int, GameState, str]:
        """Execute movement one tile at a time, updating WorldMemory and stopping on battle/cutscene/map-change."""
        cur = start_state
        taken = 0
        stop_note = ""
        for d in dirs[:max_steps]:
            dx, dy = DIR_DELTA.get(d, (0, 0))
            if (dx or dy) and self.memory.is_bounce_locked(cur.map_group, cur.map_num, cur.x + dx, cur.y + dy, self.step_count):
                stop_note = "[cooldown-blocked]"
                break
            self._last_move_dir = d
            self.client.press_button(d, hold_frames=14, release_frames=4, run=True)
            self.client.wait_until_idle(1.2)
            nxt = self.reader.read_state()
            trans = self.memory.observe(nxt, self.reader, self.step_count, d)
            if trans:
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
                    edges = self._blocked_edges.setdefault(mkey, set())
                    if len(edges) < 128:
                        edges.add(edge)
                stop_note = "[blocked]"
                cur = nxt
                break
            cur = nxt
        return taken, cur, stop_note

    # --- High-Level & Low-Level Tool Execution ---
    def _flee_wild(self) -> str:
        """Flee a wild battle. Last resort only: no attacker and no healthy helper."""
        self.client.wait_until_idle(0.6)
        for _ in range(2):
            self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(1.5)
        for _ in range(3):
            cur = self.reader.read_state()
            if not cur.in_battle:
                return "battle_run()"
            if "what will " in str(getattr(cur, "dialogue", "") or "").lower():
                break
            self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(1.5)
        # Clamp to FIGHT (top-left), then move to RUN (bottom-right)
        self.client.press_button("UP", hold_frames=5, release_frames=8)
        self.client.press_button("LEFT", hold_frames=5, release_frames=8)
        self.client.press_button("RIGHT", hold_frames=5, release_frames=8)
        self.client.press_button("DOWN", hold_frames=5, release_frames=8)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(3.0)
        post = self.reader.read_state()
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
        npcs = {(int(n["x"]), int(n["y"])) for n in getattr(state, "nearby_npcs", []) or []}
        rows: List[str] = []
        for y in range(state.y - radius, state.y + radius + 1):
            row = ""
            for x in range(state.x - radius, state.x + radius + 1):
                if (x, y) == (state.x, state.y):
                    row += "P"
                elif (x, y) in warps:
                    row += "W"
                elif (x, y) in npcs:
                    row += "N"
                elif not self._tile_walkable(state, x, y):
                    row += "#"
                else:
                    row += "."
            rows.append(row)
        return "\n".join(rows)

    def _validate_action(self, state: GameState, tool: str, action: Dict[str, Any]) -> Optional[str]:
        """Reject map-impossible tool calls before any key is pressed.

        A small executor happily targets tiles from other maps or calls enter_warp on
        plain floor; each rejection costs one step, which is far cheaper than the
        ten-step loops those calls used to start.
        """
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
                if "pokemoncenter" in dest and state.party and all(p.hp == p.max_hp and p.status == 0 for p in state.party) and not any(pp == 0 for pm in state.party for m, pp in zip(pm.moves, pm.pp) if m != "-" and m.strip().lower() not in STATUS_MOVES):
                    return f"reject(enter_warp({tx},{ty}): party already 100% healthy, do not enter Pokemon Center)"
                if "_mart" in dest and state.money < 100 and not any("parcel" in k.lower() for k in state.key_items):
                    return f"reject(enter_warp({tx},{ty}): only ${state.money}, cannot afford Mart items)"
        if tool == "walk_to":
            # Door and stair tiles read as solid in the collision grid but are enterable,
            # so a warp target is always allowed even when the tile itself is a wall.
            if (tx, ty) not in warp_tiles and not self._tile_walkable(state, tx, ty):
                return f"reject(walk_to({tx},{ty}): wall tile in {state.map_name})"
            if abs(tx - state.x) + abs(ty - state.y) > 140:
                return f"reject(walk_to({tx},{ty}): too far from ({state.x},{state.y}))"
        return None

    def _execute_tool(self, state: GameState, action: Dict[str, Any], targets: Dict[str, Any]) -> str:
        tool = str(action.get("tool", "press")).lower()
        forbid_warps = self.memory.get_forbidden_warps(state, self.step_count, self.plan.objective)
        gate = self._validate_action(state, tool, action)
        if gate:
            return gate

        if state.field_locked and not state.in_battle and tool in (
            "go_to_exit", "enter_warp", "interact_at", "explore", "walk_to", "move"
        ):
            if getattr(self, "stuck_count", 0) >= 3:
                return self._execute_tool(state, {"tool": "press", "button": "B", "times": 3}, targets)
            return self._execute_tool(state, {"tool": "advance_dialogue", "times": 1}, targets)

        if state.in_battle and tool in ("go_to_exit", "enter_warp", "interact_at", "interact", "explore", "walk_to", "move"):
            tool = "battle_move"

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
            conn = next((c for c in state.connections if c["dir"] == direction and c.get("target")), None)
            if conn is None and state.connections:
                conn = next((c for c in state.connections if c.get("target")), None)
            if conn is None or not conn.get("target"):
                # Indoors in small buildings (not caves/dungeons with frontiers) -> route to exit warp!
                is_dungeon = any(
                    k in state.map_name.lower()
                    for k in ("mtmoon", "cave", "tunnel", "forest", "tower", "silph", "hideout", "mansion", "road", "gym")
                )
                if state.is_indoors and not (is_dungeon and targets.get("frontiers")) and targets.get("warps"):
                    non_cd = [w for w in targets["warps"] if not w.get("just_exited_cooldown")]
                    if "2f" not in self.plan.objective.lower():
                        non_2f = [w for w in non_cd if "_2f" not in str(w["to"]).lower()]
                        if non_2f:
                            non_cd = non_2f
                    if non_cd:
                        w0 = non_cd[0]
                        return self._execute_tool(state, {"tool": "enter_warp", "x": w0["x"], "y": w0["y"], "to": w0["to"]}, targets)
                return self._execute_explore(state, direction, targets, forbid_warps, prefix=f"no_{direction}_exit->explore")
            tx, ty = int(conn["target"][0]), int(conn["target"][1])
            reachable_dirs = {e["dir"] for e in targets.get("exits", [])}
            if targets.get("exits") is not None and conn["dir"] not in reachable_dirs and not state.is_indoors:
                # Border exit exists in ROM metadata but is unreachable from current side (e.g. Route2 split by Viridian Forest)
                unvisited_w = [w for w in targets.get("warps", []) if not w.get("just_exited_cooldown")]
                if unvisited_w:
                    w0 = unvisited_w[0]
                    return self._execute_tool(state, {"tool": "enter_warp", "x": w0["x"], "y": w0["y"], "to": w0["to"]}, targets)
                return self._execute_explore(state, direction, targets, forbid_warps, prefix=f"exit_{conn['dir']}_unreachable->explore")
            blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
            path = self.reader.find_path(
                state, tx, ty, max_steps=240, avoid_warps=True,
                forbidden_tiles=forbid_warps, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
            )
            # Prevent immediate border ping-pong (e.g. PewterCity <-> Route2 y=0) without hijacking into random warps
            _recent_b = getattr(self, "_recent_border_from", None)
            if _recent_b and _recent_b[0] == conn["to"] and (self.step_count - _recent_b[1]) < 4:
                # Walkable fallback without recursing into _execute_explore
                for d_try in ("DOWN", "LEFT", "RIGHT", "UP"):
                    if d_try != {"NORTH": "UP", "SOUTH": "DOWN", "WEST": "LEFT", "EAST": "RIGHT"}.get(conn["dir"]):
                        dx, dy = {"UP": (0, -1), "DOWN": (0, 1), "LEFT": (-1, 0), "RIGHT": (1, 0)}[d_try]
                        if self._tile_walkable(state, state.x + dx, state.y + dy):
                            self.client.press_button(d_try, hold_frames=6, release_frames=10)
                            self.client.wait_until_idle(0.4)
                            return f"border_cooldown->move({d_try})"
                return f"reject(go_to_exit({conn['dir']}->{conn['to']}): border cooldown active)"
            # Append final border-crossing step!
            if (state.x, state.y) == (tx, ty) or path:
                cross_dir = {"NORTH": "UP", "SOUTH": "DOWN", "WEST": "LEFT", "EAST": "RIGHT"}.get(conn["dir"], "UP")
                path = list(path) + [cross_dir, cross_dir]
                taken, post, note = self._run_step_sequence(state, path, max_steps=16)
                if (post.map_group, post.map_num) != (state.map_group, state.map_num):
                    self._recent_border_from = (state.map_name, self.step_count)
                    for _ in range(3):
                        self.client.press_button(cross_dir, hold_frames=6, release_frames=10)
                        self.client.wait_until_idle(0.35)
                return f"go_to_exit({conn['dir']}->{conn['to']}) [{taken} steps {note}]".strip()
            return self._execute_explore(state, direction, targets, forbid_warps, prefix=f"exit_blocked->explore")

        if tool == "enter_warp":
            to_sub = str(action.get("to", "")).strip().lower()
            wx = action.get("x")
            wy = action.get("y")
            chosen = None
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
                        chosen = coord_match[0] if coord_match else matches[0]
                    else:
                        chosen = matches[0]
            if chosen is None and wx is not None and wy is not None:
                tx, ty = int(wx), int(wy)
                if not self.memory.is_bounce_locked(state.map_group, state.map_num, tx, ty, self.step_count):
                    chosen = {"x": tx, "y": ty, "to": to_sub or "warp"}
                else:
                    return f"enter_warp({tx},{ty}) [BLOCKED: door bounce cooldown — do not re-enter just-exited building!]"
            if chosen is None and targets.get("warps"):
                non_cd = [w for w in targets["warps"] if not w.get("just_exited_cooldown")]
                if non_cd:
                    chosen = non_cd[0]
            if chosen is None:
                return "enter_warp() [no available warp]"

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
                return f"enter_warp({tx},{ty}) [unreachable from current position]"
            mkey = (state.map_group, state.map_num)
            blocked_edges = self._blocked_edges.get(mkey, set())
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
                        taken, post, note = self._run_step_sequence(state, apath, max_steps=16)
                        if post.map_group != state.map_group or post.map_num != state.map_num or post.field_locked or post.in_battle:
                            return f"enter_warp({tx},{ty}->{chosen['to']}) [{taken} steps {note}]".strip()
                        state = post
                if (state.x, state.y) == (ax, ay):
                    self._last_move_dir = learned_dir
                    self.client.press_button(learned_dir, hold_frames=14, release_frames=6, run=True)
                    self.client.wait_until_idle(1.5)
                    post = self.reader.read_state()
                    trans = self.memory.observe(post, self.reader, self.step_count, learned_dir)
                    if trans:
                        self._recent_events.append(trans)
                        self.memory.save()
                        self.state_updated.emit(post)
                        return f"enter_warp({tx},{ty}) [entered via {learned_dir} -> {post.map_name}]"
                    if (post.x, post.y) == (state.x, state.y):
                        self._blocked_edges.setdefault(mkey, set()).add(((state.x, state.y), (tx, ty)))
                        blocked_edges = self._blocked_edges[mkey]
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
                    taken_approach, post, approach_note = self._run_step_sequence(state, path, max_steps=16)
                    if post.map_group != state.map_group or post.map_num != state.map_num or post.field_locked or post.in_battle:
                        return f"enter_warp({tx},{ty}->{chosen['to']}) [{taken_approach} steps {approach_note}]".strip()
                    state = post
                    blocked_edges = self._blocked_edges.get(mkey, set())

            # Standing ON or right beside warp: trigger warp cleanly without wandering off the doormat!
            if (state.x, state.y) == (tx, ty):
                step_candidates: List[str] = []
                # Bottom-edge doormats (e.g. house/lab exits) always exit DOWN
                if state.map_h > 0 and ty >= state.map_h - 2:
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
                    self.client.press_button(sdir, hold_frames=14, release_frames=6, run=True)
                    self.client.wait_until_idle(1.5)
                    post = self.reader.read_state()
                    trans = self.memory.observe(post, self.reader, self.step_count, sdir)
                    if trans:
                        self._recent_events.append(trans)
                        self.memory.save()
                        self.state_updated.emit(post)
                        return f"enter_warp({tx},{ty}) [entered via {sdir} -> {post.map_name}]"
                    # If that step moved us OFF the doormat without warping, step back onto (tx, ty) before stopping
                    if (post.x, post.y) != (tx, ty):
                        break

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
                    self.client.press_button(sdir, hold_frames=14, release_frames=6, run=True)
                    self.client.wait_until_idle(1.5)
                    post = self.reader.read_state()
                    trans = self.memory.observe(post, self.reader, self.step_count, sdir)
                    if trans:
                        self._recent_events.append(trans)
                        self.memory.save()
                        self.state_updated.emit(post)
                        return f"enter_warp({tx},{ty}) [entered via {sdir} -> {post.map_name}]"
                    if (post.x, post.y) == (state.x, state.y):
                        self._blocked_edges.setdefault(mkey, set()).add(edge)
                        blocked_edges = self._blocked_edges[mkey]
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
            return f"enter_warp({tx},{ty}) [unreachable from current position]"

        if tool == "interact_at":
            tx = int(action.get("x", state.x))
            ty = int(action.get("y", state.y))
            # Starter safety guard: in Oak's Lab with empty party, redirect accidental (8,4)/(10,4) ball clicks to (9,4) Squirtle!
            if state.map_name == "PalletTown_ProfessorOaksLab" and len(state.party) == 0 and (tx, ty) in ((8, 4), (10, 4)):
                tx, ty = 9, 4

            blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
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
            if (tx, ty) in warp_coords:
                return self._execute_tool(state, {"tool": "enter_warp", "x": tx, "y": ty}, targets)
            blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
            forbidden = set(forbid_warps)
            if action.get("avoid_warp_tiles"):
                # Route mode: every warp tile is a trap except the destination, so A*
                # never steps on a ladder that drops us back a floor.
                forbidden |= {c for c in warp_coords if c != (tx, ty)}
            path = self.reader.find_path(
                state, tx, ty, max_steps=(400 if action.get("avoid_warp_tiles") else 120), avoid_warps=True,
                forbidden_tiles=forbidden, blocked_edges=blocked_edges, edge_weights=self._edge_weights.get((state.map_group, state.map_num)),
            )
            if not path:
                return self._execute_explore(state, "ANY", targets, forbid_warps, prefix=f"walk_to({tx},{ty})_blocked->explore")
            taken, _, note = self._run_step_sequence(state, path, max_steps=30)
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
            # Ensure selected slot actually exists and has PP > 0 for active_battle_slot!
            if state.party:
                active_idx = max(0, min(len(state.party) - 1, state.active_battle_slot - 1))
                lead = state.party[active_idx]
                usable = [i + 1 for i, (m, p) in enumerate(zip(lead.moves, lead.pp)) if m != "-" and p > 0]
                damaging = [s for s in usable if lead.moves[s - 1].strip().lower() not in STATUS_MOVES]
                if slot > len(lead.moves) or lead.moves[slot - 1] == "-" or lead.pp[slot - 1] <= 0 \
                        or (lead.moves[slot - 1].strip().lower() in STATUS_MOVES and damaging):
                    if damaging:
                        slot = damaging[0]
                    elif usable:
                        slot = usable[0]
                if not damaging and state.battle_type != "TRAINER":
                    # The active mon has no attacking move at all (Magikarp knows only
                    # Splash). Switch in a healthy attacker so the battle is won and the
                    # EXP actually sticks, instead of fleeing and wasting the encounter.
                    helpers = [
                        i + 1 for i, p in enumerate(state.party)
                        if (i + 1) != state.active_battle_slot and p.hp > 0
                        and any(m != "-" and pp > 0 and m.strip().lower() not in STATUS_MOVES
                                for m, pp in zip(p.moves, p.pp))
                    ]
                    if helpers and not getattr(self, "_switch_disabled", False):
                        return self._execute_tool(state, {"tool": "battle_switch", "slot": helpers[0]}, targets)
                    return self._flee_wild()
            _bm_dlow = str(getattr(state, "dialogue", "") or "").lower()
            if state.field_locked and not ("what will " in _bm_dlow and " do?" in _bm_dlow):
                # Battle text or a prompt owns the screen. Tapping A advances it; the
                # move-menu sequence below would land in the wrong menu and stall.
                self.client.press_button("A", hold_frames=6, release_frames=14)
                self.client.wait_until_idle(1.0)
                return "advance_battle_text()"
            # Press order: requested slot first, then the other slots. The game answers
            # "There's no PP left for this move!" when party PP data is stale, and that
            # message stalls the turn forever, so retry another slot right away.
            order = [slot] + [s for s in (1, 2, 3, 4) if s != slot]
            used_slot = slot
            for attempt, try_slot in enumerate(order[:3]):
                used_slot = try_slot
                self.client.wait_until_idle(1.2)
                # Back out of any open submenu (Summary/Party/Bag/Fight) to main battle menu
                for _ in range(4):
                    self.client.press_button("B", hold_frames=6, release_frames=12)
                    self.client.wait_until_idle(0.45)
                self.client.wait_until_idle(0.8)
                # Clamp main 2x2 battle menu to top-left (FIGHT) before pressing A
                self.client.press_button("UP", hold_frames=5, release_frames=10)
                self.client.press_button("LEFT", hold_frames=5, release_frames=10)
                self.client.press_button("A", hold_frames=6, release_frames=16)
                self.client.wait_until_idle(3.5)
                # Move grid: 1=top-left 2=top-right 3=bottom-left 4=bottom-right.
                # Cursor position persists between turns, so clamp to slot 1 first.
                self.client.press_button("LEFT", hold_frames=5, release_frames=10)
                self.client.press_button("UP", hold_frames=5, release_frames=10)
                if try_slot in (2, 4):
                    self.client.press_button("RIGHT", hold_frames=5, release_frames=10)
                if try_slot in (3, 4):
                    self.client.press_button("DOWN", hold_frames=5, release_frames=10)
                self.client.press_button("A", hold_frames=6, release_frames=14)
                self.client.wait_until_idle(4.0)
                post = self.reader.read_state()
                if "no pp" in str(getattr(post, "dialogue", "") or "").lower():
                    self.client.press_button("B", hold_frames=5, release_frames=10)
                    self.client.wait_until_idle(0.6)
                    continue
                break
            self.client.wait_until_idle(3.0)
            return f"battle_move(slot {used_slot})"

        if tool == "battle_catch":
            if state.battle_type == "TRAINER":
                return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            owned_species = {p.species.lower() for p in state.party}
            if state.enemy and state.enemy.species.lower() in owned_species:
                return self._execute_tool(state, {"tool": "battle_run"}, targets)
            has_ball = any("ball" in b.lower() for b in state.bag_items)
            if not has_ball:
                return self._execute_tool(state, {"tool": "battle_run"}, targets)
            # Battle action menu: top-right = BAG (press UP twice so cursor never stays on RUN!)
            self.client.press_button("UP", hold_frames=6, release_frames=8)
            self.client.press_button("UP", hold_frames=6, release_frames=8)
            self.client.press_button("RIGHT", hold_frames=6, release_frames=8)
            self.client.press_button("A", hold_frames=6, release_frames=28)
            # Switch to POKE BALLS pocket (2 rights from leftmost ITEMS pocket)
            for _ in range(3):
                self.client.press_button("LEFT", hold_frames=5, release_frames=9)
            for _ in range(2):
                self.client.press_button("RIGHT", hold_frames=5, release_frames=9)
            # Select first ball + USE
            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.press_button("A", hold_frames=6, release_frames=16)
            self.client.wait_until_idle(6.0)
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

            # Viridian/standard early-game Mart menu: 0=Poke Ball, 1=Potion, 2=Antidote, 3=Paralyz Heal
            item_offsets = {"pokeball": 0, "poke ball": 0, "potion": 1, "antidote": 2, "paralyz": 3}
            item_prices = {0: 200, 1: 300, 2: 100, 3: 200}
            offset = next((v for k, v in item_offsets.items() if k in want), 1)
            unit_price = item_prices.get(offset, 200)
            if state.money < unit_price:
                return f"reject(buy_items({want}): need ${unit_price}, have ${state.money})"
            qty = max(1, min(qty, state.money // unit_price))

            self.client.press_button(face_dir, hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=16)  # Welcome!
            self.client.press_button("A", hold_frames=7, release_frames=18)  # BUY
            for _ in range(offset):
                self.client.press_button("DOWN", hold_frames=5, release_frames=9)
            self.client.press_button("A", hold_frames=7, release_frames=14)  # Select item
            for _ in range(qty - 1):
                self.client.press_button("UP", hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=14)  # Confirm qty
            self.client.press_button("A", hold_frames=7, release_frames=18)  # Confirm YES
            for _ in range(4):
                self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(1.5)
            self.state_updated.emit(self.reader.read_state())
            return f"buy_items({want} x{qty})"

        if tool == "use_potion":
            want_item = str(action.get("item", "")).strip().lower()
            status_keys = ("antidote", "full heal", "pecha berry")
            heal_keys = ("max potion", "hyper potion", "super potion", "potion", "fresh water", "soda pop", "lemonade", "moomoo milk", "sitrus berry", "oran berry")
            use_status = bool(want_item and any(sk in want_item for sk in status_keys)) or any(
                p.hp > 0 and p.status != 0 for p in state.party
            ) and not any(0 < p.hp < p.max_hp * 0.5 for p in state.party)
            search_keys = status_keys if use_status else heal_keys
            item_idx = None
            item_name = ""
            for i, iname in enumerate(state.items_pocket):
                low = iname.lower()
                if any(hk in low for hk in search_keys):
                    item_idx = i
                    item_name = iname
                    break
            if item_idx is None and use_status:
                for i, iname in enumerate(state.items_pocket):
                    low = iname.lower()
                    if any(hk in low for hk in heal_keys):
                        item_idx = i
                        item_name = iname
                        use_status = False
                        break
            if item_idx is None:
                if state.in_battle:
                    return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
                return "use_potion() [NO healing items in bag — go to Pokemon Center]"

            slot = max(1, min(max(1, len(state.party)), int(action.get("slot", 1))))
            if state.party:
                if use_status and state.party[slot - 1].status == 0:
                    needy = [i + 1 for i, p in enumerate(state.party) if p.hp > 0 and p.status != 0]
                    if needy:
                        slot = needy[0]
                elif not use_status and (state.party[slot - 1].hp <= 0 or state.party[slot - 1].hp >= state.party[slot - 1].max_hp):
                    needy = [i + 1 for i, p in enumerate(state.party) if 0 < p.hp < p.max_hp]
                    if needy:
                        slot = needy[0]

            if state.in_battle:
                self.client.press_button("UP", hold_frames=6, release_frames=8)
                self.client.press_button("UP", hold_frames=6, release_frames=8)
                self.client.press_button("RIGHT", hold_frames=6, release_frames=8)
                self.client.press_button("A", hold_frames=6, release_frames=28)
            else:
                # Overworld START -> BAG (index 2 if Pokedex obtained, else index 1)
                bag_row = 2 if state.has_pokedex else 1
                self.client.press_button("START", hold_frames=7, release_frames=16)
                for _ in range(4):
                    self.client.press_button("UP", hold_frames=5, release_frames=8)
                for _ in range(bag_row):
                    self.client.press_button("DOWN", hold_frames=5, release_frames=8)
                self.client.press_button("A", hold_frames=6, release_frames=28)

            # Switch to leftmost ITEMS pocket (pocket 0) and select item_idx
            for _ in range(3):
                self.client.press_button("LEFT", hold_frames=5, release_frames=9)
            for _ in range(item_idx):
                self.client.press_button("DOWN", hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=6, release_frames=12)
            self.client.press_button("A", hold_frames=6, release_frames=20)
            for _ in range(slot - 1):
                self.client.press_button("DOWN", hold_frames=5, release_frames=9)
            self.client.press_button("A", hold_frames=6, release_frames=24)
            if not state.in_battle:
                for _ in range(4):
                    self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.wait_until_idle(5.0)
            return f"use_potion({item_name} -> slot {slot})"

        if tool == "battle_switch":
            self._disabled_moves.clear()
            slot = max(1, min(6, int(action.get("slot", 2))))
            if slot == state.active_battle_slot and state.party and state.party[slot - 1].hp > 0:
                return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            if state.party and (slot > len(state.party) or state.party[slot - 1].hp <= 0):
                healthy = [i + 1 for i, p in enumerate(state.party) if p.hp > 0 and (i + 1) != state.active_battle_slot]
                if healthy:
                    slot = healthy[0]
                else:
                    return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            _sw_text = str(getattr(state, "dialogue", "") or "").lower()
            if state.field_locked and not ("what will " in _sw_text and " do?" in _sw_text):
                text = _sw_text
                if "do what" in text:
                    # Action submenu (SEND OUT / SUMMARY / CANCEL) is already open on a
                    # row. Close it so the following keys move between Pokemon, not
                    # between menu entries.
                    self.client.press_button("B", hold_frames=5, release_frames=12)
                    self.client.wait_until_idle(0.8)
                elif "choose" in text or "select" in text or "no energy" in text:
                    pass  # list already open, cursor on the first row
                else:
                    # "Use next POKeMON?": confirm to open the list.
                    self.client.press_button("A", hold_frames=6, release_frames=14)
                    self.client.wait_until_idle(1.2)
                # Gen 3 (LeafGreen) party menu includes ALL slots: slot 1 on left, slots 2-6 on right.
                for _ in range(6):
                    self.client.press_button("UP", hold_frames=5, release_frames=10)
                self.client.press_button("LEFT", hold_frames=5, release_frames=10)
                if slot >= 2:
                    self.client.press_button("RIGHT", hold_frames=5, release_frames=12)
                    for _ in range(slot - 2):
                        self.client.press_button("DOWN", hold_frames=5, release_frames=12)
                        self.client.wait_until_idle(0.45)
                self.client.press_button("A", hold_frames=6, release_frames=18)
                self.client.wait_until_idle(1.0)
                mid = self.reader.read_state()
                if "do what" in str(getattr(mid, "dialogue", "") or "").lower():
                    # Submenu opened on the chosen row; first entry is SEND OUT.
                    self.client.press_button("A", hold_frames=6, release_frames=18)
                    self.client.wait_until_idle(2.5)
                elif mid.field_locked and mid.field_locked == state.field_locked:
                    self.client.press_button("A", hold_frames=6, release_frames=18)
                    self.client.wait_until_idle(2.0)
                post = self.reader.read_state()
                self.log_entry.emit(
                    "SWITCH", f"switch -> slot {slot}",
                    f"active now slot {getattr(post, 'active_battle_slot', '?')} (in_battle={post.in_battle})",
                )
                return f"battle_switch(slot {slot})"
            else:
                # Open POKEMON menu (bottom-left of battle action menu) from any submenu
                self.client.press_button("B", hold_frames=5, release_frames=7)
                self.client.press_button("UP", hold_frames=5, release_frames=7)
                self.client.press_button("LEFT", hold_frames=5, release_frames=7)
                self.client.press_button("DOWN", hold_frames=5, release_frames=7)
                self.client.press_button("A", hold_frames=6, release_frames=18)
                self.client.wait_until_idle(3.0)
                time.sleep(0.8)
            # Gen 3 (LeafGreen) party menu: slot 1 on left, slots 2-6 on right.
            self.client.wait_until_idle(0.6)
            for _ in range(6):
                self.client.press_button("UP", hold_frames=5, release_frames=10)
            self.client.press_button("LEFT", hold_frames=5, release_frames=10)
            self.client.wait_until_idle(0.3)
            if slot >= 2:
                self.client.press_button("RIGHT", hold_frames=5, release_frames=12)
                self.client.wait_until_idle(0.3)
                for _ in range(slot - 2):
                    self.client.press_button("DOWN", hold_frames=5, release_frames=12)
                    self.client.wait_until_idle(0.35)
            self.client.press_button("A", hold_frames=7, release_frames=18)
            self.client.wait_until_idle(1.2)
            self.client.press_button("A", hold_frames=7, release_frames=18)
            self.client.wait_until_idle(1.2)
            mid_sw = self.reader.read_state()
            if "do what" in str(getattr(mid_sw, "dialogue", "") or "").lower():
                self.client.press_button("A", hold_frames=7, release_frames=18)
            self.client.wait_until_idle(4.0)
            post = self.reader.read_state()
            for _ in range(15):
                if not post.in_battle or post.active_battle_slot == slot:
                    break
                time.sleep(0.2)
                post = self.reader.read_state()
            self.log_entry.emit(
                "SWITCH",
                f"switch -> slot {slot}",
                f"active now slot {getattr(post, 'active_battle_slot', '?')} (in_battle={post.in_battle})",
            )
            if post.in_battle and post.active_battle_slot == slot:
                self._switch_fail_count = 0
            else:
                self._switch_fail_count = getattr(self, "_switch_fail_count", 0) + 1
            if getattr(self, "_switch_fail_count", 0) >= 2:
                self._switch_fail_count = 0
                self._switch_disabled = True
                cur_ap = state.party[max(0, min(len(state.party) - 1, state.active_battle_slot - 1))] if state.party else None
                has_dmg = bool(cur_ap) and any(
                    m != "-" and pp > 0 and m.strip().lower() not in STATUS_MOVES
                    for m, pp in zip(cur_ap.moves, cur_ap.pp)
                )
                if state.battle_type == "WILD" and not has_dmg:
                    self.log_entry.emit("GUARD", "Switch failed twice", "No damaging moves — fleeing wild battle")
                    return self._flee_wild()
                self.log_entry.emit("GUARD", "Switch failed twice", "Attacking instead of switching")
                return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            return f"battle_switch(slot {slot})"

        if tool == "battle_run":
            # Trainer battles refuse RUN. In wild battles, attack whenever the active mon
            # still has a damaging move: fleeing wins no EXP and the goal is grinding.
            lead = state.party[max(0, min(len(state.party) - 1, state.active_battle_slot - 1))] if state.party else None
            can_fight = bool(lead) and any(
                m != "-" and p > 0 and m.strip().lower() not in STATUS_MOVES
                for m, p in zip(lead.moves, lead.pp)
            )
            if state.battle_type == "TRAINER" or (can_fight and getattr(lead, "hp_pct", 100) >= 25):
                return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            helpers = [
                i + 1 for i, p in enumerate(state.party)
                if (i + 1) != state.active_battle_slot and p.hp > 0
                and any(m != "-" and pp > 0 and m.strip().lower() not in STATUS_MOVES
                        for m, pp in zip(p.moves, p.pp))
            ]
            if helpers and not getattr(self, "_switch_disabled", False):
                return self._execute_tool(state, {"tool": "battle_switch", "slot": helpers[0]}, targets)
            return self._flee_wild()

        self.client.press_button("A", hold_frames=6, release_frames=10)
        self.client.wait_until_idle(2.0)
        return f"fallback_A({tool})"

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
        time.sleep(0.8)
        for _ in range(6):
            self.client.press_button("UP", hold_frames=5, release_frames=8)
        self.client.press_button("LEFT", hold_frames=5, release_frames=8)
        self.client.press_button("RIGHT", hold_frames=5, release_frames=10)
        for _ in range(slot - 2):
            self.client.press_button("DOWN", hold_frames=5, release_frames=10)
        self.client.wait_until_idle(3.0)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(1.5)
        time.sleep(0.15)
        self.client.press_button("DOWN", hold_frames=5, release_frames=10)
        self.client.wait_until_idle(1.0)
        self.client.press_button("A", hold_frames=6, release_frames=14)
        self.client.wait_until_idle(1.5)
        for _ in range(6):
            self.client.press_button("UP", hold_frames=5, release_frames=8)
        self.client.press_button("LEFT", hold_frames=5, release_frames=8)
        self.client.wait_until_idle(2.5)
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
        blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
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
                blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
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

        # 5. Unvisited non-cooldown warps
        unvisited_w = [w for w in targets.get("warps", []) if w["visits"] == 0 and not w.get("just_exited_cooldown")]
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
