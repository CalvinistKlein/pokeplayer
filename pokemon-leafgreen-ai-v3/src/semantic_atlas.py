"""V3 Permanent Fog-of-War Semantic POI WorldAtlas & ConditionalEdge Graph.

Core V3 guarantees:
- Strict 15x10 GBA viewport observation ([x-7..x+7] x [y-4..y+5]).
- Gen 3 animated outdoor building doors (walkable=False, is_warp=True) modeled as terminal
  reachable warp targets from their walkable doorstep (never expanding BFS through closed doors).
- First-class ConditionalBlocker nodes (npc_roadblock, locked_door, cut_tree, boulder, snorlax)
  that seal trigger tiles immediately on hit #1 and auto-reopen when story_sig advances.
- Symbolic POI clustering (door_1..N, frontier_1..6, sign_1..M, npc_1..P, item_1..Q, grass_1..K)
  so the LLM never needs raw (x, y) coordinate arithmetic.
- Wild encounter patch discovery (tall grass / surfable water / cave encounter floors) powering
  autonomous EXP grinding and wild Pokemon hunting/catching.
"""

from __future__ import annotations

import heapq
import json
import os
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .ram_decoder import GameStateV2, VisibleObject

DIRS: Dict[str, Tuple[int, int]] = {
    "UP": (0, -1),
    "DOWN": (0, 1),
    "LEFT": (-1, 0),
    "RIGHT": (1, 0),
}
BORDER_DIR_TO_STEP: Dict[str, str] = {
    "NORTH": "UP",
    "SOUTH": "DOWN",
    "WEST": "LEFT",
    "EAST": "RIGHT",
}


def map_id_of(map_group: int, map_num: int) -> str:
    return f"{map_group}:{map_num}"


def _xy_key(x: int, y: int) -> str:
    return f"{x},{y}"


def _parse_xy(key: str) -> Tuple[int, int]:
    sx, sy = key.split(",")
    return int(sx), int(sy)


def elevation_compatible(e1: int, e2: int) -> bool:
    """Gen 3 elevation crossing rule: 0 and 15 act as bridge/transition levels."""
    return e1 == e2 or e1 in (0, 15) or e2 in (0, 15)


@dataclass
class TileRecord:
    walkable: bool
    elevation: int = 0
    ledge_dir: Optional[str] = None
    is_water: bool = False
    is_tall_grass: bool = False
    spin_dir: Optional[str] = None
    is_hole: bool = False
    is_warp: bool = False
    visited: bool = False

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"w": self.walkable}
        if self.elevation:
            d["e"] = self.elevation
        if self.ledge_dir:
            d["l"] = self.ledge_dir
        if self.is_water:
            d["wa"] = True
        if self.is_tall_grass:
            d["g"] = True
        if self.spin_dir:
            d["sp"] = self.spin_dir
        if self.is_hole:
            d["h"] = True
        if self.is_warp:
            d["wp"] = True
        if self.visited:
            d["v"] = True
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "TileRecord":
        return cls(
            walkable=bool(d.get("w", False)),
            elevation=int(d.get("e", 0)),
            ledge_dir=d.get("l"),
            is_water=bool(d.get("wa", False)),
            is_tall_grass=bool(d.get("g", False)),
            spin_dir=d.get("sp"),
            is_hole=bool(d.get("h", False)),
            is_warp=bool(d.get("wp", False)),
            visited=bool(d.get("v", False)),
        )


@dataclass
class WarpRecord:
    x: int
    y: int
    dest_map_id: Optional[str] = None
    dest_map_name: Optional[str] = None
    dest_xy: Optional[Tuple[int, int]] = None
    enter_dir: Optional[str] = None
    visits: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "dest_map_id": self.dest_map_id,
            "dest_map_name": self.dest_map_name,
            "dest_xy": list(self.dest_xy) if self.dest_xy else None,
            "enter_dir": self.enter_dir,
            "visits": self.visits,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "WarpRecord":
        dxy = d.get("dest_xy")
        return cls(
            x=int(d["x"]),
            y=int(d["y"]),
            dest_map_id=d.get("dest_map_id"),
            dest_map_name=d.get("dest_map_name"),
            dest_xy=(int(dxy[0]), int(dxy[1])) if dxy else None,
            enter_dir=d.get("enter_dir"),
            visits=int(d.get("visits", 0)),
        )


@dataclass
class BorderRecord:
    direction: str  # NORTH | SOUTH | WEST | EAST
    seen_exit_tiles: List[Tuple[int, int]] = field(default_factory=list)
    blocked_exit_tiles: List[Tuple[int, int]] = field(default_factory=list)
    dest_map_id: Optional[str] = None
    dest_map_name: Optional[str] = None
    visits: int = 0

    def active_exit_tiles(self) -> List[Tuple[int, int]]:
        blocked = set(self.blocked_exit_tiles)
        return [t for t in self.seen_exit_tiles if t not in blocked]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "direction": self.direction,
            "seen_exit_tiles": [list(t) for t in self.seen_exit_tiles],
            "blocked_exit_tiles": [list(t) for t in self.blocked_exit_tiles],
            "dest_map_id": self.dest_map_id,
            "dest_map_name": self.dest_map_name,
            "visits": self.visits,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "BorderRecord":
        return cls(
            direction=str(d["direction"]),
            seen_exit_tiles=[(int(t[0]), int(t[1])) for t in d.get("seen_exit_tiles", [])],
            blocked_exit_tiles=[(int(t[0]), int(t[1])) for t in d.get("blocked_exit_tiles", [])],
            dest_map_id=d.get("dest_map_id"),
            dest_map_name=d.get("dest_map_name"),
            visits=int(d.get("visits", 0)),
        )


@dataclass
class ConditionalBlocker:
    xy: Tuple[int, int]
    kind: str  # npc_roadblock | locked_door | cut_tree | boulder | snorlax
    dialogue: str = ""
    story_sig: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "xy": [self.xy[0], self.xy[1]],
            "kind": self.kind,
            "dialogue": self.dialogue[:140],
            "story_sig": self.story_sig,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ConditionalBlocker":
        xy = d.get("xy") or [0, 0]
        return cls(
            xy=(int(xy[0]), int(xy[1])),
            kind=str(d.get("kind") or "npc_roadblock"),
            dialogue=str(d.get("dialogue") or "")[:140],
            story_sig=str(d.get("story_sig") or ""),
        )


@dataclass
class PathStep:
    direction: str
    target_xy: Tuple[int, int]
    is_ledge: bool = False
    requires_surf: bool = False


@dataclass
class RouteStep:
    from_map_id: str
    to_map_id: str
    to_map_name: str
    edge_kind: str  # warp | border | fly
    edge_key: str
    via_xy: Optional[Tuple[int, int]] = None
    direction: Optional[str] = None
    cost: float = 1.0


@dataclass
class DoorPOI:
    poi_id: str
    x: int
    y: int
    steps: int
    visits: int
    dest: str
    status: str  # UNVISITED | HAS_UNEXPLORED | FULLY_EXPLORED_DEAD_END
    edge_key: str

    def to_prompt(self) -> Dict[str, Any]:
        return {
            "poi_id": self.poi_id,
            "pos": [self.x, self.y],
            "steps": self.steps,
            "visits": self.visits,
            "dest": self.dest,
            "status": self.status,
        }


@dataclass
class FrontierPOI:
    poi_id: str
    x: int
    y: int
    steps: int
    sector_label: str

    def to_prompt(self) -> Dict[str, Any]:
        return {
            "poi_id": self.poi_id,
            "pos": [self.x, self.y],
            "steps": self.steps,
            "sector": self.sector_label,
        }


@dataclass
class SignPOI:
    poi_id: str
    x: int
    y: int
    steps: int

    def to_prompt(self) -> Dict[str, Any]:
        return {"poi_id": self.poi_id, "pos": [self.x, self.y], "steps": self.steps}


@dataclass
class ObjectPOI:
    poi_id: str
    object_id: int
    kind: str
    x: int
    y: int
    steps: int
    talked_count: int = 0
    last_dialogue: str = ""

    def to_prompt(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "poi_id": self.poi_id,
            "kind": self.kind,
            "pos": [self.x, self.y],
            "steps": self.steps,
        }
        if self.talked_count:
            d["talked_count"] = self.talked_count
        if self.last_dialogue:
            d["last_dialogue"] = self.last_dialogue[:90]
        return d


@dataclass
class WildPatchPOI:
    poi_id: str
    kind: str  # tall_grass | water | cave_floor
    sample_tiles: List[Tuple[int, int]]
    steps: int
    tile_count: int

    def to_prompt(self) -> Dict[str, Any]:
        return {
            "poi_id": self.poi_id,
            "kind": self.kind,
            "steps": self.steps,
            "tiles": self.tile_count,
        }


@dataclass
class SemanticPOISet:
    map_id: str
    map_name: str
    doors: Dict[str, DoorPOI] = field(default_factory=dict)
    frontiers: Dict[str, FrontierPOI] = field(default_factory=dict)
    signs: Dict[str, SignPOI] = field(default_factory=dict)
    objects: Dict[str, ObjectPOI] = field(default_factory=dict)
    wild_patches: Dict[str, WildPatchPOI] = field(default_factory=dict)
    borders: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def has_local_exploration(self) -> bool:
        if self.frontiers or self.signs:
            return True
        if any(d.visits == 0 for d in self.doors.values()):
            return True
        if any(int(b.get("visits", 0)) == 0 for b in self.borders.values()):
            return True
        return False

    def to_prompt_dict(self) -> Dict[str, Any]:
        return {
            "doors": [d.to_prompt() for d in self.doors.values()],
            "frontiers": [f.to_prompt() for f in self.frontiers.values()],
            "signs": [s.to_prompt() for s in self.signs.values()],
            "objects": [o.to_prompt() for o in self.objects.values()],
            "wild_patches": [w.to_prompt() for w in self.wild_patches.values()],
            "borders": list(self.borders.values()),
        }


@dataclass
class MapAtlas:
    map_id: str
    map_name: str
    is_indoors: bool = False
    map_w: int = 0
    map_h: int = 0
    tiles: Dict[str, TileRecord] = field(default_factory=dict)
    warps: Dict[str, WarpRecord] = field(default_factory=dict)
    borders: Dict[str, BorderRecord] = field(default_factory=dict)
    signs: Dict[str, str] = field(default_factory=dict)
    obstacles: Dict[str, str] = field(default_factory=dict)
    npc_talks: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    conditional_blockers: Dict[str, ConditionalBlocker] = field(default_factory=dict)

    @property
    def scripted_blockers(self) -> Dict[str, str]:
        return {k: v.dialogue for k, v in self.conditional_blockers.items()}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "map_id": self.map_id,
            "map_name": self.map_name,
            "is_indoors": self.is_indoors,
            "map_w": self.map_w,
            "map_h": self.map_h,
            "tiles": {k: v.to_dict() for k, v in self.tiles.items()},
            "warps": {k: v.to_dict() for k, v in self.warps.items()},
            "borders": {k: v.to_dict() for k, v in self.borders.items()},
            "signs": dict(self.signs),
            "obstacles": dict(self.obstacles),
            "npc_talks": dict(self.npc_talks),
            "conditional_blockers": {k: v.to_dict() for k, v in self.conditional_blockers.items()},
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MapAtlas":
        return cls(
            map_id=str(d["map_id"]),
            map_name=str(d["map_name"]),
            is_indoors=bool(d.get("is_indoors", False)),
            map_w=int(d.get("map_w", 0)),
            map_h=int(d.get("map_h", 0)),
            tiles={k: TileRecord.from_dict(v) for k, v in d.get("tiles", {}).items()},
            warps={k: WarpRecord.from_dict(v) for k, v in d.get("warps", {}).items()},
            borders={k: BorderRecord.from_dict(v) for k, v in d.get("borders", {}).items()},
            signs=dict(d.get("signs", {})),
            obstacles=dict(d.get("obstacles", {})),
            npc_talks=dict(d.get("npc_talks", {})),
            conditional_blockers={
                k: ConditionalBlocker.from_dict(v) for k, v in d.get("conditional_blockers", {}).items()
            },
        )


CAVE_DUNGEON_KEYWORDS = (
    "mtmoon",
    "rocktunnel",
    "diglettscave",
    "victoryroad",
    "seafoamislands",
    "ceruleancave",
    "pokemontower",
    "pokemonmansion",
    "powerplant",
    "viridianforest",
)


class SemanticAtlas:
    """Permanent Fog-of-War WorldAtlas with semantic POIs, terminal animated doors, and conditional blockers."""

    def __init__(self, save_path: Optional[Path] = None) -> None:
        self.save_path = save_path
        self.maps: Dict[str, MapAtlas] = {}
        self.edge_penalties: Dict[Tuple[str, str], float] = {}
        self.dead_warps: Set[Tuple[str, str]] = set()
        self._last_story_sig: str = ""
        if save_path is not None and save_path.exists():
            self.load(save_path)

    def get_or_create_map(self, state: GameStateV2) -> MapAtlas:
        mid = map_id_of(state.map_group, state.map_num)
        ma = self.maps.get(mid)
        if ma is None:
            ma = MapAtlas(
                map_id=mid,
                map_name=state.map_name,
                is_indoors=state.is_indoors,
                map_w=state.map_w,
                map_h=state.map_h,
            )
            self.maps[mid] = ma
        else:
            if state.map_name:
                ma.map_name = state.map_name
            ma.is_indoors = state.is_indoors
            if state.map_w > 0:
                ma.map_w = state.map_w
            if state.map_h > 0:
                ma.map_h = state.map_h
        return ma

    def observe(self, state: GameStateV2) -> int:
        """Stamp strictly the live 15x10 GBA viewport into permanent memory. Returns newly seen tile count."""
        if not state.in_game or state.in_battle or state.map_w <= 0 or state.map_h <= 0:
            return 0
        ma = self.get_or_create_map(state)
        new_tiles = 0

        for vt in state.viewport_tiles:
            key = _xy_key(vt.x, vt.y)
            existing = ma.tiles.get(key)
            if existing is None:
                new_tiles += 1
                ma.tiles[key] = TileRecord(
                    walkable=vt.walkable,
                    elevation=vt.elevation,
                    ledge_dir=vt.ledge_dir,
                    is_water=vt.is_water,
                    is_tall_grass=vt.is_tall_grass,
                    spin_dir=vt.spin_dir,
                    is_hole=vt.is_hole,
                    is_warp=vt.is_warp_tile,
                    visited=(vt.x == state.x and vt.y == state.y),
                )
            else:
                existing.walkable = vt.walkable
                existing.elevation = vt.elevation
                existing.ledge_dir = vt.ledge_dir
                existing.is_water = vt.is_water
                existing.is_tall_grass = vt.is_tall_grass
                existing.spin_dir = vt.spin_dir
                existing.is_hole = vt.is_hole
                existing.is_warp = existing.is_warp or vt.is_warp_tile
                if vt.x == state.x and vt.y == state.y:
                    existing.visited = True

            if vt.is_warp_tile and key not in ma.warps:
                ma.warps[key] = WarpRecord(x=vt.x, y=vt.y)

            if not state.is_indoors and vt.walkable:
                if vt.y == 0:
                    self._add_border_exit(ma, "NORTH", (vt.x, vt.y))
                if vt.y == state.map_h - 1:
                    self._add_border_exit(ma, "SOUTH", (vt.x, vt.y))
                if vt.x == 0:
                    self._add_border_exit(ma, "WEST", (vt.x, vt.y))
                if vt.x == state.map_w - 1:
                    self._add_border_exit(ma, "EAST", (vt.x, vt.y))

        for vw in state.visible_warps:
            wx, wy = (int(vw[0]), int(vw[1])) if isinstance(vw, (tuple, list)) else (int(vw.x), int(vw.y))
            wkey = _xy_key(wx, wy)
            if wkey not in ma.warps:
                ma.warps[wkey] = WarpRecord(x=wx, y=wy)
            t = ma.tiles.get(wkey)
            if t is not None:
                t.is_warp = True

        for sx, sy in state.visible_signs:
            skey = _xy_key(sx, sy)
            ma.signs.setdefault(skey, "")

        # Auto-clear removed dynamic obstacles inside live 15x10 viewport
        visible_obs_coords: Set[str] = set()
        for obj in state.visible_objects:
            if obj.kind in ("cut_tree", "rock", "boulder", "snorlax", "item_ball", "fossil"):
                okey = _xy_key(obj.x, obj.y)
                ma.obstacles[okey] = obj.kind
                visible_obs_coords.add(okey)

        for okey in list(ma.obstacles.keys()):
            ox, oy = _parse_xy(okey)
            if (state.x - 7) <= ox <= (state.x + 7) and (state.y - 4) <= oy <= (state.y + 5):
                if okey not in visible_obs_coords:
                    del ma.obstacles[okey]

        return new_tiles

    @staticmethod
    def _add_border_exit(ma: MapAtlas, direction: str, xy: Tuple[int, int]) -> None:
        br = ma.borders.get(direction)
        if br is None:
            br = BorderRecord(direction=direction)
            ma.borders[direction] = br
        if xy not in br.seen_exit_tiles:
            br.seen_exit_tiles.append(xy)

    def record_transition(
        self,
        from_map_group: int,
        from_map_num: int,
        from_xy: Tuple[int, int],
        dest_state: GameStateV2,
        cause: str,
        border_dir: Optional[str] = None,
        enter_dir: Optional[str] = None,
    ) -> None:
        """Link verified map transition + causal reverse-warp link (never corrupting on whiteout)."""
        if cause in ("WHITEOUT", "TELEPORT", "ESCAPE_ROPE", "DIG", "FLY"):
            return
        from_mid = map_id_of(from_map_group, from_map_num)
        to_mid = map_id_of(dest_state.map_group, dest_state.map_num)
        if from_mid == to_mid:
            return

        ma = self.maps.get(from_mid)
        dest_ma = self.get_or_create_map(dest_state)
        if ma is None:
            return

        if cause == "STEP_WARP":
            wkey = _xy_key(from_xy[0], from_xy[1])
            wr = ma.warps.get(wkey)
            if wr is None:
                wr = WarpRecord(x=from_xy[0], y=from_xy[1])
                ma.warps[wkey] = wr
            wr.dest_map_id = to_mid
            wr.dest_map_name = dest_state.map_name
            wr.dest_xy = (dest_state.x, dest_state.y)
            if enter_dir:
                wr.enter_dir = enter_dir
            wr.visits += 1
            self.dead_warps.discard((from_mid, f"warp:{wkey}"))

            # Causal return-warp linking on landing tile
            for rx, ry in (
                (dest_state.x, dest_state.y),
                (dest_state.x, dest_state.y + 1),
                (dest_state.x, dest_state.y - 1),
            ):
                rkey = _xy_key(rx, ry)
                rwr = dest_ma.warps.get(rkey)
                if rwr is not None and (rwr.dest_map_id is None or rwr.dest_map_id == from_mid):
                    rwr.dest_map_id = from_mid
                    rwr.dest_map_name = ma.map_name
                    rwr.dest_xy = from_xy
                    if rwr.visits == 0:
                        rwr.visits = 1
                    break
        elif cause == "STEP_BORDER" and border_dir:
            br = ma.borders.get(border_dir)
            if br is None:
                br = BorderRecord(direction=border_dir)
                ma.borders[border_dir] = br
            if from_xy not in br.seen_exit_tiles:
                br.seen_exit_tiles.append(from_xy)
            br.dest_map_id = to_mid
            br.dest_map_name = dest_state.map_name
            br.visits += 1
            # Reverse border link
            opp = {"NORTH": "SOUTH", "SOUTH": "NORTH", "WEST": "EAST", "EAST": "WEST"}.get(border_dir)
            if opp:
                rbr = dest_ma.borders.get(opp)
                if rbr is None:
                    rbr = BorderRecord(direction=opp)
                    dest_ma.borders[opp] = rbr
                if (dest_state.x, dest_state.y) not in rbr.seen_exit_tiles:
                    rbr.seen_exit_tiles.append((dest_state.x, dest_state.y))
                rbr.dest_map_id = from_mid
                rbr.dest_map_name = ma.map_name
                if rbr.visits == 0:
                    rbr.visits = 1

    def record_sign_text(self, map_group: int, map_num: int, x: int, y: int, text: str) -> None:
        ma = self.maps.get(map_id_of(map_group, map_num))
        if ma is not None:
            ma.signs[_xy_key(x, y)] = text[:180]

    def record_conditional_blocker(
        self,
        map_group: int,
        map_num: int,
        xy: Tuple[int, int],
        kind: str,
        dialogue: str,
        story_sig: str = "",
    ) -> None:
        ma = self.maps.get(map_id_of(map_group, map_num))
        if ma is not None:
            ma.conditional_blockers[_xy_key(xy[0], xy[1])] = ConditionalBlocker(
                xy=xy,
                kind=kind,
                dialogue=dialogue[:140],
                story_sig=story_sig,
            )

    def reconcile_story_progress(self, story_sig: str) -> int:
        """Auto-reopen npc_roadblock & locked_door blockers whenever durable story progress advances."""
        if not story_sig:
            return 0
        if not self._last_story_sig:
            self._last_story_sig = story_sig
            return 0
        if story_sig == self._last_story_sig:
            return 0
        self._last_story_sig = story_sig
        cleared = 0
        for ma in self.maps.values():
            for k in list(ma.conditional_blockers.keys()):
                blk = ma.conditional_blockers[k]
                if blk.kind in ("npc_roadblock", "locked_door"):
                    del ma.conditional_blockers[k]
                    cleared += 1
            for rec in ma.npc_talks.values():
                rec["no_progress"] = 0
        return cleared

    def record_npc_talk(
        self,
        map_group: int,
        map_num: int,
        object_id: int,
        dialogue: str,
        caused_state_change: bool,
    ) -> None:
        ma = self.maps.get(map_id_of(map_group, map_num))
        if ma is None:
            return
        k = str(object_id)
        rec = ma.npc_talks.get(k) or {"count": 0, "no_progress": 0, "last_dialogue": ""}
        rec["count"] = int(rec.get("count", 0)) + 1
        rec["no_progress"] = 0 if caused_state_change else (int(rec.get("no_progress", 0)) + 1)
        if dialogue:
            rec["last_dialogue"] = dialogue[:140]
        ma.npc_talks[k] = rec

    def _edge_is_verified_working(self, map_id: str, edge_key: str) -> bool:
        ma = self.maps.get(map_id)
        if ma is None:
            return False
        if edge_key.startswith("border:"):
            br = ma.borders.get(edge_key.split(":", 1)[1])
            return br is not None and br.visits > 0
        if edge_key.startswith("warp:"):
            wr = ma.warps.get(edge_key.split(":", 1)[1])
            return wr is not None and wr.visits > 0
        return False

    def mark_dead_warp(self, map_id: str, edge_key: str) -> bool:
        if not edge_key.startswith("warp:") or self._edge_is_verified_working(map_id, edge_key):
            return False
        self.dead_warps.add((map_id, edge_key))
        return True

    def is_dead_warp(self, map_id: str, edge_key: str) -> bool:
        return (map_id, edge_key) in self.dead_warps

    def record_blocked_border_tile(self, map_id: str, direction: str, xy: Tuple[int, int]) -> None:
        ma = self.maps.get(map_id)
        if ma is None:
            return
        br = ma.borders.get(direction)
        if br is not None and xy not in br.blocked_exit_tiles:
            br.blocked_exit_tiles.append(xy)

    def add_edge_penalty(self, map_id: str, edge_key: str, penalty: float = 20.0) -> None:
        key = (map_id, edge_key)
        cap = 30.0 if self._edge_is_verified_working(map_id, edge_key) else 100.0
        self.edge_penalties[key] = min(cap, self.edge_penalties.get(key, 0.0) + penalty)

    def decay_penalties(self, factor: float = 0.85) -> None:
        for k in list(self.edge_penalties.keys()):
            val = self.edge_penalties[k] * factor
            if val < 1.0:
                del self.edge_penalties[k]
            else:
                self.edge_penalties[k] = round(val, 2)

    def clear_working_edge_penalties(self) -> None:
        for mid, ek in list(self.edge_penalties.keys()):
            if self._edge_is_verified_working(mid, ek):
                del self.edge_penalties[(mid, ek)]

    def _solid_coords_for(
        self,
        ma: MapAtlas,
        visible_objects: Iterable[VisibleObject] = (),
        exclude_xy: Optional[Tuple[int, int]] = None,
    ) -> Set[Tuple[int, int]]:
        solid: Set[Tuple[int, int]] = {(o.x, o.y) for o in visible_objects}
        for ck, kind in ma.obstacles.items():
            if kind in ("cut_tree", "rock", "boulder", "snorlax", "item_ball", "fossil"):
                solid.add(_parse_xy(ck))
        for blk in ma.conditional_blockers.values():
            solid.add(blk.xy)
        if exclude_xy is not None:
            solid.discard(exclude_xy)
        return solid

    def _step_neighbors(
        self,
        ma: MapAtlas,
        x: int,
        y: int,
        can_surf: bool,
        solid_coords: Set[Tuple[int, int]],
        avoid_warps: Set[Tuple[int, int]],
        goal: Optional[Tuple[int, int]],
    ) -> List[PathStep]:
        cur = ma.tiles.get(_xy_key(x, y))
        cur_elev = cur.elevation if cur else 0
        out: List[PathStep] = []

        for dname, (dx, dy) in DIRS.items():
            nx, ny = x + dx, y + dy
            nt = ma.tiles.get(_xy_key(nx, ny))
            if nt is None:
                continue

            if nt.ledge_dir == dname:
                lx, ly = x + 2 * dx, y + 2 * dy
                lt = ma.tiles.get(_xy_key(lx, ly))
                if (
                    lt is not None
                    and lt.walkable
                    and not lt.is_water
                    and (lx, ly) not in solid_coords
                    and ((lx, ly) not in avoid_warps or (lx, ly) == goal)
                ):
                    out.append(PathStep(direction=dname, target_xy=(lx, ly), is_ledge=True))
                continue

            if (nx, ny) in solid_coords:
                continue
            if (nx, ny) in avoid_warps and (nx, ny) != goal:
                continue

            if nt.is_water:
                if can_surf:
                    out.append(PathStep(direction=dname, target_xy=(nx, ny), requires_surf=True))
                continue

            if nt.walkable and elevation_compatible(cur_elev, nt.elevation):
                out.append(PathStep(direction=dname, target_xy=(nx, ny)))
            elif nt.is_warp and (nx, ny) == goal and (cur is None or cur.walkable):
                # Gen 3 animated outdoor building doors (walkable=False, is_warp=True): terminal goal step only!
                out.append(PathStep(direction=dname, target_xy=(nx, ny)))

        return out

    def find_local_path(
        self,
        map_group: int,
        map_num: int,
        start_xy: Tuple[int, int],
        goal_xy: Tuple[int, int],
        can_surf: bool = False,
        visible_objects: Iterable[VisibleObject] = (),
        avoid_warp_tiles: bool = True,
        max_expansions: int = 4000,
    ) -> Optional[List[PathStep]]:
        if start_xy == goal_xy:
            return []
        ma = self.maps.get(map_id_of(map_group, map_num))
        if ma is None:
            return None

        solid_coords = self._solid_coords_for(ma, visible_objects, exclude_xy=start_xy)
        avoid_warps: Set[Tuple[int, int]] = set()
        if avoid_warp_tiles:
            for wr in ma.warps.values():
                if (wr.x, wr.y) != start_xy and (wr.x, wr.y) != goal_xy:
                    avoid_warps.add((wr.x, wr.y))

        pq: List[Tuple[float, float, Tuple[int, int]]] = [(0.0, 0.0, start_xy)]
        best_g: Dict[Tuple[int, int], float] = {start_xy: 0.0}
        parent: Dict[Tuple[int, int], Tuple[Tuple[int, int], PathStep]] = {}
        expansions = 0

        while pq and expansions < max_expansions:
            _, g_cur, cur = heapq.heappop(pq)
            if cur == goal_xy:
                steps: List[PathStep] = []
                n = cur
                while n in parent:
                    prev, st = parent[n]
                    steps.append(st)
                    n = prev
                steps.reverse()
                return steps
            if g_cur > best_g.get(cur, 1e9):
                continue
            expansions += 1

            for step in self._step_neighbors(ma, cur[0], cur[1], can_surf, solid_coords, avoid_warps, goal_xy):
                nxt = step.target_xy
                ng = g_cur + 1.0
                if ng < best_g.get(nxt, 1e9):
                    best_g[nxt] = ng
                    parent[nxt] = (cur, step)
                    h = abs(goal_xy[0] - nxt[0]) + abs(goal_xy[1] - nxt[1])
                    heapq.heappush(pq, (ng + h, ng, nxt))

        return None

    def find_adjacent_path(
        self,
        map_group: int,
        map_num: int,
        start_xy: Tuple[int, int],
        target_xy: Tuple[int, int],
        can_surf: bool = False,
        visible_objects: Iterable[VisibleObject] = (),
        allow_counter_dist2: bool = True,
    ) -> Optional[Tuple[List[PathStep], str]]:
        """Return shortest path to a dist-1 adjacent tile; fall back to dist-2 ONLY across counters."""
        ma = self.maps.get(map_id_of(map_group, map_num))
        if ma is None:
            return None

        def _best_from(cands: List[Tuple[Tuple[int, int], str]]) -> Optional[Tuple[List[PathStep], str]]:
            best: Optional[Tuple[List[PathStep], str]] = None
            for goal_xy, face_dir in cands:
                t = ma.tiles.get(_xy_key(goal_xy[0], goal_xy[1]))
                if t is None or not t.walkable:
                    continue
                p = self.find_local_path(
                    map_group, map_num, start_xy, goal_xy, can_surf=can_surf, visible_objects=visible_objects
                )
                if p is not None and (best is None or len(p) < len(best[0])):
                    best = (p, face_dir)
            return best

        dist1 = [
            ((target_xy[0], target_xy[1] + 1), "UP"),
            ((target_xy[0], target_xy[1] - 1), "DOWN"),
            ((target_xy[0] - 1, target_xy[1]), "RIGHT"),
            ((target_xy[0] + 1, target_xy[1]), "LEFT"),
        ]
        found = _best_from(dist1)
        if found is not None or not allow_counter_dist2:
            return found

        dist2 = [
            ((target_xy[0], target_xy[1] + 2), "UP"),
            ((target_xy[0] - 2, target_xy[1]), "RIGHT"),
            ((target_xy[0] + 2, target_xy[1]), "LEFT"),
        ]
        return _best_from(dist2)

    def directed_reachable_tiles(
        self,
        map_group: int,
        map_num: int,
        start_xy: Tuple[int, int],
        can_surf: bool = False,
        visible_objects: Iterable[VisibleObject] = (),
    ) -> Dict[Tuple[int, int], int]:
        """Directed BFS over observed tiles, plus terminal non-walkable animated building doors."""
        ma = self.maps.get(map_id_of(map_group, map_num))
        if ma is None:
            return {}
        solid_coords = self._solid_coords_for(ma, visible_objects, exclude_xy=start_xy)
        dist: Dict[Tuple[int, int], int] = {start_xy: 0}
        q: deque[Tuple[int, int]] = deque([start_xy])

        while q:
            cx, cy = q.popleft()
            cd = dist[(cx, cy)]
            for step in self._step_neighbors(ma, cx, cy, can_surf, solid_coords, set(), None):
                nxt = step.target_xy
                if nxt not in dist:
                    dist[nxt] = cd + 1
                    q.append(nxt)

        # Mark non-walkable animated outdoor doors as terminal reachable warps from walkable doorsteps
        for wr in ma.warps.values():
            wxy = (wr.x, wr.y)
            if wxy in dist or wxy in solid_coords:
                continue
            adj_dists: List[int] = []
            for dx, dy in DIRS.values():
                nxy = (wr.x + dx, wr.y + dy)
                if nxy in dist:
                    nt = ma.tiles.get(_xy_key(nxy[0], nxy[1]))
                    if nt is None or nt.walkable:
                        adj_dists.append(dist[nxy])
            if adj_dists:
                dist[wxy] = min(adj_dists) + 1
        return dist

    def map_exploration_status(self, map_id: str) -> Dict[str, Any]:
        ma = self.maps.get(map_id)
        if ma is None:
            return {
                "seen_tiles": 0,
                "total_tiles": 0,
                "unseen_frontiers": 0,
                "unvisited_warps": 0,
                "uncrossed_borders": 0,
                "unread_signs": 0,
                "fully_explored": False,
            }
        unseen_frontiers = 0
        for tk, tr in ma.tiles.items():
            if not tr.walkable:
                continue
            tx, ty = _parse_xy(tk)
            for dx, dy in DIRS.values():
                nx, ny = tx + dx, ty + dy
                if ma.map_w > 0 and ma.map_h > 0 and not (0 <= nx < ma.map_w and 0 <= ny < ma.map_h):
                    continue
                if _xy_key(nx, ny) not in ma.tiles:
                    unseen_frontiers += 1
                    break
        unvisited_warps = sum(
            1 for wr in ma.warps.values()
            if wr.visits == 0 and not self.is_dead_warp(map_id, f"warp:{wr.x},{wr.y}")
        )
        uncrossed_borders = 0 if ma.is_indoors else sum(
            1 for br in ma.borders.values() if br.visits == 0 and br.active_exit_tiles()
        )
        unread_signs = sum(1 for txt in ma.signs.values() if not txt)
        total_tiles = ma.map_w * ma.map_h if (ma.map_w > 0 and ma.map_h > 0) else len(ma.tiles)
        return {
            "seen_tiles": len(ma.tiles),
            "total_tiles": total_tiles,
            "unseen_frontiers": unseen_frontiers,
            "unvisited_warps": unvisited_warps,
            "uncrossed_borders": uncrossed_borders,
            "unread_signs": unread_signs,
            "fully_explored": (unseen_frontiers == 0 and unvisited_warps == 0 and uncrossed_borders == 0),
        }

    def downstream_has_unexplored(self, origin_map_id: str, dest_map_id: str, max_depth: int = 4) -> bool:
        if not dest_map_id or dest_map_id not in self.maps:
            return True
        visited: Set[str] = {origin_map_id}
        q: deque[Tuple[str, int]] = deque([(dest_map_id, 0)])
        while q:
            mid, depth = q.popleft()
            if mid in visited:
                continue
            visited.add(mid)
            st = self.map_exploration_status(mid)
            if not st["fully_explored"]:
                return True
            if depth >= max_depth:
                continue
            ma = self.maps.get(mid)
            if ma is None:
                continue
            for wr in ma.warps.values():
                if wr.dest_map_id and wr.dest_map_id not in visited:
                    q.append((wr.dest_map_id, depth + 1))
            for br in ma.borders.values():
                if br.dest_map_id and br.dest_map_id not in visited:
                    q.append((br.dest_map_id, depth + 1))
        return False

    def build_semantic_pois(
        self,
        state: GameStateV2,
        can_surf: bool = False,
        max_frontiers: int = 6,
    ) -> SemanticPOISet:
        """Build deterministic symbolic POI catalog for the current map (zero raw coords needed by LLM)."""
        cur_mid = map_id_of(state.map_group, state.map_num)
        pois = SemanticPOISet(map_id=cur_mid, map_name=state.map_name)
        ma = self.maps.get(cur_mid)
        if ma is None or not state.in_game:
            return pois

        reach = self.directed_reachable_tiles(
            state.map_group,
            state.map_num,
            (state.x, state.y),
            can_surf=can_surf or state.is_surfing,
            visible_objects=state.visible_objects,
        )

        # 1. Reachable Doors / Warps (sorted: UNVISITED first, then closest)
        door_rows: List[Tuple[int, int, WarpRecord, str]] = []
        for wr in ma.warps.values():
            wxy = (wr.x, wr.y)
            ek = f"warp:{wr.x},{wr.y}"
            if wxy not in reach or self.is_dead_warp(cur_mid, ek):
                continue
            pen = self.edge_penalties.get((cur_mid, ek), 0.0)
            if wr.visits == 0 and pen >= 40.0:
                continue
            if wr.visits == 0 or not wr.dest_map_id:
                status = "UNVISITED"
                prio = 0
            elif self.downstream_has_unexplored(cur_mid, wr.dest_map_id):
                status = "HAS_UNEXPLORED"
                prio = 1
            else:
                status = "FULLY_EXPLORED_DEAD_END"
                prio = 2
            door_rows.append((prio, reach[wxy], wr, status))
        door_rows.sort(key=lambda r: (r[0], r[1], r[2].x, r[2].y))
        for idx, (_prio, dist_s, wr, status) in enumerate(door_rows, start=1):
            pid = f"door_{idx}"
            pois.doors[pid] = DoorPOI(
                poi_id=pid,
                x=wr.x,
                y=wr.y,
                steps=dist_s,
                visits=wr.visits,
                dest=wr.dest_map_name or "UNVISITED",
                status=status,
                edge_key=f"warp:{wr.x},{wr.y}",
            )

        # 2. Spatially diversified Fog-of-War Frontiers
        f_cands: List[Tuple[int, Tuple[int, int]]] = []
        for (tx, ty), d in reach.items():
            t = ma.tiles.get(_xy_key(tx, ty))
            if t is None or not t.walkable:
                continue
            for dx, dy in DIRS.values():
                nx, ny = tx + dx, ty + dy
                if ma.map_w > 0 and ma.map_h > 0 and not (0 <= nx < ma.map_w and 0 <= ny < ma.map_h):
                    continue
                if _xy_key(nx, ny) not in ma.tiles:
                    f_cands.append((d, (tx, ty)))
                    break
        f_cands.sort(key=lambda item: (item[0], item[1][0], item[1][1]))
        spread: List[Tuple[int, Tuple[int, int]]] = []
        seen_sec: Set[Tuple[int, int]] = set()
        overflow: List[Tuple[int, Tuple[int, int]]] = []
        for item in f_cands:
            sec = (item[1][0] // 4, item[1][1] // 4)
            if sec not in seen_sec:
                seen_sec.add(sec)
                spread.append(item)
            else:
                overflow.append(item)
        for idx, (dist_s, (fx, fy)) in enumerate((spread + overflow)[:max_frontiers], start=1):
            pid = f"frontier_{idx}"
            pois.frontiers[pid] = FrontierPOI(
                poi_id=pid,
                x=fx,
                y=fy,
                steps=dist_s,
                sector_label=f"sector_{fx // 4}_{fy // 4}",
            )

        # 3. Unread Signs
        s_rows: List[Tuple[int, int, int]] = []
        for sk, txt in ma.signs.items():
            if txt:
                continue
            sx, sy = _parse_xy(sk)
            adj = [reach[(sx + dx, sy + dy)] for dx, dy in DIRS.values() if (sx + dx, sy + dy) in reach]
            if adj:
                s_rows.append((min(adj), sx, sy))
        s_rows.sort()
        for idx, (dist_s, sx, sy) in enumerate(s_rows[:6], start=1):
            pid = f"sign_{idx}"
            pois.signs[pid] = SignPOI(poi_id=pid, x=sx, y=sy, steps=dist_s)

        # 4. Interactable Visible Objects (NPCs, Item Balls, Cut Trees, Boulders, Fossils)
        mlow_cur = state.map_name.lower()
        allow_repeat_npc = any(k in mlow_cur for k in ("pokemoncenter", "_mart", "departmentstore", "gym", "lab"))
        obj_rows: List[Tuple[int, VisibleObject, int, str]] = []
        for o in state.visible_objects:
            rec = ma.npc_talks.get(str(o.object_id)) or {}
            if o.kind == "npc" and not allow_repeat_npc and int(rec.get("no_progress", 0)) >= 2:
                continue
            adj = [reach[(o.x + dx, o.y + dy)] for dx, dy in DIRS.values() if (o.x + dx, o.y + dy) in reach]
            if not adj:
                # Also check dist-2 counter NPCs (Nurse Joy / Mart clerks)
                adj2 = [reach[(o.x + 2 * dx, o.y + 2 * dy)] for dx, dy in DIRS.values() if (o.x + 2 * dx, o.y + 2 * dy) in reach]
                if not adj2:
                    continue
                dist_s = min(adj2)
            else:
                dist_s = min(adj)
            obj_rows.append((dist_s, o, int(rec.get("count", 0)), str(rec.get("last_dialogue") or "")))
        obj_rows.sort(key=lambda r: (r[0], r[1].object_id))
        counts_by_prefix: Dict[str, int] = {}
        for dist_s, o, tcnt, ldlg in obj_rows[:10]:
            prefix = "item" if o.kind in ("item_ball", "fossil") else ("tree" if o.kind == "cut_tree" else o.kind)
            counts_by_prefix[prefix] = counts_by_prefix.get(prefix, 0) + 1
            pid = f"{prefix}_{counts_by_prefix[prefix]}"
            pois.objects[pid] = ObjectPOI(
                poi_id=pid,
                object_id=o.object_id,
                kind=o.kind,
                x=o.x,
                y=o.y,
                steps=dist_s,
                talked_count=tcnt,
                last_dialogue=ldlg,
            )

        # 5. Reachable Outdoor Borders
        if not state.is_indoors:
            for br in ma.borders.values():
                r_tiles = [t for t in br.active_exit_tiles() if t in reach]
                if not r_tiles:
                    continue
                ek = f"border:{br.direction}"
                pen = self.edge_penalties.get((cur_mid, ek), 0.0)
                if br.visits == 0 and pen >= 40.0:
                    continue
                best_t = min(r_tiles, key=lambda t: reach[t])
                if br.visits == 0 or not br.dest_map_id:
                    bstat = "UNVISITED"
                elif self.downstream_has_unexplored(cur_mid, br.dest_map_id):
                    bstat = "HAS_UNEXPLORED"
                else:
                    bstat = "FULLY_EXPLORED_DEAD_END"
                pois.borders[br.direction] = {
                    "direction": br.direction,
                    "steps": reach[best_t],
                    "visits": br.visits,
                    "dest": br.dest_map_name or "UNVISITED",
                    "status": bstat,
                }

        # 6. Wild Encounter Patches (tall grass, surfable water, or cave/dungeon floor)
        grass_tiles = sorted(
            [(reach[xy], xy) for xy in reach if (ma.tiles.get(_xy_key(xy[0], xy[1])) and ma.tiles[_xy_key(xy[0], xy[1])].is_tall_grass)],
            key=lambda item: item[0],
        )
        if len(grass_tiles) >= 2:
            pois.wild_patches["grass_1"] = WildPatchPOI(
                poi_id="grass_1",
                kind="tall_grass",
                sample_tiles=[xy for _, xy in grass_tiles[:12]],
                steps=grass_tiles[0][0],
                tile_count=len(grass_tiles),
            )
        elif any(kw in mlow_cur for kw in CAVE_DUNGEON_KEYWORDS):
            floor_tiles = sorted(
                [(reach[xy], xy) for xy in reach if (ma.tiles.get(_xy_key(xy[0], xy[1])) and ma.tiles[_xy_key(xy[0], xy[1])].walkable and not ma.tiles[_xy_key(xy[0], xy[1])].is_warp)],
                key=lambda item: item[0],
            )
            if len(floor_tiles) >= 4:
                pois.wild_patches["cave_1"] = WildPatchPOI(
                    poi_id="cave_1",
                    kind="cave_floor",
                    sample_tiles=[xy for _, xy in floor_tiles[:12]],
                    steps=floor_tiles[0][0],
                    tile_count=len(floor_tiles),
                )
        if can_surf or state.is_surfing:
            water_tiles = sorted(
                [(reach[xy], xy) for xy in reach if (ma.tiles.get(_xy_key(xy[0], xy[1])) and ma.tiles[_xy_key(xy[0], xy[1])].is_water)],
                key=lambda item: item[0],
            )
            if len(water_tiles) >= 2:
                pois.wild_patches["water_1"] = WildPatchPOI(
                    poi_id="water_1",
                    kind="water",
                    sample_tiles=[xy for _, xy in water_tiles[:12]],
                    steps=water_tiles[0][0],
                    tile_count=len(water_tiles),
                )

        return pois

    def find_route_to_map(
        self,
        start_map_group: int,
        start_map_num: int,
        start_xy: Tuple[int, int],
        target_map_name_or_id: str,
        can_surf: bool = False,
        can_fly: bool = False,
        unlocked_fly_towns: Iterable[str] = (),
    ) -> Optional[List[RouteStep]]:
        start_mid = map_id_of(start_map_group, start_map_num)
        target_low = target_map_name_or_id.strip().lower()
        target_ids = {
            mid for mid, ma in self.maps.items()
            if mid.lower() == target_low or ma.map_name.lower() == target_low
        }
        if not target_ids:
            return None
        if start_mid in target_ids:
            return []

        unlocked_low = {t.lower() for t in unlocked_fly_towns}
        pq: List[Tuple[float, str, Optional[Tuple[int, int]]]] = [(0.0, start_mid, start_xy)]
        best_cost: Dict[Tuple[str, Optional[Tuple[int, int]]], float] = {(start_mid, start_xy): 0.0}
        parent: Dict[Tuple[str, Optional[Tuple[int, int]]], Tuple[Tuple[str, Optional[Tuple[int, int]]], RouteStep]] = {}

        while pq:
            cost, cur_mid, entry_xy = heapq.heappop(pq)
            cur_node = (cur_mid, entry_xy)
            if cur_mid in target_ids:
                hops: List[RouteStep] = []
                n = cur_node
                while n in parent:
                    prev_n, step = parent[n]
                    hops.append(step)
                    n = prev_n
                hops.reverse()
                return hops
            if cost > best_cost.get(cur_node, 1e9):
                continue

            ma = self.maps.get(cur_mid)
            if ma is None:
                continue

            reachable: Optional[Dict[Tuple[int, int], int]] = None
            if entry_xy is not None:
                mg, mn = (int(p) for p in cur_mid.split(":"))
                reachable = self.directed_reachable_tiles(mg, mn, entry_xy, can_surf=can_surf)

            for wr in ma.warps.values():
                if not wr.dest_map_id or wr.dest_map_id not in self.maps:
                    continue
                wxy = (wr.x, wr.y)
                if reachable is not None and wxy not in reachable:
                    continue
                ek = f"warp:{wr.x},{wr.y}"
                pen = self.edge_penalties.get((cur_mid, ek), 0.0)
                hop_cost = 2.0 + (reachable[wxy] * 0.05 if reachable else 0.0) + pen
                nxt_node = (wr.dest_map_id, wr.dest_xy)
                nc = cost + hop_cost
                if nc < best_cost.get(nxt_node, 1e9):
                    best_cost[nxt_node] = nc
                    parent[nxt_node] = (
                        cur_node,
                        RouteStep(
                            from_map_id=cur_mid,
                            to_map_id=wr.dest_map_id,
                            to_map_name=wr.dest_map_name or self.maps[wr.dest_map_id].map_name,
                            edge_kind="warp",
                            edge_key=ek,
                            via_xy=wxy,
                            direction=wr.enter_dir,
                            cost=hop_cost,
                        ),
                    )
                    heapq.heappush(pq, (nc, nxt_node[0], nxt_node[1]))

            for br in ma.borders.values():
                if not br.dest_map_id or br.dest_map_id not in self.maps:
                    continue
                if reachable is not None:
                    r_exits = [et for et in br.active_exit_tiles() if et in reachable]
                    if not r_exits:
                        continue
                    walk_cost = min(reachable[et] for et in r_exits) * 0.05
                else:
                    walk_cost = 0.0
                ek = f"border:{br.direction}"
                pen = self.edge_penalties.get((cur_mid, ek), 0.0)
                hop_cost = 1.5 + walk_cost + pen
                nxt_node = (br.dest_map_id, None)
                nc = cost + hop_cost
                if nc < best_cost.get(nxt_node, 1e9):
                    best_cost[nxt_node] = nc
                    parent[nxt_node] = (
                        cur_node,
                        RouteStep(
                            from_map_id=cur_mid,
                            to_map_id=br.dest_map_id,
                            to_map_name=br.dest_map_name or self.maps[br.dest_map_id].map_name,
                            edge_kind="border",
                            edge_key=ek,
                            direction=br.direction,
                            cost=hop_cost,
                        ),
                    )
                    heapq.heappush(pq, (nc, nxt_node[0], nxt_node[1]))

            if can_fly and not ma.is_indoors:
                for fmid, fma in self.maps.items():
                    if fmid == cur_mid or fma.is_indoors:
                        continue
                    if fma.map_name.lower() in unlocked_low:
                        nc = cost + 3.0
                        nxt_node = (fmid, None)
                        if nc < best_cost.get(nxt_node, 1e9):
                            best_cost[nxt_node] = nc
                            parent[nxt_node] = (
                                cur_node,
                                RouteStep(
                                    from_map_id=cur_mid,
                                    to_map_id=fmid,
                                    to_map_name=fma.map_name,
                                    edge_kind="fly",
                                    edge_key=f"fly:{fma.map_name}",
                                    cost=3.0,
                                ),
                            )
                            heapq.heappush(pq, (nc, nxt_node[0], nxt_node[1]))
        return None

    def total_verified_transitions(self) -> int:
        total = 0
        for ma in self.maps.values():
            total += sum(1 for wr in ma.warps.values() if wr.visits > 0 and wr.dest_map_id)
            total += sum(1 for br in ma.borders.values() if br.visits > 0 and br.dest_map_id)
        return total

    def save(self, path: Optional[Path] = None) -> None:
        out = path or self.save_path
        if out is None:
            return
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 3,
            "last_story_sig": self._last_story_sig,
            "maps": {mid: ma.to_dict() for mid, ma in self.maps.items()},
            "edge_penalties": {f"{mid}|{ek}": v for (mid, ek), v in self.edge_penalties.items()},
            "dead_warps": sorted(f"{mid}|{ek}" for (mid, ek) in self.dead_warps),
        }
        tmp = out.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out)

    def load(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        self._last_story_sig = str(data.get("last_story_sig") or "")
        self.maps = {mid: MapAtlas.from_dict(md) for mid, md in data.get("maps", {}).items()}
        self.dead_warps = set()
        for item in data.get("dead_warps", []):
            if "|" in item:
                mid, ek = item.split("|", 1)
                self.dead_warps.add((mid, ek))
        self.edge_penalties = {}
        for k, v in data.get("edge_penalties", {}).items():
            if "|" in k:
                mid, ek = k.split("|", 1)
                self.edge_penalties[(mid, ek)] = float(v)
