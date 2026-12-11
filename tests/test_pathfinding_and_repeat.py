"""Unit tests for blocked-edge A* pathfinding and escalator/repeat-action recovery."""

import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.leafgreen_ram import GameState, LeafGreenRAMReader
from src.agent_loop import AgentWorker
from src.ollama_brain import LLMResult, OllamaBrain, PlanState


def make_grid_vmap(w: int, h: int, blocked: set[tuple[int, int]] | None = None) -> list[int]:
    """Build a flat VMap grid where walkable tiles are 0 and blocked tiles are 1."""
    blocked = blocked or set()
    return [1 if (x, y) in blocked else 0 for y in range(h) for x in range(w)]


def make_state(**overrides) -> GameState:
    """Create a minimal GameState for unit tests."""
    # Block (0, 6) like the real Pokemon Center 2F escalator wall
    vmap = overrides.pop("vmap_tiles", make_grid_vmap(6, 8, blocked={(0, 6)}))
    defaults = dict(
        frame=0,
        in_game=True,
        in_battle=False,
        battle_type="NONE",
        field_locked=False,
        map_group=5,
        map_num=5,
        map_name="ViridianCity_PokemonCenter_2F",
        is_indoors=True,
        map_w=6,
        map_h=8,
        x=1,
        y=5,
        facing="DOWN",
        player_name="Hugo",
        rival_name="Clank",
        has_pokedex=True,
        key_items=[],
        bag_items=[],
        money=3000,
        badges=[],
        party=[],
        enemy=None,
        dialogue="",
        local_grid_ascii="",
        walkable_dirs={"UP": True, "DOWN": True, "LEFT": True, "RIGHT": True},
        nearby_npcs=[],
        warps=[{"x": 1, "y": 6, "to": "ViridianCity_PokemonCenter_1F"}],
        vmap_w=6,
        vmap_h=8,
        vmap_tiles=vmap,
    )
    defaults.update(overrides)
    return GameState(**defaults)


def make_mock_worker(reader: LeafGreenRAMReader) -> SimpleNamespace:
    """Create a lightweight worker double with bound AgentWorker navigation methods."""
    w = SimpleNamespace(
        step_count=1,
        _last_move_dir="",
        _recent_events=[],
        _warp_attempts={},
        _blocked_edges={},
        state_updated=MagicMock(),
        plan=SimpleNamespace(objective="Descend to 1F"),
        reader=reader,
        client=MagicMock(),
        memory=MagicMock(),
    )
    w.memory.get_forbidden_warps.return_value = set()
    w.memory.is_bounce_locked.return_value = False
    w._edge_weights = {}
    w._validate_action = lambda *args, **kwargs: None
    w._emit_hud_state = lambda *args, **kwargs: None
    w._tile_walkable = lambda *args, **kwargs: AgentWorker._tile_walkable(w, *args, **kwargs)
    w._next_route_action = lambda *args, **kwargs: None
    w._run_step_sequence = lambda *args, **kwargs: AgentWorker._run_step_sequence(w, *args, **kwargs)
    w._execute_tool = lambda *args, **kwargs: AgentWorker._execute_tool(w, *args, **kwargs)
    return w


class TestPathfindingAndRepeat(unittest.TestCase):
    def _make_reader(self) -> LeafGreenRAMReader:
        reader = object.__new__(LeafGreenRAMReader)
        reader._is_walkable = lambda tiles, w, h, x, y: (
            0 <= x < w and 0 <= y < h and tiles[y * w + x] == 0
        )
        reader._tile_behavior = lambda *args, **kwargs: 0
        return reader

    def test_find_path_respects_blocked_edges_for_escalator(self):
        reader = self._make_reader()
        state = make_state(x=1, y=5)

        naive = reader.find_path(state, 1, 6, avoid_warps=True)
        self.assertEqual(naive, ["DOWN"])

        rerouted = reader.find_path(
            state, 1, 6, avoid_warps=True, blocked_edges={((1, 5), (1, 6))}
        )
        self.assertEqual(rerouted, ["RIGHT", "DOWN", "LEFT"])

    def test_enter_warp_uses_learned_enter_dir(self):
        reader = self._make_reader()
        start_state = make_state(x=1, y=5)
        approach_state = make_state(x=2, y=6)
        warped_state = make_state(
            map_group=5,
            map_num=4,
            map_name="ViridianCity_PokemonCenter_1F",
            map_w=15,
            map_h=10,
            x=1,
            y=6,
        )

        worker = make_mock_worker(reader)
        worker.memory.get_learned_warp_enter_dir.return_value = "LEFT"
        worker.reader.read_state = MagicMock(side_effect=[
            make_state(x=2, y=5),
            approach_state,
            warped_state,
        ])
        worker.memory.observe.side_effect = [None, None, "Warped to ViridianCity_PokemonCenter_1F"]

        res = worker._execute_tool(
            start_state,
            {"tool": "enter_warp", "x": 1, "y": 6, "to": "ViridianCity_PokemonCenter_1F"},
            {"warps": [{"x": 1, "y": 6, "to": "ViridianCity_PokemonCenter_1F", "just_exited_cooldown": False}]},
        )

        self.assertIn("entered via LEFT -> ViridianCity_PokemonCenter_1F", res)
        pressed = [call.args[0] for call in worker.client.press_button.call_args_list]
        self.assertEqual(pressed, ["RIGHT", "DOWN", "LEFT"])

    def test_enter_warp_reroutes_after_blocked_approach(self):
        reader = self._make_reader()
        start_state = make_state(x=1, y=5)

        worker = make_mock_worker(reader)
        worker._blocked_edges = {(5, 5): {((1, 5), (1, 6))}}
        worker.memory.get_learned_warp_enter_dir.return_value = None
        worker.reader.read_state = MagicMock(side_effect=[
            make_state(x=2, y=5),
            make_state(x=2, y=6),
            make_state(map_group=5, map_num=4, map_name="ViridianCity_PokemonCenter_1F", x=1, y=6),
        ])
        worker.memory.observe.side_effect = [None, None, "Warped to ViridianCity_PokemonCenter_1F"]

        res = worker._execute_tool(
            start_state,
            {"tool": "enter_warp", "x": 1, "y": 6, "to": "ViridianCity_PokemonCenter_1F"},
            {"warps": [{"x": 1, "y": 6, "to": "ViridianCity_PokemonCenter_1F", "just_exited_cooldown": False}]},
        )

        self.assertIn("ViridianCity_PokemonCenter_1F", res)
        pressed = [call.args[0] for call in worker.client.press_button.call_args_list]
        self.assertEqual(pressed, ["RIGHT", "DOWN", "LEFT"])

    def test_planner_and_executor_receive_loop_warning_and_bump_temp(self):
        import json
        brain = object.__new__(OllamaBrain)
        brain.planner_model = "gemma4:12b"
        brain.executor_model = "qwen3.5:4b"
        brain.milestones = [{"id": "01_viridian_forest_to_brock", "title": "Viridian Forest"}]
        brain.milestones_by_id = {m["id"]: m for m in brain.milestones}
        brain.select_milestone = lambda state, cur: brain.milestones[0]
        captured = []

        def fake_chat_json(**kwargs):
            captured.append(kwargs)
            return LLMResult(
                model=kwargs["model"],
                data={"tool": "explore", "direction": "ANY", "reason": "break loop"},
                latency_ms=10,
                tokens_per_sec=40.0,
                used_vision=False,
            )

        brain._chat_json = fake_chat_json
        state = make_state()
        plan = PlanState(milestone_id="01_viridian_forest_to_brock", objective="Exit building")

        brain.run_planner(
            state=state,
            current_plan=plan,
            map_memory={},
            recent_events=[],
            stuck_count=2,
            recent_actions=["go_to_exit(NORTH) [no_NORTH_exit->explore]"],
            loop_warning="Action 'go_to_exit' repeated 2x",
        )
        p_call = captured[-1]
        p_payload = json.loads(p_call["user_prompt"])
        self.assertIn(p_call["temperature"], (0.3, 0.35))
        self.assertIn("repeated 2x", p_payload["loop_warning"])

        brain.run_executor(
            state=state,
            plan=plan,
            map_memory={},
            recent_actions=["go_to_exit(NORTH) [no_NORTH_exit->explore]"],
            stuck_count=2,
            loop_warning="Action 'go_to_exit' repeated 2x",
        )
        e_call = captured[-1]
        e_payload = json.loads(e_call["user_prompt"])
        self.assertEqual(e_call["temperature"], 0.45)
        self.assertIn("NEVER call go_to_exit", e_call["system_prompt"])
        self.assertIn("repeated 2x", e_payload["loop_warning"])

    def test_find_adjacent_interaction_path_handles_counter_npc(self):
        reader = self._make_reader()
        # Nurse Joy at (3, 1), counter blocking all 1-tile neighbors around (3, 1)
        blocked = {(2, 1), (4, 1), (3, 0), (3, 2)}
        state = make_state(x=1, y=4, vmap_tiles=make_grid_vmap(6, 8, blocked=blocked))

        res = reader.find_adjacent_interaction_path(state, 3, 1)
        self.assertIsNotNone(res)
        path, face_dir = res
        self.assertEqual(face_dir, "UP")
        # From (1, 4) to (3, 3): 2 RIGHT + 1 UP (or 1 UP + 2 RIGHT)
        self.assertEqual(len(path), 3)

    def test_cooldown_cannot_be_bypassed(self):
        from src.world_memory import WorldMemory
        wm = object.__new__(WorldMemory)
        wm.maps = {
            "g3:m1": {
                "warps": {
                    "36,19": {"x": 36, "y": 19, "to": "ViridianCity_Mart", "failed": False}
                }
            }
        }
        wm._bounce_locks = {(3, 1, 36, 19): 10}
        state = make_state(map_group=3, map_num=1, map_name="ViridianCity", is_indoors=False)

        # Even if goal_text names ViridianCity_Mart, bounce lock must stay enforced
        forbid = wm.get_forbidden_warps(state, step=5, goal_text="Enter ViridianCity_Mart")
        self.assertIn((36, 19), forbid)

        # _run_step_sequence must also stop before stepping onto a bounce-locked tile
        reader = self._make_reader()
        worker = make_mock_worker(reader)
        worker.step_count = 5
        worker.memory.is_bounce_locked.side_effect = lambda g, m, x, y, s: (x, y) == (2, 5)
        taken, cur, note = worker._run_step_sequence(make_state(x=1, y=5), ["RIGHT", "DOWN"])
        self.assertEqual(taken, 0)
        self.assertEqual(note, "[cooldown-blocked]")
        worker.client.press_button.assert_not_called()

    def test_emergency_planner_uses_ram_only_30b(self):
        brain = object.__new__(OllamaBrain)
        brain.planner_model = "gemma4:12b"
        brain.executor_model = "qwen3.5:4b"
        brain.emergency_model = "qwen3:30b-a3b"
        brain.milestones = [{"id": "02_mt_moon_to_cerulean", "title": "Route 3"}]
        brain.milestones_by_id = {m["id"]: m for m in brain.milestones}
        brain.select_milestone = lambda state, cur: brain.milestones[0]
        captured = []

        def fake_chat_json(**kwargs):
            captured.append(kwargs)
            return LLMResult(
                model=kwargs["model"],
                data={
                    "milestone_id": "02_mt_moon_to_cerulean",
                    "objective": "Exit forest south",
                    "checklist": [{"task": "Leave forest", "done": False}],
                    "tactical_advice": "Use enter_warp(6,9)",
                    "reasoning": "Break loop",
                },
                latency_ms=50,
                tokens_per_sec=12.0,
                used_vision=False,
            )

        brain._chat_json = fake_chat_json
        new_plan, res = brain.run_emergency_planner(
            state=make_state(),
            current_plan=PlanState(milestone_id="02_mt_moon_to_cerulean", objective="Old"),
            map_memory={},
            recent_events=[],
            recent_actions=["battle_move(slot 1)"],
            stuck_count=5,
            loop_warning="Repeated 5x",
        )
        self.assertIsNone(res.error)
        self.assertEqual(new_plan.objective, "Exit forest south")
        call = captured[-1]
        self.assertEqual(call["model"], "qwen3:30b-a3b")
        self.assertIn(call["keep_alive"], (-1, 0))
        self.assertIsNone(call["screenshot_path"])

    def test_enter_warp_viridiancity_does_not_match_2f(self):
        reader = self._make_reader()
        worker = make_mock_worker(reader)
        worker.plan = SimpleNamespace(objective="Exit Pokemon Center and navigate to Route 3")
        state = make_state(
            map_group=5,
            map_num=4,
            map_name="ViridianCity_PokemonCenter_1F",
            x=7,
            y=4,
        )
        # (7,8) is on cooldown, (1,6) is 2F — must NOT hijack "ViridianCity" to (1,6)
        warps = [
            {"x": 1, "y": 6, "to": "ViridianCity_PokemonCenter_2F", "just_exited_cooldown": False},
            {"x": 7, "y": 8, "to": "ViridianCity", "just_exited_cooldown": True},
        ]
        worker.memory.is_bounce_locked.side_effect = lambda g, m, x, y, s: (x, y) == (7, 8)
        res = worker._execute_tool(
            state,
            {"tool": "enter_warp", "x": 7, "y": 8, "to": "ViridianCity"},
            {"warps": warps},
        )
        self.assertIn("BLOCKED: door bounce cooldown", res)
        self.assertNotIn("1,6", res)

    def test_find_map_routes_and_atomic_save(self):
        import tempfile
        from src.world_memory import WorldMemory
        with tempfile.TemporaryDirectory() as td:
            wm_path = Path(td) / "world_memory.json"
            wm = WorldMemory(wm_path)
            wm.maps = {
                "g3:m2": {
                    "name": "Route2",
                    "visited": [],
                    "connections": {"SOUTH": {"to": "ViridianCity"}},
                    "warps": {"5,51": {"x": 5, "y": 51, "to": "ViridianForest_SouthEntrance", "failed": False}},
                },
                "g15:m0": {
                    "name": "ViridianForest_SouthEntrance",
                    "visited": [],
                    "connections": {},
                    "warps": {"4,1": {"x": 4, "y": 1, "to": "ViridianForest", "failed": False}},
                },
                "g1:m0": {
                    "name": "ViridianForest",
                    "visited": [],
                    "connections": {},
                    "warps": {},
                },
            }
            routes = wm.find_map_routes("Route2", max_depth=4)
            self.assertEqual(routes.get("ViridianCity"), "go_to_exit(SOUTH)")
            self.assertEqual(routes.get("ViridianForest"), "enter_warp(5,51->ViridianForest_SouthEntrance)")

            wm.save()
            self.assertTrue(wm_path.exists())
            self.assertFalse(wm_path.with_suffix(".json.tmp").exists())

    def test_heal_at_center_and_buy_items(self):
        reader = self._make_reader()
        worker = make_mock_worker(reader)

        # Test heal_at_center across 1-tile counter
        blocked = {(2, 1), (4, 1), (3, 0), (3, 2)}
        pc_state = make_state(
            map_name="ViridianCity_PokemonCenter_1F",
            x=3,
            y=3,
            nearby_npcs=[{"x": 3, "y": 1}],
            vmap_tiles=make_grid_vmap(6, 8, blocked=blocked),
        )
        healed_mon = MagicMock(hp=30, max_hp=30, status=0)
        worker.reader.read_state = MagicMock(return_value=make_state(field_locked=False, party=[healed_mon]))
        res_heal = worker._execute_tool(pc_state, {"tool": "heal_at_center"}, {"warps": []})
        self.assertIn("[healed party]", res_heal)

        # Test buy_items in Mart
        mart_state = make_state(
            map_name="ViridianCity_Mart",
            x=3,
            y=5,
            nearby_npcs=[{"x": 1, "y": 5}],
            vmap_tiles=make_grid_vmap(6, 8, blocked={(2, 5)}),
        )
        res_buy = worker._execute_tool(mart_state, {"tool": "buy_items", "item": "potion", "qty": 3}, {"warps": []})
        self.assertEqual(res_buy, "buy_items(potion x3)")

    def test_go_to_exit_rejects_unreachable_split_map_border(self):
        reader = self._make_reader()
        worker = make_mock_worker(reader)
        state = make_state(
            map_group=3,
            map_num=2,
            map_name="Route2",
            is_indoors=False,
            x=10,
            y=53,
            connections=[{"dir": "NORTH", "to": "PewterCity", "target": [10, 0]}],
        )
        # targets["exits"] only has SOUTH (NORTH is blocked by Viridian Forest)
        targets = {
            "exits": [{"dir": "SOUTH", "to": "ViridianCity", "steps": 25}],
            "warps": [{"x": 5, "y": 51, "to": "ViridianForest_SouthEntrance", "just_exited_cooldown": False}],
        }
        res = worker._execute_tool(state, {"tool": "go_to_exit", "direction": "NORTH"}, targets)
        self.assertIn("unreachable from", res)
        self.assertIn("enter_warp(5,51)", res)

    def test_select_milestone_enforces_badge_requirement_and_unreachable_warp(self):
        brain = object.__new__(OllamaBrain)
        brain.milestones = [
            {"id": "00_pallet_to_parcel", "badges_required": 0},
            {"id": "01_viridian_forest_to_brock", "badges_required": 0},
            {"id": "02_mt_moon_to_cerulean", "badges_required": 1},
        ]
        brain.milestones_by_id = {m["id"]: m for m in brain.milestones}
        state = make_state(badges=[], has_pokedex=True)
        selected = brain.select_milestone(state, "02_mt_moon_to_cerulean")
        self.assertEqual(selected["id"], "01_viridian_forest_to_brock")

        reader = self._make_reader()
        worker = make_mock_worker(reader)
        res = worker._execute_tool(
            make_state(x=13, y=53),
            {"tool": "enter_warp", "x": 18, "y": 46, "to": "Route2_EastBuilding"},
            {"warps": [{"x": 5, "y": 51, "to": "ViridianForest_SouthEntrance", "just_exited_cooldown": False}]},
        )
        self.assertIn("unreachable from current position", res)

    def test_web_ui_save_plan_and_nudge(self):
        import tempfile
        from src import web_ui
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            orig_state_dir = web_ui.config.STATE_DIR
            orig_plan_path = web_ui.config.PLAN_STATE_PATH
            orig_hint_path = web_ui.WEB_HINT_PATH
            try:
                web_ui.config.STATE_DIR = td_path
                web_ui.config.PLAN_STATE_PATH = td_path / "plan_state.json"
                web_ui.WEB_HINT_PATH = td_path / "web_hint.txt"

                saved = web_ui.save_plan_from_api({
                    "objective": "Beat Brock",
                    "checklist": [
                        {"task": "Exit forest", "done": True},
                        {"task": "Challenge Brock", "done": False},
                    ],
                })
                self.assertEqual(saved["objective"], "Beat Brock")
                self.assertEqual(len(saved["checklist"]), 2)
                self.assertTrue(web_ui.config.PLAN_STATE_PATH.exists())

                web_ui.write_web_nudge("Go straight to Pewter Gym")
                self.assertEqual(web_ui.WEB_HINT_PATH.read_text(encoding="utf-8"), "Go straight to Pewter Gym")

                orig_rt = web_ui.config.RUNTIME_CONFIG_PATH
                try:
                    web_ui.config.RUNTIME_CONFIG_PATH = td_path / "runtime_config.json"
                    rt = web_ui.save_settings_from_api({"ollama_host": "10.42.1.28:11434"})
                    self.assertEqual(rt["ollama_host"], "http://10.42.1.28:11434")
                finally:
                    web_ui.config.RUNTIME_CONFIG_PATH = orig_rt
            finally:
                web_ui.config.STATE_DIR = orig_state_dir
                web_ui.config.PLAN_STATE_PATH = orig_plan_path
                web_ui.WEB_HINT_PATH = orig_hint_path

    def test_ollama_brain_falls_back_to_thinkbox(self):
        import requests
        brain = OllamaBrain(host="http://10.42.1.28:11434", fallback_host="http://thinkbox:11434")
        called = []

        class FakeResp:
            def raise_for_status(self): pass
            def json(self):
                return {"message": {"content": '{"ok": true}'}, "eval_count": 5, "eval_duration": 100_000_000}

        def fake_post(url, **kwargs):
            called.append(url)
            if "10.42.1.28" in url:
                raise requests.ConnectionError("unreachable")
            return FakeResp()

        brain.session.post = fake_post
        res = brain._chat_json("qwen3.5:4b", "sys", "usr", 1024, 0.1)
        self.assertIsNone(res.error)
        self.assertEqual(res.data, {"ok": True})
        self.assertEqual(called, ["http://10.42.1.28:11434/api/chat", "http://thinkbox:11434/api/chat"])


if __name__ == "__main__":
    unittest.main()
