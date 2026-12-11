# AGENTS.md — Pokemon LeafGreen AI

## 1. Environment & Hosts
- **Local workspace**: `/home/calvin/Documents/pokemon` (control/documentation folder only — contains no Python source code).
- **Remote runtime host**: `freegeek@10.42.1.67` (`FreeGeek-Hallway`)
  - **Project directory**: `/home/freegeek/Desktop/pokemon-leafgreen-ai` (**no git repo** — back up edited files before major changes, e.g., `cp src/file.py src/file.py.bak`).
  - **ROM**: `roms/leafgreen.gba` (`BPGE` Rev 1), symbol table `pokeleafgreen_rev1.sym`.
- **Remote Ollama host**: `http://10.42.1.233:11434` (separate machine from `10.42.1.67`).
  - **Models** (defaults in `webstream.sh` / `src/config.py`): `PLANNER_MODEL=gemma4:12b`, `EXECUTOR_MODEL=gemma4:12b`, `EMERGENCY_MODEL=gemma4:12b`, `num_ctx=20480`.
- **Web endpoints**:
  - Stream / kiosk UI: `http://10.42.1.67:8780/` (`WEB_STREAM_PORT`, primary headless mode via `webstream.sh`).
  - Control / Journal UI (when enabled): `http://10.42.1.67:8770/` (`WEB_UI_PORT`).

## 2. How the Program Works
1. **Entrypoint (`webstream.py` / `webstream.sh`)**:
   - Launches `src/web_stream.py` (`run_web_stream()` -> `Streamer`), which loads `roms/leafgreen.gba` + `state/autosave.ss1` into `EmbeddedMGBAClient`, ticks the emulator at ~60 fps (`QTimer` every 16 ms), starts `AgentWorker` (`src/agent_loop.py`) in a background thread, and serves the live stream + status + chat UI on `:8780`.
   - `stream_kiosk.sh` ensures `webstream.sh` is running, positions Firefox on the target monitor (`state/kiosk_monitor.txt` / `wmctrl`), and opens `http://127.0.0.1:8780/?kiosk=1` in kiosk mode.
2. **Main Agent Loop (`src/agent_loop.py` — `AgentWorker._run_iteration()`)**:
   - Reads live GBA RAM ground truth via `src/leafgreen_ram.py` (map header, coordinates, warps, border exits, triggers, NPCs, party, enemy, bag, key items, Pokedex, badges, dialogue, collision/ledge grid).
   - Writes `state/game_snapshot.json` via `src/state_snapshot.py`.
   - Runs deterministic/tactical subsystems **before** falling back to LLM calls (on these non-LLM paths, `eres` is not created/`None`):
     - **Battles**: `src/gen3_battle.py` (`Gen3BattleEngine`) evaluates type effectiveness, damage, switching, and stuck-battle recovery.
     - **World memory & pathfinding**: `src/world_memory.py` (`WorldMemory` -> `state/world_memory.json`) tracks visited tiles, `% explored`, warps, door-bounce cooldowns, and weighted Dijkstra/A* routing.
     - **Run journal**: `src/run_journal.py` (`RunJournal` -> `state/journal.json`) tracks transitions, objective commitments, and failure weights/TTL.
   - **LLM Planning & Execution (`src/ollama_brain.py` — `OllamaBrain`)**:
     - **Planner** (`gemma4:12b`): updates `state/plan_state.json` on map/party/badge/key-item/battle transitions, every `PLANNER_EVERY_N_STEPS` (14), or backstop `PLANNER_BACKSTOP_STEPS` (40).
     - **Executor** (`gemma4:12b`): selects high-level spatial/interaction tools (`walk_to`, `enter_warp`, `go_to_exit`, `interact_at`, `explore`, `advance_dialogue`, etc.).
     - **Emergency planner** (`gemma4:12b`): triggers after `EMERGENCY_STUCK_STEPS` (5) stuck steps.
   - **Logging & Autosave**: appends to `state/run_log.jsonl` (`_append_run_log`), writes `state/autosave.ss1` on progress transitions or every `AUTOSAVE_EVERY_N_STEPS` (12), and sleeps `EXECUTOR_INTERVAL_SEC` (0.45s).
3. **Web UIs & Manual Control**:
   - `src/web_stream.py` (`:8780`): `GET /`, `/frame.png`, `/state.json`, `/monitors`, `/sprite/<id>`; `POST /takeover` (`{"on": true|false}`), `POST /key` (`{"key": "A", "down": true|false}`), `POST /monitor` (`{"name": "..."}`).
   - `src/web_ui.py` (`:8770`): `GET /`, `/api/state`, `/api/monitors`, `/api/screen.png`, `/api/journal`; `POST /api/plan`, `/api/nudge`, `/api/settings`, `/api/control`, `/api/takeover`, `/api/key`, `/api/monitor`.
   - Start render-only without agent actions: `WEB_STREAM_PAUSED=1 ./webstream.sh`.
4. **Configuration (`src/config.py`)**:
   - Holds paths, Ollama host/models/context sizes, loop intervals (`EXECUTOR_INTERVAL_SEC=0.45`), prompt budgets (`PLANNER_PROMPT_BUDGET=2500`, `EXECUTOR_PROMPT_BUDGET=1800`), and `RUN_LOG_MAX_BYTES=5000000`.

## 3. State & Log Files (`~/Desktop/pokemon-leafgreen-ai/state/`)
- `game_snapshot.json`: current live RAM snapshot (map, pos, party, enemy, dialogue, warps, frontiers).
- `plan_state.json`: active planner goal, subtasks, tactical advice, and reasoning.
- `run_log.jsonl`: per-step action/summary/TPS log.
- `llm_metrics.jsonl`: per-call LLM token counts, context size, truncation, vision flag, latency.
- `webstream.log`: stdout/stderr and any unhandled `AgentWorker` exceptions.
- `world_memory.json`: persistent tile/warp/edge/exploration memory.
- `journal.json`: event journal, failures, and objective weights.
- `autosave.ss1` / `autosave.ss1.bak`: latest emulator savestate and backup (loaded on `webstream.py` startup).
- `runtime_config.json`: runtime overrides; `kiosk_monitor.txt`: target X11 monitor for Firefox kiosk.

## 4. Operational Gotchas
- **All code edits target `10.42.1.67`**: never edit only local `/home/calvin/Documents/pokemon`; edit files in `freegeek@10.42.1.67:~/Desktop/pokemon-leafgreen-ai` via `ssh`/`scp`.
- **Stalled `run_log.jsonl` vs advancing `game_snapshot.json`**: if `game_snapshot.json` `step` increases while `run_log.jsonl` and `llm_metrics.jsonl` stop updating, `AgentWorker._run_iteration()` is throwing an exception before `_append_run_log` — check `state/webstream.log`.
- **Non-LLM steps have `eres=None`**: battle and deterministic handlers skip `brain.run_executor()`, so any post-step code in `src/agent_loop.py` must guard `eres` before reading its attributes.
- **SSH backgrounding & `pkill`**: always pass `DISPLAY=:0` and `< /dev/null` with `nohup` over SSH so SSH does not hang on open FDs; use `pkill -f '[w]ebstream.py'` so `pkill` does not match its own shell command.

## 5. Remote Operations (`freegeek@10.42.1.67`)

### Check-In
```bash
# Running processes
ssh freegeek@10.42.1.67 "ps -ef | grep -E 'webstream|firefox|stream_kiosk' | grep -v grep"

# Live state, plan, recent steps, and stderr log
ssh freegeek@10.42.1.67 "cd ~/Desktop/pokemon-leafgreen-ai && cat state/game_snapshot.json && echo '---' && cat state/plan_state.json && echo '---' && tail -n 10 state/run_log.jsonl && echo '---' && tail -n 20 state/webstream.log"

# LLM token/latency metrics
ssh freegeek@10.42.1.67 "cd ~/Desktop/pokemon-leafgreen-ai && tail -n 15 state/llm_metrics.jsonl"
```

### Validate Before Restart
```bash
ssh freegeek@10.42.1.67 "cd ~/Desktop/pokemon-leafgreen-ai && python3 -m py_compile src/*.py && python3 -m unittest discover -s tests -v"
```

### Restart `webstream.sh` (keeps Firefox kiosk on `:8780`)
```bash
ssh freegeek@10.42.1.67 "pkill -f '[w]ebstream.py' || true; sleep 0.5; cd ~/Desktop/pokemon-leafgreen-ai && DISPLAY=:0 nohup ./webstream.sh > state/webstream.log 2>&1 < /dev/null &"
```

### Verify Startup
```bash
ssh freegeek@10.42.1.67 "curl -sf -m 2 http://127.0.0.1:8780/ >/dev/null && ps -ef | grep webstream.py | grep -v grep"
```

### Launch Full Kiosk (only if Firefox kiosk is not running)
```bash
ssh freegeek@10.42.1.67 "cd ~/Desktop/pokemon-leafgreen-ai && DISPLAY=:0 nohup ./stream_kiosk.sh >/dev/null 2>&1 < /dev/null &"
```

### Restore Backup Savestate (if softlocked)
```bash
ssh freegeek@10.42.1.67 "pkill -f '[w]ebstream.py' || true; sleep 0.5; cd ~/Desktop/pokemon-leafgreen-ai && cp state/autosave.ss1.bak state/autosave.ss1 && DISPLAY=:0 nohup ./webstream.sh > state/webstream.log 2>&1 < /dev/null &"
```

## 6. Code Quality & Documentation References
- **User Guide**: [README.md](README.md) — setup, ROM placement, runtime modes, env vars, and endpoints.
- **Code Quality Audit**: [CODE_QUALITY.md](CODE_QUALITY.md) — static LOC/complexity metrics, broad-exception hotspots (`src/agent_loop.py`, `src/web_stream.py`), mixed-concern notes (`src/leafgreen_ram.py`), and safe refactoring roadmap.
- **Inline Markers**: Key hotspots carry `# CODE QUALITY:` comments in `src/agent_loop.py`, `src/leafgreen_ram.py`, `src/ollama_brain.py`, `src/web_stream.py`, and `src/config.py`. Always keep `python3 -m py_compile src/*.py && python3 -m unittest discover -s tests -v` green after any edit.
