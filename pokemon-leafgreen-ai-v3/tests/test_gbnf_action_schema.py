"""Tests for V3 GBNF ActionRegistry & JSON Schema compiler."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.action_schema import (
    RECOVERY_JSON_SCHEMA,
    STRATEGIST_JSON_SCHEMA,
    build_action_registry,
    compile_battle_tactician_schema,
    compile_executor_schema,
)
from src.config import V3Config
from src.ram_decoder import FairPlayRAMDecoder
from src.semantic_atlas import SemanticAtlas, TileRecord, WarpRecord, map_id_of
from src.symbols import SymbolRegistry
from tests.fake_emulator import FakeEmulator, build_test_rom_ref


class TestGBNFActionSchema(unittest.TestCase):
    def test_locked_prompt_exposes_single_deduplicated_press_tool(self) -> None:
        sym = SymbolRegistry()
        ref = build_test_rom_ref(sym)
        emu = FakeEmulator(sym)
        emu.write_u8(sym.addr("sLockFieldControls"), 1)
        dec = FairPlayRAMDecoder(emu, ref, sym, V3Config())
        st = dec.read_state()
        atlas = SemanticAtlas()
        pois = atlas.build_semantic_pois(st)

        reg = build_action_registry(st, atlas, pois, ref, masked_effects={"BTN:A"})
        # Single deduplicated press tool (NO duplicate advance_dialogue / confirm_yes!)
        self.assertEqual(list(reg.specs.keys()), ["press"])
        schema = compile_executor_schema(reg)
        self.assertEqual(schema["additionalProperties"], False)
        btn_enum = reg.specs["press"].json_schema["properties"]["button"]["enum"]
        self.assertNotIn("A", btn_enum)
        self.assertIn("B", btn_enum)

    def test_heal_party_hidden_when_full_hp_and_hunt_exposed_with_tall_grass(self) -> None:
        sym = SymbolRegistry()
        ref = build_test_rom_ref(sym)
        emu = FakeEmulator(sym)
        dec = FairPlayRAMDecoder(emu, ref, sym, V3Config())
        st = dec.read_state()
        atlas = SemanticAtlas()
        atlas.observe(st)
        mid = map_id_of(st.map_group, st.map_num)
        ma = atlas.maps[mid]
        # Seed tall grass adjacent to player
        ma.tiles[f"{st.x + 1},{st.y}"] = TileRecord(walkable=True, is_tall_grass=True)
        ma.tiles[f"{st.x + 2},{st.y}"] = TileRecord(walkable=True, is_tall_grass=True)
        # Seed non-walkable animated outdoor door
        ma.tiles[f"{st.x},{st.y - 1}"] = TileRecord(walkable=False, is_warp=True)
        ma.warps[f"{st.x},{st.y - 1}"] = WarpRecord(x=st.x, y=st.y - 1)

        # Pretend we are in PokemonCenter with 100% healthy party -> heal_party must NOT be exposed!
        from src.ram_decoder import OwnPokemon
        st.map_name = "ViridianCity_PokemonCenter_1F"
        st.party = [
            OwnPokemon(
                slot=1, species_id=1, species="Bulbasaur", nickname="Leafy", level=8, exp=400,
                hp=27, max_hp=27, status=0, status_code="OK",
                atk=12, defn=12, spe=12, spa=14, spd=14,
                moves=["Tackle", "Growl", "-", "-"], move_ids=[33, 45, 0, 0],
                pp=[35, 40, 0, 0], max_pp=[35, 40, 0, 0],
            )
        ]

        pois = atlas.build_semantic_pois(st)
        reg = build_action_registry(st, atlas, pois, ref)
        self.assertNotIn("heal_party", reg.specs)
        self.assertIn("hunt_wild_pokemon", reg.specs)
        self.assertIn("enter_door", reg.specs)
        self.assertTrue(reg.validate({"tool": "hunt_wild_pokemon", "poi_id": "grass_1"})[0])
        self.assertTrue(reg.validate({"tool": "enter_door", "poi_id": "door_1"})[0])
        self.assertFalse(reg.validate({"tool": "enter_door", "poi_id": "door_99"})[0])

        # Now damage party -> heal_party MUST appear!
        if st.party:
            st.party[0].hp = max(1, st.party[0].max_hp - 5)
            reg2 = build_action_registry(st, atlas, pois, ref)
            self.assertIn("heal_party", reg2.specs)

        # Verify all 4 envelope schemas compile cleanly
        exec_s = compile_executor_schema(reg)
        bat_s = compile_battle_tactician_schema(reg)
        self.assertIn("action", exec_s["properties"])
        self.assertIn("action", bat_s["properties"])
        self.assertEqual(STRATEGIST_JSON_SCHEMA["additionalProperties"], False)
        self.assertEqual(RECOVERY_JSON_SCHEMA["additionalProperties"], False)


if __name__ == "__main__":
    unittest.main()
