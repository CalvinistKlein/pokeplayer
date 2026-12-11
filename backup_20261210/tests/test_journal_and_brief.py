"""Unit tests for RunJournal, state_snapshot, and fresh budgeted planner brief."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src import config
from src.ollama_brain import _est_tokens, build_planner_brief
from src.run_journal import FAIL_TTL_STEPS, HISTORY_MAX_CHARS, MAX_DONE, RunJournal
from src.state_snapshot import build_snapshot_dict, compact_for_llm, crop_ascii_9x9, write_snapshot


def _mon(slot: int, sid: int, sp: str, nick: str, lv: int, hp: int, mhp: int, status: int = 0):
    return SimpleNamespace(
        slot=slot,
        species_id=sid,
        species=sp,
        nickname=nick,
        level=lv,
        hp=hp,
        max_hp=mhp,
        hp_pct=int((hp / mhp) * 100) if mhp > 0 else 0,
        status=status,
        moves=["Tackle", "Bubble", "Tail Whip", "Withdraw"],
        pp=[35, 30, 30, 40],
    )


def _state(
    map_name: str = "PewterCity",
    x: int = 22,
    y: int = 13,
    in_battle: bool = False,
    money: int = 120,
    badges=None,
    key_items=None,
    has_pokedex: bool = True,
    party=None,
):
    return SimpleNamespace(
        in_game=True,
        in_battle=in_battle,
        battle_type="WILD" if in_battle else "",
        active_battle_slot=1,
        naming_screen_type="NONE",
        map_name=map_name,
        map_group=3,
        map_num=2,
        map_w=40,
        map_h=40,
        is_indoors=("_" in map_name),
        x=x,
        y=y,
        facing="DOWN",
        field_locked=False,
        walkable_dirs={"UP": True, "DOWN": True, "LEFT": True, "RIGHT": True},
        money=money,
        badges=list(badges or []),
        has_pokedex=has_pokedex,
        key_items=list(key_items or ["Town Map"]),
        bag_items=["Poke Ball x12", "Potion x2"],
        items_pocket=["Potion x2"],
        party=list(party if party is not None else [_mon(1, 7, "Squirtle", "Resistor", 12, 35, 35)]),
        enemy=None,
        dialogue="",
        warps=[{"x": 15, "y": 16, "to": "PewterCity_Gym"}, {"x": 17, "y": 25, "to": "PewterCity_PokemonCenter_1F"}],
        connections=[{"dir": "SOUTH", "to": "Route2", "target": [20, 39]}],
        active_triggers=[],
        nearby_npcs=[{"id": 1, "x": 18, "y": 15, "dist": 5, "kind": "npc"}],
        local_grid_ascii="\n".join(["............."] * 6 + ["......P......"] + ["............."] * 6),
    )


class TestJournalAndBrief(unittest.TestCase):
    def test_record_transition_no_duplicates_and_events(self):
        j = RunJournal()
        s0 = _state(map_name="Route2", money=100)
        tags0 = j.record_transition(None, s0, step=1)
        self.assertIn("seeded", tags0)
        done_count = len(j.done)

        # Repeated identical state produces 0 new entries
        self.assertEqual(j.record_transition(s0, s0, step=2), [])
        self.assertEqual(len(j.done), done_count)

        # Map change to PewterCity
        s1 = _state(map_name="PewterCity", money=100)
        tags1 = j.record_transition(s0, s1, step=3)
        self.assertIn("new_map", tags1)
        self.assertTrue(any("Reached PewterCity" in d for d in j.done))

        # Catch new Pokemon + Badge + Level up
        s2 = _state(
            map_name="PewterCity_Gym",
            money=500,
            badges=["Boulder"],
            party=[
                _mon(1, 7, "Squirtle", "Resistor", 13, 20, 38),
                _mon(2, 25, "Pikachu", "Diode", 5, 18, 18),
            ],
        )
        tags2 = j.record_transition(s1, s2, step=10)
        self.assertIn("gym_entered", tags2)
        self.assertIn("badge", tags2)
        self.assertIn("catch", tags2)
        self.assertIn("level_up", tags2)

        # Whiteout from battle into PokemonCenter
        s_battle = _state(
            map_name="PewterCity_Gym",
            in_battle=True,
            money=500,
            party=[_mon(1, 7, "Squirtle", "Resistor", 13, 0, 38)],
        )
        j.record_transition(s2, s_battle, step=11)
        s_center = _state(
            map_name="PewterCity_PokemonCenter_1F",
            in_battle=False,
            money=250,
            party=[_mon(1, 7, "Squirtle", "Resistor", 13, 38, 38)],
        )
        tags_wo = j.record_transition(s_battle, s_center, step=12)
        self.assertIn("whiteout", tags_wo)

    def test_compaction_bounds_500_events(self):
        j = RunJournal()
        prev = _state(map_name="Map_0")
        j.record_transition(None, prev, step=0)
        for i in range(1, 505):
            nxt = _state(map_name=f"Map_{i}", badges=[f"B{i % 8}"] if i % 40 == 0 else [])
            j.record_transition(prev, nxt, step=i)
            prev = nxt
        self.assertLessEqual(len(j.done), MAX_DONE)
        self.assertLessEqual(len(j.history_summary), HISTORY_MAX_CHARS)
        self.assertTrue(len(j.history_summary) > 0)

    def test_failure_dedup_and_ttl_expiry(self):
        j = RunJournal()
        j.record_failure("reject(enter_warp(17,25): party full HP)", "PewterCity", step=10)
        j.record_failure("reject(enter_warp(17,25): party full HP)", "PewterCity", step=12)
        j.record_failure("reject(enter_warp(17,25): party full HP)", "PewterCity", step=15)
        self.assertEqual(len(j.failed), 1)
        self.assertIn("x3", j.failed[0]["what"])

        # Advance past TTL -> failure expires
        j.prune_expired_failures(step=15 + FAIL_TTL_STEPS + 1)
        self.assertEqual(len(j.failed), 0)

    def test_objective_commitment_and_roundtrip(self):
        j = RunJournal(objective="Enter PewterCity_Gym and defeat Brock", objective_set_step=5, objective_attempts=1)
        # 'continue' without override keeps committed objective instead of flip-flopping
        committed = j.apply_planner_result(
            status="continue",
            proposed_objective="Go back to Route 2 and grind",
            milestone_id="00_pallet_to_parcel",
            note="Squirtle Lv12 ready",
            step=19,
            allow_override=False,
        )
        self.assertEqual(committed, "Enter PewterCity_Gym and defeat Brock")
        self.assertEqual(j.objective_attempts, 2)

        # 'done' adopts next objective and logs completion
        committed2 = j.apply_planner_result(
            status="done",
            proposed_objective="Head east to Route 3",
            milestone_id="02_mt_moon",
            note="Boulder Badge earned",
            step=30,
            allow_override=False,
        )
        self.assertEqual(committed2, "Head east to Route 3")
        self.assertEqual(j.objective_attempts, 1)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "journal.json"
            j.save(p)
            j2 = RunJournal.load(p)
            self.assertEqual(j2.objective, "Head east to Route 3")
            self.assertEqual(j2.notes, j.notes)
            self.assertEqual(j2.done, j.done)

    def test_snapshot_and_planner_brief_budget(self):
        party6 = [_mon(i + 1, 7 + i, f"Spec{i}", f"Nick{i}", 25, 60, 65) for i in range(6)]
        st = _state(party=party6)
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "game_snapshot.json"
            snap = write_snapshot(st, step=88, path=sp)
            self.assertTrue(sp.exists())
            loaded = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(len(loaded["party"]), 6)

        cropped = crop_ascii_9x9(st.local_grid_ascii)
        self.assertEqual(len(cropped.splitlines()), 9)
        self.assertEqual(len(cropped.splitlines()[0]), 9)

        comp = compact_for_llm(snap)
        self.assertEqual(len(comp["party"]), 6)
        self.assertEqual(comp["bag"]["Poke Ball"], 12)

        j = RunJournal(
            objective="Defeat Brock in Pewter Gym",
            objective_set_step=40,
            objective_attempts=3,
            done=[f"Completed step {i} on SomeLongMapName_{i} (step {i*5})" for i in range(20)],
            history_summary="X" * 390,
            failed=[{"what": f"reject(enter_warp({i},{i})): wall tile x4", "map": "PewterCity", "step": 80} for i in range(6)],
            notes=[f"Tactical note number {i} with details about trainers and doors" for i in range(5)],
        )
        subgoal_ctx = {
            "ultimate_goal": "Beat all 8 Kanto Gyms + Elite Four (0/8 badges). Current Milestone: Pewter Gym.",
            "active_subgoal": "Enter PewterCity_Gym and defeat Brock for the Boulder Badge.",
            "catching_allowed": True,
        }
        brief = build_planner_brief(
            state=st,
            snapshot=snap,
            journal=j,
            milestone={"id": "01_viridian_forest_to_brock", "title": "Pewter Gym"},
            subgoal_ctx=subgoal_ctx,
            trigger="backstop",
            loop_warning="Action repeated 3x without progress.",
            budget_tokens=config.PLANNER_PROMPT_BUDGET,
        )
        # Including ~220 system tokens, total stays strictly <= PLANNER_PROMPT_BUDGET
        self.assertLessEqual(_est_tokens(brief) + 220, config.PLANNER_PROMPT_BUDGET)

        # Also test aggressive trimming under tight 750-token budget
        tight = build_planner_brief(
            state=st,
            snapshot=snap,
            journal=j,
            milestone={"id": "01_viridian_forest_to_brock", "title": "Pewter Gym"},
            subgoal_ctx=subgoal_ctx,
            trigger="backstop",
            budget_tokens=750,
        )
        self.assertNotIn("notes", tight)
        self.assertNotIn("history", tight)


if __name__ == "__main__":
    unittest.main()
