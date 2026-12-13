# Pokemon LeafGreen Autonomous AI V3 — Complete From-Scratch Engineering Blueprint

> [!NOTE]
> This document is a **complete, self-contained specification** for building the Pokemon LeafGreen (GBA, BPGE Rev 1) Autonomous AI V3 **from scratch** with zero dependency on V1/V2 code. Every hardware timing constant, Gen 3 RAM/ROM invariant, cognitive schema, loop-elimination proof, interface contract, and empirically discovered failure mode is specified below.

---

## 1. Mission, Non-Negotiable Invariants & Runtime Environment

### 1.1 Autonomy & Fair-Play Invariants
1. **Zero Hardcoded Gameplay**: No hardcoded battle triggers, forced moves, starter choices, nicknames, or walkthrough scripts. The LLM owns 100% of goals, exploration, battle planning, catching, leveling, move learning, party lead selection, and 14-box PC curation.
2. **Blind-Start Discovery (Zero Spoilers)**: Never inject Kanto walkthrough DAGs or unvisited town/NPC hints into any LLM prompt. Every goal must be grounded strictly in observed maps, signs, dialogues, shops, wild sightings, and memory notes.
3. **Strict Fair Play**: Never read or expose unrevealed enemy bench species/levels/moves, raw enemy HP/stats/IVs/EVs, or unprocced abilities/items. Expose only player-visible active enemy info (species, level, HP%, status, stat stage shifts, volatiles, Poké Ball HUD counts) plus persistent observed rematch memory (`TrainerIntel`).
4. **Strict Fog-of-War (`15x10` GBA Viewport)**: Only observe tiles, warps, signs, and objects inside the live `240x160` screen (`[x-7..x+7] x [y-4..y+5]`), permanently retained once seen.
5. **Indefinite Autonomous Operation & Measurable Progress**: Main loop MUST survive unexpected step exceptions without killing the 60 FPS emulator ticker or `:8780` lobby stream, and MUST continuously make measurable progress (exploring, catching, leveling, shopping, healing, quests, badges).

### 1.2 Target Hardware, ROM & LLM Setup
| Component | Specification |
|---|---|
| **ROM** | Pokemon LeafGreen USA Rev 1 (`BPGE`, `roms/leafgreen.gba`, 16 MB) |
| **Symbols** | `pokeleafgreen_rev1.sym` (decompilation symbol table for exact EWRAM/IWRAM/ROM addresses) |
| **Map Registry** | `data/map_groups.json` (maps `(map_group, map_num)` -> canonical Gen 3 map name) |
| **Emulator** | Embedded `libmgba.so.0.10.x` via `ctypes` (`EmulatorBus` protocol; 240x160 RGBA framebuffer) |
| **Pacing** | Real-time **1x (`60 FPS`)** on a dedicated ticker thread + **15 FPS** PNG `FrameCache` (every 4th frame) |
| **LLM Server** | Pinned LAN Ollama (`http://10.42.1.233:11435`, Ollama `>= 0.40.21`, Quadro P5000 16 GB VRAM) |
| **Model & Context** | Single resident model `gemma4:12b`, **`num_ctx: 20480`** (MUST stay identical across every call to avoid VRAM KV-cache reloads), `keep_alive: -1`, `think: False`, native **GBNF JSON Schema** (`format: <json_schema>`) |
| **Web Front-Ends** | Port `:8780` = verbatim lobby display kiosk stream (`STREAM_PAGE`, `/frame.png`, `/state.json`, `/sprite/<id>`, `/monitors`, `/takeover`); Port `:8770` = strictly read-only Observer (`CONTROL_PAGE`, `/api/state`, `/api/screen.png`, `/api/minimap.png?mode=kanto|current`, `/api/history`, `/api/notebook`, HTTP `403` on all `POST`) |

---

## 2. Complete Root-Cause Postmortem of All 15 Observed Failures (V1 -> V3)

Every bug below occurred in live LeafGreen runs and MUST be structurally prevented in a clean from-scratch V3 build:

| # | Symptom Observed Live | Root Cause | Mandatory From-Scratch V3 Prevention |
|---|---|---|---|
| 1 | **Boy/Girl intro `DOWN` x31 loop** | Prompt ambiguity + no visual frame-diff when RAM stayed static | Luminance pixel-diff (`>= 40` px) + per-state button masking + directional press cap (`>= 4`) |
| 2 | **Starter House `2F <-> 1F` stairs loop + Oak spoilers** | `KantoDAG` fed spoilers on turn 1; `map_num` flip reset stall counter; landing stairs looked `UNVISITED` | Zero-spoiler prompts + causal return-warp linking on landing tile + `D(s)` excluding `map_id` |
| 3 | **Dummy warp `(5,8)` infinite probe** | GBA footstep counters (`vars_u16[32..79]`) mutated every step, faking `durable_progress` | `D(s)` hashes ONLY story scene vars `vars_u16[80:160]` + permanent `dead_warps` set (`visits==0` only) |
| 4 | **`PalletTown` permanent `NORTH` ban + `Executor failed` spam** | Penalty decay floored working edges `>= 45`; 12B model wrapped args in `"schema":{...}` or invented alias keys | Separate `dead_warps` from working edge penalties (capped `<= 30`); **native Ollama GBNF JSON Schema** (`format: <schema>`) |
| 5 | **Viridian Old Man misidentified as physical wall** | `walk_step` checked arrival before `after.field_locked`; movement macros didn't drain NPC dialogue | Prioritize `after.field_locked` BEFORE arrival in `walk_step`; drain all non-choice scripted dialogue into `recent_dialogues` |
| 6 | **Viridian Old Man `(22,12) <-> (22,36)` macro cycle** | Coord-event trigger tile `(22,11)` stayed `walkable=True` in atlas, keeping northern frontiers advertised | Seal `ConditionalBlocker` trigger tiles in `solid_coords` on hit #1; auto-reopen when `story_sig` changes |
| 7 | **Stale `FieldNotebook` notes crowding context** | Flat 12-slot list rarely pruned old town notes | **3-Tier Hierarchical Memory**: auto-archiving Scratchpad (max 5), Open Quests/Obstacles (max 8), World Knowledge Base |
| 8 | **Overnight Viridian City stall (0 buildings entered in 1,774 steps)** | Gen 3 animated outdoor building doors (Pokemon Center, Mart, Gym, Houses) have `collision=1` (`walkable=False`) on the door tile itself | Mark `is_warp` tiles adjacent to reachable walkable doorsteps as **terminal reachable warps** in BFS & A* (never expanding BFS through closed doors) + doorstep push + 120-frame warp settlement |
| 9 | **Viridian School Blackboard `"Which topic do you want to read?"` loop** | Intermediate `"SLP"` page cleared screen no-op counts; duplicate `advance_dialogue` + `press(A)` tools | Single deduplicated `press` tool on locked prompts + **persistent `state_effect_counts[bucket][effect]`** that NEVER clears on intermediate non-progress screens (only on `D(s)` advance), always keeping `BTN:B` unmasked in-game |
| 10 | **Pre-game `OAK_INTRO` masked `BTN:A` and spammed `BTN:B`** | `record_step` incremented `b_counts["BTN:A"]` BEFORE checking pre-game `visual_changed` | When `not pre_state.in_game` and (`visual_changed` or bucket changed), clear `state_effect_counts[bucket]` and return immediately without masking; allow masking `BTN:B` pre-game |
| 11 | **No tool to grind levels or hunt wild Pokemon on mapped routes** | Once a route had `0 unseen_frontiers`, only `cross_border` remained | First-class **`hunt_wild_pokemon`** tool patrolling reachable `is_tall_grass` / cave floor / surfable water up to 32 steps until `in_battle` |
| 12 | **Oak's Lab: bot stood 2 tiles from Poké Ball table pressing `A` into air** | `find_adjacent_path` mixed `dist=2` counter tiles into the same candidate pool as `dist=1` tiles | Strictly search `dist=1` cardinal tiles FIRST; fall back to `dist=2` ONLY when zero `dist=1` tiles are reachable (solid counters like Nurse Joy / Mart clerk) |
| 13 | **Oak's Lab: 4-frame turn failed to face starter Poké Balls; `interact_poi` didn't seal Oak pushback** | `hold_frames=4` gated on stale `st.facing` failed perpendicular turns in Gen 3; `interact_poi`/`read_sign` returned `made_progress=True` on `FIELD_LOCKED` | **Unconditional 10-frame turn (`hold_frames=10, release_frames=6`)** in `_face_and_tap_a` and door/heal/shop interactions; drain dialogue and seal `ConditionalBlocker` on `FIELD_LOCKED` in ALL walking macros |
| 14 | **Recovery pivot left overworld permanently stranded on fallback `press`** | `on_recovery_pivot()` cleared streak counters but left `"OW"` buckets masked in `state_effect_counts` | Clear all `"OW"` buckets on Recovery pivot (keeping `"MENU"` buckets); never mask all `interact_poi` objects if no other spatial tools remain |
| 15 | **Cross-module contract drift crashes (`visible_warps` tuple `.x`, `undefeated_trainers_in_map`, `TrainerIntel.find_mon` / `observed_party` / `trainer_items_used`)** | Reusing V2 modules alongside rewritten V3 modules without shared typed contracts or full battle+overworld integration tests | **Clean-room unified dataclasses/Protocols** (Section 3) + mandatory static typecheck (`mypy`) + full end-to-end Overworld + Trainer Battle + Wild Battle + Shop + PC integration tests before deployment |

---

## 3. Clean-Room Module Architecture & Exact Data Contracts

Build the entire codebase cleanly under `pokemon-leafgreen-ai-v3/` with zero V1/V2 legacy aliases or mismatched attribute names:

```text
pokemon-leafgreen-ai-v3/
├── run_v3.py                  # Resilient CLI launcher, 60 FPS ticker thread, exception-guarded step loop
├── webstream_v3.sh            # Launches run_v3.py on :8780 (lobby) & :8770 (read-only observer)
├── stream_kiosk_v3.sh         # Launches Firefox kiosk on DISPLAY=:0 -> http://127.0.0.1:8780/?kiosk=1
├── data/map_groups.json       # Gen 3 FRLG (group, num) -> map_name lookup
├── src/
│   ├── config.py              # V3Config (paths, Ollama P5000 settings, 60 FPS timing, viewport bounds)
│   ├── contracts.py           # Shared immutable dataclasses & Protocols (single source of truth!)
│   ├── emulator.py            # EmbeddedMGBAClient (libmgba 0.10.x ctypes) + EmulatorBus Protocol
│   ├── symbols.py             # SymbolRegistry (pokeleafgreen_rev1.sym loader + Gen 3 SB1/SB2 offsets)
│   ├── charset.py             # Gen 3 FRLG text codec (with variable-length 0xFC control codes)
│   ├── rom_ref.py             # ROM tables: species, base stats, growth rates, moves, types, TM/HM masks, evos
│   ├── ram_decoder.py         # FairPlayRAMDecoder (strict 15x10 Fog-of-War + fair-play battle boundary)
│   ├── frame_driver.py        # Condition-driven 1x FrameDriver (16f walk, 1-press ledge, async overlap)
│   ├── menu_fsms.py           # RAM-verified FSMs: Party, Bag, Heal, Shop, MoveLearn, PC (14 boxes), Battle, Naming
│   ├── semantic_atlas.py      # Fog-of-War SemanticAtlas, terminal animated doors, ConditionalBlockers, POIs
│   ├── memory_v3.py           # 3-Tier Hierarchical Memory + Fair-Play TrainerIntel + Shop/Wild Knowledge Base
│   ├── cycle_engine.py        # Unified State-Graph Cycle & Progress Budget Engine
│   ├── action_schema.py       # Dynamic ActionRegistry & Native Ollama GBNF JSON Schema Compiler
│   ├── battle_advisor.py      # Fair-play speed/threat/type/catch-odds math using TrainerIntel contract
│   ├── battle_plan.py         # BattlePlan + BattleDiffWatcher (dynamic plan revision triggers)
│   ├── goal_stack.py          # 4-level GoalStack + RosterPlan + ROM-grounded team analytics
│   ├── llm_client.py          # OllamaClientV3 (GBNF format=<schema>) + CognitiveRouterV3 (4 roles)
│   ├── executor_v3.py         # Symbolic POI ActionExecutorV3 (10f turns, hunt_wild_pokemon, async walk overlap)
│   ├── engine_v3.py           # AgentEngineV3 orchestrator
│   ├── progression_dag.py     # Read-only KantoDAG telemetry (UI only — NEVER passed to LLM!)
│   └── web_server.py          # Verbatim :8780 lobby STREAM_PAGE + :8770 read-only Observer & KantoMinimap
└── tests/
    ├── fake_emulator.py
    ├── test_gbnf_action_schema.py
    ├── test_cycle_engine.py
    ├── test_semantic_atlas.py
    ├── test_memory_and_battle_v3.py
    ├── test_end_to_end_engine_v3.py   # Full Overworld + Trainer Battle + Wild Battle + Shop + PC!
    └── test_web_ui_compat.py
```

### 3.1 Critical Shared Contracts (`src/contracts.py` / `src/memory_v3.py` / `src/ram_decoder.py`)
To eliminate Contract Drift (Bug #15) permanently, define ONE canonical contract per domain object:

1. **`GameState` (from `ram_decoder.py`)**:
   - `visible_warps: List[Tuple[int, int]]` — ALWAYS `(x, y)` int tuples.
   - `visible_signs: List[Tuple[int, int]]` — ALWAYS `(x, y)` int tuples.
   - `viewport_tiles: List[ViewportTile]` — uses `is_warp_tile: bool`, `walkable: bool`, `elevation: int`, `ledge_dir: Optional[str]`, `is_water: bool`, `is_tall_grass: bool`, `spin_dir: Optional[str]`, `is_hole: bool`.
   - `visible_objects: List[VisibleObject]` — `object_id: int`, `x: int`, `y: int`, `facing: str`, `gfx_id: int`, `kind: str` (`npc | item_ball | cut_tree | rock | boulder | fossil | snorlax`).
   - `shop_items: List[Tuple[int, str]]` — live `(item_id, name)` from `sShopData` when `ui_screen == "BUY_MENU"`.
2. **`TrainerIntel` & `ObservedEnemyMon` (used by BOTH `memory_v3.py` AND `battle_advisor.py`)**:
   - `ObservedEnemyMon`: `species: str`, `level: int`, `moves_observed: List[str]`, `ability_observed: Optional[str]`, `held_item_observed: Optional[str]`, `to_dict()`, `from_dict()`.
   - `TrainerIntel`:
     - Canonical fields: `trainer_key: str`, `map_name: str`, `total_balls_seen: int`, `observed_party: List[ObservedEnemyMon]`, `trainer_items_used: List[str]`, `attempts: int`, `losses: int`, `wins: int`, `last_loss_summary: str`.
     - Required methods:
       - `find_mon(species: str) -> Optional[ObservedEnemyMon]` (case-insensitive lookup used by `FairPlayBattleAdvisor`)
       - `get_or_add_mon(species: str, level: int) -> ObservedEnemyMon`
       - `to_dict()` / `from_dict()`
   - `MemoryV3`:
     - Required methods: `start_trainer_encounter(...)`, `ingest_battle_observation(...)`, `finish_trainer_encounter(...)`, `undefeated_trainers_in_map(map_name: str) -> List[Dict[str, Any]]`, `recent_losses(limit=3)`, `record_wild_sighting(map_name, species)`, `record_shop_stock(map_name, items)`, `record_dialogue(map_name, text, pos)`, `record_event(text)`, `record_failure(step, map_name, tool, reason)`, `active_failures(current_step, max_age_steps=12, limit=5)`.

---

## 4. Gen 3 LeafGreen (BPGE Rev 1) Hardware, RAM & Metatile Reference

### 4.1 Key RAM / SaveBlock Offsets & Metatile Behaviors
- **SaveBlock1 (`gSaveBlock1Ptr`)**: `pos_x` (`+0x00`, u16), `pos_y` (`+0x02`, u16), `map_group` (`+0x04`, u8), `map_num` (`+0x05`, u8), `money` (`+0x290`, u32 XOR `gSaveBlock2Ptr->encryptionKey`), `flags` (`+0xEE0`, 300 bytes), `vars` (`+0x1000`, 256 u16s: `0..31` temp vars, `32..79` footstep/counter vars, **`80..159` story scene vars `0x4050..0x409F`**).
- **SaveBlock2 (`gSaveBlock2Ptr`)**: `player_name` (`+0x00`, 8 bytes), `encryptionKey` (`+0xF20`, u32).
- **Field & Text State**: `sLockFieldControls` (u8 != 0 when field locked), `gStringVar4` (active dialogue buffer), `gMain.callback2` (UI screen classifier: `OVERWORLD`, `TITLE_MENU`, `OAK_INTRO`, `NAMING`, `START_MENU`, `PARTY_MENU`, `BAG_MENU`, `BUY_MENU`, `PC_STORAGE`, `SUMMARY_SCREEN`, `MOVE_LEARN`, `EVOLUTION`, `BATTLE_TEXT`, `BATTLE_ACTION`, `BATTLE_MOVE`, `BATTLE_TARGET`).
- **Metatile Behaviors**:
  - Ledges: `0x38=RIGHT, 0x39=LEFT, 0x3A=UP, 0x3B=DOWN`
  - Spin tiles: `0x40=RIGHT, 0x41=LEFT, 0x42=UP, 0x43=DOWN`
  - Water: `0x10..0x15` | Tall grass: `0x02, 0xD1` | Holes: `0x66, 0x67`
  - Warps/Doors: `0x60..0x65, 0x68..0x6F` (**Note**: outdoor animated doors have `collision=1` / `walkable=False`!).
- **ObjectEvent `graphicsId` Classification**: `92=item_ball`, `95=cut_tree`, `96=rock`, `97=boulder`, `98=fossil`, `102=snorlax`, else `npc`.
- **Gen 3 FRLG Naming Screen Grid** (8 logical cols x 4 rows, `.` and `,` at col 6, space at col 7):
  - Upper: `["ABCDEF. ", "GHIJKL, ", "MNOPQRS ", "TUVWXYZ "]`
  - Lower: `["abcdef. ", "ghijkl, ", "mnopqrs ", "tuvwxyz "]`
  - Others: `["01234    ", "56789    ", "!?♂♀/-   ", "…\"\"''    "]`
  - `SELECT` cycles pages; `START` jumps to `OK`; `A` confirms.

### 4.2 Physical Timing & Movement Invariants (`FrameDriver` & `ActionExecutorV3`)
1. **1-Tile Walk**: strictly `run=False`, `hold_frames=12`, `release_frames=4` (exact 16 frames = 1 tile). Check `after.field_locked` **BEFORE** `(after.x, after.y) == target_xy` in `walk_step` so coord-event triggers (`Old Man`, `Oak`) are caught on the triggering step.
2. **1-Press Ledge Jump**: single press `hold_frames=10`, `release_frames=6`, then wait up to `40` frames for 2-tile landing.
3. **Unconditional 10-Frame Turn-In-Place**: NEVER trust `st.facing` and NEVER use 4-frame turns! Before pressing `A` on any NPC, Poké Ball, sign, door, Nurse Joy, or Mart clerk, unconditionally hold `face_dir` for **`hold_frames=10, release_frames=6`** (target tile is guaranteed solid). Then tap `A` waiting up to `45` frames for `field_locked or bool(dialogue) or ui_screen != "OVERWORLD"`.
4. **Adjacency (`find_adjacent_path`)**: Strictly search `dist=1` cardinal tiles FIRST. Fall back to `dist=2` counter tiles **ONLY** when zero `dist=1` tiles are reachable (Nurse Joy / Mart clerk behind a solid counter).
5. **Animated Outdoor Doors (`_exec_enter_door`)**: Walk up to `max_steps=48`; if standing adjacent (`manhattan == 1`) to a non-walkable door, unconditionally face the door (`10f`) and push into `(wx, wy)` waiting `max_frames=120` for warp fade settlement. If `field_locked` with dialogue (locked Gym door), drain dialogue and record `ConditionalBlocker(kind="locked_door")`.
6. **Multi-Tap Mart Entry (`ShopFSM.open_buy_menu_facing_clerk`)**: Tap `A` up to `6` times while `field_locked` until `ui_screen == "BUY_MENU"` (aborting cleanly if clerk ran a story event like Oak's Parcel).
7. **Healing Verification (`HealPartyFSM`)**: Wait until `hp == max_hp AND status == 0 AND all_pp_full` (fixes early exit on 0-PP moves) while overlapping Strategist inference during Nurse Joy's 5s jingle.
8. **Wild Encounter Patrol (`_exec_hunt_wild_pokemon`)**: Walk to nearest tile in `patch.sample_tiles`, then oscillate across adjacent grass/cave/water tiles for up to `32` steps, stopping immediately when `in_battle` triggers.

---

## 5. Pillar 1 — Native Ollama GBNF JSON Schema Compiler (`src/action_schema.py` & `src/llm_client.py`)

- Compile every turn's legal actions from `ActionRegistry` into a strict JSON Schema passed via Ollama's native `format: <schema>` parameter.
- **Allowed GBNF-safe JSON Schema keywords ONLY**: `type`, `properties`, `required`, `additionalProperties`, `const`, `enum`, `oneOf`, `items`, `minLength`, `maxLength`, `minimum`, `maximum`. (Avoid `$ref`, `patternProperties`, `if/then`.)
- **Per-Screen Legal Action Manifest**:
  - `EVOLUTION`: `wait_evolution` (never press `B`).
  - `NAMING`: `enter_name(name: str[1..7])`, `accept_default_name`.
  - `MOVE_LEARN`: `learn_move_replace(replace_slot: enum)` (protecting sole-known HM moves), `skip_new_move`.
  - `TITLE_MENU` / `OAK_INTRO` / Open Menus / Locked `OVERWORLD` Prompts / `BATTLE_TEXT`: **ONE** deduplicated `press(button: enum)` tool — NEVER overlapping `advance_dialogue` + `confirm_yes` + `press(A)`.
  - `BUY_MENU`: `shop_buy(item_id: enum, qty: int[1..10])`, `exit_shop`.
  - `BATTLE_*`: `battle_move(slot: enum[pp>0], target?: enum)`, `battle_struggle` (0 PP), `battle_switch(slot: enum[alive bench])`, `cancel_switch`, `battle_catch(ball_item_id: enum[poke_balls pocket only, PC has space])`, `battle_use_item(item_id, target_slot)`, `battle_run` (wild non-trapped), `safari_action`.
  - Unlocked `OVERWORLD` (strictly symbolic `poi_id`s, zero raw `(x, y)` args):
    - `explore_frontier(poi_id: enum["frontier_1"..])`
    - `enter_door(poi_id: enum["door_1"..])`
    - `cross_border(direction: enum["NORTH"..])`
    - `navigate_to_map(map_name: enum[routable maps])`
    - `read_sign(poi_id: enum["sign_1"..])`
    - `interact_poi(poi_id: enum["npc_1".., "item_1"..])`
    - `hunt_wild_pokemon(poi_id: enum["grass_1".., "cave_1", "water_1"])` (when `len(party) > 0` and encounter patch reachable)
    - `heal_party` (**ONLY** when in healing location AND `len(party) > 0` AND any mon missing HP, PP, or non-OK status)
    - `open_shop`, `set_party_lead(slot)`, `teach_tm_hm(item_id, party_slot)`, `use_field_move(move, fly_city?)`, `pc_deposit(party_slot)`, `pc_withdraw(box, slot)`.
- **4 Byte-Identical Static System Prompts** (`STRATEGIST`, `EXECUTOR`, `BATTLE_TACTICIAN`, `RECOVERY`) with zero interpolated dynamic state so Ollama's P5000 KV prefix cache hits on every turn.

---

## 6. Pillar 2 — Unified State-Graph Cycle & Progress Budget Engine (`src/cycle_engine.py`)

1. **Durable Progress Vector `D(state, atlas, memory)`**:
   `(len(party), sum(party.exp), party_moves_sig, badges_tuple, has_pokedex, money, bag_quantities_sig, hash(flags_raw), hash(vars_u16[80:160]), total_seen_tiles, len(atlas.maps), read_signs_count, len(recent_dialogues), verified_transitions_count)`.
2. **State Buckets `B(state)`**:
   - Menus / locked prompts / pre-game: `("MENU", ui_screen, map_id, x, y, field_locked, dialogue[:120], naming_screen_type)`.
   - Unlocked overworld: `("OW", map_id, x // 4, y // 4)`.
3. **Invariants**:
   - **Pre-Game Visual Progress**: When `not pre_state.in_game` and (`visual_changed >= 40 px` or `B(post) != B(pre)`), clear `state_effect_counts[bucket]` and return immediately without masking.
   - **In-Game Persistent Masking**: `state_effect_counts[bucket][effect_key]` NEVER clears on intermediate non-progress screens (breaks Viridian School Blackboard `"Which topic?" -> A -> SLP -> "Which topic?"` on revisit #2!). Clears ONLY when `D(post) != D(pre)`.
   - **In-Game Escape Guarantee**: Never mask `BTN:B` on in-game menus/prompts.
   - **Suffix Cycle Detector**: Over last `16` `(map_id, effect_key)` transitions, detect any repeating suffix `k in 1..8` with `D` unchanged -> immediately mask `effect_key` and escalate to Recovery.
   - **Hard Budget (`RECOVERY_BUDGET = 6`)**: Escalate to Recovery after `6` zero-durable-progress overworld steps. On Recovery pivot, clear `overworld_streak_effects` AND all `"OW"` buckets in `state_effect_counts` (never stranding on fallback `press`), while preserving `"MENU"` masks.

---

## 7. Pillars 3–5 — SemanticAtlas, 3-Tier Memory & Async Overlap

1. **`SemanticAtlas` (`src/semantic_atlas.py`)**:
   - Terminal non-walkable animated door reachability in `directed_reachable_tiles` & `_step_neighbors`.
   - `ConditionalBlocker` (`npc_roadblock`, `locked_door`, `cut_tree`, `boulder`, `snorlax`) included in `solid_coords`; auto-reopened via `reconcile_story_progress(story_sig)` whenever badges, Pokedex, key items, HMs, story flags, or story scene vars `80..159` change.
   - Separate permanent `dead_warps` (`visits == 0`) from decaying `edge_penalties` (working edges capped `<= 30.0`), plus `BorderRecord.blocked_exit_tiles`.
   - Wild encounter patch clustering (`grass_1`, `cave_1`, `water_1`).
2. **`MemoryV3` (`src/memory_v3.py`)**:
   - **Tier 1 — Scratchpad** (max `5`): auto-archived when leaving region for `>= 45` steps.
   - **Tier 2 — Open Quests & Roadblocks** (max `8`): Jaccard/substring deduplicated.
   - **Tier 3 — World Knowledge Base**: `known_shops` (captured automatically in `BUY_MENU`), `seen_wild_by_map` (captured automatically in wild battles), `trainers: Dict[str, TrainerIntel]` + `after_action_reports`, and `archived_notes` (recalled when returning to that map).
3. **Async Overlap**:
   - Overlapped Battle Tactician during 1x battle intro animation.
   - Overlapped Strategist during Nurse Joy's 5s healing jingle AND during long macro walks (`>= 14` steps) when periodic replan is due.
4. **Web UI Compatibility (`src/web_server.py`)**:
   - `:8780` serves verbatim `STREAM_PAGE` (`/`, `/frame.png` auto-polled every `120ms`, `/state.json`, `/sprite/<id>`, `/monitors`, `/takeover`).
   - `:8770` serves strictly read-only `CONTROL_PAGE` (`/api/state`, `/api/screen.png`, `/api/minimap.png?mode=kanto|current`, `/api/history`, `/api/notebook`, HTTP `403` on all `POST`).

---

## 8. Mandatory Verification & Static-Contract Test Matrix

Before ANY deployment of a from-scratch V3 build, ALL of the following MUST pass:
1. **Static Type & Contract Check**: Verify every method/attribute called across `engine_v3.py`, `battle_advisor.py`, `progression_dag.py`, `goal_stack.py`, `web_server.py`, `memory_v3.py`, and `semantic_atlas.py` matches `contracts.py` (specifically `TrainerIntel.find_mon`, `observed_party`, `trainer_items_used`, `MemoryV3.undefeated_trainers_in_map`, `GameState.visible_warps` tuples, `ViewportTile.is_warp_tile`).
2. **Unit Tests**:
   - GBNF schema compilation (`oneOf`, `const`, `enum`, `additionalProperties: False`), single deduplicated `press`, `heal_party` health-gating, `hunt_wild_pokemon` exposure.
   - `CycleEngine` regression tests: Viridian School Blackboard 2-state menu cycle, pre-game `OAK_INTRO` visual progress, multi-step overworld macro cycle, Recovery `"OW"` mask reset.
   - `SemanticAtlas`: non-walkable animated doors, `ConditionalBlocker` sealing & story-sig auto-reopen, `find_adjacent_path` strict `dist=1` priority, `FIELD_LOCKED` sealing in `interact_poi`/`read_sign` + 10-frame turns.
   - `MemoryV3`: 3-tier auto-archival, `known_shops`, `seen_wild_by_map`, `TrainerIntel.find_mon` + persistence.
3. **Full End-to-End Integration Tests**:
   - Overworld tick (`in_game=True`, populated `visible_warps` tuples, populated `party`).
   - **Trainer Battle tick** (`in_battle=True`, `TRAINER`, populated `TrainerIntel` -> exercises `FairPlayBattleAdvisor.build_advisory` + `BattleDiffWatcher` + `BattleTactician`!).
   - **Wild Battle tick** (`in_battle=True`, `WILD`, `battle_catch` with Poké Balls, `seen_wild_by_map` recording).
   - Web UI contract test (`:8780` verbatim lobby HTML + `/state.json` + `/frame.png`, `:8770` read-only `403` on POST + `/api/minimap.png`).
4. **Headless `.ss1` Kanto Benchmark Suite (Phase 5)**: Curated savestates for Oak's Lab starter pick, Viridian Mart Parcel, Brock Gym, Mt. Moon, Rock Tunnel, Silph Co, Safari Zone, Victory Road, and Elite Four.

---

## 9. Live V2/V3 Audit Log

| Check | Timestamp | Map & Pos | Party / Progress | Health / Loop Check | Notes & Findings |
|---|---|---|---|---|---|
| 0 (V2 Init) | 2026-12-11 ~18:30 | `ViridianCity` | Lv.8 Bulbasaur, 0/8 badges | Deployed `1a6fb5a` (`scripted_blockers` + macro-cycle guard) | Sealed Old Man `(22,11)` on hit #1 |
| 1 (V2 Overnight) | 2026-12-12 10:15 | `ViridianCity` `[22,39]` (step 1774) | Lv.8 Bulbasaur `10/27 HP` | **FIXED (`a24ce64`, `1758340`)**: Non-walkable Gen 3 animated outdoor doors excluded from `ActionCatalog` | Terminal door reachability + doorstep push enabled entry into `ViridianCity_House` |
| 2 (V2 Breakout) | 2026-12-12 10:19 | `ViridianCity_House` `[4,7]` | Lv.8 Bulbasaur | **VERIFIED**: Entered `(25,11)` cleanly; later hit `ViridianCity_School` Blackboard 2-state menu cycle | Motivated full V3 rebuild with persistent per-state `CycleEngine` + GBNF JSON Schema |
| 3 (V3 Cutover) | 2026-12-12 10:54 | `Title / Intro` -> Fresh V3 | Fresh Save (`11fa3f0`, `77f130e`, `be61e8d`) | Built V3 from scratch; fixed pre-game `OAK_INTRO` visual masking, `visible_warps` tuple unpacking, `undefeated_trainers_in_map`, and added `run_v3.py` loop exception guard | `:8780` lobby stream & `:8770` read-only observer verified `200`/`403`; 0 GBNF schema errors |
| 4 (V3 Audit #1) | 2026-12-12 11:15 | `PalletTown_ProfessorOaksLab` `[6,4]` (step 35) | 4 maps, `$3,000` | **HEALTHY (`stall=0`, `errors=0`)**: Cleared intro, PlayersHouse 2F/1F, Pallet Town, Oak cutscene | Story-progress blocker auto-reopen fired cleanly on step 34 |
| 5 (V3 Audit #2) | 2026-12-12 11:46 | `PalletTown_ProfessorOaksLab` `[5,6]` (step 112) | 4 maps, `$3,000` | **FIXED (`de79168`)**: `find_adjacent_path` mixed `dist=2` with `dist=1`; Recovery didn't clear `"OW"` masks | Strict `dist=1` priority + `"OW"` mask reset on Recovery pivot |
| 6 (V3 Audit #3) | 2026-12-12 12:19 | `PalletTown_ProfessorOaksLab` `[7,8]` (step 52) | 4 maps, `$3,000` | **FIXED (`0f9f058`)**: 4-frame turns failed perpendicular turn in Gen 3; `interact_poi` didn't seal `FIELD_LOCKED` pushback | Unconditional 10-frame turns + `FIELD_LOCKED` sealing; bot successfully picked **Lv.5 Squirtle**! |
| 7 (Live Snapshot) | 2026-12-12 12:36 | `PalletTown_ProfessorOaksLab` `[7,8]` (step 799, `BATTLE_TEXT`) | **Lv.5 Squirtle `'A'` (20/20 HP)**, 4 maps | **CONTRACT MISMATCH FOUND**: `TrainerIntel` missing `find_mon`, `observed_party`, `trainer_items_used` called by `battle_advisor.py` during Rival Battle; `run_v3.py` loop guard kept `:8780` video alive | Captured in Section 3.1 & Section 8: clean-room `contracts.py` + mandatory Trainer/Wild battle end-to-end tests prevent all cross-module drift |
