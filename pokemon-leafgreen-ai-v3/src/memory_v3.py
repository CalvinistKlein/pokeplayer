"""V3 3-Tier Hierarchical Memory & Fair-Play Trainer Rematch Intelligence.

Architecture:
- Tier 1 — Active Tactical Scratchpad (max 5 notes): short-lived local reminders; auto-archived
  when leaving the local region so stale Pallet Town notes never crowd Viridian/Pewter context.
- Tier 2 — Open Quests & Roadblocks (max 8 notes): persistent quest clues and NPC/door obstacles
  linked to locations; deduplicated by Jaccard/substring similarity and auto-resolved on clear.
- Tier 3 — Long-Term World Knowledge Base:
  - known_shops: Mart stock & prices recorded automatically when BUY_MENU opens.
  - seen_wild_by_map: Wild species encountered on each route/cave (powers hunting & team building!).
  - trainers & after_action_reports: Strictly fair-play observed enemy moves/items/abilities/leads.
  - archived_notes: Regional notes archived off active context and retrievable by map name.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

_MOVE_USED_RE = re.compile(r"(?:Foe|Wild)\s+([A-Za-z0-9'\-\.\s]+?)\s+used\s+([A-Za-z0-9'\-\.\s]+?)[!.]", re.IGNORECASE)
_HEAL_ITEM_RE = re.compile(r"used\s+(Full Restore|Hyper Potion|Super Potion|Max Potion|Potion|Full Heal)", re.IGNORECASE)
_ABILITY_RE = re.compile(
    r"(?:Foe|Wild)\s+([A-Za-z0-9'\-\.\s]+?)'s\s+(Intimidate|Levitate|Water Absorb|Volt Absorb|Flash Fire|Static|Flame Body|Poison Point|Sturdy|Wonder Guard|Thick Fat|Pressure|Drizzle|Drought|Sand Stream)",
    re.IGNORECASE,
)
_HELD_ITEM_RE = re.compile(
    r"(?:Foe|Wild)\s+([A-Za-z0-9'\-\.\s]+?)\s+(?:restored|ate|held)\s+(?:a little HP using its\s+)?([A-Za-z0-9'\-\s]+?)[!.]",
    re.IGNORECASE,
)


@dataclass
class BattleIntelEvent:
    kind: str  # NEW_MOVE | NEW_ABILITY | NEW_ITEM | ENEMY_HEAL
    species: str
    detail: str


from .contracts import ObservedEnemyMon, TrainerIntel


@dataclass
class MemoryNote:
    id: str
    tier: str  # scratchpad | quest
    category: str  # discovery | clue | todo | reminder | obstacle | team | quest
    text: str
    location: str = ""
    step: int = 0
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tier": self.tier,
            "category": self.category,
            "text": self.text,
            "location": self.location,
            "step": self.step,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MemoryNote":
        return cls(
            id=str(d.get("id") or "n1"),
            tier=str(d.get("tier") or "quest"),
            category=str(d.get("category") or "discovery"),
            text=str(d.get("text") or "")[:110],
            location=str(d.get("location") or ""),
            step=int(d.get("step") or 0),
            updated_at=float(d.get("updated_at") or time.time()),
        )


class HierarchicalNotebookAdapter:
    """Adapter exposing Tier 1 (scratchpad) + Tier 2 (quests) to :8770 UI & Strategist."""

    MAX_SCRATCHPAD = 5
    MAX_QUESTS = 8
    MAX_NOTES = MAX_SCRATCHPAD + MAX_QUESTS
    MAX_TEXT_LEN = 110
    VALID_CATEGORIES = ("discovery", "clue", "todo", "reminder", "obstacle", "team", "quest")
    QUEST_CATEGORIES = frozenset({"quest", "obstacle", "clue", "team"})

    def __init__(self) -> None:
        self.scratchpad: List[MemoryNote] = []
        self.quests: List[MemoryNote] = []
        self.archived_notes: Deque[Dict[str, Any]] = deque(maxlen=60)
        self._seq: int = 0

    @staticmethod
    def _clean(text: str) -> str:
        return " ".join((text or "").strip().split())[:110]

    @staticmethod
    def _tokens(text: str) -> Set[str]:
        return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}

    @classmethod
    def _is_similar(cls, a: str, b: str) -> bool:
        al, bl = a.lower().strip(), b.lower().strip()
        if not al or not bl:
            return False
        if al == bl or al in bl or bl in al:
            return True
        ta, tb = cls._tokens(al), cls._tokens(bl)
        if not ta or not tb:
            return False
        return len(ta & tb) / max(1, len(ta | tb)) >= 0.72

    def _all_active(self) -> List[MemoryNote]:
        return list(self.quests) + list(self.scratchpad)

    def add_note(self, category: str, text: str, location: str = "", step: int = 0) -> Optional[MemoryNote]:
        clean = self._clean(text)
        if len(clean) < 4:
            return None
        cat = category.strip().lower() if category else "discovery"
        if cat not in self.VALID_CATEGORIES:
            cat = "discovery"
        tier = "quest" if cat in self.QUEST_CATEGORIES else "scratchpad"
        bucket = self.quests if tier == "quest" else self.scratchpad
        cap = self.MAX_QUESTS if tier == "quest" else self.MAX_SCRATCHPAD

        for existing in self._all_active():
            if self._is_similar(existing.text, clean):
                if len(clean) > len(existing.text):
                    existing.text = clean
                existing.step = step or existing.step
                existing.updated_at = time.time()
                return existing

        self._seq += 1
        note = MemoryNote(
            id=f"n{self._seq}",
            tier=tier,
            category=cat,
            text=clean,
            location=location,
            step=step,
        )
        if len(bucket) >= cap:
            evicted = bucket.pop(0)
            self.archived_notes.append(evicted.to_dict())
        bucket.append(note)
        return note

    def update_note(self, note_id: str, text: str, step: int = 0) -> bool:
        clean = self._clean(text)
        if len(clean) < 4:
            return False
        for n in self._all_active():
            if n.id == note_id:
                n.text = clean
                if step:
                    n.step = step
                n.updated_at = time.time()
                return True
        return False

    def remove_note(self, note_id: str) -> bool:
        for bucket in (self.scratchpad, self.quests):
            for i, n in enumerate(bucket):
                if n.id == note_id:
                    self.archived_notes.append(bucket.pop(i).to_dict())
                    return True
        return False

    def archive_stale_scratchpad(self, current_map: str, current_step: int, max_age_steps: int = 45) -> int:
        """Auto-archive scratchpad notes from other maps once stale so active context stays lean."""
        cur_low = (current_map or "").lower()
        cur_prefix = cur_low.split("_", 1)[0]
        archived = 0
        kept: List[MemoryNote] = []
        for n in self.scratchpad:
            n_low = (n.location or "").lower()
            n_prefix = n_low.split("_", 1)[0]
            same_region = (not n_prefix) or (n_prefix == cur_prefix)
            if not same_region and (current_step - n.step) >= max_age_steps:
                self.archived_notes.append(n.to_dict())
                archived += 1
            else:
                kept.append(n)
        self.scratchpad = kept
        return archived

    def apply_ops(self, ops: Optional[Dict[str, Any]], location: str = "", step: int = 0) -> List[str]:
        if not isinstance(ops, dict):
            return []
        changes: List[str] = []
        for rid in (ops.get("remove") or [])[:6]:
            if isinstance(rid, str) and self.remove_note(rid.strip()):
                changes.append(f"-{rid.strip()}")
        for upd in (ops.get("update") or [])[:4]:
            if isinstance(upd, dict) and upd.get("id") and upd.get("text"):
                if self.update_note(str(upd["id"]).strip(), str(upd["text"]), step=step):
                    changes.append(f"~{str(upd['id']).strip()}")
        for add in (ops.get("add") or [])[:4]:
            if isinstance(add, dict) and add.get("text"):
                n = self.add_note(str(add.get("category") or "discovery"), str(add["text"]), location=location, step=step)
                if n is not None:
                    changes.append(f"+{n.id}:{n.text[:40]}")
        return changes

    def to_list(self) -> List[Dict[str, Any]]:
        return [n.to_dict() for n in self._all_active()]

    def to_prompt_dict(self, current_map: str = "") -> Dict[str, Any]:
        cur_low = (current_map or "").lower()
        recalled = [
            {"category": a.get("category"), "text": a.get("text"), "loc": a.get("location")}
            for a in self.archived_notes
            if cur_low and str(a.get("location", "")).lower() == cur_low
        ][-3:]
        return {
            "scratchpad": [{"id": n.id, "cat": n.category, "loc": n.location, "text": n.text} for n in self.scratchpad],
            "open_quests_and_blockers": [{"id": n.id, "cat": n.category, "loc": n.location, "text": n.text} for n in self.quests],
            "recalled_here": recalled,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self._seq,
            "scratchpad": [n.to_dict() for n in self.scratchpad],
            "quests": [n.to_dict() for n in self.quests],
            "archived_notes": list(self.archived_notes),
        }

    def load_dict(self, d: Dict[str, Any]) -> None:
        self._seq = int(d.get("seq", 0))
        self.scratchpad = [MemoryNote.from_dict(x) for x in d.get("scratchpad", [])[: self.MAX_SCRATCHPAD]]
        self.quests = [MemoryNote.from_dict(x) for x in d.get("quests", [])[: self.MAX_QUESTS]]
        self.archived_notes = deque(list(d.get("archived_notes", []))[-60:], maxlen=60)


class MemoryV3:
    """Persistent V3 3-tier memory + world knowledge base + fair-play trainer rematch memory."""

    def __init__(self, save_path: Optional[Path] = None) -> None:
        self.save_path = save_path
        self.notebook = HierarchicalNotebookAdapter()
        self.trainers: Dict[str, TrainerIntel] = {}
        self.after_action_reports: List[Dict[str, Any]] = []
        self.recent_events: List[str] = []
        self.recent_dialogues: List[Dict[str, Any]] = []
        self.failures: List[Dict[str, Any]] = []
        self.known_shops: Dict[str, List[str]] = {}
        self.seen_wild_by_map: Dict[str, List[str]] = {}
        if save_path is not None and save_path.exists():
            self.load(save_path)

    @staticmethod
    def trainer_key_for(map_name: str, lead_species: str, lead_level: int, total_balls: int) -> str:
        return f"{map_name.strip().lower()}|{lead_species.strip().lower()}|L{lead_level}|B{total_balls}"

    def start_trainer_encounter(self, map_name: str, lead_species: str, lead_level: int, total_balls: int) -> TrainerIntel:
        key = self.trainer_key_for(map_name, lead_species, lead_level, total_balls)
        intel = self.trainers.get(key)
        if intel is None:
            intel = TrainerIntel(trainer_key=key, map_name=map_name, total_balls_seen=max(1, total_balls))
            self.trainers[key] = intel
        intel.total_balls_seen = max(intel.total_balls_seen, total_balls)
        intel.get_or_add_mon(lead_species, lead_level)
        intel.attempts += 1
        intel.last_seen_ts = time.time()
        return intel

    def record_wild_sighting(self, map_name: str, species: str) -> bool:
        if not map_name or not species:
            return False
        lst = self.seen_wild_by_map.setdefault(map_name, [])
        if species not in lst:
            lst.append(species)
            return True
        return False

    def record_shop_stock(self, map_name: str, items: List[Tuple[int, str]]) -> None:
        if not map_name or not items:
            return
        self.known_shops[map_name] = [nm for _, nm in items[:16]]

    def ingest_battle_observation(
        self,
        trainer_intel: Optional[TrainerIntel],
        active_enemy_species: str,
        active_enemy_level: int,
        battle_text: str,
    ) -> List[BattleIntelEvent]:
        events: List[BattleIntelEvent] = []
        if not battle_text:
            return events
        mon = trainer_intel.get_or_add_mon(active_enemy_species, active_enemy_level) if trainer_intel else None

        m_move = _MOVE_USED_RE.search(battle_text)
        if m_move:
            move_name = m_move.group(2).strip()
            if mon is not None and move_name and move_name not in mon.moves_observed:
                mon.moves_observed.append(move_name)
                events.append(BattleIntelEvent("NEW_MOVE", active_enemy_species, move_name))

        m_heal = _HEAL_ITEM_RE.search(battle_text)
        if m_heal and trainer_intel is not None:
            item_name = m_heal.group(1).strip()
            if item_name not in trainer_intel.trainer_items_used:
                trainer_intel.trainer_items_used.append(item_name)
            events.append(BattleIntelEvent("ENEMY_HEAL", active_enemy_species, item_name))

        m_ab = _ABILITY_RE.search(battle_text)
        if m_ab and mon is not None:
            ab = m_ab.group(2).strip()
            if mon.ability_observed != ab:
                mon.ability_observed = ab
                events.append(BattleIntelEvent("NEW_ABILITY", active_enemy_species, ab))

        m_item = _HELD_ITEM_RE.search(battle_text)
        if m_item and mon is not None:
            it = m_item.group(2).strip()
            if it and mon.held_item_observed != it:
                mon.held_item_observed = it
                events.append(BattleIntelEvent("NEW_ITEM", active_enemy_species, it))

        return events

    def finish_trainer_encounter(self, trainer_intel: TrainerIntel, won: bool, summary: str = "") -> None:
        trainer_intel.last_outcome = "WIN" if won else "LOSS"
        if won:
            trainer_intel.wins += 1
        else:
            trainer_intel.losses += 1
            trainer_intel.last_loss_summary = summary[:240]
            self.after_action_reports.append({
                "ts": time.time(),
                "trainer_key": trainer_intel.trainer_key,
                "map_name": trainer_intel.map_name,
                "observed_party": [m.to_dict() for m in trainer_intel.observed_party],
                "trainer_items_used": list(trainer_intel.trainer_items_used),
                "summary": summary[:240],
            })
            self.after_action_reports = self.after_action_reports[-16:]

    def record_event(self, text: str) -> None:
        self.recent_events.append(text[:160])
        self.recent_events = self.recent_events[-25:]

    def record_dialogue(self, map_name: str, text: str, pos: Optional[Tuple[int, int]] = None) -> bool:
        clean = " ".join((text or "").strip().split())
        if len(clean) < 4:
            return False
        for prev in self.recent_dialogues[-6:]:
            if prev.get("text") == clean[:180]:
                return False
        entry: Dict[str, Any] = {"map": map_name, "text": clean[:180]}
        if pos is not None:
            entry["pos"] = [int(pos[0]), int(pos[1])]
        self.recent_dialogues.append(entry)
        self.recent_dialogues = self.recent_dialogues[-16:]
        return True

    def record_failure(self, step: int, map_name: str, tool: str, reason: str) -> None:
        self.failures.append({"step": step, "map": map_name, "tool": tool, "reason": reason[:160]})
        self.failures = self.failures[-20:]

    def active_failures(self, current_step: int, max_age_steps: int = 12, limit: int = 5) -> List[Dict[str, Any]]:
        return [f for f in self.failures if (current_step - int(f.get("step", 0))) <= max_age_steps][-limit:]

    def recent_losses(self, limit: int = 3) -> List[Dict[str, Any]]:
        return list(self.after_action_reports[-limit:])

    def undefeated_trainers_in_map(self, map_name: str) -> List[Dict[str, Any]]:
        mlow = (map_name or "").strip().lower()
        if not mlow:
            return []
        return [
            t.to_dict()
            for t in self.trainers.values()
            if t.map_name.strip().lower() == mlow and t.wins == 0 and t.losses > 0
        ]

    def save(self, path: Optional[Path] = None) -> None:
        out = path or self.save_path
        if out is None:
            return
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 3,
            "notebook": self.notebook.to_dict(),
            "trainers": {k: v.to_dict() for k, v in self.trainers.items()},
            "after_action_reports": self.after_action_reports,
            "recent_events": self.recent_events,
            "recent_dialogues": self.recent_dialogues,
            "failures": self.failures,
            "known_shops": self.known_shops,
            "seen_wild_by_map": self.seen_wild_by_map,
        }
        tmp = out.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out)

    def load(self, path: Path) -> None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data.get("notebook"), dict):
            self.notebook.load_dict(data["notebook"])
        self.trainers = {k: TrainerIntel.from_dict(v) for k, v in data.get("trainers", {}).items()}
        self.after_action_reports = list(data.get("after_action_reports", []))[-16:]
        self.recent_events = list(data.get("recent_events", []))[-25:]
        self.recent_dialogues = list(data.get("recent_dialogues", []))[-16:]
        self.failures = list(data.get("failures", []))[-20:]
        self.known_shops = {str(k): list(v) for k, v in data.get("known_shops", {}).items()}
        self.seen_wild_by_map = {str(k): list(v) for k, v in data.get("seen_wild_by_map", {}).items()}
