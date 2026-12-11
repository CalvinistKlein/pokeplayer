"""Gen 3 (Pokemon LeafGreen / FireRed) character decoder & ROM lookup tables."""

import json
import struct
from pathlib import Path
from typing import Any, Dict, List, Tuple

# Standard Gen 3 English character encoding table
GEN3_CHARMAP: Dict[int, str] = {
    0x00: " ", 0x01: "À", 0x02: "Á", 0x03: "Â", 0x04: "Ç", 0x05: "È", 0x06: "É", 0x07: "Ê",
    0x08: "Ë", 0x09: "Ì", 0x0B: "Î", 0x0C: "Ï", 0x0D: "Ò", 0x0E: "Ó", 0x0F: "Ô",
    0x10: "Œ", 0x11: "Ù", 0x12: "Ú", 0x13: "Û", 0x14: "Ñ", 0x15: "ß", 0x16: "à", 0x17: "á",
    0x19: "ç", 0x1A: "è", 0x1B: "é", 0x1C: "ê", 0x1D: "ë", 0x1E: "ì", 0x20: "î", 0x21: "ï",
    0x22: "ò", 0x23: "ó", 0x24: "ô", 0x25: "œ", 0x26: "ù", 0x27: "ú", 0x28: "û", 0x29: "ñ",
    0x2A: "º", 0x2B: "ª", 0x2D: "&", 0x2E: "+",
    0x34: "Lv", 0x35: "=", 0x36: ";",
    0x51: "¿", 0x52: "¡", 0x53: "PK", 0x54: "MN",
    0xA1: "0", 0xA2: "1", 0xA3: "2", 0xA4: "3", 0xA5: "4",
    0xA6: "5", 0xA7: "6", 0xA8: "7", 0xA9: "8", 0xAA: "9",
    0xAB: "!", 0xAC: "?", 0xAD: ".", 0xAE: "-", 0xAF: "·",
    0xB0: "...", 0xB1: '"', 0xB2: '"', 0xB3: "'", 0xB4: "'",
    0xB5: "♂", 0xB6: "♀", 0xB7: "$", 0xB8: ",", 0xB9: "×",
    0xBA: "/",
    0xBB: "A", 0xBC: "B", 0xBD: "C", 0xBE: "D", 0xBF: "E", 0xC0: "F", 0xC1: "G",
    0xC2: "H", 0xC3: "I", 0xC4: "J", 0xC5: "K", 0xC6: "L", 0xC7: "M", 0xC8: "N",
    0xC9: "O", 0xCA: "P", 0xCB: "Q", 0xCC: "R", 0xCD: "S", 0xCE: "T", 0xCF: "U",
    0xD0: "V", 0xD1: "W", 0xD2: "X", 0xD3: "Y", 0xD4: "Z",
    0xD5: "a", 0xD6: "b", 0xD7: "c", 0xD8: "d", 0xD9: "e", 0xDA: "f", 0xDB: "g",
    0xDC: "h", 0xDD: "i", 0xDE: "j", 0xDF: "k", 0xE0: "l", 0xE1: "m", 0xE2: "n",
    0xE3: "o", 0xE4: "p", 0xE5: "q", 0xE6: "r", 0xE7: "s", 0xE8: "t", 0xE9: "u",
    0xEA: "v", 0xEB: "w", 0xEC: "x", 0xED: "y", 0xEE: "z",
    0xEF: "▶", 0xF0: ":",
    0xFA: " ", 0xFB: " ", 0xFE: "\n",
}

CONN_DIRECTIONS = {
    1: "SOUTH",
    2: "NORTH",
    3: "WEST",
    4: "EAST",
}

NUM_METATILES_IN_PRIMARY = 640


def decode_gen3_string(data: bytes) -> str:
    """Decode a Gen 3 0xFF-terminated byte sequence into readable ASCII/UTF-8 text."""
    out: List[str] = []
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 0xFF:
            break
        if b == 0xFC:  # Control code (e.g. color/pause) — skip 1-2 arg bytes
            i += 2
            continue
        if b == 0xFD:  # Placeholder variable — skip var id byte
            i += 2
            out.append("{VAR}")
            continue
        ch = GEN3_CHARMAP.get(b)
        if ch is not None:
            out.append(ch)
        i += 1
    return " ".join("".join(out).split())


class LeafGreenRomTables:
    """Reads exact species, move, item, map, connection, event, and tileset data from ROM."""

    # Exact ROM offsets from pokeleafgreen_rev1.sym (SHA1 7862c67bdecbe21d1d69ce082ce34327e1c6ed5e)
    SPECIES_NAMES_ADDR = 0x245F2C   # 11 bytes per entry, 412 species
    MOVE_NAMES_ADDR = 0x2470E0      # 13 bytes per entry, 355 moves
    ITEMS_ADDR = 0x3DAED4           # 44 bytes per item struct, first 14 bytes = name
    MAP_NAMES_PTRS_ADDR = 0x3F1B58  # array of u32 ROM pointers, indexed by regionMapSectionId - 88

    def __init__(self, rom_path: Path):
        self.species: List[str] = []
        self.moves: List[str] = []
        self.items: List[str] = []
        self.map_names: Dict[int, str] = {}
        self.exact_maps: Dict[Tuple[int, int], str] = {}
        self.rom: bytes = b""

        mg_path = rom_path.parent.parent / "walkthrough" / "map_groups.json"
        if mg_path.exists():
            try:
                mg = json.loads(mg_path.read_text(encoding="utf-8"))
                for g_idx, g_name in enumerate(mg.get("group_order", [])):
                    for m_idx, m_name in enumerate(mg.get(g_name, [])):
                        self.exact_maps[(g_idx, m_idx)] = m_name
            except Exception:
                pass

        if not rom_path.exists():
            return

        rom = rom_path.read_bytes()
        if len(rom) < 0x400000:
            return
        self.rom = rom

        # 1. Species names (0..411)
        for i in range(412):
            off = self.SPECIES_NAMES_ADDR + i * 11
            self.species.append(decode_gen3_string(rom[off:off + 11]).title())

        # 2. Move names (0..354)
        for i in range(355):
            off = self.MOVE_NAMES_ADDR + i * 13
            self.moves.append(decode_gen3_string(rom[off:off + 13]).title())

        # 3. Item names (0..376)
        for i in range(377):
            off = self.ITEMS_ADDR + i * 44
            self.items.append(decode_gen3_string(rom[off:off + 14]).title())

        # 4. Map section names (Kanto starts at MAPSEC_PALLET_TOWN = 88 = 0x58, 109 entries)
        for idx in range(109):
            ptr_off = self.MAP_NAMES_PTRS_ADDR + idx * 4
            ptr = int.from_bytes(rom[ptr_off:ptr_off + 4], "little")
            if 0x08000000 <= ptr < 0x09000000:
                str_off = ptr - 0x08000000
                name = decode_gen3_string(rom[str_off:str_off + 28])
                if name:
                    self.map_names[88 + idx] = name.title()

    def species_name(self, species_id: int) -> str:
        if 0 <= species_id < len(self.species) and self.species[species_id]:
            return self.species[species_id]
        return f"Species#{species_id}"

    def move_name(self, move_id: int) -> str:
        if move_id == 0:
            return "-"
        if 0 <= move_id < len(self.moves) and self.moves[move_id]:
            return self.moves[move_id]
        return f"Move#{move_id}"

    def item_name(self, item_id: int) -> str:
        if item_id == 0:
            return "-"
        if 0 <= item_id < len(self.items) and self.items[item_id]:
            return self.items[item_id]
        return f"Item#{item_id}"

    def map_section_name(self, section_id: int) -> str:
        return self.map_names.get(section_id, f"Area#{section_id}")

    def exact_map_name(self, map_group: int, map_num: int, section_id: int = 0) -> str:
        if map_group == 0x7F and map_num == 0x7F:
            return "DynamicWarp"
        name = self.exact_maps.get((map_group, map_num))
        if name:
            return name
        return self.map_section_name(section_id)

    def read_map_layout_info(self, layout_ptr: int) -> Tuple[int, int, int, int]:
        """Return (map_w, map_h, pri_attr_rom_off, sec_attr_rom_off) from gMapHeader.mapLayout."""
        if not self.rom or not (0x08000000 <= layout_ptr < 0x09000000):
            return 0, 0, 0, 0
        off = layout_ptr - 0x08000000
        if off + 24 > len(self.rom):
            return 0, 0, 0, 0
        mw, mh, _bptr, _blk_ptr, pri_ts, sec_ts = struct.unpack_from("<iiIIII", self.rom, off)
        pri_attr = self._tileset_attr_offset(pri_ts)
        sec_attr = self._tileset_attr_offset(sec_ts)
        return max(0, mw), max(0, mh), pri_attr, sec_attr

    def _tileset_attr_offset(self, ts_ptr: int) -> int:
        if not (0x08000000 <= ts_ptr < 0x09000000):
            return 0
        toff = ts_ptr - 0x08000000
        if toff + 24 > len(self.rom):
            return 0
        attr_ptr = struct.unpack_from("<I", self.rom, toff + 0x14)[0]
        if 0x08000000 <= attr_ptr < 0x09000000:
            aoff = attr_ptr - 0x08000000
            if aoff + 16 <= len(self.rom):
                return aoff
        return 0

    def metatile_behavior(self, metatile_id: int, pri_attr_off: int, sec_attr_off: int) -> int:
        """Return 9-bit metatile behavior ID (e.g. 0x38..0x3B for one-way ledge jumps)."""
        if not self.rom:
            return 0
        if 0 <= metatile_id < NUM_METATILES_IN_PRIMARY and pri_attr_off > 0:
            off = pri_attr_off + metatile_id * 4
            if off + 4 <= len(self.rom):
                return struct.unpack_from("<I", self.rom, off)[0] & 0x1FF
        elif NUM_METATILES_IN_PRIMARY <= metatile_id < 1024 and sec_attr_off > 0:
            off = sec_attr_off + (metatile_id - NUM_METATILES_IN_PRIMARY) * 4
            if off + 4 <= len(self.rom):
                return struct.unpack_from("<I", self.rom, off)[0] & 0x1FF
        return 0

    def read_map_warps(self, events_ptr: int) -> List[Dict[str, Any]]:
        """Read WarpEvent array directly from ROM via gMapHeader.events pointer."""
        if not self.rom or not (0x08000000 <= events_ptr < 0x09000000):
            return []
        ev_off = events_ptr - 0x08000000
        if ev_off + 20 > len(self.rom):
            return []
        warp_count = self.rom[ev_off + 1]
        warps_ptr = struct.unpack_from("<I", self.rom, ev_off + 8)[0]
        if warp_count == 0 or not (0x08000000 <= warps_ptr < 0x09000000):
            return []
        w_off = warps_ptr - 0x08000000
        if w_off + warp_count * 8 > len(self.rom):
            return []
        warps: List[Dict[str, Any]] = []
        for i in range(min(warp_count, 32)):
            wx, wy, _elev, wid, dest_num, dest_grp = struct.unpack_from("<hhBBBB", self.rom, w_off + i * 8)
            warps.append({
                "x": wx,
                "y": wy,
                "warp_id": wid,
                "dest_group": dest_grp,
                "dest_num": dest_num,
                "to": self.exact_map_name(dest_grp, dest_num, 0),
            })
        return warps

    def read_map_signs_and_triggers(self, events_ptr: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Return (signs, coord_triggers) from gMapHeader.events."""
        if not self.rom or not (0x08000000 <= events_ptr < 0x09000000):
            return [], []
        ev_off = events_ptr - 0x08000000
        if ev_off + 20 > len(self.rom):
            return [], []
        _obj_c, _warp_c, coord_c, bg_c, _obj_p, _warp_p, coord_p, bg_p = struct.unpack_from(
            "<BBBBIIII", self.rom, ev_off
        )

        signs: List[Dict[str, Any]] = []
        if bg_c > 0 and 0x08000000 <= bg_p < 0x09000000:
            bg_off = bg_p - 0x08000000
            if bg_off + bg_c * 12 <= len(self.rom):
                for i in range(min(bg_c, 32)):
                    bx, by, _elev, kind, _val = struct.unpack_from("<HHBBxxI", self.rom, bg_off + i * 12)
                    if kind in (0, 1, 2, 3, 4):
                        signs.append({"x": bx, "y": by, "kind": "sign"})
                    elif kind == 7:
                        signs.append({"x": bx, "y": by, "kind": "hidden_item"})

        triggers: List[Dict[str, Any]] = []
        if coord_c > 0 and 0x08000000 <= coord_p < 0x09000000:
            co_off = coord_p - 0x08000000
            if co_off + coord_c * 16 <= len(self.rom):
                for i in range(min(coord_c, 32)):
                    cx, cy, _celev, trig_var, trig_val, _sptr = struct.unpack_from(
                        "<HHBxHHxxI", self.rom, co_off + i * 16
                    )
                    triggers.append({"x": cx, "y": cy, "var": trig_var, "val": trig_val})

        return signs, triggers

    def read_map_connections(self, conn_ptr: int) -> List[Dict[str, Any]]:
        """Read border connections (NORTH/SOUTH/EAST/WEST) from gMapHeader.connections."""
        if not self.rom or not (0x08000000 <= conn_ptr < 0x09000000):
            return []
        c_off = conn_ptr - 0x08000000
        if c_off + 8 > len(self.rom):
            return []
        count, list_ptr = struct.unpack_from("<iI", self.rom, c_off)
        if count <= 0 or count > 12 or not (0x08000000 <= list_ptr < 0x09000000):
            return []
        l_off = list_ptr - 0x08000000
        if l_off + count * 12 > len(self.rom):
            return []
        conns: List[Dict[str, Any]] = []
        for i in range(count):
            d_code, offset, dest_grp, dest_num = struct.unpack_from("<BxxxiBBxx", self.rom, l_off + i * 12)
            d_name = CONN_DIRECTIONS.get(d_code)
            if not d_name:
                continue
            conns.append({
                "dir": d_name,
                "offset": offset,
                "dest_group": dest_grp,
                "dest_num": dest_num,
                "to": self.exact_map_name(dest_grp, dest_num, 0),
            })
        return conns
