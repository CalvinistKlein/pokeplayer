"""Full ground-truth RAM snapshot writer and deduplicated compact LLM view."""

from __future__ import annotations

import os
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config


def _status_code(status: int) -> str:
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
    return "STS"


def format_party_line(p: Any, slot: Optional[int] = None) -> str:
    """Format one party Pokemon as a single compact, unambiguous line."""
    nick = getattr(p, "nickname", "") or getattr(p, "species", "?")
    sp = getattr(p, "species", "?")
    label = f"{nick} {sp}" if nick.lower() != sp.lower() else sp
    lv = int(getattr(p, "level", 1))
    hp = int(getattr(p, "hp", 0))
    mhp = int(getattr(p, "max_hp", 1))
    st = _status_code(int(getattr(p, "status", 0)))
    moves = getattr(p, "moves", []) or []
    pps = getattr(p, "pp", []) or []
    mv_str = " ".join(
        f"{m.replace(' ', '')}{pp}" for m, pp in zip(moves, pps) if m and m != "-"
    )
    prefix = f"[{slot}] " if slot is not None else ""
    return f"{prefix}{label} L{lv} {hp}/{mhp} {st} [{mv_str}]"


def build_party_summary(party_full: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize party health, fainted count, and level spread for even training & healing decisions."""
    if not party_full:
        return {"count": 0, "alive": 0, "fainted": 0, "needs_heal": False}
    levels = [int(p.get("level", 1)) for p in party_full]
    alive = sum(1 for p in party_full if int(p.get("hp", 0)) > 0)
    fainted = len(party_full) - alive
    lead = party_full[0]
    lead_hp_pct = int(lead.get("hp_pct", 0))
    needs_heal = (
        fainted > 0
        or lead_hp_pct < 50
        or any(p.get("status", "OK") != "OK" and int(p.get("hp", 0)) > 0 for p in party_full)
        or any(int(p.get("hp_pct", 0)) < 40 for p in party_full if int(p.get("hp", 0)) > 0)
    )
    lowest = min(party_full, key=lambda p: int(p.get("level", 1)))
    highest = max(party_full, key=lambda p: int(p.get("level", 1)))
    return {
        "count": len(party_full),
        "alive": alive,
        "fainted": fainted,
        "min_lv": min(levels),
        "max_lv": max(levels),
        "level_spread": max(levels) - min(levels),
        "lowest_slot": int(lowest.get("slot", 1)),
        "highest_slot": int(highest.get("slot", 1)),
        "needs_heal": needs_heal,
    }


def summarize_bag_counts(bag_items: List[str], items_pocket: Optional[List[str]] = None) -> Dict[str, int]:
    """Aggregate item strings like 'Poke Ball x14' or repeated names into {item: qty}."""
    counts: Counter[str] = Counter()
    seen_sources = list(bag_items or [])
    for raw in seen_sources:
        s = str(raw).strip()
        if not s:
            continue
        if " x" in s:
            name, qty_s = s.rsplit(" x", 1)
            try:
                counts[name.strip()] += int(qty_s.strip())
                continue
            except ValueError:
                pass
        counts[s] += 1
    for raw in (items_pocket or []):
        s = str(raw).strip()
        if not s:
            continue
        base = s.rsplit(" x", 1)[0].strip()
        if base not in counts:
            if " x" in s:
                try:
                    counts[base] += int(s.rsplit(" x", 1)[1].strip())
                    continue
                except ValueError:
                    pass
            counts[base] += 1
    return dict(counts)


def crop_ascii_9x9(grid_ascii: str) -> str:
    """Crop a 13x13 (or any odd NxN) ASCII local grid centered on P down to 9x9."""
    if not grid_ascii:
        return ""
    rows = [r for r in grid_ascii.splitlines() if r.strip()]
    if len(rows) <= 9:
        return "\n".join(rows)
    pr, pc = len(rows) // 2, len(rows[0]) // 2
    for r_i, row in enumerate(rows):
        c_i = row.find("P")
        if c_i != -1:
            pr, pc = r_i, c_i
            break
    r0 = max(0, min(len(rows) - 9, pr - 4))
    out_rows: List[str] = []
    for row in rows[r0:r0 + 9]:
        c0 = max(0, min(max(0, len(row) - 9), pc - 4))
        out_rows.append(row[c0:c0 + 9])
    return "\n".join(out_rows)


def build_snapshot_dict(
    state: Any,
    targets: Optional[Dict[str, Any]] = None,
    step: int = 0,
    local_ascii: str = "",
) -> Dict[str, Any]:
    """Construct full RAM ground-truth snapshot dictionary."""
    targets = targets or {}
    party_full = []
    party_lines = []
    for i, p in enumerate(getattr(state, "party", []) or []):
        party_lines.append(format_party_line(p, slot=i + 1))
        party_full.append({
            "slot": i + 1,
            "species_id": int(getattr(p, "species_id", 0)),
            "species": getattr(p, "species", ""),
            "nickname": getattr(p, "nickname", ""),
            "level": int(getattr(p, "level", 1)),
            "hp": int(getattr(p, "hp", 0)),
            "max_hp": int(getattr(p, "max_hp", 1)),
            "hp_pct": int(getattr(p, "hp_pct", 0)),
            "status": _status_code(int(getattr(p, "status", 0))),
            "moves": list(getattr(p, "moves", []) or []),
            "pp": list(getattr(p, "pp", []) or []),
        })

    enemy_obj = getattr(state, "enemy", None)
    enemy_dict = None
    if enemy_obj is not None:
        enemy_dict = {
            "species_id": int(getattr(enemy_obj, "species_id", 0)),
            "species": getattr(enemy_obj, "species", ""),
            "level": int(getattr(enemy_obj, "level", 1)),
            "hp": int(getattr(enemy_obj, "hp", 0)),
            "max_hp": int(getattr(enemy_obj, "max_hp", 1)),
            "hp_pct": int(getattr(enemy_obj, "hp_pct", 0)),
            "status": _status_code(int(getattr(enemy_obj, "status", 0))),
        }

    raw_grid = local_ascii or getattr(state, "local_grid_ascii", "") or ""
    bag_counts = summarize_bag_counts(
        list(getattr(state, "bag_items", []) or []),
        list(getattr(state, "items_pocket", []) or []),
    )

    reachable_warps = targets.get("warps") or [
        {"x": w["x"], "y": w["y"], "to": w["to"]}
        for w in (getattr(state, "warps", []) or [])
    ]
    exits = targets.get("exits") or [
        {"dir": c["dir"], "to": c["to"], "target": c.get("target")}
        for c in (getattr(state, "connections", []) or [])
    ]

    return {
        "ts": time.time(),
        "step": int(step),
        "in_game": bool(getattr(state, "in_game", False)),
        "in_battle": bool(getattr(state, "in_battle", False)),
        "ui_screen": str(getattr(state, "ui_screen", "OVERWORLD") or "OVERWORLD"),
        "battle_type": str(getattr(state, "battle_type", "") or ""),
        "active_battle_slot": int(getattr(state, "active_battle_slot", 1) or 1),
        "naming_screen": str(getattr(state, "naming_screen_type", "NONE") or "NONE"),
        "map_name": str(getattr(state, "map_name", "") or ""),
        "map_group": int(getattr(state, "map_group", 0) or 0),
        "map_num": int(getattr(state, "map_num", 0) or 0),
        "map_size": [int(getattr(state, "map_w", 0) or 0), int(getattr(state, "map_h", 0) or 0)],
        "indoors": bool(getattr(state, "is_indoors", False)),
        "pos": [int(getattr(state, "x", 0) or 0), int(getattr(state, "y", 0) or 0)],
        "facing": str(getattr(state, "facing", "") or ""),
        "field_locked": bool(getattr(state, "field_locked", False)),
        "walkable": dict(getattr(state, "walkable_dirs", {}) or {}),
        "money": int(getattr(state, "money", 0) or 0),
        "badges": list(getattr(state, "badges", []) or []),
        "has_pokedex": bool(getattr(state, "has_pokedex", False)),
        "key_items": list(getattr(state, "key_items", []) or []),
        "bag_counts": bag_counts,
        "party": party_full,
        "party_lines": party_lines,
        "party_summary": build_party_summary(party_full),
        "pc_box_mons": list(getattr(state, "pc_box_mons", []) or [])[:15],
        "map_routes": dict(list((targets.get("map_routes") or {}).items())[:10]),
        "enemy": enemy_dict,
        "dialogue": str(getattr(state, "dialogue", "") or "")[:200],
        "warps": list(reachable_warps),
        "border_exits": list(exits),
        "frontiers": list(targets.get("frontiers") or [])[:6],
        "triggers": list(targets.get("triggers") or getattr(state, "active_triggers", []) or [])[:6],
        "just_exited": targets.get("just_exited"),
        "explored_pct": int(targets.get("explored_pct", 0) or 0),
        "npcs": [
            {"id": n.get("id"), "x": n.get("x"), "y": n.get("y"), "dist": n.get("dist"), "kind": n.get("kind")}
            for n in (getattr(state, "nearby_npcs", []) or [])[:10]
        ],
        "local_map_9x9": crop_ascii_9x9(raw_grid),
    }


def write_snapshot(
    state: Any,
    targets: Optional[Dict[str, Any]] = None,
    step: int = 0,
    local_ascii: str = "",
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write full ground-truth game_snapshot.json atomically and return the dict."""
    snap = build_snapshot_dict(state, targets=targets, step=step, local_ascii=local_ascii)
    out_path = path or config.SNAPSHOT_PATH
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out_path)
    except OSError:
        pass
    return snap


def compact_for_llm(snapshot: Dict[str, Any], mode: Optional[str] = None) -> Dict[str, Any]:
    """Build a single deduplicated compact view of game state for Executor prompts."""
    if mode is None:
        if not snapshot.get("in_game"):
            mode = "TITLE_OR_INTRO"
        elif snapshot.get("in_battle"):
            mode = "BATTLE"
        else:
            mode = "OVERWORLD"

    if mode == "BATTLE":
        enemy = snapshot.get("enemy")
        enemy_line = None
        if enemy:
            enemy_line = (
                f"{enemy.get('species', '?')} L{enemy.get('level', 1)} "
                f"{enemy.get('hp_pct', 0)}% {enemy.get('status', 'OK')}"
            )
        owned = {p.get("species", "").lower() for p in snapshot.get("party", [])}
        balls = sum(v for k, v in (snapshot.get("bag_counts") or {}).items() if "ball" in k.lower())
        want_catch = (
            snapshot.get("battle_type") == "WILD"
            and enemy is not None
            and len(snapshot.get("party", [])) < 6
            and balls > 0
            and str(enemy.get("species", "")).lower() not in owned
        )
        out: Dict[str, Any] = {
            "mode": "BATTLE",
            "ui_screen": snapshot.get("ui_screen", "BATTLE_ACTION"),
            "battle_type": snapshot.get("battle_type"),
            "active_slot": snapshot.get("active_battle_slot", 1),
            "party": snapshot.get("party_lines", []),
            "party_summary": snapshot.get("party_summary", {}),
            "enemy": enemy_line,
            "bag": snapshot.get("bag_counts", {}),
            "want_catch": want_catch,
            "has_poke_balls": balls > 0,
        }
        if snapshot.get("dialogue"):
            out["dialogue"] = snapshot["dialogue"][:140]
        return out

    warps_compact = []
    for w in (snapshot.get("warps") or [])[:8]:
        entry: Dict[str, Any] = {"x": w.get("x"), "y": w.get("y"), "to": w.get("to")}
        if w.get("visits") is not None:
            entry["visits"] = int(w.get("visits", 0))
            if entry["visits"] == 0:
                entry["unvisited"] = True
        if w.get("dest_pos"):
            entry["dest_pos"] = w.get("dest_pos")
        if w.get("dead_end"):
            entry["dead_end"] = True
        if w.get("steps") is not None:
            entry["steps"] = w.get("steps")
        if w.get("just_exited_cooldown"):
            entry["just_exited_cooldown"] = True
        warps_compact.append(entry)

    # Oak's Lab starter ball labels when party is empty
    npcs_compact = []
    is_oak_starter = (
        snapshot.get("in_game")
        and snapshot.get("map_name") == "PalletTown_ProfessorOaksLab"
        and not snapshot.get("party")
    )
    ball_labels = {
        (8, 4): "Bulbasaur_DO_NOT_PICK",
        (9, 4): "Squirtle_PICK_THIS",
        (10, 4): "Charmander_DO_NOT_PICK",
    }
    for n in (snapshot.get("npcs") or [])[:6]:
        item_n: Dict[str, Any] = {"x": n.get("x"), "y": n.get("y"), "kind": n.get("kind")}
        if is_oak_starter and (n.get("x"), n.get("y")) in ball_labels:
            item_n["label"] = ball_labels[(n.get("x"), n.get("y"))]
        npcs_compact.append(item_n)

    out = {
        "mode": mode,
        "ui_screen": snapshot.get("ui_screen", "OVERWORLD"),
        "naming_screen": snapshot.get("naming_screen", "NONE"),
        "map": snapshot.get("map_name") if snapshot.get("in_game") else "Title / Intro",
        "indoors": snapshot.get("indoors", False),
        "pos": snapshot.get("pos", [0, 0]),
        "facing": snapshot.get("facing", ""),
        "field_locked": snapshot.get("field_locked", False),
        "walkable": snapshot.get("walkable", {}),
        "money": snapshot.get("money", 0),
        "badges": snapshot.get("badges", []),
        "pokedex": snapshot.get("has_pokedex", False),
        "key_items": snapshot.get("key_items", []),
        "bag": snapshot.get("bag_counts", {}),
        "party": snapshot.get("party_lines", []),
        "party_summary": snapshot.get("party_summary", {}),
        "explored_pct": snapshot.get("explored_pct", 0),
    }
    if snapshot.get("pc_box_mons"):
        out["pc_box_1"] = [
            f"slot{m['slot']}:{m['species']}~L{m['approx_lv']}"
            for m in snapshot["pc_box_mons"][:12]
        ]
    if snapshot.get("map_routes"):
        # Prioritize routes to Pokemon Centers, Marts, and nearby maps
        routes = snapshot["map_routes"]
        prio = {k: v for k, v in routes.items() if "pokemoncenter" in k.lower() or "_mart" in k.lower()}
        rest = {k: v for k, v in routes.items() if k not in prio}
        merged_r = dict(list(prio.items())[:3] + list(rest.items())[:5])
        if merged_r:
            out["map_routes"] = merged_r
    if snapshot.get("border_exits"):
        out["exits"] = [
            {"dir": e.get("dir"), "to": e.get("to"), "target": e.get("target")}
            for e in snapshot["border_exits"]
        ]
    if warps_compact:
        out["warps"] = warps_compact
    if snapshot.get("frontiers"):
        out["frontiers"] = snapshot["frontiers"][:4]
    if snapshot.get("triggers"):
        out["triggers"] = snapshot["triggers"][:4]
    if npcs_compact:
        out["npcs"] = npcs_compact
    if snapshot.get("just_exited"):
        out["just_exited"] = snapshot["just_exited"]
    if snapshot.get("local_map_9x9"):
        out["local_map_9x9"] = snapshot["local_map_9x9"]
    if snapshot.get("dialogue"):
        out["dialogue"] = snapshot["dialogue"][:160]
    return out
