# Pokemon LeafGreen AI V3 Live Evaluation & V4 Plan

**Monitoring Window**: `2026-12-12 13:10` – `17:00` (`freegeek@10.42.1.67:~/Desktop/pokemon-leafgreen-ai-v3`)

---

## 1. Live Check-In Log

| Time | Step | Map & Pos | Party / Badges / Money | Errors / Stalls | Key Observations |
|---|---|---|---|---|---|
| 13:10 | 22 | `PalletTown_ProfessorOaksLab` `[11,9]` | Lv.6 Squirtle `'A'` (22/22 HP), 0 badges, `$3,080` | 0 errors, `stall=0` | Defeated Rival Ared's Bulbasaur; `story_sig` reopened Oak's Lab exit; `gemma4:12b` 7.2–14.8s/call (`14–21 tok/s`, `0` truncations). |
| 13:30 | 92 | `Route1` `[12,35]` | Lv.8 Squirtle `'A'` (17/26 HP, learned Bubble), 0 badges, `$3,024` | 0 new errors (`0` LLM errs/trunc) | Exited Lab -> PalletTown -> Route1 (`5` maps); `hunt_wild_pokemon` active; `avg_lat=13.4s` (`max=37.8s`). |
| 14:00 | 189 | `Route1` `[8,32]` | Lv.9 Squirtle `'A'` (12/28 HP), 0 badges, `$2,960` | 0 new errors (`0` LLM errs/trunc) | Recovery fired at step 186 (`83.2s` latency) on `hunt_wild_pokemon` no-encounter streak; `L0_CAMPAIGN` regenerated `PalletTown_PlayersHouse_2F` (`cross_border SOUTH` pull). `avg_lat=16.3s`. |
| 14:30 | 295 | `Route1` `[8,32]` | Lv.9 Squirtle `'A'` (12/28 HP), 0 badges, `$2,960` | **SOFTLOCK (`cancel_switch` x103)** | Stuck since step 193 in wild Rattata battle (`ui_screen=PARTY_MENU`); `BattleTactician` rev#105 calling `cancel_switch` every 15s (`avg_lat=15.0s`, 0 LLM errs). |
| 15:00 | 403 | `Route1` `[8,32]` | Lv.9 Squirtle `'A'` (12/28 HP), 0 badges, `$2,960` | **SOFTLOCK (`cancel_switch` x211)** | `BattleTactician` rev#213 (`avg_lat=14.8s`); `game_snapshot.json` stale at step 190 during battle loop. |
| 15:45 (V3.5 Deploy) | 1 (V3.5) | `Route1` `[8,32]` | Lv.9 Squirtle `'A'` (12/28 HP), 0 badges, `$2,960` | **FIXED & UNSTUCK** (`0` errors, `29/29` tests pass) | Deployed V3.5 (`PID 2245251`): broke 365-step `cancel_switch` loop immediately (`[v3 step 1] battle_move: Executed move slot 1.`). |
| 15:46 (V3.5 Verify) | 6 (V3.5) | `Route1` `[8,32]` | Lv.9 Squirtle `'A'` (5/28 HP), 0 badges, `$2,960` | `0` errors; `0ms` fast-path active | Defeated Rattata with Bubble; zero-LLM `BATTLE_TEXT` fast-path fired at steps 2 & 5 (`0ms`); back in `OVERWORLD` with stale starter goal cleared. |
| 16:00 (V3.5) | 55 (V3.5) | `PalletTown_PlayersHouse_1F` `[8,5]` | Lv.10 Squirtle `'A'` (30/30 HP), 0 badges, `$2,880` | `0` step errors (`1` transient LLM err, `0` trunc) | Leveled to Lv.10 on Route1, blacked out to Mom's house & healed full; `0ms` battle fast-path fired at steps 49–50; `avg_lat=16.3s`. |
| 16:10 (V3.5) | 94 (V3.5) | `Route1` `[9,16]` | Lv.10 Squirtle `'A'` (23/30 HP), 0 badges, `$2,880` | `0` errors | Reached `y=16` on Route1 (halfway to Viridian City); `0ms` battle fast-path fired at step 92; stale `L0_CAMPAIGN` (`sign at [9,31]`) pulled bot `SOUTH` at step 94. |
| 16:20 (V3.5) | 122 (V3.5) | `PalletTown` `[12,0]` | Lv.10 Squirtle `'A'` (17/30 HP), 0 badges, `$2,880` | **PING-PONG (`Route1 <-> PalletTown`)** | Stale notebook notes (`n81`/`n84`/`n87`: `"sign at [9,31]"`) poisoned Strategist & Recovery; Recovery cleared `"OW"` masks, immediately unmasking `cross_border(SOUTH)` (`avg_lat=16.8s`, `0` LLM errs). |
| 16:30 (V3.5) | 158 (V3.5) | `Route1` `[13,39]` | Lv.11 Squirtle `'A'` (13/32 HP), 0 badges, `$2,880` | **PING-PONG (`Route1 <-> PalletTown`)** | Squirtle hit Lv.11; Recovery latency improved (`83.2s` -> `34.6s`, `avg_lat=15.1s`, `0` errs); still oscillating `Route1 SOUTH <-> PalletTown NORTH` due to stale `sign at [9,31]` note + `on_recovery_pivot()` clearing `"OW"` masks. |
| 17:52 (Final) | 511 (V3.5) | `Route1` `[12,26]` | **Lv.14 Squirtle** `'A'` (13/39 HP, learned Water Gun), 0 badges, `$2,696` | `0` step errors, `0` LLM errs, `0` trunc | `511` V3.5 steps with `avg_lat=12.5s` (`max=16.3s`); `0ms` battle fast-path active (steps 505/508/511); still anchored to `Route1` (`5` maps) solely by stale Tier 2 `sign at [9,31]` note poisoning `L0_CAMPAIGN` (regenerated at step 420) + stale `gStringVar4` Mom text. |

---

## 1.5 V3.5 Deployed Release Summary (`15:45`)

Implemented and deployed directly into `freegeek@10.42.1.67:~/Desktop/pokemon-leafgreen-ai-v3` (`.bak_v3` backups saved):

1. **`PARTY_MENU <-> BATTLE_TEXT` `cancel_switch` Softlock Fix (`src/executor_v3.py`, `src/engine_v3.py`)**:
   - `cancel_switch` now waits for settled non-fade screens (`BATTLE_ACTION`, `BATTLE_MOVE`, `BATTLE_TARGET`, `OVERWORLD`) up to `120f` with retry and truthful `made_progress = (st.ui_screen != "PARTY_MENU")`.
   - `_drain_pure_text` now refuses to tap `A` when `"what will"` is in `state.dialogue.lower()`, preventing mid-fade `A` taps from re-opening `POKéMON`.
2. **Zero-LLM Battle Fast-Path (`src/engine_v3.py`)**:
   - Single zero-choice actions (`cancel_switch`, `battle_struggle`) and non-choice `BATTLE_TEXT` (excluding `"what will"`) execute deterministically with `0ms` LLM latency.
3. **Live Battle Snapshots (`src/engine_v3.py`)**:
   - `_finish_battle_action()` now calls `_write_snapshot()` so `game_snapshot.json` stays current on every battle step.
4. **Stale Starter `L0_CAMPAIGN` Guard (`src/engine_v3.py`)**:
   - Tracks `_prev_party_count` (`0 -> 1` triggers `force_replan` and clears starter goal) and sanitizes Strategist `L0_CAMPAIGN` outputs that still target `PalletTown_PlayersHouse_2F` or `"secure a starter"` when `len(party) > 0`.
5. **Recovery Latency Cap (`src/config.py`, `src/llm_client.py`)**:
   - Added `recovery_num_predict = 384` (down from `768`) to eliminate `83s` recovery stalls.
6. **Grass Patrol Oscillation (`src/executor_v3.py`)**:
   - `_exec_hunt_wild_pokemon` now rotates `DIRS` by `pidx % 4` so patrols oscillate cleanly across grass tiles instead of stalling on one direction.
7. **Regression Suite (`tests/test_end_to_end_engine_v3.py`)**:
   - Added `test_v35_battle_fastpath_cancel_switch_drain_guard_and_snapshot` (`29/29` unit & integration tests passing).

---

## 2. Observed V3 Bottlenecks & V4 Design Candidates

1. **Unnecessary LLM calls on pure non-choice dialogue (`BATTLE_TEXT` / post-battle text / `0% HP` fainting)**:
   - *Observed*: Steps 4–19 and steps 88, 90, 93 spent ~14–15s per `BattleTactician` LLM call just to emit `press(A)` on non-choice dialogue or when the active enemy was already at `0% HP` (fainting/EXP screen).
   - *V4 Candidate*: Deterministic fast-drain for non-choice `BATTLE_TEXT` / `OVERWORLD` locked text boxes and `enemy.hp_pct == 0` end-of-battle screens (zero LLM round-trip when `not is_choice_prompt(dialogue)`), cutting battle wall-clock time by ~60–70%.
2. **Dynamic `npc_1..N` POI numbering drift**:
   - *Observed*: `goal_stack.tactical_advice` referenced `NPC_5 at [11,10]`, while step 21/22 executor hit `NPC_1 (id=3)` twice in a row.
   - *V4 Candidate*: Stable, deterministic POI IDs anchored by `(map_id, object_id)` or `(map_id, kind, x, y)` rather than viewport-sorted index, plus `CycleEngine` / `MemoryV3` cooldown on repeated identical `NPC` dialogue without `D(s)` progress.
3. **Stale `L0_CAMPAIGN` goal after milestone**:
   - *Observed*: At step 22 and again at step 92 (now in `Route1` with Lv.8 Squirtle), `L0_CAMPAIGN` still read `"Explore Pallet Town and secure a starter Pokemon."` (`target_map: PalletTown_PlayersHouse_2F`), forcing the Executor to ignore the stale goal (`"The current goal is a cycle-trap. I will pivot to Route1..."`).
   - *V4 Candidate*: Event-driven Strategist replan triggers on key milestones (`len(party)` 0→1, badge count change, rival/boss win, new map region) + automatic `target_map` completion pruning + explicit `L0_CAMPAIGN` validation so Strategist cannot re-emit `"secure a starter"` when `len(party) > 0`.
4. **Static Contract Enforcement in CI**:
   - *Observed*: V3 had latent `AttributeError`s in `action_schema.py` (`b.taunt_turns`) and `battle_advisor.py` (`enemy_obs.seen_abilities`) until caught by `test_end_to_end_engine_v3.py`.
   - *V4 Candidate*: Mandatory `mypy --strict` / `pyright` gate in pre-deploy validation alongside `contracts.py`.
5. **Recovery Latency (`83.2s`) & `hunt_wild_pokemon` False CycleGuard**:
   - *Observed*: `Recovery` call at step 186 took `83.2s` (`2365` prompt tokens). Also, `hunt_wild_pokemon` patrolling already-seen tall grass without an encounter caused `D(s)` to stay flat, triggering `CycleGuard` + masking `hunt_wild_pokemon`.
   - *V4 Candidate*: Cap `Recovery` `num_predict` (e.g. `384` tokens, compact state diff only) so recovery pivots complete in `<15s`; and allow `hunt_wild_pokemon` to run a longer internal patrol (or count wild-grass steps toward non-stall budget when `len(party) > 0` and HP > 40%) instead of tripping `CycleGuard` after 4-6 steps.
6. **`cancel_switch` 103-Step Battle `PARTY_MENU` Softlock (CRITICAL)**:
   - *Observed*: From step 193 to 295+, the bot got stuck in `ui_screen="PARTY_MENU"` during a wild Rattata battle (`dialogue="What will A do?"`). `action_schema.py` exposed only `cancel_switch`, and `executor_v3.py` line 222 returned `made_progress=True` unconditionally even when `st.ui_screen` remained `"PARTY_MENU"`, blinding `CycleEngine` and burning `BattleTactician` rev#1..rev#105!
   - *V4 Candidate*:
     - **Truthful `made_progress`**: `cancel_switch` MUST return `made_progress = (st.ui_screen != "PARTY_MENU")` (never hardcode `True`!).
     - **Multi-stage `PARTY_MENU` escape FSM**: In `cancel_switch` / `PartyFSM.cancel()`, press `B` up to 3 times (clearing sub-popups like `Switch/Summary/Cancel`), then navigate to `Cancel` / press `A` if `B` fails, with `ui_screen != "PARTY_MENU"` verification.
     - **Battle `CycleEngine` coverage**: Track `("BATTLE_MENU", ui_screen, party_hp_tuple, enemy_hp_pct)` in `CycleEngine` so repeated non-progress battle menu actions (like `cancel_switch` or `press(DOWN)` on `BATTLE_TEXT`) are detected and recovered within 4 steps.
7. **Stale `game_snapshot.json` During Battle Loop**:
   - *Observed*: `game_snapshot.json` stayed frozen at `step: 190` while `history.jsonl` advanced to `step: 403`.
   - *V4 Candidate*: Write `game_snapshot.json` atomically at the end of every `step_once()` (including `_step_battle`) so monitoring tools always see live `step`, `ui_screen`, and `battle_plan`. *(Fixed in V3.5)*
8. **Zero-LLM Fast-Drain for Non-Choice Locked Overworld Dialogue**:
   - *Observed (16:00, steps 52–55)*: Executor spent `4 x 11.5s = 46s` pressing `A`/`B` on Mom's non-choice healing dialogue (`field_locked=True`).
   - *V4 Candidate*: Extend V3.5's zero-LLM `BATTLE_TEXT` fast-path to locked `OVERWORLD` non-choice dialogue (`field_locked and ui_screen == "OVERWORLD" and not is_choice_prompt(dialogue)`), saving 30–50s per NPC cutscene.
9. **`L0_CAMPAIGN` vs `L1_PREP` Hygiene (No Recovery Micro-Hints in `L0`)**:
   - *Observed (16:00)*: Strategist persisted `"break the CycleGuard loop by interacting with the sign at [9,31]"` inside `L0_CAMPAIGN` even 48 steps later after leaving `Route1`.
   - *V4 Candidate*: Restrict micro-recovery pivots strictly to `L1_PREP` (auto-popped once executed or map changed) and reject `CycleGuard`/coordinate-specific strings in `L0_CAMPAIGN`.
10. **Notebook Self-Poisoning & Border Ping-Pong Across Recovery Pivots (CRITICAL)**:
   - *Observed (16:20, steps 119–122)*: Stale quest note `n81` (`"Sign at [9,31] is an unread frontier"`) remained in Tier 2 memory long after `(9,31)` was read, causing Strategist (`n84`) and Recovery (`n87`) to keep targeting `(9,31)` even though `read_sign` was no longer in `ActionRegistry`. Simultaneously, `on_recovery_pivot()` cleared ALL `"OW"` masks, immediately unmasking `cross_border(SOUTH)` and causing `Route1 <-> PalletTown` ping-pong!
   - *V4 Candidate*:
     - **Verified-POI Note Auto-Pruning**: When a sign `(x,y)` is read or a POI is completed, automatically archive/delete any notebook notes referencing that coordinate or sign.
     - **Selective Recovery Reset**: `on_recovery_pivot()` MUST keep the **exact offending cycle `effect_key`** (e.g. `cross_border:SOUTH`) masked for `>= 4` steps instead of clearing all `"OW"` masks indiscriminately, so Recovery cannot immediately repeat the exact border-crossing it just diagnosed.
11. **Stale `gStringVar4` Overworld Dialogue Buffer Leak**:
   - *Observed (17:52, step 509)*: On `Route1`, Executor saw stale `"Mom explaining HP"` text from `gStringVar4` during a post-battle frame and spent `11.3s` pressing `A`.
   - *V4 Candidate*: In `ram_decoder.py`, clear/ignore `raw_overworld_str` unless an active text window/printer is open (`sTextPrinters` active or `field_locked` with recent map match), preventing ghost dialogue from earlier maps.

---

## 3. Pokemon LeafGreen AI V4 — Concrete Engineering Plan

### Pillar A — Anti-Poisoning Memory & Goal Hygiene (`src/memory_v3.py`, `src/goal_stack.py`, `src/engine_v3.py`)
1. **Verified-POI Note Auto-Pruning**: When `read_sign(x,y)`, `interact_poi`, or a quest objective completes, automatically archive any Tier 1/Tier 2 notes referencing that coordinate `(x,y)` or sign text.
2. **Strict `L0_CAMPAIGN` vs `L1_PREP` Separation**:
   - Reject `CycleGuard`, `ping-pong`, or coordinate-specific micro-hints (`[x,y]`, `sign at`) inside `L0_CAMPAIGN`; route all micro-pivots strictly to `L1_PREP` with automatic pop on completion or map change.
   - Force `L0_CAMPAIGN` frontier bias: when a map has an unvisited border direction (e.g., `Route1 NORTH` -> `ViridianCity`), explicitly surface `unexplored_borders` in the Strategist payload.

### Pillar B — Selective Recovery & Cross-Map Anti-Oscillation (`src/cycle_engine.py`, `src/semantic_atlas.py`)
1. **Selective `on_recovery_pivot()`**: Preserve a 4-step cooldown mask on the exact cycle-triggering `effect_key` (e.g. `cross_border:SOUTH` on `Route1`) while clearing unrelated `"OW"` masks so Recovery cannot immediately repeat the oscillating edge.
2. **Cross-Map 2-Hop Cycle Detection**: Track `(prev_map_id, cur_map_id, direction)` in `CycleEngine` so `MapA -> MapB -> MapA` without durable progress automatically cools down the return border for 6 steps.
3. **Battle `CycleEngine` Coverage**: Record `("BATTLE_MENU", ui_screen, party_hp_tuple, enemy_hp_pct)` in `CycleEngine` so no battle UI screen can silently stall.

### Pillar C — Zero-LLM Deterministic Fast-Paths (`src/engine_v3.py`, `src/ram_decoder.py`)
1. **Overworld Non-Choice Dialogue Fast-Drain**: Extend V3.5's `0ms` `BATTLE_TEXT` fast-path to locked non-choice `OVERWORLD` dialogue (`field_locked and not is_choice_prompt(dialogue)`).
2. **Overlapped `BattleTactician` Guard**: Do NOT launch overlapped `BattleTactician` inference when the enemy is already at `0% HP` (fixes step 506's `14.2s` wasted call on a fainted Rattata).
3. **Ghost Dialogue Suppression**: Gate `raw_overworld_str` in `ram_decoder.py` on active text window/printer state so stale `gStringVar4` strings from prior maps never leak into prompts.

### Pillar D — Stable POI Identity & Smart Exploration (`src/semantic_atlas.py`, `src/executor_v3.py`)
1. **Stable POI IDs**: Key NPCs/items/doors/signs by `(map_id, kind, object_id_or_xy)` instead of viewport-sorted index (`npc_1` drift).
2. **Wild Patrol Budget**: Count `hunt_wild_pokemon` grass steps toward non-stall budget when `len(party) > 0` and lead HP > 40%, and terminate early if lead HP drops below 25% so the bot heals before blacking out.

### Pillar E — CI & Contract Enforcement (`src/contracts.py`, `tests/`)
1. **Static Type Gate**: Add `mypy` (or `pyright`) check on `src/contracts.py` + all modules alongside `py_compile` and `unittest`.
2. **V4 Regression Matrix**: Add deterministic tests for:
   - Read-sign note auto-pruning (`n81` archived once `(9,31)` is read).
   - `Route1 <-> PalletTown` 2-hop border oscillation cooldown surviving `on_recovery_pivot()`.
   - `L0_CAMPAIGN` sanitizer rejecting `CycleGuard` / `[x,y]` micro-hints.
   - `0% HP` battle-end skipping overlapped `BattleTactician`.
   - Active-printer gating eliminating stale `gStringVar4` Mom text on `Route1`.
