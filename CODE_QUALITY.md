# Code Quality Analysis & Maintenance Guide

This document provides an objective code quality audit of `pokeplayer` (`src/`, `tests/`, `scripts/`) for both **human maintainers** and **AI coding agents**.

---

## 1. Static Module Metrics

Measured across `src/` (10,854 LOC) and `tests/` (1,367 LOC) — 40/40 unit tests passing (`python3 -m unittest discover -s tests -v`):

| Module | LOC | Broad `except Exception` | Largest Functions / Methods | Primary Responsibility |
| :--- | ---: | ---: | :--- | :--- |
| [`src/agent_loop.py`](src/agent_loop.py) | 2,820 | 12 | `_execute_tool` (863L), `_run_iteration` (768L), `_validate_action` (112L) | Main agent loop, battle/UI dispatch, tool execution |
| [`src/leafgreen_ram.py`](src/leafgreen_ram.py) | 1,181 | 3 | `read_state` (439L), `find_path` (125L), `render_hud_html` (51L) | GBA RAM decoding, A* pathfinder, HUD HTML helper |
| [`src/ollama_brain.py`](src/ollama_brain.py) | 1,021 | 2 | `run_executor` (176L), `run_planner` (156L), `build_planner_brief` (143L) | Dual-model Ollama client, prompt compaction, metrics |
| [`src/web_ui.py`](src/web_ui.py) | 979 | 5 | `do_POST` (86L), `do_GET` (36L) | Control/journal HTTP server + inline web UI |
| [`src/hud.py`](src/hud.py) | 878 | 4 | `__init__` (274L), `on_state` (50L) | PyQt6 desktop HUD window |
| [`src/web_stream.py`](src/web_stream.py) | 820 | 11 | `move_kiosk` (65L), `push_chat` (44L), `refresh_status` (39L) | Headless emulator runner, HTTP stream, X11 kiosk |
| [`src/world_memory.py`](src/world_memory.py) | 687 | 1 | `find_frontiers_and_targets` (197L), `find_map_routes` (152L) | Persistent tile/warp/edge graph & Dijkstra routing |
| [`src/run_journal.py`](src/run_journal.py) | 538 | 0 | `record_transition` (136L), `apply_planner_result` (51L) | Event journal, objective commitments, failure TTLs |
| [`src/state_snapshot.py`](src/state_snapshot.py) | 381 | 0 | `compact_for_llm` (130L), `build_snapshot_dict` (96L) | RAM snapshot serialization & LLM payload compaction |
| [`src/gen3_battle.py`](src/gen3_battle.py) | 338 | 0 | `build_battle_advisory` (68L), `expected_damage` (52L) | Deterministic Gen 3 type/damage battle engine |
| [`src/embedded_mgba.py`](src/embedded_mgba.py) | 313 | 0 | `_init_core` (56L), `__init__` (45L) | `ctypes` wrapper around `libmgba.so.0.10.2` |
| [`src/gen3_charset.py`](src/gen3_charset.py) | 285 | 1 | `__init__` (50L), `read_map_signs_and_triggers` (33L) | Gen 3 character encoding & ROM table reader |
| [`src/stream_view.py`](src/stream_view.py) | 269 | 1 | `__init__` (92L) | Standalone stream viewer UI |
| [`src/mgba_client.py`](src/mgba_client.py) | 145 | 1 | `_send_cmd` (16L) | Legacy TCP client for `lua/mgba_bridge.lua` |
| [`src/config.py`](src/config.py) | 61 | 0 | — | Central config paths, ports, models, budgets |

---

## 2. Architectural Strengths

- **Deterministic-first gating:** Battles ([`gen3_battle.py`](src/gen3_battle.py)), world routing ([`world_memory.py`](src/world_memory.py)), and RAM-verified UI recovery run deterministically before invoking LLMs.
- **Strict prompt-budget enforcement:** [`build_planner_brief`](src/ollama_brain.py) and [`compact_for_llm`](src/state_snapshot.py) keep token payloads bounded and logged to `state/llm_metrics.jsonl`.
- **Strong regression guardrails in tests:** `tests/` explicitly asserts critical invariants (no hardcoded decision bypasses, start-menu A-press deadlock prevention, battle switch ping-pong rejection, atomic saves, TTL expiry on blocked edges).

---

## 3. Identified Technical Debt & Code Smells

1. **Monolithic God Methods (`src/agent_loop.py`):**
   - `_execute_tool` (863 LOC) and `_run_iteration` (768 LOC) account for ~58% of `agent_loop.py`.
   - High cognitive load and risk of unintended side effects when editing movement, battle, or planner logic.
2. **Mixed Concerns (`src/leafgreen_ram.py`, `src/web_stream.py`, `src/web_ui.py`):**
   - `leafgreen_ram.py` includes `render_hud_html()` (HTML generation inside the RAM decoder).
   - `web_stream.py` mixes `QTimer` emulator ticking, HTTP request handling, `wmctrl` X11 subprocess calls, and inline HTML/JS.
3. **Broad Exception Handling (41 occurrences across `src/`):**
   - `agent_loop.py` (12) and `web_stream.py` (11) catch `Exception` broadly, which can mask real bugs or stall `run_log.jsonl` updates when an unhandled error occurs before logging.
4. **Backup & Legacy Artifacts in Repository:**
   - Snapshot folders/files (`backup_20261210/`, `src.bak.1796330927/`, `run.py.bak.1796330927`, `src/agent_loop.py.bak`, `src/run_journal.py.bak`) duplicate older versions of `src/`.
   - Legacy Lua TCP bridge ([`src/mgba_client.py`](src/mgba_client.py), [`lua/mgba_bridge.lua`](lua/mgba_bridge.lua)) remains alongside [`src/embedded_mgba.py`](src/embedded_mgba.py).
5. **Hardcoded LAN Defaults (`src/config.py`, `scripts/discord_dm_update.py`):**
   - `src/config.py` defaults `OLLAMA_HOST` to `http://10.42.1.233:11434` (overridable via env / `state/runtime_config.json`).
   - `scripts/discord_dm_update.py` hardcodes `/home/calvin/pokemon-leafgreen-ai` and `/home/calvin/.hermes/.env`.

---

## 4. Safe Refactoring Roadmap (For Users & Agents)

1. **Always validate before restarting:**
   ```bash
   python3 -m py_compile src/*.py && python3 -m unittest discover -s tests -v
   ```
2. **Preserve `eres` guard invariant in `agent_loop.py`:** Non-LLM steps set `eres = None`; never read `eres` attributes without a `None` check.
3. **Incremental decomposition targets:**
   - Extract `_execute_tool` branches into a dispatch table (`tool_name -> handler_fn`) grouped by spatial movement, warp/exit, interaction, and menu/party tools.
   - Move `LeafGreenRAMReader.render_hud_html` into `hud.py` / `web_ui.py` once callers are updated.
   - Replace silent `except Exception` blocks in `web_stream.py` and `agent_loop.py` with targeted exceptions + structured stderr logging.
   - Archive or remove `*.bak` / `backup_20261210/` / `src.bak.*` once Git history is the source of truth.
