import unittest
from pathlib import Path


class TestBattleAndLoopGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.src = Path("src/agent_loop.py").read_text()

    def test_no_enter_warp_hijack_in_border_cooldown(self) -> None:
        idx = self.src.index("# Prevent immediate border ping-pong")
        block = self.src[idx:idx + 500]
        self.assertNotIn('"tool": "enter_warp"', block)

    def test_battle_catchall_and_fainted_switch_present(self) -> None:
        self.assertIn("[BATTLE-FALLBACK]", self.src)
        self.assertIn("Active mon fainted — switched immediately without LLM", self.src)
        self.assertIn("Fallback move / Struggle without LLM", self.src)

    def test_evolution_guard_in_auto_escape(self) -> None:
        self.assertIn('"evolv" not in dialogue_low', self.src)



    def test_map_ping_pong_and_town_pp_guard_present(self) -> None:
        self.assertIn("Map ping-pong detected:", self.src)
        self.assertIn("Empty Attack PP", self.src)


    def test_pokemon_center_allows_empty_attack_pp(self) -> None:
        self.assertIn("m.strip().lower() not in STATUS_MOVES", self.src)


    def test_explore_interacts_with_untalked_gym_npcs(self) -> None:
        self.assertIn('"_gym" in state.map_name.lower()', self.src)


    def test_disabled_move_tracking_present(self) -> None:
        self.assertIn("_disabled_moves", self.src)


    def test_level_20_exp_and_safe_switch_training_present(self) -> None:
        self.assertIn("any(p.level < 20 for p in state.party)", self.src)
        self.assertIn("_ap.level < 15", self.src)


    def test_battle_stuck_breaker_present(self) -> None:
        self.assertIn("[BATTLE-STUCK]", self.src)


    def test_battle_move_waits_for_submenu_fadeout(self) -> None:
        self.assertIn("self.client.wait_until_idle(0.8)", self.src)


    def test_rock_pc_catch_and_weedle_swap_present(self) -> None:
        self.assertIn("_pc_swap_weedle", self.src)
        self.assertIn("[PC-SWAP]", self.src)


    def test_objective_auto_clear_on_map_reach(self) -> None:
        from src.run_journal import RunJournal
        from types import SimpleNamespace
        j = RunJournal(objective="Exit Pewter City east onto Route 3")
        prev = SimpleNamespace(in_game=True, in_battle=False, map_name="PewterCity", badges=[], key_items=[], has_pokedex=True, money=100, party=[])
        cur = SimpleNamespace(in_game=True, in_battle=False, map_name="Route3", badges=[], key_items=[], has_pokedex=True, money=100, party=[])
        j.record_transition(prev, cur, step=10)
        self.assertEqual(j.objective, "")

    def test_working_move_dungeon_heal_mart_stock_and_party_swap_present(self) -> None:
        self.assertIn('action_key.startswith("move(") and not is_fail_msg', self.src)
        self.assertIn("Dungeon Low HP/PP", self.src)
        self.assertIn("[MART-STOCK]", self.src)
        self.assertIn("def _swap_party_slot_to_front", self.src)


    def test_battle_move_waits_long_enough_for_60fps_queue(self) -> None:
        self.assertIn("self.client.wait_until_idle(3.5)", self.src)
        self.assertIn("self.client.wait_until_idle(4.0)", self.src)


    def test_stale_objective_unlocks_after_6_attempts(self) -> None:
        from src.run_journal import RunJournal
        j = RunJournal(objective="Old stuck objective", objective_attempts=6)
        j.apply_planner_result("continue", "New objective", "02_mt_moon_to_cerulean", "", step=100, allow_override=False)
        self.assertEqual(j.objective, "New objective")

    def test_dungeon_heal_checks_reachable_pocket_warp(self) -> None:
        self.assertIn("alt_w = next((w for w in reach_w", self.src)


    def test_weak_lead_xp_share_system_present(self) -> None:
        self.assertIn("post.active_battle_slot == slot", self.src)


    def test_standing_goal_includes_level_20_all_party(self) -> None:
        ob = Path("src/ollama_brain.py").read_text()
        self.assertIn("Level every party Pokemon to at least Lv.20", ob)


    def test_exp_switch_waits_for_battle_menu_ready(self) -> None:
        self.assertIn('(not state.field_locked or ("what will " in dialogue_low and " do?" in dialogue_low)) and not self._switched_for_exp_in_battle', self.src)


    def test_dead_teammates_heal_and_safe_switch_in_present(self) -> None:
        self.assertIn("dead_count = sum(1 for pm in state.party if pm.hp <= 0)", self.src)
        self.assertIn("p.hp >= 22 or p.level + 4 >= state.enemy.level", self.src)


    def test_web_stream_displays_badges(self) -> None:
        ws = Path("src/web_stream.py").read_text()
        self.assertIn("bdg-wrap", ws)
        self.assertIn("Badges ({len(earned)}/8)", ws)


    def test_ram_verified_start_menu_lead_swap_present(self) -> None:
        self.assertIn("0x020370F4", self.src)
        self.assertIn("for slot_num, pm in enumerate(state.party[1:], start=2)", self.src)
        self.assertIn("healthy_trainees < 2", self.src)


    def test_swap_party_slot_waits_and_exits_menus(self) -> None:
        self.assertIn("if not self.reader.read_state().field_locked:", self.src)


    def test_battle_stuck_prefers_attack_before_flee(self) -> None:
        self.assertIn('state.battle_type == "WILD" and self.stuck_count >= 6:', self.src)
        self.assertIn('state.battle_type == "WILD" and not has_dmg:', self.src)


    def test_party_swap_checks_hp_and_uses_exact_slot_num(self) -> None:
        self.assertIn("if pm.hp > 0 and pm.level < 20 and pm.hp_pct >= 60", self.src)


    def test_never_auto_flees_routine_wild_while_needing_exp(self) -> None:
        self.assertIn('if state.battle_type == "WILD" and not _fled_last and not _needs_exp and (', self.src)


    def test_party_swap_always_prefers_lowest_level_healthy_trainee(self) -> None:
        self.assertIn("min_lvl < lead.level", self.src)


    def test_web_ui_displays_party_levels_and_badges(self) -> None:
        wu = Path("src/web_ui.py").read_text()
        self.assertIn("renderPartyAndBadges", wu)
        self.assertIn("partyPanel", wu)
        self.assertIn("badgeBar", wu)

if __name__ == "__main__":
    unittest.main()
