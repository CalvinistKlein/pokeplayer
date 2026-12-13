"""V3 Autonomous LeafGreen AgentEngine.

Integrates all 7 V3 architectural pillars:
1. Native Ollama GBNF JSON Schema constrained decoding (ActionRegistry + CognitiveRouterV3).
2. Unified State-Graph Cycle & Progress Budget Engine (persistent per-state effect masking
   across menus/dialogues AND arbitrary-length overworld cycles).
3. Semantic POI WorldAtlas (symbolic door_1/frontier_1/sign_1/npc_1/grass_1 IDs, non-walkable
   animated outdoor building doors, first-class ConditionalBlocker auto-reopen on story progress).
4. 3-Tier Hierarchical Memory (auto-archiving scratchpad, open quests/obstacles, long-term
   shop stock, wild species sightings by route, fair-play Trainer rematch memory).
5. Autonomous catching, tall-grass grinding, party/PC curation, and zero-hardcode Battle Tactician.
6. Async overlap during battle intros, Nurse Joy heals, and long overworld walks.
7. 100% compatible with verbatim :8780 lobby display stream UI & :8770 read-only Observer UI.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from .action_schema import ActionRegistry, build_action_registry
from .battle_advisor import FairPlayBattleAdvisor
from .battle_plan import BattleDiffWatcher, BattlePlan
from .config import V3Config
from .cycle_engine import CycleEngine
from .emulator import GBA_H, GBA_W, EmulatorBus
from .executor_v3 import ActionExecutorV3
from .frame_driver import FrameDriver
from .goal_stack import GoalItem, GoalStack, RosterPlan, build_team_analytics
from .llm_client import CognitiveRouterV3, OllamaClientV3
from .memory_v3 import BattleIntelEvent, MemoryV3, TrainerIntel
from .progression_dag import KantoDAG, compute_readiness_telemetry
from .ram_decoder import FairPlayRAMDecoder, GameStateV2
from .rom_ref import RomSpeciesRef
from .semantic_atlas import SemanticAtlas, SemanticPOISet, map_id_of

_CHOICE_RE = re.compile(
    r"(\?|\b(?:yes|no|buy|sell|heal|deposit|withdraw|learn|forget|delete|nickname|switch|about to use|will you|which|choose)\b)",
    re.IGNORECASE,
)


def is_choice_prompt(dialogue: str) -> bool:
    if not dialogue:
        return False
    low = dialogue.strip().lower()
    if low.startswith("what will ") and low.endswith("do?"):
        return False
    return bool(_CHOICE_RE.search(low))


@dataclass
class ChatLogEntry:
    id: int
    ts: float
    role: str
    summary: str
    detail: str = ""
    latency_ms: int = 0
    tokens_per_sec: float = 0.0
    model: str = ""
    prompt_tokens: int = 0
    num_ctx: int = 0
    truncated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "role": self.role,
            "summary": self.summary,
            "detail": self.detail,
            "latency_ms": self.latency_ms,
            "tokens_per_sec": self.tokens_per_sec,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "num_ctx": self.num_ctx,
            "truncated": self.truncated,
        }


class AgentEngineV3:
    """From-scratch V3 autonomous LeafGreen controller."""

    def __init__(
        self,
        bus: EmulatorBus,
        config: V3Config,
        rom_ref: Optional[RomSpeciesRef] = None,
        router: Optional[CognitiveRouterV3] = None,
    ) -> None:
        self.config = config
        self.bus = bus
        self.rom_ref = rom_ref or RomSpeciesRef(
            rom_path=config.rom_path,
            map_groups_path=config.map_groups_path,
        )
        self.decoder = FairPlayRAMDecoder(bus, self.rom_ref, self.rom_ref.symbols, config)
        self.driver = FrameDriver(bus, self.decoder, config)
        self.atlas = SemanticAtlas(save_path=config.atlas_path)
        self.memory = MemoryV3(save_path=config.memory_path)
        self.goals = GoalStack(save_path=config.state_dir / "goal_stack.json")
        self.roster = RosterPlan.load(config.state_dir / "roster_plan.json")
        self.dag = KantoDAG()  # UI telemetry only — NEVER fed to LLM prompts!
        self.advisor = FairPlayBattleAdvisor(self.rom_ref)
        self.diff_watcher = BattleDiffWatcher()
        self.cycle = CycleEngine()
        self.executor = ActionExecutorV3(self.driver, self.atlas)
        self.router = router or CognitiveRouterV3(OllamaClientV3(config), config)

        self._lock = threading.RLock()
        self.paused: bool = False
        self.single_step_requested: bool = False
        self.step_count: int = 0
        self.force_replan: bool = True
        self.battle_plan: Optional[BattlePlan] = None
        self._active_trainer_intel: Optional[TrainerIntel] = None
        self._active_battle_id: str = ""
        self._battle_intro_future: Optional[Future] = None
        self._strategist_overlap_future: Optional[Future] = None
        self._last_battle_action_was_attack: bool = False
        self._prev_in_battle: bool = False
        self._prev_map_id: str = ""
        self._seen_map_ids: set[str] = set(self.atlas.maps.keys())
        self._prev_badges_count: int = 0
        self._prev_party_count: int = 0
        self._recent_actions: Deque[str] = deque(maxlen=12)
        self._last_state: Optional[GameStateV2] = None
        self._chat_log: Deque[ChatLogEntry] = deque(maxlen=200)
        self._chat_seq: int = int(time.time() * 1000)
        self._history_path: Path = self.config.state_dir / "history.jsonl"
        self._history_log: Deque[Dict[str, Any]] = deque(maxlen=600)
        self._recent_step_logs: Deque[Dict[str, Any]] = deque(maxlen=200)
        self._recent_errors: Deque[str] = deque(maxlen=50)
        self._on_chat_callback: Optional[Any] = None
        self._load_history()

    @property
    def _stall_count(self) -> int:
        return self.cycle.stall_count

    @_stall_count.setter
    def _stall_count(self, value: int) -> None:
        self.cycle.stall_count = int(value)

    def _load_history(self) -> None:
        if not self._history_path.exists():
            return
        try:
            lines = self._history_path.read_text(encoding="utf-8", errors="replace").splitlines()[-600:]
            for ln in lines:
                if ln.strip():
                    row = json.loads(ln)
                    if isinstance(row, dict):
                        self._history_log.append(row)
        except Exception:
            pass

    def get_history(self, limit: int = 400) -> List[Dict[str, Any]]:
        with self._lock:
            n = max(1, min(600, int(limit)))
            return list(self._history_log)[-n:]

    def close(self) -> None:
        self.executor.close()
        self.driver.close()
        self.persist_all()

    def persist_all(self) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.atlas.save()
        self.memory.save()
        self.goals.save()
        self.roster.save(self.config.state_dir / "roster_plan.json")

    def log_chat(
        self,
        role: str,
        summary: str,
        detail: str = "",
        ms: int = 0,
        tps: float = 0.0,
        model: str = "",
        prompt_tokens: int = 0,
        num_ctx: int = 0,
        truncated: bool = False,
    ) -> None:
        with self._lock:
            self._chat_seq += 1
            entry = ChatLogEntry(
                id=self._chat_seq,
                ts=time.time(),
                role=role,
                summary=summary[:200],
                detail=detail[:360],
                latency_ms=ms,
                tokens_per_sec=tps,
                model=model,
                prompt_tokens=prompt_tokens,
                num_ctx=num_ctx or self.config.ollama_num_ctx,
                truncated=truncated,
            )
            self._chat_log.append(entry)
            cur_map = self._last_state.map_name if self._last_state else ""
            hist_row = {
                "id": entry.id,
                "ts": entry.ts,
                "step": self.step_count,
                "map": cur_map,
                "role": entry.role,
                "summary": entry.summary,
                "detail": entry.detail,
                "model": entry.model,
                "latency_ms": entry.latency_ms,
                "tokens_per_sec": entry.tokens_per_sec,
                "prompt_tokens": entry.prompt_tokens,
                "num_ctx": entry.num_ctx,
                "truncated": entry.truncated,
            }
            self._history_log.append(hist_row)
            if role == "error":
                self._recent_errors.append(f"[{time.strftime('%H:%M:%S')}] [ERR] {summary[:200]}")
            cb = self._on_chat_callback
        try:
            self._history_path.parent.mkdir(parents=True, exist_ok=True)
            if self._history_path.exists() and self._history_path.stat().st_size >= 5_000_000:
                os.replace(self._history_path, self._history_path.with_name("history.1.jsonl"))
            with self._history_path.open("a", encoding="utf-8") as hf:
                hf.write(json.dumps(hist_row, ensure_ascii=False) + "\n")
        except OSError:
            pass
        if cb is not None:
            try:
                cb(entry)
            except Exception:
                pass

    def _capture_frame_bytes(self) -> Optional[bytes]:
        fn = getattr(self.bus, "copy_frame_bytes", None)
        if not callable(fn):
            return None
        try:
            raw = fn()
            if isinstance(raw, (bytes, bytearray)) and len(raw) == GBA_W * GBA_H * 4:
                return bytes(raw)
        except Exception:
            pass
        return None

    @staticmethod
    def _visual_changed_pixels(pre: Optional[bytes], post: Optional[bytes]) -> int:
        if not pre or not post or len(pre) != len(post) or pre == post:
            return 0
        try:
            from PIL import Image, ImageChops

            im1 = Image.frombytes("RGBA", (GBA_W, GBA_H), pre).convert("L")
            im2 = Image.frombytes("RGBA", (GBA_W, GBA_H), post).convert("L")
            return sum(ImageChops.difference(im1, im2).histogram()[8:])
        except Exception:
            return 0

    def _owned_species_set(self, state: GameStateV2) -> List[str]:
        s = {p.species for p in state.party if p.species}
        for mons in state.pc_boxes.values():
            for bm in mons:
                if bm.species:
                    s.add(bm.species)
        return sorted(s)

    def _build_strategist_payload(self, state: GameStateV2, pois: SemanticPOISet, trigger: str) -> Dict[str, Any]:
        readiness = compute_readiness_telemetry(state, self.atlas, self.memory)
        cur_mid = map_id_of(state.map_group, state.map_num) if state.in_game else ""
        ma = self.atlas.maps.get(cur_mid)
        discovered_maps = []
        for mid, m_obj in list(self.atlas.maps.items())[-12:]:
            st_m = self.atlas.map_exploration_status(mid)
            discovered_maps.append({
                "map": m_obj.map_name,
                "fully_explored": st_m["fully_explored"],
                "unseen_frontiers": st_m["unseen_frontiers"],
                "unvisited_warps": st_m["unvisited_warps"],
                "uncrossed_borders": st_m["uncrossed_borders"],
            })
        payload: Dict[str, Any] = {
            "trigger": trigger,
            "step": self.step_count,
            "current_location": {
                "in_game": state.in_game,
                "map": state.map_name,
                "indoors": state.is_indoors,
                "ui_screen": state.ui_screen,
                "dialogue": state.dialogue[:160],
                "exploration": self.atlas.map_exploration_status(cur_mid) if state.in_game else {},
            },
            "progress": {
                "badges": state.progression.badges,
                "party_count": len(state.party),
                "owned_species": self._owned_species_set(state),
                "has_pokedex": state.progression.has_pokedex,
                "money": state.progression.money,
                "poke_balls": {it.name: it.qty for it in state.bag.poke_balls if it.qty > 0},
                "key_items": [it.name for it in state.bag.key_items if it.qty > 0],
                "tms_hms": [it.name for it in state.bag.tm_case if it.qty > 0],
            },
            "readiness": readiness,
            "memory": self.memory.notebook.to_prompt_dict(state.map_name),
            "known_shops": self.memory.known_shops,
            "seen_wild_by_map": self.memory.seen_wild_by_map,
            "recent_dialogues": self.memory.recent_dialogues[-6:],
            "current_goal_stack": self.goals.to_dict(),
            "pois_here": pois.to_prompt_dict(),
            "blockers_here": dict(ma.scripted_blockers) if ma else {},
            "atlas_summary": {"discovered_maps_count": len(self.atlas.maps), "maps": discovered_maps},
            "steps_without_durable_progress": self.cycle.steps_without_durable_progress,
            "recent_events": self.memory.recent_events[-6:],
            "active_failures": self.memory.active_failures(self.step_count, limit=5),
        }
        if state.party:
            payload["team_analytics"] = build_team_analytics(state, self.rom_ref)
            payload["current_roster_plan"] = self.roster.to_dict()
        return payload

    def _apply_strategist_result(self, data: Dict[str, Any], map_name: str = "") -> None:
        self.goals.last_analysis = str(data.get("analysis") or "")[:400]
        self.goals.tactical_advice = str(data.get("tactical_advice") or self.goals.tactical_advice)[:280]
        cg = data.get("campaign_goal")
        if isinstance(cg, dict) and cg.get("objective"):
            obj_txt = str(cg["objective"])[:220]
            tgt_map = str(cg.get("target_map") or "")
            has_party = bool(self._last_state and len(self._last_state.party) > 0)
            if has_party and (
                "secure a starter" in obj_txt.lower()
                or tgt_map in ("PalletTown_PlayersHouse_2F", "PalletTown_PlayersHouse_1F")
            ):
                obj_txt = f"Explore beyond {map_name or 'current route'}, train party, and advance toward the next town."
                tgt_map = ""
            self.goals.set_level(
                GoalItem(
                    level="L0_CAMPAIGN",
                    kind="campaign",
                    objective=obj_txt,
                    target_map=tgt_map,
                    created_step=self.step_count,
                )
            )
        pg = data.get("prep_goal")
        if data.get("prep_needed") and isinstance(pg, dict) and pg.get("objective"):
            self.goals.set_level(
                GoalItem(
                    level="L1_PREP",
                    kind=str(pg.get("kind") or "prep"),
                    objective=str(pg["objective"])[:220],
                    target_map=str(pg.get("target_map") or ""),
                    completion_condition=str(pg.get("completion_condition") or "custom"),
                    created_step=self.step_count,
                )
            )
        elif data.get("prep_needed") is False:
            self.goals.clear_prep_and_below()
        rp = data.get("roster_plan")
        if isinstance(rp, dict):
            self.roster = RosterPlan.from_dict({**self.roster.to_dict(), **rp, "updated_at": time.time()})
        nops = data.get("notebook_ops")
        if isinstance(nops, dict):
            changes = self.memory.notebook.apply_ops(nops, location=map_name, step=self.step_count)
            if changes:
                self.log_chat("memory", f"Notes: {', '.join(changes[:4])}")
        self.force_replan = False

    def _build_executor_payload(self, state: GameStateV2, pois: SemanticPOISet) -> Dict[str, Any]:
        cur_mid = map_id_of(state.map_group, state.map_num) if state.in_game else ""
        ma = self.atlas.maps.get(cur_mid)
        payload: Dict[str, Any] = {
            "ui_screen": state.ui_screen,
            "in_game": state.in_game,
            "map": state.map_name,
            "indoors": state.is_indoors,
            "field_locked": state.field_locked,
            "dialogue": state.dialogue[:180],
            "badges": state.progression.badges,
            "money": state.progression.money,
            "poke_balls": {it.name: it.qty for it in state.bag.poke_balls if it.qty > 0},
            "party": [
                f"[{p.slot}] {p.nickname}({p.species}) L{p.level} {p.hp}/{p.max_hp} {p.status_code} "
                f"moves={[f'{m}({pp})' for m, pp in zip(p.moves, p.pp) if m != '-']}"
                for p in state.party
            ],
            "active_goal": self.goals.active.to_dict() if self.goals.active else None,
            "tactical_advice": self.goals.tactical_advice,
            "memory": self.memory.notebook.to_prompt_dict(state.map_name),
            "recent_dialogues": self.memory.recent_dialogues[-3:],
            "pois_here": pois.to_prompt_dict(),
            "blockers_here": dict(ma.scripted_blockers) if ma else {},
            "recent_actions": list(self._recent_actions)[-6:],
            "steps_without_durable_progress": self.cycle.steps_without_durable_progress,
            "active_failures": self.memory.active_failures(self.step_count, limit=4),
        }
        if state.party:
            payload["roster_plan"] = self.roster.to_dict()
        return payload

    def _build_battle_payload(self, state: GameStateV2, triggers: List[str]) -> Dict[str, Any]:
        adv = self.advisor.build_advisory(state, trainer_intel=self._active_trainer_intel)
        return {
            "revision_triggers": triggers,
            "ui_screen": state.ui_screen,
            "dialogue": state.dialogue[:180],
            "battle_advisory": adv,
            "owned_species": self._owned_species_set(state),
            "poke_balls": {it.item_id: f"{it.name} x{it.qty}" for it in state.bag.poke_balls if it.qty > 0},
            "roster_plan": self.roster.to_dict(),
            "active_goal": self.goals.active.to_dict() if self.goals.active else None,
            "bag_items": {it.item_id: f"{it.name} x{it.qty}" for it in list(state.bag.items) + list(state.bag.berry_pouch) if it.qty > 0},
            "recent_actions": list(self._recent_actions)[-5:],
            "switches_this_enemy": list(self.diff_watcher.switches_this_enemy),
        }

    def _handle_battle_start_overlap(self, state: GameStateV2) -> GameStateV2:
        b = state.battle
        assert b is not None
        self.diff_watcher.reset()
        self.battle_plan = None
        self._last_battle_action_was_attack = False
        self._active_battle_id = f"b_{self.step_count}_{int(time.time())}"

        if b.visible_enemies:
            lead_e = b.visible_enemies[0]
            if b.battle_type in ("WILD", "DOUBLE_WILD"):
                if self.memory.record_wild_sighting(state.map_name, lead_e.species):
                    self.log_chat("memory", f"Wild sighting on {state.map_name}: {lead_e.species}")
                self._active_trainer_intel = None
            elif b.battle_type in ("TRAINER", "DOUBLE_TRAINER"):
                self._active_trainer_intel = self.memory.start_trainer_encounter(
                    state.map_name, lead_e.species, lead_e.level, b.enemy_hud.total_balls
                )
            else:
                self._active_trainer_intel = None

        overlap_fn = None
        if b.visible_enemies and state.ui_screen == "BATTLE_TEXT":
            empty_pois = SemanticPOISet(map_id="", map_name=state.map_name)
            reg_preview = build_action_registry(state, self.atlas, empty_pois, self.rom_ref)
            payload_preview = self._build_battle_payload(state, ["battle_start_overlapped"])
            bid = self._active_battle_id
            overlap_fn = lambda: self.router.run_battle_tactician(bid, payload_preview, reg_preview, prev_plan=None)

        _, settled, fut = self.driver.drain_animation_with_overlap(
            stop_predicate=lambda s: (
                not s.in_battle
                or s.ui_screen in ("BATTLE_ACTION", "BATTLE_MOVE", "BATTLE_TARGET", "PARTY_MENU", "MOVE_LEARN", "EVOLUTION")
                or is_choice_prompt(s.dialogue)
            ),
            tap_a=True,
            max_frames=360,
            overlap_fn=overlap_fn,
        )
        self._battle_intro_future = fut
        return settled

    def _handle_battle_end(self, state: GameStateV2) -> None:
        if self._active_trainer_intel is not None:
            all_fainted = bool(state.party) and all(p.hp <= 0 for p in state.party if not p.is_egg)
            in_center_respawn = "pokemoncenter" in state.map_name.lower() and (
                self._active_trainer_intel.map_name.lower() != state.map_name.lower()
            )
            lost = all_fainted or in_center_respawn
            summary = self.battle_plan.thought_summary if self.battle_plan else ""
            self.memory.finish_trainer_encounter(self._active_trainer_intel, won=not lost, summary=summary)
            if lost:
                self.force_replan = True
                self.log_chat("memory", f"Saved After-Action Loss Report for {self._active_trainer_intel.map_name}.")
            self._active_trainer_intel = None
        self.battle_plan = None
        self._battle_intro_future = None
        self.diff_watcher.reset()

    def _drain_pure_text(self, state: GameStateV2) -> Tuple[GameStateV2, List[BattleIntelEvent]]:
        intel_events: List[BattleIntelEvent] = []
        if state.ui_screen == "BATTLE_TEXT" and not is_choice_prompt(state.dialogue) and "what will" not in (state.dialogue or "").lower():
            last_dlg = ""
            for _ in range(32):
                if state.dialogue and state.dialogue != last_dlg:
                    last_dlg = state.dialogue
                    if state.battle and state.battle.visible_enemies:
                        e0 = state.battle.visible_enemies[0]
                        intel_events.extend(
                            self.memory.ingest_battle_observation(
                                self._active_trainer_intel, e0.species, e0.level, state.dialogue
                            )
                        )
                if not state.in_battle or state.ui_screen != "BATTLE_TEXT" or is_choice_prompt(state.dialogue) or "what will" in (state.dialogue or "").lower():
                    break
                _, state = self.driver.tap_button("A", max_frames=24)
            return state, intel_events

        if state.ui_screen == "OAK_INTRO" and state.dialogue and not is_choice_prompt(state.dialogue):
            for _ in range(8):
                if state.ui_screen != "OAK_INTRO" or is_choice_prompt(state.dialogue):
                    break
                _, state = self.driver.tap_button("A", max_frames=24)
            return state, intel_events

        if state.ui_screen == "OVERWORLD" and state.field_locked and state.dialogue and not is_choice_prompt(state.dialogue):
            for _ in range(16):
                if state.dialogue:
                    if self.memory.record_dialogue(state.map_name, state.dialogue, pos=(state.x, state.y)):
                        self.log_chat("memory", f"Dialogue ({state.x},{state.y}): {state.dialogue[:130]}")
                if not state.field_locked or state.in_battle or state.ui_screen != "OVERWORLD" or is_choice_prompt(state.dialogue):
                    break
                _, state = self.driver.tap_button("A", max_frames=24)
        return state, intel_events

    def step_once(self) -> Dict[str, Any]:
        """Run one full V3 autonomous cognitive + execution tick."""
        self.step_count += 1
        state = self.decoder.read_state()
        self._last_state = state

        # 1. Harvest any overlapped Strategist future (post-heal or long-walk prefetch)
        if self._strategist_overlap_future is not None and self._strategist_overlap_future.done():
            try:
                res_ov = self._strategist_overlap_future.result()
                if res_ov and res_ov.ok and res_ov.data:
                    self._apply_strategist_result(res_ov.data, map_name=state.map_name)
                    self.log_chat("strategist", "Applied overlapped plan.", res_ov.data.get("analysis", ""), res_ov.latency_ms, res_ov.tokens_per_sec)
            except Exception:
                pass
            self._strategist_overlap_future = None

        # 2. Battle transitions & wild sightings
        intel_events: List[BattleIntelEvent] = []
        if state.in_battle and not self._prev_in_battle:
            self._prev_in_battle = True
            state = self._handle_battle_start_overlap(state)
        elif not state.in_battle and self._prev_in_battle:
            self._prev_in_battle = False
            self._handle_battle_end(state)

        # 3. Drain pure non-choice narration frames
        state, drained_intel = self._drain_pure_text(state)
        intel_events.extend(drained_intel)

        # 4. Record shop inventory if in BUY_MENU
        if state.ui_screen == "BUY_MENU" and state.shop_items:
            self.memory.record_shop_stock(state.map_name, state.shop_items)

        # 5. Permanent Fog-of-War observation + story blocker reconciliation + auto-archival
        cur_mid = map_id_of(state.map_group, state.map_num) if state.in_game else ""
        story_sig = self.cycle.story_signature(state) if state.in_game else ""
        if state.in_game and not state.in_battle:
            self.atlas.observe(state)
            cleared_b = self.atlas.reconcile_story_progress(story_sig)
            if cleared_b > 0:
                self.log_chat("memory", f"Story progress reopened {cleared_b} gated roadblock(s).")
            if cur_mid != self._prev_map_id and self._prev_map_id:
                if cur_mid not in self._seen_map_ids:
                    self._seen_map_ids.add(cur_mid)
                    self.memory.record_event(f"Discovered {state.map_name}")
                    self.force_replan = True
                self.memory.notebook.archive_stale_scratchpad(state.map_name, self.step_count)
            elif cur_mid and cur_mid not in self._seen_map_ids:
                self._seen_map_ids.add(cur_mid)
            self._prev_map_id = cur_mid
            if len(state.progression.badges) > self._prev_badges_count:
                self._prev_badges_count = len(state.progression.badges)
                self.memory.record_event(f"Earned badge: {state.progression.badges[-1]}")
                self.force_replan = True
            if len(state.party) > self._prev_party_count:
                was_zero = self._prev_party_count == 0
                self._prev_party_count = len(state.party)
                if was_zero:
                    self.memory.record_event(f"Acquired starter: {state.party[0].species}")
                    self.force_replan = True
                    if self.goals.stack and "starter" in self.goals.stack[0].objective.lower():
                        self.goals.stack.clear()
            for msg in self.goals.auto_pop_satisfied(state):
                self.memory.record_event(msg)
                self.log_chat("goals", msg)

        # 6. Build SemanticPOISet + CycleEngine masked effects + GBNF ActionRegistry
        can_surf = (
            state.is_surfing
            or ("Soul" in state.progression.badges and any(m.strip().lower() == "surf" for p in state.party for m in p.moves))
        )
        pois = self.atlas.build_semantic_pois(state, can_surf=can_surf) if (state.in_game and not state.in_battle) else SemanticPOISet(map_id=cur_mid, map_name=state.map_name)
        masked_effects = self.cycle.get_masked_effects(state)
        registry = build_action_registry(state, self.atlas, pois, self.rom_ref, masked_effects=masked_effects)

        # 7. Evolution protection (no LLM needed)
        if state.ui_screen == "EVOLUTION":
            outcome = self.executor.execute({"tool": "wait_evolution"}, state, pois, story_sig)
            self._last_state = outcome.state
            return {"step": self.step_count, "tool": "wait_evolution", "summary": outcome.summary, "ok": outcome.ok}

        # 8. Battle Cognitive Path (zero hardcoded battle triggers)
        if state.in_battle and state.battle is not None:
            return self._step_battle(state, pois, registry, intel_events, story_sig)

        # 9. Overworld Strategist / Recovery / Executor
        is_menu_or_locked = (not state.in_game) or state.ui_screen != "OVERWORLD" or state.field_locked
        if state.in_game and not is_menu_or_locked:
            if self.cycle.stall_count >= 3 or self.cycle.steps_without_durable_progress >= self.cycle.RECOVERY_BUDGET:
                self._run_recovery(state, pois)
                # Rebuild registry after recovery pivot
                masked_effects = self.cycle.get_masked_effects(state)
                registry = build_action_registry(state, self.atlas, pois, self.rom_ref, masked_effects=masked_effects)
            elif self.force_replan or self.goals.active is None or self.step_count % 20 == 0:
                self._run_strategist(state, pois, trigger="event_or_periodic")

        exec_payload = self._build_executor_payload(state, pois)
        shot_path: Optional[Path] = None
        if is_menu_or_locked or is_choice_prompt(state.dialogue) or self.cycle.stall_count >= 2:
            cand_shot = self.config.state_dir / "vision_frame.png"
            try:
                if self.bus.screenshot(str(cand_shot)) and cand_shot.exists():
                    shot_path = cand_shot
            except Exception:
                shot_path = None

        exec_temp = 0.45 if self.cycle.stall_count >= 3 else (0.3 if self.cycle.stall_count >= 2 else 0.15)
        action, res = self.router.run_tactical_executor(exec_payload, registry, screenshot_path=shot_path, temperature=exec_temp)
        if action is None:
            self.cycle.stall_count += 1
            err_msg = res.error or "No valid action returned by Executor."
            self.memory.record_failure(self.step_count, state.map_name, "executor", err_msg)
            self.log_chat("error", f"Executor failed: {err_msg}", ms=res.latency_ms)
            return {"step": self.step_count, "error": err_msg}

        exec_note = res.data.get("note")
        if isinstance(exec_note, dict) and exec_note.get("text"):
            added = self.memory.notebook.add_note(
                category=str(exec_note.get("category") or "discovery"),
                text=str(exec_note["text"]),
                location=state.map_name,
                step=self.step_count,
            )
            if added is not None:
                self.log_chat("memory", f"Note {added.id} [{added.category}]: {added.text}")

        # Async Strategist overlap hooks (Nurse Joy heal OR long macro walks when periodic replan is near)
        heal_overlap = None
        walk_overlap = None
        if action.get("tool") == "heal_party":
            pl_snap = self._build_strategist_payload(state, pois, trigger="post_heal_overlapped")
            heal_overlap = lambda: self.router.run_campaign_strategist(pl_snap)
        elif self._strategist_overlap_future is None and self.step_count % 20 in (18, 19):
            pl_snap = self._build_strategist_payload(state, pois, trigger="walk_prefetched")
            walk_overlap = lambda: self.router.run_campaign_strategist(pl_snap)

        pre_d = self.cycle.durable_progress_vector(state, self.atlas, self.memory)
        pre_frame = self._capture_frame_bytes() if is_menu_or_locked else None
        effect_key = registry.effect_key_for(action)

        outcome = self.executor.execute(
            action, state, pois, story_sig=story_sig, post_heal_overlap=heal_overlap, walk_overlap_fn=walk_overlap
        )
        if outcome.overlap_future is not None:
            self._strategist_overlap_future = outcome.overlap_future

        if outcome.dialogue_seen:
            if self.memory.record_dialogue(outcome.state.map_name or state.map_name, outcome.dialogue_seen, pos=(outcome.state.x, outcome.state.y)):
                self.log_chat("memory", f"NPC/Sign ({outcome.state.x},{outcome.state.y}): {outcome.dialogue_seen[:130]}")

        post_d = self.cycle.durable_progress_vector(outcome.state, self.atlas, self.memory)
        post_frame = self._capture_frame_bytes() if is_menu_or_locked else None
        visual_changed = self._visual_changed_pixels(pre_frame, post_frame) >= 40 if is_menu_or_locked else False

        rep = self.cycle.record_step(
            pre_state=state,
            post_state=outcome.state,
            effect_key=effect_key,
            pre_d=pre_d,
            post_d=post_d,
            visual_changed=visual_changed,
            action_ok=outcome.ok,
        )

        if outcome.tool == "interact_poi" and outcome.target_object_id is not None and state.in_game:
            self.atlas.record_npc_talk(
                state.map_group, state.map_num, outcome.target_object_id, outcome.dialogue_seen, caused_state_change=rep.durable_progress
            )
        if outcome.failed_edge_key:
            f_mid = map_id_of(state.map_group, state.map_num)
            if "did not transition" in outcome.summary and self.atlas.mark_dead_warp(f_mid, outcome.failed_edge_key):
                pass
            else:
                self.atlas.add_edge_penalty(f_mid, outcome.failed_edge_key, 25.0)
        if rep.cycle_detected:
            self.memory.record_failure(
                self.step_count,
                outcome.state.map_name or state.map_name,
                outcome.tool,
                f"CycleGuard (len={rep.cycle_len}): masked {effect_key} after zero durable progress.",
            )
        elif not outcome.ok:
            self.memory.record_failure(self.step_count, state.map_name, outcome.tool, outcome.summary)

        self._recent_actions.append(f"{outcome.tool}: {outcome.summary[:65]}")
        self.log_chat(
            "executor",
            f"{outcome.tool} -> {outcome.summary}",
            detail=str(res.data.get("analysis") or ""),
            ms=res.latency_ms,
            tps=res.tokens_per_sec,
            model=res.model,
            prompt_tokens=res.prompt_tokens,
            num_ctx=self.config.ollama_num_ctx,
            truncated=res.truncated,
        )
        with self._lock:
            mid_post = map_id_of(outcome.state.map_group, outcome.state.map_num)
            self._recent_step_logs.append({
                "step": self.step_count,
                "map": outcome.state.map_name,
                "pos": [outcome.state.x, outcome.state.y],
                "explored_pct": len(self.atlas.maps[mid_post].tiles) if mid_post in self.atlas.maps else 0,
                "action": action,
                "summary": outcome.summary,
            })

        if self.step_count % 10 == 0:
            self.atlas.decay_penalties()
            self.persist_all()
            if self.config.autosave_path:
                self.bus.save_state(str(self.config.autosave_path))

        self._last_state = outcome.state
        self._write_snapshot()
        return {"step": self.step_count, "tool": outcome.tool, "summary": outcome.summary, "ok": outcome.ok}

    def _step_battle(
        self,
        state: GameStateV2,
        pois: SemanticPOISet,
        registry: ActionRegistry,
        intel_events: List[BattleIntelEvent],
        story_sig: str,
    ) -> Dict[str, Any]:
        if self._battle_intro_future is not None:
            try:
                plan_ov, act_ov, res_ov = self._battle_intro_future.result(timeout=self.config.ollama_timeout_sec)
                self._battle_intro_future = None
                if plan_ov is not None:
                    self.battle_plan = plan_ov
                    self.log_chat("battle_tactician", f"BattlePlan rev#{plan_ov.revision} ({plan_ov.goal}) [overlapped]", detail=plan_ov.thought_summary, ms=res_ov.latency_ms, tps=res_ov.tokens_per_sec, model=res_ov.model, prompt_tokens=res_ov.prompt_tokens)
                if act_ov is not None and registry.validate(act_ov)[0]:
                    return self._finish_battle_action(state, pois, act_ov, story_sig, res_ov.latency_ms, res_ov.tokens_per_sec)
            except Exception:
                self._battle_intro_future = None

        # V3.5 Fast-path: zero-choice single-action battle screens & non-choice fainting/EXP text
        if len(registry.specs) == 1:
            sole_tool = next(iter(registry.specs.keys()))
            if sole_tool in ("cancel_switch", "battle_struggle"):
                return self._finish_battle_action(state, pois, {"tool": sole_tool}, story_sig, 0, 0.0)
        if (
            state.ui_screen == "BATTLE_TEXT"
            and "press" in registry.specs
            and not is_choice_prompt(state.dialogue)
            and "what will" not in (state.dialogue or "").lower()
        ):
            return self._finish_battle_action(state, pois, {"tool": "press", "button": "A"}, story_sig, 0, 0.0)

        triggers = self.diff_watcher.check_revision_triggers(
            state, self.battle_plan, intel_events, last_action_was_attack=self._last_battle_action_was_attack
        )
        if triggers or self.battle_plan is None:
            payload = self._build_battle_payload(state, triggers)
            new_plan, action, res = self.router.run_battle_tactician(
                self._active_battle_id or f"b_{self.step_count}", payload, registry, prev_plan=self.battle_plan
            )
            if new_plan is not None:
                self.battle_plan = new_plan
                self.log_chat("battle_tactician", f"BattlePlan rev#{new_plan.revision} ({new_plan.goal})", detail=new_plan.thought_summary, ms=res.latency_ms, tps=res.tokens_per_sec, model=res.model, prompt_tokens=res.prompt_tokens)
            if action is None:
                err = res.error or "Battle Tactician returned no legal action."
                self.log_chat("error", err, ms=res.latency_ms)
                return {"step": self.step_count, "error": err}
            return self._finish_battle_action(state, pois, action, story_sig, res.latency_ms, res.tokens_per_sec)

        bp = self.battle_plan
        if bp.committed_move_slot is not None and bp.commit_until in ("ko", "catch_hp") and bp.commit_turns_left > 0:
            cand = {"tool": "battle_move", "slot": bp.committed_move_slot}
            if registry.validate(cand)[0]:
                bp.commit_turns_left -= 1
                self.log_chat("battle_plan", f"Executing BattlePlan commit: battle_move({bp.committed_move_slot}).")
                return self._finish_battle_action(state, pois, cand, story_sig, 0, 0.0)

        payload = self._build_battle_payload(state, [])
        payload["active_battle_plan"] = bp.to_dict()
        action, res = self.router.run_tactical_executor(payload, registry, temperature=0.15)
        if action is None:
            err = res.error or "Battle Executor returned no legal action."
            return {"step": self.step_count, "error": err}
        return self._finish_battle_action(state, pois, action, story_sig, res.latency_ms, res.tokens_per_sec)

    def _finish_battle_action(
        self,
        state: GameStateV2,
        pois: SemanticPOISet,
        action: Dict[str, Any],
        story_sig: str,
        ms: int,
        tps: float,
    ) -> Dict[str, Any]:
        self.diff_watcher.update_baseline(state)
        tool = str(action.get("tool") or "")
        self._last_battle_action_was_attack = False
        if tool == "battle_move" and state.party and state.battle:
            slot = int(action["slot"])
            aslot = state.battle.active_own_slots[0] if state.battle.active_own_slots else 1
            mon = state.party[max(0, min(len(state.party) - 1, aslot - 1))]
            if 1 <= slot <= len(mon.move_ids):
                mv = self.rom_ref.move_info(mon.move_ids[slot - 1])
                self._last_battle_action_was_attack = bool(mv and not mv.is_status)
        if tool == "battle_switch":
            self.diff_watcher.switches_this_enemy.append(int(action["slot"]))

        outcome = self.executor.execute(action, state, pois, story_sig)
        self._recent_actions.append(f"{outcome.tool}: {outcome.summary[:60]}")
        self.log_chat("battle_exec", f"{outcome.tool} -> {outcome.summary}", ms=ms, tps=tps)
        self._last_state = outcome.state
        self._write_snapshot()
        return {"step": self.step_count, "tool": outcome.tool, "summary": outcome.summary, "ok": outcome.ok}

    def _run_strategist(self, state: GameStateV2, pois: SemanticPOISet, trigger: str) -> None:
        payload = self._build_strategist_payload(state, pois, trigger)
        res = self.router.run_campaign_strategist(payload)
        if res.ok and res.data:
            self._apply_strategist_result(res.data, map_name=state.map_name)
            self.log_chat(
                "strategist",
                f"Goal: {self.goals.active.objective if self.goals.active else 'updated'}",
                detail=self.goals.last_analysis,
                ms=res.latency_ms,
                tps=res.tokens_per_sec,
                model=res.model,
                prompt_tokens=res.prompt_tokens,
                num_ctx=self.config.ollama_num_ctx,
                truncated=res.truncated,
            )

    def _run_recovery(self, state: GameStateV2, pois: SemanticPOISet) -> None:
        payload = self._build_strategist_payload(state, pois, trigger="v3_cycle_or_budget_recovery")
        payload["recent_actions"] = list(self._recent_actions)
        res = self.router.run_recovery_strategist(payload)
        if res.ok and res.data:
            if res.data.get("pop_top_goal") and len(self.goals.stack) > 1:
                self.goals.pop()
            npg = res.data.get("new_prep_goal")
            if isinstance(npg, dict) and npg.get("objective"):
                self.goals.set_level(
                    GoalItem(
                        level="L1_PREP",
                        kind=str(npg.get("kind") or "explore"),
                        objective=str(npg["objective"])[:220],
                        target_map=str(npg.get("target_map") or ""),
                        completion_condition=str(npg.get("completion_condition") or "custom"),
                        created_step=self.step_count,
                    )
                )
            if res.data.get("tactical_advice"):
                self.goals.tactical_advice = str(res.data["tactical_advice"])[:280]
            nops = res.data.get("notebook_ops")
            if isinstance(nops, dict):
                changes = self.memory.notebook.apply_ops(nops, location=state.map_name, step=self.step_count)
                if changes:
                    self.log_chat("memory", f"Notes: {', '.join(changes[:4])}")
            self.cycle.on_recovery_pivot()
            self.atlas.clear_working_edge_penalties()
            self.force_replan = False
            self.log_chat(
                "recovery",
                f"Recovery pivot: {res.data.get('root_cause', '')}",
                res.data.get("analysis", ""),
                res.latency_ms,
                res.tokens_per_sec,
                model=res.model,
                prompt_tokens=res.prompt_tokens,
                num_ctx=self.config.ollama_num_ctx,
                truncated=res.truncated,
            )

    def _write_snapshot(self) -> None:
        try:
            self.config.state_dir.mkdir(parents=True, exist_ok=True)
            out = self.config.state_dir / "game_snapshot.json"
            tmp = out.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.get_live_state(), indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, out)
        except OSError:
            pass

    def get_live_state(self) -> Dict[str, Any]:
        with self._lock:
            st = self._last_state
            return {
                "step": self.step_count,
                "paused": self.paused,
                "in_game": st.in_game if st else False,
                "in_battle": st.in_battle if st else False,
                "ui_screen": st.ui_screen if st else "BOOT",
                "map_name": st.map_name if st else "",
                "pos": [st.x, st.y] if st else [0, 0],
                "badges": st.progression.badges if st else [],
                "money": st.progression.money if st else 0,
                "party": [
                    {
                        "slot": p.slot,
                        "species_id": p.species_id,
                        "species": p.species,
                        "nickname": p.nickname,
                        "level": p.level,
                        "hp": p.hp,
                        "max_hp": p.max_hp,
                        "hp_pct": p.hp_pct,
                        "status": p.status_code,
                        "moves": [f"{m}({pp}/{mp})" for m, pp, mp in zip(p.moves, p.pp, p.max_pp) if m != "-"],
                    }
                    for p in (st.party if st else [])
                ],
                "goal_stack": self.goals.to_dict(),
                "roster_plan": self.roster.to_dict(),
                "battle_plan": self.battle_plan.to_dict() if self.battle_plan else None,
                "atlas_maps_discovered": len(self.atlas.maps),
                "remembered_trainers": len(self.memory.trainers),
                "recent_losses": self.memory.recent_losses(3),
                "chat": [c.to_dict() for c in list(self._chat_log)[-30:]],
            }
