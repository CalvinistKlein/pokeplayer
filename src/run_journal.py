"""Deterministic code-written Run Journal for persistent progress, failure memory, and objective commitment."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config

MAX_DONE = 20
FOLD_BATCH = 10
HISTORY_MAX_CHARS = 400
MAX_FAILED = 6
FAIL_TTL_STEPS = 45
MAX_NOTES = 5
NOTE_MAX_CHARS = 120


def _norm_fail_key(what: str) -> str:
    s = re.sub(r"\s+x\d+$", "", what.strip())
    return s[:90].lower()


@dataclass
class RunJournal:
    objective: str = ""
    objective_set_step: int = 0
    objective_attempts: int = 0
    milestone_id: str = "00_pallet_to_parcel"
    done: List[str] = field(default_factory=list)
    history_summary: str = ""
    failed: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    seen_maps: List[str] = field(default_factory=list)
    action_weights: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    # Internal dedup snapshot so repeated calls on unchanged state never emit duplicates
    _last_sig: Optional[Dict[str, Any]] = field(default=None, repr=False)
    _recent_party_history: List[List[Any]] = field(default_factory=list, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "objective": self.objective,
            "objective_set_step": self.objective_set_step,
            "objective_attempts": self.objective_attempts,
            "milestone_id": self.milestone_id,
            "done": list(self.done),
            "history_summary": self.history_summary,
            "failed": list(self.failed),
            "notes": list(self.notes),
            "seen_maps": list(self.seen_maps),
            "action_weights": dict(self.action_weights),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RunJournal":
        return cls(
            objective=str(d.get("objective", "") or ""),
            objective_set_step=int(d.get("objective_set_step", 0) or 0),
            objective_attempts=int(d.get("objective_attempts", 0) or 0),
            milestone_id=str(d.get("milestone_id", "00_pallet_to_parcel") or "00_pallet_to_parcel"),
            done=[str(x) for x in (d.get("done") or [])][-MAX_DONE:],
            history_summary=str(d.get("history_summary", "") or "")[:HISTORY_MAX_CHARS],
            failed=[dict(x) for x in (d.get("failed") or []) if isinstance(x, dict)][-MAX_FAILED:],
            notes=[str(x)[:NOTE_MAX_CHARS] for x in (d.get("notes") or [])][-MAX_NOTES:],
            seen_maps=[str(x) for x in (d.get("seen_maps") or [])],
            action_weights={
                str(k): dict(v) for k, v in (d.get("action_weights") or {}).items()
                if isinstance(v, dict)
            },
        )

    @classmethod
    def load(cls, path: Optional[Path] = None, seed_state: Any = None, seed_plan: Any = None, step: int = 0) -> "RunJournal":
        target = path or config.JOURNAL_PATH
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    j = cls.from_dict(raw)
                    if seed_state is not None and not j.seen_maps and getattr(seed_state, "in_game", False):
                        j.seed_from_state(seed_state, seed_plan=seed_plan, step=step)
                    return j
            except (OSError, json.JSONDecodeError):
                pass
        j = cls()
        if seed_state is not None and getattr(seed_state, "in_game", False):
            j.seed_from_state(seed_state, seed_plan=seed_plan, step=step)
        return j

    def save(self, path: Optional[Path] = None) -> None:
        target = path or config.JOURNAL_PATH
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            pass

    def seed_from_state(self, state: Any, seed_plan: Any = None, step: int = 0) -> None:
        """Seed initial journal from live RAM state so an already-in-progress run starts accurately."""
        if not getattr(state, "in_game", False):
            return
        if seed_plan is not None:
            mid = str(getattr(seed_plan, "milestone_id", "") or "")
            obj = str(getattr(seed_plan, "objective", "") or "").strip()
            if mid:
                self.milestone_id = mid
            if obj and obj != "Build fresh plan from live RAM state." and not self.objective:
                self.objective = obj
                self.objective_set_step = int(step)
                self.objective_attempts = 1

        if getattr(state, "party", None) and not any("starter" in d.lower() or "party:" in d.lower() for d in self.done):
            p_str = ", ".join(f"{p.species} Lv.{p.level}" for p in state.party)
            self._append_done(f"Seeded party: {p_str}")
        if getattr(state, "has_pokedex", False) and not any("pokedex" in d.lower() for d in self.done):
            self._append_done("Obtained Pokedex")
        for b in getattr(state, "badges", []) or []:
            if not any(b.lower() in d.lower() for d in self.done):
                self._append_done(f"Earned badge: {b}")
        for k in getattr(state, "key_items", []) or []:
            if not any(k.lower() in d.lower() for d in self.done):
                self._append_done(f"Key item: {k}")
        mname = str(getattr(state, "map_name", "") or "")
        if mname and mname not in self.seen_maps:
            self.seen_maps.append(mname)
            self._append_done(f"Reached {mname} (step {step})")
        self._last_sig = self._state_sig(state)

    @staticmethod
    def _state_sig(state: Any) -> Dict[str, Any]:
        party = getattr(state, "party", []) or []
        return {
            "in_game": bool(getattr(state, "in_game", False)),
            "in_battle": bool(getattr(state, "in_battle", False)),
            "map_name": str(getattr(state, "map_name", "") or ""),
            "badges": list(getattr(state, "badges", []) or []),
            "key_items": list(getattr(state, "key_items", []) or []),
            "has_pokedex": bool(getattr(state, "has_pokedex", False)),
            "money": int(getattr(state, "money", 0) or 0),
            "party": [
                (
                    int(getattr(p, "species_id", 0)),
                    str(getattr(p, "species", "")),
                    str(getattr(p, "nickname", "")),
                    int(getattr(p, "level", 1)),
                    int(getattr(p, "hp", 0)),
                    int(getattr(p, "max_hp", 1)),
                )
                for p in party
            ],
        }

    def _append_done(self, line: str) -> None:
        clean = line.strip()
        if not clean:
            return
        if self.done and self.done[-1] == clean:
            return
        self.done.append(clean)
        if len(self.done) > MAX_DONE:
            self._compact_oldest()

    def _compact_oldest(self) -> None:
        """Fold oldest FOLD_BATCH done entries into history_summary (<= 400 chars) deterministically."""
        while len(self.done) > MAX_DONE:
            batch = self.done[:FOLD_BATCH]
            self.done = self.done[FOLD_BATCH:]
            maps: List[str] = []
            highlights: List[str] = []
            for item in batch:
                m_reach = re.match(r"^Reached\s+([A-Za-z0-9_]+)", item)
                if m_reach:
                    mn = m_reach.group(1)
                    if mn not in maps:
                        maps.append(mn)
                elif any(k in item.lower() for k in ("badge", "pokedex", "caught", "obtained", "completed objective")):
                    short = re.sub(r"\s*\(step \d+\)$", "", item)
                    if short not in highlights:
                        highlights.append(short)
            parts: List[str] = []
            if self.history_summary:
                parts.append(self.history_summary.rstrip(". "))
            if highlights:
                parts.append("; ".join(highlights))
            if maps:
                parts.append("Visited: " + "->".join(maps))
            merged = " | ".join(p for p in parts if p)
            if len(merged) > HISTORY_MAX_CHARS:
                merged = "..." + merged[-(HISTORY_MAX_CHARS - 3):]
            self.history_summary = merged

    def prune_expired_failures(self, step: int) -> None:
        self.failed = [
            f for f in self.failed
            if (int(step) - int(f.get("step", 0))) <= FAIL_TTL_STEPS
        ]

    @staticmethod
    def _norm_place(name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", str(name or "").lower())

    def _objective_satisfied(self, prev_state: Any, state: Any) -> bool:
        obj = str(self.objective or "").strip()
        if not obj:
            return False
        obj_low = obj.lower()
        prev_badges = list(getattr(prev_state, "badges", []) or []) if prev_state is not None else []
        cur_badges = list(getattr(state, "badges", []) or [])
        if len(cur_badges) > len(prev_badges):
            if any(k in obj_low for k in ("badge", "gym", "brock", "misty", "surge", "erika", "koga", "sabrina", "blaine", "giovanni", "defeat")):
                return True
        cur_map = str(getattr(state, "map_name", "") or "")
        prev_map = str(getattr(prev_state, "map_name", "") or "") if prev_state is not None else ""
        if cur_map and cur_map != prev_map:
            norm_cur = self._norm_place(cur_map)
            # Match destination phrases like 'onto Route 3', 'to Route 4', 'enter MtMoon_1F', 'reach Cerulean City'
            for m in re.finditer(r"(?:onto|into|to|enter|reach|traverse)\s+([A-Za-z0-9_]+(?:\s+[A-Za-z0-9_]+)?)", obj_low):
                dest_norm = self._norm_place(m.group(1))
                if dest_norm and (dest_norm == norm_cur or (len(dest_norm) >= 5 and dest_norm in norm_cur)):
                    return True
        return False

    def record_transition(self, prev_state: Any, state: Any, step: int) -> List[str]:
        """Record deterministic RAM transitions between prev_state and state. Returns new event tags."""
        self.prune_expired_failures(step)
        if not getattr(state, "in_game", False):
            return []

        if self._objective_satisfied(prev_state, state):
            self._append_done(f"Completed objective: {self.objective[:90]} (step {step})")
            self.objective = ""
            self.objective_attempts = 0

        cur_sig = self._state_sig(state)
        prev_sig = self._state_sig(prev_state) if prev_state is not None else self._last_sig
        if prev_sig is None:
            self.seed_from_state(state, step=step)
            return ["seeded"]
        if cur_sig == prev_sig:
            return []

        tags: List[str] = []
        mname = cur_sig["map_name"]
        prev_map = prev_sig["map_name"]

        # 1. Whiteout detection (left battle directly into a PokemonCenter with money drop or from fainted state)
        prev_all_fainted = bool(prev_sig["party"]) and all(p[4] <= 0 for p in prev_sig["party"])
        if (
            "PokemonCenter" in mname
            and mname != prev_map
            and (
                (prev_sig["in_battle"] and not cur_sig["in_battle"])
                or prev_all_fainted
                or (cur_sig["money"] < prev_sig["money"] and not prev_sig["in_battle"])
            )
        ):
            self._append_done(f"Whited out to {mname} (step {step})")
            tags.append("whiteout")

        # 2. First visit to map & Gym entry/exit
        if mname and mname != prev_map:
            if mname not in self.seen_maps:
                self.seen_maps.append(mname)
                self._append_done(f"Reached {mname} (step {step})")
                tags.append("new_map")
            if "Gym" in mname and "Gym" not in prev_map:
                self._append_done(f"Entered {mname} (step {step})")
                tags.append("gym_entered")
            elif "Gym" in prev_map and "Gym" not in mname and "whiteout" not in tags:
                self._append_done(f"Left {prev_map} -> {mname} (step {step})")
                tags.append("gym_left")

        # 3. Badges
        prev_badges = set(prev_sig["badges"])
        for b in cur_sig["badges"]:
            if b not in prev_badges:
                self._append_done(f"Earned badge: {b} (step {step})")
                tags.append("badge")

        # 4. Pokedex
        if cur_sig["has_pokedex"] and not prev_sig["has_pokedex"]:
            self._append_done(f"Obtained Pokedex (step {step})")
            tags.append("pokedex")

        # 5. Key items
        prev_keys = set(prev_sig["key_items"])
        for k in cur_sig["key_items"]:
            if k not in prev_keys:
                self._append_done(f"Obtained key item: {k} (step {step})")
                tags.append("key_item")

        # 6. Party catch / obtain & level ups (debounced against menu-fade RAM flickers!)
        prev_party = prev_sig["party"]
        cur_party = cur_sig["party"]
        ui_scr = str(getattr(state, "ui_screen", "OVERWORLD") or "OVERWORLD")
        in_menu_fade = ui_scr in ("START_MENU", "PARTY_MENU", "BAG_MENU", "BUY_MENU", "OTHER_MENU")
        if prev_party:
            if not self._recent_party_history or self._recent_party_history[-1] != prev_party:
                self._recent_party_history.append(list(prev_party))
                if len(self._recent_party_history) > 10:
                    self._recent_party_history = self._recent_party_history[-10:]
        if (
            len(cur_party) > len(prev_party)
            and not in_menu_fade
            and not (len(prev_party) == 0 and len(cur_party) > 1)
        ):
            hist_max: Counter = Counter()
            for hp_list in self._recent_party_history:
                hc = Counter((p[0], p[2]) for p in hp_list)
                for k, v in hc.items():
                    if v > hist_max[k]:
                        hist_max[k] = v
            cur_counts = Counter((p[0], p[2]) for p in cur_party)
            seen_added: Counter = Counter()
            for new_p in cur_party[len(prev_party):]:
                pkey = (new_p[0], new_p[2])
                seen_added[pkey] += 1
                # Skip if this exact species/nickname count already existed in recent party reads (menu flicker)
                if hist_max[pkey] >= cur_counts[pkey] - seen_added[pkey] + 1 and len(prev_party) > 0:
                    continue
                verb = "Obtained starter" if len(prev_party) == 0 else "Caught"
                self._append_done(f"{verb} {new_p[1]} Lv.{new_p[3]} (step {step})")
                tags.append("catch")
        if cur_party:
            if not self._recent_party_history or self._recent_party_history[-1] != cur_party:
                self._recent_party_history.append(list(cur_party))
                if len(self._recent_party_history) > 10:
                    self._recent_party_history = self._recent_party_history[-10:]

        for idx in range(min(len(prev_party), len(cur_party))):
            pp_old = prev_party[idx]
            pp_new = cur_party[idx]
            if pp_new[0] == pp_old[0] and pp_new[3] > pp_old[3]:
                label = pp_new[2] or pp_new[1]
                self._append_done(f"Leveled {label} to Lv.{pp_new[3]} (step {step})")
                tags.append("level_up")
            elif pp_new[0] != pp_old[0] and pp_new[3] >= pp_old[3] and len(cur_party) == len(prev_party):
                # Evolution in same slot (same party length, species changed, not simple battle swap check)
                old_ids = sorted(x[0] for x in prev_party)
                new_ids = sorted(x[0] for x in cur_party)
                if old_ids != new_ids:
                    self._append_done(f"{pp_old[1]} evolved into {pp_new[1]} Lv.{pp_new[3]} (step {step})")
                    tags.append("evolution")

        # 7. Healed at Pokemon Center
        if (
            "PokemonCenter" in mname
            and cur_party
            and prev_party
            and "whiteout" not in tags
            and all(p[4] == p[5] for p in cur_party)
            and sum(p[4] for p in cur_party) > sum(p[4] for p in prev_party)
        ):
            self._append_done(f"Healed party at {mname} (step {step})")
            tags.append("healed")

        self._last_sig = cur_sig
        return tags

    def _weight_key(self, action_sig: str, map_name: str = "") -> str:
        norm = _norm_fail_key(action_sig)
        return f"{str(map_name or '').strip()}|{norm}"

    def add_weight(self, action_sig: str, map_name: str, delta: float, step: int) -> float:
        """Increment SPF recurrence weight for a repeating prompt/action on map_name."""
        wk = self._weight_key(action_sig, map_name)
        if not wk.endswith("|"):
            cur = self.action_weights.get(wk) or {"w": 0.0, "hits": 0, "step": int(step), "map": str(map_name or ""), "action": str(action_sig)[:90]}
            cur["w"] = round(min(200.0, float(cur.get("w", 0.0)) + max(0.0, float(delta))), 2)
            cur["hits"] = int(cur.get("hits", 0)) + 1
            cur["step"] = int(step)
            self.action_weights[wk] = cur
            if len(self.action_weights) > 40:
                oldest = sorted(self.action_weights.items(), key=lambda kv: (kv[1].get("step", 0), kv[1].get("w", 0.0)))
                for k_drop, _ in oldest[: len(self.action_weights) - 40]:
                    self.action_weights.pop(k_drop, None)
            return float(cur["w"])
        return 0.0

    def decay_weights(self, step: int, factor: float = 0.92, ttl_steps: int = 180) -> None:
        """Decay accumulated prompt/action weights over time and prune expired entries."""
        drop: List[str] = []
        for wk, info in self.action_weights.items():
            age = int(step) - int(info.get("step", 0))
            if age > ttl_steps:
                drop.append(wk)
                continue
            nw = round(float(info.get("w", 0.0)) * factor, 2)
            if nw < 1.0:
                drop.append(wk)
            else:
                info["w"] = nw
        for wk in drop:
            self.action_weights.pop(wk, None)

    def get_weight(self, action_sig: str, map_name: str = "") -> float:
        """Return accumulated SPF recurrence weight for matching action/exit/warp on map_name."""
        m = str(map_name or "").strip().lower()
        sig = _norm_fail_key(action_sig)
        if not sig:
            return 0.0
        exact = self.action_weights.get(self._weight_key(action_sig, map_name))
        best = float(exact.get("w", 0.0)) if exact else 0.0
        for info in self.action_weights.values():
            im = str(info.get("map", "")).strip().lower()
            if m and im and im != m:
                continue
            ia = _norm_fail_key(str(info.get("action", "")))
            if sig in ia or ia in sig:
                best = max(best, float(info.get("w", 0.0)))
        return best

    def top_heavy_paths(self, map_name: str = "", limit: int = 5) -> List[Dict[str, Any]]:
        """Return highest-weight recurring paths/actions for prompt injection."""
        m = str(map_name or "").strip().lower()
        items = [
            info for info in self.action_weights.values()
            if float(info.get("w", 0.0)) >= 5.0 and (not m or not info.get("map") or str(info.get("map")).lower() == m)
        ]
        items.sort(key=lambda x: float(x.get("w", 0.0)), reverse=True)
        return [
            {"action": it.get("action"), "w": round(float(it.get("w", 0.0)), 1), "hits": int(it.get("hits", 1))}
            for it in items[:limit]
        ]

    def map_edge_penalties(self) -> Dict[tuple, float]:
        """Build (map_name, action_hint) -> weight map for WorldMemory Dijkstra SPF."""
        out: Dict[tuple, float] = {}
        for info in self.action_weights.values():
            m = str(info.get("map", "")).strip()
            a = str(info.get("action", "")).strip()
            w = float(info.get("w", 0.0))
            if m and a and w >= 1.0:
                out[(m, a)] = max(out.get((m, a), 0.0), w)
        return out

    def record_failure(self, what: str, map_name: str, step: int) -> None:
        """Record or merge a failed/rejected/looping action with step TTL and SPF weight."""
        self.prune_expired_failures(step)
        clean = re.sub(r"\s+", " ", str(what or "").strip())[:110]
        if not clean:
            return
        self.add_weight(clean, map_name, delta=15.0, step=step)
        key = _norm_fail_key(clean)
        mname = str(map_name or "")
        for entry in self.failed:
            if _norm_fail_key(str(entry.get("what", ""))) == key and str(entry.get("map", "")) == mname:
                cnt = int(entry.get("count", 1)) + 1
                base = re.sub(r"\s+x\d+$", "", str(entry.get("what", clean)))
                entry["what"] = f"{base} x{cnt}"
                entry["count"] = cnt
                entry["step"] = int(step)
                return
        self.failed.append({
            "what": clean,
            "map": mname,
            "step": int(step),
            "count": 1,
        })
        if len(self.failed) > MAX_FAILED:
            self.failed = self.failed[-MAX_FAILED:]

    def apply_planner_result(
        self,
        status: str,
        proposed_objective: str,
        milestone_id: str,
        note: str,
        step: int,
        allow_override: bool = False,
    ) -> str:
        """Enforce objective commitment unless status is done/blocked or a hard event allows override."""
        st = str(status or "continue").strip().lower()
        prop = str(proposed_objective or "").strip()
        if milestone_id:
            mid_changed = milestone_id != self.milestone_id
            self.milestone_id = milestone_id
        else:
            mid_changed = False

        if st == "done":
            if self.objective:
                self._append_done(f"Completed objective: {self.objective[:90]} (step {step})")
            if prop:
                self.objective = prop
                self.objective_set_step = int(step)
                self.objective_attempts = 1
        elif st == "blocked":
            if self.objective:
                self.record_failure(f"Blocked objective: {self.objective[:80]}", "", step)
            if prop:
                self.objective = prop
                self.objective_set_step = int(step)
                self.objective_attempts = 1
        else:
            # status == 'continue' (or unrecognized): keep current objective committed unless empty, override, or stale (3+ attempts)
            if not self.objective or allow_override or mid_changed or self.objective_attempts >= 3:
                if prop and prop != self.objective:
                    self.objective = prop
                    self.objective_set_step = int(step)
                    self.objective_attempts = 1
                else:
                    self.objective_attempts += 1
            else:
                self.objective_attempts += 1

        clean_note = re.sub(r"\s+", " ", str(note or "").strip())[:NOTE_MAX_CHARS]
        if clean_note and (not self.notes or self.notes[-1] != clean_note):
            self.notes.append(clean_note)
            if len(self.notes) > MAX_NOTES:
                self.notes = self.notes[-MAX_NOTES:]

        return self.objective

    def set_objective(self, objective: str, step: int = 0) -> None:
        clean = str(objective or "").strip()
        if clean:
            self.objective = clean
            self.objective_set_step = int(step)
            self.objective_attempts = 1

    def clear_failed(self) -> None:
        self.failed = []

    def clear_map_failures(self, map_name: str) -> None:
        """Clear stale failure records for a map once progress occurs there."""
        m = str(map_name or "").strip().lower()
        if not m:
            return
        self.failed = [f for f in self.failed if str(f.get("map", "")).strip().lower() != m]
