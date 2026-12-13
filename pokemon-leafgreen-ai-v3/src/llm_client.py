"""V3 Native Ollama GBNF JSON Schema Client & CognitiveRouterV3.

All 4 cognitive roles (Strategist, Tactical Executor, Battle Tactician, Recovery) run under
exact Ollama `format: <json_schema>` grammar-constrained decoding with pinned `num_ctx=20480`,
`keep_alive=-1`, `think=False`, and byte-identical static system prompts for max KV cache hits.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .action_schema import (
    RECOVERY_JSON_SCHEMA,
    STRATEGIST_JSON_SCHEMA,
    ActionRegistry,
    compile_battle_tactician_schema,
    compile_executor_schema,
)
from .battle_plan import BattlePlan
from .config import V3Config

STRATEGIST_SYSTEM_PROMPT = (
    "You are an autonomous Campaign Strategist exploring a Pokemon RPG world from scratch with Fog-of-War.\n"
    "Long-term objective: explore organically, build a balanced catching/leveling team, complete quests, earn 8 Gym Badges, and become Champion.\n"
    "Strict Rules:\n"
    "1. Start with ZERO assumed knowledge about unvisited places, buildings, NPCs, or plot events.\n"
    "2. Base every goal STRICTLY on observed data (`current_location`, `atlas_summary`, `pois_here`, `memory`, `party`, `bag`, `known_shops`, `seen_wild_by_map`, `recent_dialogues`).\n"
    "3. When `party_count == 0`: explore unseen frontiers, enter UNVISITED doors, read signs, and talk to people. Set `roster_plan` to null.\n"
    "4. When `party_count > 0`: actively build a diverse 4-6 Pokemon party! Buy Poke Balls at Marts (`known_shops`), hunt wild Pokemon in tall grass (`hunt_wild_pokemon`) to catch new species and level underleveled party members, swap combat/training lead (`set_party_lead`), heal at Pokemon Centers when injured/low PP, and use PC storage strategically.\n"
    "5. Keep notes lean and prune obsolete notes via `notebook_ops.remove`.\n"
    "6. Keep `analysis` concise (<=55 words)."
)

EXECUTOR_SYSTEM_PROMPT = (
    "You are the Tactical Executor AI exploring a Pokemon RPG world with Fog-of-War.\n"
    "Choose ONE legal action from `legal_actions` using symbolic `poi_id`s (never invent coordinates).\n"
    "Rules:\n"
    "- Keep `analysis` sharp and concise (<=30 words).\n"
    "- Menus/Prompts: Check where the ▶ cursor arrow ALREADY points. Press `A` to advance/confirm ▶, `B` to decline/exit/cancel topic lists, and arrows ONLY to move ▶.\n"
    "- Exploration: Prefer `explore_frontier`, UNVISITED `enter_door`, UNVISITED `cross_border`, `read_sign`, and `interact_poi`. Avoid `FULLY_EXPLORED_DEAD_END` rooms unless healing/shopping.\n"
    "- Leveling & Catching: When your goal is to train levels or catch wild Pokemon and `hunt_wild_pokemon` is legal, use it to patrol tall grass/caves!\n"
    "- Set `note` to null on routine steps; emit a concise note only for major clues, quests, or NPC roadblocks."
)

BATTLE_TACTICIAN_SYSTEM_PROMPT = (
    "You are the Battle Tactician AI playing Pokemon LeafGreen under strict fair play.\n"
    "You own 100% of battle strategy: attack choice, switching, healing items, catching wild Pokemon, and fleeing.\n"
    "Rules:\n"
    "- You see ONLY player-visible enemy info (active species/level/HP%/status, Pokeball counts, observed/remembered moves).\n"
    "- Catching: In WILD battles against a species you do not yet own (or a recruitment target) when you have Poke Balls, weaken safely (`safe_catch_chip`) or inflict status, then throw a Poke Ball (`battle_catch`)!\n"
    "- Training: If your lead is weak/underleveled, switch ONCE to a stronger carry so both split EXP.\n"
    "- Preserve HP and key counters against Trainers; account for speed, type effectiveness, and remembered Trainer intel.\n"
    "- Keep `analysis` concise (<=50 words)."
)

RECOVERY_SYSTEM_PROMPT = (
    "You are the Recovery Strategist AI for a Pokemon RPG agent whose progress budget elapsed or a cycle was detected.\n"
    "Diagnose the root cause from `recent_actions`, `active_failures`, `recent_dialogues`, `memory`, `pois_here`, and `goal_stack`.\n"
    "Pivot cleanly: pop dead goals, record NPC/door roadblocks as `obstacle` notes, prune stale notes, and direct exploration toward UNVISITED doors, unseen frontiers, unread signs, or wild grass leveling."
)


@dataclass
class LLMCallResult:
    ok: bool
    data: Dict[str, Any]
    raw_text: str
    error: str
    latency_ms: int
    tokens_per_sec: float
    model: str
    prompt_tokens: int
    truncated: bool


class OllamaClientV3:
    """Thread-safe Ollama HTTP client enforcing native GBNF JSON Schema `format`."""

    def __init__(self, config: V3Config) -> None:
        self.config = config
        self._session = requests.Session()

    def check_health(self) -> Tuple[bool, List[str], str]:
        for host in (self.config.ollama_host, self.config.ollama_fallback_host):
            if not host:
                continue
            try:
                r = self._session.get(f"{host.rstrip('/')}/api/tags", timeout=5)
                if r.status_code == 200:
                    models = [m.get("name", "") for m in r.json().get("models", [])]
                    return True, models, f"OK ({host})"
            except Exception:
                continue
        return False, [], f"Unreachable ({self.config.ollama_host})"

    def _log_metric(self, role: str, res: LLMCallResult) -> None:
        try:
            self.config.llm_metrics_path.parent.mkdir(parents=True, exist_ok=True)
            row = {
                "ts": time.time(),
                "role": role,
                "model": res.model,
                "latency_ms": res.latency_ms,
                "tokens_per_sec": round(res.tokens_per_sec, 2),
                "prompt_tokens": res.prompt_tokens,
                "num_ctx": self.config.ollama_num_ctx,
                "truncated": res.truncated,
                "ok": res.ok,
                "error": res.error[:120],
            }
            with self.config.llm_metrics_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def chat_structured(
        self,
        role: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        json_schema: Dict[str, Any],
        model: Optional[str] = None,
        num_predict: int = 384,
        temperature: float = 0.15,
        screenshot_path: Optional[Path] = None,
    ) -> LLMCallResult:
        target_model = model or self.config.primary_model
        user_msg: Dict[str, Any] = {
            "role": "user",
            "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":")),
        }
        if screenshot_path is not None and screenshot_path.exists():
            try:
                user_msg["images"] = [base64.b64encode(screenshot_path.read_bytes()).decode("ascii")]
            except OSError:
                pass

        body = {
            "model": target_model,
            "stream": False,
            "think": False,
            "keep_alive": -1,
            "format": json_schema,
            "messages": [
                {"role": "system", "content": system_prompt},
                user_msg,
            ],
            "options": {
                "num_ctx": self.config.ollama_num_ctx,
                "num_predict": num_predict,
                "temperature": temperature,
            },
        }

        t0 = time.perf_counter()
        last_err = ""
        for host in (self.config.ollama_host, self.config.ollama_fallback_host):
            if not host:
                continue
            try:
                r = self._session.post(
                    f"{host.rstrip('/')}/api/chat",
                    json=body,
                    timeout=self.config.ollama_timeout_sec,
                )
                ms = int((time.perf_counter() - t0) * 1000)
                if r.status_code != 200:
                    last_err = f"HTTP {r.status_code}: {r.text[:160]}"
                    continue
                resp = r.json()
                raw = str((resp.get("message") or {}).get("content") or "").strip()
                eval_count = int(resp.get("eval_count") or 0)
                eval_dur_ns = int(resp.get("eval_duration") or 0)
                tps = (eval_count / (eval_dur_ns / 1e9)) if eval_dur_ns > 0 else 0.0
                ptok = int(resp.get("prompt_eval_count") or 0)
                trunc = resp.get("done_reason") == "length"
                data = json.loads(raw) if raw else {}
                res = LLMCallResult(
                    ok=isinstance(data, dict) and bool(data),
                    data=data if isinstance(data, dict) else {},
                    raw_text=raw,
                    error="" if isinstance(data, dict) and data else f"Empty/invalid JSON: {raw[:140]}",
                    latency_ms=ms,
                    tokens_per_sec=round(tps, 1),
                    model=target_model,
                    prompt_tokens=ptok,
                    truncated=trunc,
                )
                self._log_metric(role, res)
                return res
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

        ms = int((time.perf_counter() - t0) * 1000)
        res = LLMCallResult(False, {}, "", last_err or "Ollama request failed", ms, 0.0, target_model, 0, False)
        self._log_metric(role, res)
        return res


class CognitiveRouterV3:
    """High-level V3 cognitive router compiling GBNF JSON Schemas per turn."""

    def __init__(self, client: OllamaClientV3, config: V3Config) -> None:
        self.client = client
        self.config = config

    def run_campaign_strategist(self, payload: Dict[str, Any]) -> LLMCallResult:
        return self.client.chat_structured(
            role="strategist",
            system_prompt=STRATEGIST_SYSTEM_PROMPT,
            user_payload=payload,
            json_schema=STRATEGIST_JSON_SCHEMA,
            model=self.config.primary_model,
            num_predict=self.config.strategist_num_predict,
            temperature=0.25,
        )

    def run_recovery_strategist(self, payload: Dict[str, Any]) -> LLMCallResult:
        return self.client.chat_structured(
            role="recovery",
            system_prompt=RECOVERY_SYSTEM_PROMPT,
            user_payload=payload,
            json_schema=RECOVERY_JSON_SCHEMA,
            model=self.config.primary_model,
            num_predict=getattr(self.config, "recovery_num_predict", 384),
            temperature=0.35,
        )

    def run_tactical_executor(
        self,
        payload: Dict[str, Any],
        registry: ActionRegistry,
        screenshot_path: Optional[Path] = None,
        temperature: float = 0.15,
    ) -> Tuple[Optional[Dict[str, Any]], LLMCallResult]:
        schema = compile_executor_schema(registry)
        full_payload = {**payload, "legal_actions": registry.to_prompt_list()}
        res = self.client.chat_structured(
            role="executor",
            system_prompt=EXECUTOR_SYSTEM_PROMPT,
            user_payload=full_payload,
            json_schema=schema,
            model=self.config.executor_model,
            num_predict=self.config.executor_num_predict,
            temperature=temperature,
            screenshot_path=screenshot_path,
        )
        if not res.ok:
            return None, res
        action = res.data.get("action")
        ok, why = registry.validate(action) if isinstance(action, dict) else (False, "Missing action object.")
        if ok:
            return action, res
        res.ok = False
        res.error = f"Validation rejected {action}: {why}"
        return None, res

    def run_battle_tactician(
        self,
        battle_id: str,
        payload: Dict[str, Any],
        registry: ActionRegistry,
        prev_plan: Optional[BattlePlan] = None,
    ) -> Tuple[Optional[BattlePlan], Optional[Dict[str, Any]], LLMCallResult]:
        schema = compile_battle_tactician_schema(registry)
        full_payload = {**payload, "legal_actions": registry.to_prompt_list()}
        res = self.client.chat_structured(
            role="battle_tactician",
            system_prompt=BATTLE_TACTICIAN_SYSTEM_PROMPT,
            user_payload=full_payload,
            json_schema=schema,
            model=self.config.primary_model,
            num_predict=self.config.battle_tactician_num_predict,
            temperature=0.2,
        )
        if not res.ok:
            return prev_plan, None, res

        action = res.data.get("action")
        ok, why = registry.validate(action) if isinstance(action, dict) else (False, "Missing action object.")
        plan = BattlePlan(
            battle_id=battle_id,
            revision=(prev_plan.revision + 1) if prev_plan else 1,
            goal=str(res.data.get("goal") or "win_conserving_hp"),
            thought_summary=str(res.data.get("analysis") or "")[:240],
            enemy_assessment=str(res.data.get("enemy_assessment") or "")[:180],
            turn_directive=str(res.data.get("turn_directive") or "")[:160],
            want_catch=bool(res.data.get("want_catch", False)),
            committed_move_slot=res.data.get("commit_move_slot"),
            commit_until=str(res.data.get("commit_until") or "once"),
            commit_turns_left=int(res.data.get("commit_max_turns") or 0),
        )
        if ok:
            return plan, action, res
        res.ok = False
        res.error = f"Battle validation rejected {action}: {why}"
        return plan, None, res
