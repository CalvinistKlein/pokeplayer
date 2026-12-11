"""Exact Pokemon LeafGreen (US/EU Rev 1 — BPGE) RAM state decoder & warp-safe A* pathfinder.

CODE QUALITY NOTE:
- 1,181 LOC combining three distinct responsibilities:
  1. Low-level GBA RAM decoding (`read_state`, ~439 LOC).
  2. Grid A* pathfinding (`find_path`, ~125 LOC).
  3. UI/HTML formatting (`render_hud_html`, ~51 LOC) — presentation logic mixed into RAM layer.
- Addresses are tied to `BPGE` Rev 1 (`pokeleafgreen_rev1.sym`); verify symbol offsets if porting.
"""

from __future__ import annotations

import heapq
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .gen3_charset import LeafGreenRomTables, decode_gen3_string
from .mgba_client import MGBAClient

# Exact RAM addresses from pokeleafgreen_rev1.sym (SHA1 7862c67bdecbe21d1d69ce082ce34327e1c6ed5e)
ADDR_SAVEBLOCK1_PTR = 0x03005008
ADDR_SAVEBLOCK2_PTR = 0x0300500C
ADDR_VMAP = 0x03005040
ADDR_GMAIN = 0x030030F0
ADDR_LOCK_FIELD_CONTROLS = 0x03000F9C

ADDR_PLAYER_PARTY_COUNT = 0x02024029
ADDR_ENEMY_PARTY_COUNT = 0x0202402A
ADDR_ENEMY_PARTY = 0x0202402C
ADDR_PLAYER_PARTY = 0x02024284

ADDR_BATTLE_TYPE_FLAGS = 0x02022B4C
ADDR_BATTLER_PARTY_INDEXES = 0x02023BCE
ADDR_ACTION_CURSOR = 0x02023FF8       # u8[4]; [0] = player battle action cursor (0=FIGHT,1=BAG,2=POKEMON,3=RUN)
ADDR_MOVE_CURSOR = 0x02023FFC         # u8[4]; [0] = player battle move cursor (0..3)
ADDR_BATTLER_CONTROLLER_FUNCS = 0x03004FE0  # u32[4]; [0] = player battler controller fn
ADDR_POKEMON_STORAGE_PTR = 0x03005010 # struct PokemonStorage *gPokemonStoragePtr
ADDR_PARTY_MENU = 0x0203B0A0          # struct PartyMenu (slotId at +9, menuType at +8)
ADDR_SHOP_DATA = 0x02039934           # struct ShopData (itemList at +4, itemCount at +16)
ADDR_START_MENU_CURSOR = 0x020370F4   # sStartMenuCursorPos (u8), +1 = numItems
ADDR_START_MENU_WINDOW_ID = 0x0203ABE0  # sStartMenuWindowId (u8; 0xFF when Start Menu is closed)
ROM_HANDLE_INPUT_CHOOSE_ACTION = 0x0802E44C
ROM_HANDLE_INPUT_CHOOSE_TARGET = 0x0802E688
ROM_HANDLE_INPUT_CHOOSE_MOVE = 0x0802EA24
ROM_CB2_BATTLE_MAIN = 0x08011114
ROM_CB2_OVERWORLD_BASIC = 0x080565BC
ROM_CB2_OVERWORLD = 0x080565C8
ROM_CB2_POKE_STORAGE = 0x0808CDAC
ROM_CB2_BUY_MENU = 0x0809ADCC
ROM_CB2_EVOLUTION_BEGIN = 0x080CDD00
ROM_CB2_EVOLUTION_LOAD = 0x080CE0D0
ROM_CB2_EVOLUTION_UPDATE = 0x080CE6F8
EVOLUTION_CB2S = frozenset({
    ROM_CB2_EVOLUTION_BEGIN,
    ROM_CB2_EVOLUTION_LOAD,
    ROM_CB2_EVOLUTION_UPDATE,
})
ROM_CB2_BAG_MENU_START = 0x08107F08
ROM_CB2_BAG_MENU_BATTLE = 0x08107F1C
ROM_CB2_BAG_MENU_RUN = 0x08107F30
ROM_CB2_PARTY_MENU_UPDATE = 0x0811EBF0
ROM_CB2_PARTY_MENU_INIT = 0x0811EC20
ROM_CB2_PARTY_MENU_ITEM = 0x08124CDC
ROM_CB2_PARTY_MENU_START = 0x08126F00
ROM_CB2_PARTY_MENU_FADE = 0x08128434
PARTY_MENU_CB2S = frozenset({
    ROM_CB2_PARTY_MENU_UPDATE,
    ROM_CB2_PARTY_MENU_INIT,
    ROM_CB2_PARTY_MENU_ITEM,
    ROM_CB2_PARTY_MENU_START,
    ROM_CB2_PARTY_MENU_FADE,
})
BAG_MENU_CB2S = frozenset({
    ROM_CB2_BAG_MENU_START,
    ROM_CB2_BAG_MENU_BATTLE,
    ROM_CB2_BAG_MENU_RUN,
})
ADDR_BATTLE_OUTCOME = 0x02023E8A
ADDR_DISPLAYED_STR_BATTLE = 0x0202298C
ADDR_STRING_VAR4 = 0x02021D18
ADDR_MAP_HEADER = 0x02036DFC
ADDR_OBJECT_EVENTS = 0x02036E38
ADDR_PLAYER_AVATAR = 0x02037078
ADDR_BAG_POCKETS = 0x0203988C       # 5 pockets x 8 bytes: 0=Items, 1=KeyItems, 2=Balls, 3=TMCase, 4=Berries
ADDR_NAMING_SCREEN_PTR = 0x0203998C # struct NamingScreenData *sNamingScreen
ADDR_OAK_SPEECH_PTR = 0x0203B108    # struct OakSpeechResources *sOakSpeechResources
ROM_CB2_NAMING_SCREEN = 0x0809FB58  # CB2_NamingScreen (Thumb | 1 in callback2)

# SaveBlock1 & SaveBlock2 internal offsets (pokefirered / pokeleafgreen)
SB1_POS_X = 0x0000           # s16
SB1_POS_Y = 0x0002           # s16
SB1_MAP_GROUP = 0x0004       # u8
SB1_MAP_NUM = 0x0005         # u8
SB1_MONEY = 0x0290           # u32 XOR encryptionKey
SB1_FLAGS = 0x0EE0           # bitfield array; badges are 0x820..0x827 (+0x104), Pokedex is 0x829 (+0x105 bit 1)
SB1_VARS = 0x1000            # u16 vars[256] for 0x4000..0x40FF
SB1_RIVAL_NAME = 0x3A4C      # 8 bytes
SB2_PLAYER_NAME = 0x0000     # 8 bytes
SB2_ENCRYPTION_KEY = 0x0F20  # u32

BADGE_NAMES = [
    "Boulder", "Cascade", "Thunder", "Rainbow",
    "Soul", "Marsh", "Volcano", "Earth",
]

SUBSTRUCT_ORDERS = [
    "GAEM", "GAME", "GEAM", "GEMA", "GMAE", "GMEA",
    "AGEM", "AGME", "AEGM", "AEMG", "AMGE", "AMEG",
    "EGAM", "EGMA", "EAGM", "EAMG", "EMGA", "EMAG",
    "MGAE", "MGEA", "MAGE", "MAEG", "MEGA", "MEAG",
]

FACING_MAP = {
    1: "DOWN",
    2: "UP",
    3: "LEFT",
    4: "RIGHT",
}

LEDGE_JUMP_BEHAVIOR_FOR_DIR = {
    "RIGHT": 0x38,
    "LEFT": 0x39,
    "UP": 0x3A,
    "DOWN": 0x3B,
}


@dataclass
class PokemonInfo:
    slot: int
    species_id: int
    species: str
    nickname: str
    level: int
    hp: int
    max_hp: int
    status: int
    moves: List[str] = field(default_factory=list)
    pp: List[int] = field(default_factory=list)

    @property
    def hp_pct(self) -> int:
        return int((self.hp / self.max_hp) * 100) if self.max_hp > 0 else 0

    def to_compact_dict(self) -> Dict[str, Any]:
        moves_str = [f"{m}({p})" for m, p in zip(self.moves, self.pp) if m != "-"]
        d: Dict[str, Any] = {
            "slot": self.slot,
            "name": self.species,
            "lv": self.level,
            "hp": f"{self.hp}/{self.max_hp}",
            "hp_pct": self.hp_pct,
            "status": _status_str(self.status),
            "moves": moves_str,
        }
        if self.nickname and self.nickname.lower() != self.species.lower():
            d["nick"] = self.nickname
        return d


@dataclass
class GameState:
    frame: int
    in_game: bool
    in_battle: bool
    battle_type: str
    field_locked: bool
    map_group: int
    map_num: int
    map_name: str
    is_indoors: bool
    map_w: int
    map_h: int
    x: int
    y: int
    facing: str
    player_name: str
    rival_name: str
    has_pokedex: bool
    key_items: List[str]
    bag_items: List[str]
    money: int
    badges: List[str]
    party: List[PokemonInfo]
    enemy: Optional[PokemonInfo]
    dialogue: str
    local_grid_ascii: str
    walkable_dirs: Dict[str, bool]
    nearby_npcs: List[Dict[str, Any]]
    warps: List[Dict[str, Any]] = field(default_factory=list)
    connections: List[Dict[str, Any]] = field(default_factory=list)
    signs: List[Dict[str, Any]] = field(default_factory=list)
    active_triggers: List[Dict[str, Any]] = field(default_factory=list)
    # Raw VMap & tileset pointers for full-map A* & ledge pathfinding (not serialized to LLM)
    vmap_w: int = 0
    vmap_h: int = 0
    vmap_tiles: bytes = b""
    pri_attr_off: int = 0
    sec_attr_off: int = 0
    naming_screen_type: str = "NONE"  # NONE | PLAYER | RIVAL | POKEMON
    active_battle_slot: int = 1
    enemy_battle_slot: int = 1
    items_pocket: List[str] = field(default_factory=list)
    map_memory_hud: str = ""
    hud_grid_html: str = ""
    cb2_ptr: int = 0
    ui_screen: str = "OVERWORLD"
    party_menu_slot: int = 0
    battle_action_cursor: int = 0
    battle_move_cursor: int = 0
    pc_box_mons: List[Dict[str, Any]] = field(default_factory=list)

    def to_llm_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "mode": "TITLE_OR_INTRO" if not self.in_game else ("BATTLE" if self.in_battle else "OVERWORLD"),
            "naming_screen": self.naming_screen_type,
            "map": f"{self.map_name} (g{self.map_group}:m{self.map_num})" if self.in_game else "Title / Intro",
            "map_size": [self.map_w, self.map_h],
            "indoors": self.is_indoors,
            "pos": [self.x, self.y],
            "facing": self.facing,
            "field_locked": self.field_locked,
            "has_pokedex": self.has_pokedex,
            "key_items": self.key_items,
            "badges": self.badges,
            "badge_count": len(self.badges),
            "money": self.money,
            "party": [p.to_compact_dict() for p in self.party],
        }
        if self.bag_items:
            d["bag_items"] = self.bag_items[:10]
        if self.in_battle:
            d["battle_type"] = self.battle_type
            d["active_battle_slot"] = self.active_battle_slot
            if self.enemy:
                d["enemy"] = self.enemy.to_compact_dict()
        else:
            d["walkable"] = dict(self.walkable_dirs)
            if self.connections:
                d["border_exits"] = [
                    {"dir": c["dir"], "to": c["to"], "target": c.get("target")}
                    for c in self.connections
                ]
            if self.warps:
                d["warps"] = [
                    {"x": w["x"], "y": w["y"], "to": w["to"]}
                    for w in self.warps[:10]
                ]
            if self.active_triggers:
                d["story_triggers"] = [
                    {"x": t["x"], "y": t["y"]} for t in self.active_triggers[:6]
                ]
            if self.nearby_npcs:
                d["objects_and_npcs"] = [
                    {"id": n["id"], "x": n["x"], "y": n["y"], "dist": n["dist"], "kind": n["kind"]}
                    for n in self.nearby_npcs[:10]
                ]
            if self.local_grid_ascii:
                d["local_map"] = self.local_grid_ascii
        if self.dialogue:
            d["dialogue"] = self.dialogue[:180]
        return d


def _status_str(status: int) -> str:
    if status == 0:
        return "OK"
    if status & 0x07:
        return "SLP"
    if status & 0x08:
        return "PSN"
    if status & 0x10:
        return "BRN"
    if status & 0x20:
        return "FRZ"
    if status & 0x40:
        return "PAR"
    if status & 0x80:
        return "TOX"
    return f"ST:{status}"


def decode_party_pokemon(raw: bytes, slot: int, tables: LeafGreenRomTables) -> Optional[PokemonInfo]:
    """Decode a 100-byte Gen 3 Party Pokemon struct."""
    if len(raw) < 100:
        return None
    pid, otid = struct.unpack_from("<II", raw, 0)
    if pid == 0 and otid == 0:
        return None

    nickname = decode_gen3_string(raw[8:18])
    key = pid ^ otid
    order = SUBSTRUCT_ORDERS[pid % 24]

    dec = bytearray(48)
    for i in range(12):
        word = struct.unpack_from("<I", raw, 32 + i * 4)[0] ^ key
        struct.pack_into("<I", dec, i * 4, word)

    g_idx = order.index("G") * 12
    a_idx = order.index("A") * 12

    species_id = struct.unpack_from("<H", dec, g_idx)[0]
    if species_id == 0 or species_id > 411:
        return None

    m1, m2, m3, m4 = struct.unpack_from("<HHHH", dec, a_idx)
    pp1, pp2, pp3, pp4 = struct.unpack_from("<BBBB", dec, a_idx + 8)

    status = struct.unpack_from("<I", raw, 80)[0]
    level = raw[84]
    hp, max_hp = struct.unpack_from("<HH", raw, 86)
    if level == 0 or level > 100 or max_hp == 0 or max_hp > 999 or hp > max_hp:
        return None

    return PokemonInfo(
        slot=slot,
        species_id=species_id,
        species=tables.species_name(species_id),
        nickname=nickname or tables.species_name(species_id),
        level=level,
        hp=hp,
        max_hp=max_hp,
        status=status,
        moves=[tables.move_name(m) for m in (m1, m2, m3, m4)],
        pp=[pp1, pp2, pp3, pp4],
    )


def decode_box_pokemon(raw: bytes, box: int, slot: int, tables: LeafGreenRomTables) -> Optional[Dict[str, Any]]:
    """Decode an 80-byte Gen 3 BoxPokemon struct into a compact dict."""
    if len(raw) < 80:
        return None
    pid, otid = struct.unpack_from("<II", raw, 0)
    if pid == 0 and otid == 0:
        return None
    nickname = decode_gen3_string(raw[8:18])
    key = pid ^ otid
    order = SUBSTRUCT_ORDERS[pid % 24]
    dec = bytearray(48)
    for i in range(12):
        word = struct.unpack_from("<I", raw, 32 + i * 4)[0] ^ key
        struct.pack_into("<I", dec, i * 4, word)
    g_idx = order.index("G") * 12
    species_id = struct.unpack_from("<H", dec, g_idx)[0]
    if species_id == 0 or species_id > 411:
        return None
    exp = struct.unpack_from("<I", dec, g_idx + 4)[0]
    approx_lv = max(1, min(100, int(round(exp ** (1.0 / 3.0))))) if exp > 0 else 1
    sp = tables.species_name(species_id)
    return {
        "box": box,
        "slot": slot,
        "species_id": species_id,
        "species": sp,
        "nickname": nickname or sp,
        "approx_lv": approx_lv,
    }


class LeafGreenRAMReader:
    """Reads live game state and computes warp-safe, ledge-aware A* paths over VMap."""

    def __init__(self, client: MGBAClient, tables: LeafGreenRomTables):
        self.client = client
        self.tables = tables

    def read_state(self) -> GameState:
        frame, _, _ = self.client.status()

        b1 = self.client.read_multi([
            (ADDR_SAVEBLOCK1_PTR, 4),         # 0
            (ADDR_SAVEBLOCK2_PTR, 4),         # 1
            (ADDR_VMAP, 12),                  # 2
            (ADDR_GMAIN + 0x439, 1),          # 3 inBattle flag byte
            (ADDR_LOCK_FIELD_CONTROLS, 1),    # 4
            (ADDR_PLAYER_PARTY_COUNT, 1),     # 5
            (ADDR_ENEMY_PARTY_COUNT, 1),      # 6
            (ADDR_BATTLE_TYPE_FLAGS, 4),      # 7
            (ADDR_MAP_HEADER, 0x1C),          # 8
            (ADDR_PLAYER_AVATAR, 0x20),       # 9
            (ADDR_PLAYER_PARTY, 600),         # 10
            (ADDR_ENEMY_PARTY, 600),          # 11
            (ADDR_DISPLAYED_STR_BATTLE, 120), # 12
            (ADDR_STRING_VAR4, 120),          # 13
            (ADDR_OBJECT_EVENTS, 0x240),      # 14
            (ADDR_BAG_POCKETS, 24),           # 15: Items (0), KeyItems (1), Balls (2)
            (ADDR_GMAIN + 0x04, 4),           # 16: gMain.callback2
            (ADDR_NAMING_SCREEN_PTR, 4),      # 17: sNamingScreen
            (ADDR_OAK_SPEECH_PTR, 4),         # 18: sOakSpeechResources
            (ADDR_BATTLER_PARTY_INDEXES, 4),  # 19: gBattlerPartyIndexes[0..1]
            (ADDR_BATTLER_CONTROLLER_FUNCS, 4), # 20: gBattlerControllerFuncs[0]
            (ADDR_ACTION_CURSOR, 1),          # 21: gActionSelectionCursor[0]
            (ADDR_MOVE_CURSOR, 1),            # 22: gMoveSelectionCursor[0]
            (ADDR_PARTY_MENU, 12),            # 23: gPartyMenu (slotId at +9)
            (ADDR_POKEMON_STORAGE_PTR, 4),    # 24: gPokemonStoragePtr
            (ADDR_START_MENU_WINDOW_ID, 1),   # 25: sStartMenuWindowId (0xFF=closed)
        ])

        sb1_ptr = struct.unpack("<I", b1[0])[0]
        sb2_ptr = struct.unpack("<I", b1[1])[0]
        vmap_w, vmap_h, vmap_ptr = struct.unpack("<iiI", b1[2])
        in_battle_flag = bool(b1[3][0] & 0x02)
        battle_ctrl_fn = (struct.unpack_from("<I", b1[20], 0)[0] & ~1) if len(b1) > 20 else 0
        battle_action_cursor = int(b1[21][0]) if len(b1) > 21 and b1[21] else 0
        battle_move_cursor = int(b1[22][0]) if len(b1) > 22 and b1[22] else 0
        party_menu_slot = int(struct.unpack_from("<b", b1[23], 9)[0]) if len(b1) > 23 and len(b1[23]) >= 10 else 0
        ps_ptr = struct.unpack("<I", b1[24])[0] if len(b1) > 24 and len(b1[24]) >= 4 else 0
        start_menu_win = int(b1[25][0]) if len(b1) > 25 and b1[25] else 0xFF
        cb2_ptr = struct.unpack("<I", b1[16])[0] & ~1
        in_party_menu_cb = cb2_ptr in PARTY_MENU_CB2S
        in_bag_menu_cb = cb2_ptr in BAG_MENU_CB2S
        battle_menu_ready = (
            cb2_ptr == ROM_CB2_BATTLE_MAIN
            and battle_ctrl_fn in (
                ROM_HANDLE_INPUT_CHOOSE_ACTION,
                ROM_HANDLE_INPUT_CHOOSE_MOVE,
                ROM_HANDLE_INPUT_CHOOSE_TARGET,
            )
        )
        # In Trainer battles sLockFieldControls stays 1 for the whole fight! Use exact
        # gBattlerControllerFuncs[0] AND cb2_ptr so field_locked=False ONLY when action/move menu awaits input.
        field_locked = (not battle_menu_ready) if in_battle_flag else bool(b1[4][0])
        party_count = min(b1[5][0], 6)
        enemy_count = min(b1[6][0], 6)
        battle_type_flags = struct.unpack("<I", b1[7])[0]
        naming_ptr = struct.unpack("<I", b1[17])[0]
        oak_speech_ptr = struct.unpack("<I", b1[18])[0]
        active_battler_idx = struct.unpack_from("<H", b1[19], 0)[0]
        if in_battle_flag and in_party_menu_cb:
            # Gen 3 battle party menu temporarily reorders gPlayerParty so the active battler is at index 0
            active_battle_slot = 1
        else:
            active_battle_slot = (active_battler_idx + 1) if (in_battle_flag and active_battler_idx < max(1, party_count)) else 1

        layout_ptr = struct.unpack_from("<I", b1[8], 0x00)[0]
        events_ptr = struct.unpack_from("<I", b1[8], 0x04)[0]
        conn_ptr = struct.unpack_from("<I", b1[8], 0x0C)[0]
        map_sec_id = b1[8][0x14]
        map_type = b1[8][0x17]
        is_indoors = map_type in (4, 8, 9)
        facing_dir = FACING_MAP.get(b1[9][0x04] & 0x0F, "DOWN")

        in_game = (0x02000000 <= sb1_ptr < 0x02040000) and (0x02000000 <= sb2_ptr < 0x02040000)

        x = y = map_group = map_num = money = 0
        has_pokedex = False
        player_name = ""
        rival_name = ""
        badges: List[str] = []
        key_items: List[str] = []
        bag_items: List[str] = []
        items_pocket: List[str] = []
        vars_raw = b""
        vmap_tiles = b""

        items_ptr, items_cap = struct.unpack_from("<IH", b1[15], 0)
        key_ptr, key_cap = struct.unpack_from("<IH", b1[15], 8)
        balls_ptr, balls_cap = struct.unpack_from("<IH", b1[15], 16)

        if in_game:
            regions2 = [
                (sb1_ptr + SB1_POS_X, 6),          # 0: x, y, mapGroup, mapNum
                (sb1_ptr + SB1_MONEY, 4),          # 1: encrypted money
                (sb1_ptr + SB1_FLAGS + 0x104, 2),  # 2: badge byte (+0) & pokedex byte (+1)
                (sb2_ptr + SB2_ENCRYPTION_KEY, 4), # 3: encryption key
                (sb2_ptr + SB2_PLAYER_NAME, 8),    # 4: player name
                (sb1_ptr + SB1_RIVAL_NAME, 8),     # 5: rival name
                (sb1_ptr + SB1_VARS, 256),         # 6: vars 0x4000..0x407F
            ]
            valid_vmap = (
                0x02000000 <= vmap_ptr < 0x02040000
                and 14 <= vmap_w <= 220
                and 14 <= vmap_h <= 220
                and (vmap_w * vmap_h * 2) <= 45000
            )
            vmap_idx = -1
            if valid_vmap:
                vmap_idx = len(regions2)
                regions2.append((vmap_ptr, vmap_w * vmap_h * 2))

            key_idx = -1
            if 0x02000000 <= key_ptr < 0x02040000 and 1 <= key_cap <= 40:
                key_idx = len(regions2)
                regions2.append((key_ptr, key_cap * 4))

            items_idx = -1
            if 0x02000000 <= items_ptr < 0x02040000 and 1 <= items_cap <= 60:
                items_idx = len(regions2)
                regions2.append((items_ptr, items_cap * 4))

            balls_idx = -1
            if 0x02000000 <= balls_ptr < 0x02040000 and 1 <= balls_cap <= 20:
                balls_idx = len(regions2)
                regions2.append((balls_ptr, balls_cap * 4))

            b2 = self.client.read_multi(regions2)
            x, y, map_group, map_num = struct.unpack("<hhBB", b2[0])
            raw_money = struct.unpack("<I", b2[1])[0]
            enc_key = struct.unpack("<I", b2[3])[0]
            money = raw_money ^ enc_key
            if money > 999999:
                money = 0
            badge_byte = b2[2][0]
            has_pokedex = bool(b2[2][1] & 0x02)  # FLAG_SYS_POKEDEX_GET = 0x829
            badges = [BADGE_NAMES[i] for i in range(8) if badge_byte & (1 << i)]
            player_name = decode_gen3_string(b2[4])
            rival_name = decode_gen3_string(b2[5])
            vars_raw = b2[6]

            if vmap_idx != -1:
                vmap_tiles = b2[vmap_idx]

            low_key = enc_key & 0xFFFF
            if key_idx != -1:
                kraw = b2[key_idx]
                for i in range(len(kraw) // 4):
                    iid, _q = struct.unpack_from("<HH", kraw, i * 4)
                    if 1 <= iid <= 376:
                        key_items.append(self.tables.item_name(iid))

            for b_idx in (items_idx, balls_idx):
                if b_idx != -1:
                    iraw = b2[b_idx]
                    for i in range(len(iraw) // 4):
                        iid, raw_q = struct.unpack_from("<HH", iraw, i * 4)
                        qty = raw_q ^ low_key
                        if 1 <= iid <= 376 and 1 <= qty <= 99:
                            iname = self.tables.item_name(iid)
                            bag_items.append(f"{iname} x{qty}")
                            if b_idx == items_idx:
                                items_pocket.append(iname)

        party: List[PokemonInfo] = []
        for i in range(party_count):
            mon = decode_party_pokemon(b1[10][i * 100:(i + 1) * 100], i + 1, self.tables)
            if mon:
                party.append(mon)

        enemy: Optional[PokemonInfo] = None
        enemy_battle_slot = 1
        if in_battle_flag:
            enemy_party: List[PokemonInfo] = []
            for i in range(6):
                emon = decode_party_pokemon(b1[11][i * 100:(i + 1) * 100], i + 1, self.tables)
                if emon is not None:
                    enemy_party.append(emon)
            enemy_act_idx = struct.unpack_from("<H", b1[19], 2)[0] if len(b1[19]) >= 4 else 0
            if 0 <= enemy_act_idx < len(enemy_party) and enemy_party[enemy_act_idx].hp > 0:
                enemy = enemy_party[enemy_act_idx]
                enemy_battle_slot = enemy_act_idx + 1
            else:
                enemy = next((em for em in enemy_party if em.hp > 0), enemy_party[0] if enemy_party else None)
                enemy_battle_slot = int(enemy.slot) if enemy is not None else 1

        battle_type = "NONE"
        if in_battle_flag:
            if battle_type_flags & 0x08:
                battle_type = "TRAINER"
            elif battle_type_flags & 0x80:
                battle_type = "SAFARI"
            else:
                battle_type = "WILD"

        # Detect exact Naming Screen target from RAM (CB2_NamingScreen + sNamingScreen->destBuffer)
        naming_screen_type = "NONE"
        if cb2_ptr == ROM_CB2_NAMING_SCREEN and (0x02000000 <= naming_ptr < 0x02040000):
            try:
                ns_meta = self.client.read_bytes(naming_ptr + 0x1E2C, 8)
                tmpl_num = ns_meta[0]
                dest_buf = struct.unpack_from("<I", ns_meta, 4)[0]
                if dest_buf == sb2_ptr + SB2_PLAYER_NAME or tmpl_num == 0:
                    naming_screen_type = "PLAYER"
                elif dest_buf == sb1_ptr + SB1_RIVAL_NAME or tmpl_num == 4:
                    naming_screen_type = "RIVAL"
                else:
                    naming_screen_type = "POKEMON"
            except Exception:
                naming_screen_type = "PLAYER" if not player_name else "POKEMON"

        # Never treat Title / Oak Intro Speech or uninitialized map (g0:m0 BattleColosseum_2P) as in_game!
        in_oak_speech = 0x02000000 <= oak_speech_ptr < 0x02040000
        if in_oak_speech or (map_group == 0 and map_num == 0) or not vmap_tiles:
            in_game = False
            in_battle_flag = False
            battle_type = "NONE"
            vmap_tiles = b""
            party = []
            enemy = None
            key_items = []
            bag_items = []
            items_pocket = []
            badges = []
            money = 0

        # Classify exact UI screen from live callback2 & battle controller function
        if not in_game:
            ui_screen = "NAMING" if naming_screen_type != "NONE" else "TITLE"
        elif naming_screen_type != "NONE":
            ui_screen = "NAMING"
        elif cb2_ptr in EVOLUTION_CB2S:
            ui_screen = "EVOLUTION"
        elif in_party_menu_cb:
            ui_screen = "PARTY_MENU"
        elif in_bag_menu_cb:
            ui_screen = "BAG_MENU"
        elif cb2_ptr == ROM_CB2_BUY_MENU:
            ui_screen = "BUY_MENU"
        elif cb2_ptr == ROM_CB2_POKE_STORAGE:
            ui_screen = "PC_STORAGE"
        elif in_battle_flag:
            if cb2_ptr == ROM_CB2_BATTLE_MAIN and battle_ctrl_fn == ROM_HANDLE_INPUT_CHOOSE_ACTION:
                ui_screen = "BATTLE_ACTION"
            elif cb2_ptr == ROM_CB2_BATTLE_MAIN and battle_ctrl_fn == ROM_HANDLE_INPUT_CHOOSE_MOVE:
                ui_screen = "BATTLE_MOVE"
            elif cb2_ptr == ROM_CB2_BATTLE_MAIN and battle_ctrl_fn == ROM_HANDLE_INPUT_CHOOSE_TARGET:
                ui_screen = "BATTLE_TARGET"
            else:
                ui_screen = "BATTLE_TEXT"
        elif cb2_ptr in (ROM_CB2_OVERWORLD, ROM_CB2_OVERWORLD_BASIC, 0):
            if field_locked and start_menu_win != 0xFF:
                ui_screen = "START_MENU"
            else:
                ui_screen = "OVERWORLD"
        else:
            ui_screen = "OTHER_MENU"

        # Dialogue snippet — avoid stale gDisplayedStringBattle when in Party/Bag/Shop/PC menus!
        dialogue = ""
        if in_battle_flag and ui_screen not in ("PARTY_MENU", "BAG_MENU"):
            dialogue = decode_gen3_string(b1[12])
        if not dialogue and (not in_game or field_locked or in_battle_flag or ui_screen in ("PARTY_MENU", "BAG_MENU")):
            cand = decode_gen3_string(b1[13])
            if len(cand) >= 3 and sum(c.isalnum() for c in cand) >= 3:
                dialogue = cand

        map_w, map_h, pri_attr_off, sec_attr_off = self.tables.read_map_layout_info(layout_ptr) if in_game else (0, 0, 0, 0)
        if in_game and (map_w == 0 or map_h == 0) and vmap_w > 14 and vmap_h > 14:
            map_w = vmap_w - 14
            map_h = vmap_h - 14

        # All active object events on current map (slots 1..15)
        nearby_npcs: List[Dict[str, Any]] = []
        obj_raw = b1[14]
        for idx in range(1, 16):
            off = idx * 36
            flags0 = obj_raw[off]
            if not (flags0 & 0x01):
                continue
            gfx_id = obj_raw[off + 0x05]
            npc_x, npc_y = struct.unpack_from("<hh", obj_raw, off + 0x10)
            npc_x -= 7
            npc_y -= 7
            dist = abs(npc_x - x) + abs(npc_y - y)
            kind = (
                "item_ball" if gfx_id == 92
                else ("cut_tree" if gfx_id == 95
                else ("rock" if gfx_id == 96
                else ("boulder" if gfx_id == 97
                else ("fossil" if gfx_id == 98 else "npc"))))
            )
            nearby_npcs.append({"id": idx, "x": npc_x, "y": npc_y, "dist": dist, "gfx": gfx_id, "kind": kind})
        nearby_npcs.sort(key=lambda o: o["dist"])

        warps: List[Dict[str, Any]] = []
        signs: List[Dict[str, Any]] = []
        active_triggers: List[Dict[str, Any]] = []
        connections: List[Dict[str, Any]] = []

        if in_game:
            warps = self.tables.read_map_warps(events_ptr)
            warps.sort(key=lambda w: abs(w["x"] - x) + abs(w["y"] - y))
            raw_signs, raw_triggers = self.tables.read_map_signs_and_triggers(events_ptr)
            signs = [s for s in raw_signs if s["kind"] == "sign"]

            # Filter coord_triggers to ONLY active triggers whose SaveBlock1 var matches trigger value!
            for tr in raw_triggers:
                var_id = tr["var"]
                if 0x4000 <= var_id < 0x4080 and len(vars_raw) >= (var_id - 0x4000 + 1) * 2:
                    cur_val = struct.unpack_from("<H", vars_raw, (var_id - 0x4000) * 2)[0]
                    if cur_val == tr["val"]:
                        active_triggers.append({"x": tr["x"], "y": tr["y"], "var": var_id})

            # Map border connections + exact walkable border exit tiles
            raw_conns = self.tables.read_map_connections(conn_ptr)
            if vmap_tiles and map_w > 0 and map_h > 0:
                for c in raw_conns:
                    cdir = c["dir"]
                    exit_tiles: List[List[int]] = []
                    if cdir == "NORTH":
                        for tx in range(map_w):
                            if self._is_walkable(vmap_tiles, vmap_w, vmap_h, tx, 0) and self._is_walkable(vmap_tiles, vmap_w, vmap_h, tx, -1):
                                exit_tiles.append([tx, 0])
                        if not exit_tiles:
                            exit_tiles = [[tx, 0] for tx in range(map_w) if self._is_walkable(vmap_tiles, vmap_w, vmap_h, tx, 0)]
                    elif cdir == "SOUTH":
                        for tx in range(map_w):
                            if self._is_walkable(vmap_tiles, vmap_w, vmap_h, tx, map_h - 1) and self._is_walkable(vmap_tiles, vmap_w, vmap_h, tx, map_h):
                                exit_tiles.append([tx, map_h - 1])
                        if not exit_tiles:
                            exit_tiles = [[tx, map_h - 1] for tx in range(map_w) if self._is_walkable(vmap_tiles, vmap_w, vmap_h, tx, map_h - 1)]
                    elif cdir == "WEST":
                        for ty in range(map_h):
                            if self._is_walkable(vmap_tiles, vmap_w, vmap_h, 0, ty) and self._is_walkable(vmap_tiles, vmap_w, vmap_h, -1, ty):
                                exit_tiles.append([0, ty])
                        if not exit_tiles:
                            exit_tiles = [[0, ty] for ty in range(map_h) if self._is_walkable(vmap_tiles, vmap_w, vmap_h, 0, ty)]
                    elif cdir == "EAST":
                        for ty in range(map_h):
                            if self._is_walkable(vmap_tiles, vmap_w, vmap_h, map_w - 1, ty) and self._is_walkable(vmap_tiles, vmap_w, vmap_h, map_w, ty):
                                exit_tiles.append([map_w - 1, ty])
                        if not exit_tiles:
                            exit_tiles = [[map_w - 1, ty] for ty in range(map_h) if self._is_walkable(vmap_tiles, vmap_w, vmap_h, map_w - 1, ty)]

                    target = exit_tiles[len(exit_tiles) // 2] if exit_tiles else None
                    connections.append({
                        **c,
                        "exit_tiles": exit_tiles,
                        "target": target,
                    })

        warp_coords = {(w["x"], w["y"]) for w in warps}
        sign_coords = {(s["x"], s["y"]) for s in signs}
        trig_coords = {(t["x"], t["y"]) for t in active_triggers}
        exit_coords = {(int(et[0]), int(et[1])) for c in connections for et in c.get("exit_tiles", [])}
        npc_kinds = {(n["x"], n["y"]): n.get("kind", "npc") for n in nearby_npcs}

        walkable_dirs = {"UP": True, "DOWN": True, "LEFT": True, "RIGHT": True}
        local_grid_ascii = ""
        if vmap_tiles and vmap_w > 0 and vmap_h > 0:
            npc_coords = set(npc_kinds.keys())
            walkable_dirs = {
                "UP": self._is_walkable(vmap_tiles, vmap_w, vmap_h, x, y - 1) and (x, y - 1) not in npc_coords,
                "DOWN": self._is_walkable(vmap_tiles, vmap_w, vmap_h, x, y + 1) and (x, y + 1) not in npc_coords,
                "LEFT": self._is_walkable(vmap_tiles, vmap_w, vmap_h, x - 1, y) and (x - 1, y) not in npc_coords,
                "RIGHT": self._is_walkable(vmap_tiles, vmap_w, vmap_h, x + 1, y) and (x + 1, y) not in npc_coords,
            }
            local_grid_ascii = self.render_ascii_grid(
                vmap_tiles, vmap_w, vmap_h, x, y,
                pri_attr_off, sec_attr_off,
                npc_kinds, warp_coords, exit_coords, trig_coords, sign_coords,
                rx=7, ry=5,
            )

        map_name = self.tables.exact_map_name(map_group, map_num, map_sec_id) if in_game else "Title / Intro"

        # Read PC Box 1 summary when inside a Pokemon Center so the model can restructure its team!
        pc_box_mons: List[Dict[str, Any]] = []
        if in_game and not in_battle_flag and "pokemoncenter" in map_name.lower() and (0x02000000 <= ps_ptr < 0x02040000):
            try:
                raw_box = self.client.read_bytes(ps_ptr + 4, 30 * 80)
                for bslot in range(30):
                    bmon = decode_box_pokemon(raw_box[bslot * 80:(bslot + 1) * 80], 1, bslot + 1, self.tables)
                    if bmon is not None:
                        pc_box_mons.append(bmon)
            except Exception:
                pass

        return GameState(
            frame=frame,
            in_game=in_game,
            in_battle=in_battle_flag,
            battle_type=battle_type,
            field_locked=field_locked,
            map_group=map_group,
            map_num=map_num,
            map_name=map_name,
            is_indoors=is_indoors,
            map_w=map_w,
            map_h=map_h,
            x=x,
            y=y,
            facing=facing_dir,
            player_name=player_name,
            rival_name=rival_name,
            has_pokedex=has_pokedex,
            key_items=key_items,
            bag_items=bag_items,
            money=money,
            badges=badges,
            party=party,
            enemy=enemy,
            dialogue=dialogue,
            local_grid_ascii=local_grid_ascii,
            walkable_dirs=walkable_dirs,
            nearby_npcs=nearby_npcs,
            warps=warps,
            connections=connections,
            signs=signs,
            active_triggers=active_triggers,
            vmap_w=vmap_w,
            vmap_h=vmap_h,
            vmap_tiles=vmap_tiles,
            pri_attr_off=pri_attr_off,
            sec_attr_off=sec_attr_off,
            naming_screen_type=naming_screen_type,
            active_battle_slot=active_battle_slot,
            enemy_battle_slot=enemy_battle_slot,
            items_pocket=items_pocket,
            cb2_ptr=cb2_ptr,
            ui_screen=ui_screen,
            party_menu_slot=party_menu_slot,
            battle_action_cursor=battle_action_cursor,
            battle_move_cursor=battle_move_cursor,
            pc_box_mons=pc_box_mons,
        )

    def _classify_tile_char(
        self,
        vmap_tiles: bytes,
        w: int,
        h: int,
        tx: int,
        ty: int,
        px: int,
        py: int,
        pri_attr_off: int,
        sec_attr_off: int,
        npc_kinds: Dict[Tuple[int, int], str],
        warp_coords: Set[Tuple[int, int]],
        exit_coords: Set[Tuple[int, int]],
        trig_coords: Set[Tuple[int, int]],
        sign_coords: Set[Tuple[int, int]],
    ) -> str:
        if tx == px and ty == py:
            return "P"
        pt = (tx, ty)
        if pt in npc_kinds:
            kind = npc_kinds[pt]
            return {"item_ball": "o", "cut_tree": "T", "rock": "R", "boulder": "B", "fossil": "F"}.get(kind, "N")
        if pt in warp_coords:
            return "W"
        if pt in exit_coords:
            return "E"
        if pt in trig_coords:
            return "!"
        if pt in sign_coords:
            return "S"
        beh = self._tile_behavior(vmap_tiles, w, h, tx, ty, pri_attr_off, sec_attr_off)
        if beh in (0x38, 0x39, 0x3A, 0x3B):
            return {0x38: ">", 0x39: "<", 0x3A: "^", 0x3B: "v"}[beh]
        if beh in (0x10, 0x11, 0x12, 0x13, 0x14, 0x15):
            return "~"
        if self._is_walkable(vmap_tiles, w, h, tx, ty):
            return "," if beh in (0x02, 0xD1) else "."
        return "#"

    def render_ascii_grid(
        self,
        vmap_tiles: bytes,
        w: int,
        h: int,
        px: int,
        py: int,
        pri_attr_off: int,
        sec_attr_off: int,
        npc_kinds: Dict[Tuple[int, int], str],
        warp_coords: Set[Tuple[int, int]],
        exit_coords: Set[Tuple[int, int]],
        trig_coords: Set[Tuple[int, int]],
        sign_coords: Set[Tuple[int, int]],
        rx: int = 7,
        ry: int = 5,
    ) -> str:
        rows = []
        for dy in range(-ry, ry + 1):
            row = [
                self._classify_tile_char(
                    vmap_tiles, w, h, px + dx, py + dy, px, py,
                    pri_attr_off, sec_attr_off,
                    npc_kinds, warp_coords, exit_coords, trig_coords, sign_coords,
                )
                for dx in range(-rx, rx + 1)
            ]
            rows.append("".join(row))
        return "\n".join(rows)

    # CODE QUALITY: Presentation helper embedded in RAM decoder module; candidate to move to `hud.py` / `web_ui.py`.
    def render_hud_html(self, state: GameState, visited: Optional[Set[Tuple[int, int]]] = None) -> str:
        """Render a rich 19x13 color-coded HTML map showing terrain, objects, and explored tiles."""
        if not state.vmap_tiles or state.vmap_w <= 0:
            return ""
        npc_kinds = {(n["x"], n["y"]): n.get("kind", "npc") for n in state.nearby_npcs}
        warp_coords = {(w["x"], w["y"]) for w in state.warps}
        sign_coords = {(s["x"], s["y"]) for s in state.signs}
        trig_coords = {(t["x"], t["y"]) for t in state.active_triggers}
        exit_coords = {(int(et[0]), int(et[1])) for c in state.connections for et in c.get("exit_tiles", [])}
        vset = visited or set()

        color_map = {
            "P": "#ffffff",
            "W": "#ffff00",
            "E": "#00ffff",
            "!": "#ff44ff",
            "N": "#ff77aa",
            "o": "#ffcc00",
            "T": "#ff8844",
            "R": "#cc9966",
            "S": "#aaddff",
            ">": "#ffaa00",
            "<": "#ffaa00",
            "^": "#ffaa00",
            "v": "#ffaa00",
            "~": "#3399ff",
            ",": "#33dd55",
            "#": "#355544",
        }
        lines = []
        for dy in range(-6, 7):
            spans = []
            for dx in range(-9, 10):
                tx, ty = state.x + dx, state.y + dy
                ch = self._classify_tile_char(
                    state.vmap_tiles, state.vmap_w, state.vmap_h, tx, ty, state.x, state.y,
                    state.pri_attr_off, state.sec_attr_off,
                    npc_kinds, warp_coords, exit_coords, trig_coords, sign_coords,
                )
                if ch == ".":
                    c = "#00ff66" if (tx, ty) in vset else "#3d7a55"
                else:
                    c = color_map.get(ch, "#00ff66")
                esc = "&lt;" if ch == "<" else ("&gt;" if ch == ">" else ch)
                if ch == "P":
                    spans.append(f'<b style="color:#ffffff;background:#0066cc;">P</b>')
                else:
                    spans.append(f'<span style="color:{c};">{esc}</span>')
            lines.append("".join(spans))
        legend = '<div style="font-size:10px;color:#99bbcc;margin-top:2px;">P=You W=Door E=Exit ,=Grass ~=Water &lt;&gt;v^=Ledge N=NPC</div>'
        return f'<pre style="margin:0;line-height:1.08;font-family:Courier New,monospace;font-size:12px;">{"\n".join(lines)}</pre>{legend}'

    @staticmethod
    def _is_walkable(vmap_tiles: bytes, w: int, h: int, x: int, y: int) -> bool:
        vx, vy = x + 7, y + 7
        if vx < 0 or vy < 0 or vx >= w or vy >= h:
            return False
        idx = (vy * w + vx) * 2
        if idx + 2 > len(vmap_tiles):
            return False
        val = struct.unpack_from("<H", vmap_tiles, idx)[0]
        collision = (val >> 10) & 0x03
        return collision == 0

    def _tile_behavior(
        self, vmap_tiles: bytes, w: int, h: int, x: int, y: int, pri_attr_off: int, sec_attr_off: int
    ) -> int:
        vx, vy = x + 7, y + 7
        if vx < 0 or vy < 0 or vx >= w or vy >= h:
            return 0
        idx = (vy * w + vx) * 2
        if idx + 2 > len(vmap_tiles):
            return 0
        metatile_id = struct.unpack_from("<H", vmap_tiles, idx)[0] & 0x03FF
        return self.tables.metatile_behavior(metatile_id, pri_attr_off, sec_attr_off)

    def find_path(
        self,
        state: GameState,
        target_x: int,
        target_y: int,
        max_steps: int = 120,
        avoid_warps: bool = True,
        forbidden_tiles: Optional[Set[Tuple[int, int]]] = None,
        blocked_edges: Optional[Set[Tuple[Tuple[int, int], Tuple[int, int]]]] = None,
        require_goal: bool = False,
        edge_weights: Optional[Dict[Tuple[Tuple[int, int], Tuple[int, int]], float]] = None,
    ) -> List[str]:
        """Full-map A* pathfinder avoiding non-goal doors/warps and supporting one-way ledge jumps."""
        if not state.vmap_tiles or state.vmap_w <= 0:
            return []
        start = (state.x, state.y)
        goal = (target_x, target_y)
        if start == goal:
            return []

        npc_coords = {(n["x"], n["y"]) for n in state.nearby_npcs}
        warp_coords = {(w["x"], w["y"]) for w in state.warps}
        blocked_warps = (warp_coords - {goal}) if avoid_warps else set()
        if forbidden_tiles:
            blocked_warps = blocked_warps | (set(forbidden_tiles) - {goal})

        open_heap: List[Tuple[float, float, int, Tuple[int, int]]] = [
            (float(abs(target_x - state.x) + abs(target_y - state.y)), 0.0, 0, start)
        ]
        came_from: Dict[Tuple[int, int], Tuple[Tuple[int, int], Tuple[str, ...]]] = {}
        g_score: Dict[Tuple[int, int], float] = {start: 0.0}
        step_score: Dict[Tuple[int, int], int] = {start: 0}

        dirs = [("UP", 0, -1), ("DOWN", 0, 1), ("LEFT", -1, 0), ("RIGHT", 1, 0)]
        best_node = start
        best_dist = abs(target_x - state.x) + abs(target_y - state.y)

        if state.is_indoors and state.map_w > 0 and state.map_h > 0:
            min_x, max_x = 0, state.map_w - 1
            min_y, max_y = 0, state.map_h - 1
        else:
            min_x, max_x = -2, (state.map_w + 1 if state.map_w > 0 else state.vmap_w - 12)
            min_y, max_y = -2, (state.map_h + 1 if state.map_h > 0 else state.vmap_h - 12)

        while open_heap:
            _, g, steps_used, cur = heapq.heappop(open_heap)
            if cur == goal:
                best_node = cur
                break
            if steps_used >= max_steps:
                continue
            if g > g_score.get(cur, 1e18):
                continue

            cx, cy = cur
            for dname, dx, dy in dirs:
                nx, ny = cx + dx, cy + dy
                if nx < min_x or nx > max_x or ny < min_y or ny > max_y:
                    continue
                nxt = (nx, ny)
                if blocked_edges and (cur, nxt) in blocked_edges:
                    continue

                if nxt == goal:
                    steps_tuple: Optional[Tuple[str, ...]] = (dname,)
                    land = nxt
                elif nxt in npc_coords or nxt in blocked_warps:
                    steps_tuple = None
                    land = nxt
                elif self._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, nx, ny):
                    steps_tuple = (dname,)
                    land = nxt
                else:
                    # Check one-way ledge jump in direction dname!
                    beh = self._tile_behavior(
                        state.vmap_tiles, state.vmap_w, state.vmap_h, nx, ny, state.pri_attr_off, state.sec_attr_off
                    )
                    lx, ly = cx + 2 * dx, cy + 2 * dy
                    land = (lx, ly)
                    if (
                        beh == LEDGE_JUMP_BEHAVIOR_FOR_DIR[dname]
                        and land not in npc_coords
                        and land not in blocked_warps
                        and self._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, lx, ly)
                    ):
                        steps_tuple = (dname, dname)
                    else:
                        steps_tuple = None

                if steps_tuple is None:
                    continue

                extra_w = 0.0
                if edge_weights:
                    extra_w = max(0.0, float(edge_weights.get((cur, nxt), 0.0)))
                ng = g + float(len(steps_tuple)) + extra_w
                nsteps = steps_used + len(steps_tuple)
                if nsteps <= max_steps and ng < g_score.get(land, 1e18):
                    g_score[land] = ng
                    step_score[land] = nsteps
                    came_from[land] = (cur, steps_tuple)
                    dist = abs(target_x - land[0]) + abs(target_y - land[1])
                    if dist < best_dist:
                        best_dist = dist
                        best_node = land
                    heapq.heappush(open_heap, (ng + float(dist), ng, nsteps, land))

        if best_node == start or (require_goal and best_node != goal):
            return []

        chunks: List[Tuple[str, ...]] = []
        node = best_node
        while node in came_from:
            prev, st = came_from[node]
            chunks.append(st)
            node = prev
        chunks.reverse()
        path: List[str] = [d for ch in chunks for d in ch]

        # If target is an NPC/sign/blocked non-warp tile, stop adjacent rather than bumping into it
        if best_node == goal and goal not in warp_coords and (
            goal in npc_coords or not self._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, target_x, target_y)
        ):
            path = path[:-1]
        return path[:max_steps]

    def find_adjacent_interaction_path(
        self,
        state: GameState,
        target_x: int,
        target_y: int,
        forbidden_tiles: Optional[Set[Tuple[int, int]]] = None,
        blocked_edges: Optional[Set[Tuple[Tuple[int, int], Tuple[int, int]]]] = None,
        edge_weights: Optional[Dict[Tuple[Tuple[int, int], Tuple[int, int]], float]] = None,
    ) -> Optional[Tuple[List[str], str]]:
        """Find shortest warp-safe path to an adjacent (or 2-tile counter) walkable tile facing (target_x, target_y)."""
        npc_coords = {(n["x"], n["y"]) for n in state.nearby_npcs}
        warp_coords = {(w["x"], w["y"]) for w in state.warps}
        forbid = set(forbidden_tiles or set()) | warp_coords

        def _pick_best(candidates: List[Tuple[int, int, str]]) -> Optional[Tuple[List[str], str]]:
            best: Optional[Tuple[List[str], str]] = None
            for ax, ay, face_dir in candidates:
                if (ax, ay) == (state.x, state.y):
                    return ([], face_dir)
                if (ax, ay) in npc_coords or (ax, ay) in forbid:
                    continue
                if not self._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, ax, ay):
                    continue
                p = self.find_path(
                    state, ax, ay, max_steps=240, avoid_warps=True,
                    forbidden_tiles=forbidden_tiles, blocked_edges=blocked_edges,
                    require_goal=True, edge_weights=edge_weights,
                )
                if p and (best is None or len(p) < len(best[0])):
                    best = (p, face_dir)
            return best

        adj_candidates = [
            (target_x, target_y + 1, "UP"),     # stand below, face UP (preferred for signs/tables!)
            (target_x, target_y - 1, "DOWN"),   # stand above, face DOWN
            (target_x - 1, target_y, "RIGHT"),  # stand left, face RIGHT
            (target_x + 1, target_y, "LEFT"),   # stand right, face LEFT
        ]
        best = _pick_best(adj_candidates)
        if best is not None:
            return best

        # Counter fallback (Nurse Joy, Mart clerks): 2 tiles away across a 1-tile counter
        counter_candidates = [
            (target_x, target_y + 2, "UP"),
            (target_x, target_y - 2, "DOWN"),
            (target_x - 2, target_y, "RIGHT"),
            (target_x + 2, target_y, "LEFT"),
        ]
        return _pick_best(counter_candidates)

    def find_blocking_objects(
        self,
        state: GameState,
        target_x: int,
        target_y: int,
        max_steps: int = 240,
        avoid_warps: bool = True,
        forbidden_tiles: Optional[Set[Tuple[int, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """When terrain-plus-NPC A* fails, check if ignoring NPCs/objects reveals which object(s) block the path."""
        if not getattr(state, "nearby_npcs", None) or not getattr(state, "vmap_tiles", b""):
            return []
        saved_npcs = list(state.nearby_npcs)
        npc_by_pos = {(int(n["x"]), int(n["y"])): n for n in saved_npcs}
        try:
            state.nearby_npcs = []
            path = self.find_path(
                state, target_x, target_y, max_steps=max_steps,
                avoid_warps=avoid_warps, forbidden_tiles=forbidden_tiles, require_goal=True,
            )
        finally:
            state.nearby_npcs = saved_npcs
        if not path:
            return []
        deltas = {"UP": (0, -1), "DOWN": (0, 1), "LEFT": (-1, 0), "RIGHT": (1, 0)}
        cx, cy = state.x, state.y
        blockers: List[Dict[str, Any]] = []
        seen: Set[Tuple[int, int]] = set()
        for step_d in path:
            dx, dy = deltas.get(step_d, (0, 0))
            cx += dx
            cy += dy
            if (cx, cy) in npc_by_pos and (cx, cy) not in seen:
                seen.add((cx, cy))
                n = npc_by_pos[(cx, cy)]
                blockers.append({"x": int(n["x"]), "y": int(n["y"]), "kind": n.get("kind", "npc")})
        return blockers

    def read_active_shop_items(self) -> List[str]:
        """Read the live Mart item names from sShopData in RAM when a Mart buy menu is open."""
        try:
            raw = self.client.read_bytes(ADDR_SHOP_DATA, 0x18)
            item_list_ptr = struct.unpack_from("<I", raw, 4)[0]
            item_count = struct.unpack_from("<H", raw, 16)[0]
            if not (0x08000000 <= item_list_ptr < 0x0A000000 or 0x02000000 <= item_list_ptr < 0x02040000):
                return []
            if not (1 <= item_count <= 40):
                return []
            ids_raw = self.client.read_bytes(item_list_ptr, item_count * 2)
            out: List[str] = []
            for i in range(item_count):
                iid = struct.unpack_from("<H", ids_raw, i * 2)[0]
                if iid == 0:
                    break
                out.append(self.tables.item_name(iid))
            return out
        except Exception:
            return []
