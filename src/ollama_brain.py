"""Dual-model remote Ollama client: Strategist/Planner (12B) + Fast Executor (4B).

CODE QUALITY NOTE:
- 1,021 LOC handling HTTP transport, prompt-budget compaction, JSON parsing/repair,
  vision fallback, and token/latency metrics logging (`state/llm_metrics.jsonl`).
- `run_planner` (~156 LOC), `run_executor` (~176 LOC), and `build_planner_brief` (~143 LOC)
  share similar prompt-trimming and retry patterns; keep token-budget invariants covered by
  `tests/test_journal_and_brief.py` when refactoring.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

import math
import os
from . import config
from .leafgreen_ram import GameState
from .state_snapshot import build_snapshot_dict, compact_for_llm


# Caveman token-compression directive injected into all Strategist & Executor prompts
# (mirrors skills/caveman/SKILL.md for minimal thinking & fast responses).
CAVEMAN_RULE = (
    "CAVEMAN MODE: terse fragments, drop filler/articles, keep reasoning readable. "
    "reason/note: 8-16 words stating situation + why this move. objective/advice <=15 words. Exact coords, slots, tool names."
)


@dataclass
class PlanState:
    milestone_id: str = "00_pallet_to_parcel"
    milestone_title: str = "New Game (Hugo/Clank), Squirtle & Oak's Parcel"
    objective: str = "Start game, get Squirtle from Prof. Oak, deliver Oak's Parcel."
    checklist: List[Dict[str, Any]] = field(default_factory=list)
    tactical_advice: str = "Press A through intro dialogs, pick Squirtle (MIDDLE ball at 9,4)."
    reasoning: str = "Initial plan loaded from walkthrough."
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "milestone_id": self.milestone_id,
            "milestone_title": self.milestone_title,
            "objective": self.objective,
            "checklist": self.checklist,
            "tactical_advice": self.tactical_advice,
            "reasoning": self.reasoning,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PlanState":
        return cls(
            milestone_id=d.get("milestone_id", "00_pallet_to_parcel"),
            milestone_title=d.get("milestone_title", ""),
            objective=d.get("objective", ""),
            checklist=d.get("checklist", []),
            tactical_advice=d.get("tactical_advice", ""),
            reasoning=d.get("reasoning", ""),
            updated_at=d.get("updated_at", 0.0),
        )


@dataclass
class LLMResult:
    model: str
    data: Dict[str, Any]
    latency_ms: int
    tokens_per_sec: float
    used_vision: bool
    raw_text: str = ""
    error: Optional[str] = None
    prompt_tokens: int = 0
    out_tokens: int = 0
    num_ctx: int = 0
    truncated: bool = False
    objective_status: str = "continue"


def _append_llm_metric(entry: Dict[str, Any]) -> None:
    """Append token/latency metric to state/llm_metrics.jsonl with 2 MB rotation."""
    path = config.LLM_METRICS_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= 2_000_000:
            rot = path.with_name("llm_metrics.1.jsonl")
            os.replace(path, rot)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _est_tokens(obj: Any) -> int:
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return int(math.ceil(len(s) / 3.3))


def build_planner_brief(
    state: GameState,
    snapshot: Optional[Dict[str, Any]],
    journal: Any,
    milestone: Dict[str, Any],
    subgoal_ctx: Dict[str, Any],
    trigger: str = "event",
    loop_warning: str = "",
    user_hint: str = "",
    budget_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Construct a fresh, deduplicated planner brief strictly under budget_tokens."""
    budget = int(budget_tokens or config.PLANNER_PROMPT_BUDGET)
    snap = snapshot or build_snapshot_dict(state)

    cur_map = str(snap.get("map_name") or "")
    _get_w = getattr(journal, "get_weight", None)
    exit_scored = []
    for e in (snap.get("border_exits") or []):
        d_full = str(e.get("dir", "?")).upper()
        w_val = float(_get_w(f"go_to_exit({d_full})", cur_map)) if callable(_get_w) else 0.0
        tag = f"[w={int(w_val)} AVOID]" if w_val >= 10.0 else ""
        exit_scored.append((w_val, f"{d_full[:1]}->{e.get('to', '?')}{tag}"))
    exit_scored.sort(key=lambda x: x[0])
    exits = [label for _, label in exit_scored]

    door_scored = []
    for w in (snap.get("warps") or [])[:8]:
        wx, wy = w.get("x"), w.get("y")
        w_val = float(_get_w(f"enter_warp({wx},{wy}", cur_map)) if callable(_get_w) else 0.0
        if w.get("just_exited_cooldown"):
            w_val += 30.0
        if w.get("dead_end"):
            w_val += 40.0
        visits = w.get("visits")
        v_tag = "[UNVISITED]" if visits == 0 else (f"[{int(visits)}v]" if visits is not None else "")
        de_tag = "[DEAD_END]" if w.get("dead_end") else ""
        tag = f"[w={int(w_val)} AVOID]" if w_val >= 10.0 else ""
        cd = "[CD]" if w.get("just_exited_cooldown") else ""
        door_scored.append((w_val, f"{w.get('to', '?')}({wx},{wy}){v_tag}{de_tag}{cd}{tag}"))
    door_scored.sort(key=lambda x: x[0])
    doors = [label for _, label in door_scored]

    j_obj = getattr(journal, "objective", "") if journal is not None else ""
    j_since = int(getattr(journal, "objective_set_step", 0)) if journal is not None else 0
    j_att = int(getattr(journal, "objective_attempts", 0)) if journal is not None else 0
    j_done = list(getattr(journal, "done", []) or []) if journal is not None else []
    j_hist = str(getattr(journal, "history_summary", "") or "") if journal is not None else ""
    j_fail = list(getattr(journal, "failed", []) or []) if journal is not None else []
    j_notes = list(getattr(journal, "notes", []) or []) if journal is not None else []

    m_steps = [str(s)[:140] for s in (milestone.get("steps") or [])[:6]]
    milestone_card: Dict[str, Any] = {
        "id": milestone.get("id", ""),
        "title": milestone.get("title", ""),
        "level_target": milestone.get("level_target", 0),
        "goal_check": str(milestone.get("completion_check", ""))[:140],
        "guide_steps": m_steps,
    }
    nearby_objs = [
        f"{n.get('kind', 'npc')}({n.get('x')},{n.get('y')})"
        for n in (snap.get("npcs") or [])[:6]
    ]

    brief: Dict[str, Any] = {
        "goal": subgoal_ctx.get("ultimate_goal", ""),
        "milestone": milestone_card,
        "milestone_step": subgoal_ctx.get("active_subgoal", ""),
        "catching_allowed": bool(subgoal_ctx.get("catching_allowed", False)),
        "current_objective": {
            "text": j_obj,
            "since_step": j_since,
            "attempts": j_att,
        },
        "progress": {
            "badges": snap.get("badges", []),
            "pokedex": snap.get("has_pokedex", False),
            "money": snap.get("money", 0),
            "key_items": snap.get("key_items", []),
            "bag": snap.get("bag_counts", {}),
        },
        "party": list(snap.get("party_lines") or [])[:6],
        "party_summary": snap.get("party_summary", {}),
        "location": {
            "map": snap.get("map_name") if snap.get("in_game") else "Title / Intro",
            "pos": snap.get("pos", [0, 0]),
            "indoors": snap.get("indoors", False),
            "field_locked": snap.get("field_locked", False),
            "explored_pct": snap.get("explored_pct", 0),
            "exits": exits,
            "doors": doors,
            "nearby_objects": nearby_objs,
        },
        "done_recent": j_done[-6:],
        "history": j_hist,
        "failed_recent": [
            {"what": f.get("what"), "map": f.get("map")} for f in j_fail[-6:]
        ],
        "notes": j_notes[-4:],
        "trigger": trigger,
    }
    if snap.get("pc_box_mons"):
        brief["pc_box_1"] = [
            f"slot{m['slot']}:{m['species']}~L{m['approx_lv']}"
            for m in snap["pc_box_mons"][:10]
        ]
    if snap.get("map_routes"):
        routes = snap["map_routes"]
        prio = {k: v for k, v in routes.items() if "pokemoncenter" in k.lower() or "_mart" in k.lower()}
        rest = {k: v for k, v in routes.items() if k not in prio}
        brief["map_routes"] = dict(list(prio.items())[:3] + list(rest.items())[:4])
    if snap.get("dialogue"):
        brief["dialogue"] = snap["dialogue"][:140]
    if loop_warning:
        brief["loop_warning"] = loop_warning[:220]
    if user_hint:
        brief["hint"] = user_hint[:200]
    _top_heavy = getattr(journal, "top_heavy_paths", None)
    if callable(_top_heavy):
        heavy = _top_heavy(cur_map, limit=5)
        if heavy:
            brief["heavy_paths"] = heavy

    # Reserve ~260 tokens for system prompt overhead when enforcing total prompt budget
    payload_budget = max(400, budget - 260)
    if _est_tokens(brief) > payload_budget:
        brief.pop("notes", None)
    if _est_tokens(brief) > payload_budget:
        brief.pop("history", None)
    if _est_tokens(brief) > payload_budget and "milestone" in brief:
        brief["milestone"].pop("guide_steps", None)
    if _est_tokens(brief) > payload_budget and "done_recent" in brief:
        brief["done_recent"] = brief["done_recent"][-4:]
    if _est_tokens(brief) > payload_budget and "location" in brief:
        brief["location"]["doors"] = brief["location"].get("doors", [])[:3]
        brief["location"].pop("nearby_objects", None)
    if _est_tokens(brief) > payload_budget:
        brief.pop("map_routes", None)
    if _est_tokens(brief) > payload_budget and "failed_recent" in brief:
        brief["failed_recent"] = brief["failed_recent"][-3:]
    while _est_tokens(brief) > payload_budget and brief.get("done_recent"):
        brief["done_recent"].pop(0)
    return brief


def _extract_json(text: str) -> Dict[str, Any]:
    """Robustly extract a JSON object even if a model adds markdown fences or preamble."""
    text = text.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    raise ValueError(f"Could not parse JSON from model output: {text[:240]}")


def build_progress_facts(state: GameState) -> Dict[str, Any]:
    """Ground-truth progress booleans derived from RAM so models never hallucinate state."""
    has_parcel = any("parcel" in k.lower() for k in state.key_items)
    heal_keywords = ("potion", "fresh water", "soda pop", "lemonade", "moomoo", "berry", "antidote", "revive")
    has_healing = any(any(hk in b.lower() for hk in heal_keywords) for b in state.items_pocket)
    has_balls = any("ball" in b.lower() for b in state.bag_items)
    lead = None
    lead_needs_pp = False
    if state.party:
        p0 = state.party[0]
        lead = f"{p0.species} Lv.{p0.level} ({p0.hp}/{p0.max_hp} HP)"
        total_pp = sum(pp for m, pp in zip(p0.moves, p0.pp) if m != "-")
        lead_needs_pp = total_pp <= 5
    return {
        "in_game": state.in_game,
        "player_name": state.player_name or None,
        "rival_name": state.rival_name or None,
        "has_starter": len(state.party) > 0,
        "party_lead": lead,
        "lead_needs_pp": lead_needs_pp,
        "party_levels": [
            {"slot": i + 1, "species": p.species, "level": p.level, "hp_pct": p.hp_pct}
            for i, p in enumerate(state.party)
        ],
        "active_battle_slot": state.active_battle_slot if state.in_battle else None,
        "party_needs_heal": any(p.hp_pct < 50 for p in state.party),
        "has_healing_items": has_healing,
        "has_poke_balls": has_balls,
        "needs_pokeballs": len(state.party) < 6 and not has_balls,
        "has_oaks_parcel": has_parcel,
        "has_pokedex": state.has_pokedex,
        "key_items": state.key_items,
        "badges": state.badges,
        "badge_count": len(state.badges),
    }


def compute_active_subgoal(
    state: GameState,
    milestone: Dict[str, Any],
    facts: Dict[str, Any],
) -> Dict[str, Any]:
    """Provide general, non-hardcoded milestone & party context; the LLM decides exact tactics."""
    badges = len(state.badges)
    m_title = milestone.get("title", milestone.get("id", "Next Gym"))
    lvl_target = int(milestone.get("level_target", 20) or 20)
    ultimate_goal = (
        f"Beat all 8 Kanto Gyms + Elite Four ({badges}/8 badges), while leveling every party Pokemon "
        f"somewhat evenly (target ~Lv.{max(20, lvl_target)} for current stage). Current Milestone: {m_title}."
    )
    catching_allowed = bool(facts.get("has_poke_balls"))

    if not state.in_game:
        return {
            "ultimate_goal": ultimate_goal,
            "active_subgoal": "Complete Title/Oak Intro, enter Player & Rival names, and load into the overworld.",
            "catching_allowed": False,
        }

    mname = state.map_name
    fainted = sum(1 for p in state.party if p.hp <= 0)
    needs_heal = bool(facts.get("party_needs_heal")) or bool(facts.get("lead_needs_pp")) or fainted > 0
    is_center = "PokemonCenter_1F" in mname

    if is_center and needs_heal:
        sub = "Inside Pokemon Center with hurt/fainted/low-PP party: heal with Nurse Joy (heal_at_center), optionally restructure party via PC/lead swap, then continue milestone."
    elif is_center:
        sub = "Party is healthy inside Pokemon Center: optionally restructure party (swap_party_lead / pc_swap) or exit to continue the current milestone."
    elif mname == "PalletTown_ProfessorOaksLab" and not state.party:
        sub = "Choose starter Pokemon on Oak's table via interact_at(9,4) (Squirtle middle ball)."
    elif fainted >= max(1, len(state.party) - 1) and len(state.party) > 0:
        sub = f"CRITICAL: {fainted}/{len(state.party)} party Pokemon fainted! Use Revive/Potions if available or route back to the nearest Pokemon Center immediately."
    elif needs_heal and any(t in mname for t in ("City", "Town")) and not state.is_indoors:
        sub = f"Party needs healing in {mname}: visit Pokemon Center before pushing into the next route/Gym."
    else:
        comp = str(milestone.get("completion_check", "") or "").strip()
        sub = f"Milestone '{m_title}': {comp}" if comp else f"Advance milestone: {m_title}"

    return {
        "ultimate_goal": ultimate_goal,
        "active_subgoal": sub,
        "catching_allowed": catching_allowed,
    }


def enrich_llm_state(
    state: GameState,
    map_memory: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return LLM state dict with Oak's Lab starter labels and reachable-only warps."""
    d = state.to_llm_dict()
    if (
        state.in_game
        and not state.in_battle
        and state.map_name == "PalletTown_ProfessorOaksLab"
        and len(state.party) == 0
        and "objects_and_npcs" in d
    ):
        ball_labels = {
            (8, 4): "Bulbasaur_Ball_DO_NOT_PICK",
            (9, 4): "Squirtle_Ball_PICK_THIS_MIDDLE_BALL",
            (10, 4): "Charmander_Ball_DO_NOT_PICK",
        }
        for obj in d["objects_and_npcs"]:
            lbl = ball_labels.get((obj["x"], obj["y"]))
            if lbl:
                obj["label"] = lbl
    if map_memory and map_memory.get("known_doors_warps") and "warps" in d:
        reachable = {(int(w["x"]), int(w["y"])) for w in map_memory["known_doors_warps"]}
        filtered = [w for w in d["warps"] if (int(w["x"]), int(w["y"])) in reachable]
        if filtered:
            d["warps"] = filtered
    return d


class OllamaBrain:
    """Manages remote Ollama health, walkthrough milestone cards, Planner (12B), and Executor (4B)."""

    def __init__(
        self,
        host: str = config.OLLAMA_HOST,
        fallback_host: str = config.OLLAMA_FALLBACK_HOST,
        planner_model: str = config.PLANNER_MODEL,
        executor_model: str = config.EXECUTOR_MODEL,
        emergency_model: str = config.EMERGENCY_MODEL,
        milestones_path: Path = config.MILESTONES_PATH,
    ):
        self.host = host.rstrip("/")
        self.fallback_host = fallback_host.rstrip("/")
        self.planner_model = planner_model
        self.executor_model = executor_model
        self.emergency_model = emergency_model
        self.session = requests.Session()

        self.walkthrough: Dict[str, Any] = {}
        self.milestones: List[Dict[str, Any]] = []
        self.milestones_by_id: Dict[str, Dict[str, Any]] = {}
        self._load_walkthrough(milestones_path)

    def _load_walkthrough(self, path: Path) -> None:
        if not path.exists():
            return
        self.walkthrough = json.loads(path.read_text(encoding="utf-8"))
        self.milestones = self.walkthrough.get("milestones", [])
        self.milestones_by_id = {m["id"]: m for m in self.milestones}

    def check_health(self) -> Tuple[bool, List[str], str]:
        """Return (ok, available_models, status_message), trying fallback_host if primary fails."""
        hosts = [self.host]
        fb = getattr(self, "fallback_host", "")
        if fb and fb != self.host:
            hosts.append(fb)
        last_exc: Optional[Exception] = None
        for idx, h in enumerate(hosts):
            try:
                r = self.session.get(f"{h}/api/tags", timeout=3.0)
                r.raise_for_status()
                models = [m.get("name", "") for m in r.json().get("models", [])]
                tag = "Fallback " if idx > 0 else ""
                return True, models, f"{tag}Online ({len(models)} models)"
            except Exception as exc:
                last_exc = exc
        return False, [], f"Offline ({last_exc.__class__.__name__ if last_exc else 'Error'})"

    def select_milestone(self, state: GameState, current_id: str) -> Dict[str, Any]:
        """Pick the active walkthrough milestone card using RAM ground truth + current ID."""
        if not self.milestones:
            return {"id": "none", "title": "No walkthrough loaded", "steps": []}

        # Deterministic milestone advancement for early game when Pokedex is obtained!
        if current_id == "00_pallet_to_parcel" and state.has_pokedex and "01_viridian_forest_to_brock" in self.milestones_by_id:
            return self.milestones_by_id["01_viridian_forest_to_brock"]

        badge_count = len(state.badges)
        cur = self.milestones_by_id.get(current_id)
        if cur is not None and cur.get("badges_required", 0) <= badge_count:
            cur_idx = self.milestones.index(cur)
            for idx in range(cur_idx + 1, len(self.milestones)):
                cand = self.milestones[idx]
                if badge_count >= cand.get("badges_required", 0) and cand.get("badges_required", 0) > cur.get("badges_required", 0):
                    if badge_count > cur.get("badges_required", 0):
                        return cand
            return cur

        eligible = [m for m in self.milestones if m.get("badges_required", 0) <= badge_count]
        return eligible[-1] if eligible else self.milestones[0]

    def _chat_json(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
        num_ctx: int,
        temperature: float,
        screenshot_path: Optional[Path] = None,
        num_gpu: Optional[int] = None,
        keep_alive: Any = -1,
        timeout_sec: Optional[int] = None,
        num_predict: int = 1536,
    ) -> LLMResult:
        used_vision = False
        user_msg: Dict[str, Any] = {"role": "user", "content": user_prompt}
        if screenshot_path and screenshot_path.exists():
            try:
                b64 = base64.b64encode(screenshot_path.read_bytes()).decode("ascii")
                user_msg["images"] = [b64]
                used_vision = True
            except OSError:
                pass

        options: Dict[str, Any] = {
            "num_ctx": num_ctx,
            "temperature": temperature,
            "num_predict": num_predict,
        }
        if num_gpu is not None:
            options["num_gpu"] = num_gpu

        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "format": "json",
            "keep_alive": keep_alive,
            "options": options,
            "messages": [
                {"role": "system", "content": system_prompt},
                user_msg,
            ],
        }

        hosts = [self.host]
        fb = getattr(self, "fallback_host", "")
        if fb and fb != self.host:
            hosts.append(fb)

        t0 = time.monotonic()
        last_exc: Optional[Exception] = None
        for h in hosts:
            try:
                resp = self.session.post(
                    f"{h}/api/chat",
                    json=payload,
                    timeout=(3.0, timeout_sec or config.OLLAMA_TIMEOUT_SEC),
                )
                resp.raise_for_status()
                body = resp.json()
                latency_ms = int((time.monotonic() - t0) * 1000)

                content = body.get("message", {}).get("content", "")
                eval_count = int(body.get("eval_count", 0) or 0)
                prompt_tokens = int(body.get("prompt_eval_count", 0) or 0)
                eval_dur_ns = body.get("eval_duration", 0) or 0
                tps = (eval_count / (eval_dur_ns / 1e9)) if eval_dur_ns > 0 else 0.0
                truncated = bool(prompt_tokens > 0 and prompt_tokens >= max(256, num_ctx - num_predict))
                _append_llm_metric({
                    "ts": time.time(),
                    "model": model,
                    "prompt_tokens": prompt_tokens,
                    "out_tokens": eval_count,
                    "num_ctx": num_ctx,
                    "truncated": truncated,
                    "vision": used_vision,
                    "ms": latency_ms,
                })

                parsed = _extract_json(content)
                return LLMResult(
                    model=model,
                    data=parsed,
                    latency_ms=latency_ms,
                    tokens_per_sec=round(tps, 1),
                    used_vision=used_vision,
                    raw_text=content,
                    prompt_tokens=prompt_tokens,
                    out_tokens=eval_count,
                    num_ctx=num_ctx,
                    truncated=truncated,
                )
            except requests.RequestException as exc:
                last_exc = exc
                continue
            except Exception as exc:
                latency_ms = int((time.monotonic() - t0) * 1000)
                return LLMResult(
                    model=model,
                    data={},
                    latency_ms=latency_ms,
                    tokens_per_sec=0.0,
                    used_vision=used_vision,
                    error=str(exc),
                )
        latency_ms = int((time.monotonic() - t0) * 1000)
        return LLMResult(
            model=model,
            data={},
            latency_ms=latency_ms,
            tokens_per_sec=0.0,
            used_vision=used_vision,
            error=str(last_exc or "Ollama request failed"),
        )

    def run_planner(
        self,
        state: GameState,
        current_plan: PlanState,
        map_memory: Dict[str, Any],
        recent_events: List[str],
        stuck_count: int,
        user_hint: str = "",
        screenshot_path: Optional[Path] = None,
        recent_actions: Optional[List[str]] = None,
        loop_warning: str = "",
        snapshot: Optional[Dict[str, Any]] = None,
        journal: Any = None,
        trigger: str = "event",
        step: int = 0,
        allow_override: bool = False,
    ) -> Tuple[PlanState, LLMResult]:
        """Call Strategist/Planner (gemma4:12b) with fresh budgeted brief & run journal."""
        milestone = self.select_milestone(state, current_plan.milestone_id)
        facts = build_progress_facts(state)
        subgoal_ctx = compute_active_subgoal(state, milestone, facts)

        # Vision gating for Planner: only send screenshot on Title/Intro, stuck >= 4, or non-routine dialogue prompt
        dlow = (state.dialogue or "").lower()
        has_prompt = (
            "what will" not in dlow
            and ("?" in (state.dialogue or "") or "nickname" in dlow)
        )
        planner_shot = screenshot_path if (not state.in_game or stuck_count >= 4 or has_prompt) else None

        if config.BRIEF_MODE:
            sys_prompt = (
                "Strategist AI: Pokemon LeafGreen. Fresh brief = sole truth.\n"
                f"{CAVEMAN_RULE}\n"
                "Priorities:\n"
                "1. Progress Kanto milestones (milestone.guide_steps + exits/doors/nearby_objects).\n"
                "2. Party survival: fainted>0 or needs_heal -> heal (use_item/Revive or nearest Center via map_routes); buy Potions/Balls at Mart if low & cash allows.\n"
                "3. Even leveling: level_spread>=5 -> plan swap_party_lead or safe training.\n"
                "4. Catch unowned mons if Poke Balls>0; restructure via swap_party_lead or pc_swap at Center.\n"
                "5. Break loops: check failed_recent & loop_warning. Object/fossil/NPC blocks path -> interact_at(x,y). Never retry failed actions.\n"
                "objective_status: done|blocked|continue.\n"
                'JSON ONLY (note FIRST): {"note":str,"objective_status":"continue|done|blocked","objective":str,"checklist":[{"task":str,"done":bool}],"tactical_advice":str}'
            )
            brief = build_planner_brief(
                state=state,
                snapshot=snapshot,
                journal=journal,
                milestone=milestone,
                subgoal_ctx=subgoal_ctx,
                trigger=trigger,
                loop_warning=loop_warning,
                user_hint=user_hint,
                budget_tokens=config.PLANNER_PROMPT_BUDGET,
            )
            planner_temp = 0.3 if (stuck_count >= 2 or loop_warning) else 0.15
            res = self._chat_json(
                model=self.planner_model,
                system_prompt=sys_prompt,
                user_prompt=json.dumps(brief, ensure_ascii=False),
                num_ctx=config.PLANNER_NUM_CTX,
                temperature=planner_temp,
                screenshot_path=planner_shot,
                num_predict=220,
            )
        else:
            idx = self.milestones.index(milestone) if milestone in self.milestones else 0
            next_milestone = self.milestones[idx + 1]["id"] if idx + 1 < len(self.milestones) else milestone["id"]
            sys_prompt = (
                "You are the Strategist AI playing Pokemon LeafGreen (GBA). "
                "Your job is to break subgoal_context.active_subgoal into 3 to 5 concrete immediate steps while keeping subgoal_context.ultimate_goal (beat all 8 Gyms) in view.\n"
                "Rules:\n"
                "- Trust progress_facts and subgoal_context 100%. Focus ONLY on active_subgoal right now; do NOT mix future milestone steps into current tasks.\n"
                "- If subgoal_context.catching_allowed is false (0 Poke Balls), NEVER create catching tasks or tell Executor to weaken Pokemon to catch later!\n"
                "- Never re-enter a building in map_memory.just_exited unless active_subgoal requires it.\n"
                "- In PokemonCenter_1F: Nurse Joy is top-center; NEVER enter PokemonCenter_2F.\n"
                "- If loop_warning is present, change tactical_advice to break the loop immediately.\n"
                "- Respond ONLY with valid JSON:\n"
                '{"milestone_id": str, "objective": str, "checklist": [{"task": str, "done": bool}], '
                '"tactical_advice": str, "reasoning": str}'
            )
            user_payload: Dict[str, Any] = {
                "subgoal_context": subgoal_ctx,
                "progress_facts": facts,
                "game_state": enrich_llm_state(state, map_memory),
                "map_memory": map_memory,
                "current_milestone": milestone,
                "next_milestone_id": next_milestone,
                "recent_events": recent_events[-6:],
                "recent_actions": (recent_actions or [])[-6:],
                "stuck_counter": stuck_count,
            }
            if current_plan.checklist:
                user_payload["previous_checklist"] = current_plan.checklist[:5]
            if loop_warning:
                user_payload["loop_warning"] = loop_warning
            if user_hint:
                user_payload["hint"] = user_hint
            planner_temp = 0.35 if (stuck_count >= 2 or loop_warning) else 0.15
            res = self._chat_json(
                model=self.planner_model,
                system_prompt=sys_prompt,
                user_prompt=json.dumps(user_payload, ensure_ascii=False),
                num_ctx=config.PLANNER_NUM_CTX,
                temperature=planner_temp,
                screenshot_path=planner_shot,
            )

        if res.error:
            return current_plan, res

        mid = str(res.data.get("milestone_id") or milestone["id"])
        if mid not in self.milestones_by_id:
            mid = milestone["id"]
        m_title = self.milestones_by_id.get(mid, {}).get("title", mid)

        raw_cl = res.data.get("checklist", current_plan.checklist)
        checklist = []
        max_cl = 4 if config.BRIEF_MODE else 8
        if isinstance(raw_cl, list):
            for item in raw_cl[:max_cl]:
                if isinstance(item, dict) and "task" in item:
                    checklist.append({"task": str(item["task"]), "done": bool(item.get("done", False))})
                elif isinstance(item, str):
                    checklist.append({"task": item, "done": False})

        obj_status = str(res.data.get("objective_status", "continue") or "continue").strip().lower()
        res.objective_status = obj_status
        proposed_obj = str(res.data.get("objective", current_plan.objective) or current_plan.objective).strip()
        note = str(res.data.get("note", "") or "").strip()

        if config.BRIEF_MODE and journal is not None:
            committed_obj = journal.apply_planner_result(
                status=obj_status,
                proposed_objective=proposed_obj,
                milestone_id=mid,
                note=note,
                step=step,
                allow_override=bool(allow_override or user_hint),
            )
        else:
            committed_obj = proposed_obj

        advice = str(res.data.get("tactical_advice", current_plan.tactical_advice) or current_plan.tactical_advice)
        if config.BRIEF_MODE:
            advice = advice[:220]

        new_plan = PlanState(
            milestone_id=mid,
            milestone_title=m_title,
            objective=committed_obj,
            checklist=checklist or current_plan.checklist,
            tactical_advice=advice,
            reasoning=note or str(res.data.get("reasoning", "")),
            updated_at=time.time(),
        )
        return new_plan, res

    def run_emergency_planner(
        self,
        state: GameState,
        current_plan: PlanState,
        map_memory: Dict[str, Any],
        recent_events: List[str],
        recent_actions: List[str],
        stuck_count: int,
        loop_warning: str,
        snapshot: Optional[Dict[str, Any]] = None,
        journal: Any = None,
        step: int = 0,
    ) -> Tuple[PlanState, LLMResult]:
        """Run emergency strategist to break deep loops using fresh brief + recent actions."""
        milestone = self.select_milestone(state, current_plan.milestone_id)
        facts = build_progress_facts(state)
        subgoal_ctx = compute_active_subgoal(state, milestone, facts)

        if config.BRIEF_MODE:
            sys_prompt = (
                "Emergency Strategist: Pokemon LeafGreen. Agent stuck.\n"
                f"{CAVEMAN_RULE}\n"
                "Diagnose root cause from failed_recent, recent_actions, doors/nearby_objects, party_summary, loop_warning.\n"
                "Mark objective blocked; pick DIFFERENT concrete objective + advice.\n"
                "Rules: indoors -> enter_warp (never go_to_exit). Blocker NPC/fossil -> interact_at(x,y). Hurt/fainted -> heal. Never enter PokemonCenter_2F or repeat failed action.\n"
                'JSON ONLY (note FIRST): {"note":str,"objective_status":"blocked|continue","objective":str,"checklist":[{"task":str,"done":bool}],"tactical_advice":str}'
            )
            brief = build_planner_brief(
                state=state,
                snapshot=snapshot,
                journal=journal,
                milestone=milestone,
                subgoal_ctx=subgoal_ctx,
                trigger="emergency_stuck",
                loop_warning=loop_warning,
                budget_tokens=config.PLANNER_PROMPT_BUDGET,
            )
            brief["recent_actions"] = (recent_actions or [])[-8:]
            user_str = json.dumps(brief, ensure_ascii=False)
        else:
            sys_prompt = (
                "You are the Emergency Strategist AI (30B) playing Pokemon LeafGreen (GBA). "
                "The primary Planner/Executor are stuck in a loop. Diagnose why from recent_actions, map_memory, and progress_facts, "
                "and produce a decisive new PlanState with concrete tactical_advice that breaks the loop.\n"
                "Rules:\n"
                "- Never repeat the failing action in loop_warning or recent_actions.\n"
                "- Indoors maps have no border exits: use enter_warp(to=...), never go_to_exit.\n"
                "- In PokemonCenter_1F: heal with Nurse Joy behind the top-center counter; never go to PokemonCenter_2F.\n"
                "- Respond ONLY with valid JSON:\n"
                '{"milestone_id": str, "objective": str, "checklist": [{"task": str, "done": bool}], '
                '"tactical_advice": str, "reasoning": str}'
            )
            user_str = json.dumps({
                "progress_facts": facts,
                "game_state": enrich_llm_state(state, map_memory),
                "map_memory": map_memory,
                "current_milestone": milestone,
                "previous_plan": current_plan.to_dict(),
                "recent_events": recent_events[-8:],
                "recent_actions": recent_actions[-10:],
                "stuck_counter": stuck_count,
                "loop_warning": loop_warning,
            }, ensure_ascii=False)

        res = self._chat_json(
            model=self.emergency_model,
            system_prompt=sys_prompt,
            user_prompt=user_str,
            num_ctx=config.PLANNER_NUM_CTX,
            temperature=0.3,
            screenshot_path=None,
            keep_alive=-1,
            timeout_sec=config.OLLAMA_TIMEOUT_SEC,
            num_predict=240 if config.BRIEF_MODE else 600,
        )
        if res.error:
            return current_plan, res

        mid = str(res.data.get("milestone_id") or milestone["id"])
        if mid not in self.milestones_by_id:
            mid = milestone["id"]
        m_title = self.milestones_by_id.get(mid, {}).get("title", mid)
        raw_cl = res.data.get("checklist", current_plan.checklist)
        checklist = []
        if isinstance(raw_cl, list):
            for item in raw_cl[:4]:
                if isinstance(item, dict) and "task" in item:
                    checklist.append({"task": str(item["task"]), "done": bool(item.get("done", False))})
                elif isinstance(item, str):
                    checklist.append({"task": item, "done": False})

        obj_status = str(res.data.get("objective_status", "blocked") or "blocked").strip().lower()
        res.objective_status = obj_status
        proposed_obj = str(res.data.get("objective", current_plan.objective) or current_plan.objective).strip()
        note = str(res.data.get("note", "") or "").strip()
        if config.BRIEF_MODE and journal is not None:
            committed_obj = journal.apply_planner_result(
                status=obj_status,
                proposed_objective=proposed_obj,
                milestone_id=mid,
                note=note,
                step=step,
                allow_override=True,
            )
        else:
            committed_obj = proposed_obj

        new_plan = PlanState(
            milestone_id=mid,
            milestone_title=m_title,
            objective=committed_obj,
            checklist=checklist or current_plan.checklist,
            tactical_advice=str(res.data.get("tactical_advice", current_plan.tactical_advice))[:220],
            reasoning=note or str(res.data.get("reasoning", "")),
            updated_at=time.time(),
        )
        return new_plan, res

    def run_executor(
        self,
        state: GameState,
        plan: PlanState,
        map_memory: Dict[str, Any],
        recent_actions: List[str],
        stuck_count: int,
        user_hint: str = "",
        screenshot_path: Optional[Path] = None,
        loop_warning: str = "",
        snapshot: Optional[Dict[str, Any]] = None,
        journal: Any = None,
        battle_advisory: Optional[Dict[str, Any]] = None,
        run_failed: bool = False,
        battle_switches: Optional[List[int]] = None,
    ) -> LLMResult:
        """Call Executor with compact enclosed state & active task (model makes ALL battle & overworld decisions)."""
        milestone = self.select_milestone(state, plan.milestone_id)
        facts = build_progress_facts(state)
        subgoal_ctx = compute_active_subgoal(state, milestone, facts)
        first_undone = next(
            (str(it.get("task", "")) for it in (plan.checklist or []) if isinstance(it, dict) and not it.get("done")),
            "",
        )

        if config.BRIEF_MODE:
            snap = snapshot or build_snapshot_dict(state)
            compact_state = compact_for_llm(snap)
            compact_plan: Dict[str, Any] = {
                "objective": plan.objective or subgoal_ctx["active_subgoal"],
                "catching_allowed": subgoal_ctx["catching_allowed"],
            }
            if first_undone:
                compact_plan["current_step"] = first_undone
            if plan.tactical_advice:
                compact_plan["advice"] = plan.tactical_advice[:200]
            failed_tail = [
                f.get("what") for f in (getattr(journal, "failed", []) or [])[-4:]
            ] if journal is not None else []
        else:
            compact_state = {}
            compact_plan = {
                "ultimate_goal": subgoal_ctx["ultimate_goal"],
                "active_subgoal": subgoal_ctx["active_subgoal"],
                "catching_allowed": subgoal_ctx["catching_allowed"],
                "objective": plan.objective,
                "checklist": plan.checklist[:5],
                "advice": plan.tactical_advice,
            }
            failed_tail = []

        if state.in_battle:
            sys_prompt = (
                "Battle Executor AI: Pokemon LeafGreen. Pick ONE tool JSON.\n"
                f"{CAVEMAN_RULE}\n"
                'Put "reason" FIRST (8-16 words: state + why), then tool & exact slot/item.\n'
                "Tools:\n"
                '1. {"reason":"...","tool":"battle_move","slot":<1-4>,"repeat_until":"ko|half_hp|once"}\n'
                '2. {"reason":"...","tool":"battle_switch","slot":<from battle_advisory.valid_switch_slots>}\n'
                '3. {"reason":"...","tool":"battle_catch"} (WILD + has_poke_balls only)\n'
                '4. {"reason":"...","tool":"use_item","item":"<bag item>","slot":<1-6>} (Revive -> 0-HP slot)\n'
                '5. {"reason":"...","tool":"battle_run"} (WILD + not run_failed only)\n'
                '6. {"reason":"...","tool":"press","button":"A|B","times":1} (Yes/No prompt only)\n'
                'repeat_until: "ko" auto-repeats attack until enemy faints or danger/status/enemy-change interrupts (fast!). '
                '"half_hp" stops at <=50% enemy HP to catch. "once" for 1-turn status/setup.\n'
                "Rules: PARTY_MENU -> battle_switch valid_switch_slots (never fainted_slots or active_slot). Use battle_advisory; avoid 0x/0PP. "
                "No attack moves -> switch, Revive strong fainted mon, or battle_run (if WILD & not run_failed), else battle_move. "
                "EXP sharing: switch weak mon OUT to strong teammate at most ONCE per enemy, then let strong teammate finish KO (both gain EXP!). NEVER switch back and forth on same enemy. "
                "Weaken unowned WILD <=50% HP to catch. Never repeat failed action. JSON ONLY."
            )
            if config.BRIEF_MODE:
                user_payload: Dict[str, Any] = {
                    "battle": compact_state,
                    "plan": compact_plan,
                    "recent_actions": recent_actions[-5:],
                    "stuck_counter": stuck_count,
                }
                if battle_advisory:
                    user_payload["battle_advisory"] = battle_advisory
                if run_failed:
                    user_payload["run_failed"] = True
                if battle_switches:
                    user_payload["already_switched_this_enemy"] = battle_switches
                if failed_tail:
                    user_payload["failed_recent"] = failed_tail
            else:
                battle_state = {
                    "mode": "BATTLE",
                    "ui_screen": getattr(state, "ui_screen", "BATTLE_ACTION"),
                    "battle_type": state.battle_type,
                    "active_battle_slot": state.active_battle_slot,
                    "party": [p.to_compact_dict() for p in state.party],
                    "enemy": state.enemy.to_compact_dict() if state.enemy else None,
                    "dialogue": state.dialogue[:140] if state.dialogue else "",
                }
                user_payload = {
                    "progress_facts": facts,
                    "battle_state": battle_state,
                    "plan": compact_plan,
                    "recent_actions": recent_actions[-5:],
                    "stuck_counter": stuck_count,
                }
                if battle_advisory:
                    user_payload["battle_advisory"] = battle_advisory
        else:
            grid_key = "local_map_9x9" if config.BRIEF_MODE else "map_memory.local_map_13x13"
            sys_prompt = (
                "Overworld Executor AI: Pokemon LeafGreen. Pick ONE tool JSON for plan.objective.\n"
                f"{CAVEMAN_RULE}\n"
                'Put "reason" FIRST (8-16 words: state + why), then tool & exact coords/slot.\n'
                "Tools:\n"
                '1. {"reason":"...","tool":"go_to_exit","direction":"NORTH|SOUTH|EAST|WEST"}\n'
                '2. {"reason":"...","tool":"enter_warp","x":<x>,"y":<y>,"to":"<MapName>"} (reachable state.warps only)\n'
                '3. {"reason":"...","tool":"interact_at","x":<x>,"y":<y>} (NPC/fossil/item/cut_tree/sign)\n'
                '4. {"reason":"...","tool":"explore","direction":"ANY|NORTH|SOUTH|EAST|WEST"}\n'
                '5. {"reason":"...","tool":"walk_to","x":<x>,"y":<y>}\n'
                '6. {"reason":"...","tool":"move","direction":"UP|DOWN|LEFT|RIGHT","steps":<1-4>}\n'
                '7. {"reason":"...","tool":"advance_dialogue","times":<1-5>} (field_locked or TITLE only)\n'
                '8. {"reason":"...","tool":"press","button":"A|B|START|UP|DOWN|LEFT|RIGHT","times":1}\n'
                '9. {"reason":"...","tool":"use_item","item":"<bag item>","slot":<1-6>}\n'
                '10. {"reason":"...","tool":"heal_at_center"} (PokemonCenter_1F)\n'
                '11. {"reason":"...","tool":"buy_items","item":"<item>","qty":<1-10>} (*_Mart)\n'
                '12. {"reason":"...","tool":"swap_party_lead","slot":<2-6>}\n'
                '13. {"reason":"...","tool":"pc_swap","deposit_slot":<1-6>,"withdraw_box_slot":<1-30>} (Center PC)\n'
                '14. {"reason":"...","tool":"enter_name","name":"<Name>"} (naming_screen!=NONE)\n'
                '15. {"reason":"...","tool":"replan"}\n'
                f"Rules: Follow state.map_routes when heading to another map; prefer enter_warp/go_to_exit/walk_to/interact_at over explore when target is known. "
                f"Indoors -> NEVER call go_to_exit (use enter_warp). In dungeons, prefer unvisited warps (visits=0) over high-visit or dead_end warps. "
                f"ui_screen in (START_MENU, PARTY_MENU, BAG_MENU) -> press(B) to return to overworld. Unlocked overworld -> no advance_dialogue. "
                f"Blocker fossil/NPC/tree -> interact_at(x,y). Never enter PokemonCenter_2F or cooldown warps. "
                f"{grid_key}: P=you .=floor #=wall W=warp N=npc F=fossil o=item T=tree B=boulder. Never repeat failed_recent/loop_warning. JSON ONLY."
            )
            if config.BRIEF_MODE:
                user_payload = {
                    "state": compact_state,
                    "plan": compact_plan,
                    "recent_actions": recent_actions[-5:],
                    "stuck_counter": stuck_count,
                }
                if failed_tail:
                    user_payload["failed_recent"] = failed_tail
            else:
                user_payload = {
                    "progress_facts": facts,
                    "state": enrich_llm_state(state, map_memory),
                    "map_memory": map_memory,
                    "plan": compact_plan,
                    "recent_actions": recent_actions[-6:],
                    "stuck_counter": stuck_count,
                }

        if loop_warning:
            user_payload["loop_warning"] = loop_warning
        if user_hint:
            user_payload["hint"] = user_hint

        if config.BRIEF_MODE:
            exec_budget = max(400, config.EXECUTOR_PROMPT_BUDGET - 480)
            if _est_tokens(user_payload) > exec_budget and "state" in user_payload:
                user_payload["state"].pop("frontiers", None)
                user_payload["state"].pop("map_routes", None)
            if _est_tokens(user_payload) > exec_budget and "state" in user_payload:
                user_payload["state"].pop("npcs", None)
            if _est_tokens(user_payload) > exec_budget:
                user_payload["recent_actions"] = (recent_actions or [])[-3:]

        exec_temp = 0.45 if (stuck_count >= 2 or loop_warning) else 0.15
        return self._chat_json(
            model=self.executor_model,
            system_prompt=sys_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False),
            num_ctx=config.EXECUTOR_NUM_CTX,
            temperature=exec_temp,
            screenshot_path=screenshot_path,
            num_predict=120 if config.BRIEF_MODE else 1536,
        )
