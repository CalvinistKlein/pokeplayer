"""Living BattlePlan state object and BattleDiffWatcher invalidation detector.

Strictly zero hardcoded battle overrides: BattleDiffWatcher NEVER selects a move or forces
an action. It solely detects meaningful tactical state changes so the Battle Tactician LLM
updates its BattlePlan when new information arrives or assumptions break.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .memory_v3 import BattleIntelEvent
from .ram_decoder import GameStateV2


@dataclass
class BattlePlan:
    """Explicit LLM-authored battle strategy updated dynamically as the fight unfolds."""

    battle_id: str
    revision: int = 1
    thought_summary: str = ""
    goal: str = "win_conserving_hp"  # win_conserving_hp | sweep_setup | switch_train | weaken_and_catch | escape_safely
    enemy_assessment: str = ""
    matchup_assignments: Dict[str, str] = field(default_factory=dict)
    heal_below_hp_pct: int = 35
    cure_status_or_confusion: bool = True
    preserve_slots: List[int] = field(default_factory=list)
    want_catch: bool = False
    catch_hp_threshold_pct: int = 40
    turn_directive: str = ""
    # Optional LLM-declared commitment (ONLY set when LLM explicitly chooses it; never forced)
    committed_move_slot: Optional[int] = None
    commit_until: str = "once"  # once | ko | catch_hp
    commit_turns_left: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "battle_id": self.battle_id,
            "revision": self.revision,
            "thought_summary": self.thought_summary,
            "goal": self.goal,
            "enemy_assessment": self.enemy_assessment,
            "matchup_assignments": dict(self.matchup_assignments),
            "resource_policy": {
                "heal_below_hp_pct": self.heal_below_hp_pct,
                "cure_status_or_confusion": self.cure_status_or_confusion,
                "preserve_slots": list(self.preserve_slots),
            },
            "catch_policy": {
                "want_catch": self.want_catch,
                "catch_hp_threshold_pct": self.catch_hp_threshold_pct,
            },
            "turn_directive": self.turn_directive,
            "commit": {
                "move_slot": self.committed_move_slot,
                "until": self.commit_until,
                "turns_left": self.commit_turns_left,
            },
        }

    @classmethod
    def from_llm_dict(cls, battle_id: str, data: Dict[str, Any], prev_revision: int = 0) -> "BattlePlan":
        rp = data.get("resource_policy") or {}
        cp = data.get("catch_policy") or {}
        cm = data.get("commit") or {}
        raw_slot = cm.get("move_slot")
        return cls(
            battle_id=battle_id,
            revision=prev_revision + 1,
            thought_summary=str(data.get("analysis") or data.get("thought_summary") or "")[:360],
            goal=str(data.get("goal") or "win_conserving_hp"),
            enemy_assessment=str(data.get("enemy_assessment") or "")[:240],
            matchup_assignments=dict(data.get("matchup_assignments") or {}),
            heal_below_hp_pct=int(rp.get("heal_below_hp_pct", 35) or 35),
            cure_status_or_confusion=bool(rp.get("cure_status_or_confusion", True)),
            preserve_slots=[int(s) for s in (rp.get("preserve_slots") or []) if isinstance(s, int)],
            want_catch=bool(cp.get("want_catch", False)),
            catch_hp_threshold_pct=int(cp.get("catch_hp_threshold_pct", 40) or 40),
            turn_directive=str(data.get("turn_directive") or "")[:260],
            committed_move_slot=int(raw_slot) if isinstance(raw_slot, int) and 1 <= raw_slot <= 4 else None,
            commit_until=str(cm.get("until") or "once"),
            commit_turns_left=int(cm.get("max_turns", 0) or 0),
        )


@dataclass
class _TurnBaseline:
    enemy_sig: Tuple[Tuple[int, int], ...]
    enemy_hp_pcts: Tuple[int, ...]
    enemy_statuses: Tuple[str, ...]
    enemy_stages: Dict[str, int]
    enemy_volatiles: Tuple[str, ...]
    own_slot: int
    own_hp_pct: int
    own_status: str
    own_stages: Dict[str, int]
    own_volatiles: Tuple[str, ...]
    weather: str
    own_screens: Tuple[str, ...]
    enemy_screens: Tuple[str, ...]
    enemy_alive_balls: int


class BattleDiffWatcher:
    """Detects tactical deltas requiring Battle Tactician plan revision (zero forced actions)."""

    def __init__(self) -> None:
        self._baseline: Optional[_TurnBaseline] = None
        self.turns_without_enemy_progress: int = 0
        self.switches_this_enemy: List[int] = []

    def reset(self) -> None:
        self._baseline = None
        self.turns_without_enemy_progress = 0
        self.switches_this_enemy = []

    def _snapshot(self, state: GameStateV2) -> Optional[_TurnBaseline]:
        if not state.in_battle or state.battle is None or not state.battle.visible_enemies or not state.party:
            return None
        b = state.battle
        own_slot = b.active_own_slots[0] if b.active_own_slots else 1
        own_mon = state.party[max(0, min(len(state.party) - 1, own_slot - 1))]
        live_own = b.own_battlers[0] if b.own_battlers else None
        e0 = b.visible_enemies[0]
        return _TurnBaseline(
            enemy_sig=tuple((e.species_id, e.level) for e in b.visible_enemies),
            enemy_hp_pcts=tuple(e.hp_pct for e in b.visible_enemies),
            enemy_statuses=tuple(e.status_code for e in b.visible_enemies),
            enemy_stages=dict(e0.visible_stat_stages),
            enemy_volatiles=tuple(sorted(e0.visible_volatiles)),
            own_slot=own_slot,
            own_hp_pct=own_mon.hp_pct,
            own_status=own_mon.status_code,
            own_stages=dict(live_own.stat_stages) if live_own else {},
            own_volatiles=tuple(sorted(live_own.volatiles)) if live_own else (),
            weather=b.weather,
            own_screens=tuple(sorted(b.own_side_screens)),
            enemy_screens=tuple(sorted(b.enemy_side_screens)),
            enemy_alive_balls=b.enemy_hud.alive_balls,
        )

    def check_revision_triggers(
        self,
        state: GameStateV2,
        plan: Optional[BattlePlan],
        intel_events: List[BattleIntelEvent],
        last_action_was_attack: bool = False,
    ) -> List[str]:
        """Return list of factual reasons the BattlePlan must be created or revised."""
        triggers: List[str] = []
        if plan is None:
            triggers.append("battle_start_no_plan")

        cur = self._snapshot(state)
        if cur is None:
            return triggers

        if state.ui_screen == "PARTY_MENU":
            triggers.append("party_menu_switch_decision")
        elif state.ui_screen == "MOVE_LEARN":
            triggers.append("move_learn_decision")

        # Newly observed opponent moves, abilities, items, or Trainer Potions
        for ev in intel_events:
            triggers.append(f"new_intel:{ev.kind}:{ev.species}:{ev.detail}")

        prev = self._baseline
        if prev is not None:
            if cur.enemy_sig != prev.enemy_sig or cur.enemy_alive_balls != prev.enemy_alive_balls:
                triggers.append("opponent_switched_or_fainted")
                self.turns_without_enemy_progress = 0
                self.switches_this_enemy = []

            if cur.own_slot != prev.own_slot:
                triggers.append("own_active_slot_changed")
            if cur.own_hp_pct <= 0:
                triggers.append("own_active_fainted")
            elif prev.own_hp_pct - cur.own_hp_pct >= 30:
                triggers.append(f"unexpected_heavy_damage:{prev.own_hp_pct}%->{cur.own_hp_pct}%")
            if plan is not None and cur.own_hp_pct <= plan.heal_below_hp_pct:
                triggers.append(f"hp_below_plan_threshold:{cur.own_hp_pct}%<={plan.heal_below_hp_pct}%")

            if cur.own_status != prev.own_status and cur.own_status != "OK":
                triggers.append(f"own_new_status:{cur.own_status}")
            new_own_vol = set(cur.own_volatiles) - set(prev.own_volatiles)
            if new_own_vol:
                triggers.append(f"own_new_volatile:{','.join(sorted(new_own_vol))}")

            if cur.own_stages != prev.own_stages:
                triggers.append("own_stat_stage_changed")
            if cur.enemy_stages != prev.enemy_stages:
                triggers.append("enemy_stat_stage_changed")
            if cur.enemy_volatiles != prev.enemy_volatiles:
                triggers.append("enemy_volatile_changed")
            if cur.weather != prev.weather:
                triggers.append(f"weather_changed:{cur.weather}")
            if cur.own_screens != prev.own_screens or cur.enemy_screens != prev.enemy_screens:
                triggers.append("screens_changed")

            # Enemy healed (Hyper Potion / Full Restore / Recover)
            if len(cur.enemy_hp_pcts) == len(prev.enemy_hp_pcts):
                if any(c > p + 5 for c, p in zip(cur.enemy_hp_pcts, prev.enemy_hp_pcts)):
                    triggers.append("enemy_healed")

                enemy_hp_dropped = any(c < p for c, p in zip(cur.enemy_hp_pcts, prev.enemy_hp_pcts))
                enemy_status_added = cur.enemy_statuses != prev.enemy_statuses
                if enemy_hp_dropped or enemy_status_added:
                    self.turns_without_enemy_progress = 0
                else:
                    self.turns_without_enemy_progress += 1
                    # Immediate 1-turn unexpected 0-damage interrupt (fixes v1's 2-turn immunity lag!)
                    if last_action_was_attack:
                        triggers.append("attack_dealt_zero_damage")
                    # Explicit battle stall detector (fixes v1's 30-turn Harden PP stall!)
                    if self.turns_without_enemy_progress >= 4:
                        triggers.append(f"battle_stall:{self.turns_without_enemy_progress}_turns_no_progress")

            # Catch threshold crossed
            if plan is not None and plan.want_catch and cur.enemy_hp_pcts:
                if cur.enemy_hp_pcts[0] <= plan.catch_hp_threshold_pct:
                    triggers.append(f"catch_hp_reached:{cur.enemy_hp_pcts[0]}%")

        # Check active mon 0 PP / disabled on committed move
        if plan is not None and plan.committed_move_slot is not None and state.party:
            mon = state.party[max(0, min(len(state.party) - 1, cur.own_slot - 1))]
            idx = plan.committed_move_slot - 1
            if idx >= len(mon.pp) or mon.pp[idx] <= 0:
                triggers.append("committed_move_out_of_pp")
            live = state.battle.own_battlers[0] if state.battle and state.battle.own_battlers else None
            if live and idx < len(mon.move_ids) and live.disabled_move_id == mon.move_ids[idx]:
                triggers.append("committed_move_disabled")

        return triggers

    def update_baseline(self, state: GameStateV2) -> None:
        self._baseline = self._snapshot(state)
