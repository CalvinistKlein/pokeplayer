import struct
import unittest
from types import SimpleNamespace

from src.leafgreen_ram import LeafGreenRAMReader
from src.ollama_brain import build_planner_brief
from src.run_journal import RunJournal
from src.world_memory import WorldMemory


def _make_grid_state(w=5, h=5, x=0, y=2):
    # VMap has +7 padding on each side; walkable tile has collision bits == 0
    vw, vh = w + 14, h + 14
    tiles = struct.pack(f"<{vw * vh}H", *([0] * (vw * vh)))
    return SimpleNamespace(
        x=x, y=y, map_w=w, map_h=h, is_indoors=True,
        vmap_tiles=tiles, vmap_w=vw, vmap_h=vh,
        pri_attr_off=0, sec_attr_off=0,
        nearby_npcs=[], warps=[],
    )


class TestSPFWeights(unittest.TestCase):
    def test_tile_dijkstra_avoids_heavy_edge_and_falls_back(self):
        reader = LeafGreenRAMReader.__new__(LeafGreenRAMReader)
        st = _make_grid_state(w=5, h=5, x=0, y=2)
        # Direct path (0,2)->(1,2)->(2,2) costs 2; penalize (0,2)->(1,2) by +20
        ew = {((0, 2), (1, 2)): 20.0}
        path = reader.find_path(st, 2, 2, edge_weights=ew, require_goal=True)
        self.assertTrue(len(path) >= 4)
        self.assertNotEqual(path[0], "RIGHT")  # detours UP or DOWN around heavy edge

        # Sole path (1x3 corridor): still traverses heavy edge instead of failing
        st_corridor = _make_grid_state(w=3, h=1, x=0, y=0)
        path_sole = reader.find_path(st_corridor, 2, 0, edge_weights={((0, 0), (1, 0)): 20.0}, require_goal=True)
        self.assertEqual(path_sole, ["RIGHT", "RIGHT"])

    def test_world_memory_map_routes_dijkstra_spf(self):
        wm = WorldMemory.__new__(WorldMemory)
        wm.maps = {
            "0:0": {"name": "A", "connections": {"NORTH": {"to": "B"}, "EAST": {"to": "C"}}, "warps": {}},
            "0:1": {"name": "B", "connections": {"EAST": {"to": "D"}}, "warps": {}},
            "0:2": {"name": "C", "connections": {"NORTH": {"to": "D"}}, "warps": {}},
            "0:3": {"name": "D", "connections": {}, "warps": {}},
        }
        # Penalize A -> go_to_exit(NORTH) heavily so Dijkstra picks go_to_exit(EAST) to reach D
        routes = wm.find_map_routes("A", max_depth=4, edge_penalties={("A", "go_to_exit(NORTH)"): 30.0})
        self.assertEqual(routes.get("D"), "go_to_exit(EAST)")

    def test_journal_weights_and_brief_sorting(self):
        j = RunJournal()
        j.add_weight("go_to_exit(NORTH)", "Route2", 25.0, step=10)
        j.add_weight("enter_warp(6,13)", "Route2", 40.0, step=11)
        self.assertGreaterEqual(j.get_weight("go_to_exit(NORTH)", "Route2"), 25.0)
        self.assertEqual(len(j.top_heavy_paths("Route2")), 2)

        snap = {
            "in_game": True, "map_name": "Route2", "pos": [6, 8],
            "indoors": False, "field_locked": False,
            "border_exits": [{"dir": "NORTH", "to": "PewterCity"}, {"dir": "SOUTH", "to": "ViridianCity"}],
            "warps": [{"x": 6, "y": 13, "to": "Forest"}, {"x": 15, "y": 5, "to": "House"}],
            "badges": [], "has_pokedex": True, "money": 70, "key_items": [], "bag_counts": {}, "party_lines": [],
        }
        brief = build_planner_brief(None, snap, j, {}, {"ultimate_goal": "Test", "active_subgoal": "Move"})
        # Cheaper exit (SOUTH) sorted before heavy NORTH [w=25 AVOID]
        self.assertTrue(brief["location"]["exits"][0].startswith("S->"))
        self.assertIn("[w=25 AVOID]", brief["location"]["exits"][1])
        # Cheaper warp (15,5) sorted before heavy (6,13)
        self.assertTrue(brief["location"]["doors"][0].startswith("House(15,5)"))
        self.assertIn("[w=40 AVOID]", brief["location"]["doors"][1])
        self.assertIn("heavy_paths", brief)

        # Decay reduces weights and prunes expired entries
        j.decay_weights(step=500, factor=0.92, ttl_steps=180)
        self.assertEqual(j.action_weights, {})


if __name__ == "__main__":
    unittest.main()
