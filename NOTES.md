# Pokemon LeafGreen AI — Architecture & Continuity Notes

## Hardware & Runtime
- **Tabletop Host (`HugoTablet`):** Surface Go 1st Gen (`1800x1200`), Ubuntu 24.04 X11 (`DISPLAY=:0`), embedded `libmgba.so.0.10.2` in single fullscreen PyQt6 window (`src/hud.py`, `src/embedded_mgba.py`).
- **Inference Host (`thinkbox`):** Remote Quadro P5000 (16 GB VRAM) at `http://thinkbox:11434` running `gemma4:12b` (Strategist/Planner) and `qwen3.5:4b` (Fast Executor).
- **Naming Conventions:** Player = `Hugo`, Rival = `Clank`, Starter = `Squirtle` (`(9,4)` middle Poké Ball in Oak's Lab), Pokémon nicknames = **Star Wars alien species** (`Nautolan`, `Quarren`, `Gungan`, `MonCala`, `Wookiee`, `Rodian`, `Twilek`, `Togruta`, `Zabrak`, `Ithorian`, `Jawa`, `Ewok`, `Chiss`, `KelDor`, etc.).
- **ROM:** `roms/leafgreen.gba` (`BPGE` USA/Europe Rev 1, SHA-1 `7862c67bdecbe21d1d69ce082ce34327e1c6ed5e`), symbol map `pokeleafgreen_rev1.sym`.

## Key Architectural Decisions
1. **Persistent Spatial World Memory (`src/world_memory.py` -> `state/world_memory.json`):**
   - Tracks per-map visited tiles, `% explored`, verified door/stair warps, border connections, read signposts, NPC interactions, and door-bounce cooldowns.
   - Prevents immediate door re-entry after exiting buildings and provides BFS frontier exploration targets so the agent learns town/route layouts autonomously.
2. **RAM Ground Truth (`src/leafgreen_ram.py` & `src/gen3_charset.py`):**
   - Reads SaveBlock1/2, `gMapHeader` (`MapLayout` dimensions, `MapEvents` warps/signs/active script triggers, `MapConnections` border exits), `gBagPockets` Key Items, Pokedex flag, party/enemy structs, and live `VMap` collision/ledge grid.
   - Suppresses stale `gStringVar4` dialogue when `field_locked` is false.
   - Full-map A* (`max_steps=120`) avoids stepping onto non-target warp tiles and supports one-way ledge jumps.
3. **High-Level Goal Tools & Event-Driven Replanning (`src/ollama_brain.py` & `src/agent_loop.py`):**
   - Executor (`qwen3.5:4b`) uses spatial tools (`go_to_exit`, `enter_warp`, `interact_at`, `explore`, `walk_to`) instead of myopic 2-tile steps.
   - Planner (`gemma4:12b`) triggers immediately on map, party, key-item, Pokedex, badge, or battle transitions, receiving explicit `progress_facts` and `map_memory`.
