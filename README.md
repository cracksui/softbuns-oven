# Soft Bun's Oven (`sbo`)

*by softbuns* — raw Materia Magica output goes in, baked output comes out.

Soft Bun's Oven is a package for the [Mudlet](https://www.mudlet.org/) client that turns
Materia Magica's walls of text — `eq`, item looks, `score`, `aff`, your inventory — into clean,
aligned, colour-highlighted layouts. It also remembers gear you look at so you can compare it,
and can move your prompt into a status bar with HP / SP / ST gauges.

```
── a venomous hook ──────────────────────────────────────────
Type       weapon                Level      13
Worn       wielded as a weapon   Align      50
Weight     0 st 12 pb            Value      4,425 gold
Special    poisoned
Grants     parry 100%  move to block a weapon with your weapon

▸ Weapon
Damage    High pierce   Accuracy  Low
Range     Min           Crit      Max (2x)
```

---

## First-time install

### 1. Get Mudlet

Download and install Mudlet from **https://www.mudlet.org/download/** (version 5 or newer).

### 2. Connect to Materia Magica

1. Start Mudlet. The **Connect** window opens.
2. If Materia Magica is in the list, pick it. Otherwise click **New** and fill in:
   - **Profile name:** `Materia Magica`
   - **Server address:** `materiamagica.com`
   - **Port:** `23`
3. Click **Connect** and log in to your character.

### 3. Install Soft Bun's Oven

**Option A — one line (easiest).** While connected, copy this line, paste it into Mudlet's
command bar (where you type game commands) and press Enter:

```
lua installPackage("https://raw.githubusercontent.com/cracksui/softbuns-oven/main/Oven.mpackage")
```

**Option B — by hand.**

1. Download **[Oven.mpackage](../../raw/main/Oven.mpackage)** (or open `Oven.mpackage` in the file
   list above and click the **↓ Download raw file** button).
2. In Mudlet, open **Toolbox → Package Manager**, click **Install**, and choose the file you
   downloaded. (Dragging the file onto the Mudlet window works too.)

When it's installed you'll see:

```
[Soft Bun's Oven] v0.7.0 by softbuns :: preheated :: raw stream in, baked output out :: type sbo for commands
```

The package is installed into the profile you have open, so if you play several characters in
separate profiles, install it in each.

### 4. Your first five minutes

| Type this | What happens |
|---|---|
| `score` | Your score, reorganised: level and exp-to-level first. This also teaches the prompt bar your max HP / SP / ST. |
| `eq` | Your equipment as a table, with armor and weapon breakdowns. |
| `look <something you wear>` | The item's stats, laid out. Do this for your worn gear once — Oven remembers it, so later items are compared against what you wear. |
| `sbo config bar on` | Moves your prompt into a fixed bar under the text, with gauges, your level and exp to level. |
| `sbo` | The full list of commands. |

Formatted output appears in the main window **and** in a floating **Inspector** window, which shows
the latest result with clickable **◀ older / newer ▶** lines to step back through the last 30.
Drag it by its title bar and resize it from its edges; it remembers where you put it.

---

## What gets baked

Commands work with the same abbreviations the game accepts (`eq`, `equ`, `equipment`…), and through your own
aliases in the game (`alias qr quest request`): Oven reads your alias list quietly once per session and follows
your `alias` / `unalias` changes, so `qr` is a quest request to Oven too.

The **Oven** window has dedicated tabs for Inspector, Character, Upgrades, Help, Log, Chat, Notes, and Route.
Inspector keeps item details and comparisons with Older and Newer history links. `sbo config tabs.auto off`
keeps the current tab visible for incoming reports. Commands that explicitly open a tab, including an AR or
Damage search, bring that tab forward.

**Chat** collects channel talk (`[CLAN] Name: '...'` and the channel's news, NOVICE), yells, shouts,
announcements, hints (`Local Hint: ...`), tells and says, in the game's own colours, with the time. Type
`channel` once so Oven knows the game's channel names. A row of chips along the top - `All · CLAN 2 · Tells` - picks what to show; each channel
gets its chip the first time it speaks, and its count is what you haven't read. Right-click a chip (or
`sbo chat mute clan`) to keep a channel out of All; click it to read it on its own. The main screen is unchanged.

| Command | Becomes |
|---|---|
| `eq` | slot table with short slot names, empty slots marked, and each item's AR and affects (from items you've looked at); armor table with the weakest location highlighted, defenses, weapon damage breakdown |
| `look` / `examine` / `identify` an item | stat grid, keywords, flags, affects, relics, weapon block, description |
| `ex` / `look` a creature | its description, then what it is using |
| `i`, `look in <container>` | one item per row, stack counts, capacity footer |
| `score` | level, exp to level and how long the next level will take at this session's pace; vitals and attribute gauges, standing, kill record |
| `aff` | resistances, spell and racial affects with their modifiers |
| `level` | exp needed for each upcoming level, what's still to go and how long it'll take at this session's pace |
| `skills spells`, `skills prof` | one row per skill: ★ class-recommended, school/type, SP, complexity, a learned gauge |
| `quest info` / `quest status` | your quests with progress gauges and next phase; a quest's page with levels, master, rewards, story and phases (✓ done, ▶ next) |
| `train` | attributes and vitals with current/max gauges, practice cost, and how many times you can afford each |
| `prac` / `prac all` at a trainer | every skill the trainer lists, one row each with a learned gauge, sorted by progress; ★ class-recommended skills, called out on top |
| `help <topic>` | the help page opens in the Inspector's **Help** tab, exactly as the game sends it |

## Quest tracker

Pin quests to an MMO-style **quest HUD** - a small translucent panel in the top corner of the game
screen - drag it anywhere (`sbo window reset` puts it back, `sbo config quest.side left|right` picks the
corner, `sbo config quest.opacity 0-100` how see-through it is): click **pin** under `quest info`
(or `sbo quest pin <id>` / `sbo quest pin all`, which quietly checks `quest info` and pins the unfinished quests it lists). A quest you take with `quest request` is pinned for you (`sbo quest autopin off` to stop). Each pinned quest shows its progress and its steps
(done ones greyed out, the next one marked ▶; they update as you finish them) - `sbo config quest.blurb on` adds the quest's description, which often
holds hints - updates whenever the game shows that quest, and re-checks quietly when you click it
(or `sbo quest refresh`). When Oven can place the next step - an NPC it has seen, a creature you've
killed somewhere, or a room on the map by name - the HUD shows where (green: the room the game names for that step; orange: one Oven found itself, a good guess),
and **`sbo quest go`** runs you there. A finished quest shows ✓ complete (and who to return to) and stays until you turn it in with `quest
complete` - then it comes off the HUD by itself (or click it to clear it sooner). Abandoned quests unpin themselves as soon as the game reports it.

Quests with a time limit show the time left next to their name on the quest panel (orange under 30
minutes, red under 10), and the prompt bar shows the one running out soonest (`quest 8h16m`). The game
gives limits in Alyrian minutes; one is 15 real seconds.

The game's `where is` only points at things in the area you're in. Oven remembers each answer as a
room (following the directions on the map), so `sbo go food` works from anywhere; for something it
hasn't found yet, it asks the game (walking to the right area first, if another area has it). While
you're idle it also learns each area's features by itself, one question at a time
(`sbo config map.wherelearn off` to stop).

The Sigil Underground world view uses [Annwn’s Ogle Alyria tiles](https://annwn.info/tools/map/?plane=8),
version 1792777045, assembled at one pixel per room. Alyria is drawn from Annwn's Alyria tiles (version 1792776878) the same way - the game's own map in Annwn's colours, for display only (`sbo config map.annwn off` for Oven's own colours). The world view falls back to the original
bitmap while the display file is unavailable. Travel planning uses the Annwn map: black is rock (impassable, except rooms you have stood in or seen an exit lead to), and each other colour - the colour of the room's symbol on the game's ASCII map - is priced by the terrain the game reported in the rooms of that colour you have walked.

## Combat planner

Read `score`, `eq`, `skill prof`, and `skill spells` on the character you want to plan. Use
`sbo combat plan general` for routine buffs, `sbo combat plan boss` for a pre-pull buff order
and situational responses, or `sbo combat plan combat` for a simulated combat sequence.
The summary puts recommended actions first. Click **Abilities** for the complete list and
checkboxes, then **Summary** to return. You can also type
`sbo combat plan boss off spell shield` and use `on` to restore it.
Settings are saved separately for each character and plan.

Set the boss’s traits with, for example, `sbo combat plan boss traits physical spells poison`.
Use `sbo combat plan boss reagents off` to exclude abilities that consume reagents.
The combat scenario accepts `set seconds`, `set targethp`, `set incoming` (HP/s after armor),
`set regen` (HP/s), `set melee` (DPS), `set sp`, and `set st`. Use `auto` in place of a
number to remove an override. With no incoming damage estimate, the timeline only models output.

The timeline allows one chosen action per round plus auto-attacks. Its default round is three
seconds, and an action that takes longer occupies multiple rounds. Set `round` to change the
round length or `castmelee` (a percentage) to adjust auto-attack output during casting.
The sequence search compares cooldown, resource, and buff states through the full scenario.
It keeps up to 48 distinct states per round and uses a smaller cap for longer scenarios or
larger action sets. The Abilities view reports when that cap pruned sequences. With a target HP estimate, it prefers a surviving kill and compares time to kill.
Without a target HP estimate it compares the damage of surviving sequences at the horizon.
Backstab uses the weapon formula. Other HP estimates use proficiency, documented help
multipliers and scenario conversions (`damageunit` and `healunit`), since a help multiplier
does not specify HP. Use `sbo combat plan combat measure 200 cure light` to override an estimate
with observed HP per use. Use `measure auto cure light` to remove it. Use `traits aggressive`
for an aggressive NPC and set known immunities with traits such as `immune-bash`.
Use `resist bash 20` for a scenario where bash loses 20% of its damage. The planner averages
mitigation across listed damage types and applies `resist spell` as an additional spell reduction.
Use `resist bash auto` to clear the override.

The combat abilities view lists inputs for effects whose magnitudes depend on the matchup or
are absent from help. `kickland` and `kicklocation` are percentages. A value of 120 for
`kicklocation` models 20% more Kick damage from Martial Arts hit locations. `maextra` supplies
average extra damage per round for a compatible melee weapon. With the `blood-kicks` trait,
`freekicks` adds expected kicks per round alongside normal attacks. `layoutloss` adds incoming
HP/s for one round after Lay Out, and `curecombat` sets the percentage of Cure Light healing
retained in combat. `flagthroat` adds threshold points when Raise Black Flag appears in your
current affects. Use `traits panicked` for Feeding’s skill-power bonus or `feed-bane` for a
target that wards Feeding off. Model successful Feeding paralysis in full rounds with
`feedparalyze` and supply the bonus from an active Hemophage with `hemophage`. The
`kickstumble` percentage estimates lost rounds after a failed Kick. Lay Out can consume
axes from the `axes` budget based on skill power, with the bonus set by `layoutaxe`.
Set `targethp` and `throatland` to include a conditional Slit Throat finish. The timeline
explicitly marks a projected win that depends on the finisher landing. Open **Abilities**
to see captured skills and spells missing a model or a help page.
Results are advisory. The planner does not send any combat commands.

## Bosses (`sbo boss`)

- `sbo boss tiers` shows the seven tiers from `help boss`. Search results and next-boss suggestions include the matching tier description.
- `sbo boss find Hellbent` searches boss names and clues. Add a tier first to narrow the search, as in `sbo boss find 5 Hellbent`.
- `sbo boss next 1 [text]` asks the game which tier 1 bosses you can still get credit for and shows the first match with its clue.
- `sbo boss sync` saves your credited kills and first-kill dates for this character. Type `score` first if Oven hasn't seen your character name this session. `sbo boss status` shows the saved count, and search results show any saved kill dates.
- `sbo boss where` asks the game about the current area and displays its reply as usual.

If the game pages a kill or todo list, press `c` to continue to the total.

## Getting around (`sbo go`)

Use `sbo go 695,764` for a wilderness tile on your current world map, or name the map with
`sbo go Alyria [695, 764]`. Use the same form for other planes, such as
`sbo go Faerie Plane [438, 299]`. The route displays the map and coordinates. To target an
interior room, use its room number or name.

One planner works out every trip (`sbo go`, the go ▸ links, `sbo quest go`, a double-click on the map): the
way with the shortest estimated travel time, including expected rest. It joins up everything Oven knows:

- **places** (towns, buildings): their rooms and exits on the map, special exits too (`enter portal`,
  `sayto kalied e`), and the game's `where is` for a feature in the place you're in (its path, walked);
- **the wilds**: every room of the world map, walked by its terrain - what each terrain costs is learned from
  your stamina as you go (a road a fraction of salt water), and a move the game refuses is walked around after;
- **gates**: where a place and the wilds meet, learned every time you cross (however you moved);
- **signpost runs** (the cheapest way across the wilds), **rides** (Ganuk, balloons, passages), **clan gohall**,
  **worldgates** (where `time` says they are now) and **recall** - to where `recall list` says it goes from where
  you stand (Oven asks it there first, and learns each recall point's room the first time it lands you in it).

A walk inside the place you're in just goes; longer trips show the route, estimated time, stamina and fare.
Oven prefers a route you can afford when it knows how much gold you're carrying. Type `y` to go or `n`
to stay. Oven's **Route** tab highlights the current leg, shows what comes next, and keeps the last route until
you accept another. With tabs off, the route opens in its own panel. If a replan raises the fare or adds a paid ride, recall or clan-hall hop, Oven shows the new
route and asks again. If the nearest matches for a name have no route you can take, Oven checks farther
matches. A place whose way in Oven
hasn't learned yet: it takes you to its spot on the world map and stops there for you to step in (that's
learned, and next time it goes on in). Long walks rest first when your stamina is short.

## Comparing gear

Every item you look at is remembered (it survives logging out). Items, loot, kills, deaths and what's
in each room are kept in a database in your profile folder (`oven.db`), so nothing has to be capped.

- **Automatic:** look at an item and it's compared with whatever you wear in that slot
  (run `eq` and look at your worn item once so Oven knows it).
- **Pin one item:** `sbo eq compare against <name>` (or click **pin for comparing** under an item in the
  Inspector) — everything you look at next is compared against it. Handy in shops. `sbo eq compare against` stops.
- **Any two:** `sbo compare` compares the last two items you looked at;
  `sbo compare hook vs dagger` compares any two remembered items by part of their names.
- `sbo eq items` lists what Oven remembers.
- `sbo eq learn worn` looks at every worn item Oven doesn't know yet (the `?` in `eq`) in one go, quietly,
  then shows your `eq` again with their stats filled in.
- `sbo eq learn carried` does the same for everything you carry, then looks inside each container (bags,
  backpacks) and at what's in them, and shows your inventory again. If the game won't let Oven look at an
  item while it's in a container, it says so after the first try and skips the rest.

Green marks the better value in each row.

**Gear score.** Every worn item gets a score from your **build**: each stat times how much it matters
to you (+1 strength might count 3, +1 hp 0.2). Looking at an item shows its score against what you wear
there (`+5.5 (+31%) upgrade`), comparisons start with it and end with a **score breakdown** (each
stat's points, as value × weight, for both items).

**Upgrades.** `sbo eq upgrades` checks the gear you carry (including bags you've looked in).
Add `all` to search everything Oven has seen, or a weapon type such as `hook` to compare just that
type. By default it ranks armor protection or weapon damage per hit first, then uses other stats
to break ties. It uses your last `eq`, item requirements, and set bonuses, and tests each position
for paired slots.
Use `offense`, `defense`, `casting`, or `recovery` to rank by one goal. Check any flagged
requirements and effects before replacing your gear. Martial arts comparisons include an
illustrative active round when the swap changes weapon compatibility. Click a suggestion or use
`sbo upgrades 2` for the item comparison.

The build starts from your class (Materia Magica's 16 classes each map to monk, melee, caster, healer,
thief, tank or paladin - and Oven reads `help classes` to place any it doesn't know by their group); `sbo eq build` shows the weights, `sbo eq build set strength 4` changes one, `sbo eq build pvp`
makes and switches to a new build, `sbo eq build reset` / `sbo eq build auto` go back. Stats already at their
maximum in `score` (Strength 20/20) count a quarter, since more of them is mostly wasted; `sbo eq build` shows
where each stat stands and, once you've read your race's help page, your race's maximums. Race pages'
weapon bonuses count too (a dwarf's +10% with bashing weapons makes a maul score higher; where a page
names no number, 10% is assumed - `sbo eq build set weapon:staff 20` sets your own). Your race's built-in
weaknesses, which the game reports as you log in (a sahuagin's *maladapted*: disease resistance -25), make
matching resistances on gear count for more.

Armor comparisons show the estimated damage change for hits to each affected body part. Swaps that improve offense at the cost of armor protection appear under **Offense trade-offs**. Use `sbo upgrades offense` to rank by offense alone.

Use `sbo eq upgrades ar [slot <slot>]` to compare overall armor mitigation across your body regions.
Oven counts base AR and saved `ar` and `ar-*` modifiers and shows the net AR change at the slot.
Swaps that improve slot AR while reducing overall protection are marked **Armor tradeoff** and excluded
from Bazaar upgrade searches. Use
`sbo eq upgrades dam [weapon <type>]` to compare estimated damage per round, including the character's weapon
proficiency, accuracy, and critical hits. Results also show listed damage, Martial Arts, and a warning when a
swap loses Backstab. `sbo upg all` shows both kinds of upgrades. `sbo vendor upgrades` uses the same
comparisons and adds prices and Bazaar directions. The **Upgrades** tab has All, AR, Damage, and Bazaar views,
slot or weapon-type filters, and numbered pages. **Details** and **Compare** send the report to Inspector in the background and keep the upgrade list in place. Annwn lookups run one at a time and show locations, drops, and sellers when the item page
matches. **Current area** pins the area you are in and checks all eligible candidates for a local source,
including candidates outside the current page. Matches appear as lookups finish. **Clear area filter**
restores the full list. With Oven tabs disabled, these searches print in the main console. Gear requiring
a race change or above its stated maximum level is hidden by default. **Show restricted gear** reveals
it for both views until you toggle it off or restart Oven.
Sources show the recorded death count for the area across all characters in the profile. Older deaths count
when their recorded room can be matched to an area on the map.

**Bazaar.** `sbo vendor upgrades 10000 250000` checks which wearable candidates from your item database
are for sale within an inclusive gold range. It uses the same net AR and flat weapon damage comparisons as
the Upgrades tab and shows the raw change, price, and vendor by equipment slot. Results open in Upgrades
with inline Details and Compare links. Add `weapon hook` for hooks or `slot hands attr *-fists` for hand
armor with fist attributes. Oven searches shared name fragments, advances its own result pages, and
waits out the game's vendor cooldown. Use `sbo stop` to see partial results.

## What Oven reads from the game's data (GMCP)

Materia Magica sends some things as data alongside the text, and Oven uses that wherever it can: your level and
exp to level (the bar stays current without `score`), your HP/SP/ST as they change (the bar's gauges move
mid-fight, between prompts) and their maximums, attribute maximums, quest steps as you finish them, room flags, the exact
target room of quest steps (`sbo quest go`), the creature you're fighting (kills are stored with its mob number and
race, deaths with what you were fighting) and your race's built-in weaknesses. With the game's `combat mode mxp` (combat text replaced by data, see `help combat`),
Oven shows a line above the prompt bar while you fight - each target's health bar and name, and with one target
how the fight's going - and draws one line per round in the game text (your hits and misses and theirs, out of
reach) with a summary when the fight ends (`sbo config combat.bar off` / `combat.lines off`, or `sbo config combat off` for both). What GMCP doesn't send - mail,
your group's lowest health, mount stamina - still comes from the prompt.

For aligned rounds built from the game's full combat text, run `combat mode verbose` in Materia Magica and
`sbo config combat.aligned on` in Oven. This display is off by default. It uses fixed-width attack cells
and keeps other game messages visible. It takes round totals from available HP readings. When individual HP loss is unavailable,
`~45%` means average hit severity on an approximate weakest-to-strongest scale of the game's damage words.
`x3/1` means three hits including one critical hit. Unknown damage words remain visible. Use `sbo config combat.aligned off` to restore
the regular display. `combat mode mxp` restores the game's MXP output. Use `sbo debug combat [enemy]` to replay the latest matching verbose fight from
your local `oven_record.txt` in the Inspector. Save a fight with `sbo debug record save` first.

## Commands

Use single quotes for a mob name with spaces, for example
`sbo wait 'wise old hermit' sayto hermit I like you!`. Match the name or phrase
as it appears in the room. Leaving the room or using `sbo stop` cancels the watch.

Every part of the screen has one word, used for its command, its title and its settings: the
**inspector**, **help**, **log**, **chat** and **notes** tabs, the **quest** panel and the **map** panel. The word on
its own opens that part (`sbo log` opens the Log tab, `sbo map` the map panel); `sbo help {word}` lists
its commands. Every setting lives under `sbo config`, named after the part it changes (`chat.mirror`,
`quest.opacity`, `bar.width`).

Any start of a word works when only one command starts that way, like the game's own `que re`:
`sbo e up` is `sbo eq upgrades`, `sbo conf bar.w 12` is `sbo config bar.width 12`. When a start fits
more than one (`sbo co`: compare or config), Oven lists them rather than guessing. `oven` works as
well as `sbo`.

```
sbo                          the menu
sbo go {what}                to a trainer, shop, quest, NPC, place, room #,
                             bookmark, or a "where is" feature (food, bank…):
                             the quickest estimated route (below)
sbo wait <mob> <command>      check this room every five seconds and run the command once when the mob appears
sbo map exits [room]         list special exits across the map or from one room
sbo map exits find <text>    search commands and both ends of an exit
                             select matches, then Remove selected and confirm once
sbo map exits add <from> <to> <command>
sbo map exits remove <from> <command>
sbo go resume                replan a stopped route from your current room
sbo loot corpse              inspect a corpse and take one item at a time; sbo stop cancels
sbo cook [recipe]            the NPCs from help 2688 that can grant a culinary mark: who has had your index card's meal, with go ▸ to the rest - those whose race likes the meal first (look at the meal, and at each NPC, to learn them); areas by map (Alyria, Alyria Underground, Sigil Underground, others), nearest first
sbo marks [area|word|here]   the marks you can still get (not had, your level; left out: ones your race, class or a mark you
                             have rules out), by area - by map (Alyria, Alyria Underground, Sigil Underground, others), nearest
                             first, as the crow flies; an area or word lists them with pin ▸ (to the quest
                             panel) and go ▸. Grey: needs something first (alignment, a stat, another mark, a past class), with
                             what. From mark list (type it once) and mark info
sbo marks learn              reads mark info for every mark you can still get, one after another, so each has its area; sbo stop ends it
sbo blackjack [hands]        give the dealer a voucher and play each hand by basic strategy until the vouchers run out; sbo stop ends it
sbo hangman [games]          play hangman game after game until your games of hangman run out (or [games]) - a new one held
                             before each game (each uses up the one you hold); each guess is the letter in the most words that still fit
                             (your computer's word list, or oven_words.txt in the profile, plus every word the game shows you)
sbo limbo                    find down and say yes to the hermit; keeps searching until you leave Limbo
sbo stop                     cancel Oven’s active actions and show elapsed time and progress
sbo item {text}              find an item: what you have (and in which bag), what you've
                             looked at and their saved stats, shops that sell it (nearest first, [go]),
                             where it was picked up, quests that ask for it, and Annwn sources
                             when a single item is selected

sbo eq                       equipment and items (shown in the Inspector)
    compare [{a} vs {b}]     the last two items looked at, or two by name
    compare against [{item}] compare every look to one item; no item: stop
    upgrades [all|{n}]       best upgrade per slot; n: its full comparison
    learn [worn|carried]     look at items Oven doesn't know (both if left off)
    items                    the items Oven remembers
    build [{name}|set|reset|auto]   gear-score weights

sbo quest                    the quest panel
    pin {id|all}             onto the panel
    unpin {id|all}
    go [{id}]                to the next step
    refresh [{id}]           re-check pinned quests

sbo map                      the map panel, centred on you
    find {what|#}            NPCs, tags, rooms, nearest first (#: centre the map)
    shops [{item}]           shops you've listed, or who sells an item
                             (a shop is listed by itself when you stop in it)
    signposts                signpost runs and where each ends
    mark [{name}]            bookmark this room; no name: list them
    unmark {name}
    highlight [{what}]       light up every room with it (a traveler's path, trainers…);
                             "trainer in rune" narrows to an area; nothing: clear
    load [{file}]            load a map file

sbo inspector                the Inspector tab
    clear                    empty its history

sbo log                      the Log tab
    kills                    what you've killed, counts and exp
    loot [{text}]            pickups and where; text searches
    deaths                   recent deaths, with what led up to them
    session                  exp/hour, time and kills to the next level
    reset                    start a fresh session
    clear kills|loot         wipe all-time history (asks first)

sbo chat [{channel}|all]     the Chat tab
    mute / unmute {channel}  keep a channel out of All
    remove {channel}         drop a channel's chip
    clear                    empty the Chat tab

sbo notes                    the Notes tab: notes you keep, each with the room you
                             wrote it in ([go] walks back); type in its box + Enter
    add {text}               keep a note
    find {text}              only the notes with it
    remove {n}               remove note number n

sbo help [{word}|all]        the Help tab: the menu, one word's commands, or all

sbo window                   where the panels sit
    restore                  back where you put them
    reset                    back to the defaults

sbo version                  the version you have
    update [force|{file}]    get the newest (force: reinstall; or a local .mpackage)

sbo debug
    raw                      the last output as the game sent it
    gmcp                     what the game sends over GMCP
    samples on|off           log raw output to oven_samples.txt
    record start [{minutes}] record everything to oven_record.txt
    record stop
    record save [{note}]     save the last few hundred blocks

sbo config                   every setting, grouped, with its value
sbo config {name} {value}    change one (sbo set works too)
```

Shortcuts: `sbo compare` and `sbo upgrades` work without `eq`.

Click **Stop** just above the input field to run `sbo stop`. The button appears while Oven has an action you can cancel. The lower bar shows the active action, such as `GO: <leg>` or `WAIT: <mob>`.

### Settings (`sbo config`)

```
Display        formatting on|off · main replace|keep · window on|off · tabs on|off
               tabs.auto on|off · font {n}
Inspector tab  inspector.mirror on|off
Help tab       help.window on|off · help.mirror on|off
Log tab        log.mirror on|off
Chat tab       chat.mirror on|off
Quest panel    quest.hud on|off · quest.autopin on|off · quest.blurb on|off
               quest.side left|right · quest.opacity 0-100
Map panel      map on|off · map.panel on|off · map.card on|off · map.shoplist on|off
               map.wherelearn on|off
               signposts.look on|off
Prompt bar     bar on|off · bar.mode gauges|raw · bar.session on|off · bar.session.style full|short
               bar.session.place top|bottom · bar.width {n} · bar.lines {n} · bar.font {n}
               bar.bg {r g b} · bar.blanks on|off
Combat bar     combat on|off · combat.bar on|off · combat.lines on|off · combat.aligned on|off
Equipment      eq.autocompare · eq.pickuplook · eq.stats · eq.empty · eq.donation (on|off)
               eq.slots short|full · eq.gamecolors on|off
Updates        update.auto on|off · record.window {n} · prompt {pattern}
```

`*.mirror` also shows that tab's output on the main screen. A number setting goes back to its default
with `default` (`sbo config bar.width default`).

Older commands (`sbo run`, `sbo eqstats off`, 0.51's `sbo gear` and `sbo places`…) still work; the first
time you use one, Oven tells you its new form.

### Alyrian clock

The top bar shows Alyrian time after the game reports it. Click the clock to sync it, or use
`sbo time`. Run `sbo time until 6:00am Dawn` to pin the real time left until the next 6 a.m.
The label is optional, and 24-hour times also work. One Alyrian minute takes 15 real seconds.
Use `sbo time clear` to remove the countdown.

## Updating

Type **`sbo version update`** (or click the version tag at the right end of the prompt bar). Oven checks this page for a newer version and installs it, keeping your
settings and remembered items. You'll also get a one-line notice when you log in if an update
is out. `sbo version update force` reinstalls even if you're current.
Oven tries `curl` first (`curl.exe` on Windows) and retries through Mudlet's downloader if it fails.
If both fail, the console shows the error from each.

Want it hands-free? **`sbo config update.auto on`** checks every couple of minutes and installs new
versions by itself.

## Troubleshooting

- **Nothing is formatted.** Check you installed into the profile you're playing (Toolbox →
  Package Manager should list *Oven*), and that `sbo config formatting on` is set. Type `sbo` to see the current
  settings.
- **A layout looks wrong or something is missing.** Type `sbo debug raw` to see exactly what the game
  sent. Very short replies (one line) are left untouched on purpose.
- **The Inspector window disappeared.** `sbo config window on`. If it's off-screen, drag it back by its title
  bar or resize the Mudlet window.
- **The prompt bar overlaps something or looks off.** `sbo config bar off` puts the prompt back in the
  text. `sbo config bar.mode raw` shows the prompt as the game sends it instead of gauges.
- **Level / exp to level on the bar is out of date.** It's taken from your last `score`; type
  `score` to refresh it.
- **`sbo version update` says the download failed.** Check your internet connection, or reinstall by hand
  (step 3 above) — your settings are kept either way.

## Removing it

**Toolbox → Package Manager**, select *Oven*, click **Uninstall**. Your settings and remembered
items stay in your Mudlet profile folder (`oven_*.lua`) in case you reinstall; delete those files
too if you want a completely clean slate.

---

## Development

Source is `src/Oven.lua`. Game output is read in **blocks** (everything up to a prompt, with the commands that
caused it, the GMCP that changed and each line's colour). Recognisers registered with `M.addBlockKind` decide what a
block is (`room`, `help`...); readers registered with `M.addBlockReader(name, kind, fn)` only see blocks of their
kind - e.g. room NPCs are read only from room views whose name matches GMCP's `room.info`.

**Tests:** `pip install lupa`, then `python3 tests/run.py`. They load Oven under Lua 5.1 (what Mudlet runs) with
Mudlet stubbed out and replay recorded game output (`tests/fixtures`) through it: room views, help pages, kills,
loot, GMCP, the recorder, updates, and an in-session upgrade from the previous version. Fixtures come from
`sbo debug record save` recordings with other players renamed and chat and private GMCP left out - never commit a raw
recording.

**Releasing:** bump `M.version` in `src/Oven.lua`, run `python3 build.py` (runs the tests and won't build if any
fail, then writes `Oven.mpackage` and `VERSION`), commit all three and push. Players get it with `sbo version update`.

MIT licensed — see [LICENSE](LICENSE).
