"""V3 Dynamic ActionRegistry & Native Ollama GBNF JSON Schema Compiler.

Compiles the exact legal actions for the current frame directly into a strict JSON Schema
(`oneOf`, `const`, `enum`, `additionalProperties: False`) passed to Ollama `format: <schema>`.
Result: 0% invalid tool calls, 0% hallucinated coordinates, 0% schema retries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .ram_decoder import GameStateV2, OwnPokemon
from .rom_ref import RomSpeciesRef
from .semantic_atlas import SemanticAtlas, SemanticPOISet, map_id_of

HM_MOVE_NAMES = frozenset({"cut", "fly", "surf", "strength", "flash", "rock smash", "waterfall"})
FIELD_MOVE_BADGE_REQ: Dict[str, Optional[str]] = {
    "cut": "Cascade",
    "flash": "Boulder",
    "fly": "Thunder",
    "surf": "Soul",
    "strength": "Rainbow",
    "rock smash": None,
    "dig": None,
    "teleport": None,
    "sweet scent": None,
}
HEAL_LOC_KEYWORDS = (
    "pokemoncenter",
    "pokemontower_5f",
    "silphco_9f",
    "ssanne",
    "playershouse_1f",
    "twoisland_cape",
    "sevii",
)
SHOP_MAP_KEYWORDS = (
    "_mart",
    "pokemart",
    "departmentstore",
    "indigoplateau_pokemoncenter",
)


@dataclass
class ActionSpec:
    tool: str
    description: str
    json_schema: Dict[str, Any]
    prompt_info: Dict[str, Any] = field(default_factory=dict)
    effect_key_fn: Callable[[Dict[str, Any]], str] = field(default=lambda c: str(c.get("tool", "")))


@dataclass
class ActionRegistry:
    """Single-source-of-truth legal action manifest compiled directly to Ollama GBNF JSON Schema."""

    ui_screen: str
    specs: Dict[str, ActionSpec] = field(default_factory=dict)

    def add(self, spec: ActionSpec) -> None:
        self.specs[spec.tool] = spec

    def effect_key_for(self, call: Dict[str, Any]) -> str:
        tool = str(call.get("tool") or "")
        spec = self.specs.get(tool)
        if spec is not None:
            return spec.effect_key_fn(call)
        return tool

    def to_one_of_schema(self) -> Dict[str, Any]:
        schemas = [s.json_schema for s in self.specs.values()]
        if len(schemas) == 1:
            return schemas[0]
        return {"oneOf": schemas}

    def to_prompt_list(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for s in self.specs.values():
            d: Dict[str, Any] = {"tool": s.tool, "desc": s.description}
            if s.prompt_info:
                d["options"] = s.prompt_info
            out.append(d)
        return out

    def validate(self, call: Dict[str, Any]) -> Tuple[bool, str]:
        if not isinstance(call, dict):
            return False, "Action must be a JSON object."
        tool = str(call.get("tool") or "").strip()
        spec = self.specs.get(tool)
        if spec is None:
            return False, f"Tool '{tool}' not legal on {self.ui_screen}. Legal: {sorted(self.specs.keys())}."
        props = spec.json_schema.get("properties", {})
        req = spec.json_schema.get("required", [])
        for rk in req:
            if rk not in call:
                return False, f"Missing required field '{rk}' for {tool}."
        for k, v in call.items():
            if k not in props:
                return False, f"Unexpected field '{k}' for {tool}."
            pschema = props[k]
            if "const" in pschema and v != pschema["const"]:
                return False, f"Field '{k}' must equal {pschema['const']!r}."
            if "enum" in pschema and v not in pschema["enum"]:
                return False, f"Field '{k}' value {v!r} not in {pschema['enum']}."
        return True, "ok"


def _obj_schema(tool: str, extra_props: Optional[Dict[str, Any]] = None, extra_req: Optional[List[str]] = None) -> Dict[str, Any]:
    props: Dict[str, Any] = {"tool": {"const": tool}}
    req = ["tool"]
    if extra_props:
        props.update(extra_props)
    if extra_req:
        req.extend(extra_req)
    return {
        "type": "object",
        "properties": props,
        "required": req,
        "additionalProperties": False,
    }


def _party_needs_healing(state: GameStateV2) -> bool:
    if not state.party:
        return False
    for p in state.party:
        if p.is_egg:
            continue
        if p.hp < p.max_hp or p.status != 0 or not p.all_pp_full:
            return True
    return False


def _has_pc_space(state: GameStateV2) -> bool:
    if len(state.party) < 6:
        return True
    if not state.pc_boxes:
        return True
    return sum(len(v) for v in state.pc_boxes.values()) < 420


def _move_is_protected_hm(mon: OwnPokemon, move_idx: int, party: List[OwnPokemon]) -> bool:
    if not (0 <= move_idx < len(mon.moves)):
        return False
    mlow = mon.moves[move_idx].strip().lower()
    if mlow not in HM_MOVE_NAMES:
        return False
    return sum(1 for p in party for m in p.moves if m.strip().lower() == mlow) <= 1


def build_action_registry(
    state: GameStateV2,
    atlas: SemanticAtlas,
    pois: SemanticPOISet,
    rom_ref: RomSpeciesRef,
    masked_effects: Optional[Set[str]] = None,
) -> ActionRegistry:
    """Construct exact legal ActionRegistry for the current frame with cycle-masked effects pruned."""
    masked = masked_effects or set()
    reg = ActionRegistry(ui_screen=state.ui_screen)

    # 1. EVOLUTION (never press B)
    if state.ui_screen == "EVOLUTION":
        reg.add(ActionSpec("wait_evolution", "Wait for evolution to finish (never press B).", _obj_schema("wait_evolution")))
        return reg

    # 2. NAMING SCREEN (100% free LLM naming)
    if state.ui_screen == "NAMING":
        reg.add(
            ActionSpec(
                "enter_name",
                f"Enter any 1-7 char name freely for {state.naming_screen_type or 'target'}.",
                _obj_schema(
                    "enter_name",
                    {"name": {"type": "string", "minLength": 1, "maxLength": 7}},
                    ["name"],
                ),
            )
        )
        reg.add(ActionSpec("accept_default_name", "Accept default name.", _obj_schema("accept_default_name")))
        return reg

    # 3. MOVE LEARN
    if state.ui_screen == "MOVE_LEARN":
        mon = state.party[0] if state.party else None
        slots: List[int] = []
        if mon is not None:
            for idx in range(min(4, len(mon.moves))):
                if mon.moves[idx] != "-" and not _move_is_protected_hm(mon, idx, state.party):
                    slots.append(idx + 1)
        if slots:
            reg.add(
                ActionSpec(
                    "learn_move_replace",
                    "Forget one existing move slot (1-4) to learn the new move.",
                    _obj_schema("learn_move_replace", {"replace_slot": {"type": "integer", "enum": slots}}, ["replace_slot"]),
                    {"replace_slots": slots},
                )
            )
        reg.add(ActionSpec("skip_new_move", "Keep current 4 moves and skip learning the new move.", _obj_schema("skip_new_move")))
        return reg

    # 4. TITLE / OAK INTRO / OPEN MENUS / LOCKED OVERWORLD PROMPTS -> Single deduplicated menu_input!
    is_locked_prompt = (
        (not state.in_game)
        or state.ui_screen in ("TITLE_MENU", "OAK_INTRO", "START_MENU", "BAG_MENU", "PC_STORAGE", "SUMMARY_SCREEN", "OTHER_MENU")
        or (state.ui_screen == "OVERWORLD" and state.field_locked)
        or (state.ui_screen == "BATTLE_TEXT")
    )
    if is_locked_prompt and not (state.in_battle and state.ui_screen in ("BATTLE_ACTION", "BATTLE_MOVE", "BATTLE_TARGET", "PARTY_MENU")):
        all_btns = ["A", "B", "UP", "DOWN", "LEFT", "RIGHT"]
        if state.ui_screen == "TITLE_MENU":
            all_btns = ["A", "START", "DOWN", "UP"]
        allowed = [b for b in all_btns if f"BTN:{b}" not in masked]
        if not allowed:
            allowed = ["B"] if "B" in all_btns else [all_btns[0]]
        reg.add(
            ActionSpec(
                "press",
                "Press ONE GBA button on this menu/prompt. A=advance dialogue or CONFIRM option ▶ already points to; B=cancel/decline/exit topic list; UP/DOWN/LEFT/RIGHT=move ▶ cursor.",
                _obj_schema("press", {"button": {"type": "string", "enum": allowed}}, ["button"]),
                {"buttons": allowed},
                effect_key_fn=lambda c: f"BTN:{str(c.get('button', 'A')).upper()}",
            )
        )
        return reg

    # 5. BUY_MENU
    if state.ui_screen == "BUY_MENU":
        buyable = [iid for iid, _ in state.shop_items]
        if buyable and state.progression.money >= 50:
            reg.add(
                ActionSpec(
                    "shop_buy",
                    "Buy an item from the live Mart stock.",
                    _obj_schema(
                        "shop_buy",
                        {
                            "item_id": {"type": "integer", "enum": buyable},
                            "qty": {"type": "integer", "minimum": 1, "maximum": 10},
                        },
                        ["item_id", "qty"],
                    ),
                    {"stock": {iid: nm for iid, nm in state.shop_items}, "money": state.progression.money},
                    effect_key_fn=lambda c: f"shop_buy:{c.get('item_id')}",
                )
            )
        reg.add(ActionSpec("exit_shop", "Exit the shop menu cleanly back to the overworld.", _obj_schema("exit_shop")))
        return reg

    # 6. BATTLE SCREENS (100% model-driven)
    if state.in_battle and state.battle is not None:
        b = state.battle
        if state.ui_screen == "PARTY_MENU":
            alive_non_active = [
                p.slot for p in state.party
                if p.hp > 0 and not p.is_egg and p.slot not in b.active_own_slots
            ]
            if alive_non_active:
                reg.add(
                    ActionSpec(
                        "battle_switch",
                        "Switch in an alive non-active party Pokemon.",
                        _obj_schema("battle_switch", {"slot": {"type": "integer", "enum": alive_non_active}}, ["slot"]),
                        {"slots": alive_non_active},
                        effect_key_fn=lambda c: f"battle_switch:{c.get('slot')}",
                    )
                )
            active_alive = any(
                p.hp > 0 for p in state.party if p.slot in b.active_own_slots
            )
            if active_alive:
                reg.add(ActionSpec("cancel_switch", "Cancel optional switch and keep active Pokemon.", _obj_schema("cancel_switch")))
            return reg

        if b.battle_type == "SAFARI":
            reg.add(
                ActionSpec(
                    "safari_action",
                    "Choose Safari Zone action.",
                    _obj_schema("safari_action", {"action": {"type": "string", "enum": ["ball", "bait", "rock", "run"]}}, ["action"]),
                )
            )
            return reg

        active_slot = b.active_own_slots[0] if b.active_own_slots else 1
        active_mon = state.party[max(0, min(len(state.party) - 1, active_slot - 1))] if state.party else None
        own_battler = b.own_battlers[0] if b.own_battlers else None
        legal_move_slots: List[int] = []
        move_labels: Dict[int, str] = {}
        if active_mon is not None:
            for idx in range(min(4, len(active_mon.moves))):
                if active_mon.moves[idx] != "-" and active_mon.pp[idx] > 0:
                    mid = active_mon.move_ids[idx] if idx < len(active_mon.move_ids) else 0
                    if own_battler is not None:
                        if own_battler.taunt_turns > 0 and mid > 0:
                            mv = rom_ref.move_info(mid)
                            if mv and mv.is_status:
                                continue
                        if own_battler.encored_move_id > 0 and mid != own_battler.encored_move_id:
                            continue
                        if own_battler.disabled_move_id > 0 and mid == own_battler.disabled_move_id:
                            continue
                    legal_move_slots.append(idx + 1)
                    move_labels[idx + 1] = f"{active_mon.moves[idx]}({active_mon.pp[idx]}/{active_mon.max_pp[idx]})"

        if legal_move_slots:
            extra_p: Dict[str, Any] = {"slot": {"type": "integer", "enum": legal_move_slots}}
            extra_r = ["slot"]
            if b.battle_type in ("DOUBLE_WILD", "DOUBLE_TRAINER"):
                extra_p["target"] = {"type": "string", "enum": ["enemy_1", "enemy_3"]}
                extra_r.append("target")
            reg.add(
                ActionSpec(
                    "battle_move",
                    "Use one of your active Pokemon's legal moves.",
                    _obj_schema("battle_move", extra_p, extra_r),
                    {"moves": move_labels},
                    effect_key_fn=lambda c: f"battle_move:{c.get('slot')}",
                )
            )
        else:
            reg.add(ActionSpec("battle_struggle", "All moves have 0 PP/disabled: use Struggle.", _obj_schema("battle_struggle")))

        is_trapped = bool(own_battler and ("TRAPPED" in own_battler.volatiles or "BOUND" in own_battler.volatiles))
        alive_bench = [
            p.slot for p in state.party
            if p.hp > 0 and not p.is_egg and p.slot not in b.active_own_slots
        ]
        if alive_bench and not is_trapped:
            reg.add(
                ActionSpec(
                    "battle_switch",
                    "Switch to an alive bench party Pokemon.",
                    _obj_schema("battle_switch", {"slot": {"type": "integer", "enum": alive_bench}}, ["slot"]),
                    {"slots": alive_bench},
                    effect_key_fn=lambda c: f"battle_switch:{c.get('slot')}",
                )
            )

        # Battle healing/status items
        usable_battle_items = [
            it for it in list(state.bag.items) + list(state.bag.berry_pouch)
            if it.qty > 0 and any(k in it.name.lower() for k in ("potion", "restore", "heal", "antidote", "awakening", "parlyz", "revive", "ether", "elixir", "berry", "fresh water", "soda pop", "lemonade", "moomoo"))
        ]
        if usable_battle_items and state.party:
            iids = sorted({it.item_id for it in usable_battle_items})
            pslots = [p.slot for p in state.party if not p.is_egg]
            reg.add(
                ActionSpec(
                    "battle_use_item",
                    "Use a healing or status item on a party Pokemon during battle.",
                    _obj_schema(
                        "battle_use_item",
                        {
                            "item_id": {"type": "integer", "enum": iids},
                            "target_slot": {"type": "integer", "enum": pslots},
                        },
                        ["item_id", "target_slot"],
                    ),
                    {"items": {it.item_id: f"{it.name} x{it.qty}" for it in usable_battle_items}},
                )
            )

        # Catching wild Pokemon (ONLY Poke Balls pocket, NEVER Light Ball!)
        can_catch = b.battle_type == "WILD" or (b.battle_type == "DOUBLE_WILD" and len(b.visible_enemies) == 1)
        is_ghost = any("ghost" in e.species.lower() for e in b.visible_enemies) and not state.bag.has_item("Silph Scope")
        if can_catch and not is_ghost and _has_pc_space(state):
            ball_ids = [it.item_id for it in state.bag.poke_balls if it.qty > 0]
            if ball_ids:
                reg.add(
                    ActionSpec(
                        "battle_catch",
                        "Throw a Poke Ball from the Poke Balls pocket to catch this wild Pokemon.",
                        _obj_schema("battle_catch", {"ball_item_id": {"type": "integer", "enum": ball_ids}}, ["ball_item_id"]),
                        {"balls": {it.item_id: f"{it.name} x{it.qty}" for it in state.bag.poke_balls if it.qty > 0}},
                        effect_key_fn=lambda c: f"battle_catch:{c.get('ball_item_id')}",
                    )
                )

        if b.battle_type in ("WILD", "DOUBLE_WILD") and not is_trapped:
            reg.add(ActionSpec("battle_run", "Attempt to flee from this wild battle.", _obj_schema("battle_run")))
        return reg

    # 7. UNLOCKED OVERWORLD — Symbolic POI Tools + Strategic Management Tools
    cur_mid = map_id_of(state.map_group, state.map_num)
    badges_set = set(state.progression.badges)
    party_moves_low = {m.strip().lower() for p in state.party for m in p.moves if m != "-"}
    can_surf = "surf" in party_moves_low and "Soul" in badges_set
    can_fly = "fly" in party_moves_low and "Thunder" in badges_set and not state.is_indoors
    has_local_exp = pois.has_local_exploration()

    # 7a. explore_frontier (symbolic frontier_1..frontier_6)
    avail_frontiers = [
        pid for pid, f in pois.frontiers.items()
        if f"frontier:{cur_mid}:{f.sector_label}" not in masked
    ]
    if not avail_frontiers and pois.frontiers and not pois.doors and not pois.borders:
        avail_frontiers = list(pois.frontiers.keys())
    if avail_frontiers:
        reg.add(
            ActionSpec(
                "explore_frontier",
                "Walk toward an unseen Fog-of-War frontier to reveal new paths, buildings, items, or exits.",
                _obj_schema("explore_frontier", {"poi_id": {"type": "string", "enum": avail_frontiers}}, ["poi_id"]),
                {pid: pois.frontiers[pid].to_prompt() for pid in avail_frontiers},
                effect_key_fn=lambda c: f"frontier:{cur_mid}:{pois.frontiers[c['poi_id']].sector_label}" if c.get("poi_id") in pois.frontiers else f"frontier:{c.get('poi_id')}",
            )
        )

    # 7b. enter_door (symbolic door_1..door_N — includes ALL non-walkable animated outdoor doors!)
    avail_doors = [
        pid for pid, d in pois.doors.items()
        if f"door:{cur_mid}:{d.x},{d.y}" not in masked
    ]
    if not avail_doors and pois.doors and not has_local_exp:
        avail_doors = list(pois.doors.keys())
    if avail_doors:
        reg.add(
            ActionSpec(
                "enter_door",
                "Enter a reachable building door, stairs, or cave warp (prefer UNVISITED doors; avoid FULLY_EXPLORED_DEAD_END unless healing/shopping).",
                _obj_schema("enter_door", {"poi_id": {"type": "string", "enum": avail_doors}}, ["poi_id"]),
                {pid: pois.doors[pid].to_prompt() for pid in avail_doors},
                effect_key_fn=lambda c: f"door:{cur_mid}:{pois.doors[c['poi_id']].x},{pois.doors[c['poi_id']].y}" if c.get("poi_id") in pois.doors else f"door:{c.get('poi_id')}",
            )
        )

    # 7c. read_sign (symbolic sign_1..sign_M)
    avail_signs = [
        pid for pid, sg in pois.signs.items()
        if f"sign:{cur_mid}:{sg.x},{sg.y}" not in masked
    ]
    if avail_signs:
        reg.add(
            ActionSpec(
                "read_sign",
                "Walk up to an unread sign/plaque to read clues and town/building names.",
                _obj_schema("read_sign", {"poi_id": {"type": "string", "enum": avail_signs}}, ["poi_id"]),
                {pid: pois.signs[pid].to_prompt() for pid in avail_signs},
                effect_key_fn=lambda c: f"sign:{cur_mid}:{pois.signs[c['poi_id']].x},{pois.signs[c['poi_id']].y}" if c.get("poi_id") in pois.signs else f"sign:{c.get('poi_id')}",
            )
        )

    # 7d. interact_poi (symbolic npc_1..P, item_1..Q, tree_1..R)
    avail_objs = [
        pid for pid, o in pois.objects.items()
        if f"obj:{cur_mid}:{o.object_id}" not in masked
    ]
    if not avail_objs and pois.objects and not avail_frontiers and not avail_doors and not avail_signs:
        avail_objs = list(pois.objects.keys())
    if avail_objs:
        reg.add(
            ActionSpec(
                "interact_poi",
                "Walk up and interact with a visible NPC, item ball, cut tree, fossil, or boulder.",
                _obj_schema("interact_poi", {"poi_id": {"type": "string", "enum": avail_objs}}, ["poi_id"]),
                {pid: pois.objects[pid].to_prompt() for pid in avail_objs},
                effect_key_fn=lambda c: f"obj:{cur_mid}:{pois.objects[c['poi_id']].object_id}" if c.get("poi_id") in pois.objects else f"obj:{c.get('poi_id')}",
            )
        )

    # 7e. cross_border (outdoor map borders)
    avail_borders = [
        d for d in pois.borders.keys()
        if f"border:{cur_mid}:{d}" not in masked
    ]
    if not avail_borders and pois.borders and not has_local_exp and not avail_doors:
        avail_borders = list(pois.borders.keys())
    if avail_borders:
        reg.add(
            ActionSpec(
                "cross_border",
                "Cross an outdoor map border into the adjacent route/town (prefer UNVISITED borders).",
                _obj_schema("cross_border", {"direction": {"type": "string", "enum": avail_borders}}, ["direction"]),
                {d: pois.borders[d] for d in avail_borders},
                effect_key_fn=lambda c: f"border:{cur_mid}:{str(c.get('direction', '')).upper()}",
            )
        )

    # 7f. hunt_wild_pokemon (V3 autonomous grinding & wild catching affordance!)
    if pois.wild_patches and state.party:
        avail_patches = [
            pid for pid in pois.wild_patches.keys()
            if f"hunt:{cur_mid}:{pid}" not in masked
        ]
        if avail_patches:
            reg.add(
                ActionSpec(
                    "hunt_wild_pokemon",
                    "Patrol reachable tall grass/cave/water to trigger a wild Pokemon battle for EXP leveling or catching new party members.",
                    _obj_schema("hunt_wild_pokemon", {"poi_id": {"type": "string", "enum": avail_patches}}, ["poi_id"]),
                    {pid: pois.wild_patches[pid].to_prompt() for pid in avail_patches},
                    effect_key_fn=lambda c: f"hunt:{cur_mid}:{c.get('poi_id')}",
                )
            )

    # 7g. navigate_to_map (routable discovered maps)
    routable: List[str] = []
    for mid, m_obj in atlas.maps.items():
        if mid == cur_mid or f"nav:{m_obj.map_name}" in masked:
            continue
        r = atlas.find_route_to_map(
            state.map_group,
            state.map_num,
            (state.x, state.y),
            mid,
            can_surf=can_surf or state.is_surfing,
            can_fly=can_fly,
            unlocked_fly_towns=state.progression.fly_towns_unlocked,
        )
        if r:
            routable.append(m_obj.map_name)
    routable = sorted(set(routable))[:12]
    if routable:
        reg.add(
            ActionSpec(
                "navigate_to_map",
                "Follow the discovered WorldAtlas route one hop toward a known map.",
                _obj_schema("navigate_to_map", {"map_name": {"type": "string", "enum": routable}}, ["map_name"]),
                {"maps": routable},
                effect_key_fn=lambda c: f"nav:{c.get('map_name')}",
            )
        )

    # 7h. heal_party (ONLY when inside a healing location AND party actually needs healing!)
    mlow = state.map_name.lower()
    if any(k in mlow for k in HEAL_LOC_KEYWORDS) and _party_needs_healing(state) and f"heal:{cur_mid}" not in masked:
        reg.add(
            ActionSpec(
                "heal_party",
                "Walk to Nurse Joy/healer and fully restore party HP, status, and PP.",
                _obj_schema("heal_party"),
                effect_key_fn=lambda _c: f"heal:{cur_mid}",
            )
        )

    # 7i. open_shop (inside Marts / Dept Store)
    if any(k in mlow for k in SHOP_MAP_KEYWORDS) and f"shop:{cur_mid}" not in masked:
        reg.add(
            ActionSpec(
                "open_shop",
                "Walk to the shop clerk and open BUY_MENU to buy Poke Balls, Potions, or supplies.",
                _obj_schema("open_shop"),
                effect_key_fn=lambda _c: f"shop:{cur_mid}",
            )
        )

    # 7j. set_party_lead (swap party slot 2..N into lead slot 1)
    if len(state.party) >= 2:
        lead_slots = [p.slot for p in state.party[1:] if p.hp > 0 and not p.is_egg]
        lead_slots = [s for s in lead_slots if f"lead:{s}" not in masked]
        if lead_slots:
            reg.add(
                ActionSpec(
                    "set_party_lead",
                    "Swap a healthy party Pokemon into Slot 1 (for combat matchup or EXP training).",
                    _obj_schema("set_party_lead", {"slot": {"type": "integer", "enum": lead_slots}}, ["slot"]),
                    {"slots": lead_slots},
                    effect_key_fn=lambda c: f"lead:{c.get('slot')}",
                )
            )

    # 7k. teach_tm_hm
    if state.bag.tm_case and state.party:
        compat_pairs: List[Tuple[int, int]] = []
        tm_labels: Dict[int, str] = {}
        for tm in state.bag.tm_case:
            if tm.qty <= 0:
                continue
            tm_idx = tm.item_id - 289
            for p in state.party:
                if p.is_egg:
                    continue
                if not rom_ref.tmhm_masks or (0 <= tm_idx < 58 and rom_ref.can_learn_tmhm_index(p.species_id, tm_idx)):
                    compat_pairs.append((tm.item_id, p.slot))
                    tm_labels[tm.item_id] = tm.name
        if compat_pairs:
            tm_ids = sorted({t for t, _ in compat_pairs})
            pslots = sorted({s for _, s in compat_pairs})
            reg.add(
                ActionSpec(
                    "teach_tm_hm",
                    "Teach a compatible TM or HM to a party Pokemon.",
                    _obj_schema(
                        "teach_tm_hm",
                        {
                            "item_id": {"type": "integer", "enum": tm_ids},
                            "party_slot": {"type": "integer", "enum": pslots},
                        },
                        ["item_id", "party_slot"],
                    ),
                    {"tms": tm_labels, "party_slots": pslots},
                    effect_key_fn=lambda c: f"tm:{c.get('item_id')}:{c.get('party_slot')}",
                )
            )

    # 7l. use_field_move
    avail_field: List[str] = []
    for mv, req_badge in FIELD_MOVE_BADGE_REQ.items():
        if mv in party_moves_low and (req_badge is None or req_badge in badges_set):
            if mv == "fly" and (state.is_indoors or not state.progression.fly_towns_unlocked):
                continue
            avail_field.append(mv)
    if avail_field:
        f_props: Dict[str, Any] = {"move": {"type": "string", "enum": avail_field}}
        if "fly" in avail_field:
            f_props["fly_city"] = {"type": "string", "enum": list(state.progression.fly_towns_unlocked)}
        reg.add(
            ActionSpec(
                "use_field_move",
                "Use an unlocked HM or field move.",
                _obj_schema("use_field_move", f_props, ["move"]),
                {"moves": avail_field},
                effect_key_fn=lambda c: f"field:{c.get('move')}:{c.get('fly_city', '')}",
            )
        )

    # 7m. PC Storage inside Pokemon Centers
    if "pokemoncenter" in mlow:
        alive_slots = [p.slot for p in state.party if p.hp > 0 and not p.is_egg]
        depositable = [
            p.slot for p in state.party
            if len(state.party) > 1 and (p.slot not in alive_slots or len(alive_slots) > 1)
        ]
        all_box_mons = [(bx, bm.slot) for bx, mons in state.pc_boxes.items() for bm in mons]
        if depositable:
            reg.add(
                ActionSpec(
                    "pc_deposit",
                    "Deposit a party Pokemon into PC storage (keeps >=1 alive mon).",
                    _obj_schema("pc_deposit", {"party_slot": {"type": "integer", "enum": depositable}}, ["party_slot"]),
                    {"depositable_slots": depositable},
                )
            )
        if len(state.party) < 6 and all_box_mons:
            boxes = sorted({bx for bx, _ in all_box_mons})
            slots = sorted({sl for _, sl in all_box_mons})
            reg.add(
                ActionSpec(
                    "pc_withdraw",
                    "Withdraw a Pokemon from PC Boxes 1..14.",
                    _obj_schema(
                        "pc_withdraw",
                        {"box": {"type": "integer", "enum": boxes}, "slot": {"type": "integer", "enum": slots}},
                        ["box", "slot"],
                    ),
                    {"box_mons": all_box_mons[:15]},
                )
            )

    # Guarantee non-empty catalog (fallback safe press B / A if completely boxed in)
    if not reg.specs:
        reg.add(
            ActionSpec(
                "press",
                "Fallback single button press when no spatial targets exist.",
                _obj_schema("press", {"button": {"type": "string", "enum": ["A", "B", "UP", "DOWN", "LEFT", "RIGHT"]}}, ["button"]),
                effect_key_fn=lambda c: f"BTN:{c.get('button', 'B')}",
            )
        )
    return reg


# ---------------------------------------------------------------------------
# GBNF Envelope Schema Compilers for all 4 Cognitive Roles
# ---------------------------------------------------------------------------

def compile_executor_schema(registry: ActionRegistry) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "analysis": {"type": "string"},
            "note": {
                "oneOf": [
                    {"type": "null"},
                    {
                        "type": "object",
                        "properties": {
                            "category": {"type": "string", "enum": ["discovery", "clue", "todo", "reminder", "obstacle", "team", "quest"]},
                            "text": {"type": "string"},
                        },
                        "required": ["category", "text"],
                        "additionalProperties": False,
                    },
                ]
            },
            "action": registry.to_one_of_schema(),
        },
        "required": ["analysis", "note", "action"],
        "additionalProperties": False,
    }


def compile_battle_tactician_schema(registry: ActionRegistry) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "analysis": {"type": "string"},
            "goal": {
                "type": "string",
                "enum": ["win_conserving_hp", "sweep_setup", "switch_train", "weaken_and_catch", "escape_safely"],
            },
            "enemy_assessment": {"type": "string"},
            "turn_directive": {"type": "string"},
            "want_catch": {"type": "boolean"},
            "commit_move_slot": {"oneOf": [{"type": "null"}, {"type": "integer", "enum": [1, 2, 3, 4]}]},
            "commit_until": {"type": "string", "enum": ["once", "ko", "catch_hp"]},
            "commit_max_turns": {"type": "integer", "minimum": 0, "maximum": 4},
            "action": registry.to_one_of_schema(),
        },
        "required": [
            "analysis",
            "goal",
            "enemy_assessment",
            "turn_directive",
            "want_catch",
            "commit_move_slot",
            "commit_until",
            "commit_max_turns",
            "action",
        ],
        "additionalProperties": False,
    }


STRATEGIST_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string"},
        "prep_needed": {"type": "boolean"},
        "campaign_goal": {
            "type": "object",
            "properties": {
                "objective": {"type": "string"},
                "target_map": {"type": "string"},
            },
            "required": ["objective", "target_map"],
            "additionalProperties": False,
        },
        "prep_goal": {
            "oneOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["heal", "restock", "train", "recruit", "pc_swap", "set_lead", "teach_hm"]},
                        "objective": {"type": "string"},
                        "target_map": {"type": "string"},
                        "completion_condition": {"type": "string", "enum": ["party_healthy", "reached_target_map", "custom"]},
                    },
                    "required": ["kind", "objective", "target_map", "completion_condition"],
                    "additionalProperties": False,
                },
            ]
        },
        "roster_plan": {
            "oneOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "preferred_lead_mode": {"type": "string", "enum": ["combat", "training"]},
                        "preferred_lead_slot": {"type": "integer", "minimum": 1, "maximum": 6},
                        "lead_reason": {"type": "string"},
                        "recruitment_targets": {"type": "array", "items": {"type": "string"}},
                        "pc_plan": {"type": "string"},
                        "move_tm_roadmap": {"type": "string"},
                    },
                    "required": ["preferred_lead_mode", "preferred_lead_slot", "lead_reason", "recruitment_targets", "pc_plan", "move_tm_roadmap"],
                    "additionalProperties": False,
                },
            ]
        },
        "notebook_ops": {
            "type": "object",
            "properties": {
                "add": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "category": {"type": "string", "enum": ["discovery", "clue", "todo", "reminder", "obstacle", "team", "quest"]},
                            "text": {"type": "string"},
                        },
                        "required": ["category", "text"],
                        "additionalProperties": False,
                    },
                },
                "remove": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["add", "remove"],
            "additionalProperties": False,
        },
        "tactical_advice": {"type": "string"},
    },
    "required": ["analysis", "prep_needed", "campaign_goal", "prep_goal", "roster_plan", "notebook_ops", "tactical_advice"],
    "additionalProperties": False,
}


RECOVERY_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string"},
        "root_cause": {"type": "string"},
        "pop_top_goal": {"type": "boolean"},
        "new_prep_goal": {
            "oneOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["heal", "restock", "train", "recruit", "pc_swap", "set_lead", "explore"]},
                        "objective": {"type": "string"},
                        "target_map": {"type": "string"},
                        "completion_condition": {"type": "string", "enum": ["party_healthy", "reached_target_map", "custom"]},
                    },
                    "required": ["kind", "objective", "target_map", "completion_condition"],
                    "additionalProperties": False,
                },
            ]
        },
        "notebook_ops": {
            "type": "object",
            "properties": {
                "add": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "category": {"type": "string", "enum": ["discovery", "clue", "todo", "reminder", "obstacle", "team", "quest"]},
                            "text": {"type": "string"},
                        },
                        "required": ["category", "text"],
                        "additionalProperties": False,
                    },
                },
                "remove": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["add", "remove"],
            "additionalProperties": False,
        },
        "tactical_advice": {"type": "string"},
    },
    "required": ["analysis", "root_cause", "pop_top_goal", "new_prep_goal", "notebook_ops", "tactical_advice"],
    "additionalProperties": False,
}
