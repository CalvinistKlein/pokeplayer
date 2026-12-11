# Pokémon LeafGreen (GBA) — Complete AI Agent Master Walkthrough

> **Purpose:** Detailed, low-ambiguity, RAM-grounded strategy and progression guide engineered for a dual local LLM setup (**`qwen3.5:9b` Strategist** + **`qwen3.5:4b` Fast Executor**) to beat **Pokémon LeafGreen (USA/EU Rev 1 — `BPGE`)** from New Game to the Hall of Fame.
>
> **Companion File:** [milestones.json](milestones.json) stores all 15 milestones + core rules + RAM-verifiable completion checks for automatic chapter-by-chapter injection into the Planner.

---

## 1. Core Mechanics & AI Survival Rules

### A. Gen 3 Physical vs. Special Split (Type-Based — Do NOT Confuse with Gen 4+!)
In Pokémon LeafGreen (Gen 3), whether a move uses **Attack** or **Special Attack** is determined **purely by the move's Type**:
* **Physical Types (Attack vs Defense):** `Normal`, `Fighting`, `Flying`, `Poison`, `Ground`, `Rock`, `Bug`, `Ghost`, `Steel`
* **Special Types (Sp. Atk vs Sp. Def):** `Fire`, `Water`, `Grass`, `Electric`, `Psychic`, `Ice`, `Dragon`, `Dark`
* *Key Consequences:*
  * **`Shadow Ball` (Ghost)** is **Physical** → devastating on **Snorlax** vs. Alakazam/Gengar; mediocre on Special attackers.
  * **`Bite` (Dark)** and **`Ice Beam` / `Blizzard` (Ice)** are **Special** → awesome on **Blastoise**.
  * **`Brick Break` (Fighting)** and **`Earthquake` (Ground)** are **Physical**.

### B. Compact Type Effectiveness Cheat Sheet (Core Attacking Types)
| Move Type | 2× Super Effective Against | 0.5× Resisted By | **0× Immune (NEVER USE!)** |
| :--- | :--- | :--- | :--- |
| **Water** | Fire, Ground, Rock | Water, Grass, Dragon | — |
| **Ice** | Grass, Ground, Flying, Dragon | Fire, Water, Ice, Steel | — |
| **Electric** | Water, Flying | Electric, Grass, Dragon | **Ground** |
| **Dark** | Psychic, Ghost | Fighting, Dark, Steel | — |
| **Ghost** | Psychic, Ghost | Dark, Steel | **Normal** |
| **Ground** | Fire, Electric, Poison, Rock, Steel | Grass, Bug | **Flying** *(+ Levitate: Gastly/Haunter/Gengar/Koffing/Weezing!)* |
| **Fighting** | Normal, Ice, Rock, Dark, Steel | Poison, Flying, Psychic, Bug | **Ghost** |
| **Normal** | *(Neutral STAB)* | Rock, Steel | **Ghost** |

> **CRITICAL GEN 3 ABILITY TRAP — LEVITATE:** `Gastly`, `Haunter`, `Gengar`, `Koffing`, and `Weezing` have the **Levitate** ability in LeafGreen and are **IMMUNE to Ground moves (`Earthquake`, `Dig`, `Magnitude`)**! Use `Shadow Ball` / `Bite` / `Surf` against them instead.

### C. Healing, Shopping & Anti-Softlock Rules
1. **Heal Threshold:** Visit the nearest Pokémon Center whenever your lead fighter drops below **50% HP** or its main attacking move has **≤ 5 PP** left.
2. **In-Battle Healing:** Use a Potion/Super Potion/Hyper Potion/Full Restore during important boss fights (Gym Leaders, Rival, Giovanni, Elite Four) whenever your active fighter drops below **35% HP**.
3. **Standard Bag Stock:** Keep at least `2× Escape Rope`, `10× Potions/Super/Hyper Potions`, `5× Antidote/Awakening/Full Heal`, and `10× Great/Ultra Balls` (for Diglett/Bellsprout/Pidgey/Snorlax).
4. **Never Sell or Toss Key Items or Core TMs.** Sell `Nuggets`, `Pearls`, and `Stardust` for Pokédollars.
5. **HM Lockout Prevention:** HMs cannot be forgotten normally until Fuchsia City's Move Deleter. **NEVER** teach `Cut` or `Flash` to Blastoise, Jolteon, or Snorlax—always put `Cut`/`Flash` on an HM helper and `Fly` on a Flying helper.
6. **Stuck Recovery Protocol:**
   * Coordinates unchanged for 4+ steps? Check: (1) open dialogue/menu → press `A` or `B`; (2) bumping a wall/NPC/Cut tree → look at `local_map` (`#` wall, `N` NPC, `.` open); (3) missing story trigger (e.g. Oak's Parcel, S.S. Ticket, Silph Scope, Tea, Secret Key) → re-check active milestone's `pitfalls`.
   * If a boulder in Victory Road gets pushed into a dead-end corner, take any ladder out of the floor and come back to reset all boulders.

---

## 2. Optimal Minimal Team & Move-Learning Guide

Concentrating EXP onto **3 core fighters** (plus 1 early Surge counter and 2 HM helpers) keeps you **above boss levels** with minimal grinding.

| Slot | Pokémon | Acquisition | Role & Target Endgame Moveset |
| :--- | :--- | :--- | :--- |
| **1 (Main Carry)** | **Squirtle → Wartortle (16) → Blastoise (36)** | **MIDDLE Poké Ball** on Prof. Oak's table | Main sweeper. Final moves: `Surf` (HM03), `Ice Beam` (TM13) or `Blizzard` (TM14), `Bite`, `Brick Break` (TM31) or `Earthquake` (TM26). |
| **2 (Speed Sweeper)** | **Eevee → Jolteon** | **Celadon Mansion 4F** (back entrance, free Lv. 25) + **Thunderstone** (Celadon Dept Store 4F) | Sweeps Water/Flying/Lorelei/Lance's Gyarados & Aerodactyl/Rival's Pidgeot & Gyarados. Moves: `Shock Wave` (TM34) → `Thunderbolt` (TM24), `Double Kick`, `Quick Attack`, `Pin Missile`/`Bite`. |
| **3 (Midgame Anti-Surge)** | **Diglett / Dugtrio** | **Diglett's Cave** (east of Vermilion, Lv. 15–22 Diglett or Lv. 29 Dugtrio) | Immune to Electric! Trivializes Lt. Surge with `Magnitude` / `Dig`. Optional to box later once Snorlax joins. |
| **4 (Special Wall / Anti-Psychic & Ghost)** | **Snorlax** | **Route 16 or Route 12** (guaranteed Lv. 30 via Poké Flute) | Immune to Ghost! Destroys Sabrina & Agatha. Moves: `Body Slam`, `Shadow Ball` (TM30 — Physical!), `Brick Break` (TM31) or `Earthquake` (TM26), `Strength` (HM04) or `Rest`/`Yawn`. |
| **5 (HM Helper: Cut)** | **Bellsprout** *(LeafGreen exclusive)* / **Paras** / **Meowth** | Route 24/25 (Bellsprout) or Mt. Moon (Paras) | Holds `HM01 Cut` (+ optional `HM05 Flash`). Bellsprout's `Vine Whip` also helps vs Misty! |
| **6 (HM Helper: Fly)** | **Pidgey / Spearow / Doduo** | Route 1/2/3/16 | Holds `HM02 Fly` (critical for fast travel, healing, and Pallet Town → Route 21 shortcut). |

### Move-Learning Guardrails (DO NOT Overwrite Good Moves!)
* **Squirtle / Wartortle / Blastoise:**
  * Lv. 7 `Bubble`: keep (replaces nothing yet).
  * Lv. 10 `Withdraw`: optional, never replace `Tackle` or `Bubble`.
  * Lv. 13 `Water Gun`: **LEARN!** Replace `Tail Whip`.
  * Lv. 19 `Bite`: **LEARN!** Replace `Tackle` or `Withdraw` (crucial vs Misty's Starmie & Ghosts/Psychics!).
  * Lv. 25 `Rapid Spin`, Lv. 31 `Protect`, Lv. 42 `Rain Dance`, Lv. 55 `Skull Bash`: **SKIP** (keep attacking coverage!).
  * Lv. 68 `Hydro Pump`: optional, **NEVER** replace `Surf` (Surf has 100% accuracy and 15 PP!).
  * **TM/HM Upgrades:** `HM03 Surf` replaces `Water Gun`; `TM13 Ice Beam` or `TM14 Blizzard` replaces `Bubble`; `TM31 Brick Break` or `TM26 Earthquake` replaces `Withdraw`/`Tackle`.
* **Jolteon:** Teach `TM34 Shock Wave` immediately (never misses!), upgrade to `TM24 Thunderbolt` if bought from Celadon Game Corner. Keep `Double Kick` (Lv. 30) and `Quick Attack`.
* **Snorlax:** Starts Lv. 30 with `Headbutt`, `Yawn`, `Rest`, `Snore`. Learns `Body Slam` at **Lv. 33** (replace `Headbutt`/`Snore`!). Teach `TM30 Shadow Ball` (or `TM31 Brick Break` / `TM26 Earthquake` / `HM04 Strength`).

---

## 3. Essential HM Reference & Badge Unlocks

| HM | Move | Exact Location | Badge Required Outside Battle | Mandatory? |
| :--- | :--- | :--- | :--- | :--- |
| **HM01** | Cut | **S.S. Anne** Captain's Room (2F west → stairs up, Vermilion) | Cascade Badge (Misty #2) | **Yes** |
| **HM02** | Fly | **Route 16** secret house (west of Celadon, Cut tree north of Snorlax) | Thunder Badge (Lt. Surge #3) | Strongly recommended |
| **HM03** | Surf | **Safari Zone Area 3** Secret House (Fuchsia) | Soul Badge (Koga #5) | **Yes** |
| **HM04** | Strength | **Fuchsia Warden's House** (return Gold Teeth from Safari Zone Area 3) | Rainbow Badge (Erika #4) | **Yes** |
| **HM05** | Flash | **Route 2 East** gatehouse (Oak's Aide, needs 10 Pokédex species; reach via Diglett's Cave) | Boulder Badge (Brock #1) | Optional (RAM collision map navigates Rock Tunnel in the dark!) |

---

## 4. LeafGreen-Specific Traps & Time-Saving Shortcuts

1. **Naming Screen Preset Menu:** Before the A–Z keyboard opens, LeafGreen shows a **preset name list** (`NEW NAME`, `GREEN`, `RED`, etc.). Press **`A`** on `NEW NAME` to open the A–Z grid, then call **`enter_name("Hugo")`** for Player and **`enter_name("Clank")`** for Rival, then press **`A`** (`YES`) to confirm.
2. **Oak's Lab Table Order:** Left = Bulbasaur, **MIDDLE = Squirtle**, Right = Charmander. Always pick the **MIDDLE** Poké Ball!
3. **Saffron City Guards Need `Tea`:** Vending machine drinks do **NOT** work in LeafGreen! Talk to the **old woman on Celadon Mansion 1F (front entrance)** to receive the Key Item **Tea**. Giving Tea to any Saffron gate guard opens **all 4 gates permanently**.
4. **Running Shoes:** Received automatically from Prof. Oak's Aide on **Route 3** (east exit of Pewter City) right after beating Brock.
5. **Skip Seafoam Islands Completely:** Once you have **Soul Badge (#5)** + **`HM03 Surf`**, **Fly to Pallet Town** and **Surf south down Route 21** straight to Cinnabar Island! Completely avoids the brutal Seafoam boulder-current puzzle.
6. **Skip Sevii Islands (Islands 1–3) Until Post-Game:** Right after beating Blaine (Badge #7), **Bill** meets you outside Cinnabar Gym and invites you to One Island. **ANSWER "NO"!** Saying YES traps you in a multi-island quest before you can enter Viridian Gym and the Pokémon League.

---

## 5. Step-by-Step Milestones (00 → 14)

---

### Milestone 00 — New Game, Names (Hugo/Clank), Starter (Squirtle) & Oak's Parcel
* **Completion Check:** In Viridian City (or Pallet Town after delivery) with **Squirtle** in party and **Pokédex** obtained.
* **Exact Sequence:**
  1. **Intro & Naming:** Advance Title Screen (`START`/`A`), select `NEW GAME`, advance Help/Controls + Oak's intro, choose **Boy** (`A`). On the `YOUR NAME?` preset menu, press `A` on `NEW NAME`, call **`enter_name("Hugo")`**, confirm `YES` (`A`). Advance to Rival naming, press `A` on `NEW NAME`, call **`enter_name("Clank")`**, confirm `YES` (`A`).
  2. **Player's House (2F → 1F):** *(Optional: withdraw free Potion from bedroom PC at top-left.)* Walk to the **stairs in the top-right corner** to go down to 1F → walk **south** out the front door doormat into **Pallet Town**.
  3. **Trigger Prof. Oak:** Walk **north** into the tall grass gap at the top-center of Pallet Town. Prof. Oak stops you automatically and escorts you into **Oak's Lab**.
  4. **Pick Squirtle:** Walk up-right to the table with 3 Poké Balls. Interact with the **MIDDLE Poké Ball** → confirm `YES` to choose **Squirtle (Lv. 5)**!
  5. **Rival Battle #1 (Clank):** As you walk south toward the lab exit, Clank challenges you with **Bulbasaur (Lv. 5)**. Spam `Tackle` (if you lose, game continues cleanly; winning puts Squirtle at Lv. 6).
  6. **Route 1 → Viridian City:** Exit Pallet Town north onto **Route 1** (talk to the Poké Mart clerk NPC standing along the middle path for a **free Potion**!). Continue north into **Viridian City** and heal at the **Pokémon Center** (southwest).
  7. **Oak's Parcel:** Enter **Viridian Poké Mart** (east side, blue roof) → clerk automatically calls you over and gives **Oak's Parcel**.
  8. **Deliver Parcel:** Walk south back through Route 1 (jump the one-way ledges south to avoid grass!) to **Pallet Town → Oak's Lab** (southeast building) → talk to Prof. Oak → receive **Pokédex** and **5× Poké Balls**.
  9. *(Optional: visit Rival's sister in the northeast Pallet Town house for the Town Map.)* Return north to **Viridian City**.
* **Pitfalls:** You cannot walk past the grumpy old man at the north exit of Viridian City until Oak's Parcel is delivered to Prof. Oak.

---

### Milestone 01 — Viridian Forest & Pewter Gym (Badge #1: Brock)
* **Completion Check:** Earned **Boulder Badge** (`badge_count >= 1`).
* **City Landmarks:** Viridian Mart (east), Pewter Pokémon Center (south), Pewter Gym (northwest, south of Museum).
* **Exact Sequence:**
  1. In **Viridian Mart**, buy **4–5 Potions** and **2–3 Antidotes**. Catch a **Pidgey** on Route 1 or Route 2 (future `Fly` helper) if you encounter one.
  2. Walk **north** out of Viridian City (old man gives you **Teachy TV** and lets you pass) → **Route 2** → enter the gatehouse into **Viridian Forest**.
  3. **Viridian Forest Path:** Go **east** along the bottom, turn **north** up the far-east corridor, follow it all the way to the top, loop **west**, dip slightly south, then go **north** along the far-west path into the northern exit gatehouse. Battle Bug Catchers for EXP; cure Poison immediately if hit by Weedle's `Poison Sting`.
  4. Exit onto **Route 2 North** → enter **Pewter City** → heal at the **Pokémon Center** (south).
  5. **Level Target:** **Squirtle Lv. 13+** (must know `Water Gun` at Lv. 13, replacing `Tail Whip`; `Bubble` at Lv. 7 also works).
  6. Enter **Pewter Gym** (northwest). Defeat the single optional Camper or walk around him, then challenge **Leader Brock (Rock)**:
     * **Geodude (Lv. 12)** — `Water Gun` / `Bubble` (4× super effective OHKO).
     * **Onix (Lv. 14)** — `Water Gun` / `Bubble` (4× super effective, watch for `Rock Tomb` speed drop).
* **Rewards:** **Boulder Badge (#1)**, **TM39 (Rock Tomb)**.

---

### Milestone 02 — Route 3, Mt. Moon & Cerulean City
* **Completion Check:** Reached **Cerulean City** Pokémon Center (`badge_count >= 1`).
* **Exact Sequence:**
  1. Heal in Pewter City and stock **5× Potions + 2× Antidotes**.
  2. Exit Pewter City **east** onto **Route 3** → Prof. Oak's Aide stops you and gives **Running Shoes** (you now move 2× faster!).
  3. Fight Route 3 trainers heading east/north to evolve Squirtle into **Wartortle (Lv. 16)**!
  4. Enter **Route 4 West** → heal at the **Mt. Moon Pokémon Center** right outside the cave entrance. *(Skip the $500 Magikarp salesman inside unless wanted.)*
  5. **Mt. Moon Shortest Path:**
     * **1F:** Walk west, then north up the long western corridor to the northwest corner → go east slightly and take the **ladder down to B1F** (west/center-north). *(Tip: If you see a **Paras** in Mt. Moon, catch it as an optional `Cut`/`Flash` helper.)*
     * **B1F:** Follow the short linear tunnel to the ladder down to **B2F**.
     * **B2F:** Follow the main path east/north past Team Rocket Grunts → defeat the **Super Nerd** guarding two fossils → pick up either the **Helix Fossil** or **Dome Fossil** → continue northwest to the **ladder up to B1F** → walk straight up to the exit ladder onto **Route 4 East**!
  6. Jump the one-way ledges east across **Route 4** into **Cerulean City** and heal at the **Pokémon Center** (west-central).
* **Pitfalls:** Do NOT jump south off Route 4's ledges before reaching Cerulean; once you jump east into Cerulean, you cannot walk back west through Route 4 until you have `Fly`.

---

### Milestone 03 — Rival #2, Nugget Bridge, Bill & Cerulean Gym (Badge #2: Misty)
* **Completion Check:** Earned **Cascade Badge** (`badge_count >= 2`) AND obtained **S.S. Ticket** from Bill.
* **City Landmarks:** Cerulean Center (west-center), Cerulean Gym (east-center), Burgled House (northeast), Route 24 Nugget Bridge (north).
* **Exact Sequence:**
  1. **Do Nugget Bridge & Bill FIRST** (levels Wartortle to Lv. 21+ with `Bite` and unlocks the Cerulean burgled house!):
     * Walk **north** toward **Route 24 (Nugget Bridge)** → **Rival Battle #2 (Clank)**: **Pidgeotto (17)**, **Abra (16)**, **Rattata (15)**, **Bulbasaur (18)**. Use `Water Gun` / `Bite` (Wartortle learns **`Bite` at Lv. 19** — replace `Tackle`!).
     * Defeat all 5 Nugget Bridge trainers + the Team Rocket Grunt at the top → receive a **Nugget** (sell at Mart for $5,000!).
     * Step into the Route 24/25 grass and catch a **Bellsprout** (your `HM01 Cut` helper + Grass backup for Misty!).
  2. Walk **east** across **Route 25** to **Sea Cottage** (far northeast) → talk to **Bill** (currently a Clefairy-like Pokémon), walk to his **PC** and press `A` to separate him → talk to Bill again → receive **S.S. Ticket**.
  3. Return to **Cerulean City** and heal. Buy **5× Super Potions** at Cerulean Mart (southeast).
  4. **Level Target:** Wartortle **Lv. 22+** (knows `Bite`) + Bellsprout (optional backup).
  5. Enter **Cerulean Gym** (east-center) and challenge **Leader Misty (Water)**:
     * **Staryu (Lv. 18)** — spam `Bite` (or Bellsprout `Vine Whip`).
     * **Starmie (Lv. 21)** — Water/Psychic, fast, knows `Water Pulse` (can confuse!) and `Recover`. Spam **`Bite`** (2× super effective Dark Special move!) and heal with Super Potions below 40% HP.
  6. **Exit Cerulean South:** Walk to the **burgled house** (northeast Cerulean—the Police Officer has moved aside now that you helped Bill), walk straight through the hole in the back wall → defeat the **Team Rocket Grunt** in the backyard to recover **TM28 (Dig)** → continue south onto **Route 5**.
* **Rewards:** **Cascade Badge (#2 — enables `Cut` outside battle)**, **S.S. Ticket**, **TM28 (Dig)**.

---

### Milestone 04 — Vermilion City, S.S. Anne (HM01 Cut), Diglett & Lt. Surge (Badge #3)
* **Completion Check:** Earned **Thunder Badge** (`badge_count >= 3`) AND obtained **`HM01 Cut`**.
* **City Landmarks:** Route 5 Underground Path (small brick house east of Saffron's blocked north gate), Vermilion Pokémon Center (northwest), Poké Mart (northeast), Fan Club (southwest), S.S. Anne Pier (south), Vermilion Gym (southwest behind a Cut tree).
* **Exact Sequence:**
  1. On **Route 5**, ignore the blocked Saffron City gatehouse and enter the **small brick Underground Path building** just east of it → walk south underground → emerge on **Route 6** → walk south into **Vermilion City** and heal.
  2. *(Optional)* Visit the **Pokémon Fan Club** (southwest Vermilion), talk to the Chairman (`YES` to listen) → receive **Bike Voucher** (not strictly required since we take Route 12–15 instead of Cycling Road).
  3. **Board S.S. Anne (south pier — requires S.S. Ticket):**
     * Enter 1F main lobby → walk west/north to the stairs up to **2F**.
     * On **2F**, walk **west** down the long corridor → **Rival Battle #3 (Clank)**: **Pidgeotto (19)**, **Raticate (16)**, **Kadabra (18)**, **Ivysaur (20)**. Use `Bite` vs Kadabra and `Water Gun`/`Bite` vs the rest.
     * Continue west up the short stairs into the **Captain's Room** → talk to the seasick Captain to rub his back → receive **HM01 (Cut)**!
     * Exit the S.S. Anne completely (the ship departs permanently once you leave).
  4. **Teach `HM01 Cut` to your HM Helper** (**Bellsprout**, **Paras**, or **Meowth** — **NEVER** Wartortle!).
  5. **Catch Surge's Kryptonite (CRITICAL!):** Walk **east** out of Vermilion onto **Route 11** → enter **Diglett's Cave** (north side of Route 11, right next to Vermilion!). Catch a **Diglett (Lv. 18–22)** or **Dugtrio (Lv. 29, rare)**. Ground-types are **100% immune to Electric** and crush Surge with `Magnitude` / `Dig`!
     * *(Optional: If you have 10+ Pokédex species caught, walk through Diglett's Cave to Route 2 East gatehouse and get `HM05 Flash` from Oak's Aide—not required because our RAM collision map sees through Rock Tunnel's darkness!)*
  6. Heal in Vermilion, **put Diglett/Dugtrio in Party Slot 1** (or switch to it in battle), Cut the small bush southwest of the Pokémon Center, and enter **Vermilion Gym**.
  7. **Vermilion Gym Trash Can Puzzle:**
     * Inspect trash cans until you find **Switch #1**.
     * **Switch #2 is ALWAYS in an immediately adjacent trash can** (up, down, left, or right of Switch #1). If you pick wrong, both switches reset—just repeat systematically.
  8. **Leader Lt. Surge (Electric):**
     * **Voltorb (Lv. 21)**, **Pikachu (Lv. 18)**, **Raichu (Lv. 24)** — **Diglett/Dugtrio `Magnitude` / `Dig` sweeps cleanly** (completely immune to `Shock Wave`, `Thunderbolt`, `Thunder Wave`!). Watch out for Voltorb's `SonicBoom` (fixed 20 dmg) and Raichu's `Quick Attack` / `Double Team`.
* **Rewards:** **Thunder Badge (#3 — enables `Fly` outside battle)**, **HM01 (Cut)**, **TM34 (Shock Wave)**.

---

### Milestone 05 — Rock Tunnel, Lavender Town & Reaching Celadon City
* **Completion Check:** Reached **Celadon City** Pokémon Center (`badge_count >= 3`).
* **Exact Sequence:**
  1. Heal in Vermilion and stock **5× Super Potions + 2× Escape Ropes**.
  2. Walk north via **Route 6 → Underground Path → Route 5 → Cerulean City** and heal.
  3. Exit Cerulean **east** onto **Route 9** (Cut the bush blocking the entrance) → follow Route 9 east to **Route 10 North** → heal at the **Rock Tunnel Pokémon Center** right outside the cave!
  4. **Traverse Rock Tunnel** *(our live RAM `local_map` shows every wall `#` and open tile `.` even without `Flash`!)*:
     * **1F (Section 1):** Follow tunnel east/north to the **northeast ladder** down to **B1F**.
     * **B1F (Section 1):** Follow path west/south, then loop north/west to the **northwest ladder** back up to **1F**.
     * **1F (Section 2):** Head south/west through the middle chambers to the **central-west ladder** down to **B1F**.
     * **B1F (Section 2):** Follow tunnel south and west to the **south-central ladder** up to **1F**.
     * **1F (Exit):** Head south-east straight out the exit onto **Route 10 South**!
  5. Walk south into **Lavender Town** and heal at the **Pokémon Center** (northwest). *(Do NOT climb Pokémon Tower yet—you cannot fight the Marowak ghost without the Silph Scope from Celadon!)*
  6. Exit Lavender Town **west** onto **Route 8** → enter the **small brick Underground Path building** (just north of Saffron's blocked east gate) → walk west underground → emerge on **Route 7** → walk west into **Celadon City** and heal at the **Pokémon Center** (east side)!

---

### Milestone 06 — Celadon City Power-Ups (Tea, Jolteon, HM02 Fly) & Rocket Hideout (Silph Scope)
* **Completion Check:** Obtained **Tea**, **Jolteon**, **HM02 Fly**, and **Silph Scope**.
* **Celadon City Landmarks:**
  * **East:** Pokémon Center + north back-alley entrance leading behind Celadon Mansion.
  * **Center-North:** **Celadon Mansion** (tall building with front door on main road and secret back door via the north alley).
  * **Far-West:** **Celadon Department Store** (massive 5-floor mall).
  * **South-Center:** **Rocket Game Corner** (and Prize Corner next door).
  * **Southwest (behind Cut tree):** **Celadon Gym**.
* **Exact Sequence (Huge Power Spike!):**
  1. **Get `Tea` (MANDATORY for Saffron City):** Enter **Celadon Mansion 1F (front entrance)** → talk to the **elderly woman sitting at the table** → receive **Tea**.
  2. **Get Free `Eevee` (Lv. 25):** Exit Celadon Mansion, walk east to the Pokémon Center, go **north behind the Center** into the narrow back alley heading west → enter **Celadon Mansion's back door** → climb stairs all the way to the rooftop room (**4F**) → pick up the Poké Ball on the table → **Eevee (Lv. 25)**!
  3. **Celadon Department Store Shopping (Far-West Building):**
     * **2F (Right clerk — TMs):** Buy **1× TM31 (Brick Break)** ($3,000). **2F (Left clerk):** Stock **10× Super Potions**, **3× Escape Ropes**, **5× Great Balls**, **3× Awakenings/Full Heals**.
     * **4F (Gift Shop):** Buy **1× Thunderstone** ($2,100) → open Bag and use it on **Eevee immediately** → **Jolteon (Lv. 25)**! Teach Jolteon **TM34 (Shock Wave)** right away!
     * *(Optional 6F Roof Vending Machines: `Fresh Water` heals 50 HP for only $200, `Lemonade` heals 80 HP for $350 — super cost-effective!)*
  4. **Get `HM02 Fly`:** Exit Celadon **west** onto **Route 16** → Cut the small tree **north** of the sleeping Snorlax → walk west through the gatehouse → enter the lone house on the far side → talk to the girl inside → receive **HM02 (Fly)**! Teach `Fly` to **Pidgey / Spearow / Doduo**.
  5. **Rocket Hideout (Under Celadon Game Corner — South-Center):**
     * Enter **Rocket Game Corner** → talk to and defeat the Team Rocket Grunt staring at the **poster** on the north wall → inspect the **poster** (`A`) to open the secret staircase!
     * **B1F:** Head south between the potted plants → take the stairs down to **B2F**.
     * **B2F (Spin Tile Maze):** Navigate the arrow-tile room to the **stairs in the northwest/west corner** leading down to **B3F**.
     * **B3F (Spin Tile Maze):** Navigate the western arrow-tile corridor toward the **southeast stairs** leading down to **B4F**.
     * **B4F (Part 1 — Get Lift Key):** Head to the **northwest table room**, defeat the Team Rocket Grunt guarding it → **press `A` on the Poké Ball he drops on the floor** to pick up the **Lift Key**!
     * **Use Elevator:** Climb back up `B4F → B3F → B2F`, cross back to the **Elevator** on B2F (east side), interact with the elevator door to unlock it with the **Lift Key**, ride the Elevator down to **B4F**!
     * **B4F (Part 2 — Giovanni):** Defeat the 2 Grunts guarding the double doors, walk inside, and defeat **Rocket Boss Giovanni**:
       * **Onix (Lv. 25)**, **Rhyhorn (Lv. 24)**, **Kangaskhan (Lv. 29)** — Wartortle/Blastoise (`Water Gun`/`Brick Break`) sweeps cleanly!
     * **CRITICAL:** After Giovanni vanishes, **walk forward and pick up the `Silph Scope` Poké Ball** he dropped on the floor! Use an **Escape Rope** to exit immediately.
* **Pitfalls:** Do NOT leave B4F without picking up the **Lift Key** (Part 1) and the **Silph Scope** (Part 2) off the ground!

---

### Milestone 07 — Celadon Gym (Badge #4: Erika)
* **Completion Check:** Earned **Rainbow Badge** (`badge_count >= 4`).
* **Exact Sequence:**
  1. Heal in Celadon and keep **Awakenings / Full Heals** (Erika spams `Sleep Powder`!).
  2. Walk to the **southwest corner** of Celadon City, Cut the bush blocking the southern path east, and enter **Celadon Gym**.
  3. Cut the inner bush straight ahead and walk north to **Leader Erika (Grass)**:
     * **Victreebel (Lv. 29)** — `Sleep Powder`, `Razor Leaf`, `Acid`.
     * **Tangela (Lv. 24)** — `Sleep Powder`, `Mega Drain`.
     * **Vileplume (Lv. 29)** — `Sleep Powder`, `Mega Drain`, `Moonlight`.
     * *Strategy:* Lead with **Jolteon** (`Double Kick` / `Pin Missile` / `Quick Attack`) or **Wartortle/Blastoise** (`Bite` / `Ice Beam` if bought) or your Flying helper (`Wing Attack`/`Aerial Ace`). Cure sleep immediately!
* **Rewards:** **Rainbow Badge (#4 — enables `Strength` outside battle)**, **TM19 (Giga Drain)**.

---

### Milestone 08 — Pokémon Tower (Lavender Town) & Poké Flute
* **Completion Check:** Obtained **Poké Flute** from Mr. Fuji inside his house in Lavender Town.
* **Exact Sequence:**
  1. **Fly** (or walk east via Route 7 → Underground Path → Route 8) back to **Lavender Town** and heal.
  2. Enter **Pokémon Tower** (east side of Lavender Town) with `Silph Scope` in your Key Items:
     * **2F:** **Rival Battle #4 (Clank)**: **Pidgeotto (25)**, **Growlithe (23)**, **Exeggcute (22)**, **Kadabra (20)**, **Ivysaur (25)**. Jolteon destroys Pidgeotto; Wartortle/Blastoise handles Growlithe & Kadabra (`Bite`).
     * **3F–5F:** Climb stairs. *(On **5F**, step onto the glowing white **purified pad** in the center for a full free HP/PP heal!)*
     * **6F:** Approach the stairs to 7F → Silph Scope reveals the ghost as **Marowak (Lv. 30)** (uncatchable—KO it with Water moves!).
     * **7F:** Defeat the 3 Team Rocket Grunts in a line → talk to **Mr. Fuji** at the top.
  3. You teleport automatically to **Mr. Fuji's House** → **talk to Mr. Fuji a SECOND time** inside his house to actually receive the **Poké Flute**!
* **Rewards:** **Poké Flute** (wakes sleeping Snorlax on Route 12 and Route 16!).

---

### Milestone 09 — Saffron City Unlock, Silph Co. (Exact Shortest Path) & Sabrina (Badge #6)
* **Completion Check:** Defeated Giovanni in Silph Co. (Master Ball obtained) AND earned **Marsh Badge** from Sabrina (`badge_count >= 5`).
* **Exact Sequence:**
  1. **Unlock Saffron City:** Walk into **any Saffron gatehouse** (Route 5, 6, 7, or 8) with **Tea** in Key Items → the guard drinks it and **opens all 4 Saffron City gates permanently**. Heal at **Saffron Pokémon Center** (southeast).
  2. **Catch Snorlax FIRST (Optional but Crushes Sabrina!):** Fly to Celadon → walk west to **Route 16**, interact with **Snorlax (Lv. 30)** to play the **Poké Flute**, weaken it, and catch it with Great/Ultra Balls! *(If you knock it out by accident, there is a second guaranteed Snorlax Lv. 30 on Route 12!)*
  3. **Clear Silph Co. (EXACT Shortest Path — Skips 90% of the Tower!):**
     * Enter **Silph Co.** (giant center building in Saffron) → take the **Elevator directly to 5F**.
     * **5F Card Key Warp-Bounce Trick (CRITICAL):** Exit elevator → go **west (left)** then **south (down)** the narrow hallway to the bottom → defeat the Team Rocket Grunt → **step onto the teleporter pad right there** (warps you to 9F) → **IMMEDIATELY step back onto that exact same teleporter pad**! This drops you back on 5F on the *other* side of the barrier right next to the **Card Key** on the floor — pick it up!
     * Return to the Elevator → ride to **3F**.
     * **Heal your party now!** On **3F**, go west, unlock the **electronic security door** with the Card Key, and step onto the **teleporter pad** inside → warps you to **7F**.
     * **7F — Rival Battle #5 (Clank):** **Pidgeot (37)**, **Growlithe (38)**, **Exeggcute (35)**, **Alakazam (35)**, **Venusaur (40)**. Jolteon beats Pidgeot; Blastoise beats Growlithe; Snorlax (`Body Slam`/`Headbutt`) or Blastoise (`Bite`) beats Alakazam!
     * *(Optional: Talk to the Silph employee in the same 7F room for a free **Lapras Lv. 25**!)*
     * Step onto the **second teleporter pad** in that 7F room → warps directly to **11F**.
     * **11F:** Defeat the single Grunt, unlock the boardroom door with the Card Key, and defeat **Giovanni**:
       * **Nidorino (37)**, **Kangaskhan (35)**, **Rhyhorn (37)**, **Nidoqueen (41)** — Blastoise (`Water Gun`/`Surf`/`Brick Break`) sweeps!
     * Talk to the **Silph Co. President** → receive **Master Ball**. Exit via Escape Rope or Elevator.
  4. **Saffron Gym (Northeast Saffron — Exact Shortest Warp Sequence to Sabrina):**
     * Step on the **1st warp pad** in the entrance room.
     * Step on the **Top-Right** warp pad.
     * Step on the **Top-Left** warp pad.
     * Step on the **Bottom-Left** warp pad.
     * Step on the **Bottom-Left** warp pad one more time → lands directly in **Sabrina's room**!
  5. **Leader Sabrina (Psychic):**
     * **Kadabra (38)**, **Mr. Mime (37)**, **Venomoth (38)**, **Alakazam (43)**
     * *Strategy:* Psychic Pokémon have **terrible Defense** and huge Special Defense. Hit them with **Physical attacks** (**Snorlax `Body Slam`/`Shadow Ball`**) or Blastoise's `Bite`! Knock out Alakazam fast before it stacks `Calm Mind`.
* **Rewards:** **Master Ball**, **Marsh Badge (#6)**, **TM04 (Calm Mind)**.

---

### Milestone 10 — Route 12–15, Fuchsia City, Safari Zone (Surf + Strength) & Koga (Badge #5)
* **Completion Check:** Obtained **`HM03 Surf`**, **`HM04 Strength`**, and earned **Soul Badge** from Koga (`badge_count >= 6`).
* **City Landmarks:** Fuchsia Center (south-center), Warden's House (southeast, right next to Center), Fuchsia Gym (southwest), Safari Zone entrance (far north).
* **Exact Sequence:**
  1. **Reach Fuchsia via Route 12–15 (No Bicycle Needed!):** Fly to **Lavender Town** → walk **south** down **Route 12** → play **Poké Flute** to wake **Snorlax (Lv. 30)** (catch it if you didn't catch Route 16's!) → continue south/west through **Routes 13, 14, and 15** into **Fuchsia City** and heal.
  2. **Safari Zone (500-Step Limit — Exact Loop for BOTH Gold Teeth & HM03 Surf):**
     * Pay $500 to enter Safari Zone (north Fuchsia). Run straight through—do NOT waste steps exploring grass:
     * **Center Area** → exit **East** into **Area 1 (East)**.
     * **Area 1 (East)** → head north/northwest around the ridge and take the upper-left exit into **Area 2 (North)**.
     * **Area 2 (North)** → weave northwest/west and take the **lower-left/west exit** into **Area 3 (West)**.
     * **Area 3 (West):**
       1. Pick up the **Gold Teeth** item ball on the ground (near the southern/eastern bend).
       2. Enter the **Secret House** (northwest corner of Area 3) → speak to the man inside → receive **HM03 (Surf)**!
     * Exit (walk back or let steps expire—you keep both items).
  3. **Get `HM04 Strength`:** Visit the **Warden's House** (southeast Fuchsia, east of Pokémon Center) → give him the **Gold Teeth** → receive **HM04 (Strength)**.
  4. **Teach HMs Immediately:**
     * Teach **`HM03 Surf`** to **Blastoise** (replace `Water Gun` — 95 power, 100% accuracy, STAB!).
     * Teach **`HM04 Strength`** to **Snorlax** (or a party helper).
  5. **Challenge Fuchsia Gym (Southwest Fuchsia) — Leader Koga (Poison):**
     * The gym has invisible walls—hug the outer right/top perimeter wall and spiral inward to the center (our RAM `local_map` shows invisible walls directly as `#`!).
     * **Koffing (37)**, **Muk (39)**, **Koffing (37)**, **Weezing (43)** — Remember Koffing/Weezing have **Levitate** (immune to Ground!). Sweep with **Blastoise `Surf`**! Watch out for `Self-Destruct`/`Explosion` and Muk's `Minimize` + `Toxic`.
* **Rewards:** **HM03 (Surf)**, **HM04 (Strength)**, **Soul Badge (#5 — enables `Surf` outside battle!)**, **TM06 (Toxic)**.

---

### Milestone 11 — Pallet Town Surf Shortcut, Pokémon Mansion & Blaine (Badge #7)
* **Completion Check:** Earned **Volcano Badge** (`badge_count >= 7`) and **declined Bill's Sevii Islands trip (`NO`)**.
* **Exact Sequence:**
  1. **SKIP SEAFOAM ISLANDS:** **Fly to Pallet Town** → walk to the **south shoreline** → **Surf south down Route 21** straight onto **Cinnabar Island**! Heal at the **Pokémon Center** (south).
  2. **Pokémon Mansion (Northwest Cinnabar — Exact Switch & Drop Path to Secret Key):**
     * **1F:** Walk straight north and take the **first staircase up to 2F**.
     * **2F:** Head east/north to the **Mewtwo Statue** → inspect and toggle switch **ON** → take the nearby stairs up to **3F**.
     * **3F:** Inspect the **Mewtwo Statue** switch to toggle the gates → walk to the broken southern balcony with two floor holes → **jump down the LEFT (westernmost) hole**!
     * **Isolated 1F → B1F:** You land in a locked-off area of 1F → take the stairs right nearby **down to B1F**.
     * **B1F:** Go north/west, toggle the **Mewtwo Statue switch** to open the final barrier → follow the hallway to the far-west room → pick up the **Secret Key** on the table! *(Also grab **TM14 Blizzard** on B1F if Blastoise doesn't have `Ice Beam`!)*
     * Use an **Escape Rope** to exit immediately.
  3. **Cinnabar Gym (Northeast Cinnabar — Quiz Bypass Skips ALL Trainers!):**
     * Unlock the door with the Secret Key. Interact with each room's **Quiz Machine** and enter:
       1. *Caterpie evolves into Metapod?* → **YES**
       2. *There are nine certified Pokémon League Badges?* → **NO**
       3. *Poliwag evolves three times?* → **NO**
       4. *Are electric moves effective against Ground-type Pokémon?* → **NO**
       5. *Pokémon of the same kind and level are not identical?* → **YES**
       6. *TM28 contains TOMBSTONY?* → **NO**
  4. **Leader Blaine (Fire):**
     * **Growlithe (42)**, **Ponyta (40)**, **Rapidash (42)**, **Arcanine (47)** — **Blastoise `Surf` sweeps the entire gym effortlessly!**
  5. **CRITICAL BILL DIALOGUE OUTSIDE GYM:** **Bill** stops you and asks if you want to sail to the **Sevii Islands (One Island)**. **ANSWER "NO"!** He moves to Cinnabar Center, letting you go straight to Viridian Gym and the Elite Four.
* **Rewards:** **Volcano Badge (#7)**, **TM38 (Fire Blast)**.

---

### Milestone 12 — Viridian Gym (Badge #8: Giovanni)
* **Completion Check:** Earned **Earth Badge** (`badge_count == 8`).
* **Exact Sequence:**
  1. **Fly to Viridian City** and heal at the Pokémon Center.
  2. Enter **Viridian Gym** (northeast corner—unlocked now that you have 7 Badges!).
  3. Ride the directional spin-tile lanes toward the **northwest corner** where Giovanni waits.
  4. **Leader Giovanni (Ground):**
     * **Rhyhorn (45)**, **Dugtrio (42)**, **Nidoqueen (44)**, **Nidoking (45)**, **Rhydon (50)** — **Blastoise `Surf` 1–2 shots every single Pokémon!** Keep Blastoise above 60% HP against `Earthquake`.
* **Rewards:** **Earth Badge (#8)**, **TM26 (Earthquake)** (teach to Snorlax or Blastoise!).

---

### Milestone 13 — Route 22 Rival, Route 23 & Victory Road
* **Completion Check:** Reached **Indigo Plateau** Pokémon Center (8 Badges).
* **Exact Sequence:**
  1. Heal in **Viridian City**; ensure your party has **`HM03 Surf`** and **`HM04 Strength`**, plus `Hyper Potions` & `Revives`.
  2. Exit Viridian **west** onto **Route 22** → **Rival Battle #6 (Clank)**:
     * **Pidgeot (47)** → Jolteon `Shock Wave`/`Thunderbolt`
     * **Rhyhorn (45), Growlithe (45), Exeggcute (45), Venusaur (53)** → Blastoise `Surf` / `Ice Beam` / `Blizzard`
     * **Alakazam (47)** → Snorlax `Body Slam` / `Shadow Ball`
  3. Continue west into the **Pokémon League Reception Gate** → walk north up **Route 23** (8 Badge checks + Surf north across the river) into **Victory Road**.
  4. **Victory Road Boulder Switch Puzzles (requires `HM04 Strength`):**
     * **1F:** Push the boulder onto the **circular floor switch** in the center-north to lower the barrier → climb stairs on the upper-left platform to **2F**.
     * **2F:** Push the lower-left boulder onto its circular floor switch → head east/north to the ladder up to **3F**.
     * **3F:** Push the upper-right boulder onto its switch → push the far-west/upper boulder **into the floor hole** (drops to 2F!) → climb/drop back to **2F** → push that dropped boulder east onto the final 2F floor switch to lower the exit barrier → climb out to **Route 23 North** → enter **Indigo Plateau**!
  5. Heal at **Indigo Plateau** (now unlocked as a **Fly** destination!).

---

### Milestone 14 — Indigo Plateau Prep, Elite Four & Champion Clank (Hall of Fame!)
* **Completion Check:** Defeated **Champion Clank** and entered the **Hall of Fame**!
* **Target Final Levels & Movesets:**
  * **Blastoise (Lv. 58–62):** `Surf`, `Ice Beam` / `Blizzard`, `Bite`, `Brick Break` / `Earthquake`
  * **Jolteon (Lv. 54–58):** `Thunderbolt` / `Shock Wave`, `Double Kick`, `Quick Attack`, `Bite`/`Pin Missile`
  * **Snorlax (Lv. 52–56):** `Body Slam`, `Shadow Ball`, `Earthquake` / `Brick Break`, `Strength`/`Rest`
  * *(If underleveled, grind inside Victory Road and heal at Indigo Plateau before entering.)*
* **Indigo Plateau Mart Shopping (Spend All Remaining Cash!):**
  * **25–30× Full Restore** (or **Hyper Potion** + **Full Heal**)
  * **15–20× Revive**
  * Save any **Elixirs / Max Elixirs / Ethers** to refill `Surf` and `Ice Beam`/`Blizzard` PP between rooms!
* **GOLDEN RULE:** Open your Bag and heal EVERY fighter to **100% HP and cure status** between **every single Elite Four battle**!

#### **1. Lorelei (Ice / Water)**
* **Team:** Dewgong (52), Cloyster (51), Slowbro (52), Jynx (54), Lapras (54)
* **Strategy:** **Jolteon** (`Thunderbolt`/`Shock Wave`) sweeps Dewgong, Cloyster, Slowbro, and Lapras! Switch to **Snorlax** (`Body Slam`/`Shadow Ball`) or **Blastoise** (`Bite`) for **Jynx** (beware `Lovely Kiss` sleep).

#### **2. Bruno (Fighting / Rock)**
* **Team:** Onix (51), Hitmonchan (53), Hitmonlee (53), Onix (54), Machamp (56)
* **Strategy:** **Blastoise `Surf`** OHKOs both Onix and hits Hitmonchan/Hitmonlee/Machamp hard. Heal if Blastoise drops below 50% HP against Machamp's `Cross Chop`.

#### **3. Agatha (Ghost / Poison)**
* **Team:** Gengar (54), Golbat (54), Haunter (53), Arbok (58), Gengar (60)
* **Strategy:** Remember Gengar/Haunter have **Levitate** (immune to `Earthquake`!) and are weak to **Ghost/Dark/Psychic**. **Snorlax** is **immune to Ghost (`Shadow Ball`)** and destroys Gengar & Haunter with Physical **`Shadow Ball`** and Arbok with `Earthquake`/`Body Slam`! Use **Jolteon** vs Golbat. Cure `Hypnosis`/`Toxic`/`Confuse Ray` immediately.

#### **4. Lance (Dragon / Flying)**
* **Team:** Gyarados (56), Dragonair (54), Dragonair (54), Aerodactyl (58), Dragonite (60)
* **Strategy:**
  * **Gyarados (56)** → **Jolteon** `Thunderbolt`/`Shock Wave` (4× super effective!).
  * **Dragonair ×2 (54) & Dragonite (60)** → **Blastoise** `Ice Beam` / `Blizzard` (4× super effective on Dragonite!).
  * **Aerodactyl (58)** → **Blastoise** `Surf` or **Jolteon** `Thunderbolt` (fast—watch for `AncientPower`/`Hyper Beam`).

#### **5. Champion Clank (Rival — Squirtle Starter Lineup)**
* **Team & Exact Counters:**
  1. **Pidgeot (Lv. 59)** → **Jolteon** `Thunderbolt`/`Shock Wave` (2×)
  2. **Alakazam (Lv. 57)** → **Snorlax** `Shadow Ball` / `Body Slam` (Physical wrecks Alakazam's low Defense!)
  3. **Rhydon (Lv. 59)** → **Blastoise** `Surf` (4× super effective OHKO!)
  4. **Gyarados (Lv. 58)** → **Jolteon** `Thunderbolt`/`Shock Wave` (4× super effective OHKO!)
  5. **Arcanine (Lv. 61)** → **Blastoise** `Surf` (2× super effective)
  6. **Venusaur (Lv. 63)** → **Blastoise** `Ice Beam` / `Blizzard` (2× super effective; heal through `SolarBeam`/`Sleep Powder`, or finish with **Snorlax** `Body Slam`!)

* **VICTORY:** Defeat Champion Clank → Prof. Oak leads you into the **Hall of Fame** → **POKÉMON LEAFGREEN COMPLETE!**
