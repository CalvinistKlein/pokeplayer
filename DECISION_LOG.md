# Decision Log — PokePlayer

Tracks both **(1) Engineering & Packaging Decisions** and **(2) Runtime Agent Decision Logging** in `pokeplayer`.

---

## 1. Engineering & Repository Decisions

| ID | Date | Decision | Rationale | Alternatives Rejected |
| :--- | :--- | :--- | :--- | :--- |
| **ADR-001** | 2026-12-03 | Use embedded `libmgba.so.0.10.2` via `ctypes` (`src/embedded_mgba.py`) as primary emulator core | Zero IPC socket overhead, direct 60 fps framebuffer + deterministic RAM reads in one process | Legacy TCP Lua bridge (`lua/mgba_bridge.lua` + `src/mgba_client.py`) |
| **ADR-002** | 2026-12-05 | Gate battles, pathfinding, and menu recovery deterministically before calling LLMs | Prevents LLM latency/hallucinations on tactical Gen 3 damage math and A* navigation | Pure LLM-per-frame control |
| **ADR-003** | 2026-12-09 | Enforce strict prompt-token budgets (`PLANNER_PROMPT_BUDGET=2600`, `EXECUTOR_PROMPT_BUDGET=2200`) + Caveman compression (`skills/caveman/SKILL.md`) | Keeps `gemma4:12b` prefill fast within `num_ctx=20480` on remote LAN Ollama | Unbounded JSON state dumps |
| **ADR-004** | 2026-12-11 | Exclude ROMs (`*.gba`), saves (`*.sav`), savestates (`*.ss1*`), `.kiosk-profile/`, and runtime logs (`state/run_log*.jsonl`, `state/llm_metrics*.jsonl`) from Git | Copyright/legal compliance (ROM), security (`.kiosk-profile/` cookies/credentials, 246 MB), and repo size | Committing full runtime directory |
| **ADR-005** | 2026-12-11 | Document code-quality hotspots (`CODE_QUALITY.md`, `CODE_QUALITY_REPORT.html`, inline `# CODE QUALITY:` comments) without altering live runtime logic | Preserves running agent stability on `10.42.1.67` and keeps all 40/40 unit tests green while guiding future refactors | Immediate large-scale split of `src/agent_loop.py` (2,836 LOC) |

---

## 2. Runtime Agent Decision Log Architecture

During live execution, the AI writes structured decision records across three files in `state/`:

| File | Scope | Key Fields |
| :--- | :--- | :--- |
| [`state/plan_state.json`](state/plan_state.json) | Active strategic plan (updated on transitions or every 14 steps) | `milestone_id`, `objective`, `checklist`, `tactical_advice`, `reasoning`, `updated_at` |
| [`state/journal.json`](state/journal.json) | Persistent run memory & failure deduplication (`RunJournal`) | `done[]`, `history_summary`, `failed[]` (with TTL), `objective_attempts` |
| `state/run_log.jsonl` *(ignored in Git)* | Per-step action & reasoning log (rotated at `RUN_LOG_MAX_BYTES=5000000`) | `ts`, `step`, `map`, `pos`, `explored_pct`, `action` (`tool`, `reason`), `summary`, `tps`, `ms`, `vision` |

### Latest Observed Runtime Snapshot (`10.42.1.67`)
- **Milestone:** `02_mt_moon_to_cerulean` (*Route 3, Mt. Moon & Cerulean City*)
- **Objective:** `Reach Cerulean City Pokemon Center`
- **Last Planner Reasoning:** `"Blocked by wall at B2F. Use B1F door to exit."`
- **Recent Step (`#633` at `MtMoon_B2F [38, 14]`, 85% explored):** `move(UP x1) [blocked]` — `"Current path blocked by wall. Move North to reach exit warp."`
