"""Unit tests for model-driven battle/overworld control, obstacle detection, TTL blocked edges, and loop guards."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.agent_loop import AgentWorker
from src.gen3_battle import Gen3BattleEngine, MoveData, SpeciesStats
from src.leafgreen_ram import GameState, LeafGreenRAMReader
from src.ollama_brain import LLMResult, OllamaBrain, PlanState
from src.run_journal import RunJournal
from src.state_snapshot import build_snapshot_dict, compact_for_llm


def _mon(slot: int, sid: int, sp: str, lv: int, hp: int, mhp: int, moves=None, pp=None, status: int = 0):
    return SimpleNamespace(
        slot=slot,
        species_id=sid,
        species=sp,
        nickname=sp,
        level=lv,
        hp=hp,
        max_hp=mhp,
        hp_pct=int((hp / mhp) * 100) if mhp > 0 else 0,
        status=status,
        moves=list(moves or ["Tackle", "Bubble", "-", "-"]),
        pp=list(pp or [35, 30, 0, 0]),
    )


def _state(**overrides) -> GameState:
    defaults = dict(
        frame=0,
        in_game=True,
        in_battle=False,
        battle_type="NONE",
        field_locked=False,
        map_group=1,
        map_num=3,
        map_name="MtMoon_B2F",
        is_indoors=True,
        map_w=35,
        map_h=35,
        x=16,
        y=10,
        facing="UP",
        player_name="FGAR",
        rival_name="eWaste",
        has_pokedex=True,
        key_items=[],
        bag_items=["Poke Ball x5", "Potion x3", "Revive x1"],
        items_pocket=["Potion", "Revive"],
        money=3000,
        badges=["Boulder"],
        party=[
            _mon(1, 8, "Wartortle", 20, 60, 60, ["Tackle", "Bubble", "-", "-"], [15, 20, 0, 0]),
            _mon(2, 16, "Pidgey", 14, 0, 37, ["Tackle", "Gust", "-", "-"], [30, 30, 0, 0]),
            _mon(3, 11, "Metapod", 9, 16, 28, ["Harden", "-", "-", "-"], [30, 0, 0, 0]),
        ],
        enemy=None,
        dialogue="",
        local_grid_ascii="",
        walkable_dirs={"UP": True, "DOWN": True, "LEFT": True, "RIGHT": True},
        nearby_npcs=[],
        warps=[],
        ui_screen="OVERWORLD",
    )
    defaults.update(overrides)
    return GameState(**defaults)


class TestModelDrivenAgentAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.src = Path("src/agent_loop.py").read_text(encoding="utf-8")

    def test_no_hardcoded_decision_bypasses_in_agent_loop(self) -> None:
        # The LLM must make all battle, catching, mart, and party restructuring decisions
        self.assertNotIn("[BATTLE-FAST]", self.src)
        self.assertNotIn("[BATTLE-FALLBACK]", self.src)
        self.assertNotIn("[PC-SWAP]", self.src)
        self.assertNotIn("[MART-STOCK]", self.src)
        self.assertNotIn("[PARTY-SWAP]", self.src)
        self.assertNotIn("repeat_mix(", self.src)

    def test_evolution_guard_and_border_cooldown_present(self) -> None:
        self.assertIn('"evolv" not in dialogue_low', self.src)
        idx = self.src.index("# Prevent immediate border ping-pong")
        block = self.src[idx:idx + 500]
        self.assertNotIn('"tool": "enter_warp"', block)
        self.assertIn("Map ping-pong detected:", self.src)
        self.assertIn("_disabled_moves", self.src)

    def test_battle_validation_rejects_impossible_moves_cleanly(self) -> None:
        w = SimpleNamespace(_run_failed_in_battle=False, _disabled_moves=set(), _tile_walkable=AgentWorker._tile_walkable)
        validate = lambda st, t, a: AgentWorker._validate_action(w, st, t, a)

        st_trainer = _state(
            in_battle=True,
            battle_type="TRAINER",
            ui_screen="BATTLE_ACTION",
            active_battle_slot=1,
            enemy=_mon(1, 41, "Zubat", 9, 28, 28),
        )
        self.assertIn("reject(battle_run", validate(st_trainer, "battle_run", {}) or "")
        self.assertIn("reject(battle_catch", validate(st_trainer, "battle_catch", {}) or "")
        self.assertIn("reject(battle_switch(2)", validate(st_trainer, "battle_switch", {"slot": 2}) or "")
        self.assertIsNone(validate(st_trainer, "battle_switch", {"slot": 3}))
        self.assertIn("reject(battle_move(3)", validate(st_trainer, "battle_move", {"slot": 3}) or "")
        self.assertIsNone(validate(st_trainer, "battle_move", {"slot": 2}))

        st_wild = _state(
            in_battle=True,
            battle_type="WILD",
            ui_screen="BATTLE_ACTION",
            active_battle_slot=1,
            bag_items=[],
            enemy=_mon(1, 41, "Zubat", 9, 28, 28),
        )
        w._run_failed_in_battle = True
        self.assertIn("reject(battle_run", validate(st_wild, "battle_run", {}) or "")
        self.assertIn("reject(battle_catch", validate(st_wild, "battle_catch", {}) or "")

    def test_blocked_edges_ttl_expires_and_never_severs_permanently(self) -> None:
        w = SimpleNamespace(_blocked_edges={}, step_count=10)
        edge = ((13, 8), (13, 7))
        AgentWorker._add_blocked_edge(w, (1, 3), edge, ttl=15)
        self.assertIn(edge, AgentWorker._get_blocked_edges(w, (1, 3)))
        w.step_count = 30
        self.assertNotIn(edge, AgentWorker._get_blocked_edges(w, (1, 3)))

    def test_find_blocking_objects_detects_fossil_in_corridor(self) -> None:
        # 5x5 corridor where (2, 2) is the only passage between (2, 4) and (2, 0), blocked by a fossil
        grid = [
            0, 0, 0, 0, 0,
            1, 1, 0, 1, 1,
            1, 1, 0, 1, 1,
            1, 1, 0, 1, 1,
            0, 0, 0, 0, 0,
        ]
        reader = object.__new__(LeafGreenRAMReader)
        reader._is_walkable = lambda tiles, w, h, x, y: 0 <= x < w and 0 <= y < h and tiles[y * w + x] == 0
        reader._tile_behavior = lambda *args, **kwargs: 0

        st = _state(
            map_w=5, map_h=5, x=2, y=4,
            vmap_w=5, vmap_h=5, vmap_tiles=grid,
            nearby_npcs=[{"id": 1, "x": 2, "y": 2, "dist": 2, "kind": "fossil"}],
            warps=[{"x": 2, "y": 0, "to": "MtMoon_B1F"}],
        )
        self.assertEqual(reader.find_path(st, 2, 0, require_goal=True), [])
        blockers = reader.find_blocking_objects(st, 2, 0)
        self.assertEqual(blockers, [{"x": 2, "y": 2, "kind": "fossil"}])

    def test_battle_advisory_and_executor_prompt_include_matchup_and_party_tools(self) -> None:
        eng = object.__new__(Gen3BattleEngine)
        eng.moves_by_name = {
            "bubble": MoveData(145, "Bubble", 0, 20, 11, 100, 30, 0),
            "tackle": MoveData(33, "Tackle", 0, 35, 0, 95, 35, 0),
            "harden": MoveData(106, "Harden", 11, 0, 0, 0, 30, 0),
        }
        eng.species = {
            8: SpeciesStats(8, 59, 63, 80, 58, 65, 80, 11, 11),
            11: SpeciesStats(11, 50, 20, 55, 30, 25, 25, 6, 6),
            74: SpeciesStats(74, 40, 80, 100, 20, 30, 30, 5, 4),  # Geodude Rock/Ground
        }
        eng.type_chart = {(11, 5): 2.0, (11, 4): 2.0, (0, 5): 0.5}

        st = _state(
            in_battle=True,
            battle_type="WILD",
            ui_screen="BATTLE_ACTION",
            active_battle_slot=1,
            enemy=_mon(1, 74, "Geodude", 10, 30, 30),
        )
        adv = eng.build_battle_advisory(st.party, 1, st.enemy)
        self.assertEqual(len(adv["active_moves"]), 2)
        self.assertTrue(any("4x" in m["note"] for m in adv["active_moves"]))
        self.assertEqual(len(adv["healthy_bench"]), 1)

        brain = object.__new__(OllamaBrain)
        brain.planner_model = "gemma4:12b"
        brain.executor_model = "gemma4:12b"
        brain.milestones = [{"id": "02_mt_moon_to_cerulean", "title": "Mt. Moon", "steps": ["Pick fossil"]}]
        brain.milestones_by_id = {m["id"]: m for m in brain.milestones}
        brain.select_milestone = lambda state, cur: brain.milestones[0]
        captured = []

        def fake_chat(**kwargs):
            captured.append(kwargs)
            return LLMResult(model="gemma4:12b", data={"tool": "battle_move", "slot": 2}, latency_ms=10, tokens_per_sec=20.0, used_vision=False)

        brain._chat_json = fake_chat
        brain.run_executor(
            state=st,
            plan=PlanState(milestone_id="02_mt_moon_to_cerulean", objective="Traverse Mt. Moon"),
            map_memory={},
            recent_actions=[],
            stuck_count=0,
            battle_advisory=adv,
            run_failed=True,
        )
        payload = json.loads(captured[-1]["user_prompt"])
        self.assertIn("battle_advisory", payload)
        self.assertTrue(payload["run_failed"])
        self.assertIn("use_item", captured[-1]["system_prompt"])
        self.assertIn("CAVEMAN MODE", captured[-1]["system_prompt"])
        self.assertLessEqual(captured[-1]["num_predict"], 120)

        # Overworld executor exposes swap_party_lead and pc_swap tools
        st_ow = _state(in_battle=False, map_name="PewterCity_PokemonCenter_1F", pc_box_mons=[{"box": 1, "slot": 1, "species": "Geodude", "approx_lv": 9}])
        snap = build_snapshot_dict(st_ow)
        comp = compact_for_llm(snap)
        self.assertIn("pc_box_1", comp)
        self.assertIn("party_summary", comp)
        brain.run_executor(
            state=st_ow,
            plan=PlanState(milestone_id="02_mt_moon_to_cerulean", objective="Heal and swap party"),
            map_memory={},
            recent_actions=[],
            stuck_count=0,
            snapshot=snap,
        )
        self.assertIn("swap_party_lead", captured[-1]["system_prompt"])
        self.assertIn("pc_swap", captured[-1]["system_prompt"])
        self.assertIn("CAVEMAN MODE", captured[-1]["system_prompt"])

    def test_objective_auto_clear_and_unlock_after_3_attempts(self) -> None:
        j = RunJournal(objective="Exit Pewter City east onto Route 3")
        prev = SimpleNamespace(in_game=True, in_battle=False, map_name="PewterCity", badges=[], key_items=[], has_pokedex=True, money=100, party=[])
        cur = SimpleNamespace(in_game=True, in_battle=False, map_name="Route3", badges=[], key_items=[], has_pokedex=True, money=100, party=[])
        j.record_transition(prev, cur, step=10)
        self.assertEqual(j.objective, "")

        j2 = RunJournal(objective="Old stuck objective", objective_attempts=3)
        j2.apply_planner_result("continue", "New objective", "02_mt_moon_to_cerulean", "", step=100, allow_override=False)
        self.assertEqual(j2.objective, "New objective")

    def test_move_party_menu_cursor_ram_verified(self) -> None:
        # Simulate Gen 3 Party Menu starting at slot 0 (left), moving to slot 6 (index 5)
        pos = [0]
        def fake_press(btn, **kwargs):
            if btn == "RIGHT" and pos[0] == 0:
                pos[0] = 1
            elif btn == "LEFT" and 1 <= pos[0] <= 5:
                pos[0] = 0
            elif btn == "DOWN":
                pos[0] = (pos[0] + 1) % 8
            elif btn == "UP":
                pos[0] = 5 if pos[0] >= 6 else max(0, pos[0] - 1)
        w = SimpleNamespace(
            client=SimpleNamespace(press_button=fake_press, wait_until_idle=lambda *a: None),
            reader=SimpleNamespace(read_state=lambda: SimpleNamespace(party_menu_slot=pos[0])),
        )
        ok = AgentWorker._move_party_menu_cursor(w, 6)
        self.assertTrue(ok)
        self.assertEqual(pos[0], 5)
        ok0 = AgentWorker._move_party_menu_cursor(w, 1)
        self.assertTrue(ok0)
        self.assertEqual(pos[0], 0)

    def test_split_map_routes_and_indoor_exit_never_bounce_locked(self) -> None:
        from src.world_memory import WorldMemory
        wm = object.__new__(WorldMemory)
        wm.maps = {
            "g3:m22": {
                "name": "Route4",
                "visited": [],
                "connections": {"EAST": {"to": "CeruleanCity"}, "SOUTH": {"to": "Route3"}},
                "warps": {
                    "12,5": {"x": 12, "y": 5, "to": "Route4_PokemonCenter_1F", "failed": False},
                    "18,5": {"x": 18, "y": 5, "to": "MtMoon_1F", "failed": False},
                },
            },
            "g1:m1": {
                "name": "MtMoon_1F",
                "visited": [],
                "connections": {},
                "warps": {"5,6": {"x": 5, "y": 6, "to": "CeruleanCity", "failed": False}},
            },
        }
        wm._visited_sets = {}
        wm._bounce_locks = {}
        wm._last_exited_map = ""

        # On West Route4, EAST border is NOT reachable; CeruleanCity must route via MtMoon_1F, NOT go_to_exit(EAST)!
        routes = wm.find_map_routes(
            "Route4",
            max_depth=4,
            reachable_exit_dirs={"SOUTH"},
            reachable_warp_coords={(12, 5), (18, 5)},
        )
        self.assertEqual(routes.get("CeruleanCity"), "enter_warp(18,5->MtMoon_1F)")

        # Entering an indoor building must NOT bounce-lock its sole outdoor exit doormat
        prev_out = _state(map_group=3, map_num=22, map_name="Route4", is_indoors=False, x=12, y=5)
        cur_in = _state(
            map_group=5, map_num=4, map_name="Route4_PokemonCenter_1F", is_indoors=True, x=7, y=8,
            warps=[{"x": 7, "y": 8, "to": "Route4"}],
        )
        wm._last_state = prev_out
        fake_reader = SimpleNamespace(_is_walkable=lambda *a: True)
        wm.observe(cur_in, fake_reader, step=10, last_dir="UP")
        self.assertFalse(wm.is_bounce_locked(5, 4, 7, 8, step=10))

    def test_go_to_exit_never_silently_flips_direction(self) -> None:
        from tests.test_pathfinding_and_repeat import make_mock_worker
        reader = object.__new__(LeafGreenRAMReader)
        reader._is_walkable = lambda *a: True
        w = make_mock_worker(reader)
        # Route4 with only SOUTH connection; asking NORTH must reject, NEVER silently walk SOUTH!
        st = _state(
            map_group=3, map_num=22, map_name="Route4", is_indoors=False, x=12, y=19,
            connections=[{"dir": "SOUTH", "to": "Route3", "target": [12, 19]}],
        )
        targets = {
            "exits": [{"dir": "SOUTH", "to": "Route3", "target": [12, 19], "steps": 0}],
            "warps": [{"x": 19, "y": 5, "to": "MtMoon_1F", "just_exited_cooldown": False}],
        }
        res = w._execute_tool(st, {"tool": "go_to_exit", "direction": "NORTH"}, targets)
        self.assertIn("reject(go_to_exit(NORTH)", res)
        self.assertIn("MtMoon_1F", res)
        w.client.press_button.assert_not_called()

    def test_step_sequence_uses_exact_one_tile_walk_timing(self) -> None:
        # Running Shoes (run=True) with hold>=12 overshoots 2 tiles/step and breaks A*; must use run=False
        self.assertIn("press_button(d, hold_frames=12, release_frames=4, run=False)", self.src)

    def test_web_ui_and_stream_badges_present(self) -> None:
        ws = Path("src/web_stream.py").read_text(encoding="utf-8")
        self.assertIn("bdg-wrap", ws)
        self.assertIn("Badges ({len(earned)}/8)", ws)
        wu = Path("src/web_ui.py").read_text(encoding="utf-8")
        self.assertIn("renderPartyAndBadges", wu)
        self.assertIn("partyPanel", wu)
        self.assertIn("badgeBar", wu)

    def test_start_menu_never_converts_movement_to_press_a(self) -> None:
        from tests.test_pathfinding_and_repeat import make_mock_worker
        reader = object.__new__(LeafGreenRAMReader)
        reader._is_walkable = lambda *a: True
        w = make_mock_worker(reader)
        st = _state(field_locked=True, ui_screen="START_MENU", dialogue="")
        reader.read_state = lambda: _state(field_locked=False, ui_screen="OVERWORLD", dialogue="")
        res = w._execute_tool(st, {"tool": "walk_to", "x": 15, "y": 10}, {"warps": [], "exits": []})
        self.assertIn("press(B", res)
        pressed_btns = [call.args[0] for call in w.client.press_button.call_args_list]
        self.assertNotIn("A", pressed_btns)
        self.assertIn("B", pressed_btns)

    def test_chamber_aware_routing_detects_mt_moon_dead_end(self) -> None:
        from src.world_memory import WorldMemory
        wm = object.__new__(WorldMemory)
        wm.maps = {
            "g1:m1": {
                "name": "MtMoon_1F",
                "connections": {},
                "warps": {
                    "31,16": {"x": 31, "y": 16, "to": "MtMoon_B1F", "verified_to": "MtMoon_B1F", "dest_pos": [43, 21], "visits": 5, "failed": False},
                    "5,6": {"x": 5, "y": 6, "to": "MtMoon_B1F", "verified_to": "MtMoon_B1F", "dest_pos": [3, 3], "visits": 5, "failed": False},
                    "18,37": {"x": 18, "y": 37, "to": "Route4", "verified_to": "Route4", "dest_pos": [19, 5], "visits": 5, "failed": False},
                },
                "portal_groups": [["warp:5,6", "warp:18,37", "warp:31,16"]],
            },
            "g1:m2": {
                "name": "MtMoon_B1F",
                "connections": {},
                "warps": {
                    "43,21": {"x": 43, "y": 21, "to": "MtMoon_1F", "verified_to": "MtMoon_1F", "dest_pos": [31, 16], "visits": 5, "failed": False},
                    "26,36": {"x": 26, "y": 36, "to": "MtMoon_B2F", "verified_to": "MtMoon_B2F", "dest_pos": [17, 31], "visits": 20, "failed": False},
                    "3,3": {"x": 3, "y": 3, "to": "MtMoon_1F", "verified_to": "MtMoon_1F", "dest_pos": [5, 6], "visits": 5, "failed": False},
                    "17,5": {"x": 17, "y": 5, "to": "MtMoon_B2F", "verified_to": "MtMoon_B2F", "dest_pos": [31, 11], "visits": 5, "failed": False},
                    "39,4": {"x": 39, "y": 4, "to": "MtMoon_B2F", "verified_to": None, "dest_pos": None, "visits": 0, "failed": False},
                    "45,4": {"x": 45, "y": 4, "to": "Route4", "verified_to": None, "dest_pos": None, "visits": 0, "failed": False},
                },
                "portal_groups": [["warp:26,36", "warp:43,21"], ["warp:3,3", "warp:17,5"]],
            },
            "g1:m3": {
                "name": "MtMoon_B2F",
                "connections": {},
                "warps": {
                    "17,31": {"x": 17, "y": 31, "to": "MtMoon_B1F", "verified_to": "MtMoon_B1F", "dest_pos": [26, 36], "visits": 20, "failed": False},
                    "31,11": {"x": 31, "y": 11, "to": "MtMoon_B1F", "verified_to": "MtMoon_B1F", "dest_pos": [17, 5], "visits": 5, "failed": False},
                    "5,10": {"x": 5, "y": 10, "to": "MtMoon_B1F", "verified_to": None, "dest_pos": None, "visits": 0, "failed": False},
                },
                "portal_groups": [["warp:17,31"], ["warp:31,11", "warp:5,10"]],
            },
            "g3:m22": {
                "name": "Route4",
                "connections": {"EAST": {"to": "CeruleanCity"}, "SOUTH": {"to": "Route3"}},
                "warps": {
                    "19,5": {"x": 19, "y": 5, "to": "MtMoon_1F", "verified_to": "MtMoon_1F", "dest_pos": [18, 37], "visits": 5, "failed": False},
                    "32,5": {"x": 32, "y": 5, "to": "MtMoon_B1F", "verified_to": None, "dest_pos": None, "visits": 0, "failed": False},
                },
                "portal_groups": [["exit:SOUTH", "warp:19,5"]],
            },
        }
        wm._visited_sets = {}
        wm._bounce_locks = {}
        wm._last_exited_map = ""

        # SE dead-end ladder (26,36) lands in 1-warp B2F chamber (17,31) -> flagged dead_end!
        self.assertTrue(wm._warp_lands_in_dead_end(wm.maps["g1:m2"]["warps"]["26,36"]))
        self.assertFalse(wm._warp_lands_in_dead_end(wm.maps["g1:m2"]["warps"]["17,5"]))

        # From SE MtMoon_B1F (43,21)/(26,36), route to CeruleanCity MUST go back up (43,21) -> MtMoon_1F, NOT into dead-end (26,36)!
        routes = wm.find_map_routes(
            "MtMoon_B1F",
            max_depth=6,
            reachable_exit_dirs=set(),
            reachable_warp_coords={(43, 21), (26, 36)},
        )
        self.assertEqual(routes.get("Route4"), "enter_warp(43,21->MtMoon_1F)")
        self.assertEqual(routes.get("CeruleanCity"), "enter_warp(43,21->MtMoon_1F)")

    def test_compact_warps_preserve_visits_and_dead_end(self) -> None:
        st = _state(map_name="MtMoon_B2F")
        targets = {
            "warps": [
                {"x": 5, "y": 10, "to": "MtMoon_B1F", "visits": 0, "steps": 14},
                {"x": 17, "y": 31, "to": "MtMoon_B1F", "visits": 39, "dest_pos": [26, 36], "dead_end": True, "steps": 2},
            ]
        }
        snap = build_snapshot_dict(st, targets=targets)
        comp = compact_for_llm(snap)
        self.assertEqual(comp["warps"][0]["visits"], 0)
        self.assertTrue(comp["warps"][0]["unvisited"])
        self.assertEqual(comp["warps"][1]["visits"], 39)
        self.assertTrue(comp["warps"][1]["dead_end"])
        self.assertEqual(comp["warps"][1]["dest_pos"], [26, 36])

    def test_battle_plan_continuation_and_safety_interrupts(self) -> None:
        w = SimpleNamespace(
            _battle_plan={
                "move_slot": 2,
                "repeat_until": "ko",
                "enemy_id": 41,
                "enemy_slot": 1,
                "active_slot": 1,
                "prev_active_hp": 60,
                "prev_active_status": 0,
                "prev_enemy_hp": 30,
                "zero_dmg_turns": 0,
                "turns_used": 1,
            },
            _disabled_moves=set(),
            _is_battle_choice_prompt=AgentWorker._is_battle_choice_prompt,
        )
        # Safe follow-up turn: enemy took damage, active healthy -> continues without LLM!
        st_ok = _state(
            in_battle=True, ui_screen="BATTLE_ACTION", active_battle_slot=1, enemy_battle_slot=1,
            dialogue="What will WARTORTLE do?",
            party=[_mon(1, 8, "Wartortle", 20, 52, 60, ["Tackle", "Bubble", "-", "-"], [15, 19, 0, 0])],
            enemy=_mon(1, 41, "Zubat", 9, 15, 30),
        )
        nxt = AgentWorker._check_battle_plan_continuation(w, st_ok)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["slot"], 2)

        # Interrupt 1: active HP drops < 35% -> stops plan and consults LLM
        st_low = _state(
            in_battle=True, ui_screen="BATTLE_ACTION", active_battle_slot=1, enemy_battle_slot=1,
            party=[_mon(1, 8, "Wartortle", 20, 18, 60, ["Tackle", "Bubble", "-", "-"], [15, 18, 0, 0])],
            enemy=_mon(1, 41, "Zubat", 9, 8, 30),
        )
        self.assertIsNone(AgentWorker._check_battle_plan_continuation(w, st_low))
        self.assertIsNone(w._battle_plan)

        # Interrupt 2: half_hp mode stops when enemy <= 50% HP so LLM can catch!
        w._battle_plan = {
            "move_slot": 1, "repeat_until": "half_hp", "enemy_id": 41, "enemy_slot": 1,
            "active_slot": 1, "prev_active_hp": 60, "prev_active_status": 0,
            "prev_enemy_hp": 30, "zero_dmg_turns": 0, "turns_used": 1,
        }
        st_half = _state(
            in_battle=True, ui_screen="BATTLE_ACTION", active_battle_slot=1, enemy_battle_slot=1,
            party=[_mon(1, 8, "Wartortle", 20, 55, 60)],
            enemy=_mon(1, 41, "Zubat", 9, 12, 30),
        )
        self.assertIsNone(AgentWorker._check_battle_plan_continuation(w, st_half))

    def test_battle_switch_ping_pong_rejected_when_healthy_allowed_when_critical(self) -> None:
        w = SimpleNamespace(
            _run_failed_in_battle=False,
            _disabled_moves=set(),
            _battle_switches_by_enemy={(41, 1): [3]},
            _tile_walkable=AgentWorker._tile_walkable,
        )
        st_healthy = _state(
            in_battle=True, battle_type="WILD", ui_screen="BATTLE_ACTION", active_battle_slot=1, enemy_battle_slot=1,
            enemy=_mon(1, 41, "Zubat", 9, 28, 28),
        )
        self.assertIn("reject(battle_switch(3)", AgentWorker._validate_action(w, st_healthy, "battle_switch", {"slot": 3}) or "")

        # When active mon is critically low (<30% HP), emergency switch IS allowed!
        st_crit = _state(
            in_battle=True, battle_type="WILD", ui_screen="BATTLE_ACTION", active_battle_slot=1, enemy_battle_slot=1,
            party=[
                _mon(1, 8, "Wartortle", 20, 10, 60),
                _mon(2, 16, "Pidgey", 14, 0, 37),
                _mon(3, 11, "Metapod", 9, 28, 28),
            ],
            enemy=_mon(1, 41, "Zubat", 9, 28, 28),
        )
        self.assertIsNone(AgentWorker._validate_action(w, st_crit, "battle_switch", {"slot": 3}))

        # When active mon has ZERO damaging moves (e.g. Harden-only Metapod), switching IS ALWAYS allowed!
        w._battle_switches_by_enemy = {(41, 1): [2]}
        st_harden = _state(
            in_battle=True, battle_type="WILD", ui_screen="BATTLE_ACTION", active_battle_slot=3, enemy_battle_slot=1,
            party=[
                _mon(1, 8, "Wartortle", 20, 0, 60),
                _mon(2, 12, "Butterfree", 14, 7, 41, ["Tackle", "String Shot", "-", "-"], [20, 30, 0, 0]),
                _mon(3, 11, "Metapod", 9, 20, 28, ["Harden", "-", "-", "-"], [29, 0, 0, 0]),
            ],
            enemy=_mon(1, 41, "Zubat", 9, 28, 28),
        )
        self.assertIsNone(AgentWorker._validate_action(w, st_harden, "battle_switch", {"slot": 2}))

    def test_journal_catch_debounce_ignores_menu_flicker(self) -> None:
        j = RunJournal()
        p_full = [_mon(1, 8, "Wartortle", 31, 90, 90), _mon(2, 13, "Weedle", 5, 19, 19)]
        p_flicker = [_mon(1, 8, "Wartortle", 31, 90, 90)]
        st1 = _state(party=p_full, ui_screen="OVERWORLD")
        j.seed_from_state(st1, step=1)
        # Menu flicker drops Weedle then restores it -> must NOT log "Caught Weedle"!
        st2 = _state(party=p_flicker, ui_screen="PARTY_MENU")
        j.record_transition(st1, st2, step=2)
        st3 = _state(party=p_full, ui_screen="OVERWORLD")
        tags = j.record_transition(st2, st3, step=3)
        self.assertNotIn("catch", tags)
        self.assertFalse(any("Caught Weedle" in d for d in j.done))

        # Genuinely catching a brand-new Zubat DOES log!
        p_new = p_full + [_mon(3, 41, "Zubat", 8, 25, 25)]
        st4 = _state(party=p_new, ui_screen="OVERWORLD")
        tags2 = j.record_transition(st3, st4, step=4)
        self.assertIn("catch", tags2)
        self.assertTrue(any("Caught Zubat" in d for d in j.done))


if __name__ == "__main__":
    unittest.main()
