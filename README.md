# PokePlayer — Pokémon LeafGreen AI

Autonomous Pokémon LeafGreen (`BPGE` Rev 1) player powered by an embedded **mGBA** (`libmgba.so.0.10.2`) emulator core, live GBA RAM decoding, deterministic battle/pathfinding subsystems, and dual **Ollama** LLM planning/execution.

---

## Architecture Overview

```text
roms/leafgreen.gba ─▶ EmbeddedMGBAClient (libmgba 0.10.2)
                           │
                           ▼ (live RAM + 60 fps framebuffer)
                    LeafGreenRAMReader (src/leafgreen_ram.py)
                           │
         ┌─────────────────┼─────────────────┐
         ▼                 ▼                 ▼
  Gen3BattleEngine    WorldMemory       RunJournal
  (deterministic      (Dijkstra/A*,     (milestones,
   battle engine)      warp memory)      failure TTLs)
         └─────────────────┼─────────────────┘
                           ▼
                    AgentWorker (src/agent_loop.py)
                           │
                           ▼ (when LLM needed)
                    OllamaBrain (src/ollama_brain.py)
                     ├─ Planner   (gemma4:12b)
                     ├─ Executor  (gemma4:12b)
                     └─ Emergency (gemma4:12b)
                           │
                           ▼
             Web Stream (:8780) / Control UI (:8770)
```

---

## Requirements

- **OS:** Linux (Ubuntu/Debian or Alpine X11)
- **Emulator Library:** `libmgba0.10t64` / `libmgba.so.0.10.2`
- **Python 3.10+** with packages in [`requirements.txt`](requirements.txt):
  - `PyQt6`, `requests`, `Pillow`
- **ROM (not included):** Pokémon LeafGreen (USA/Europe Rev 1, `BPGE`, SHA-1 `7862c67bdecbe21d1d69ce082ce34327e1c6ed5e`) placed at `roms/leafgreen.gba`
- **Ollama Server:** Accessible over LAN/local (default `http://10.42.1.233:11434`) with `gemma4:12b` pulled

---

## Quick Start

1. **Install system & Python dependencies:**
   ```bash
   ./setup.sh
   ```
2. **Add your ROM (excluded from Git):**
   ```bash
   cp /path/to/leafgreen_rev1.gba roms/leafgreen.gba
   ```
3. **Run headless web stream mode (primary):**
   ```bash
   ./webstream.sh
   ```
   Open `http://127.0.0.1:8780/` in a browser.
   - Render-only / paused agent mode:
     ```bash
     WEB_STREAM_PAUSED=1 ./webstream.sh
     ```
   - Fullscreen Firefox kiosk mode on X11:
     ```bash
     ./stream_kiosk.sh
     ```
4. **Alternative modes:**
   - Desktop HUD (`PyQt6` window): `python3 run.py` or `./launch.sh`
   - Stream view entrypoint: `python3 stream.py`

---

## Configuration

Defaults live in [`src/config.py`](src/config.py) and can be overridden via environment variables or `state/runtime_config.json`:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `OLLAMA_HOST` | `http://10.42.1.233:11434` | Primary Ollama server URL |
| `OLLAMA_FALLBACK_HOST` | `http://10.42.1.233:11434` | Fallback Ollama server URL |
| `PLANNER_MODEL` | `gemma4:12b` | Strategist/planner model |
| `EXECUTOR_MODEL` | `gemma4:12b` | Spatial/tool executor model |
| `EMERGENCY_MODEL` | `gemma4:12b` | Stuck-recovery model |
| `WEB_STREAM_PORT` | `8780` | Web stream HTTP port |
| `WEB_UI_PORT` | `8770` | Control/journal UI HTTP port |
| `PLANNER_PROMPT_BUDGET` | `2600` | Token budget for planner briefs |
| `EXECUTOR_PROMPT_BUDGET` | `2200` | Token budget for executor prompts |

---

## Web Endpoints

- **Stream UI (`:8780`, [`src/web_stream.py`](src/web_stream.py)):**
  - `GET /`, `/frame.png`, `/state.json`, `/monitors`, `/sprite/<id>`
  - `POST /takeover` (`{"on": true|false}`), `POST /key` (`{"key": "A", "down": true|false}`), `POST /monitor`
- **Control / Journal UI (`:8770`, [`src/web_ui.py`](src/web_ui.py)):**
  - `GET /`, `/api/state`, `/api/monitors`, `/api/screen.png`, `/api/journal`
  - `POST /api/plan`, `/api/nudge`, `/api/settings`, `/api/control`, `/api/takeover`, `/api/key`, `/api/monitor`

---

## Testing & Validation

```bash
python3 -m py_compile src/*.py
python3 -m unittest discover -s tests -v
```

---

## Project Documentation

- [`AGENTS.md`](AGENTS.md) — Operational runbook, remote host workflow, and agent rules
- [`CODE_QUALITY.md`](CODE_QUALITY.md) — Static metrics, architectural strengths, code smells, and refactoring roadmap
- [`CODE_QUALITY_REPORT.html`](CODE_QUALITY_REPORT.html) — Visual executive summary &amp; code quality report
- [`DECISION_LOG.md`](DECISION_LOG.md) — Engineering ADRs &amp; runtime agent decision log structure
- [`NOTES.md`](NOTES.md) — Hardware & architectural continuity notes
- [`walkthrough/WALKTHROUGH.md`](walkthrough/WALKTHROUGH.md) — Game progression milestones & pitfalls
