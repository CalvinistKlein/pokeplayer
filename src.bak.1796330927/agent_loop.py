"""Background AI agent loop connecting mGBA RAM state, WorldMemory, A* pathfinder, and dual Ollama models."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QThread, pyqtSignal

from . import config
from .gen3_charset import LeafGreenRomTables
from .leafgreen_ram import GameState, LeafGreenRAMReader
from .mgba_client import MGBAClient
from .ollama_brain import LLMResult, OllamaBrain, PlanState
from .world_memory import WorldMemory

DIR_DELTA = {
    "UP": (0, -1),
    "DOWN": (0, 1),
    "LEFT": (-1, 0),
    "RIGHT": (1, 0),
}

ELECTRICAL_COMPONENT_NAMES = [
    "Resistor", "Capacitor", "Inductor", "Diode", "Triode",
    "Mosfet", "Relay", "Fuse", "Coil", "Varistor",
    "Zener", "Solenoid", "Shunt", "Ferrite", "Buzzer",
    "Choke", "Crystal", "Jumper", "OpAmp", "Thyristor",
]
STAR_WARS_ALIEN_NAMES = ELECTRICAL_COMPONENT_NAMES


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

        self.plan = self._load_plan_state()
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
        self._recent_events: List[str] = []
        self._recent_positions: List[Tuple[int, int, int, int]] = []
        self._warp_attempts: Dict[Tuple[int, int, int, int], int] = {}
        self._blocked_edges: Dict[Tuple[int, int], set] = {}
        self._last_action_sig: Optional[Tuple[Any, ...]] = None
        self._repeat_action_count: int = 0
        self._last_emergency_step: int = -100
        self._switched_for_exp_in_battle: bool = False
        self._trigger_cooldowns: Dict[Tuple[str, int, int], int] = {}
        self._plan_mtime: float = 0.0
        self._runtime_cfg_mtime: float = 0.0
        self._player_name: str = "Hugo"
        self._rival_name: str = "Clank"
        self._names_confirmed: bool = False

        self._ollama_ok = False
        self._ollama_models: List[str] = []
        self._ollama_msg = "Checking..."
        self._last_health_check = 0.0
        self._last_autosave_ts = time.monotonic()
        self._starter_choice: Tuple[int, int, str] = random.choice([
            (8, 4, "Bulbasaur"),
            (9, 4, "Squirtle"),
            (10, 4, "Charmander"),
        ])
        self._active_role = "IDLE"
        self._last_tps = 0.0
        self._last_latency_ms = 0

    def _load_plan_state(self) -> PlanState:
        if config.PLAN_STATE_PATH.exists():
            try:
                self._plan_mtime = config.PLAN_STATE_PATH.stat().st_mtime
                return PlanState.from_dict(json.loads(config.PLAN_STATE_PATH.read_text(encoding="utf-8")))
            except Exception:
                pass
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

    def _append_run_log(self, entry: Dict[str, Any]) -> None:
        try:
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
                trans_msg = self.memory.observe(state, self.reader, self.step_count, self._last_move_dir)
                if trans_msg:
                    self._recent_events.append(trans_msg)
                    self.memory.save()
                targets = self.memory.find_frontiers_and_targets(
                    state, self.reader, self.step_count, self.plan.objective
                )
                if state.in_game:
                    state.map_memory_hud = self.memory.hud_summary(targets)
                self.state_updated.emit(state)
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

            sig = (
                state.in_game,
                state.in_battle,
                state.field_locked,
                state.map_group,
                state.map_num,
                state.x,
                state.y,
                state.dialogue[:36],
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
            party_changed = self.step_count > 0 and party_sig != self._last_party_sig
            key_changed = self.step_count > 0 and key_sig != self._last_key_items
            dex_changed = self.step_count > 0 and state.has_pokedex != self._last_pokedex
            badge_changed = len(state.badges) != self._last_badge_count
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
            if len(self._recent_events) > 20:
                self._recent_events = self._recent_events[-20:]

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

            map_mem_llm = self.memory.llm_summary(targets)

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

            # Event-driven Strategist / Planner (12B)
            need_plan = (
                not state.field_locked
                and (
                    self._force_replan_requested
                    or self.step_count == 0
                    or in_game_changed
                    or map_changed
                    or party_changed
                    or key_changed
                    or dex_changed
                    or badge_changed
                    or battle_ended
                    or (self.step_count % config.PLANNER_EVERY_N_STEPS == 0)
                    or (self.stuck_count == config.STUCK_THRESHOLD_STEPS)
                )
            )
            loop_warning = ""
            if self._repeat_action_count >= 2 and self._last_action_sig is not None:
                loop_warning = (
                    f"Action '{self._last_action_sig[2]}' repeated {self._repeat_action_count}x on {state.map_name} "
                    f"without progress. Do NOT repeat it; choose a different tool, direction, or explore()."
                )
            elif self.stuck_count >= 2:
                last_act = self._recent_actions[-1] if self._recent_actions else "unknown"
                loop_warning = (
                    f"Stuck for {self.stuck_count} steps (last: {last_act}). "
                    f"Do NOT repeat the same failed action; try an alternate path or explore()."
                )

            need_emergency = (
                state.in_game
                and not state.field_locked
                and (
                    self.stuck_count >= config.EMERGENCY_STUCK_STEPS
                    or self._repeat_action_count >= config.EMERGENCY_STUCK_STEPS
                )
                and (self.step_count - self._last_emergency_step >= 6)
            )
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
                )
                self._record_telemetry(eres_em)
                if eres_em.error:
                    self.log_entry.emit("ERR", f"Emergency ({self.brain.emergency_model}) Error", eres_em.error)
                else:
                    self.plan = e_plan
                    self._repeat_action_count = 0
                    self._save_plan_state()
                    self.plan_updated.emit(self.plan)
                    self.log_entry.emit(
                        "PLAN",
                        f"[EMERGENCY {self.brain.emergency_model}] [{self.plan.milestone_id}] {self.plan.objective}",
                        f"{eres_em.tokens_per_sec} tok/s ({eres_em.latency_ms} ms) | Strategy: {self.plan.tactical_advice}",
                    )
                need_plan = False

            if need_plan and state.in_game:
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
                )
                self._record_telemetry(pres)
                if pres.error:
                    self.log_entry.emit("ERR", f"Planner ({self.brain.planner_model}) Error", pres.error)
                else:
                    self.plan = new_plan
                    self._save_plan_state()
                    self.plan_updated.emit(self.plan)
                    vis_tag = " [VIS]" if pres.used_vision else ""
                    self.log_entry.emit(
                        "PLAN",
                        f"[{self.brain.planner_model}]{vis_tag} [{self.plan.milestone_id}] {self.plan.objective}",
                        f"{pres.tokens_per_sec} tok/s ({pres.latency_ms} ms) | Strategy: {self.plan.tactical_advice}",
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

            # Deterministic forced-switch guard ONLY when game asks for next Pokemon (avoid firing after switch-in!)
            if state.in_game and state.in_battle and state.party and (
                "use next" in dialogue_low or "no energy" in dialogue_low or "choose a pok" in dialogue_low
            ):
                healthy_slots = [i + 1 for i, p in enumerate(state.party) if p.hp > 0]
                if healthy_slots:
                    target_slot = healthy_slots[0]
                    summary = self._execute_tool(state, {"tool": "battle_switch", "slot": target_slot}, targets)
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Auto-switched to healthy party Pokemon")
                    continue

            # Deterministic wild catch + EXP-sharing switch guards
            if state.in_game and state.in_battle and state.battle_type == "WILD" and not state.field_locked and state.enemy and state.enemy.hp > 0:
                owned_species = {p.species.lower() for p in state.party}
                has_balls = any("ball" in b.lower() for b in state.bag_items)
                if len(state.party) < 6 and has_balls and state.enemy.species.lower() not in owned_species and (state.enemy.level <= 5 or state.enemy.hp_pct <= 65):
                    summary = self._execute_tool(state, {"tool": "battle_catch"}, targets)
                    self.step_count += 1
                    self._recent_actions.append(summary)
                    self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", f"Auto-catching new species {state.enemy.species}")
                    continue
                if not self._switched_for_exp_in_battle and len(state.party) > 1:
                    active_idx = max(0, min(len(state.party) - 1, state.active_battle_slot - 1))
                    active_p = state.party[active_idx]
                    train_slots = [
                        i + 1 for i, p in enumerate(state.party)
                        if (i + 1) != state.active_battle_slot
                        and p.hp_pct >= 70
                        and p.level + 3 <= active_p.level
                        and p.level <= state.enemy.level + 3
                    ]
                    if train_slots:
                        self._switched_for_exp_in_battle = True
                        summary = self._execute_tool(state, {"tool": "battle_switch", "slot": train_slots[0]}, targets)
                        self.step_count += 1
                        self._recent_actions.append(summary)
                        self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Auto-switched lower-level teammate for EXP")
                        continue

            # Deterministic Naming Screen handler using RAM sNamingScreen->destBuffer (100% immune to LLM name mixups!)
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

            # White-out / all-fainted battle-end dialogue fast advance
            if state.in_game and state.in_battle and state.party and all(p.hp == 0 for p in state.party):
                self.client.press_button("A", hold_frames=4, release_frames=8)
                self.client.wait_until_idle(0.5)
                self.stuck_count = 0
                self.step_count += 1
                summary = "press(A x1)"
                self._recent_actions.append(summary)
                self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Advancing white-out dialogue")
                continue

            # Deterministic fast dialogue/cutscene skip when field_locked is True in overworld
            if (
                not state.in_battle
                and state.field_locked
                and state.naming_screen_type == "NONE"
                and (
                    state.in_game
                    or state.map_name in ("PalletTown", "PalletTown_ProfessorOaksLab")
                )
            ):
                presses = 0
                cur_s = state
                for _ in range(12):
                    if self._stop_flag:
                        break
                    self.client.press_button("A", hold_frames=3, release_frames=6)
                    self.client.wait_until_idle(0.35)
                    presses += 1
                    cur_s = self.reader.read_state()
                    if not cur_s.field_locked or cur_s.in_battle or cur_s.naming_screen_type != "NONE":
                        break
                self.stuck_count = 0
                self.step_count += 1
                summary = f"press(A x{presses})"
                self._recent_actions.append(summary)
                self.log_entry.emit("ACT", f"[GUARD] #{self.step_count} {summary}", "Skipped open dialogue")
                continue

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
            if action_sig == self._last_action_sig:
                self._repeat_action_count += 1
            else:
                self._last_action_sig = action_sig
                self._repeat_action_count = 1

            if self._repeat_action_count >= 3:
                self._force_vision_requested = True
                self._force_replan_requested = True
                if state.in_game and not state.in_battle and not state.field_locked:
                    alt_dir = ("RIGHT", "LEFT", "UP", "DOWN")[self._repeat_action_count % 4]
                    mix_summary = self._execute_explore(
                        state, alt_dir, targets,
                        self.memory.get_forbidden_warps(state, self.step_count, self.plan.objective),
                        prefix=f"repeat_mix({alt_dir})",
                    )
                    summary = f"{summary} -> {mix_summary}"
                    self.log_entry.emit(
                        "ACT",
                        f"[MIX-UP] #{self.step_count} {mix_summary}",
                        f"Repeated '{action_key}' {self._repeat_action_count}x; mixed course & queued vision/replan",
                    )

            self._recent_actions.append(summary)
            if len(self._recent_actions) > 16:
                self._recent_actions = self._recent_actions[-16:]

            vis_tag = " [VIS]" if eres.used_vision else ""
            reason = str(action.get("reason", ""))
            self.log_entry.emit(
                "ACT",
                f"[{self.brain.executor_model}] #{self.step_count} {summary}{vis_tag}",
                f"{eres.tokens_per_sec} tok/s ({eres.latency_ms} ms) | {reason}",
            )
            self._append_run_log({
                "ts": time.time(),
                "step": self.step_count,
                "map": state.map_name,
                "pos": [state.x, state.y],
                "explored_pct": targets.get("explored_pct", 0),
                "action": action,
                "summary": summary,
                "tps": eres.tokens_per_sec,
                "ms": eres.latency_ms,
                "vision": eres.used_vision,
            })

            now_save_ts = time.monotonic()
            timed_autosave = (now_save_ts - self._last_autosave_ts) >= config.AUTOSAVE_INTERVAL_SEC
            if state.in_game and (
                party_changed
                or key_changed
                or dex_changed
                or badge_changed
                or timed_autosave
            ):
                why = "progress" if (party_changed or key_changed or dex_changed or badge_changed) else "5m autosave"
                self._save_checkpoint(f"Autosave ({why})")

            self._active_role = "IDLE"
            self._emit_status(mgba_ok=True)
            time.sleep(config.EXECUTOR_INTERVAL_SEC)

    def _save_checkpoint(self, reason: str) -> None:
        try:
            ok = self.client.save_state(str(config.AUTOSAVE_PATH))
            self._save_plan_state()
            self.memory.save()
            self._last_autosave_ts = time.monotonic()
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
                self.state_updated.emit(nxt)
                taken += 1
                stop_note = f"-> {nxt.map_name}"
                cur = nxt
                break
            self.state_updated.emit(nxt)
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
                    edges = self._blocked_edges.setdefault(mkey, set())
                    if len(edges) < 128:
                        edges.add(((cur.x, cur.y), (cur.x + dx, cur.y + dy)))
                stop_note = "[blocked]"
                cur = nxt
                break
            cur = nxt
        return taken, cur, stop_note

    # --- High-Level & Low-Level Tool Execution ---
    def _execute_tool(self, state: GameState, action: Dict[str, Any], targets: Dict[str, Any]) -> str:
        tool = str(action.get("tool", "press")).lower()
        forbid_warps = self.memory.get_forbidden_warps(state, self.step_count, self.plan.objective)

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
                avail = [n for n in STAR_WARS_ALIEN_NAMES if n.lower() not in used_nicks]
                name = (avail[0] if avail else "Nautolan")[:9]
            else:
                name = raw_name[:9]
            self._enter_name_on_keyboard(name, max_len=10)
            return f"enter_name({name!r}) [Star Wars alien]"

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
            btn = str(action.get("button", "A")).upper()
            times = max(1, min(5, int(action.get("times", 1))))
            for _ in range(times):
                self.client.press_button(btn, hold_frames=7, release_frames=11)
            self.client.wait_until_idle(2.5)
            return f"press({btn} x{times})"

        if tool == "go_to_exit":
            direction = str(action.get("direction", "NORTH")).upper()
            conn = next((c for c in state.connections if c["dir"] == direction and c.get("target")), None)
            if conn is None and state.connections:
                conn = next((c for c in state.connections if c.get("target")), None)
            if conn is None or not conn.get("target"):
                # Indoors has warps (doors/stairs), not border connections -> route to exit warp!
                if state.is_indoors and targets.get("warps"):
                    non_cd = [w for w in targets["warps"] if not w.get("just_exited_cooldown")]
                    if "pokemoncenter_1f" in state.map_name.lower() and "2f" not in self.plan.objective.lower():
                        non_cd = [w for w in non_cd if "_2f" not in str(w["to"]).lower()]
                    if non_cd:
                        # Prefer outdoor/ground warps over going back upstairs (_2F)
                        outdoor_w = [w for w in non_cd if "_2F" not in str(w["to"])]
                        w0 = outdoor_w[0] if outdoor_w else non_cd[0]
                        return self._execute_tool(state, {"tool": "enter_warp", "x": w0["x"], "y": w0["y"], "to": w0["to"]}, targets)
                return self._execute_explore(state, direction, targets, forbid_warps, prefix=f"no_{direction}_exit->explore")
            tx, ty = int(conn["target"][0]), int(conn["target"][1])
            reachable_dirs = {e["dir"] for e in targets.get("exits", [])}
            if targets.get("exits") is not None and conn["dir"] not in reachable_dirs and not state.is_indoors:
                # Border exit exists in ROM metadata but is unreachable from current side (e.g. Route2 split by Viridian Forest)
                unvisited_w = [w for w in targets.get("warps", []) if not w.get("just_exited_cooldown")]
                if unvisited_w:
                    w0 = unvisited_w[0]
                    return f"go_to_exit({conn['dir']}->{conn['to']}) [unreachable from here — use enter_warp({w0['x']},{w0['y']}->{w0['to']})]"
                return self._execute_explore(state, direction, targets, forbid_warps, prefix=f"exit_{conn['dir']}_unreachable->explore")
            blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
            path = self.reader.find_path(
                state, tx, ty, max_steps=120, avoid_warps=True,
                forbidden_tiles=forbid_warps, blocked_edges=blocked_edges,
            )
            # Append final border-crossing step!
            if (state.x, state.y) == (tx, ty) or path:
                cross_dir = {"NORTH": "UP", "SOUTH": "DOWN", "WEST": "LEFT", "EAST": "RIGHT"}.get(conn["dir"], "UP")
                path = list(path) + [cross_dir, cross_dir]
                taken, _, note = self._run_step_sequence(state, path, max_steps=16)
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
                return self._execute_explore(state, "ANY", targets, forbid_warps, prefix=f"enter_warp({tx},{ty})_unreach->explore")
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
                        forbidden_tiles=other_forbid, blocked_edges=blocked_edges,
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

            if (state.x, state.y) != (tx, ty):
                path = self.reader.find_path(
                    state, tx, ty, max_steps=120, avoid_warps=True,
                    forbidden_tiles=other_forbid, blocked_edges=blocked_edges,
                )
                if path:
                    taken, post, note = self._run_step_sequence(state, path, max_steps=16)
                    if post.map_group != state.map_group or post.map_num != state.map_num or post.field_locked or post.in_battle:
                        return f"enter_warp({tx},{ty}->{chosen['to']}) [{taken} steps {note}]".strip()
                    state = post
                    blocked_edges = self._blocked_edges.get(mkey, set())
                elif abs(state.x - tx) + abs(state.y - ty) > 1:
                    return self._execute_explore(state, "ANY", targets, forbid_warps, prefix=f"enter_warp({tx},{ty})_unreach->explore")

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
                        forbidden_tiles=other_forbid, blocked_edges=blocked_edges,
                    )
                    if alt_path:
                        taken, _, note = self._run_step_sequence(state, alt_path, max_steps=16)
                        return f"enter_warp({tx},{ty}) [rerouted around blocked {sdir} -> {taken} steps {note}]".strip()
            return f"enter_warp({tx},{ty}) [approaching]"

        if tool == "interact_at":
            tx = int(action.get("x", state.x))
            ty = int(action.get("y", state.y))
            is_starter_pick = (
                state.map_name == "PalletTown_ProfessorOaksLab"
                and len(state.party) == 0
                and (tx, ty) in ((8, 4), (9, 4), (10, 4))
            )
            if is_starter_pick:
                tx, ty = self._starter_choice[0], self._starter_choice[1]

            if is_starter_pick:
                if (state.x, state.y) == (tx, 5):
                    res = ([], "UP")
                else:
                    front_path = self.reader.find_path(
                        state, tx, 5, max_steps=120, avoid_warps=True, forbidden_tiles=forbid_warps
                    )
                    res = (front_path, "UP") if front_path is not None else self.reader.find_adjacent_interaction_path(
                        state, tx, ty, forbidden_tiles=forbid_warps
                    )
            else:
                res = self.reader.find_adjacent_interaction_path(state, tx, ty, forbidden_tiles=forbid_warps)
            if res is None:
                return f"interact_at({tx},{ty}) [unreachable]"
            path, face_dir = res
            if path:
                taken, post, note = self._run_step_sequence(state, path, max_steps=14)
                if post.in_battle or post.field_locked or post.map_group != state.map_group:
                    return f"interact_at({tx},{ty}) [walked {taken} steps {note}]".strip()
                if abs(post.x - tx) + abs(post.y - ty) > 2 or (
                    abs(post.x - tx) == 1 and abs(post.y - ty) == 1
                ):
                    return f"interact_at({tx},{ty}) [walking closer, {taken} steps]"
                state = post

            self.client.press_button(face_dir, hold_frames=5, release_frames=8)
            self.client.press_button("A", hold_frames=7, release_frames=14)
            self.client.wait_until_idle(2.0)
            post = self.reader.read_state()
            self.memory.record_interaction(post, tx, ty, post.dialogue)
            self.memory.save()
            self.state_updated.emit(post)
            return f"interact_at({tx},{ty}, face={face_dir})"

        if tool == "interact":
            direction = str(action.get("direction", state.facing)).upper()
            dx, dy = DIR_DELTA.get(direction, (0, 0))
            tx, ty = state.x + dx, state.y + dy
            if state.map_name == "PalletTown_ProfessorOaksLab" and len(state.party) == 0 and (tx, ty) in ((8, 4), (9, 4), (10, 4)):
                sx, sy, _ = self._starter_choice
                return self._execute_tool(state, {"tool": "interact_at", "x": sx, "y": sy}, targets)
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
            if state.is_indoors and state.vmap_w > 0 and state.vmap_h > 0 and (tx < 0 or ty < 0 or tx >= state.vmap_w or ty >= state.vmap_h):
                return f"walk_to({tx},{ty}) [out of bounds for indoor {state.map_name} — use enter_warp to exit building first]"
            if (tx, ty) in forbid_warps:
                return f"walk_to({tx},{ty}) [BLOCKED: door bounce cooldown on ({tx},{ty})]"
            warp_coords = {(w["x"], w["y"]) for w in state.warps}
            if (tx, ty) in warp_coords:
                return self._execute_tool(state, {"tool": "enter_warp", "x": tx, "y": ty}, targets)
            blocked_edges = self._blocked_edges.get((state.map_group, state.map_num), set())
            path = self.reader.find_path(
                state, tx, ty, max_steps=120, avoid_warps=True,
                forbidden_tiles=forbid_warps, blocked_edges=blocked_edges,
            )
            if not path:
                return self._execute_explore(state, "ANY", targets, forbid_warps, prefix=f"walk_to({tx},{ty})_blocked->explore")
            taken, _, note = self._run_step_sequence(state, path, max_steps=14)
            return f"walk_to({tx},{ty}) [{taken}/{len(path)} steps {note}]".strip()

        if tool == "move":
            direction = str(action.get("direction", "UP")).upper()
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

        if tool == "battle_move":
            slot = max(1, min(4, int(action.get("slot", 1))))
            # Ensure selected slot actually exists and has PP > 0!
            if state.party:
                lead = state.party[0]
                if slot > len(lead.moves) or lead.moves[slot - 1] == "-" or lead.pp[slot - 1] <= 0:
                    valid_slots = [i + 1 for i, (m, p) in enumerate(zip(lead.moves, lead.pp)) if m != "-" and p > 0]
                    if valid_slots:
                        slot = valid_slots[0]
            self.client.press_button("UP", hold_frames=5, release_frames=7)
            self.client.press_button("LEFT", hold_frames=5, release_frames=7)
            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.press_button("UP", hold_frames=5, release_frames=7)
            self.client.press_button("LEFT", hold_frames=5, release_frames=7)
            if slot == 2:
                self.client.press_button("RIGHT", hold_frames=5, release_frames=7)
            elif slot == 3:
                self.client.press_button("DOWN", hold_frames=5, release_frames=7)
            elif slot == 4:
                self.client.press_button("RIGHT", hold_frames=5, release_frames=7)
                self.client.press_button("DOWN", hold_frames=5, release_frames=7)
            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(4.5)
            return f"battle_move(slot {slot})"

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
            offset = next((v for k, v in item_offsets.items() if k in want), 1)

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
            slot = max(1, min(6, int(action.get("slot", 2))))
            if slot == state.active_battle_slot and state.party and state.party[slot - 1].hp > 0:
                return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            if state.party and (slot > len(state.party) or state.party[slot - 1].hp <= 0):
                healthy = [i + 1 for i, p in enumerate(state.party) if p.hp > 0 and (i + 1) != state.active_battle_slot]
                if healthy:
                    slot = healthy[0]
                else:
                    return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            # Dismiss any "Use next POKeMON?" / "no energy" text, then move from slot 1 to target slot
            self.client.press_button("B", hold_frames=6, release_frames=12)
            self.client.press_button("DOWN", hold_frames=6, release_frames=10)
            for _ in range(max(0, slot - 2)):
                self.client.press_button("DOWN", hold_frames=6, release_frames=10)
            self.client.press_button("A", hold_frames=7, release_frames=14)
            self.client.press_button("A", hold_frames=7, release_frames=14)
            self.client.wait_until_idle(4.0)
            return f"battle_switch(slot {slot})"

        if tool == "battle_run":
            if state.battle_type == "TRAINER":
                return self._execute_tool(state, {"tool": "battle_move", "slot": 1}, targets)
            self.client.press_button("DOWN", hold_frames=5, release_frames=7)
            self.client.press_button("RIGHT", hold_frames=5, release_frames=7)
            self.client.press_button("A", hold_frames=6, release_frames=14)
            self.client.wait_until_idle(3.5)
            return "battle_run()"

        self.client.press_button("A", hold_frames=6, release_frames=10)
        self.client.wait_until_idle(2.0)
        return f"fallback_A({tool})"

    def _execute_explore(
        self,
        state: GameState,
        pref_dir: str,
        targets: Dict[str, Any],
        forbid_warps: set,
        prefix: str = "explore",
    ) -> str:
        """Autonomously navigate toward story triggers, unexplored frontiers, unread signs, or unvisited warps."""
        # 1. Active story triggers (e.g. Oak grass gap, Rival lab trigger)
        for tr in targets.get("triggers", []):
            key = (state.map_name, tr["x"], tr["y"])
            if self._trigger_cooldowns.get(key, 0) > self.step_count:
                continue
            path = self.reader.find_path(state, tr["x"], tr["y"], max_steps=120, avoid_warps=True, forbidden_tiles=forbid_warps)
            if path:
                taken, _, note = self._run_step_sequence(state, path, max_steps=14)
                if "event/dialogue!" in note or taken == 0:
                    # Cooldown this trigger and adjacent gatekeeper trigger tiles
                    for other in targets.get("triggers", []):
                        if abs(other["x"] - tr["x"]) <= 2 and abs(other["y"] - tr["y"]) <= 2:
                            self._trigger_cooldowns[(state.map_name, other["x"], other["y"])] = self.step_count + 40
                return f"{prefix}(trigger {tr['x']},{tr['y']}) [{taken} steps {note}]".strip()

        # 2. Unexplored frontiers (prefer matching direction if specified, try others if unreachable)
        frontiers = targets.get("frontiers", [])
        if frontiers:
            ordered = [f for f in frontiers if f["dir"] == pref_dir] + [f for f in frontiers if f["dir"] != pref_dir]
            for chosen_f in ordered:
                path = self.reader.find_path(
                    state, chosen_f["x"], chosen_f["y"], max_steps=120, avoid_warps=True, forbidden_tiles=forbid_warps
                )
                if path:
                    taken, _, note = self._run_step_sequence(state, path, max_steps=14)
                    return f"{prefix}({chosen_f['dir']} frontier {chosen_f['x']},{chosen_f['y']}) [{taken} steps {note}]".strip()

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

        # 6. Random reachable wander fallback
        fw = targets.get("fallback_wander")
        if fw:
            path = self.reader.find_path(state, int(fw[0]), int(fw[1]), max_steps=80, avoid_warps=True, forbidden_tiles=forbid_warps)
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

        for _ in range(max_len):
            self.client.press_button("B", hold_frames=6, release_frames=9)
        self.client.wait_until_idle(3.5)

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

            self.client.press_button("A", hold_frames=6, release_frames=12)

        # Jump to OK (START) and confirm (A)
        self.client.press_button("START", hold_frames=8, release_frames=16)
        self.client.press_button("A", hold_frames=8, release_frames=16)
        self.client.wait_until_idle(16.0)
