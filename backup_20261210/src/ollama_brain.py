"""Dual-model remote Ollama client: Strategist/Planner (12B) + Fast Executor (4B)."""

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
    for w in (snap.get("warps") or [])[:6]:
        wx, wy = w.get("x"), w.get("y")
        w_val = float(_get_w(f"enter_warp({wx},{wy}", cur_map)) if callable(_get_w) else 0.0
        if w.get("just_exited_cooldown"):
            w_val += 30.0
        tag = f"[w={int(w_val)} AVOID]" if w_val >= 10.0 else ""
        cd = "[CD]" if w.get("just_exited_cooldown") else ""
        door_scored.append((w_val, f"{w.get('to', '?')}({wx},{wy}){cd}{tag}"))
    door_scored.sort(key=lambda x: x[0])
    doors = [label for _, label in door_scored]

    j_obj = getattr(journal, "objective", "") if journal is not None else ""
    j_since = int(getattr(journal, "objective_set_step", 0)) if journal is not None else 0
    j_att = int(getattr(journal, "objective_attempts", 0)) if journal is not None else 0
    j_done = list(getattr(journal, "done", []) or []) if journal is not None else []
    j_hist = str(getattr(journal, "history_summary", "") or "") if journal is not None else ""
    j_fail = list(getattr(journal, "failed", []) or []) if journal is not None else []
    j_notes = list(getattr(journal, "notes", []) or []) if journal is not None else []

    brief: Dict[str, Any] = {
        "goal": subgoal_ctx.get("ultimate_goal", ""),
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
        "location": {
            "map": snap.get("map_name") if snap.get("in_game") else "Title / Intro",
            "pos": snap.get("pos", [0, 0]),
            "indoors": snap.get("indoors", False),
            "field_locked": snap.get("field_locked", False),
            "exits": exits,
            "doors": doors,
        },
        "done_recent": j_done[-8:],
        "history": j_hist,
        "failed_recent": [
            {"what": f.get("what"), "map": f.get("map")} for f in j_fail[-6:]
        ],
        "notes": j_notes[-5:],
        "trigger": trigger,
    }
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

    # Reserve ~220 tokens for system prompt overhead when enforcing total prompt budget
    payload_budget = max(400, budget - 240)
    if _est_tokens(brief) > payload_budget:
        brief.pop("notes", None)
    if _est_tokens(brief) > payload_budget:
        brief.pop("history", None)
    if _est_tokens(brief) > payload_budget and "done_recent" in brief:
        brief["done_recent"] = brief["done_recent"][-4:]
    if _est_tokens(brief) > payload_budget and "location" in brief:
        brief["location"]["doors"] = brief["location"].get("doors", [])[:3]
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
    """Separate long-term Gym goal from the single immediate sub-goal for the current map/state."""
    badges = len(state.badges)
    m_title = milestone.get("title", milestone.get("id", "Next Gym"))
    ultimate_goal = f"Level every party Pokemon to at least Lv.20 AND beat all 8 Kanto Gyms + Elite Four ({badges}/8 badges). Current Milestone: {m_title}."
    catching_allowed = bool(facts.get("has_poke_balls")) and len(state.party) < 6

    if not state.in_game:
        return {
            "ultimate_goal": ultimate_goal,
            "active_subgoal": "Complete Title/Oak Intro, enter Player & Rival names, and load into PlayersHouse_2F.",
            "catching_allowed": False,
        }

    mname = state.map_name
    needs_heal = bool(facts.get("party_needs_heal")) or bool(facts.get("lead_needs_pp"))
    is_town = any(t in mname for t in ("City", "Town")) and not state.is_indoors
    is_center = "PokemonCenter_1F" in mname

    if is_center and needs_heal:
        sub = "Heal party with Nurse Joy using heal_at_center(), then exit south to town."
    elif is_center:
        sub = "Party is healthy: exit PokemonCenter_1F via enter_warp(to=town) and head toward the next route or Gym."
    elif mname == "PalletTown_PlayersHouse_2F":
        sub = "Walk to the stairs at the top-right of the bedroom, then go down to 1F."
    elif mname == "PalletTown_PlayersHouse_1F":
        sub = "Walk south out the front door into Pallet Town (go_to_exit(direction='SOUTH'))."
    elif mname == "PalletTown_ProfessorOaksLab":
        if not state.party:
            sub = ("Stand next to Oak's table and call interact_at(9,4) to take the MIDDLE ball = Squirtle "
                   "(8,4)=Bulbasaur, (10,4)=Charmander. Do NOT walk_to(9,4): the table tile is solid and "
                   "the move is rejected. Then say YES to the nickname and name it an electrical "
                   "component (Resistor/Capacitor/Inductor).")
        elif not bool(facts.get("has_pokedex")):
            sub = ("Prof. Oak stands by the table at the NORTH end of the lab (y <= 4). Walk north and "
                   "interact with him to hand over Oak's Parcel and receive the Pokedex and 5 Poke Balls. "
                   "Do NOT interact with (11,10): that tile is empty and the press does nothing.")
        else:
            sub = "Leave the lab (go_to_exit(direction='SOUTH')) and head north to Route 1."
    elif mname == "PalletTown":
        if not state.party:
            sub = "Walk north into the tall grass above Pallet Town so Prof. Oak calls you to his lab."
        elif not bool(facts.get("has_pokedex")):
            sub = ("Enter PalletTown_ProfessorOaksLab (southeast building) and talk to Oak to deliver "
                   "Oak's Parcel." if bool(facts.get("has_oaks_parcel")) else
                   "Enter Viridian City's Poke Mart (east side, blue roof) to collect Oak's Parcel.")
        else:
            sub = "Walk north onto Route 1 toward Viridian City."
    elif is_town and needs_heal and "PalletTown" not in mname:
        sub = f"Heal party first at {mname}_PokemonCenter_1F using enter_warp(to='PokemonCenter')."
    elif "SouthEntrance" in mname and "ViridianForest" in mname:
        sub = "Walk through the NORTH warp (enter_warp(to='ViridianForest')) — do not linger in the gatehouse."
    elif "NorthEntrance" in mname and "ViridianForest" in mname:
        sub = "Walk through the NORTH warp (enter_warp(to='Route2')) toward Pewter City."
    elif mname == "Route2":
        if state.y < 30:
            sub = "You are on NORTH Route 2 right below Pewter City! Call go_to_exit(direction='NORTH') to enter Pewter City — do NOT go south!"
        else:
            sub = "Walk north to enter_warp(to='Route2_ViridianForest_SouthEntrance') to enter Viridian Forest -> Pewter City."
    elif mname == "ViridianForest":
        if catching_allowed:
            sub = "Call enter_warp(x=5, y=9, to='Route2_ViridianForest_NorthEntrance') to exit Viridian Forest north (A* already knows the route); catch a Pikachu if encountered along the way."
        else:
            sub = "NO Poke Balls: skip catching! Call enter_warp(x=5, y=9, to='Route2_ViridianForest_NorthEntrance') directly — A* already knows the path to the exit!"
    elif mname == "PewterCity" and badges == 0:
        lead_lv = state.party[0].level if state.party else 1
        min_lv = min((p.level for p in state.party), default=1)
        if needs_heal:
            sub = "Heal at PewterCity_PokemonCenter_1F first."
        elif lead_lv < 15 or min_lv < 10:
            sub = (
                f"Not strong enough for Brock yet (lead Lv.{lead_lv}, lowest teammate Lv.{min_lv}). "
                "Go south to Route 2 / Viridian Forest and train until lead is Lv.15+ and all teammates are Lv.10+."
            )
        else:
            sub = "Enter PewterCity_Gym (enter_warp(to='PewterCity_Gym')) and defeat Brock for the Boulder Badge (#1)."
    elif "Gym" in mname:
        sub = "Walk toward the Gym Leader, defeat trainers/Leader, and earn the Gym Badge."
    elif mname == "MtMoon_1F":
        sub = (
            "Walk west then north on MtMoon_1F to the northwest ladder enter_warp(x=5, y=6, to='MtMoon_B1F'). "
            "Do NOT take (31, 16) or exit at (18, 37)."
        )
    elif mname == "MtMoon_B1F":
        if state.x >= 35 and state.y <= 12:
            sub = "Exit MtMoon_B1F to Route 4 East using enter_warp(x=45, y=4, to='Route4')."
        elif state.x <= 28 and state.y <= 15:
            sub = "Follow the MtMoon_B1F northwest tunnel to the ladder enter_warp(x=17, y=5, to='MtMoon_B2F')."
        else:
            sub = (
                "Dead-end eastern MtMoon_B1F chamber: return up to MtMoon_1F via enter_warp(x=43, y=21, to='MtMoon_1F'), "
                "then walk west and north to the northwest ladder (5, 6)."
            )
    elif mname == "MtMoon_B2F":
        if state.x <= 22 and state.y >= 24:
            sub = "Dead-end MtMoon_B2F room: return up via enter_warp(x=17, y=31, to='MtMoon_B1F'), then take (43, 21) to MtMoon_1F."
        else:
            sub = (
                "In MtMoon_B2F: head east/north, defeat Super Nerd, pick a fossil, and take the northwest ladder "
                "enter_warp(x=5, y=10, to='MtMoon_B1F') toward the Route 4 exit."
            )
    elif mname == "Route4":
        if state.x < 40:
            sub = "Heal at Route4_PokemonCenter_1F if needed, then enter Mt. Moon via enter_warp(to='MtMoon_1F')."
        else:
            sub = "Jump one-way ledges east across Route 4 into Cerulean City using go_to_exit(direction='EAST')."
    else:
        steps = milestone.get("steps", [])
        sub = steps[0] if steps else m_title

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

        # Vision gating for Planner: only send screenshot on Title/Intro, stuck >= 3, or dialogue prompt
        dlow = (state.dialogue or "").lower()
        has_prompt = "?" in (state.dialogue or "") or "nickname" in dlow
        planner_shot = screenshot_path if (not state.in_game or stuck_count >= 3 or has_prompt) else None

        if config.BRIEF_MODE:
            sys_prompt = (
                "You are the Strategist for Pokemon LeafGreen. You see a fresh brief each call; it is the ONLY truth.\n"
                "Keep current_objective unless it is done or blocked, or milestone_step clearly requires the next step. "
                "Never retry anything in failed_recent. If catching_allowed is false, never plan catching.\n"
                "Return ONLY JSON: "
                '{"objective_status":"continue|done|blocked","objective":str,'
                '"checklist":[{"task":str,"done":bool}],"tactical_advice":str,"note":str}'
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
                num_predict=400,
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
                "You are the Emergency Strategist for Pokemon LeafGreen. The agent is stuck in a loop. "
                "Inspect failed_recent, recent_actions, and loop_warning, mark blocked objectives as blocked, "
                "and output concrete tactical_advice to escape immediately.\n"
                "Rules: Indoors has no border exits (use enter_warp). Never enter PokemonCenter_2F.\n"
                "Return ONLY JSON: "
                '{"objective_status":"blocked|continue","objective":str,'
                '"checklist":[{"task":str,"done":bool}],"tactical_advice":str,"note":str}'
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
            num_predict=450 if config.BRIEF_MODE else 600,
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
    ) -> LLMResult:
        """Call Fast Executor with compact deduplicated state & active task."""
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
                "active_subgoal": subgoal_ctx["active_subgoal"],
                "objective": plan.objective,
                "catching_allowed": subgoal_ctx["catching_allowed"],
            }
            if first_undone:
                compact_plan["current_step"] = first_undone
            if plan.tactical_advice:
                compact_plan["advice"] = plan.tactical_advice[:200]
            failed_tail = [
                f.get("what") for f in (getattr(journal, "failed", []) or [])[-3:]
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
                "You are the Battle Executor AI for Pokemon LeafGreen (GBA). Pick ONE battle tool JSON object.\n"
                "Tools:\n"
                '1. {"tool":"battle_move","slot":1,"reason":"..."} -- attack using move slot 1..4\n'
                '2. {"tool":"battle_catch","reason":"..."} -- throw Poke Ball (ONLY in WILD when want_catch/catching_allowed is true!)\n'
                '3. {"tool":"battle_switch","slot":2,"reason":"..."} -- switch to party slot 1..6\n'
                '4. {"tool":"use_potion","slot":1,"reason":"..."} -- heal HP/Poison (ONLY if healing item in bag!)\n'
                '5. {"tool":"battle_run","reason":"..."} -- flee WILD battle\n'
                '6. {"tool":"press","button":"A|B","times":1,"reason":"..."} -- confirm battle prompt if needed\n'
                "Rules:\n"
                "- NEVER attempt battle_catch when catching_allowed is false (0 Poke Balls)!\n"
                "- Check active_slot and enemy type/HP. Output ONLY valid JSON."
            )
            if config.BRIEF_MODE:
                user_payload: Dict[str, Any] = {
                    "battle": compact_state,
                    "plan": compact_plan,
                    "recent_actions": recent_actions[-4:],
                    "stuck_counter": stuck_count,
                }
            else:
                battle_state = {
                    "mode": "BATTLE",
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
        else:
            grid_key = "local_map_9x9" if config.BRIEF_MODE else "map_memory.local_map_13x13"
            sys_prompt = (
                "You are the Overworld Executor AI for Pokemon LeafGreen (GBA). Pick ONE tool JSON object for plan.active_subgoal.\n"
                "Tools:\n"
                '1. {"tool":"go_to_exit","direction":"NORTH|SOUTH|EAST|WEST","reason":"..."} -- A* walk to outdoor border exit\n'
                '2. {"tool":"enter_warp","x":5,"y":9,"to":"MapName","reason":"..."} -- A* walk to and enter door/stairs/cave warp\n'
                '3. {"tool":"interact_at","x":9,"y":4,"reason":"..."} -- walk next to NPC/object/sign at (x,y), face it, press A\n'
                '4. {"tool":"explore","direction":"ANY|NORTH|SOUTH|EAST|WEST","reason":"..."} -- explore unvisited map frontiers\n'
                '5. {"tool":"walk_to","x":12,"y":1,"reason":"..."} -- A* walk to (x,y) avoiding doors\n'
                '6. {"tool":"advance_dialogue","times":3,"reason":"..."} -- ONLY when field_locked is true or mode is TITLE_OR_INTRO\n'
                '7. {"tool":"press","button":"A|B|START|UP|DOWN|LEFT|RIGHT","times":1,"reason":"..."} -- menu/prompt press\n'
                '8. {"tool":"move","direction":"UP|DOWN|LEFT|RIGHT","steps":1,"reason":"..."} -- 1-2 tile fine step\n'
                '9. {"tool":"use_potion","slot":1,"reason":"..."} -- heal HP/Poison (ONLY if healing item in bag!)\n'
                '10. {"tool":"heal_at_center","reason":"..."} -- inside PokemonCenter_1F, heal at Nurse Joy\n'
                '11. {"tool":"buy_items","item":"potion|antidote|pokeball","qty":4,"reason":"..."} -- inside Poke Mart, buy items\n'
                '12. {"tool":"enter_name","name":"Resistor","reason":"..."} -- ONLY when naming_screen != "NONE"\n'
                '13. {"tool":"replan","reason":"..."} -- ask Strategist for new plan\n'
                "Rules:\n"
                "- Focus strictly on plan.active_subgoal and plan.objective!\n"
                "- When indoors is true: NEVER call go_to_exit! Use enter_warp(to=...).\n"
                "- When field_locked is false in OVERWORLD: NEVER call advance_dialogue.\n"
                "- NEVER re-enter a warp marked just_exited_cooldown: true or listed in failed_recent.\n"
                "- In PokemonCenter_1F: NEVER enter 2F; use heal_at_center().\n"
                f"- {grid_key} is an ASCII crop centred on you: P=you, .=floor, #=wall, W=warp/door, N=npc. Never target a # tile.\n"
                "- If loop_warning is present: NEVER repeat the warned action.\n"
                "- Output ONLY valid JSON."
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
            exec_budget = max(400, config.EXECUTOR_PROMPT_BUDGET - 420)
            if _est_tokens(user_payload) > exec_budget and "state" in user_payload:
                user_payload["state"].pop("npcs", None)
                user_payload["state"].pop("frontiers", None)
            if _est_tokens(user_payload) > exec_budget:
                user_payload["recent_actions"] = (recent_actions or [])[-3:]

        exec_temp = 0.45 if (stuck_count >= 2 or loop_warning) else 0.1
        return self._chat_json(
            model=self.executor_model,
            system_prompt=sys_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False),
            num_ctx=config.EXECUTOR_NUM_CTX,
            temperature=exec_temp,
            screenshot_path=screenshot_path,
            num_predict=256 if config.BRIEF_MODE else 1536,
        )
