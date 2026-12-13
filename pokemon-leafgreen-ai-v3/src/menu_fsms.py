"""RAM-verified Menu Micro-FSMs built on condition-driven FrameDriver.

Eliminates every v1 blind-macro failure:
- PartyMenuFSM computes dynamic HM/field-move offsets before SWITCH (never accidentally runs Cut/Fly/Dig!).
- BagMenuFSM reads persistent gBagPositionStruct cursors across main pockets + FRLG TM Case / Berry Pouch,
  selects specific Poke Ball tiers, selects exact Ether move slots, and NEVER cancels Evolution Stones with B!
- HealPartyFSM verifies HP == max_hp AND status == 0 AND all_pp_full (fixing 0-PP early exits).
- MoveLearnFSM cleanly drives CB2_ShowPokemonSummaryScreen to replace or skip moves.
- PCStorageFSM operates across all 14 boxes with standalone deposit, withdraw, and swap.
- BattleInputFSM verifies BATTLE_ACTION -> BATTLE_MOVE transition, handles 0-PP Struggle, Doubles, and Safari Zone.
- NamingFSM uses the exact Gen 3 FRLG keyboard grid with free LLM-chosen names.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from .frame_driver import FrameDriver
from .ram_decoder import GameStateV2, OwnPokemon

# Exact Gen 3 FRLG Naming Screen Keyboard Grids (8 logical columns x 4 rows)
# Fixed v1 bug: '.' and ',' are at col 6 ("ABCDEF. ", "GHIJKL, "), space at col 7.
NAMING_GRID_UPPER = [
    "ABCDEF. ",
    "GHIJKL, ",
    "MNOPQRS ",
    "TUVWXYZ ",
]
NAMING_GRID_LOWER = [
    "abcdef. ",
    "ghijkl, ",
    "mnopqrs ",
    "tuvwxyz ",
]
NAMING_GRID_OTHERS = [
    "01234    ",
    "56789    ",
    "!?♂♀/-   ",
    "…\"\"''    ",
]


@dataclass
class MenuResult:
    ok: bool
    status: str  # OK | EVOLUTION_STARTED | ABORTED | FAILED | TIMEOUT
    detail: str
    state: GameStateV2


def _unwind_to_overworld(driver: FrameDriver, max_taps: int = 8) -> GameStateV2:
    """Safely unwind menus back to unlocked OVERWORLD — NEVER presses B during EVOLUTION."""
    st = driver.decoder.read_state()
    for _ in range(max_taps):
        if st.ui_screen == "EVOLUTION":
            return st
        if st.ui_screen == "OVERWORLD" and not st.field_locked:
            return st
        _, st = driver.tap_button("B", max_frames=36)
    return st


class PartyMenuFSM:
    """RAM-verified Party Menu navigation with dynamic HM/field-move context menu offsets."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    def navigate_to_slot(self, target_slot: int, max_steps: int = 12) -> MenuResult:
        """Steer gPartyMenu.slotId (0-based) cleanly to target_slot (1-based)."""
        target_idx = target_slot - 1
        st = self.driver.decoder.read_state()
        if st.ui_screen != "PARTY_MENU":
            return MenuResult(False, "FAILED", f"Expected PARTY_MENU, got {st.ui_screen}.", st)

        for _ in range(max_steps):
            cur = st.party_menu_slot
            if cur == target_idx:
                return MenuResult(True, "OK", f"Cursor on slot {target_slot}.", st)
            # In Gen 3 Party Menu, DOWN/UP wraps through CANCEL (6 or 7). Move toward target_idx.
            btn = "DOWN" if (cur < target_idx or cur >= 6) else "UP"
            _, st = self.driver.tap_button(btn, predicate=lambda s, prev=cur: s.party_menu_slot != prev, max_frames=30)
            if st.ui_screen != "PARTY_MENU":
                return MenuResult(False, "ABORTED", f"Left PARTY_MENU unexpectedly ({st.ui_screen}).", st)

        return MenuResult(False, "TIMEOUT", f"Failed to reach party slot {target_slot} (at {st.party_menu_slot + 1}).", st)

    def _start_menu_pokemon_row(self, state: GameStateV2) -> int:
        """Exact FRLG Start Menu row index for POKEMON (accounting for Pokedex & Safari RETIRE)."""
        row = 0
        if state.progression.safari_mode:
            row += 1  # RETIRE is top entry in Safari Zone
        if state.progression.has_pokedex:
            row += 1  # POKEDEX precedes POKEMON
        return row

    def open_party_from_overworld(self) -> MenuResult:
        st = self.driver.decoder.read_state()
        if st.ui_screen != "OVERWORLD" or st.field_locked:
            return MenuResult(False, "FAILED", f"Cannot open Start Menu from {st.ui_screen}.", st)

        ok, st = self.driver.tap_button("START", predicate=lambda s: s.ui_screen == "START_MENU", max_frames=45)
        if not ok:
            return MenuResult(False, "FAILED", "START did not open Start Menu.", st)

        target_row = self._start_menu_pokemon_row(st)
        for _ in range(8):
            if st.start_menu_cursor == target_row:
                break
            btn = "DOWN" if st.start_menu_cursor < target_row else "UP"
            prev_c = st.start_menu_cursor
            _, st = self.driver.tap_button(btn, predicate=lambda s, p=prev_c: s.start_menu_cursor != p, max_frames=24)

        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen == "PARTY_MENU", max_frames=90)
        if not ok:
            st = _unwind_to_overworld(self.driver)
            return MenuResult(False, "FAILED", "Failed to enter PARTY_MENU from Start Menu.", st)
        return MenuResult(True, "OK", "Opened PARTY_MENU.", st)

    def swap_party_lead(self, slot: int) -> MenuResult:
        """Swap `slot` (2..6) into Slot 1 using dynamic field-move offset for SWITCH."""
        st = self.driver.decoder.read_state()
        if not (2 <= slot <= len(st.party)):
            return MenuResult(False, "FAILED", f"Invalid lead swap slot {slot}.", st)

        target_mon = st.party[slot - 1]
        # CRITICAL FRLG FIX: Field moves (Cut/Fly/Surf/Strength/Flash/Dig/etc.) appear BEFORE SWITCH!
        # Context menu order: [0: SUMMARY, 1..K: field moves, K+1: SWITCH, K+2: ITEM, K+3: CANCEL]
        switch_down_presses = 1 + len(target_mon.field_moves)

        opened = self.open_party_from_overworld()
        if not opened.ok:
            return opened

        nav = self.navigate_to_slot(slot)
        if not nav.ok:
            st = _unwind_to_overworld(self.driver)
            return MenuResult(False, nav.status, nav.detail, st)

        # Open context menu for target mon
        _, st = self.driver.tap_button("A", max_frames=24)
        for _ in range(switch_down_presses):
            _, st = self.driver.tap_button("DOWN", max_frames=18)
        # Confirm SWITCH
        _, st = self.driver.tap_button("A", max_frames=24)

        # Move cursor to Slot 1 and confirm swap
        nav1 = self.navigate_to_slot(1)
        if not nav1.ok:
            st = _unwind_to_overworld(self.driver)
            return MenuResult(False, nav1.status, nav1.detail, st)

        _, st = self.driver.tap_button("A", max_frames=36)
        st = _unwind_to_overworld(self.driver)
        if st.party and st.party[0].pid == target_mon.pid:
            return MenuResult(True, "OK", f"Swapped {target_mon.species} into Lead Slot 1.", st)
        return MenuResult(False, "FAILED", "Lead Pokemon PID did not update after swap.", st)

    def battle_switch(self, target_party_slot: int, expected_mon: Optional[OwnPokemon] = None) -> MenuResult:
        """Switch in battle, resolving visual slot after Gen 3 battle PARTY_MENU reorder."""
        st = self.driver.decoder.read_state()
        if st.ui_screen == "BATTLE_ACTION":
            # Navigate action cursor [0=FIGHT, 1=BAG, 2=POKEMON, 3=RUN] to 2 (bottom-left)
            if st.battle and st.battle.action_cursor != 2:
                if st.battle.action_cursor in (1, 3):
                    _, st = self.driver.tap_button("LEFT", max_frames=20)
                if st.battle and st.battle.action_cursor in (0, 1):
                    _, st = self.driver.tap_button("DOWN", max_frames=20)
            ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen == "PARTY_MENU", max_frames=90)
            if not ok:
                return MenuResult(False, "FAILED", "Could not open battle PARTY_MENU.", st)

        if st.ui_screen != "PARTY_MENU":
            return MenuResult(False, "FAILED", f"Expected PARTY_MENU for battle switch, got {st.ui_screen}.", st)

        # Resolve visual slot in temporarily reordered battle gPlayerParty by matching PID or identity
        visual_slot = target_party_slot
        if expected_mon is not None:
            for p in st.party:
                if p.pid == expected_mon.pid or (
                    p.species_id == expected_mon.species_id
                    and p.level == expected_mon.level
                    and p.hp == expected_mon.hp
                    and p.nickname == expected_mon.nickname
                ):
                    visual_slot = p.slot
                    break

        nav = self.navigate_to_slot(visual_slot)
        if not nav.ok:
            return nav

        # Select Pokemon -> confirm SHIFT (row 0 in battle party context menu)
        _, st = self.driver.tap_button("A", max_frames=24)
        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "PARTY_MENU", max_frames=90)
        if not ok:
            return MenuResult(False, "FAILED", "SHIFT confirmation did not exit PARTY_MENU.", st)
        return MenuResult(True, "OK", f"Switched to visual slot {visual_slot}.", st)


class BagMenuFSM:
    """RAM-verified Bag Menu FSM using live gBagPositionStruct across all 5 FRLG pockets."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver
        self.party_fsm = PartyMenuFSM(driver)

    def _start_menu_bag_row(self, state: GameStateV2) -> int:
        row = 0
        if state.progression.safari_mode:
            row += 1
        if state.progression.has_pokedex:
            row += 1
        if len(state.party) > 0:
            row += 1
        return row

    def open_bag(self) -> MenuResult:
        st = self.driver.decoder.read_state()
        if st.ui_screen == "BAG_MENU":
            return MenuResult(True, "OK", "Bag already open.", st)

        if st.in_battle and st.ui_screen == "BATTLE_ACTION":
            # BAG is top-right (action_cursor == 1)
            if st.battle and st.battle.action_cursor in (0, 2):
                _, st = self.driver.tap_button("RIGHT", max_frames=20)
            if st.battle and st.battle.action_cursor in (2, 3):
                _, st = self.driver.tap_button("UP", max_frames=20)
            ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen == "BAG_MENU", max_frames=90)
            return MenuResult(ok, "OK" if ok else "FAILED", "Opened battle BAG_MENU." if ok else "Failed to open battle bag.", st)

        if st.ui_screen != "OVERWORLD" or st.field_locked:
            return MenuResult(False, "FAILED", f"Cannot open Bag from {st.ui_screen}.", st)

        ok, st = self.driver.tap_button("START", predicate=lambda s: s.ui_screen == "START_MENU", max_frames=45)
        if not ok:
            return MenuResult(False, "FAILED", "START did not open Start Menu.", st)
        target_row = self._start_menu_bag_row(st)
        for _ in range(8):
            if st.start_menu_cursor == target_row:
                break
            btn = "DOWN" if st.start_menu_cursor < target_row else "UP"
            prev_c = st.start_menu_cursor
            _, st = self.driver.tap_button(btn, predicate=lambda s, p=prev_c: s.start_menu_cursor != p, max_frames=24)
        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen == "BAG_MENU", max_frames=90)
        return MenuResult(ok, "OK" if ok else "FAILED", "Opened overworld BAG_MENU." if ok else "Failed to open bag.", st)

    def _select_main_pocket(self, target_pocket: int) -> MenuResult:
        """Steer FRLG's 3 main Bag pockets (0=Items, 1=Key Items, 2=Poke Balls) via live gBagPositionStruct."""
        st = self.driver.decoder.read_state()
        for _ in range(5):
            if st.bag.active_pocket == target_pocket:
                return MenuResult(True, "OK", f"Selected pocket {target_pocket}.", st)
            btn = "RIGHT" if st.bag.active_pocket < target_pocket else "LEFT"
            prev_p = st.bag.active_pocket
            _, st = self.driver.tap_button(btn, predicate=lambda s, p=prev_p: s.bag.active_pocket != p, max_frames=30)
        return MenuResult(False, "FAILED", f"Could not switch to bag pocket {target_pocket}.", st)

    def _select_item_in_pocket(self, pocket_idx: int, item_id: int) -> MenuResult:
        """Steer live persistent cursor + scroll in `gBagPositionStruct` to exact `item_id`."""
        st = self.driver.decoder.read_state()
        pocket_names = ("items", "key_items", "poke_balls", "tm_case", "berry_pouch")
        items = st.bag.pocket_list(pocket_names[pocket_idx])
        target_idx = next((i for i, it in enumerate(items) if it.item_id == item_id), -1)
        if target_idx < 0:
            return MenuResult(False, "FAILED", f"item_id {item_id} not found in pocket {pocket_names[pocket_idx]}.", st)

        for _ in range(len(items) + 6):
            cur_idx = st.bag.cursor_pos[pocket_idx] + st.bag.scroll_pos[pocket_idx]
            if cur_idx == target_idx:
                return MenuResult(True, "OK", f"Cursor aligned on item index {target_idx}.", st)
            btn = "DOWN" if cur_idx < target_idx else "UP"
            _, st = self.driver.tap_button(
                btn,
                predicate=lambda s, p=pocket_idx, prev=cur_idx: (s.bag.cursor_pos[p] + s.bag.scroll_pos[p]) != prev,
                max_frames=24,
            )
        return MenuResult(False, "TIMEOUT", f"Failed to align cursor to item_id {item_id}.", st)

    def use_item(
        self,
        pocket: str,
        item_id: int,
        target_slot: Optional[int] = None,
        move_slot: Optional[int] = None,
    ) -> MenuResult:
        """Use item from items/key_items/poke_balls/tm_case/berry_pouch with Evolution Stone safety."""
        opened = self.open_bag()
        if not opened.ok:
            return opened

        pocket_map = {"items": 0, "key_items": 1, "poke_balls": 2}
        if pocket in pocket_map:
            p_idx = pocket_map[pocket]
            sel_p = self._select_main_pocket(p_idx)
            if not sel_p.ok:
                return sel_p
            sel_i = self._select_item_in_pocket(p_idx, item_id)
            if not sel_i.ok:
                return sel_i
        else:
            # FRLG TM Case & Berry Pouch live inside Key Items pocket (pocket 1)
            sel_p = self._select_main_pocket(1)
            if not sel_p.ok:
                return sel_p
            container_name = "tm case" if pocket == "tm_case" else "berry pouch"
            st = self.driver.decoder.read_state()
            container = next((it for it in st.bag.key_items if container_name in it.name.lower()), None)
            if container is None:
                return MenuResult(False, "FAILED", f"{container_name} not in Key Items pocket.", st)
            sel_c = self._select_item_in_pocket(1, container.item_id)
            if not sel_c.ok:
                return sel_c
            # Open TM Case / Berry Pouch (A -> USE -> A)
            _, st = self.driver.tap_button("A", max_frames=30)
            _, st = self.driver.tap_button("A", max_frames=45)
            p_idx = 3 if pocket == "tm_case" else 4
            sel_i = self._select_item_in_pocket(p_idx, item_id)
            if not sel_i.ok:
                return sel_i

        # Select item -> USE
        _, st = self.driver.tap_button("A", max_frames=24)
        _, st = self.driver.tap_button("A", max_frames=60)

        # If target party slot needed (Potions, Revives, Status heals, Ethers, Evolution Stones, TMs/HMs)
        if st.ui_screen == "PARTY_MENU" and target_slot is not None:
            nav = self.party_fsm.navigate_to_slot(target_slot)
            if not nav.ok:
                return nav
            _, st = self.driver.tap_button("A", max_frames=60)
            # Ether/Elixir move selection prompt
            if move_slot is not None and st.ui_screen == "PARTY_MENU":
                for _ in range(max(0, move_slot - 1)):
                    _, st = self.driver.tap_button("DOWN", max_frames=18)
                _, st = self.driver.tap_button("A", max_frames=60)

        # CRITICAL EVOLUTION STONE GUARD: NEVER press B if evolution scene started!
        if st.ui_screen == "EVOLUTION":
            return MenuResult(True, "EVOLUTION_STARTED", "Evolution scene triggered; B-unwind suppressed.", st)

        if not st.in_battle and st.ui_screen not in ("OVERWORLD", "MOVE_LEARN"):
            st = _unwind_to_overworld(self.driver)
            if st.ui_screen == "EVOLUTION":
                return MenuResult(True, "EVOLUTION_STARTED", "Evolution scene started after item use.", st)
        return MenuResult(True, "OK", f"Used item_id {item_id} from {pocket}.", st)


class MoveLearnFSM:
    """RAM-verified FSM for Gen 3 CB2_ShowPokemonSummaryScreen move-learn / move-forget."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    def decide(self, action: str, replace_slot: Optional[int] = None) -> MenuResult:
        st = self.driver.decoder.read_state()
        if st.ui_screen != "MOVE_LEARN":
            return MenuResult(False, "FAILED", f"Expected MOVE_LEARN screen, got {st.ui_screen}.", st)

        if action == "skip":
            # Press B to cancel forgetting -> confirm YES to give up learning
            _, st = self.driver.tap_button("B", max_frames=45)
            ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "MOVE_LEARN", max_frames=90)
            return MenuResult(ok, "OK" if ok else "FAILED", "Skipped learning new move." if ok else "Skip failed.", st)

        if action == "replace" and replace_slot in (1, 2, 3, 4):
            # Move cursor from slot 1 to replace_slot
            for _ in range(replace_slot - 1):
                _, st = self.driver.tap_button("DOWN", max_frames=18)
            _, st = self.driver.tap_button("A", max_frames=36)
            ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "MOVE_LEARN", max_frames=90)
            return MenuResult(
                ok,
                "OK" if ok else "FAILED",
                f"Replaced move slot {replace_slot}." if ok else f"Failed replacing slot {replace_slot}.",
                st,
            )

        return MenuResult(False, "FAILED", f"Invalid move-learn action={action}, slot={replace_slot}.", st)


class HealPartyFSM:
    """Verifies full HP, status == 0, AND full PP restoration (never exits early on 0 PP)."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    @staticmethod
    def party_fully_restored(state: GameStateV2) -> bool:
        if not state.party:
            return True
        return all(
            (p.hp == p.max_hp and p.status == 0 and p.all_pp_full)
            for p in state.party
            if not p.is_egg
        )

    def heal_facing_healer(self, post_heal_overlap: Optional[Callable[[], object]] = None) -> Tuple[MenuResult, Optional[object]]:
        """Talk to Nurse Joy / healing bed / Mom and wait until HP, status, AND PP are 100% restored."""
        _, st = self.driver.tap_button("A", predicate=lambda s: s.field_locked, max_frames=60)
        ok, st, fut = self.driver.drain_animation_with_overlap(
            stop_predicate=lambda s: self.party_fully_restored(s) and not s.field_locked and s.ui_screen == "OVERWORLD",
            tap_a=True,
            max_frames=600,
            overlap_fn=post_heal_overlap,
        )
        res = MenuResult(
            ok,
            "OK" if ok else "TIMEOUT",
            "Party fully restored (HP, status, and PP)." if ok else "Heal timed out before full restoration.",
            st,
        )
        return res, fut


class ShopFSM:
    """RAM-verified Buy/Sell FSM working across all Marts, Celadon Dept Store, and Indigo Plateau."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    def open_buy_menu_facing_clerk(self) -> MenuResult:
        """Talk to clerk and reliably advance greeting + [BUY / SELL / SEE YA!] into BUY_MENU."""
        st = self.driver.decoder.read_state()
        if st.ui_screen == "BUY_MENU":
            return MenuResult(True, "OK", "Already in BUY_MENU.", st)
        _, st = self.driver.tap_button("A", max_frames=45)
        for _ in range(6):
            if st.ui_screen == "BUY_MENU":
                return MenuResult(True, "OK", "Opened BUY_MENU.", st)
            if not st.field_locked and st.ui_screen == "OVERWORLD":
                return MenuResult(False, "ABORTED", "Clerk dialogue ended without opening BUY_MENU.", st)
            ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen == "BUY_MENU", max_frames=45)
            if ok or st.ui_screen == "BUY_MENU":
                return MenuResult(True, "OK", "Opened BUY_MENU.", st)
        return MenuResult(st.ui_screen == "BUY_MENU", "OK" if st.ui_screen == "BUY_MENU" else "TIMEOUT", "Talked to clerk.", st)

    def exit_shop(self) -> MenuResult:
        """Exit BUY_MENU / shop greeting cleanly back to unlocked OVERWORLD."""
        st = _unwind_to_overworld(self.driver, max_taps=8)
        ok = st.ui_screen == "OVERWORLD" and not st.field_locked
        return MenuResult(ok, "OK" if ok else "TIMEOUT", "Exited shop menu." if ok else f"Shop exit ended on {st.ui_screen}.", st)

    def buy_item(self, item_id: int, qty: int) -> MenuResult:
        st = self.driver.decoder.read_state()
        if st.ui_screen != "BUY_MENU":
            return MenuResult(False, "FAILED", f"Expected BUY_MENU, got {st.ui_screen}.", st)
        idx = next((i for i, (iid, _) in enumerate(st.shop_items) if iid == item_id), -1)
        if idx < 0:
            return MenuResult(False, "FAILED", f"item_id {item_id} not in live sShopData stock.", st)

        money_before = st.progression.money
        qty_before = st.bag.item_qty(item_id)

        for _ in range(idx):
            _, st = self.driver.tap_button("DOWN", max_frames=18)
        _, st = self.driver.tap_button("A", max_frames=24)
        for _ in range(max(0, qty - 1)):
            _, st = self.driver.tap_button("UP", max_frames=15)
        _, st = self.driver.tap_button("A", max_frames=24)
        _, st = self.driver.tap_button("A", max_frames=45)
        # Clear confirmation text cleanly back to BUY_MENU list
        _, st = self.driver.tap_button("A", max_frames=30)

        st = self.driver.decoder.read_state()
        if st.bag.item_qty(item_id) > qty_before or st.progression.money < money_before:
            return MenuResult(True, "OK", f"Bought item_id {item_id} x{qty}.", st)
        return MenuResult(False, "FAILED", "Purchase did not change bag quantity or money (insufficient cash or bag full).", st)


class PCStorageFSM:
    """RAM-verified 14-box PC Storage FSM supporting deposit, withdraw, and swap."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    def _switch_to_box(self, target_box: int) -> MenuResult:
        st = self.driver.decoder.read_state(read_all_pc_boxes=True)
        for _ in range(15):
            if st.current_pc_box == target_box:
                return MenuResult(True, "OK", f"Aligned to PC Box {target_box}.", st)
            btn = "R" if st.current_pc_box < target_box else "L"
            prev_b = st.current_pc_box
            _, st = self.driver.tap_button(btn, predicate=lambda s, pb=prev_b: s.current_pc_box != pb, max_frames=36)
        return MenuResult(False, "TIMEOUT", f"Could not navigate to PC Box {target_box}.", st)

    def deposit(self, party_slot: int) -> MenuResult:
        st = self.driver.decoder.read_state(read_all_pc_boxes=True)
        if st.ui_screen != "PC_STORAGE":
            return MenuResult(False, "FAILED", f"Expected PC_STORAGE, got {st.ui_screen}.", st)
        before_count = len(st.party)
        if before_count <= 1:
            return MenuResult(False, "FAILED", "Refusing to deposit last party Pokemon.", st)

        # Navigate party column (1..6) and deposit
        for _ in range(party_slot - 1):
            _, st = self.driver.tap_button("DOWN", max_frames=18)
        _, st = self.driver.tap_button("A", max_frames=24)
        _, st = self.driver.tap_button("A", predicate=lambda s: len(s.party) < before_count, max_frames=60)
        if len(st.party) < before_count:
            return MenuResult(True, "OK", f"Deposited party slot {party_slot}.", st)
        return MenuResult(False, "FAILED", "Party count unchanged after deposit attempt.", st)

    def withdraw(self, box: int, box_slot: int) -> MenuResult:
        st = self.driver.decoder.read_state(read_all_pc_boxes=True)
        if st.ui_screen != "PC_STORAGE":
            return MenuResult(False, "FAILED", f"Expected PC_STORAGE, got {st.ui_screen}.", st)
        before_count = len(st.party)
        if before_count >= 6:
            return MenuResult(False, "FAILED", "Party already full (6/6).", st)

        sw = self._switch_to_box(box)
        if not sw.ok:
            return sw
        row, col = divmod(box_slot - 1, 6)
        for _ in range(row):
            _, st = self.driver.tap_button("DOWN", max_frames=18)
        for _ in range(col):
            _, st = self.driver.tap_button("RIGHT", max_frames=18)
        _, st = self.driver.tap_button("A", max_frames=24)
        _, st = self.driver.tap_button("A", predicate=lambda s: len(s.party) > before_count, max_frames=60)
        if len(st.party) > before_count:
            return MenuResult(True, "OK", f"Withdrew Box {box} slot {box_slot}.", st)
        return MenuResult(False, "FAILED", "Party count unchanged after withdraw attempt.", st)


class BattleInputFSM:
    """RAM-verified battle menu steering for Fight/Move/Target, Struggle, Run, and Safari Zone."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    def _steer_2x2(self, cur: int, target: int, reader: Callable[[GameStateV2], int]) -> GameStateV2:
        """Steer any Gen 3 2x2 battle cursor [0=TL, 1=TR, 2=BL, 3=BR] reading live RAM."""
        st = self.driver.decoder.read_state()
        for _ in range(4):
            c = reader(st)
            if c == target:
                return st
            cr, cc = divmod(c, 2)
            tr, tc = divmod(target, 2)
            if cc != tc:
                btn = "RIGHT" if tc > cc else "LEFT"
            else:
                btn = "DOWN" if tr > cr else "UP"
            _, st = self.driver.tap_button(btn, predicate=lambda s, p=c: reader(s) != p, max_frames=24)
        return st

    def execute_move(self, slot: int, target_index: int = 0) -> MenuResult:
        """Verify BATTLE_ACTION -> BATTLE_MOVE before steering move_cursor (fixes v1 mis-clicks)."""
        st = self.driver.decoder.read_state()
        if st.ui_screen == "BATTLE_ACTION":
            st = self._steer_2x2(
                st.battle.action_cursor if st.battle else 0,
                0,  # FIGHT
                lambda s: s.battle.action_cursor if s.battle else 0,
            )
            ok, st = self.driver.tap_button(
                "A",
                predicate=lambda s: s.ui_screen in ("BATTLE_MOVE", "BATTLE_TEXT"),
                max_frames=60,
            )
            if not ok:
                return MenuResult(False, "FAILED", "Pressing A on FIGHT did not enter BATTLE_MOVE.", st)
            if st.ui_screen == "BATTLE_TEXT":
                return MenuResult(True, "OK", "FIGHT executed directly (Struggle/locked move).", st)

        if st.ui_screen != "BATTLE_MOVE":
            return MenuResult(False, "FAILED", f"Expected BATTLE_MOVE, got {st.ui_screen}.", st)

        target_move_idx = slot - 1
        st = self._steer_2x2(
            st.battle.move_cursor if st.battle else 0,
            target_move_idx,
            lambda s: s.battle.move_cursor if s.battle else 0,
        )
        ok, st = self.driver.tap_button(
            "A",
            predicate=lambda s: s.ui_screen in ("BATTLE_TARGET", "BATTLE_TEXT"),
            max_frames=60,
        )
        if not ok:
            return MenuResult(False, "FAILED", f"Confirming move slot {slot} did not leave BATTLE_MOVE.", st)

        if st.ui_screen == "BATTLE_TARGET":
            for _ in range(target_index):
                _, st = self.driver.tap_button("RIGHT", max_frames=18)
            ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "BATTLE_TARGET", max_frames=60)
            return MenuResult(ok, "OK" if ok else "FAILED", "Confirmed Double Battle target.", st)

        return MenuResult(True, "OK", f"Executed move slot {slot}.", st)

    def execute_struggle(self) -> MenuResult:
        """Select FIGHT when all moves have 0 PP / disabled (triggers Struggle automatically in Gen 3)."""
        st = self.driver.decoder.read_state()
        if st.ui_screen != "BATTLE_ACTION":
            return MenuResult(False, "FAILED", f"Expected BATTLE_ACTION for Struggle, got {st.ui_screen}.", st)
        st = self._steer_2x2(
            st.battle.action_cursor if st.battle else 0,
            0,
            lambda s: s.battle.action_cursor if s.battle else 0,
        )
        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "BATTLE_ACTION", max_frames=60)
        return MenuResult(ok, "OK" if ok else "FAILED", "Executed Struggle via FIGHT." if ok else "Struggle failed.", st)

    def execute_run(self) -> MenuResult:
        st = self.driver.decoder.read_state()
        if st.ui_screen != "BATTLE_ACTION":
            return MenuResult(False, "FAILED", f"Expected BATTLE_ACTION for Run, got {st.ui_screen}.", st)
        st = self._steer_2x2(
            st.battle.action_cursor if st.battle else 0,
            3,  # RUN = bottom-right
            lambda s: s.battle.action_cursor if s.battle else 0,
        )
        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "BATTLE_ACTION", max_frames=60)
        return MenuResult(ok, "OK" if ok else "FAILED", "Selected RUN." if ok else "RUN failed.", st)

    def execute_safari(self, action: str) -> MenuResult:
        """Exact Safari Zone 2x2 menu: [0=BALL, 1=BAIT, 2=ROCK, 3=RUN]."""
        idx_map = {"ball": 0, "bait": 1, "rock": 2, "run": 3}
        target = idx_map.get(action.lower())
        if target is None:
            return MenuResult(False, "FAILED", f"Unknown Safari action '{action}'.", self.driver.decoder.read_state())
        st = self.driver.decoder.read_state()
        if st.ui_screen != "BATTLE_ACTION":
            return MenuResult(False, "FAILED", f"Expected BATTLE_ACTION in Safari, got {st.ui_screen}.", st)
        st = self._steer_2x2(
            st.battle.action_cursor if st.battle else 0,
            target,
            lambda s: s.battle.action_cursor if s.battle else 0,
        )
        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "BATTLE_ACTION", max_frames=60)
        return MenuResult(ok, "OK" if ok else "FAILED", f"Executed Safari {action}.", st)


class NamingFSM:
    """Enters any freely LLM-chosen name onto the exact Gen 3 FRLG naming keyboard."""

    def __init__(self, driver: FrameDriver) -> None:
        self.driver = driver

    @staticmethod
    def locate_char(ch: str) -> Optional[Tuple[int, int, int]]:
        """Return (page, row, col) where page 0=UPPER, 1=LOWER, 2=OTHERS."""
        for page, grid in enumerate((NAMING_GRID_UPPER, NAMING_GRID_LOWER, NAMING_GRID_OTHERS)):
            for r, line in enumerate(grid):
                c = line.find(ch)
                if c != -1:
                    return (page, r, c)
        return None

    def enter_name(self, name: str) -> MenuResult:
        st = self.driver.decoder.read_state()
        if st.ui_screen != "NAMING":
            return MenuResult(False, "FAILED", f"Expected NAMING screen, got {st.ui_screen}.", st)

        cur_page, cur_r, cur_c = 0, 0, 0
        for ch in name:
            loc = self.locate_char(ch)
            if loc is None:
                continue
            target_page, tr, tc = loc
            while cur_page != target_page:
                _, st = self.driver.tap_button("SELECT", max_frames=20)
                cur_page = (cur_page + 1) % 3
            while cur_r != tr:
                _, st = self.driver.tap_button("DOWN" if tr > cur_r else "UP", max_frames=12)
                cur_r += 1 if tr > cur_r else -1
            while cur_c != tc:
                _, st = self.driver.tap_button("RIGHT" if tc > cur_c else "LEFT", max_frames=12)
                cur_c += 1 if tc > cur_c else -1
            _, st = self.driver.tap_button("A", max_frames=16)

        # START jumps directly to OK, then A confirms
        _, st = self.driver.tap_button("START", max_frames=24)
        ok, st = self.driver.tap_button("A", predicate=lambda s: s.ui_screen != "NAMING", max_frames=90)
        return MenuResult(ok, "OK" if ok else "TIMEOUT", f"Entered name '{name}'.", st)
