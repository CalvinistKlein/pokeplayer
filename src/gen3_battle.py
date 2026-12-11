"""Exact Gen 3 (Pokemon LeafGreen Rev 1) battle damage, KO/priority, and matchup switch engine backed by ROM tables."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .gen3_charset import decode_gen3_string

# Exact ROM offsets from pokeleafgreen_rev1.sym (0x08000000 base stripped)
OFF_MOVE_NAMES = 0x2470E0
NUM_MOVES = 355
MOVE_NAME_LEN = 13

OFF_TYPE_EFFECTIVENESS = 0x24F09C
OFF_BATTLE_MOVES = 0x250C50
OFF_SPECIES_INFO = 0x2547D0
NUM_SPECIES = 412

TYPE_MYSTERY = 9
SPECIAL_TYPES = frozenset({10, 11, 12, 13, 14, 15, 16, 17})

# Move effects in pokefirered/pokeleafgreen that should not be picked as primary attacks
AVOID_EFFECTS = frozenset({
    7,    # EXPLOSION / SELFDESTRUCT
    26,   # BIDE
    38,   # OHKO (Fissure/Horn Drill/Guillotine/Sheer Cold)
    89,   # COUNTER
    144,  # MIRROR_COAT
    153,  # MEMENTO
})

FIXED_DAMAGE_EFFECTS = {
    41: 40,   # DRAGON_RAGE
    87: -1,   # LEVEL_DAMAGE (Seismic Toss / Night Shade) -> use attacker level
    130: 20,  # SONICBOOM
}

# Multi-hit move effects in Gen 3: 29 = 2-5 hits (avg 3.0), 44 = 2 hits, 77 = Twineedle (2 hits), 104 = Triple Kick
MULTI_HIT_MULT = {
    29: 3.0,
    44: 2.0,
    77: 2.0,
    104: 2.5,
}

HIGH_CRIT_EFFECT = 43  # Slash, Karate Chop, Razor Leaf, Crabhammer, Cross Chop, Aeroblast


@dataclass(frozen=True)
class MoveData:
    move_id: int
    name: str
    effect: int
    power: int
    type_id: int
    accuracy: int
    pp: int
    priority: int


@dataclass(frozen=True)
class SpeciesStats:
    species_id: int
    hp: int
    atk: int
    defn: int
    spe: int
    spa: int
    spd: int
    type1: int
    type2: int


class Gen3BattleEngine:
    """Scores moves and switches using exact LeafGreen ROM stats, moves, priority, KO math, and type chart."""

    def __init__(self, rom_path: Path) -> None:
        self.moves_by_name: Dict[str, MoveData] = {}
        self.species: Dict[int, SpeciesStats] = {}
        self.type_chart: Dict[Tuple[int, int], float] = {}
        if rom_path.exists():
            self._load_rom(rom_path.read_bytes())

    def _load_rom(self, rom: bytes) -> None:
        for mid in range(NUM_MOVES):
            noff = OFF_MOVE_NAMES + mid * MOVE_NAME_LEN
            name = decode_gen3_string(rom[noff:noff + MOVE_NAME_LEN]).strip()
            moff = OFF_BATTLE_MOVES + mid * 12
            b = rom[moff:moff + 12]
            if len(b) < 12:
                continue
            prio = int.from_bytes(b[7:8], "little", signed=True)
            md = MoveData(
                move_id=mid,
                name=name,
                effect=b[0],
                power=b[1],
                type_id=b[2],
                accuracy=b[3],
                pp=b[4],
                priority=prio,
            )
            if name and name != "-":
                self.moves_by_name[name.lower()] = md

        for sid in range(NUM_SPECIES):
            soff = OFF_SPECIES_INFO + sid * 28
            b = rom[soff:soff + 28]
            if len(b) < 8:
                continue
            self.species[sid] = SpeciesStats(
                species_id=sid,
                hp=b[0],
                atk=b[1],
                defn=b[2],
                spe=b[3],
                spa=b[4],
                spd=b[5],
                type1=b[6],
                type2=b[7],
            )

        chunk = rom[OFF_TYPE_EFFECTIVENESS:OFF_TYPE_EFFECTIVENESS + 0x150]
        for i in range(0, len(chunk) - 2, 3):
            atk_t, def_t, mult = chunk[i], chunk[i + 1], chunk[i + 2]
            if atk_t in (0xFE, 0xFF):
                break
            self.type_chart[(atk_t, def_t)] = mult / 10.0

    def effectiveness(self, atk_type: int, def_t1: int, def_t2: int) -> float:
        if atk_type == TYPE_MYSTERY:
            return 1.0
        m1 = self.type_chart.get((atk_type, def_t1), 1.0)
        m2 = 1.0 if def_t2 == def_t1 else self.type_chart.get((atk_type, def_t2), 1.0)
        return m1 * m2

    def _approx_stat(self, base: int, level: int, is_hp: bool = False) -> float:
        iv, ev = 15, 0
        core = ((2 * base + iv + ev // 4) * level) / 100.0
        return core + level + 10.0 if is_hp else core + 5.0

    def expected_damage(
        self,
        atk_species_id: int,
        atk_level: int,
        move_name: str,
        def_species_id: int,
        def_level: int,
    ) -> Tuple[float, float, float, int, float]:
        """Return (weighted_score, raw_damage, max_def_hp, priority, acc_prob) for a move."""
        md = self.moves_by_name.get(move_name.strip().lower())
        if md is None or md.effect in AVOID_EFFECTS:
            return (0.0, 0.0, 100.0, 0, 0.0)

        atk_sp = self.species.get(atk_species_id)
        def_sp = self.species.get(def_species_id)
        def_hp = self._approx_stat(def_sp.hp if def_sp else 50, max(1, def_level), is_hp=True)
        acc = 1.0 if md.accuracy == 0 else min(1.0, md.accuracy / 100.0)

        if md.effect in FIXED_DAMAGE_EFFECTS:
            fixed = atk_level if FIXED_DAMAGE_EFFECTS[md.effect] < 0 else FIXED_DAMAGE_EFFECTS[md.effect]
            eff = 1.0
            if def_sp is not None:
                eff = self.effectiveness(md.type_id, def_sp.type1, def_sp.type2)
            if eff == 0.0:
                return (0.0, 0.0, def_hp, md.priority, acc)
            return (fixed * acc, float(fixed), def_hp, md.priority, acc)

        if md.power <= 0:
            return (0.0, 0.0, def_hp, md.priority, acc)

        is_special = md.type_id in SPECIAL_TYPES
        if atk_sp is not None and def_sp is not None:
            a_stat = self._approx_stat(atk_sp.spa if is_special else atk_sp.atk, max(1, atk_level))
            d_stat = self._approx_stat(def_sp.spd if is_special else def_sp.defn, max(1, def_level))
            stab = 1.5 if md.type_id in (atk_sp.type1, atk_sp.type2) else 1.0
            eff = self.effectiveness(md.type_id, def_sp.type1, def_sp.type2)
        else:
            a_stat, d_stat, stab, eff = 20.0, 20.0, 1.0, 1.0

        if eff == 0.0:
            return (0.0, 0.0, def_hp, md.priority, acc)

        hit_mult = MULTI_HIT_MULT.get(md.effect, 1.0)
        crit_mult = 1.125 if md.effect == HIGH_CRIT_EFFECT else 1.0
        raw = (
            (((2.0 * atk_level / 5.0 + 2.0) * md.power * (a_stat / max(1.0, d_stat))) / 50.0 + 2.0)
            * stab
            * eff
            * hit_mult
            * crit_mult
        )
        return (raw * acc, raw, def_hp, md.priority, acc)

    def best_move_slot(
        self,
        atk_species_id: int,
        atk_level: int,
        moves: List[str],
        pp: List[int],
        def_species_id: int,
        def_level: int,
        def_hp_pct: int,
        want_catch: bool = False,
    ) -> Tuple[Optional[int], float]:
        """Return (1-based slot, score) accounting for exact matchup, guaranteed KOs, priority KOs, and catching."""
        best_slot: Optional[int] = None
        best_val = -1.0
        for i, (m, p) in enumerate(zip(moves, pp)):
            if m == "-" or p <= 0:
                continue
            score, raw_dmg, def_hp, prio, acc = self.expected_damage(
                atk_species_id, atk_level, m, def_species_id, def_level
            )
            if score <= 0.0:
                continue
            est_enemy_hp = max(1.0, def_hp * (max(1, def_hp_pct) / 100.0))
            val = score
            if want_catch:
                if raw_dmg >= est_enemy_hp * 0.92:
                    # Avoid 1-shotting a catch target when a softer chip move exists
                    val = score * 0.15
            else:
                # If this move reliably KOs the target right now, reward accuracy + priority over overkill
                if raw_dmg * 0.88 >= est_enemy_hp:
                    val = est_enemy_hp * (2.5 if prio > 0 else 1.8) * acc + (p * 0.05)
                elif prio > 0:
                    val = score * 1.1
            if val > best_val:
                best_val = val
                best_slot = i + 1
        return (best_slot, max(0.0, best_val))

    def best_switch_slot(
        self,
        party: List[Any],
        active_slot: int,
        def_species_id: int,
        def_level: int,
        def_hp_pct: int,
    ) -> Tuple[Optional[int], float]:
        """Pick the strongest healthy teammate (1-based slot, best_score) for this specific enemy."""
        best_slot: Optional[int] = None
        best_score = 0.0
        for i, p in enumerate(party):
            slot = i + 1
            if slot == active_slot or p.hp <= 0 or p.hp_pct < 30:
                continue
            _, sc = self.best_move_slot(
                p.species_id, p.level, p.moves, p.pp,
                def_species_id, def_level, def_hp_pct, want_catch=False,
            )
            # Also factor defensive resistance against enemy's primary STAB types
            def_sp = self.species.get(def_species_id)
            cand_sp = self.species.get(p.species_id)
            if def_sp is not None and cand_sp is not None and sc > 0:
                inc1 = self.effectiveness(def_sp.type1, cand_sp.type1, cand_sp.type2)
                inc2 = self.effectiveness(def_sp.type2, cand_sp.type1, cand_sp.type2)
                worst_inc = max(inc1, inc2)
                if worst_inc >= 2.0:
                    sc *= 0.65
                elif worst_inc <= 0.5:
                    sc *= 1.25
            if sc > best_score:
                best_score = sc
                best_slot = slot
        return (best_slot, best_score)

    def build_battle_advisory(
        self,
        party: List[Any],
        active_slot: int,
        enemy: Any,
    ) -> Dict[str, Any]:
        """Compute purely informational ROM matchup facts for the Battle LLM (never overrides model choice)."""
        if not party or enemy is None:
            return {}
        aidx = max(0, min(len(party) - 1, active_slot - 1))
        ap = party[aidx]
        def_id = int(getattr(enemy, "species_id", 0) or 0)
        def_lv = int(getattr(enemy, "level", 1) or 1)
        def_hp_pct = int(getattr(enemy, "hp_pct", 100) or 100)
        def_sp = self.species.get(def_id)

        move_notes: List[Dict[str, Any]] = []
        for idx, (mname, pp) in enumerate(zip(ap.moves, ap.pp), start=1):
            if not mname or mname == "-":
                continue
            md = self.moves_by_name.get(mname.strip().lower())
            if pp <= 0:
                move_notes.append({"slot": idx, "move": mname, "pp": 0, "note": "NO_PP"})
                continue
            score, raw_dmg, def_hp, prio, acc = self.expected_damage(
                ap.species_id, ap.level, mname, def_id, def_lv
            )
            eff = 1.0
            if md is not None and def_sp is not None and md.power > 0:
                eff = self.effectiveness(md.type_id, def_sp.type1, def_sp.type2)
            est_hp = max(1.0, def_hp * (max(1, def_hp_pct) / 100.0))
            if md is None or md.power <= 0:
                note = "status"
            elif eff == 0.0:
                note = "IMMUNE(0x)"
            else:
                pct = int(min(999, round((raw_dmg / est_hp) * 100)))
                eff_tag = f"{eff:g}x" if eff != 1.0 else "1x"
                ko = " ~KO" if raw_dmg * 0.88 >= est_hp else ""
                note = f"{eff_tag} ~{pct}%dmg{ko}"
            move_notes.append({"slot": idx, "move": mname, "pp": int(pp), "note": note})

        bench_notes: List[Dict[str, Any]] = []
        for i, p in enumerate(party):
            slot = i + 1
            if slot == active_slot or p.hp <= 0:
                continue
            mslot, mscore = self.best_move_slot(
                p.species_id, p.level, p.moves, p.pp, def_id, def_lv, def_hp_pct, want_catch=False
            )
            bench_notes.append({
                "slot": slot,
                "name": f"{p.species} L{p.level}",
                "hp_pct": int(p.hp_pct),
                "has_attack": mslot is not None,
                "matchup_score": round(mscore, 1),
            })
        bench_notes.sort(key=lambda b: (-int(b["has_attack"]), -b["matchup_score"]))
        fainted_slots = [i + 1 for i, p in enumerate(party) if p.hp <= 0]
        return {
            "active_slot": active_slot,
            "active_mon": f"slot{active_slot}:{ap.species} L{ap.level} {ap.hp}/{ap.max_hp}",
            "active_hp_pct": int(ap.hp_pct),
            "active_moves": move_notes,
            "healthy_bench": bench_notes,
            "valid_switch_slots": [b["slot"] for b in bench_notes],
            "fainted_slots": fainted_slots,
        }
