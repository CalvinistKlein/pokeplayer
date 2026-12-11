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

from . import config
from .leafgreen_ram import GameState


@dataclass
class PlanState:
    milestone_id: str = "00_pallet_to_parcel"
    milestone_title: str = "New Game (Hugo/Clank), Starter & Oak's Parcel"
    objective: str = "Start game, pick a starter Pokemon from Prof. Oak, deliver Oak's Parcel."
    checklist: List[Dict[str, Any]] = field(default_factory=list)
    tactical_advice: str = "Press A through intro dialogs, pick a starter ball at (8,4), (9,4), or (10,4) from in front (y=5, facing UP)."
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


def _extract_json(text: str) -> Dict[str, Any]:
    """Robustly extract a JSON object even if a model adds markdown fences, control chars, or truncates."""
    text = text.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    def _try_parse(candidate: str) -> Optional[Dict[str, Any]]:
        for s in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                obj = json.loads(s, strict=False)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass
        return None

    parsed = _try_parse(text)
    if parsed is not None:
        return parsed

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = _try_parse(text[start:end + 1])
        if parsed is not None:
            return parsed

    # Salvage truncated JSON (e.g. cut off mid-checklist or mid-string)
    if start != -1:
        frag = text[start:]
        # Close unclosed string if needed, then close open [ and {
        in_str = False
        esc = False
        stack: List[str] = []
        for ch in frag:
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch in "{[":
                    stack.append("}" if ch == "{" else "]")
                elif ch in "}]" and stack and stack[-1] == ch:
                    stack.pop()
        repaired = frag + ('"' if in_str else "") + "".join(reversed(stack))
        parsed = _try_parse(repaired)
        if parsed is not None:
            return parsed

        # Regex salvage for planner fields if truncation happened inside a key/colon
        m_obj = re.search(r'"objective"\s*:\s*"([^"]+)"', frag)
        if m_obj:
            m_mid = re.search(r'"milestone_id"\s*:\s*"([^"]+)"', frag)
            m_adv = re.search(r'"tactical_advice"\s*:\s*"([^"]+)"', frag)
            tasks = re.findall(r'"task"\s*:\s*"([^"]+)"', frag)
            return {
                "milestone_id": m_mid.group(1) if m_mid else "",
                "objective": m_obj.group(1),
                "checklist": [{"task": t, "done": False} for t in tasks[:6]],
                "tactical_advice": m_adv.group(1) if m_adv else "",
            }

    raise ValueError(f"Could not parse JSON from model output: {text[:240]}")


def build_progress_facts(state: GameState) -> Dict[str, Any]:
    """Ground-truth progress booleans derived from RAM so models never hallucinate state."""
    has_parcel = any("parcel" in k.lower() for k in state.key_items)
    heal_keywords = ("potion", "fresh water", "soda pop", "lemonade", "moomoo", "berry", "antidote", "revive")
    has_healing = any(any(hk in b.lower() for hk in heal_keywords) for b in state.items_pocket)
    has_balls = any("ball" in b.lower() for b in state.bag_items)
    lead = None
    if state.party:
        p0 = state.party[0]
        lead = f"{p0.species} Lv.{p0.level} ({p0.hp}/{p0.max_hp} HP)"
    return {
        "in_game": state.in_game,
        "player_name": state.player_name or None,
        "rival_name": state.rival_name or None,
        "has_starter": len(state.party) > 0,
        "party_lead": lead,
        "party_levels": [
            {"slot": i + 1, "species": p.species, "level": p.level, "hp_pct": p.hp_pct}
            for i, p in enumerate(state.party)
        ],
        "active_battle_slot": state.active_battle_slot if state.in_battle else None,
        "party_needs_heal": any(p.hp_pct < 50 for p in state.party),
        "has_healing_items": has_healing,
        "has_poke_balls": has_balls,
        "has_oaks_parcel": has_parcel,
        "has_pokedex": state.has_pokedex,
        "key_items": state.key_items,
        "badges": state.badges,
        "badge_count": len(state.badges),
    }


def enrich_llm_state(state: GameState) -> Dict[str, Any]:
    """Return LLM state dict with explicit starter Poké Ball labels in Oak's Lab."""
    d = state.to_llm_dict()
    if (
        state.in_game
        and not state.in_battle
        and state.map_name == "PalletTown_ProfessorOaksLab"
        and len(state.party) == 0
        and "objects_and_npcs" in d
    ):
        ball_labels = {
            (8, 4): "Bulbasaur_Ball",
            (9, 4): "Squirtle_Ball",
            (10, 4): "Charmander_Ball",
        }
        for obj in d["objects_and_npcs"]:
            lbl = ball_labels.get((obj["x"], obj["y"]))
            if lbl:
                obj["label"] = lbl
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
        self.guide_chunks: List[Dict[str, str]] = []
        self._load_walkthrough(milestones_path)

    def _load_walkthrough(self, path: Path) -> None:
        if path.exists():
            self.walkthrough = json.loads(path.read_text(encoding="utf-8"))
            self.milestones = self.walkthrough.get("milestones", [])
            self.milestones_by_id = {m["id"]: m for m in self.milestones}
        chunks_path = path.parent / "guide_chunks.json"
        if chunks_path.exists():
            try:
                data = json.loads(chunks_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.guide_chunks = [c for c in data if isinstance(c, dict) and c.get("text")]
            except Exception:
                self.guide_chunks = []

    def lookup_guide_excerpts(self, state: GameState, milestone: Dict[str, Any], limit: int = 2) -> List[str]:
        """Return top matching PDF guide chunks for the current map and milestone."""
        if not self.guide_chunks:
            return []
        raw_terms = [state.map_name.replace("_", " ")]
        raw_terms.extend(str(loc) for loc in milestone.get("target_locations", []))
        raw_terms.append(str(milestone.get("title", "")))
        tokens = {
            w.lower()
            for term in raw_terms
            for w in re.findall(r"[A-Za-z0-9]{3,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", term))
            if w.lower() not in {"city", "town", "route", "floor", "the", "and", "with"}
        }
        if not tokens:
            return []
        scored = []
        for chunk in self.guide_chunks:
            txt_l = chunk["text"].lower()
            hits = sum(1 for tok in tokens if tok in txt_l)
            if hits > 0:
                scored.append((hits, chunk["text"]))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [txt for _, txt in scored[:limit]]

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
            "num_predict": 2048,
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
                    timeout=timeout_sec or config.OLLAMA_TIMEOUT_SEC,
                )
                resp.raise_for_status()
                body = resp.json()
                latency_ms = int((time.monotonic() - t0) * 1000)

                content = body.get("message", {}).get("content", "")
                eval_count = body.get("eval_count", 0) or 0
                eval_dur_ns = body.get("eval_duration", 0) or 0
                tps = (eval_count / (eval_dur_ns / 1e9)) if eval_dur_ns > 0 else 0.0

                parsed = _extract_json(content)
                return LLMResult(
                    model=model,
                    data=parsed,
                    latency_ms=latency_ms,
                    tokens_per_sec=round(tps, 1),
                    used_vision=used_vision,
                    raw_text=content,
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
    ) -> Tuple[PlanState, LLMResult]:
        """Call Strategist/Planner (gemma4:12b) with ground-truth progress_facts & map_memory."""
        milestone = self.select_milestone(state, current_plan.milestone_id)
        idx = self.milestones.index(milestone) if milestone in self.milestones else 0
        next_milestone = self.milestones[idx + 1]["id"] if idx + 1 < len(self.milestones) else milestone["id"]

        sys_prompt = (
            "You are the Strategist AI playing Pokemon LeafGreen (GBA). "
            "Maintain a precise short-term plan for the Executor AI using progress_facts, map_memory, and game_state.\n"
            "Rules:\n"
            "- Trust progress_facts 100%: if has_starter is true, starter selection is ALREADY DONE (do NOT ask to pick a starter again!). If has_oaks_parcel is true, go deliver it to Prof. Oak in Pallet Town. If has_pokedex is true, milestone 00_pallet_to_parcel is complete.\n"
            "- Break the current goal into 3-5 concrete micro-steps naming the EXACT tool to call next (e.g. enter_warp(x,y), go_to_exit('NORTH'), buy_items(item='pokeball', qty=5), interact_at(x,y), or explore(direction='WEST')) rather than vague multi-map prose.\n"
            "- NEVER re-enter a building you just exited (see map_memory.just_exited) unless your goal explicitly requires going back inside.\n"
            "- NEVER cite outdoor town coordinates while game_state.is_indoors is true! If inside the wrong building (e.g. Museum), your ONLY immediate step is enter_warp to exit back outside.\n"
            "- In Oak's Lab with has_starter == false: check game_state.objects for the starter Poke Balls at (8,4) Bulbasaur, (9,4) Squirtle, or (10,4) Charmander. If they are present, DO NOT leave Oak's Lab! Tell Executor to stand in front of the table (y=5) and call interact_at on one of (8,4), (9,4), or (10,4), confirm YES with A, and nickname ALL Pokemon on the fly after electrical components (e.g. 'Resistor', 'Capacitor', 'Inductor', 'Diode', 'Triode', 'Mosfet', 'Relay', 'Fuse', 'Coil', 'Varistor', 'Zener', 'Crystal'). If the Poke Balls are NOT in objects or interact_at fails repeatedly, you entered Oak's Lab before Oak's grass cutscene: exit south to PalletTown and use go_to_exit('NORTH') to step into the top-center tall grass so Prof. Oak brings you in.\n"
            "- User wants ONE of each species only (no duplicates!). Never catch a species already in party.\n"
            "- Train ALL caught party Pokemon evenly (not just the starter): check progress_facts.party_levels and instruct Executor to battle_switch lower-level healthy teammates into safe wild battles so they gain EXP and evolve.\n"
            "- HIGH PRIORITY TEAM BUILDING: User wants a FULL 6-Pokemon party! Whenever party_count < 6, progress_facts.has_poke_balls is false, and money >= 200, make buying Poke Balls at the nearest Poke Mart (ViridianCity_Mart or PewterCity_Mart via buy_items(item='pokeball', qty=5)) your immediate priority.\n"
            "- If you do not yet know where a building/person is in a town or cave, instruct Executor to use explore() or check known_doors_warps / reachable_exits.\n"
            "- Heal at Pokemon Center when lead HP < 50% (use_potion ONLY if progress_facts.has_healing_items is true; if false, go to a Pokemon Center instead of trying to use Potions!).\n"
            "- In any PokemonCenter_1F: Nurse Joy is behind the top-center counter on 1F. NEVER go to PokemonCenter_2F (2F is multiplayer-only with no healing)!\n"
            "- Check recent_actions and loop_warning: if the Executor is repeating a failed action or blocked warp, change your tactical_advice to an alternative route or goal.\n"
            "- On Route2 south of Viridian Forest: instruct Executor to enter Route2_ViridianForest_SouthEntrance (at (5,51)/(6,51)), NOT Route2_EastBuilding. If progress_facts.has_poke_balls is false, skip catching and focus on reaching Pewter City.\n"
            "- IMPORTANT: Route2_ViridianForest_SouthEntrance and Route2_ViridianForest_NorthEntrance are tiny GATEHOUSES, NOT Viridian Forest itself! Inside SouthEntrance, go through the NORTH warp to enter ViridianForest. Inside ViridianForest, there are NO border exits (NEVER call go_to_exit!); explore WEST and NORTH toward the far-northwest corner to find Route2_ViridianForest_NorthEntrance (do NOT re-enter SouthEntrance at (30,62)!). Inside NorthEntrance, go through the NORTH warp to reach Route2 -> PewterCity.\n"
            "- Keep checklist concise (3-5 short items) and tactical_advice/reasoning to 1-2 short sentences.\n"
            "- Respond ONLY with valid JSON:\n"
            '{"milestone_id": str, "objective": str, "checklist": [{"task": str, "done": bool}], '
            '"tactical_advice": str, "reasoning": str}'
        )

        user_payload = {
            "progress_facts": build_progress_facts(state),
            "game_state": enrich_llm_state(state),
            "map_memory": map_memory,
            "current_milestone": milestone,
            "next_milestone_id": next_milestone,
            "previous_plan": current_plan.to_dict(),
            "recent_events": recent_events[-16:],
            "recent_actions": (recent_actions or [])[-16:],
            "stuck_counter": stuck_count,
        }
        if loop_warning:
            user_payload["loop_warning"] = loop_warning
        if user_hint:
            user_payload["hint"] = user_hint
        excerpts = self.lookup_guide_excerpts(state, milestone)
        if excerpts:
            user_payload["guide_excerpt"] = excerpts

        planner_temp = 0.35 if (stuck_count >= 2 or loop_warning) else 0.15
        res = self._chat_json(
            model=self.planner_model,
            system_prompt=sys_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False),
            num_ctx=config.PLANNER_NUM_CTX,
            temperature=planner_temp,
            screenshot_path=screenshot_path,
        )

        if res.error:
            return current_plan, res

        mid = res.data.get("milestone_id", milestone["id"])
        if mid not in self.milestones_by_id:
            mid = milestone["id"]
        m_title = self.milestones_by_id.get(mid, {}).get("title", mid)

        raw_cl = res.data.get("checklist", current_plan.checklist)
        checklist = []
        if isinstance(raw_cl, list):
            for item in raw_cl[:8]:
                if isinstance(item, dict) and "task" in item:
                    checklist.append({"task": str(item["task"]), "done": bool(item.get("done", False))})
                elif isinstance(item, str):
                    checklist.append({"task": item, "done": False})

        new_plan = PlanState(
            milestone_id=mid,
            milestone_title=m_title,
            objective=str(res.data.get("objective", current_plan.objective)),
            checklist=checklist or current_plan.checklist,
            tactical_advice=str(res.data.get("tactical_advice", current_plan.tactical_advice)),
            reasoning=str(res.data.get("reasoning", "")),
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
    ) -> Tuple[PlanState, LLMResult]:
        """Run 30B MoE emergency strategist in CPU/RAM only (num_gpu=0, keep_alive=0) to break deep loops."""
        milestone = self.select_milestone(state, current_plan.milestone_id)
        sys_prompt = (
            "You are the Emergency Strategist AI (30B) playing Pokemon LeafGreen (GBA). "
            "The primary Planner/Executor are stuck in a loop. Diagnose why from recent_actions, map_memory, and progress_facts, "
            "and produce a decisive new PlanState with concrete tactical_advice that breaks the loop.\n"
            "Rules:\n"
            "- Never repeat the failing action in loop_warning or recent_actions.\n"
            "- Indoors maps have no border exits: use enter_warp(to=...), never go_to_exit.\n"
            "- In PokemonCenter_1F: heal with Nurse Joy behind the top-center counter; never go to PokemonCenter_2F.\n"
            "- Keep checklist concise (3-5 short items) and tactical_advice/reasoning to 1-2 short sentences.\n"
            "- Respond ONLY with valid JSON:\n"
            '{"milestone_id": str, "objective": str, "checklist": [{"task": str, "done": bool}], '
            '"tactical_advice": str, "reasoning": str}'
        )
        user_payload = {
            "progress_facts": build_progress_facts(state),
            "game_state": enrich_llm_state(state),
            "map_memory": map_memory,
            "current_milestone": milestone,
            "previous_plan": current_plan.to_dict(),
            "recent_events": recent_events[-12:],
            "recent_actions": recent_actions[-14:],
            "stuck_counter": stuck_count,
            "loop_warning": loop_warning,
        }
        res = self._chat_json(
            model=self.emergency_model,
            system_prompt=sys_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False),
            num_ctx=config.EMERGENCY_NUM_CTX,
            temperature=0.25,
            screenshot_path=None,
            num_gpu=0,
            keep_alive=0,
            timeout_sec=config.EMERGENCY_TIMEOUT_SEC,
        )
        if res.error:
            return current_plan, res

        mid = res.data.get("milestone_id", milestone["id"])
        if mid not in self.milestones_by_id:
            mid = milestone["id"]
        m_title = self.milestones_by_id.get(mid, {}).get("title", mid)
        raw_cl = res.data.get("checklist", current_plan.checklist)
        checklist = []
        if isinstance(raw_cl, list):
            for item in raw_cl[:8]:
                if isinstance(item, dict) and "task" in item:
                    checklist.append({"task": str(item["task"]), "done": bool(item.get("done", False))})
                elif isinstance(item, str):
                    checklist.append({"task": item, "done": False})
        new_plan = PlanState(
            milestone_id=mid,
            milestone_title=m_title,
            objective=str(res.data.get("objective", current_plan.objective)),
            checklist=checklist or current_plan.checklist,
            tactical_advice=str(res.data.get("tactical_advice", current_plan.tactical_advice)),
            reasoning=str(res.data.get("reasoning", "")),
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
    ) -> LLMResult:
        """Call Fast Executor (qwen3.5:4b) with high-level spatial/goal navigation tools."""
        sys_prompt = (
            "You are the Executor AI playing Pokemon LeafGreen (GBA). "
            "Pick ONE tool JSON object to execute the Planner's immediate task.\n"
            "Tools:\n"
            '1. {"tool":"go_to_exit","direction":"NORTH|SOUTH|EAST|WEST","reason":"..."} -- A* walk to town/route border exit (see border_exits / reachable_exits)\n'
            '2. {"tool":"enter_warp","x":16,"y":15,"to":"MapName","reason":"..."} -- A* walk to and enter a door/stairs/cave warp (see known_doors_warps)\n'
            '3. {"tool":"interact_at","x":9,"y":4,"reason":"..."} -- A* walk next to an NPC/PokeBall/sign at (x,y), face it, and press A\n'
            '4. {"tool":"explore","direction":"ANY|NORTH|SOUTH|EAST|WEST","reason":"..."} -- autonomously explore unvisited map areas, story_triggers, and signs\n'
            '5. {"tool":"walk_to","x":12,"y":1,"reason":"..."} -- full-map A* walk to (x,y) avoiding accidental doors\n'
            '6. {"tool":"advance_dialogue","times":3,"reason":"..."} -- ONLY when field_locked is true or mode is TITLE_OR_INTRO\n'
            '7. {"tool":"press","button":"A|B|START|UP|DOWN|LEFT|RIGHT","times":1,"reason":"..."} -- menu/prompt button press\n'
            '8. {"tool":"move","direction":"UP|DOWN|LEFT|RIGHT","steps":1,"reason":"..."} -- 1-2 tile fine step ONLY\n'
            '9. {"tool":"battle_move","slot":1,"reason":"..."} -- in BATTLE, use move slot 1..4 of active_battle_slot\n'
            '10. {"tool":"battle_catch","reason":"..."} -- in WILD battle, throw Poke Ball (ONLY if has_poke_balls is true and enemy species is NOT already in party!)\n'
            '11. {"tool":"battle_run","reason":"..."} -- in WILD battle, flee if unneeded or low HP\n'
            '12. {"tool":"battle_switch","slot":2,"reason":"..."} -- in BATTLE, switch to healthy party slot 2..6 (NEVER switch to active_battle_slot!)\n'
            '13. {"tool":"use_potion","slot":1,"reason":"..."} -- heal party slot 1..6 HP or Poison using Potion/Antidote from BAG (ONLY if progress_facts.has_healing_items is true!)\n'
            '14. {"tool":"heal_at_center","reason":"..."} -- inside PokemonCenter_1F, walk to Nurse Joy and complete full healing dialogue\n'
            '15. {"tool":"buy_items","item":"potion|antidote|pokeball","qty":4,"reason":"..."} -- inside a Poke Mart, talk to clerk and buy items\n'
            '16. {"tool":"enter_name","name":"Resistor","reason":"..."} -- ONLY when state.naming_screen != "NONE": PLAYER=configured player_name, RIVAL=configured rival_name, POKEMON=pick a unique electrical component on the fly (Resistor, Capacitor, Inductor, Diode, Triode, Mosfet, Relay, Fuse, Coil, Varistor, Zener, Solenoid, Crystal)!\n'
            '17. {"tool":"replan","reason":"..."} -- ask Strategist for a new plan\n'
            "Critical Rules:\n"
            "- In BATTLE (mode == 'BATTLE'): ONLY use battle_move, battle_catch, battle_switch, use_potion, battle_run, or press A/B! Check state.active_battle_slot — do NOT switch to the Pokemon already fighting!\n"
            "- Inside any *_Mart when party_count < 6 and progress_facts.has_poke_balls is false and money >= 200: call buy_items(item='pokeball', qty=5)!\n"
            "- If game_state.is_indoors is true and your goal is in another map/building: NEVER call go_to_exit or walk_to outdoor coords — use enter_warp(to=...) to exit the current building first!\n"
            "- If enemy is a wild Pokemon NOT already in party (no duplicate species!) and you have Poke Balls and party < 6, weaken it if full HP or throw battle_catch!\n"
            "- Train ALL caught Pokemon evenly (not just the starter): in safe wild battles, check progress_facts.party_levels and battle_switch to a healthy lower-level teammate (if not already active_battle_slot) so it gains EXP!\n"
            "- Check state.naming_screen FIRST: if PLAYER -> enter_name(player_name); if RIVAL -> enter_name(rival_name); if POKEMON -> enter_name('<ElectricalComponent>').\n"
            "- In OVERWORLD when field_locked is false: NEVER call advance_dialogue! Prefer high-level tools (go_to_exit, enter_warp, interact_at, walk_to, explore) over move.\n"
            "- When state.indoors is true: NEVER call go_to_exit! Indoors maps only exit via enter_warp(to=...).\n"
            "- In PokemonCenter_1F: NEVER enter PokemonCenter_2F! Call heal_at_center() to heal with Nurse Joy on 1F.\n"
            "- In Viridian Forest gatehouses (SouthEntrance / NorthEntrance): do NOT explore — immediately enter_warp(to='ViridianForest') in SouthEntrance or enter_warp(to='Route2') in NorthEntrance!\n"
            "- Inside ViridianForest: NEVER call go_to_exit (it has no border exits) and NEVER re-enter SouthEntrance at (30,62)! Use explore(direction='WEST') or explore(direction='NORTH') until Route2_ViridianForest_NorthEntrance is discovered in the northwest, then enter_warp into it.\n"
            "- NEVER call use_potion when progress_facts.has_healing_items is false!\n"
            "- NEVER re-enter a warp marked just_exited_cooldown: true!\n"
            "- If loop_warning is present: NEVER repeat the warned or blocked action; pick a different tool, direction, or explore().\n"
            "- If story_triggers / story_step_triggers exist and match your goal (e.g. Pallet Town north grass [12,1], or Oak's Lab rival trigger [6,8]), call walk_to on that trigger!\n"
            "- In Oak's Lab when has_starter is false: pick a starter ball at (8,4), (9,4), or (10,4) from in front of the table (y=5, facing UP) by calling interact_at(x,4). Do NOT try to exit Oak's Lab while the starter balls are on the table. When asked 'give a nickname?', press A (YES), then when naming_screen == 'POKEMON' call enter_name with an electrical component name.\n"
            "- In TITLE_OR_INTRO (when naming_screen == 'NONE'): press START or A through Title, Controls, NEW GAME, Boy, and NEW NAME.\n"
            "- Output ONLY valid JSON."
        )

        compact_plan = {
            "milestone": plan.milestone_title,
            "objective": plan.objective,
            "next_tasks": [c["task"] for c in plan.checklist if not c.get("done")][:3],
            "advice": plan.tactical_advice,
        }

        user_payload = {
            "progress_facts": build_progress_facts(state),
            "state": enrich_llm_state(state),
            "map_memory": map_memory,
            "plan": compact_plan,
            "recent_actions": recent_actions[-8:],
            "stuck_counter": stuck_count,
        }
        if loop_warning:
            user_payload["loop_warning"] = loop_warning
        if user_hint:
            user_payload["hint"] = user_hint

        exec_temp = 0.45 if (stuck_count >= 2 or loop_warning) else 0.1
        return self._chat_json(
            model=self.executor_model,
            system_prompt=sys_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False),
            num_ctx=config.EXECUTOR_NUM_CTX,
            temperature=exec_temp,
            screenshot_path=screenshot_path,
        )
