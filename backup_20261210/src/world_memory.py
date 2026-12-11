"""Persistent spatial world memory, door-bounce protection, and BFS frontier explorer."""

from __future__ import annotations

import heapq
import json
import os
import random
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from . import config
from .leafgreen_ram import GameState, LEDGE_JUMP_BEHAVIOR_FOR_DIR, LeafGreenRAMReader


class WorldMemory:
    """Learns town/route layouts, remembers doors/signs/NPCs, blocks door-bounce loops, and finds frontiers."""

    def __init__(self, path: Path = config.WORLD_MEMORY_PATH):
        self.path = path
        self.maps: Dict[str, Dict[str, Any]] = {}
        self._visited_sets: Dict[str, Set[Tuple[int, int]]] = {}
        self._bounce_locks: Dict[Tuple[int, int, int, int], int] = {}
        self._last_state: Optional[GameState] = None
        self._last_exited_map: str = ""
        self._load()

    @staticmethod
    def map_id(map_group: int, map_num: int) -> str:
        return f"g{map_group}:m{map_num}"

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.maps = raw.get("maps", {})
            for mid, mdata in self.maps.items():
                vset: Set[Tuple[int, int]] = set()
                for item in mdata.get("visited", []):
                    if isinstance(item, list) and len(item) == 2:
                        vset.add((int(item[0]), int(item[1])))
                self._visited_sets[mid] = vset
                # Self-heal: never allow verified warps or ALL warps on a map to remain failed
                wdict = mdata.get("warps", {})
                if wdict:
                    for winfo in wdict.values():
                        if winfo.get("verified_to") or int(winfo.get("visits", 0)) > 0:
                            winfo["failed"] = False
                    if all(winfo.get("failed") for winfo in wdict.values()):
                        for winfo in wdict.values():
                            winfo["failed"] = False
        except Exception:
            self.maps = {}
            self._visited_sets = {}

    def save(self) -> None:
        try:
            for mid, vset in self._visited_sets.items():
                if mid in self.maps:
                    self.maps[mid]["visited"] = sorted([[x, y] for (x, y) in vset])
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"maps": self.maps}, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def find_map_routes(
        self,
        start_map: str,
        max_depth: int = 5,
        edge_penalties: Optional[Dict[Tuple[str, str], float]] = None,
    ) -> Dict[str, str]:
        """Dijkstra SPF over known map connections and warps returning lowest-weight first hop."""
        if not start_map:
            return {}
        penalties = edge_penalties or {}
        adj: Dict[str, List[Tuple[str, str, float]]] = {}
        for mdata in self.maps.values():
            src = str(mdata.get("name", ""))
            if not src:
                continue
            edges = adj.setdefault(src, [])
            for dname, cinfo in mdata.get("connections", {}).items():
                dst = str(cinfo.get("to", ""))
                if dst:
                    hint = f"go_to_exit({dname})"
                    w_cost = 1.0 + max(0.0, float(penalties.get((src, hint), 0.0)))
                    edges.append((dst, hint, w_cost))
            for winfo in mdata.get("warps", {}).values():
                dst = str(winfo.get("verified_to") or winfo.get("to") or "")
                if dst:
                    hint = f"enter_warp({winfo['x']},{winfo['y']}->{dst})"
                    base_pen = 50.0 if winfo.get("failed") else 0.0
                    w_cost = 1.0 + base_pen + max(0.0, float(penalties.get((src, hint), 0.0)))
                    edges.append((dst, hint, w_cost))

        first_hop: Dict[str, str] = {}
        best_cost: Dict[str, float] = {start_map: 0.0}
        heap: List[Tuple[float, int, str, Optional[str]]] = [(0.0, 0, start_map, None)]
        while heap:
            cost, depth, cur, hop = heapq.heappop(heap)
            if cost > best_cost.get(cur, 1e18):
                continue
            if hop is not None and cur not in first_hop:
                first_hop[cur] = hop
            if depth >= max_depth:
                continue
            for nxt, action_hint, w_cost in adj.get(cur, []):
                ncost = cost + w_cost
                if ncost < best_cost.get(nxt, 1e18):
                    best_cost[nxt] = ncost
                    heapq.heappush(heap, (ncost, depth + 1, nxt, hop or action_hint))
        return first_hop

    def _ensure_map(self, state: GameState) -> Tuple[str, Dict[str, Any], Set[Tuple[int, int]]]:
        mid = self.map_id(state.map_group, state.map_num)
        if mid not in self.maps:
            self.maps[mid] = {
                "name": state.map_name,
                "width": state.map_w,
                "height": state.map_h,
                "total_walkable": 0,
                "visited": [],
                "warps": {},
                "connections": {},
                "signs": {},
                "npcs": {},
            }
        mdata = self.maps[mid]
        mdata["name"] = state.map_name
        if state.map_w > 0:
            mdata["width"] = state.map_w
        if state.map_h > 0:
            mdata["height"] = state.map_h

        vset = self._visited_sets.setdefault(mid, set())
        return mid, mdata, vset

    def observe(self, state: GameState, reader: LeafGreenRAMReader, step: int, last_dir: str = "") -> Optional[str]:
        """Record current tile, map structure, and any map transition; return transition event string if changed."""
        if not state.in_game:
            return None

        mid, mdata, vset = self._ensure_map(state)
        transition_msg: Optional[str] = None

        # Detect map transition & apply door-bounce lock on the return doorway!
        prev = self._last_state
        if prev is not None and prev.in_game and (prev.map_group != state.map_group or prev.map_num != state.map_num):
            prev_mid = self.map_id(prev.map_group, prev.map_num)
            prev_mdata = self.maps.get(prev_mid, {})
            prev_warps = prev_mdata.get("warps", {})

            # Record outgoing warp on previous map if standing on or adjacent to one
            best_pw_key = None
            best_pw_dist = 99
            for wk, winfo in prev_warps.items():
                wx, wy = [int(v) for v in wk.split(",")]
                d = abs(wx - prev.x) + abs(wy - prev.y)
                if d < best_pw_dist:
                    best_pw_dist = d
                    best_pw_key = wk
            if best_pw_key is not None and best_pw_dist <= 2:
                pw = prev_warps[best_pw_key]
                pw["verified_to"] = state.map_name
                pw["dest_pos"] = [state.x, state.y]
                pw["visits"] = int(pw.get("visits", 0)) + 1
                if last_dir in ("UP", "DOWN", "LEFT", "RIGHT"):
                    pw["enter_dir"] = last_dir

            # Lock the return warp on the NEW map (within 1 tile of arrival or matching prev.map_name)
            for w in state.warps:
                d = abs(w["x"] - state.x) + abs(w["y"] - state.y)
                if d <= 1 or (d <= 2 and w["to"] == prev.map_name):
                    self._bounce_locks[(state.map_group, state.map_num, w["x"], w["y"])] = (
                        step + config.DOOR_BOUNCE_COOLDOWN_STEPS
                    )

            self._last_exited_map = prev.map_name
            transition_msg = f"Transitioned {prev.map_name} ({prev.x},{prev.y}) -> {state.map_name} ({state.x},{state.y})"

        # Mark player tile + immediate 1-tile sight radius of walkable tiles as visited/seen
        vset.add((state.x, state.y))
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            nx, ny = state.x + dx, state.y + dy
            if 0 <= nx < max(1, state.map_w) and 0 <= ny < max(1, state.map_h):
                if reader._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, nx, ny):
                    vset.add((nx, ny))

        # Compute total walkable count once per map layout
        if mdata.get("total_walkable", 0) <= 0 and state.vmap_tiles and state.map_w > 0 and state.map_h > 0:
            tw = 0
            for ty in range(state.map_h):
                for tx in range(state.map_w):
                    if reader._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, tx, ty):
                        tw += 1
            mdata["total_walkable"] = max(1, tw)

        # Merge warps
        wdict = mdata.setdefault("warps", {})
        for w in state.warps:
            wk = f"{w['x']},{w['y']}"
            entry = wdict.setdefault(wk, {
                "x": w["x"],
                "y": w["y"],
                "to": w["to"],
                "verified_to": None,
                "enter_dir": None,
                "visits": 0,
                "failed": False,
            })
            if w["to"] != "DynamicWarp":
                entry["to"] = w["to"]

        # Merge border connections
        cdict = mdata.setdefault("connections", {})
        for c in state.connections:
            cdict[c["dir"]] = {
                "dir": c["dir"],
                "to": c["to"],
                "target": c.get("target"),
                "exit_tiles": c.get("exit_tiles", [])[:6],
            }

        # Merge sign coordinates
        sdict = mdata.setdefault("signs", {})
        for s in state.signs:
            sk = f"{s['x']},{s['y']}"
            if sk not in sdict:
                sdict[sk] = ""

        self._last_state = state
        return transition_msg

    def record_interaction(self, state: GameState, tx: int, ty: int, text: str) -> None:
        if not state.in_game:
            return
        _, mdata, _ = self._ensure_map(state)
        key = f"{tx},{ty}"
        if key in mdata.get("signs", {}):
            if text:
                mdata["signs"][key] = text[:120]
            elif not mdata["signs"][key]:
                mdata["signs"][key] = "(checked)"
        else:
            npcs = mdata.setdefault("npcs", {})
            prev = npcs.get(key, {"talks": 0, "last_text": ""})
            npcs[key] = {
                "talks": int(prev.get("talks", 0)) + 1,
                "last_text": (text[:120] if text else prev.get("last_text", "")),
            }

    def mark_warp_failed(self, map_group: int, map_num: int, wx: int, wy: int) -> None:
        mid = self.map_id(map_group, map_num)
        if mid in self.maps:
            wdict = self.maps[mid].get("warps", {})
            wk = f"{wx},{wy}"
            if wk in wdict:
                winfo = wdict[wk]
                # Never blacklist a warp that already worked before!
                if winfo.get("verified_to") or int(winfo.get("visits", 0)) > 0:
                    return
                winfo["failed"] = True
                # Never leave 0 usable warps on a map
                if all(w.get("failed") for w in wdict.values()):
                    for w in wdict.values():
                        w["failed"] = False

    def is_bounce_locked(self, map_group: int, map_num: int, wx: int, wy: int, step: int) -> bool:
        exp = self._bounce_locks.get((map_group, map_num, wx, wy), -1)
        return step < exp

    def get_forbidden_warps(self, state: GameState, step: int, goal_text: str = "") -> Set[Tuple[int, int]]:
        """Return warp coords on current map that should NOT be stepped onto (failed or bounce-locked)."""
        mid = self.map_id(state.map_group, state.map_num)
        mdata = self.maps.get(mid, {})
        wdict = mdata.get("warps", {})
        goal_low = goal_text.lower()

        forbid: Set[Tuple[int, int]] = set()
        for wk, winfo in wdict.items():
            wx, wy = int(winfo["x"]), int(winfo["y"])
            dest = str(winfo.get("verified_to") or winfo.get("to") or "")
            if winfo.get("failed"):
                forbid.add((wx, wy))
                continue
            if self.is_bounce_locked(state.map_group, state.map_num, wx, wy, step):
                forbid.add((wx, wy))
        return forbid

    def get_learned_warp_enter_dir(self, map_group: int, map_num: int, wx: int, wy: int) -> Optional[str]:
        mid = self.map_id(map_group, map_num)
        winfo = self.maps.get(mid, {}).get("warps", {}).get(f"{wx},{wy}", {})
        return winfo.get("enter_dir")

    def find_frontiers_and_targets(
        self,
        state: GameState,
        reader: LeafGreenRAMReader,
        step: int,
        goal_text: str = "",
        blocked_edges: Optional[Set[Tuple[Tuple[int, int], Tuple[int, int]]]] = None,
        edge_weights: Optional[Dict[Tuple[Tuple[int, int], Tuple[int, int]], float]] = None,
    ) -> Dict[str, Any]:
        """Flood-fill current map to find reachable exits, unvisited warps, signs, triggers, and frontiers."""
        if not state.in_game or not state.vmap_tiles or state.vmap_w <= 0:
            return {"explored_pct": 0, "exits": [], "warps": [], "frontiers": [], "unread_signs": [], "triggers": []}

        mid, mdata, vset = self._ensure_map(state)
        total_w = max(1, int(mdata.get("total_walkable", 1)))
        in_bounds_visited = sum(1 for (vx, vy) in vset if 0 <= vx < max(1, state.map_w) and 0 <= vy < max(1, state.map_h))
        explored_pct = min(100, int((in_bounds_visited * 100) / total_w))

        npc_coords = {(n["x"], n["y"]) for n in state.nearby_npcs}
        warp_coords = {(w["x"], w["y"]) for w in state.warps}
        forbid_warps = self.get_forbidden_warps(state, step, goal_text)

        # Full-map BFS from (state.x, state.y) treating warps as terminal (do not flood through doors)
        dist_map: Dict[Tuple[int, int], int] = {(state.x, state.y): 0}
        q: Deque[Tuple[int, int]] = deque([(state.x, state.y)])
        dirs = [("UP", 0, -1), ("DOWN", 0, 1), ("LEFT", -1, 0), ("RIGHT", 1, 0)]

        max_w = state.map_w if state.map_w > 0 else max(1, state.vmap_w - 14)
        max_h = state.map_h if state.map_h > 0 else max(1, state.vmap_h - 14)

        while q:
            cx, cy = q.popleft()
            cd = dist_map[(cx, cy)]
            if cd >= 240:
                continue
            for dname, dx, dy in dirs:
                nx, ny = cx + dx, cy + dy
                if nx < 0 or ny < 0 or nx >= max_w or ny >= max_h:
                    continue
                nxt = (nx, ny)
                if nxt in dist_map or nxt in npc_coords:
                    continue
                if blocked_edges and ((cx, cy), nxt) in blocked_edges:
                    continue
                if nxt in warp_coords:
                    if nxt not in forbid_warps:
                        dist_map[nxt] = cd + 1
                    continue
                if reader._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, nx, ny):
                    dist_map[nxt] = cd + 1
                    q.append(nxt)
                else:
                    beh = reader._tile_behavior(
                        state.vmap_tiles, state.vmap_w, state.vmap_h, nx, ny, state.pri_attr_off, state.sec_attr_off
                    )
                    lx, ly = cx + 2 * dx, cy + 2 * dy
                    land = (lx, ly)
                    if (
                        0 <= lx < max_w
                        and 0 <= ly < max_h
                        and beh == LEDGE_JUMP_BEHAVIOR_FOR_DIR[dname]
                        and land not in dist_map
                        and land not in npc_coords
                        and land not in warp_coords
                        and reader._is_walkable(state.vmap_tiles, state.vmap_w, state.vmap_h, lx, ly)
                    ):
                        dist_map[land] = cd + 2
                        q.append(land)

        # 1. Reachable border exits
        exits_out: List[Dict[str, Any]] = []
        for c in state.connections:
            best_tile = None
            best_d = 9999
            for et in c.get("exit_tiles", []):
                pt = (int(et[0]), int(et[1]))
                if pt in dist_map and dist_map[pt] < best_d:
                    best_d = dist_map[pt]
                    best_tile = [pt[0], pt[1]]
            if best_tile is not None:
                exits_out.append({
                    "dir": c["dir"],
                    "to": c["to"],
                    "target": best_tile,
                    "steps": best_d,
                })

        # 2. Reachable warps (annotated with learned visits & bounce lock)
        wdict = mdata.get("warps", {})
        warps_out: List[Dict[str, Any]] = []
        for w in state.warps:
            wx, wy = w["x"], w["y"]
            winfo = wdict.get(f"{wx},{wy}", {})
            if winfo.get("failed"):
                continue
            locked = self.is_bounce_locked(state.map_group, state.map_num, wx, wy, step)
            # Check distance to warp tile OR adjacent walkable tile (for wall-door warps!)
            d = dist_map.get((wx, wy), 9999)
            if d == 9999:
                adj = [dist_map[(wx + dx, wy + dy)] + 1 for _, dx, dy in dirs if (wx + dx, wy + dy) in dist_map]
                if adj:
                    d = min(adj)
            if d < 9999:
                warps_out.append({
                    "x": wx,
                    "y": wy,
                    "to": winfo.get("verified_to") or w["to"],
                    "visits": int(winfo.get("visits", 0)),
                    "just_exited_cooldown": locked,
                    "steps": d,
                })
        warps_out.sort(key=lambda item: (item["just_exited_cooldown"], item["visits"], item["steps"]))

        # 3. Active story triggers (e.g. Oak grass trigger, Rival lab trigger)
        triggers_out: List[Dict[str, Any]] = []
        for tr in state.active_triggers:
            pt = (tr["x"], tr["y"])
            if pt in dist_map:
                triggers_out.append({"x": pt[0], "y": pt[1], "steps": dist_map[pt]})
        triggers_out.sort(key=lambda item: item["steps"])

        # 4. Unread signs
        sdict = mdata.get("signs", {})
        unread_signs: List[Dict[str, Any]] = []
        for sk, stext in sdict.items():
            if stext:
                continue
            sx, sy = [int(v) for v in sk.split(",")]
            adj = [dist_map[(sx + dx, sy + dy)] for _, dx, dy in dirs if (sx + dx, sy + dy) in dist_map]
            if adj:
                unread_signs.append({"x": sx, "y": sy, "steps": min(adj)})
        unread_signs.sort(key=lambda item: item["steps"])

        # 5. Unexplored walkable frontiers (pick best reachable unvisited tiles in N/S/E/W quadrants)
        unvisited_candidates: List[Tuple[int, int, int, str]] = []
        for (tx, ty), d in dist_map.items():
            if d == 0 or (tx, ty) in warp_coords or (tx, ty) in vset:
                continue
            # Count unvisited neighbors in 2-tile box to reward open unexplored areas
            gain = 0
            for gy in range(-2, 3):
                for gx in range(-2, 3):
                    nt = (tx + gx, ty + gy)
                    if nt in dist_map and nt not in vset:
                        gain += 1
            if abs(ty - state.y) >= abs(tx - state.x):
                qdir = "NORTH" if ty < state.y else "SOUTH"
            else:
                qdir = "WEST" if tx < state.x else "EAST"
            score = gain * 3 - d
            unvisited_candidates.append((score, d, tx * 1000 + ty, qdir))

        unvisited_candidates.sort(key=lambda item: (-item[0], item[1]))
        frontiers: List[Dict[str, Any]] = []
        chosen_pts: List[Tuple[int, int]] = []
        for _score, d, packed, qdir in unvisited_candidates:
            fx, fy = packed // 1000, packed % 1000
            if any(abs(fx - cx) + abs(fy - cy) < 5 for (cx, cy) in chosen_pts):
                continue
            chosen_pts.append((fx, fy))
            frontiers.append({"x": fx, "y": fy, "dir": qdir, "steps": d})
            if len(frontiers) >= 4:
                break

        # Fallback random wander target if 100% of current reachable tiles are already visited
        wander_tiles = [pt for pt, d in dist_map.items() if d >= 4 and pt not in warp_coords and pt not in forbid_warps]
        fallback_wander = list(random.choice(wander_tiles)) if wander_tiles else None

        return {
            "explored_pct": explored_pct,
            "just_exited": self._last_exited_map or None,
            "exits": exits_out,
            "warps": warps_out[:8],
            "triggers": triggers_out[:4],
            "unread_signs": unread_signs[:4],
            "read_signs": {k: v for k, v in sdict.items() if v and v != "(checked)"},
            "frontiers": frontiers,
            "fallback_wander": fallback_wander,
            "map_routes": self.find_map_routes(state.map_name, max_depth=5),
        }

    @staticmethod
    def llm_summary(targets: Dict[str, Any]) -> Dict[str, Any]:
        """Compact spatial memory block injected into Planner & Executor prompts."""
        out: Dict[str, Any] = {
            "explored_pct": targets.get("explored_pct", 0),
        }
        if targets.get("just_exited"):
            out["just_exited"] = targets["just_exited"]
        if targets.get("exits"):
            out["reachable_exits"] = targets["exits"]
        if targets.get("warps"):
            out["known_doors_warps"] = targets["warps"]
        if targets.get("triggers"):
            out["story_step_triggers"] = targets["triggers"]
        if targets.get("frontiers"):
            out["unexplored_frontiers"] = targets["frontiers"]
        if targets.get("read_signs"):
            out["learned_signs"] = targets["read_signs"]
        if targets.get("map_routes"):
            out["known_map_routes"] = dict(list(targets["map_routes"].items())[:10])
        return out

    @staticmethod
    def hud_summary(targets: Dict[str, Any]) -> str:
        pct = targets.get("explored_pct", 0)
        exits = [f"{e['dir'][0]}->{e['to']}" for e in targets.get("exits", [])]
        doors = [f"{w['to']}({w['visits']}v)" for w in targets.get("warps", [])[:3]]
        parts = [f"MEM: {pct}% explored"]
        if exits:
            parts.append("Exits: " + ", ".join(exits))
        elif doors:
            parts.append("Doors: " + ", ".join(doors))
        return " | ".join(parts)
