#!/usr/bin/env python3
"""Oven's tests: load src/Oven.lua under Lua 5.1 (what Mudlet runs) with Mudlet stubbed out, and
replay recorded game output through it.

    pip install lupa
    python3 tests/run.py            # all tests
    python3 tests/run.py rooms kills   # only tests whose names contain one of these words

Fixtures in tests/fixtures are excerpts of `sbo record save` recordings, cleaned up: other players
renamed, chat and private GMCP (quests, gold) left out. Never commit a raw recording.
"""
import atexit, os, re, shutil, subprocess, sys, tempfile, traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "stubs"))
import sql as stub_sql
from pathlib import Path
from lupa import lua51

SRC = open(os.path.join(ROOT, "src", "Oven.lua"), encoding="utf-8").read().replace("@@REPO@@", "x/y")
STUBS = open(os.path.join(HERE, "stubs", "mudlet.lua"), encoding="utf-8").read()


# every test's profile folder (and real.py's copy of your profile) is removed when the run ends - they used to stay
# in /tmp, one per test, and filled it (117,445 of them, 20 GB, 2026-12-02)
TEMP_PATHS = []


def remove_temp_paths():
    os.chdir(ROOT)
    for path in TEMP_PATHS:
        if os.path.isdir(path): shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path): os.remove(path)


atexit.register(remove_temp_paths)


def fixture(name):
    return os.path.join(HERE, "fixtures", name)


class Oven:
    """A fresh Lua 5.1 runtime with Oven loaded, its profile folder a new temp dir."""

    def __init__(self, before="", src=SRC, prev=None):
        self.home = tempfile.mkdtemp(prefix="oven_test_")
        TEMP_PATHS.append(self.home)
        os.chdir(self.home)
        self.L = lua51.LuaRuntime(unpack_returned_tuples=True)
        stub_sql.install(self.L)
        self.L.globals().OVEN_TEST_HOME = self.home
        self.L.execute(STUBS)
        if not os.environ.get("VERBOSE"):   # what Oven would show in Mudlet; VERBOSE=1 to see it
            self.L.execute("io.write = function() end; print = function() end")
        self.L.execute("gmcp = {}")
        if before:
            self.L.execute(before)
        if prev:
            self.L.execute(prev)
        self.L.execute(src)
        # as if the session's alias list had been read (game_aliases tests that part)
        self.L.execute("sbo.cfg.samples = false; sbo.aliasesAsked = true")
        # Route fixtures skip recall-list probes unless the test opts into recall.
        self.L.execute("""local disabled = os.time() + 10^9
          sbo.cfg.recallReadyAt = disabled
          local ask = sbo.recallToAsk
          sbo.recallToAsk = function(used)
            return sbo.cfg.recallReadyAt ~= disabled and ask(used)
          end""")
        self.sbo = self.L.globals().sbo

    def lua(self, code):
        return self.L.execute(code)

    def ev(self, expr):
        return self.L.eval(expr)

    def rows(self, q):
        t = self.L.eval('sbo.dbRows([[%s]])' % q)
        return [dict(r.items()) for r in t.values()]

    def set_gmcp(self, name, val):
        self.L.eval('''function(name, val)
          local top, sub = name:match("^([^.]+)%.?(.*)$")
          local f = loadstring("return " .. val); local v = f and f()
          gmcp[top] = gmcp[top] or {}
          if sub == "" then gmcp[top] = v else gmcp[top][sub] = v end
        end''')(name, val)

    def block(self, lines, cmds=(), fg=None):
        """One block through the pipeline; returns the kinds it was recognised as."""
        f = self.L.eval('''function(lines, cmds, fg)
          local b = { lines = {}, cmds = {}, prompt = true, fg = {} }
          for k, v in pairs(fg or {}) do b.fg[k] = v end
          for i = 1, #lines do b.lines[i] = lines[i] end
          for i = 1, #cmds do b.cmds[i] = cmds[i] end
          local names = {}
          for n in pairs(sbo.onBlock(b)) do names[#names + 1] = n end
          table.sort(names)
          return table.concat(names, ",")
        end''')
        return f(self.L.table_from(list(lines)), self.L.table_from(list(cmds)), self.L.table_from(fg or {}))

    def replay(self, path):
        """Every block of a recording, GMCP replayed alongside; returns the kinds, one per block."""
        out = []
        for b in read_recording(path):
            for n, v in b["gmcp"]:
                self.set_gmcp(n, v)
            out.append(self.block(b["lines"], b["cmds"], b["fg"]))
        return out

    def feed(self, *lines):
        """Lines as Mudlet hands them to the line trigger."""
        for l in lines:
            self.L.globals().line = l
            self.L.eval("sbo.onLine()")


def read_recording(path):
    raw = open(path, encoding="utf-8").read().split("\n")
    out, cur, i = [], None, 0
    while i < len(raw):
        l = raw[i]
        if l.startswith("===== "):
            cmds = l.split("cmd=")[1].split(" | room=")[0].split(" ; ")
            cur = {"cmds": [c.strip() for c in cmds if c.strip()], "gmcp": [], "lines": [], "fg": {}}
            out.append(cur)
        elif l.startswith("#####"):
            cur = None
        elif cur is not None and l.startswith("@gmcp "):
            while l.endswith("\\") and i + 1 < len(raw):
                i += 1
                l += "\n" + raw[i]
            name, val = l[6:].split(" = ", 1)
            cur["gmcp"].append((name, val))
        elif cur is not None and l.startswith("@fg "):
            for run in l[4:].split():
                rng, c = run.split("=")
                a, _, b = rng.partition("-")
                for k in range(int(a), int(b or a) + 1):
                    cur["fg"][k] = c
        elif cur is not None:
            cur["lines"].append(l)
        i += 1
    for b in out:
        while b["lines"] and b["lines"][-1] == "":
            b["lines"].pop()
    return out


def eq(got, want, what=""):
    if got != want:
        raise AssertionError(f"{what}: expected {want!r}, got {got!r}")


# --------------------------------------------------------------------------------------------
TESTS = []
def test(f):
    TESTS.append(f)
    return f


@test
def lua51_syntax():
    L = lua51.LuaRuntime()
    ok, err = L.eval("function(s) local f, err = loadstring(s, 'Oven.lua') return f ~= nil, err end")(SRC)
    assert ok, f"Lua 5.1 can't load Oven.lua: {err}"


@test
def commands_run():
    o = Oven()
    for c in ["", "session", "deaths", "record window", "kills", "gear"]:
        o.lua(f'sbo.command("{c}")')


@test
def formatters_on_samples():
    # samples/ holds raw captures with names in them, so it stays local; skipped elsewhere
    path = os.path.join(ROOT, "samples", "captures-2026-11-09.txt")
    if not os.path.exists(path):
        return "skipped (no local samples)"
    o = Oven()
    txt = open(path, encoding="utf-8").read()
    caps = re.findall(r"===== .*?kind=(\w+) \| cmd=(.*?)\n(.*?)\n===== end", txt, re.S)
    for kind, cmd, body in caps:
        r = o.sbo.format(kind, "", o.L.table_from(body.split("\n")), 80)
        assert r is not None, f"formatter failed for {cmd}"
    return f"{len(caps)} captures"


@test
def rooms_real_walk():
    o = Oven()
    kinds = o.replay(fixture("rooms.txt"))
    views = sum(1 for k in kinds if "room" in k.split(","))
    assert views >= 25, f"only {views} room views recognised"
    npcs = sorted((r["room"], r["tags"], r["text"]) for r in o.rows("SELECT room, tags, text FROM room_npcs"))
    texts = sorted(t for _, tg, t in npcs)
    eq(sorted(tg for _, tg, _ in npcs), ["Boss", "Shop", "Trainer", "Trainer"], "NPC tags")
    assert not any("Pip" in t or "Wren" in t or "Ashby" in t for t in texts), f"a player saved as an NPC: {texts}"
    return f"{views} room views, {len(npcs)} NPCs"


@test
def quest_phase_counter():
    o = Oven()
    f = o.ev("function(t) local p = sbo.phaseFromText(t) return p.text .. '|' .. tostring(p.done) .. '|' .. tostring(p.area) end")
    eq(f("[10/10] *Collect ten fallen leaves from the Oak from the forest floors."),
       "Collect ten fallen leaves from the Oak from the forest floors (10/10)|true|nil", "counter first, then the done star")
    eq(f("[3/10] Collect ten fallen leaves [Rune Forest]"), "Collect ten fallen leaves (3/10)|false|Rune Forest", "with an area")
    # "fallen leaves from" isn't someone leaving: the line stays in the quest's reply
    o.lua("sbo.cap = { kind = 'quest', questStarted = true, plain = {} }")
    eq(o.ev("sbo.belongs(sbo.cap, 'Phase 4: [10/10] *Collect ten fallen leaves from the Oak from the forest floors.')"), True, "belongs")


@test
def friends_where():
    me, pal = Oven(), Oven()
    for o in (me, pal):
        o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
          SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end
          GAGGED = 0; deleteLine = function() GAGGED = GAGGED + 1 end
          gmcp.char = { status = { state = "playing" } }
          sbo.lastStatusPrompt = "<281hp 696sp 457st>"
          roomExists = function(id) return tonumber(id) == 10522 or tonumber(id) == 10438 end
          getRoomName = function(id) return "Garden of Life" end
          getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end
          WALK = nil; sbo.mapWalkTo = function(id) WALK = id end""")
    pal.lua('sbo.mapRoom = 10522')
    me.lua('sbo.mapRoom = 10438')
    # not a friend yet: told no, and Pal sees that someone asked
    me.lua('sbo.command("go @pal")')
    ask = me.ev("SENT[#SENT]")
    assert ask.startswith("tell pal ") and any(x in ask for x in ["Where you at, bro??", "where u at", "where you at"]), ask
    nonce = ask.split("#")[-1]
    pal.feed(f"Me tells you '{ask[9:]}'")
    pal.lua("runTimers()")
    eq(pal.ev("GAGGED"), 1, "the asking tell is kept off Pal's screen")
    no = pal.ev("SENT[#SENT]")
    assert no.startswith("tell me ") and no.endswith(f" #{nonce}"), no
    eq(pal.ev(f"(sbo.wireParse({no[8:]!r}))"), "no", f"a non-friend is told no: {no}")
    assert any("asked where you are" in x for x in pal.ev("SAYS").values()), "Pal is told someone asked"
    me.feed(f"Pal tells you '{no[8:]}'"); me.lua("runTimers()")
    assert any("hasn't added you" in x for x in me.ev("SAYS").values()), list(me.ev("SAYS").values())
    eq(me.ev("WALK"), None, "no walk")
    # friends: the room comes back and Oven walks there
    pal.lua('sbo.command("friend add me"); SENT = {}; sbo.friendAnswered = {}')
    me.lua('sbo.command("friend add pal"); SAYS = {}; sbo.command("go pal")')
    nonce = me.ev("SENT[#SENT]").split("#")[-1]
    sent = me.ev("SENT[#SENT]")[9:]
    me.lua("GAGGED = 0"); me.feed(f"You tell Pal '{sent}'")
    eq(me.ev("GAGGED"), 1, "your own tell is hidden too")
    pal.feed(f"Me tells you '{sent}'"); pal.lua("runTimers()")
    at = pal.ev("SENT[#SENT]")
    assert "Garden of Life" in at and at.endswith(f"(room 10522) #{nonce}"), f"a friend is told the room: {at}"
    me.feed(f"Pal tells you, '{at[8:]}'"); me.lua("runTimers()")
    eq(me.ev("WALK"), 10522, "walks to Pal")
    # a stale or made-up answer does nothing
    me.lua("WALK = nil; GAGGED = 0"); me.feed("Pal tells you 'at the Bank rn (room 10438) #beef'"); me.lua("runTimers()")
    eq(me.ev("WALK"), None, "only answers to what was asked")
    # an ordinary tell stays on screen
    me.lua("GAGGED = 0"); me.feed("Pal tells you 'meet me at #3 bank'"); me.feed("Pal tells you 'where are you?'")
    eq(me.ev("GAGGED"), 0, "people's own tells are never hidden")
    # an Oven that hasn't updated yet still understood
    me.lua('sbo.command("friend where pal")'); n2 = me.ev("SENT[#SENT]").split("#")[-1]
    me.lua("SAYS = {}"); me.feed(f"Pal tells you '#oven at {n2} 10522'"); me.lua("runTimers()")
    assert any("Garden of Life" in x for x in me.ev("SAYS").values()), list(me.ev("SAYS").values())
    # offline
    me.lua('SAYS = {}; sbo.command("friend where pal")'); me.feed("They aren't here."); me.lua("runTimers()")
    assert any("isn't online" in x for x in me.ev("SAYS").values()), list(me.ev("SAYS").values())
    # nothing is sent outside the game
    me.lua('gmcp.char.status.state = "login"; SENT = {}; sbo.lastStatusPrompt = nil; sbo.lastPromptText = nil; sbo.command("go pal")')
    eq(len(list(me.ev("SENT").values())), 0, "not in the game: nothing sent")


@test
def mobs_seen():
    o = Oven()
    o.replay(fixture("rooms.txt"))
    rows = o.rows("SELECT room, ok, text FROM room_mobs")
    texts = [r["text"] for r in rows]
    assert "A salesman is here, peddling his wares." in texts, texts
    assert not any("Pip" in t or "Wren" in t or "Ashby" in t or t.startswith("You ") for t in texts), texts
    eq(sorted(r["name"] for r in o.rows("SELECT name FROM players")), ["ashby", "pip", "wren"], "players from their clan tags")
    f = o.ev("function(x, fg) local t, ok = sbo.mobLine(x, fg) return tostring(t) .. '|' .. tostring(ok) end")
    eq(f("A stray dog is here, wandering about forlornly.", "0,255,0"), "A stray dog is here, wandering about forlornly.|1", "green, an article")
    eq(f("A risen paladin enters into combat with Roarke.", "255,255,0"), "nil|nil", "not a creature's colour")
    eq(f("Sathan is here, guarding the eastern gate of Rune.", "0,255,0"), "Sathan is here, guarding the eastern gate of Rune.|1", "a named mob")
    eq(f("Moss the Brave is here.", "0,255,0"), "Moss the Brave is here.|0", "reads like a player: waits")
    eq(f("A barghest is here, fighting Moss. [92%]", "0,255,0"), "nil|nil", "mid-fight")
    eq(f("[Shop] A grocer stands here.", "0,255,0"), "nil|nil", "tagged: room_npcs")
    # the unconfirmed one: confirmed once you target it
    o.lua("""sbo.currentRoom = function() return 10522 end
      sbo.dbx("INSERT INTO room_mobs (room, key, text, seen, last, ok) VALUES (10522, 'moss the brave is here.', 'Moss the Brave is here.', 1, 1, 0)")""")
    eq(o.ev("#sbo.mobsFind('moss')"), 0, "not shown yet")
    o.set_gmcp("char.lasttargeted", '{ hp_percent = 100, race = "human", vnum = 4712, short_descr = "Moss the Brave" }')
    o.lua('sbo.onGmcpTarget()')
    eq(o.ev("sbo.mobsFind('moss')[1].race"), "human", "confirmed by GMCP")
    # found from the map: sbo go / map find / the search box
    o.lua("roomExists = function() return true end")
    targets = o.ev("(sbo.runTargets('salesman'))")
    assert any("salesman" in t.why for t in targets.values()), "runTargets finds it"
    # a name that turns out to be a player's is forgotten
    o.lua('sbo.notePlayer("Moss")')
    eq(o.ev("#sbo.mobsFind('moss')"), 0, "a player after all")
    o.lua('getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end; OUTV = nil; sbo.viewOut = function(l) OUTV = l end; sbo.command("map mobs salesman")')
    eq(o.ev("OUTV[2][1][2]"), "A salesman is here, peddling his wares.", "sbo map mobs lists it")


@test
def quest_targets():
    o = Oven()
    o.lua('roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end; getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end')
    blocks = read_recording(fixture("quest_targets.txt"))
    def play(i):
        b = blocks[i]
        for n, v in b["gmcp"]: o.set_gmcp(n, v)
        if b["gmcp"]: o.lua("sbo.mapRoom = tonumber(gmcp.room.info.num)")
        o.block(b["lines"], b["cmds"], b["fg"])
    play(0)
    rows = o.rows("SELECT kind, key, room FROM quest_targets ORDER BY key")
    eq([(r["kind"], r["room"]) for r in rows], [("mob", 10522), ("mob", 10522)], "two [!] mobs")
    mob = o.rows("SELECT text, ok FROM room_mobs WHERE instr(key, 'a goblin') = 1")
    eq(mob, [{"text": "A goblin mercenary is here, hiding from the goblin slayer.", "ok": 1}], "saved as a mob, without the [!]")
    f = o.ev("function(x) local t, ok, w, q = sbo.mobLine(x, '0,255,0') return tostring(t) .. '|' .. tostring(q) end")
    eq(f("[!] Demonia, Knight Captain, stands here."), "Demonia, Knight Captain, stands here.|true", "a named one too")
    eq(f("[Shop] A grocer stands here."), "nil|nil", "other tags: room_npcs")
    play(0)   # the same room again: counted (an unconfirmed [!] one confirmed)
    eq(o.rows("SELECT seen FROM room_mobs WHERE room = 10522 AND instr(key, 'a master') = 1"), [{"seen": 2}], "seen again")
    play(1)   # the goblin again, no [!]: done with
    eq([r["key"] for r in o.rows("SELECT key FROM quest_targets")], ["a master necromancer is here, performing a dark ritual."], "unmarked: dropped")
    eq(o.ev("sbo.isTarget('mob', 'a goblin mercenary is here, hiding from the goblin slayer.')"), False, "memory agrees")
    o.lua("sbo.mapRoom = 10442"); play(2)
    eq(o.rows("SELECT key, holder, room FROM quest_targets WHERE kind = 'worn'"),
       [{"key": "an ebony shield", "holder": "samara, guardian of the crossing", "room": 10442}], "worn by a mob you look at")
    play(3)
    eq(o.rows("SELECT text, holder FROM quest_targets WHERE kind = 'shop'"), [{"text": "A shimmering white fish scale", "holder": "25 gold"}], "a shop's [!] item")
    eq(o.rows("SELECT COUNT(*) AS n FROM shop_items WHERE room = 10442")[0]["n"], 2, "and the [!] line is in its stock now")
    o.lua('OUTV = nil; OUTL = nil; sbo.viewOut = function(l, k) OUTV = l; OUTL = k end; sbo.command("map targets")')
    text = o.lua('local s = {} for _, r in ipairs(OUTV) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = "\\n" end return table.concat(s)')
    assert "worn by samara" in text and "fish scale" in text and "necromancer" in text, text
    # graded highlight: a roaming mob, brighter where seen more and lately; centred on the latest sighting
    o.lua("""HL = {}; highlightRoom = function(id, r1, g1, b1, r2, g2, b2, rad, a1, a2) HL[id] = a1 end; unHighlightRoom = function() end
      getPath = function() return false end; sbo.centerOn = function(id) CENTRE = id end
      sbo.dbx("INSERT OR REPLACE INTO room_mobs (room, key, text, seen, last, ok) VALUES (1, 'a janitor is here.', 'A janitor is here.', 40, %s, 1)", os.time() - 3600)
      sbo.dbx("INSERT OR REPLACE INTO room_mobs (room, key, text, seen, last, ok) VALUES (2, 'a janitor is here.', 'A janitor is here.', 1, %s, 1)", os.time() - 60 * 86400)
      sbo.dbx("INSERT OR REPLACE INTO room_mobs (room, key, text, seen, last, ok) VALUES (3, 'a janitor is here.', 'A janitor is here.', 2, %s, 1)", os.time() - 60)
      sbo.mapHighlightAll("janitor")""")
    hl = o.ev("HL")
    assert hl[1] > hl[3] > hl[2], dict(hl)
    eq(o.ev("CENTRE"), 3, "the latest sighting")
    # the quest panel: a step that names a mob Oven has seen
    eq(o.ev("sbo.questFindName('Defeat a janitor [Towne of Rune]')"), "janitor", "find ▸ for it")
    eq(o.ev("sbo.questFindName('Defeat a unicorn')"), None, "never seen: no link")
    o.lua("HL = {}; GOTO = nil; sbo.goTo = function(id) GOTO = id end; sbo.questAct({ id = '1', n = 1, find = 'janitor' })")
    eq(len(o.ev("HL")), 3, "the link lights them up")
    eq(o.ev("GOTO"), 3, "and goes to the latest sighting")
    # the map lights up every target's room by itself (violet), under your own highlight where they overlap
    o.lua("""sbo.mapHighlightAll(""); LIT = {}; highlightRoom = function(id, r) LIT[id] = r end
      unHighlightRoom = function(id) LIT[id] = nil end; sbo.targetLight()""")
    eq(sorted(o.ev("LIT").keys()), [10442, 10522], "the necromancer's room; Samara's and the herb shop's")
    eq(o.ev("LIT[10442]"), 190, "violet")
    o.lua('sbo.mapHighlightAll("janitor"); sbo.mapHighlights = {10442}; sbo.targetLight()')
    eq(o.ev("LIT[10442]"), 190, "kept, not cleared under yours")
    o.lua('sbo.cfg.mapTargets = false; sbo.mapHighlights = {}; sbo.targetLight()')
    eq(o.ev("LIT[10522]"), None, "map.targets off")
    o.lua('sbo.cfg.mapTargets = nil')
    o.lua('sbo.command("map targets clear")')
    eq(o.rows("SELECT COUNT(*) AS n FROM quest_targets")[0]["n"], 0, "cleared")
    o.lua("runTimers(); sbo.targetLight()")
    eq(o.ev("LIT[10522]"), None, "gone with them")


@test
def mob_locations_include_kills_in_unmapped_wilderness():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {}})
      getRoomArea = function(id) return id == 100 and 1 or nil end
      getRoomAreaName = function() return "Test area" end
      sbo.mapRoom = 100
      sbo.worldPos = function(id)
        if id == 4108871 then return { map = "Alyria", x = 537, y = 1325 } end
      end
      sbo.dbx([[INSERT INTO kills (t, key, name, room, n, vnum, race)
        VALUES (100, 'a quartz golem', 'A quartz golem', 4108871, 2, 1055047, 'golem')]])
      sbo.viewOut = function(lines) RESULTS = lines end
      sbo.goTo = function(id) DEST = id end
      sbo.command("map mobs quartz golem")
      assert(RESULTS[2][1][2] == "A quartz golem")
      assert(RESULTS[4][1][2]:find("#4108871 · Alyria [537, 1325] · killed 2×", 1, true))
      RESULTS[4][2].action()
      assert(DEST == 4108871)
      local targets = sbo.runTargets("quartz golem")
      assert(#targets == 1 and targets[1].id == 4108871)
      sbo.dbx([[INSERT INTO room_mobs (room, key, text, seen, last, ok, vnum, race)
        VALUES (4108871, 'a quartz golem stands here', 'A quartz golem stands here.', 3, 101, 1, 1055047, 'golem')]])
      local mobs = sbo.mobsFind("quartz golem")
      assert(#mobs == 1 and #mobs[1].rooms == 1)
      assert(mobs[1].seen == 3 and mobs[1].kills == 2 and mobs[1].last == 101)
    """)


@test
def rooms_negatives():
    o = Oven()
    o.replay(fixture("negatives.txt"))
    rows = o.rows("SELECT tags, text FROM room_npcs")
    eq([r["text"] for r in rows], ["A slight man wearing a loose-fitting gray robe stands here."], "only the real trainer")


@test
def room_description_by_colour():
    o = Oven()
    b = read_recording(fixture("colour.txt"))[0]
    for n, v in b["gmcp"]:
        o.set_gmcp(n, v)
    f = o.ev('''function(lines, fg)
      local b = { lines = {}, cmds = {}, prompt = true, fg = {} }
      for k, v in pairs(fg) do b.fg[k] = v end
      for i = 1, #lines do b.lines[i] = lines[i] end
      local s = sbo.findRoomView(b)
      return s.title, #s.desc, #s.here
    end''')
    title, ndesc, nhere = f(o.L.table_from(b["lines"]), o.L.table_from(b["fg"]))
    eq((title, ndesc, nhere), ("Southern Courtyard", 5, 3), "title, description lines, occupants")


@test
def help_learning_kills_loot():
    o = Oven()
    o.replay(fixture("learn.txt"))
    g = o.sbo.cfg
    eq(g.classGroups["barbarian"], "fighter", "barbarian group")
    eq(g.classGroups["witch"], "cleric", "witch group")
    eq(g.classPrimary["barbarian"], "strength", "barbarian primary")
    bonus = [(x.kind, x.pct) for x in g.raceBonus["dwarf"].values()]
    assert ("bash", 10) in bonus, f"dwarf bonus {bonus}"
    kills = sorted((r["name"], r.get("exp")) for r in o.rows("SELECT name, exp FROM kills"))
    eq(kills, [("An insane marauder", 2704), ("An untamed boar", 8919)], "kills (none from help pages or chat)")
    loot = [r["item"] for r in o.rows("SELECT item FROM loot")]
    assert "a sword" not in loot, f"loot from a help page or chat: {loot}"
    assert "a battleaxe blessed by Gath" in loot and "an earth orb" in loot, f"loot {loot}"
    assert not g.classPrimary["monk"] or g.classPrimary["monk"] != "luck", "learned from a say"


@test
def help_paged():
    o = Oven()
    o.lua('''
      local function B(cmds, lines) sbo.onBlock({ cmds = cmds, lines = lines, prompt = true }) end
      B({ "help elf" }, { "[1100 ] ELF", "elf - a graceful playable race", "Elves deal 15% more damage with piercing weapons.", "Maximum racial stats", "Strength: 15  Agility: 21", "<prompt>" })
      sbo.cap = { kind = "help", helpStarted = true }
      B({ "" }, { "Wisdom: 19  Luck: 17", "<prompt>" })
      sbo.cap = nil
      B({ "n" }, { "You walk north.", "<prompt>" })''')
    st = o.sbo.cfg.raceStats.elf
    eq((st.strength, st.agility, st.wisdom, st.luck), (15, 21, 19, 17), "elf stats across two pages")


@test
def kills_through_line_trigger():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"')
    o.feed("An untamed boar has been slain!", "You receive 8,919 experience points.",
           "You take a tusk from the corpse of an untamed boar.")
    eq(o.rows("SELECT COUNT(*) AS c FROM kills")[0]["c"], 0, "nothing saved before the prompt")
    o.feed("[Mail]<270hp 550sp 401st>")
    k = o.rows("SELECT name, exp FROM kills")[0]
    eq((k["name"], k["exp"]), ("An untamed boar", 8919), "kill")
    eq(o.rows("SELECT item FROM loot")[0]["item"], "a tusk", "loot")


@test
def gmcp_data():
    o = Oven(before='''gmcp = { char = {
      status = {tnlpct="7.40", level=34, totallevel=34, tnl=251478, enemy="_empty"},
      maxstats = {maxst=401, maxhp=270, maxsp=550, strength=20, knowledge=21},
      worth = {gold=100, bank=200, qp=3},
      quests = { q3098 = { goals = { {phase_number=6, room_target=0}, {phase_number=7, room_target=10439} } } },
    }, room = { info = { num = "10439", name = "Runic Temple", flags = "safe, indoors, no-npcs, reinforced, library" } } }''')
    eq((o.ev("sbo.live.level"), o.ev("sbo.live.tnl"), o.ev("sbo.cfg.maxes.hp"), o.ev("sbo.cfg.char.stats.strength.max"), o.ev("sbo.live.worth.bank")),
       (34, 251478, 270, 20, 200), "level, tnl, max hp, max strength, bank")
    o.lua('gmcp.char.status.tnl = 250000; sbo.onGmcpStatus()')
    eq((o.ev("sbo.live.tnl"), o.ev("sbo.cfg.char.tnl")), (250000, 250000), "tnl follows GMCP")
    o.lua('''gmcp.char.affect_application_msg = {duration=-1, modifies="disease-res", target="you", skill="maladapted", modifier=-25}; sbo.onGmcpAffect()
             gmcp.char.affect_application_msg = {duration=30, modifies="strength", target="you", skill="giant", modifier=2}; sbo.onGmcpAffect()''')
    eq(dict(o.ev("sbo.innateMods()").items()), {"disease-res": -25}, "only permanent affects are racial")
    o.lua('''gmcp.char.lasttargeted = { short_descr = "a practice dummy", race = "animated statue", vnum = 4640, hp_percent = 100 }
             sbo.onGmcpTarget(); sbo.recordKill("A practice dummy")''')
    r = o.rows("SELECT vnum, race FROM kills")[0]
    eq((r["vnum"], r["race"]), (4640, "animated statue"), "kill mob number and race")
    eq(o.ev('(sbo.questTarget({ n = 7, text = "Visit someone" }, "3098"))'), 10439, "quest room from GMCP")
    o.lua('sbo.noteRoomFlags(10439, "[Mail][Library][SAFE]<270hp>")')
    eq(o.ev('table.concat(sbo.roomFlagsOf(10439).tags, "|")'), "safe|indoors|no-npcs|reinforced|library", "room flags from GMCP")


@test
def recorder_window():
    o = Oven(before='gmcp = { room = { info = { num = 10421, name = "Library" } }, char = { vitals = { hp = 270 } } }')
    o.lua('''
      sbo.recordFile = "oven_record.txt"; sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.recWindow = 5
      local function P(l) line = l; sbo.onLine() end
      for i = 1, 8 do sbo.onSend(nil, "look " .. i); P("line " .. i); P("[Library]<270hp>") end
      sbo.onSend(nil, "password hunter2"); P("ok"); P("[Library]<270hp>")
      sbo.command("record save test")''')
    eq(o.ev("#sbo.win.blocks"), 5, "window size")
    t = open(os.path.join(o.home, "oven_record.txt"), encoding="utf-8").read()
    assert "line 8" in t and "line 2" not in t, "window contents"
    assert "hunter2" not in t, "a password was recorded"


@test
def recorder_saves_failed_route_without_a_game_prompt():
    o = Oven()
    o.lua("""
      sbo.mapRoom = 22414
      sbo.planTrip = function(_, _, _, trace)
        trace[#trace + 1] = "wild leg #1957223 -> #2938560: no traversable path found"
      end
      sbo.goTo(27249, nil, function() ROUTE_FAILED = true end)
      sbo.command("record save test")
    """)
    assert o.ev("ROUTE_FAILED"), "the quest link still receives the failure"
    record = (Path(o.home) / "oven_record.txt").read_text()
    assert "@route from #22414 to 27249" in record
    assert "@route wild leg #1957223 -> #2938560: no traversable path found" in record


@test
def quest_pin_all_only_active():
    o = Oven()
    o.lua('''
      SENT = {}; send = function(c) SENT[#SENT + 1] = c end
      sbo.quests = { ["100"] = { name = "Old Gone", done = 1, total = 4 }, ["200"] = { name = "Current", done = 0, total = 3 } }
      sbo.command("quest pin all")''')
    eq(o.ev("SENT[1]"), "quest info", "asks the game for the current quests")
    eq(o.ev("next(sbo.cfg.questPins)"), None, "nothing pinned before the log is seen")
    o.lua('''sbo.rememberQuests({ list = { { id = "200", name = "Current", done = 0, total = 3 },
                                           { id = "300", name = "New", done = 1, total = 2 } }, other = {} })''')
    pins = sorted(o.ev("sbo.cfg.questPins").keys())
    eq(pins, ["200", "300"], "pin all, once the log arrives: only quests in it")
    o.lua('''sbo.cfg.questPins = {}; sbo.command("quest pin all")
             sbo.rememberQuests({ list = { { id = "300", name = "New", done = 1, total = 2 } }, other = {} })''')
    eq(sorted(o.ev("sbo.cfg.questPins").keys()), ["300"], "a quest gone from quest info isn't pinned")
    o.lua('sbo.questPin("200", true)')
    o.lua('''gmcp.char = { quests = { q300 = { quest_info = { vnum = 300, name = "New", abandoned = true, completed = false } } } }
             sbo.onGmcpQuests()''')
    eq(sorted(o.ev("sbo.cfg.questPins").keys()), ["200"], "abandoning a quest unpins it")
    o.lua('''sbo.cfg.questPins = {}; sbo.command("quest pin all")
             sbo.rememberQuests({ list = { { id = "200", name = "Current", done = 0, total = 3 } }, other = {} })''')
    eq(sorted(o.ev("sbo.cfg.questPins").keys()), ["200"], "pin all after abandoning")
    o.lua('''gmcp.char.quests = { q200 = { quest_info = { vnum = 200, name = "Current", abandoned = false, completed = true } } }
             sbo.onGmcpQuests()''')
    eq(o.ev("sbo.quests['200'].complete"), True, "completion from GMCP")


@test
def quest_info_typed_updates_pins():
    # the real reply to a plain "quest info" with one quest: that quest in full, no list
    reply = open(fixture("quest_info_one.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    for main in ("replace", "keep"):
        o = Oven()
        o.lua(f'''sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.main = "{main}"
          sbo.quests = {{ ["100"] = {{ name = "Old Gone", done = 1, total = 4, active = true }} }}
          sbo.cfg.questPins = {{ ["100"] = true }}
          sbo.onSend(nil, "quest info")''')
        o.feed(*reply, "[Mail]<270hp 550sp 401st>")
        o.L.execute("runTimers()")
        eq(o.ev("sbo.cfg.questPins['100']"), None, f"main={main}: dropped quest unpinned")
        eq(o.ev("sbo.quests['3098'].active"), True, f"main={main}: the one quest is active")
        eq(o.ev("sbo.quests['100']"), None, f"main={main}: a quest gone from the log is forgotten")
        # quest info for one quest by number says nothing about the others
        o.lua('sbo.questPin("3098", true); sbo.quests["100"] = { name = "Another", active = true }; sbo.onSend(nil, "quest info 3098")')
        o.feed(*reply, "[Mail]<270hp 550sp 401st>")
        o.L.execute("runTimers()")
        eq(o.ev("sbo.quests['100'].active"), True, f"main={main}: quest info <id> leaves other quests alone")
    # several quests: the list
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.questPins = { ["100"] = true }; sbo.onSend(nil, "quest info")''')
    o.feed("Quest #3098: Training in the Forest (6/6 complete)", "Quest #2503: Part-ay! (3/8 complete)", "[Mail]<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.cfg.questPins['100']"), None, "list: dropped quest unpinned")
    eq((o.ev("sbo.quests['2503'].active"), o.ev("sbo.quests['2503'].done")), (True, 3), "list: quests and progress")
    # sbo quest pin all, one quest
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; sbo.quests = { ["100"] = { name = "Old Gone", done = 1, total = 4 } }
      send = function(c) sbo.onSend(nil, c) end
      sbo.command("quest pin all")''')
    o.feed(*reply, "[Mail]<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    # every phase of this one is done (the * marks), so there's nothing to pin - but it was checked
    eq(o.ev("sbo.quests['3098'].active"), True, "pin all read the single-quest reply")
    eq(sorted(o.ev("sbo.cfg.questPins").keys()), [], "a finished quest isn't pinned")
    eq(o.ev("sbo.pinAllPending"), None, "pin all isn't left waiting")


@test
def inspector_tabs():
    o = Oven()
    o.lua('''sbo.cfg.window = true
      function FRONT() local f = {} for _, k in ipairs({ "view", "help", "log", "chat" }) do if WIDGETS["ovenTabs4Page_" .. k].shown then f[#f + 1] = k end end return table.concat(f, ",") end''')
    o.lua('sbo.viewAdd({ lines = { { { "white", "an item" } } }, links = {} })')
    eq(o.ev("FRONT()"), "view", "an item: Inspector tab")
    o.lua('sbo.showHelp("classes", { "[1065 ] CLASSES", "Character classes in Alyria are as follows:" })')
    eq(o.ev("FRONT()"), "help", "a help page: Help tab")
    eq(o.ev("sbo.helpContainer"), None, "no separate help window")
    assert "(in window)" in o.ev("CREATED[#CREATED]"), "help page built inside the window"
    o.lua('sbo.command("session")')
    eq(o.ev("FRONT()"), "log", "session: Log tab")
    o.lua('sbo.command("kills")'); eq(o.ev("FRONT()"), "log", "kills: Log tab")
    o.lua('WIDGETS.ovenTabs4_view.click()'); eq(o.ev("FRONT()"), "view", "clicking a tab")
    o.lua('sbo.command("tab help")'); eq(o.ev("FRONT()"), "help", "sbo tab help")
    eq(o.ev("WIDGETS.ovenTabs4_help.css").count(o.ev("sbo.hex('title')")), 1, "the front tab is highlighted (the palette's title colour)")
    o.lua('sbo.command("tabs off")')
    eq(o.ev("WIDGETS.ovenTabs4Box.shown"), False, "tabs off hides the bar")
    o.lua('sbo.showHelp("classes", { "[1065 ] CLASSES" })')
    assert o.ev("sbo.helpContainer") is not None, "tabs off: help gets its own window again"
    bad = [m for m in o.ev("CREATED").values() if "MAIN SCREEN" in m]
    assert not bad, bad


@test
def chat_tab():
    o = Oven()
    o.lua('sbo.cfg.window = true; sbo.viewAdd({ lines = { { { "white", "an item" } } }, links = {} })')
    o.replay(fixture("chat.txt"))
    got = [(e["ch"], e.get("who")) for e in (dict(x.items()) for x in o.ev("sbo.chat.lines").values())]
    eq(got, [("CLAN", "Moss"), ("CLAN", None), ("CLAN", "Bramble"), ("Tells", "Wren"),
             ("YELL", "A voice"), ("ANNOUNCEMENT", "A sepulchral voice"), ("HINT", "Local Hint"), ("NOVICE", None)],
       "chat lines (news once a channel is known; no NPC talk, room lines, help pages)")
    eq(list(o.ev("sbo.cfg.chatChannels").values()), ["AUCTION", "CLAN Novice Adventurers", "CLAN", "Tells", "YELL", "ANNOUNCEMENT", "HINT", "NOVICE"], "AUCTION from the start, then channels learned in order")
    eq(o.ev("sbo.cfg.chatGameChannels.SHOUT"), True, "the channel list is read")
    eq(o.ev("sbo.cfg.chatGameChannels.AUCTION"), False, "off channels too")
    eq(o.ev("WIDGETS.ovenTabs4Page_view.shown"), True, "chat doesn't take the window's focus")
    eq(o.ev("WIDGETS.ovenTabs4_chat.text"), "<center>Chat (8)</center>", "unread count on the tab")
    eq(o.ev("WIDGETS.ovenChatChipW1.text"), "<center>All (8)</center>", "total count in parentheses")
    eq(o.ev("WIDGETS.ovenChatChipW2.text"), "<center>AUCTION</center>", "no count for a read channel")
    eq(o.ev("WIDGETS.ovenChatChipW4.text"), "<center>CLAN (3)</center>", "channel count in parentheses")
    o.lua('sbo.command("tab chat")')
    eq(o.ev("WIDGETS.ovenTabs4_chat.text"), "<center>Chat</center>", "read once the tab is open")
    text = o.ev("WIDGETS.ovenChatConsole.text")
    assert "Bramble" in text and "Wren" in text, text
    o.lua('sbo.chatFilter("Tells")')
    text = o.ev("WIDGETS.ovenChatConsole.text")
    assert "Wren" in text and "Moss" not in text, f"filter: {text}"
    o2 = Oven()   # news on a channel nobody has talked on yet, once the channel list is known
    o2.lua('sbo.cfg.chatGameChannels = { CLAN = true }')
    eq(o2.ev('(sbo.chatFind("[CLAN] Pip has been slain in A Fetid Lane!"))'), "CLAN", "news from the channel list")
    eq(o2.ev('(sbo.chatFind("[QUEST] Something"))'), None, "unknown tags aren't channels")
    o.lua('sbo.command("chat mute clan"); sbo.chatFilter("All")')
    text = o.ev("WIDGETS.ovenChatConsole.text")
    assert "Moss" not in text and "Wren" in text, f"muted: {text}"
    assert "line-through" in o.ev("WIDGETS.ovenChatChipW4.css"), "muted chip is struck through"
    # too many to fit across: they wrap onto another row, and the bar grows
    o.lua('for _, c in ipairs({"GOSSIP", "NEWBIE", "TRADE", "MUSIC", "QUESTION"}) do table.insert(sbo.cfg.chatChannels, c) end; sbo.chatChips()')
    assert o.ev("sbo.chatBarH") >= 48, "more than one row"
    eq(o.ev("WIDGETS.ovenChatChipW1.chipRow"), 0, "All on the first")
    assert o.ev("WIDGETS.ovenChatChipW12.chipRow") >= 1, "the last on a later row"
    # an old chip left in the bar by an update is taken out
    o.lua('Geyser.Label:new({ name = "ovenChatChip1", width = 60 }, sbo.chatBar); sbo.chatChips()')
    eq(list(o.ev("sbo.chatBar.windows").values()), ["ovenChatChipArea"], "only the chip area in the bar")
    o.lua('sbo.chatFilter("CLAN")')
    assert "Moss" in o.ev("WIDGETS.ovenChatConsole.text"), "a muted channel can still be read on its own"
    # a line arriving is copied in whole (its links still work), not drawn again from its text
    o.lua("""COPIED = nil; copy = function() COPIED = line end
      appendBuffer = function(w) WIDGETS[w].text = WIDGETS[w].text .. "{BUF:" .. COPIED .. "}\\n" end
      sbo.chatFilter("All")""")
    o.feed("[AUCTION] Pip is auctioning a gnarled staff (min 500 gold).")
    o.block(["[AUCTION] Pip is auctioning a gnarled staff (min 500 gold).", "<281hp 696sp 457st> "])
    text = o.ev("WIDGETS.ovenChatConsole.text")
    assert "{BUF:[AUCTION] Pip is auctioning" in text, text
    eq(text.count("gnarled staff"), 1, "copied once, not drawn again")
    # the auction channel, however it's written
    for l in ["[AUCTION] Pip is auctioning a gnarled staff (min 500 gold).", "AUCTION: Pip bids 600 gold.",
              "Auction: the staff is sold to Wren.", "(Auction) Going once..."]:
        eq(o2.ev(f'(sbo.chatFind([[{l}]]))'), "AUCTION", l)
    eq(o2.ev('(sbo.chatFind([[The auction house is closed.]]))'), None, "not just any mention")


@test
def chat_mxp_links_survive_filter_and_history_reload():
    o = Oven()
    o.lua("""
      sbo.buildChat(Geyser.Container:new({name = "chatTest"}))
      sbo.cfg.promptPattern = "<%d+hp"
      function LINK(label, command)
        mxp = {send = {text = label, href = command, actions = {"send([[" .. command .. "]], true)"}}}
        sbo.onMxpSend()
      end
      LINK("a pinecone", "check equipment scrying aaaa")
      line = "[CLAN] Moss: 'Compare a pinecone and a pelt.'"
      sbo.onLine()
      line = "<2093hp 1988sp 1183st>"
      sbo.onLine()
      LINK("a pelt", "check equipment scrying bbbb")
      runTimers()
      local con = sbo.chatConsole
      local function CHECK()
        assert(#sbo.chat.lines[1].links == 2)
        con.links = {}
        sbo.chatFilter("CLAN")
        assert(#con.links == 2)
        assert(con.links[1][1]:find("a pinecone", 1, true))
        assert(con.links[2][1]:find("a pelt", 1, true))
        SENT = {}
        send = function(cmd) SENT[#SENT + 1] = cmd end
        for _, link in ipairs(con.links) do assert(loadstring(link[2]))() end
        assert(SENT[1] == "check equipment scrying aaaa")
        assert(SENT[2] == "check equipment scrying bbbb")
      end
      CHECK()
      sbo.chat.lines = {}
      sbo.chatLoad()
      CHECK()
    """)


@test
def chat_allied_channels():
    o = Oven()
    o.lua('sbo.cfg.window = true; sbo.command("tab chat")')
    first = "[ALLIED 110] Moss: 'The gate is open.'"
    second = "[ALLIED 42] Wren: 'Meet at Rune.'"
    o.block([first, second, "<281hp 696sp 457st> "])
    lines = [(e.ch, e.who, e.msg) for e in o.ev("sbo.chat.lines").values()]
    eq(lines, [("ALLIED 110", "Moss", "The gate is open."),
               ("ALLIED 42", "Wren", "Meet at Rune.")], "allied chat keeps each clan number")
    o.lua('sbo.chatFilter("ALLIED 110")')
    text = o.ev("WIDGETS.ovenChatConsole.text")
    assert first in text and second not in text, text
    eq(o.ev('(sbo.chatFind("[ROOM 42] Moss: \'test\'"))'), None, "unrelated numbered tags remain ignored")


@test
def chat_novice_clan():
    o = Oven()
    o.lua('sbo.cfg.window = true; sbo.command("tab chat")')
    eq(o.ev("WIDGETS.ovenChatChipW3.text"), "<center>CLAN Novice Adventurers</center>", "filter is available before the first message")
    first = "[CLAN Novice Adventurers] Tunest: 'haven\'t played in a while.'"
    second = "[CLAN Novice Adventurers] Moss: 'Welcome back.'"
    o.block([first, "<281hp 696sp 457st> "])
    o.block(["[2333 ] CLANTALK", "[CLAN] Example: 'a line inside a help page'", second, "<281hp 696sp 457st> "], ("help clantalk",))
    lines = [(e.ch, e.who, e.msg) for e in o.ev("sbo.chat.lines").values()]
    eq(lines, [("CLAN Novice Adventurers", "Tunest", "haven't played in a while."),
               ("CLAN Novice Adventurers", "Moss", "Welcome back.")], "live novice talk, including when help is open")
    o.lua('sbo.chatFilter("CLAN Novice Adventurers")')
    text = o.ev("WIDGETS.ovenChatConsole.text")
    assert first in text and second in text, text


@test
def bar_group_health():
    o = Oven()
    for prompt in ("([97%]Roarke)[Mail]<270hp 501sp 401st>", "([96%]Bun)[Mail][SAFE]<261hp 504sp 400st>"):
        p = o.ev(f'sbo.parsePrompt("{prompt}")')
        g = p.group
        assert g is not None, prompt
        eq(list(p.tags.values()), ["Mail"] + (["SAFE"] if "SAFE" in prompt else []), "tags without the group")
        eq(p.rest, "", "nothing left over for the right side")
    o.lua('''sbo.bar = { rawEcho = function(self, h) BAR = h end }
             sbo.lastPromptText = "([97%]Roarke)[Mail]<270hp 501sp 401st>"; sbo.drawBar()''')
    bar = o.ev("BAR") or ""
    plain = __import__("re").sub("<[^>]+>", "", bar)
    i = plain.find("Roarke")
    assert i >= 0 and plain.find("97%") > i and plain.find("97%") - i < 12, f"name and health together: {plain}"
    assert i < plain.find("HP"), f"group comes first: {plain}"


AUCTION_INFO = """A small imp appears before you in a puff of smoke.
The imp shows you a tablet upon which is written:
This item is up for auction from Pip.
Item 'a tester's phasing barrier' is type armor, alignment 0, made of energy (in (new) condition),[Study][LTB]
has keywords 'energy shield phasing barrier testers', equipped as a shield.
This item weighs 0 stones and 2 pebbles, and is valued at 35,200 gold. {Cat. 6}
This level 241 item has the attributes: magic-resistant no-dispel
Armor resistance is 6.
This armor has the additional attributes: reflect-magic
Affects damage by -26.
*This item may be repaired 4 times.
This is part of the 'A Tester's Phasing Kit' set.
- Item 'a tester's phasing barrier'
- Item 'a tester's phasing goggles'
Grants knowledge at 100%: slow time - room affect that doubles the casting time of all spells (Requires 2 items).
A plain shield of shimmering energy, made for testing.  
The minimum bid on this item is [35,000] gp.
No bids on this item have been received."""


@test
def auction_info():
    o = Oven()
    eq(o.ev("(sbo.classify('auction info'))"), "item", "auction info is read like an item")
    eq(o.ev("(sbo.classify('auction bid 5000'))"), None, "a bid isn't")
    r = o.sbo.format("item", "", o.L.table_from(AUCTION_INFO.split("\n")), 90)
    f = o.ev("function(rows) local s={} for _,r in ipairs(rows) do for _,g in ipairs(r) do s[#s+1]=tostring(g[2]) end s[#s+1]='\\n' end return table.concat(s) end")
    out = f(r)
    auc = next(l for l in out.split("\n") if l.startswith("Auction"))
    assert "from Pip" in auc and "35,000" in auc and "no bids yet" in auc, auc
    assert "imp" not in out and "minimum bid on this item" not in out, f"the tablet's own lines are gone: {out}"
    assert "a tester's phasing goggles" in out, f"set pieces with apostrophes whole: {out}"
    assert "reflect-magic" in out and "with 2 set pieces" in out, out


@test
def gear_score_effects():
    o = Oven()
    o.lua("""sbo.cfg.char = { class = 'monk' }; sbo.cfg.skills = { parry = { lrnd = 40 } }
      HOOK = { name = 'a test hook', type = 'weapon', worn = 'wielded', grants = { { 'parry', '100%', 'move to block' } },
        special = 'poisoned', bonus = { { 'a test hook will, if its wielder\\'s opponent is poisoned, deal 3 damage' } },
        extra = { { 'Casts', { { 'x', "'sanctuary'" } } }, { 'Also', { { 'x', 'reflect-magic' } } } } }
      PLAIN = { name = 'a plain hook', type = 'weapon', worn = 'wielded' }""")
    e = o.ev("sbo.itemEffects(HOOK)")
    eq(round(e["skill:parry"], 2), 0.6, "parry at 100%, you have 40%: worth the 60% you'd gain")
    for k in ("weapon-special", "proc:hit", "spell:sanctuary", "attr:reflect-magic"):
        assert e[k], f"{k} counted"
    # roles: sanctuary is defense, the poison proc offense, parry defense
    r = o.ev("sbo.roleScores(HOOK)")
    assert r.defense > 4 and r.offense > 2, dict(r)   # parry; sanctuary is minor (help 1533)
    eq(o.ev("(sbo.spellInfo('haste')).offense"), 1, "haste is offense")
    assert o.ev("select(2, sbo.spellInfo('haste'))") > o.ev("select(2, sbo.spellInfo('levitation'))"), "haste is worth more"
    assert o.ev("sbo.gearScore(HOOK)") > o.ev("sbo.gearScore(PLAIN)") + 8, "effects add up"
    o.lua("sbo.cfg.skills.parry.lrnd = 100")
    eq(o.ev("sbo.itemEffects(HOOK)['skill:parry']"), None, "a skill you already have maxed adds nothing")
    # a set bonus: closer to the set = worth more
    o.lua("SETP = { name = 'a set piece', worn = 'on the body', set = { worn = '1', bonus = { { need = 2, text = '+5 strength' } } } }")
    eq(o.ev("sbo.itemEffects(SETP)['set-bonus']"), 1, "this piece completes it")
    o.lua("SETP.set.bonus[1].need = 4")
    eq(o.ev("sbo.itemEffects(SETP)['set-bonus']"), 0.5, "halfway there")
    # common stats a build leaves out still count
    o.lua("ACC = { name = 'a ring', worn = 'on a finger', affects = { { 'accuracy', '2' }, { 'damage-prcnt', '5' } } }")
    assert o.ev("sbo.gearScore(ACC)") >= 7, o.ev("sbo.gearScore(ACC)")


@test
def upgrade_gains_and_losses():
    o = Oven()
    o.lua("""sbo.cfg.char = { class = 'monk' }
      OLD = { name = 'a garb', worn = 'on the body', ar = '4', affects = { { 'accuracy', '2' } },
        extra = { { 'Casts', { { 'x', "'sanctuary'" }, { 'y', '  level ' }, { 'z', '20' } } } } }
      NEW = { name = 'a plate', worn = 'on the body', ar = '9', affects = { { 'hp', '13' } },
        grants = { { 'parry', '100%', 'block' } } }""")
    gain, lose = o.ev("function() return sbo.upgradeDiff(OLD, NEW, select(2, sbo.activeBuild())) end")()
    g = [x.text for x in gain.values()]; l = [x.text for x in lose.values()]
    assert "+5 ar-torso" in g and "+13 hp" in g and "parry 100%" in g, g
    assert "−2 accuracy" in l and "casts sanctuary (+3 damage-to-evil-prcnt, +3 healed-by-others-prcnt)" in l, l   # what it gives, from its help
    # AR: "Affects ar" covers every location; an item's own AR only where it's worn (ar-torso), a share of it
    o.lua("sbo.cfg.arLoc = { head = 5, torso = 16, arms = 14, legs = 18, tail = 5 }")
    eq(o.ev("sbo.itemStats({ ar = '10', worn = 'on the legs' })['ar-legs']"), 10, "a legs item's AR is legs AR")
    eq(o.ev("sbo.itemStats({ ar = '1', worn = 'worn as a shield' })['ar-arms']"), 1, "a shield covers the arms")
    w = "select(2, sbo.activeBuild())"
    eq(round(o.ev(f"sbo.statWeight({w}, 'ar') / sbo.statWeight({w}, 'ar-legs')"), 2), 5.0, "all five locations vs one")
    # by role: the plate is more defense (AR, hp) and less offense (accuracy) than the garb
    d = o.ev("sbo.roleScores(NEW)").defense - o.ev("sbo.roleScores(OLD)").defense
    assert d > 0, d
    assert o.ev("sbo.roleScores(OLD)").offense > o.ev("sbo.roleScores(NEW)").offense
    # leaning the build towards defense makes the plate score higher
    before = o.ev("sbo.gearScore(NEW)")
    o.lua("sbo.command('eq build role defense 2')")
    assert o.ev("sbo.gearScore(NEW)") > before, "a defensive lean favours the plate"
    eq(o.ev("sbo.roleMix().defense"), 2, "kept")


@test
def combat_model():
    o = Oven()
    # the starting point: eq's own numbers (as on 2026-11-12)
    o.ev("sbo.noteCombat")(o.L.table_from([
        "57 Damage: (+46 from weapon) (+9 from skill & strength) (+1 from weapon skillpower)",
        "55 Accuracy: (+7 from level) (+25 from weapon skill) (+16 from weapon) (+5 from agility)",
        "31% Critical Hit chance:  (+31 from staff)", "You have a 46% chance to resist a critical hit."]))
    o.lua("""sbo.cfg.char.class = 'monk'; sbo.cfg.char.stats = { agility = { cur = 9, max = 17 }, strength = { cur = 10, max = 20 } }
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { head = 5, torso = 16, arms = 14, legs = 18, tail = 5 }; sbo.cfg.arRate = 0.75
      sbo.cfg.skills = { staff = { lrnd = 85 }, mace = { lrnd = 0 } }""")
    # enhanced damage from eq: "38% chance for +3" -> +1.14 on average, on top of the 57
    o.ev("sbo.noteCombat")(o.L.table_from(["57 Damage: (+46 from weapon) (+9 from skill & strength) (38% chance for +3 from enhanced damage)",
        "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:"]))
    eq(round(o.ev("sbo.combatModel(nil, nil)").offense.parts.damage[1], 2), 58.14, "57 + 38% of 3")
    o.ev("sbo.noteCombat")(o.L.table_from([
        "57 Damage: (+46 from weapon) (+9 from skill & strength) (+1 from weapon skillpower)",
        "55 Accuracy: (+7 from level) (+25 from weapon skill) (+16 from weapon) (+5 from agility)",
        "31% Critical Hit chance:  (+31 from staff)", "You have a 46% chance to resist a critical hit."]))
    m = o.ev("sbo.combatModel(nil, { affects = { { 'damage-prcnt', '5' } } })")
    # 5% of the weapon's 46 = +2.3 damage on 57: +4.0% per swing
    eq(round(m.offense.pct, 1), 4.0, "damage-prcnt from the weapon's base damage")
    m = o.ev("sbo.combatModel({ affects = { { 'accuracy', '2' } } }, nil)")
    eq(round(m.offense.parts.accuracy[2], 2), round(55 - 4 / 3, 2), "gear accuracy counts 2/3 (help 1747)")
    m = o.ev("sbo.combatModel(nil, { affects = { { 'agility', '2' } } })")
    eq(m.offense.parts.accuracy[2], 56, "+2 agility = +1 accuracy ((agility+1)/2)")
    m = o.ev("sbo.combatModel(nil, { affects = { { 'agility', '20' } } })")
    # gear counts past the trained maximum (score "agility 21/19", eq "+11 from agility" = (21+1)/2)
    eq(m.offense.parts.accuracy[2], 65, "past the maximum too: 9 -> 29")
    # defense: +1 AR everywhere vs on the legs only
    all_ = o.ev("sbo.combatModel(nil, { affects = { { 'ar', '1' } } })").defense.pct
    legs = o.ev("sbo.combatModel(nil, { affects = { { 'ar-legs', '1' } } })").defense.pct
    assert all_ > 4 * legs and legs > 0, (all_, legs)
    # a weapon of another kind: your skill with it, not your staff's
    o.lua("""STAFF = { name = 'a staff', worn = 'wielded', weapon = { summary = 'Your staff will deal High bash damage', dmgLevel = 'High', accuracy = 'Min', critChance = 'Max' }, keywords = 'staff' }
      MACE = { name = 'a mace', worn = 'wielded', weapon = { summary = 'Your mace will deal High bash damage', dmgLevel = 'High', accuracy = 'Max', critChance = 'Low' }, keywords = 'mace' }""")
    m = o.ev("sbo.combatModel(STAFF, MACE)")
    eq(round(m.offense.parts.accuracy[2]), 55 + 29 - 25, "+29 weapon accuracy, -25 from losing staff skill")
    assert m.offense.pct < 0, "worse: a skill you don't have, and far less crit"
    # attacks per round (help 2258 + help haste: +10 attack speed)
    eq(o.ev("sbo.attacksPerRound(10)"), 1.1, "no extra-attack skills: 10 speed = a 10% second attack")
    o.lua("sbo.cfg.skills['second attack'] = { lrnd = 95 }")
    eq(round(o.ev("sbo.attacksPerRound(10)"), 2), 2.05, "95% second attack: 5 to finish it, 5 into third attack")
    o.lua("sbo.cfg.skills['second attack'] = nil")
    m = o.ev("sbo.combatModel(nil, { extra = { { 'Casts', { { 'x', \"'haste'\" } } } } })")
    eq(round(m.offense.pct, 1), 10.0, "haste on gear: +10% damage per round")
    # sanctuary (help 1533): +3 damage to evil only if you're good; nothing to a neutral offense
    m = o.ev("sbo.combatModel(nil, { extra = { { 'Casts', { { 'x', \"'sanctuary'\" } } } } })")
    eq(round(m.offense.pct, 1), 0.0, "neutral: sanctuary adds no damage")
    # spells learned from their help pages
    o.ev("sbo.noteSpellHelp")(o.L.table_from(["[9999 ] STONE TEST", "*When you stone test, you will apply +5 ar for 10 minutes]"]))
    eq(o.ev("sbo.spellAffects('stone test').ar"), 5, "learned from the help page")
    # defense: a point of head AR protects more than one of tail AR (help 1085: 120% vs 50%)
    head = o.ev("sbo.combatModel(nil, { affects = { { 'ar-head', '1' } } })").defense.pct
    tail = o.ev("sbo.combatModel(nil, { affects = { { 'ar-tail', '1' } } })").defense.pct
    assert head > 2 * tail, (head, tail)
    # resilience against how hard you're really hit
    o.lua("sbo.cfg.char.hitTaken = nil; for i = 1, 5 do sbo.noteHitTaken(2, 60) end")
    eq(round(o.ev("sbo.cfg.char.hitTaken")), 30, "30 hp a hit")
    r = o.ev("sbo.combatModel(nil, { affects = { { 'resilience', '3' } } })").defense.pct
    assert 9 < r < 13, f"3 off a 30-damage hit: ~10% less damage, ~11% more effective hp: {r}"
    # regeneration (help 2334): haste halves it; sanity tiers speed up spell points
    m = o.ev("sbo.combatModel(nil, { extra = { { 'Casts', { { 'x', \"'haste'\" } } } } })")
    eq(round(m.hpRegen.pct), -50, "hasted: half the hp regen")
    o.lua("sbo.cfg.char.stats.sanity = { cur = 16, max = 18 }")
    m = o.ev("sbo.combatModel(nil, { affects = { { 'sanity', '2' } } })")
    eq(round(m.spRegen.pct, 1), 12.5, "sanity 16 -> 18: divisor 9 -> 8, +12.5% spell point regen")


@test
def attack_abilities():
    o = Oven()
    o.ev("sbo.noteAbilityHelp")(o.L.table_from(["[1487 ] SPARK", "*Pyromancy spell (5% complexity)",
        "*Character (Offensive) target, 2 second cast time", "*Spell Points Required: 49",
        "*Deals flames/lightning (2.2 base) damage."]))
    o.ev("sbo.noteAbilityHelp")(o.L.table_from(["[1348 ] KICK", "*Combat proficiency (10% complexity)",
        "*Character (Offensive) target, 2 second usage time", "*Deals bash/bash (1.3 base) damage."]))
    o.lua("sbo.cfg.abilitiesRead = 2; sbo.cfg.skills = { spark = { lrnd = 50 }, kick = { lrnd = 100 } }")
    mine = o.ev("sbo.myAbilities()")
    eq([x.name for x in mine.values()], ["kick", "spark"], "best per use first: 1.3 at 100% vs 2.2 at 50%")
    eq(round(o.ev("sbo.myAbilities()[2].perCost"), 2), 2.24, "spark: 1.1 per use, per 100 sp")
    lines = o.ev("sbo.abilitySwapLines(nil, { affects = { { 'fire-damage', '3' }, { 'damage-kick', '2' } } })")
    t = {x.name: x.text for x in lines.values()}
    eq(t, {"kick": "+2 damage-kick", "spark": "+3 fire-damage"}, "gear that boosts them")
    # an install that read the pages before practice costs were read: read again (from oven_help.txt)
    import tempfile
    hf = tempfile.mktemp()
    TEMP_PATHS.append(hf)
    open(hf, "w").write("===== help 1487 [1487] | x\n[1487 ] SPARK\n*Pyromancy spell (5% complexity)\n*Costs 1.6 practices per percent learned.\n*Spell Points Required: 49\n*Deals flames/lightning (2.2 base) damage.\n===== end\n")
    o.lua(f"sbo.helpFile = '{hf}'; sbo.cfg.abilitiesRead = true; sbo.cfg.abilities.spark.practice = nil")
    o.ev("sbo.myAbilities()")
    eq(o.ev("sbo.cfg.abilities.spark.practice"), 1.6, "practice cost read on the second reading")
    # practise next: the most damage per use for the practices, up to 75%
    o.ev("sbo.noteAbilityHelp")(o.L.table_from(["[1490 ] CAUSE LIGHT", "*Diamancy spell (8% complexity)",
        "*Costs 1.8 practices per percent learned.", "*Spell Points Required: 54", "*Deals energy/pain (2.4 base) damage."]))
    o.lua("sbo.cfg.skills['cause light'] = { lrnd = 18 }; sbo.cfg.abilities.spark.practice = 1.6")
    f = o.ev("function() local out = {} sbo.abilitySection(out, 100) local s = {} for _, r in ipairs(out) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end")
    text = f()
    assert "Practise next" in text and "spark" in text.split("Practise next")[1] and "40 practices" in text, f"spark: 2.2/1.6 beats cause light 2.4/1.8; 50→75 = 40: {text}"
    assert "?st" in text, "kick: stamina not in its help page"
    # any character: its own skills not read yet make the next batch
    o.lua("sbo.cfg.helpBatchesDone = {}; for _, b in ipairs(sbo.HELP_BATCHES) do sbo.cfg.helpBatchesDone[b.name] = true end; sbo.cfg.skills.dodge = { lrnd = 40 }")
    name, pages = o.ev("function() return sbo.helpNextBatch() end")()
    eq(name, "your skills and spells not read yet", "from the character's own skills")
    assert "dodge" in list(pages.values()), list(pages.values())


@test
def melee_by_weapon():
    o = Oven()
    o.lua("sbo.cfg.skills = { ['martial arts'] = { lrnd = 76 }, staff = { lrnd = 85 } }")
    staff = ["Your staff will deal High bash damage with Min accuracy, at Low range, with a Max chance to crit for 2x damage.",
      "57 Damage: (+46 from weapon) (+2 from +damage) (+9 from skill & strength) (+1 from weapon skillpower) (38% chance for +3 from enhanced damage) ",
      "51 Accuracy: (+4 from level) (+25 from weapon skill) (+16 from weapon) (+5 from agility) (+1 from personality) (+19 when martial arts activates) ",
      "31% Critical Hit chance:  (+31 from staff)"]
    fists = ["With hand to hand, you will deal Low water damage with Max accuracy, at Min range, with a High chance to crit for 2x damage.",
      "42 Damage: (+38 from weapon) (+1 from +damage) (+4 from skill & strength) (38% chance for +3 from enhanced damage) ",
      "80 Accuracy: (+4 from level) (+25 from weapon skill) (+45 from fists) (+5 from agility) (+1 from personality) (+19 when martial arts activates) ",
      "22% Critical Hit chance:  (+22 from hand to hand)"]
    o.ev("sbo.noteCombat")(o.ev("function(...) return {...} end")(*fists))
    o.ev("sbo.noteCombat")(o.ev("function(...) return {...} end")(*staff))
    # the dummy measured 38.7 a round with the staff: martial arts (18s cooldown) isn't every round
    now = o.ev("sbo.combatModel(nil, nil).offense.now")
    assert 37 < now < 40, now
    text = "\n".join("".join(str(g[2]) for g in r.values()) for r in o.ev("sbo.buildLines(100)").values())
    assert "now: staff" in text and "with fists" in text and "water" in text, text
    assert "42.1" in text and text.index("now: staff") < text.index("with fists"), text


@test
def no_quests_clears_panel():
    # "You aren't currently on any quests.": every quest off the panel; pinned marks stay
    o = Oven()
    o.lua("""sbo.quests['77'] = { name = 'Lemon Run', total = 2, done = 1, active = true }
      sbo.cfg.questPins = { ['77'] = true, ['88'] = true }; sbo.cfg.markPins = { home = { at = 1 } }
      sbo.formatters.quest({ "You aren't currently on any quests." }, 100)""")
    eq(o.ev("next(sbo.quests)"), None, "quests forgotten")
    eq(o.ev("next(sbo.cfg.questPins)"), None, "quest pins gone")
    eq(o.ev("sbo.cfg.markPins.home.at"), 1, "marks stay")


@test
def where_none_around_here():
    # an area with no features: "None around here." is not three features
    o = Oven()
    n = o.ev("""function() local a, f = sbo.readWhere({ "Where is what? Features that Shady Road might contain include:",
      "   None around here.", "When you do find what you're looking for, you might also try WHERE IS <feature> TRACK" }, "x")
      return #f end""")()
    eq(n, 0, "no features")
    n = o.ev("""function() local a, f = sbo.readWhere({ "Where is what? Features that Towne of Rune might contain include:",
      "   bank   food", "When you do find what you're looking for" }, "x") return #f end""")()
    eq(n, 2, "a real list still read")


@test
def go_feature_off_the_map():
    # in a room the map doesn't have: sbo go exit asks the game, and lets it lead (where is exit track)
    o = Oven()
    o.lua("""SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; sbo.busyWhy = function() return nil end
      sbo.cfg.map = true; roomExists = function(id) return false end; sbo.mapRoom = 917745
      sbo.areaNow = function() return 'The Iceberg' end
      sbo.dbx("INSERT OR REPLACE INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('The Iceberg', 'exit', 917755, 917700, 'n', 0)")
      sbo.dbx("INSERT INTO where_features (area, feature) VALUES ('The Iceberg', 'exit')")
      sbo.mapRunNow('exit')""")
    eq(o.ev("SENT[1]"), "where is exit", "asks the game")
    o.lua("""sbo.dbx("INSERT OR REPLACE INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('The Iceberg', 'exit', NULL, 917745, 'e, sw, nw, d, e, s', 1)")
      local q = sbo.quietNext; sbo.quietNext = nil; q.fn({ "You sense that exit may be located e, sw, nw, d, e, s." })""")
    eq(o.ev("SENT[2]"), "e", "the game's path, walked (not track: slow)")
    # each next step as soon as the last has moved you
    o.lua("sbo.onRoomStub = true; sbo.mapRoomId = function() return 917746 end; sbo.onRoom()")
    eq(o.ev("SENT[3]"), "sw", "next step on arrival")
    o.lua("sbo.mapRoomId = function() return 917747 end; sbo.onRoom()")
    eq(o.ev("SENT[4]"), "nw", "and the next")
    o.lua("sbo.stopAll()")
    eq(o.ev("sbo.dirWalk"), None, "sbo stop stops it")
    # on the map too: the game's path, walked as given (not a map walk to the room it was worked out to be)
    o.lua("""SENT = {}; roomExists = function() return true end; sbo.mapRoom = 10490; sbo.areaNow = function() return 'Towne of Rune' end
      sbo.dbx("INSERT OR REPLACE INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('Towne of Rune', 'bank', 10500, 10490, 'n, e', 1)")
      MAPWALK = nil; sbo.mapWalkTo = function(id) MAPWALK = id end
      sbo.whereGo('bank'); local q = sbo.quietNext; sbo.quietNext = nil; q.fn({ "You sense that bank may be located n, e." })""")
    eq((o.ev("SENT[1]"), o.ev("SENT[2]"), o.ev("MAPWALK")), ("where is bank", "n", None), "walks n, e")
    o.lua("sbo.dirWalk = nil")


@test
def go_plans_the_world():
    import struct
    o = Oven()
    home = o.L.globals().OVEN_TEST_HOME
    os.makedirs(home + "/oven_maps", exist_ok=True)
    # a 40 × 24 Alyria: plain, a lake across the middle (x 10-29, y 8-15) with a road round its south side
    # (y 17), and a wall (x 34, y 0-19) the game refuses moves into
    W_, H_ = 40, 24
    PLAIN, LAKE, ROAD, WALL = bytes([0, 160, 0]), bytes([200, 0, 0]), bytes([90, 140, 170]), bytes([200, 0, 200])
    def colour(x, y):
        if x == 34 and y < 20: return WALL
        if 10 <= x <= 29 and 8 <= y <= 15: return LAKE
        if y == 17 and 5 <= x <= 33: return ROAD
        return PLAIN
    rowb = ((W_ * 3 + 3) // 4) * 4
    body = b"".join(b"".join(colour(x, y) for x in range(W_)).ljust(rowb, b"\0") for y in range(H_ - 1, -1, -1))
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, W_, H_, 1, 24, 0, len(body), 2835, 2835, 0, 0)
    open(home + "/oven_maps/alyria.bmp", "wb").write(head + body)
    o.lua("""sbo.WORLD_FILES[1].offset = 1000000; roomExists = function(id) return false end; getPath = function() return false end
      sbo.cfg.world = { offsets = { Alyria = 1000000 }, terrain = { ['00a000'] = 'plain', ['0000c8'] = 'salt water', ['aa8c5a'] = 'paved road' } }
      function CELL(x, y) return 1000000 + y * 40 + x end
      sbo.mounted = function() return true end""")
    # what terrain costs, learned from the mount's stamina on each step ("(Mount: N st)" before the prompt)
    o.lua("""sbo.cfg.stTerrain = nil
      local function step(x, y, terr, mst) sbo.mountPending = mst
        sbo.stTerrainStep({ num = tostring(CELL(x, y)), wilds = 'true', terrain = terr, coord = { name = 'Alyria', x = x, y = y } }) end
      step(0, 0, 'plain', 500); step(1, 0, 'plain', 498); step(2, 0, 'salt water', 496); step(3, 0, 'plain', 484); step(4, 0, 'paved road', 482)
      step(5, 0, 'paved road', 481); step(6, 0, 'plain', 480); step(7, 0, 'salt water', 478); step(8, 0, 'plain', 466)""")
    T = "sbo.cfg.stTerrain.mount"
    eq((round(o.ev(T + "['plain'].avg")), round(o.ev(T + "['salt water'].avg")), round(o.ev(T + "['paved road'].avg"))), (2, 12, 1), "plain 2, water 12, road 1")
    # and from the recordings, once: steps you typed
    open(home + "/oven_record.txt", "w").write("""===== x | cmd=e | room=1
@gmcp room.info = {["num"]="5",["terrain"]="desert",["wilds"]="true"}
(Mount: 900st)
<1hp 1sp 1st>
===== x | cmd=e | room=5
@gmcp room.info = {["num"]="6",["terrain"]="desert",["wilds"]="true"}
(Mount: 896st)
<1hp 1sp 1st>
===== x | cmd=e | room=6
@gmcp room.info = {["num"]="7",["terrain"]="desert",["wilds"]="true"}
(Mount: 892st)
<1hp 1sp 1st>
""")
    o.lua("sbo.cfg.stTerrain1 = nil")
    eq(o.ev("sbo.terrainImport()"), 2, "two steps measured")
    eq(round(o.ev(T + "['desert'].avg")), 4, "desert 4")
    # across the lake: around it on the road (cheaper than 20 rooms of water at 12)
    dirs = list(o.ev("sbo.gridLegDirs('Alyria', 5, 12, 33, 12)").values())
    x, y, wet = 5, 12, 0
    D = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0), "ne": (1, -1), "nw": (-1, -1), "se": (1, 1), "sw": (-1, 1)}
    for d in dirs:
        x, y = x + D[d][0], y + D[d][1]
        if 10 <= x <= 29 and 8 <= y <= 15: wet += 1
    eq((x, y), (33, 12), "it gets there")
    assert wet < 3, (wet, dirs)
    quick = list(o.ev("sbo.gridLegDirs('Alyria', 5, 12, 33, 12, nil, true)").values())
    eq(len(quick), 28, "the quickest walk takes the reachable direct route")
    # a colour the game refused twice, never stood on: left out - the walk goes round the wall's south end
    o.lua("""sbo.mapRoom = CELL(33, 5); sbo.wrongDir('e'); sbo.mapRoom = CELL(33, 6); sbo.wrongDir('east')""")
    eq(o.ev("sbo.cfg.world.refused['c800c8']"), 2, "the wall's colour, refused twice")
    dirs = list(o.ev("sbo.gridLegDirs('Alyria', 32, 2, 37, 2)").values())
    x, y = 32, 2
    for d in dirs:
        x, y = x + D[d][0], y + D[d][1]
        assert not (x == 34 and y < 20), ("through the wall", dirs)
    eq((x, y), (37, 2), "round the wall")
    # the plan: a run from a signpost near you to one near the target, the wilds walked only from there
    o.lua("""sbo.signposts = function() return { { room = CELL(1, 1), dests = { east = 'east' } } } end
      sbo.cfg.runs = { names = { east = {} }, ends = { east = CELL(36, 22) }, endsFixed = 1 }
      sbo.signLabel = function(r) return 'signpost ' .. r end; sbo.signAt = function() return nil end
      sbo.travelLinks = function() return {} end; sbo.recallReady = function() return false end
      gmcp.room = { info = { num = tostring(CELL(0, 0)), wilds = 'true' } }
      P = sbo.planTrip(CELL(0, 0), { CELL(38, 22) }, {})""")
    eq([l.kind for l in o.ev("P.legs").values()], ["wild", "run", "wild"], "a room to the signpost, the run, two rooms on")
    eq(o.ev("P.legs[2].name"), "east", "the run")
    # a worldgate (the game's time command): its two circles joined - the plan goes through it
    o.lua("""sbo.signposts = function() return {} end; sbo.cfg.runs = { names = {}, ends = {}, endsFixed = 1 }
      sbo.cfg.world.zoneMaps = { ['Great Alyrian Underground'] = 'Alyrian Underworld' }
      sbo.worldgateLines({ "Worldgates in Alyria [2, 21], and Alyria [37, 2].", "Worldgates link Rune and the Garbool stronghold." })""")
    eq((o.ev("sbo.cfg.worldgates.a.x"), o.ev("sbo.cfg.worldgates.b.y"), o.ev("sbo.cfg.worldgates.link")), (2, 2, "Rune and the Garbool stronghold"), "read")
    eq(o.ev("sbo.zoneMap('Great Alyrian Underground')"), "Alyrian Underworld", "a zone's world map")
    o.lua("P = sbo.planTrip(CELL(1, 22), { CELL(38, 1) }, {})")
    eq([l.kind for l in o.ev("P.legs").values()], ["wild", "gate", "wild"], "to the gate, through, on")
    assert "enter gate: Alyria [2, 21] → Alyria [37, 2] (the worldgate)" in list(o.ev("(sbo.planLines(P))").values()), list(o.ev("(sbo.planLines(P))").values())
    # going: never on an old reading (user, 2026-12-02) - one a minute old: time first, then planned again; fresh - enter gate
    o.lua("""SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end
      sbo.cfg.worldgates.at = os.time() - 60
      sbo.trip = { targets = { CELL(38, 1) }, used = {}, legs = 0 }; sbo.legStart(P.legs[2], sbo.trip)""")
    eq(o.ev("SENT[#SENT]"), "time", "looks again first")
    o.lua("""CONT = 0; TC = sbo.tripContinue; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.worldgateLines({ "Worldgates in Alyria [2, 21], and Alyria [37, 2]." })""")
    eq(o.ev("CONT"), 1, "then planned again")
    o.lua("sbo.tripContinue = TC; sbo.legStart(P.legs[2], sbo.trip)")
    eq(o.ev("SENT[#SENT]"), "enter gate", "through it")
    # time doesn't answer: not through the gate on the old reading - on without worldgates
    o.lua("""sbo.cfg.worldgates.at = os.time() - 60; SENT = {}; sbo.trip.gateChecked = nil; sbo.trip.rest = { at = 1 }
      sbo.legStart(P.legs[2], sbo.trip)
      CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.wgWait.fn(); sbo.wgWait = nil
      sbo.legStart(P.legs[2], sbo.trip)""")
    eq((list(o.ev("SENT").values()), o.ev("CONT"), o.ev("sbo.trip.used.noGates"), o.ev("sbo.trip.rest")), (["time"], 2, True, None), "no enter gate; no gates from here")
    o.lua("sbo.tripContinue = TC; sbo.cfg.worldgates.at = os.time(); P = sbo.planTrip(CELL(1, 22), { CELL(38, 1) }, { noGates = true })")
    assert "gate" not in [l.kind for l in o.ev("P.legs").values()], "planned without worldgates"
    o.lua("P = sbo.planTrip(CELL(1, 22), { CELL(38, 1) }, {})")
    # one read hours ago: not used
    o.lua("sbo.cfg.worldgates.at = os.time() - 4 * 3600; P = sbo.planTrip(CELL(1, 22), { CELL(38, 1) }, {})")
    assert "gate" not in [l.kind for l in o.ev("P.legs").values()], "an old reading isn't trusted"


@test
def rust_planner_waits_for_snapshot_and_restarts_once_without_lua_ranking():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {e = 2}, [2] = {}})
      sbo.mapRoom = 1
      sbo.cfg.routeWorker = true
      sbo.routeWorkerExecutable = function() return "/test/oven-route-worker" end
      sbo.cellRoom = function() return 1000000 end
      sbo.worldgateCells = function() end
      sbo.planTrip = function() error("Rust-enabled planning entered Lua ranking") end
      sbo.waitForRouteSnapshot = function(_, cb) READY = cb end
      TRIES, CLOSED = 0, 0
      sbo.routeSnapshotQuery = function(request, cb)
        TRIES = TRIES + 1
        sbo.routeSnapshot.worker = {process = {close = function() CLOSED = CLOSED + 1 end}}
        REPLY = cb
        REQUEST = request.line
      end
      function PLAN()
        RESULT = nil
        OK, RESULT = sbo.callTripPlanner(1, {2}, {["run:sigil:3"]=true}, {})
      end
      sbo.runRouteJob(PLAN)
      assert(READY and not RESULT and TRIES == 0)
      sbo.routeSnapshotGeneration = 1
      sbo.routeSnapshot = {started=os.time(), generation=1, offset=1000000, palette={0}, links={}, constraints=true}
      READY(true, sbo.routeSnapshot)
      assert(TRIES == 1 and REQUEST:find("|avoid run 3 736967696c", 1, true))
      REPLY(false, "worker timed out")
      assert(TRIES == 2 and CLOSED == 1 and not RESULT)
      REPLY(true, "no-route")
      assert(OK and not RESULT and not sbo.routeJob)
      sbo.runRouteJob(PLAN)
      REPLY(false, "worker pipe closed")
      REPLY(false, "worker timed out")
      assert(not OK and RESULT == "worker timed out" and TRIES == 4)
      sbo.runRouteJob(PLAN)
      sbo.command("stop")
      REPLY(true, "no-route")
      assert(not RESULT and not sbo.routeJob)
    """)

@test
def route_snapshot_returns_execution_legs_and_rejects_stale_map():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {e = 2}, [2] = {}})
      getRoomArea = function() return 1 end
      getSpecialExitsSwap = function() return {} end
      hasSpecialExitLock = function() return false end
      roomLocked = function() return false end
      hasExitLock = function() return LOCKED end
      sbo.mapRoom = 1
      sbo.cfg.routeWorker = true
      sbo.routeWorkerExecutable = function() return "/test/oven-route-worker" end
      sbo.cfg.routeTrace = true
      sbo.routeSnapshotGeneration = 1
      sbo.routeSnapshot = {started = os.time(), generation = 1, offset = 1000000, palette = {0}, links = {}}
      sbo.cellRoom = function() return 1000000 end
      sbo.worldPos = function() return {map = "Alyria", x = 10, y = 10} end
      sbo.worldgateCells = function() end
      sbo.recallReady = function() return false end
      sbo.routeSnapshotQuery = function(_, cb) REPLY = cb end
      sbo.planTrip = function() error("Rust-enabled planning entered Lua ranking") end
      function PLAN()
        PLAN_RESULT = nil
        PLAN_OK, PLAN_RESULT = sbo.callTripPlanner(1, {2}, {})
      end
      local reply = "route 0.4 2 0|Walk 1 2 1 2 0.4 0 0 - 2:65"
      sbo.runRouteJob(PLAN)
      assert(REPLY and not PLAN_RESULT)
      REPLY(true, reply)
      local dirs, rooms = sbo.legPath(PLAN_RESULT.legs[1])
      assert(PLAN_OK and dirs[1] == "e" and rooms[1] == 2)
      LOCKED = true
      sbo.runRouteJob(PLAN)
      REPLY(true, reply)
      assert(not PLAN_OK and PLAN_RESULT == "the Rust route didn't match the live map")
      sbo.waitForRouteSnapshot = function(_, cb) cb(false, "the new snapshot is unavailable") end
      sbo.runRouteJob(PLAN)
      assert(not PLAN_OK and PLAN_RESULT == "the new snapshot is unavailable")
    """)


@test
def windows_without_a_worker_still_plans_and_detects_an_installed_exe():
    o = Oven()
    o.lua(r"""
      package.config = "\\" .. package.config:sub(2)
      sbo.cfg.routeWorker = true
      sbo.mapRoom = 1
      local exists = io.exists
      io.exists = function(path)
        if path:find("oven-route-worker", 1, true) then
          return INSTALLED and path:match("oven%-route%-worker%.exe$") ~= nil
        end
        return exists(path)
      end
      spawn = function() error("no worker should be spawned") end
      sbo.planTrip = function(here, targets)
        assert(here == 1 and targets[1] == 2)
        return {legs={{kind="walk",from=here,to=targets[1]}}}
      end
      sbo.runRouteJob(function() OK, RESULT = sbo.callTripPlanner(1, {2}, {}) end)
      assert(OK and RESULT.legs[1].to == 2 and not sbo.routeJob)
      assert(sbo.cfg.routeWorker and not sbo.routeWorkerEnabled())
      INSTALLED = true
      assert(sbo.routeWorkerEnabled())
      assert(sbo.routeWorkerExecutable():match("oven%-route%-worker%.exe$"))
    """)


@test
def go_always_has_a_plan_on_foot():
    o = Oven()
    o.lua("""local costs = sbo.gridCosts
      sbo.gridCosts = function(...)
        local G = costs(...)
        G.img = G.img or {}
        return G
      end""")
    o.lua("""roomExists = function() return true end
      AREA = { [10490] = 'Rune', [10463] = 'Rune', [10500] = 'Rune', [61834] = 'Rigel', [61910] = 'Rigel', [61900] = 'Rigel' }
      getRoomArea = function(id) id = tonumber(id) if sbo.isWildRoom(id) then return 'W' end return AREA[id] or 'X' end
      getRoomAreaName = function(a) return a end; getRoomName = function(id) return 'room ' .. id end
      -- each town's rooms two steps from each other (through a room between, its own for each pair)
      local X = {}
      local function join(rooms) for _, a in ipairs(rooms) do for _, b in ipairs(rooms) do if a ~= b then
        local m = -(a * 100000 + b); AREA[m] = AREA[a]; X[a] = X[a] or {}; X[a]['to' .. b] = m; X[m] = { n = b } end end end end
      join({ 10490, 10463, 10500 }); join({ 61834, 61910, 61900 })
      for _, r in ipairs({ 10490, 10463, 10500, 61834, 61910, 61900 }) do X[r] = X[r] or {} end
      MAPSTUB(X)
      sbo.worldPos = function(id) id = tonumber(id)
        if id >= 1000000 then local v = id - 1060834 return { map = 'Alyria', x = v % 2300, y = math.floor(v / 2300) } end
        if AREA[id] == 'Rune' then return { map = 'Alyria', x = 705, y = 763 } end
        if AREA[id] == 'Rigel' then return { map = 'Alyria', x = 751, y = 705 } end end
      function WILD(x, y) return tostring(1060834 + y * 2300 + x) end""")
    # a gate learned from GMCP's exits, however you moved (nothing typed): going out of Rune, and into Rigel
    o.lua("""sbo.gateNote({ num = '10490', wilds = 'false', exits = { n = WILD(684, 760) }, coord = { name = 'Alyria', x = 705, y = 763 } },
                   { num = WILD(684, 760), wilds = 'true', exits = { s = '10490' }, coord = { name = 'Alyria', x = 684, y = 760 } })
      sbo.gateNote({ num = WILD(748, 724), wilds = 'true', exits = { n = '61910' }, coord = { name = 'Alyria', x = 748, y = 724 } },
                   { num = '61910', wilds = 'false', exits = { s = WILD(748, 724) }, coord = { name = 'Alyria', x = 751, y = 705 } })""")
    g = o.ev("sbo.gatesOf('Rune')[1]")
    eq((g.room, g.x, g.y, g.cmd, g.out), (10490, 684, 760, "s", "n"), "Rune's gate: in s, out n")
    g = o.ev("sbo.gatesOf('Rigel')[1]")
    eq((g.room, g.cmd, g.out), (61910, "n", "s"), "Rigel's gate")
    # a command typed just before the move (it was learned as the way in before): the exit's direction wins
    o.lua("""sbo.dbx("INSERT OR REPLACE INTO entrances (wild, room, cmd, map, x, y, t, out) VALUES (%s, 10463, 'socker survery rune', 'Alyria', 706, 763, 0, 'e')", WILD(706, 763))
      sbo.cfg.gates2 = nil""")
    eq(o.ev("sbo.gateCmdFix()"), 1, "one fixed")
    eq(o.rows("SELECT cmd FROM entrances WHERE room = 10463")[0]["cmd"], "w", "the step in: w")
    o.lua("""sbo.gateNote({ num = '10463', wilds = 'false', exits = { e = WILD(706, 763) }, coord = { name = 'Alyria', x = 705, y = 763 } },
                   { num = WILD(706, 763), wilds = 'true', exits = { w = '10463' }, coord = { name = 'Alyria', x = 706, y = 763 } })""")
    eq(o.rows("SELECT cmd FROM entrances WHERE room = 10463")[0]["cmd"], "w", "and stays w")
    o.lua("sbo.dbx('DELETE FROM entrances WHERE room = 10463'); sbo.entranceRows = nil")
    # a recall or ride into the wilds isn't a gate (no exit joins the two rooms)
    eq(o.ev("""sbo.gateNote({ num = '10500', wilds = 'false', exits = { e = '10501' }, coord = { name = 'Alyria', x = 705, y = 763 } },
                   { num = WILD(900, 900), wilds = 'true', exits = { n = WILD(900, 899) }, coord = { name = 'Alyria', x = 900, y = 900 } })"""), None, "not a gate")
    kinds = lambda: [l.kind for l in o.ev("P.legs").values()]
    # from the wilds: through the wilds to the gate, in, on inside
    o.lua("gmcp.room = { info = { num = WILD(814, 755), wilds = 'true' } }; P = sbo.planTrip(tonumber(WILD(814, 755)), { 61834 }, {})")
    eq(kinds(), ["wild", "step", "walk"], "the wilds, the gate, inside")
    eq((o.ev("P.legs[1].to"), o.ev("P.legs[2].cmd"), o.ev("P.legs[2].to")), (int(o.ev("WILD(748, 724)")), "n", 61910), "in at the South Gate")
    # from in a town: out its gate first
    o.lua("gmcp.room = { info = { num = '10500', wilds = 'false' } }; P = sbo.planTrip(10500, { 61834 }, {})")
    eq(kinds()[:3], ["walk", "step", "wild"], "to Rune's gate, out, the wilds")
    eq((o.ev("P.legs[1].to"), o.ev("P.legs[2].cmd")), (10490, "n"), "out through Rune's gate")
    lines = list(o.ev("(sbo.planLines(P))").values())
    eq(lines[:2], ["walk: room 10500 → room 10490 (2 steps)", "n: room 10490 → the wilds outside"], "said so")
    # no gate known either end: out the way the game gives; to the town's spot, where Oven stops for you
    o.lua("sbo.dbx('DELETE FROM entrances'); sbo.entranceRows = nil; P = sbo.planTrip(10500, { 61834 }, {})")
    eq(kinds(), ["whereout", "wild", "unknownin"], "always a plan")
    # going: where is exit, its path walked, then the exit room's way into the wilds (GMCP's exits)
    o.lua("""SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; sbo.mapRoom = 10500; sbo.walk = nil; sbo.quietNext = nil
      sbo.quietly = function(cmd, kind, fn) SENT[#SENT+1] = cmd; QFN = fn end; centerview = function() end
      gmcp.room = { info = { num = '10500', wilds = 'false', exits = { w = '10501' }, coord = { name = 'Alyria', x = 705, y = 763 } } }
      sbo.tripStart({ 61834 })""")
    eq(o.ev("SENT[1]"), "where is exit", "asks the way")
    o.lua("QFN({ 'You sense that exit may be located w.' })")
    eq(o.ev("SENT[2]"), "w", "walks it")
    o.lua("""sbo.mapRoom = 10501; gmcp.room = { info = { num = '10501', wilds = 'false', exits = { s = WILD(704, 764) }, coord = { name = 'Alyria', x = 705, y = 763 } } }
      sbo.mapRoomId = function() return 10501 end; sbo.onRoom()""")
    eq(o.ev("SENT[3]"), "s", "at the exit: out into the wilds")
    # in the wilds, toward the town's spot; stepping into the town on the way: planned on from there
    o.lua("""sbo.mapRoom = tonumber(WILD(704, 764)); gmcp.room = { info = { num = WILD(704, 764), wilds = 'true', coord = { name = 'Alyria', x = 704, y = 764 } } }
      sbo.mapRoomId = function() return tonumber(WILD(704, 764)) end; sbo.onRoom()""")
    assert o.ev("SENT[4]") in ("ne", "n", "e"), o.ev("SENT[4]")
    o.lua("""CONT = 0; TC = sbo.tripContinue; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.mapRoom = 61900; gmcp.room = { info = { num = '61900', wilds = 'false', coord = { name = 'Alyria', x = 751, y = 705 } } }
      sbo.mapRoomId = function() return 61900 end; sbo.onRoom()""")
    eq((o.ev("sbo.dirWalk"), o.ev("CONT")), (None, 1), "in the town: the walk stops, the trip goes on from there")
    o.lua("sbo.tripContinue = TC; sbo.trip = nil")
    # the gates in the recordings: learned once
    home = o.L.globals().OVEN_TEST_HOME
    open(home + "/oven_record.txt", "w").write(
        '@gmcp room.info = {["num"]="61834",["zone"]="Rigel",["exits"]={["n"]="%s",["door"]={}},["coord"]={["x"]=751,["name"]="Alyria",["y"]=705},["wilds"]="false"}\n'
        '@gmcp room.info = {["num"]="%s",["zone"]="Alyria",["exits"]={["s"]="61834"},["coord"]={["x"]=751,["name"]="Alyria",["y"]=704},["wilds"]="true"}\n'
        % (o.ev("WILD(751, 704)"), o.ev("WILD(751, 704)")))
    o.lua("sbo.cfg.gates1 = nil")
    eq(o.ev("sbo.gateImport()"), 1, "one gate from the recording")
    g = o.ev("sbo.gatesOf('Rigel')[1]")
    eq((g.room, g.y, g.cmd, g.out), (61834, 704, "s", "n"), "the North Gate")
    eq(o.ev("sbo.gateImport()"), 0, "once")


@test
def go_runs_to_the_signpost_nearest_first():
    o = Oven()
    o.lua("""local costs = sbo.gridCosts
      sbo.gridCosts = function(...)
        local G = costs(...)
        G.img = G.img or {}
        return G
      end""")
    o.lua("""roomExists = function() return true end
      AREA = { [61834] = 'Rigel', [917755] = -1, [917745] = -1, [12000] = -1 }
      getRoomArea = function(id) id = tonumber(id) if sbo.isWildRoom(id) then return 'W' end return AREA[id] or 'X' end
      getRoomAreaName = function(a) if a == -1 then return -1 end return a end; getRoomName = function(id) return 'room ' .. id end
      -- (the map's real paths: the iceberg's two rooms are joined - not every room of the unnamed area)
      MAPSTUB({ [917755] = { n = 917745 }, [917745] = { s = 917755 }, [61834] = {}, [12000] = {} })
      function WILD(x, y) return 1060834 + y * 2300 + x end
      sbo.worldPos = function(id) id = tonumber(id)
        if id >= 1000000 then local v = id - 1060834 return { map = 'Alyria', x = v % 2300, y = math.floor(v / 2300) } end
        if AREA[id] == 'Rigel' then return { map = 'Alyria', x = 801, y = 545 } end
        if id == 12000 then return { map = 'Alyria', x = 300, y = 300 } end
        return { map = 'Alyria', x = 2044, y = 150 } end
      -- the iceberg is in the map's unnamed area (-1), like another place far off: named and matched by GMCP's zone
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y, zone) VALUES (917755, 'Alyria', 2044, 150, 'The Iceberg')")
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y, zone) VALUES (917745, 'Alyria', 2044, 150, 'The Iceberg')")
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y, zone) VALUES (12000, 'Alyria', 300, 300, 'Elsewhere')")
      sbo.dbx("INSERT OR REPLACE INTO entrances (wild, room, cmd, map, x, y, t) VALUES (%s, 917755, 'n', 'Alyria', 2044, 151, 0)", WILD(2044, 151))
      sbo.dbx("INSERT OR REPLACE INTO entrances (wild, room, cmd, map, x, y, t) VALUES (%s, 12000, 'n', 'Alyria', 300, 301, 0)", WILD(300, 301))
      sbo.entranceRows = nil
      -- a signpost 42 rooms from it, reached by a run from where you are
      HUB = WILD(2010, 175)
      sbo.signpostPoints = function() return { { room = HUB, x = 2010, y = 175, map = 'Alyria' }, { room = WILD(100, 100), x = 100, y = 100, map = 'Alyria' } } end
      sbo.tripEdges = function() return { { from = 61834, to = HUB, run = 'the north' } } end
      sbo.signLabel = function(r) return 'signpost ' .. r end
      gmcp.room = { info = { num = '61834', wilds = 'false' } }""")
    eq((o.ev("select(2, sbo.placeOf(917745))"), o.ev("#sbo.gatesOf(sbo.placeOf(917745))")), ("The Iceberg", 1), "named and matched by zone, not the unnamed area")
    # Mudlet's -1 for the unnamed area is never taken for a name (it crashed the run lookup, and the trip planner with it)
    eq(o.ev("sbo.areaNameOf(-1)"), None, "no name")
    o.lua("sbo.runNames = function() return {} end; sbo.runData = function() return { ends = {} } end")
    o.ev("sbo.runForArea(917745)")
    o.lua("P = sbo.planTrip(61834, { 917745 }, {})")
    eq([l.kind for l in o.ev("P.legs").values()][:3], ["run", "wild", "step"], "the run first, then the wilds from its end, in")
    lines = list(o.ev("(sbo.planLines(P))").values())
    assert lines[0].startswith("run the north") and "The Iceberg" in lines[1], lines
    # found by name (sbo go iceberg), though the map's area has none: its way in
    o.lua("getAreaTable = function() return { Rigel = 7 } end")
    eq([t.id for t in o.ev("(sbo.runTargets('iceberg'))").values()], [917755], "the iceberg's gate")
    eq([t.id for t in o.ev("(sbo.runTargets('the iceberg'))").values()], [917755], "with 'the'")
    # from a room of the wilds the map doesn't have: planned from its spot, not handed to where is
    o.lua("""roomExists = function(id) return not sbo.isWildRoom(tonumber(id)) end; sbo.cfg.map = true
      sbo.mapRoom = WILD(2000, 300); WENT = nil; sbo.goTo = function(id) WENT = id end
      ASKED = nil; WHEREGO = sbo.whereGo; sbo.whereGo = function(q) ASKED = q; return true end; sbo.mapRunNow('Iceberg')""")
    eq((o.ev("type(WENT) == 'table' and WENT[1]"), o.ev("ASKED")), (917755, None), "the plan, not where is iceberg")
    # nothing by that name, in the wilds: where is isn't asked (the wilds have no features)
    o.lua("""sbo.whereGo = WHEREGO; SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; sbo.quietly = function(c) SENT[#SENT+1] = c end
      gmcp.room = { info = { num = tostring(WILD(2000, 300)), wilds = 'true' } }; sbo.mapRunNow('zzz')""")
    eq(o.ev("#SENT"), 0, "nothing sent")


@test
def go_coordinates_select_world_tile():
    o = Oven()
    o.lua("""sbo.cfg.world = { offsets = { ['Great Alyrian Underground'] = 10005834 } }
      sbo.mapRoom = 123
      sbo.worldPos = function(room) if room == 123 then return { map = 'Faerie Plane' } end end
      sbo.worldMapSize = function(file) return file.width or 500, file.height or 500 end
      sbo.goTo = function(id, _, _, label) TARGET, LABEL = id, label end
      sbo.log = function(message) MESSAGE = message end""")
    for query, target, label in (
        ("438, 299", 6149792, "Faerie Plane [438, 299]"),
        ("Alyria [695, 764]", 2818729, "Alyria [695, 764]"),
        ("faerie plane [0, 0]", 6005834, "Faerie Plane [0, 0]"),
        ("Alyrian Underworld [1, 2]", 10006835, "Alyrian Underworld [1, 2]"),
        ("40223", 40223, None),
    ):
        o.lua(f"sbo.command('go {query}')")
        eq((o.ev("TARGET"), o.ev("LABEL")), (target, label), query)
    for query in ("480, 0", "-1, 0", "Unknown Plane [1, 2]"):
        o.lua(f"TARGET = nil; MESSAGE = nil; sbo.command('go {query}')")
        eq(o.ev("TARGET"), None, query)
        assert o.ev("MESSAGE"), query


@test
def quest_steps_are_links():
    o = Oven()
    o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      sbo.quests['77'] = { name = 'Lemon Run', total = 2, done = 1, phases = {
        { n = 1, text = 'Speak with the abbot', done = true }, { n = 2, text = 'Bring a lemon to the abbot' } } }
      ROOMS = { [1] = 100, [2] = 200 }
      sbo.questTarget = function(ph) return ROOMS[ph.n], 'abbot' end; sbo.questGuess = sbo.questTarget
      roomExists = function() return true end; getRoomName = function(id) return 'room ' .. id end
      getPath = function() return false end
      WALKS, MARKED = {}, {}; sbo.mapShow = function(id) MARKED[#MARKED+1] = id end
      sbo.mapWalkTo = function(id) WALKS[#WALKS+1] = id end; sbo.goTo = sbo.mapWalkTo""")
    html_acts = o.ev("function() local h, w, a = sbo.questCardHtml('77', sbo.quests['77']) local out = {} for k, v in pairs(a) do out[#out+1] = k .. '=' .. (v.fold and 'fold' or v.n) end table.sort(out) return table.concat(out, ',') , #h end")
    acts, nlines = html_acts()
    eq((acts, nlines), ("1=fold,2=1,3=2,4=2", 4), "Go and Mark share the fourth line")
    # each line is its own label: a click lands on exactly that line
    o.lua("""sbo.cfg.questPins = { ['77'] = true }; sbo.drawQuestTracker()
      getMousePosition = function() return 10, 10 end
      function CLICK(card, line) local l = WIDGETS['ovenQuestLine' .. card .. '_' .. line]; l.click({ button = 'LeftButton' }); sbo.hudRelease() end""")
    o.lua("""
      for _, label in ipairs({WIDGETS.ovenQuestMark1_4, WIDGETS.ovenQuestLine1_4}) do
        label.move = function(self, x, y) self.x, self.y = x, y end
      end
      sbo.layoutQuestHud()
    """)
    eq(o.ev("WIDGETS.ovenQuestMark1_4.y"), o.ev("WIDGETS.ovenQuestLine1_4.y"), "Mark shares the Go row")
    assert o.ev("WIDGETS.ovenQuestMark1_4.x > WIDGETS.ovenQuestLine1_4.x")
    o.lua("WIDGETS.ovenQuestMark1_4.click({ button = 'LeftButton' }); sbo.hudRelease()")
    eq((list(o.ev("MARKED").values()), len(o.ev("WALKS"))), ([200], 0), "Mark highlights without walking")
    o.lua("CLICK(1, 2)")   # step 1 (finished)
    o.lua("CLICK(1, 4)")   # go ▸
    eq(list(o.ev("WALKS").values()), [100, 200], "a finished step still goes back to its place; go ▸ to the next")
    assert "(done)" in o.ev("SAYS[1]"), o.ev("SAYS[1]")
    # the cursor: a pointing hand on a link line
    o.lua("""CUR = {}; sbo.hudCallbacks({ setClickCallback = function() end, setMoveCallback = function() end, setReleaseCallback = function() end,
        setCursor = function(self, c) CUR[#CUR+1] = c end }, '77', { id = '77', n = 1 })
      sbo.hudCallbacks({ setClickCallback = function() end, setMoveCallback = function() end, setReleaseCallback = function() end,
        setCursor = function(self, c) CUR[#CUR+1] = c end }, '77', nil)""")
    eq(list(o.ev("CUR").values()), ["PointingHand", "OpenHand"], "a link line, a plain line")
    # the title line folds the quest (and unfolds it)
    o.lua("CLICK(1, 1); sbo.drawQuestTracker = function() end")
    assert not o.ev("WIDGETS.ovenQuestMark1_4.shown"), "folding hides the Mark button"
    eq((len(o.ev("WALKS")), o.ev("sbo.cfg.questFolded['77']")), (2, True), "folded, no walk")
    eq(o.ev("#select(1, sbo.questCardHtml('77', sbo.quests['77']))"), 1, "folded: the title alone")
    o.lua("sbo.questAct({ id = '77', fold = true })")
    eq(o.ev("sbo.cfg.questFolded['77']"), None, "unfolded")
    # the questmaster: a link back to where the quest was taken
    o.lua("""sbo.mapRoom = 555; sbo.questReplyRequest = true
      sbo.rememberQuests({ list = {}, detail = { id = '78', name = 'Supplies', master = 'the Abbot', total = 1, done = 0,
        phases = { { n = 1, text = 'Find a lemon' } } } }, false)""")
    eq(o.ev("sbo.quests['78'].masterRoom"), 555, "the room you took it in")
    h, w, a = o.ev("function() return sbo.questCardHtml('78', sbo.quests['78']) end")()
    last = max(k for k, v in a.items() if v.master and not v.markOnly)
    assert a[last].master and "the Abbot" in h[last] and "go ▸" in h[last], h[last]
    assert "&amp;" not in h[last], h[last]
    o.lua("WALKS = {}; sbo.questAct({id = '78', master = true, markOnly = true})")
    eq((o.ev("MARKED[#MARKED]"), len(o.ev("WALKS"))), (555, 0), "mark the questmaster without walking")
    o.lua("sbo.questGoMaster('78')")
    eq(list(o.ev("WALKS").values()), [555], "back to the abbot")
    # "Return to your quest master": the abbot, back to the same room
    o.lua("WALKS = {}; sbo.quests['78'].turnIn = 'your quest master'; sbo.questGoMaster('78')")
    eq(list(o.ev("WALKS").values()), [555], "your quest master is the abbot")
    eq(o.ev("sbo.questReturnTo(sbo.quests['78'])"), "the Abbot", "shown as the abbot")
    o.lua("sbo.quests['78'].turnIn = nil")
    # another quest from the abbot, its room not known (taken before Oven kept it): where you took one from them
    o.lua("WALKS = {}; sbo.quests['79'] = { name = 'More', master = 'the Abbot', complete = true }; sbo.questGoMaster('79')")
    eq(list(o.ev("WALKS").values()), [555], "the abbot's room from the other quest")
    eq(o.ev("sbo.cfg.questMasterRooms['the abbot']"), 555, "kept by name")
    o.lua("sbo.quests['79'] = nil")
    # finished: its "return to" line is a link too
    o.lua("sbo.quests['78'].complete = true; sbo.quests['78'].done = 1; sbo.quests['78'].phases[1].done = true")
    h, w, a = o.ev("function() return sbo.questCardHtml('78', sbo.quests['78']) end")()
    assert any(v.master for v in a.values()), "the complete card's link"
    # and a turn-in button: sends quest complete 78
    line_no = [k for k, v in a.items() if v.turnIn][0]
    assert "turn in" in h[line_no] and "quest complete 78" in h[line_no], h[line_no]
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c end
      gmcp.char = { status = { state = 'playing' } }; sbo.lastStatusPrompt = '<281hp 696sp 457st>'""")
    o.lua("sbo.questAct({ id = '78', turnIn = true })")
    eq(list(o.ev("SENT").values()), ["quest complete 78"], "turned in")
    # the reward: on the card, finished or not
    o.lua("sbo.quests['78'].rewards = { { '19', 'quest points' }, { '0', 'build points' }, { '6,640', 'experience points' } }; sbo.quests['78'].upTo = true")
    h = list(o.lua("return (sbo.questCardHtml('78', sbo.quests['78']))").values())
    import re as _re
    h = [_re.sub("<[^>]+>", "", x) for x in h]
    assert not any("&amp;" in x for x in h), h
    rw = [x for x in h if "quest points" in x]
    assert rw and "6,640" in rw[0] and "build points" not in rw[0] and "Up to" in rw[0], h


@test
def update_uses_curl_with_mudlet_fallback():
    import base64, json
    o = Oven()
    sha = "a" * 40
    pkg = bytes(range(256)) * 50
    o.lua(r"""
      sbo.cfg.bar, sbo.cfg.updateCheck = true, true
      sbo.bar = {rawEcho = function() end}
      sbo.drawBar = function() end
      DL, CURL, NOTES = {}, {}, {}
      downloadFile = function(path, url) DL[#DL+1] = {path, url} end
      sbo.log = function(message) NOTES[#NOTES+1] = message end
      sbo.installFrom = function(path) INSTALLED = path end
      spawn = function(read, exe, ...)
        local args = {...}
        local call = {read = read, exe = exe, url = args[#args], running = true}
        for i, arg in ipairs(args) do if arg == "--output" then call.path = args[i+1] end end
        CURL[#CURL+1] = call
        return {isRunning = function() return call.running end}
      end
      function reply(status, err)
        local call = CURL[#CURL]
        if err then call.read(err .. "\n") end
        call.read("oven_http=" .. status .. "\r\n")
        call.running = false
        local timer = sbo.updateDownload.timer
        local callback = timers[timer][2]
        timers[timer] = nil
        callback()
      end
      package.config = "\\" .. package.config:sub(2)
      sbo.checkForUpdate()
      sbo.update()
    """)
    assert o.ev("#CURL") == 1 and o.ev("#DL") == 0
    assert o.ev("CURL[1].exe") == "curl.exe" and o.ev("sbo.pending") == "update"
    open(o.ev("CURL[1].path"), "w").write(f"0040{'b' * 40} refs/heads/main-old\n003d{sha} refs/heads/main\n0000")
    o.lua('reply("200")')
    assert o.ev("CURL[2].url").endswith(f"/{sha}/VERSION")
    open(o.ev("CURL[2].path"), "w").write("99.0.0\n")
    o.lua('reply("200")')
    assert o.ev("CURL[3].url").endswith(f"/{sha}/Oven.mpackage")

    # A 200 with a partial file is still a failed curl transfer.
    open(o.ev("CURL[3].path"), "wb").write(pkg[:20])
    o.lua('reply("200", "curl: (18) partial transfer")')
    assert o.ev("DL[1][2]").endswith(f"/contents/Oven.mpackage?ref={sha}")
    assert not os.path.exists(o.ev("CURL[3].path")) and not o.ev("INSTALLED")
    with open(o.ev("DL[1][1]"), "w") as f:
        json.dump({"content": base64.b64encode(pkg).decode(), "encoding": "base64"}, f)
    o.lua('sbo.onDownload("sysDownloadDone", DL[1][1])')
    assert not o.ev("sbo.pending")
    assert open(o.ev("INSTALLED"), "rb").read() == pkg
    assert o.ev("#DL") == 1 and not os.path.exists(o.ev("DL[1][1]"))


@test
def release_worker_checks_the_matching_asset_and_preserves_a_working_copy():
    o = Oven()
    o.lua("""
      local home = getMudletHomeDir()
      local commit, sha = string.rep("a", 40), string.rep("b", 64)
      sbo.REPO = "example/oven"
      function PUT(path, text)
        local f = assert(io.open(path, "wb")); f:write(text); f:close()
      end
      function READ(path)
        local f = assert(io.open(path, "rb"))
        local body = f:read("*a"); f:close(); return body
      end
      URLS, TOOLS = {}, {}
      sbo.updateGet = function(key, url) URLS[#URLS + 1] = {key, url} end
      sbo.releaseWorkerTool = function(executable, args, done)
        TOOLS[#TOOLS + 1] = {executable, args[1]}
        if executable == "uname" then return done("Linux x86_64") end
        if executable == "sha256sum" then return done((BAD_HASH and string.rep("c", 64) or sha) .. "  " .. args[1]) end
        if executable == "chmod" then return done("") end
        if BAD_START and executable == home .. "/oven-route-worker" then return done("wrong worker") end
        done("Oven route worker " .. sbo.version .. " " .. commit)
      end
      spawn = function() error("unexpected direct process") end
      sbo.routeSnapshotSoon = function() end
      local dest = home .. "/oven-route-worker"
      PUT(dest, "old")
      function START(shaCommit)
        sbo.syncReleaseWorker(commit)
        assert(URLS[#URLS][1] == "worker_manifest")
        assert(URLS[#URLS][2]:find("/" .. commit .. "/workers/", 1, true))
        local manifest = home .. "/manifest"
        PUT(manifest, table.concat({sbo.version, shaCommit or commit, sha, 3}, " "))
        sbo.releaseWorkerFileReady("worker_manifest", manifest)
      end
      function DOWNLOAD()
        local stage = home .. "/payload.part"
        PUT(stage, "new")
        sbo.releaseWorkerFileReady("worker_binary", stage)
      end
      START("invalid")
      assert(not sbo.pending and READ(dest) == "old")
      START()
      assert(URLS[#URLS][1] == "worker_binary")
      BAD_HASH = true
      DOWNLOAD()
      assert(not sbo.pending and READ(dest) == "old")
      BAD_HASH, BAD_START = nil, true
      START()
      DOWNLOAD()
      assert(not sbo.pending and READ(dest) == "old")
      BAD_START = nil
      START()
      DOWNLOAD()
      assert(not sbo.pending and READ(dest) == "new")
      assert(sbo.cfg.workerReleaseCommit == commit and sbo.cfg.routeWorker)
    """)


@test
def route_worker_version_reports_the_installed_binary():
    o = Oven()
    o.lua("""
      spawn = function() error("unexpected direct process") end
      sbo.routeWorkerExecutable = function() return PATH end
      sbo.releaseWorkerTool = function(path, args, done)
        assert(path == PATH and args[1] == "--version")
        done(REPLY)
      end
      local function read()
        local result
        sbo.readWorkerVersion(function(text) result = text end)
        return result
      end
      assert(read() == "not installed")
      PATH = "/test/oven-route-worker"
      assert(read() == "version unavailable")
      REPLY = "Oven route worker 1.99.242 abc"
      assert(read() == "v1.99.242 (Oven is v" .. sbo.version .. ")")
      REPLY = "Oven route worker " .. sbo.version .. " abc"
      assert(read() == "v" .. sbo.version)
    """)


@test
def release_worker_windows_asset_uses_certutil_and_an_exe():
    o = Oven()
    o.lua(r"""
      local home = getMudletHomeDir()
      local commit, sha = string.rep("a", 40), string.rep("b", 64)
      package.config = "\\" .. package.config:sub(2)
      local getenv = os.getenv
      os.getenv = function(key)
        if key == "PROCESSOR_ARCHITECTURE" then return "AMD64" end
        return getenv(key)
      end
      spawn = function() error("unexpected direct process") end
      sbo.REPO = "example/oven"
      sbo.updateGet = function(key, url) URL = url end
      sbo.routeSnapshotSoon = function() end
      sbo.releaseWorkerTool = function(executable, args, done)
        if executable == "certutil.exe" then
          assert(args[1] == "-hashfile" and args[3] == "SHA256")
          return done("SHA256 hash of file:" .. string.char(10) .. sha .. string.char(10) .. "CertUtil finished.")
        end
        assert(executable:match("%.exe$") and args[1] == "--version")
        done("Oven route worker " .. sbo.version .. " " .. commit)
      end
      sbo.syncReleaseWorker(commit)
      assert(URL:match("windows%-x86_64%.exe%.manifest$"))
      local manifest = home .. "/manifest"
      local f = assert(io.open(manifest, "wb"))
      f:write(table.concat({sbo.version,commit,sha,3}, " ")); f:close()
      sbo.releaseWorkerFileReady("worker_manifest", manifest)
      local payload = home .. "/worker.part"
      f = assert(io.open(payload, "wb")); f:write("new"); f:close()
      sbo.releaseWorkerFileReady("worker_binary", payload)
      assert(io.exists(home .. "/oven-route-worker.exe") and sbo.cfg.workerReleaseCommit == commit)
    """)


@test
def update_reports_both_errors_and_ignores_late_downloads():
    o = Oven()
    o.lua("""
      sbo.cfg.bar = true
      sbo.bar = {rawEcho = function() end}
      sbo.drawBar = function() end
      NOTES, DL = {}, {}
      sbo.log = function(message) NOTES[#NOTES+1] = message end
      downloadFile = function(path) DL[#DL+1] = path end
      spawn = function() error("missing curl") end
      sbo.update()
      runTimers()
    """)
    assert not o.ev("sbo.pending")
    assert "curl: curl could not start" in o.ev("NOTES[#NOTES]")
    assert "Mudlet: download timed out" in o.ev("NOTES[#NOTES]")
    o.lua("sbo.update()")
    assert o.ev("#DL") == 2 and o.ev("DL[1] ~= DL[2]")
    open(o.ev("DL[1]"), "w").write(f"003d{'a' * 40} refs/heads/main\n")
    o.lua('sbo.onDownload("sysDownloadDone", DL[1])')
    assert o.ev("sbo.pending") and not os.path.exists(o.ev("DL[1]"))
    o.lua('sbo.onDownload("sysDownloadError", "Host not found", DL[2])')
    assert not o.ev("sbo.pending")
    assert "curl: curl could not start" in o.ev("NOTES[#NOTES]")
    assert "Mudlet: Host not found" in o.ev("NOTES[#NOTES]")


@test
def hidden_rooms_mapped():
    o = Oven()
    o.lua("""ROOMS, AREAS, EXITS, STUBS, NAMES = {}, {}, {}, {}, {}
      local nextArea = 100
      getAreaTable = function() local t = {} for n, id in pairs(AREAS) do t[n] = id end return t end
      addAreaName = function(n) nextArea = nextArea + 1; AREAS[n] = nextArea; return nextArea end
      deleteArea = function(id) for n, a in pairs(AREAS) do if a == id then AREAS[n] = nil end end
        for r, v in pairs(ROOMS) do if v.area == id then ROOMS[r] = nil end end return true end
      roomExists = function(id) return ROOMS[tonumber(id)] ~= nil end
      addRoom = function(id) ROOMS[id] = { x = 0, y = 0, z = 0 } end
      setRoomArea = function(id, a) ROOMS[id].area = a end
      setRoomName = function(id, n) NAMES[id] = n end
      setRoomCoordinates = function(id, x, y, z) ROOMS[id].x, ROOMS[id].y, ROOMS[id].z = x, y, z end
      getRoomCoordinates = function(id) local r = ROOMS[id] return r.x, r.y, r.z end
      setExit = function(a, b, d) EXITS[a .. d] = b end
      setExitStub = function(id, d, on) STUBS[id .. d] = on or nil end
      updateMap = function() end; centerview = function() end; getRoomArea = function(id) return ROOMS[id] and ROOMS[id].area end
      SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      function GO(dir, name, exits) if dir then sbo.tempNoteSend(dir) end
        gmcp.room = { info = { num = -99, zone = 'Tower of Riga', name = name, exits = exits, wilds = 'false',
          coord = { id = 2, name = 'Verity Isle', x = 69, y = 32 } } }
        sbo.onRoom() end""")
    B = 2000000000
    # A Meeting of Corridors: east 42717, west 42715 - it's 42716
    o.lua("""GO(nil, 'A Meeting of Corridors', { n = -99, n_realnum = 42706, e = -99, e_realnum = 42717, w = -99, w_realnum = 42715 })""")
    eq(o.ev("sbo.mapRoom"), B + 42716, "worked out from east and west")
    assert o.ev("STUBS[%d .. 'n']" % (B + 42716)), "north: a stub (not seen yet)"
    # north, into the armory (one exit back south): it's 42706, through the exit taken
    o.lua("""GO('n', 'A Cluttered Armory', { s = -99, s_realnum = 42716 })""")
    eq(o.ev("sbo.mapRoom"), B + 42706, "through the exit taken")
    eq((o.ev("ROOMS[%d].x" % (B + 42706)), o.ev("ROOMS[%d].y" % (B + 42706))), (0, 1), "a step north")
    eq(o.ev("EXITS['%dn']" % (B + 42716)), B + 42706, "linked both ways")
    eq(o.ev("EXITS['%ds']" % (B + 42706)), B + 42716, "")
    eq(o.ev("NAMES[%d]" % (B + 42706)), "A Cluttered Armory", "named")
    # back south: the same room, not a new one
    o.lua("""GO('s', 'A Meeting of Corridors', { n = -99, n_realnum = 42706, e = -99, e_realnum = 42717, w = -99, w_realnum = 42715 })""")
    eq(o.ev("sbo.mapRoom"), B + 42716, "the same room again")
    # following a friend: nothing typed - the new room's way back to this one says where it is
    o.lua("""GO(nil, 'A Large Gallery', { e = -99, e_realnum = 42716, s = -99, s_realnum = 42725 })""")
    eq(o.ev("sbo.mapRoom"), B + 42715, "came west: the room west of the last one")
    eq(o.ev("ROOMS[%d].x" % (B + 42715)), -1, "placed a step west")
    # a stale direction from long ago doesn't mislead
    o.lua("""sbo.tempNoteSend('n'); sbo.tempLastDirAt = os.time() - 60
      GO(nil, 'A Meeting of Corridors', { n = -99, n_realnum = 42706, e = -99, e_realnum = 42717, w = -99, w_realnum = 42715 })""")
    eq(o.ev("sbo.mapRoom"), B + 42716, "back east, by the way back")
    # following, into a disguised room (no exits): the room comes first, then "Roarke drifts east. / You follow Roarke."
    o.lua("""GO(nil, 'Mirrored Hallway', {})""")
    eq(o.ev("sbo.mapRoom"), B + 42716, "not placed yet")
    o.feed("Roarke drifts east.", "You follow Roarke.")
    eq(o.ev("sbo.mapRoom"), B + 42717, "placed once the follow line says which way")
    eq(o.ev("ROOMS[%d].x" % (B + 42717)), 1, "a step east")
    # its real name, seen later, replaces the disguise; a disguised visit doesn't rename it back
    o.lua("""GO('w', 'A Meeting of Corridors', { n = -99, n_realnum = 42706, e = -99, e_realnum = 42717, w = -99, w_realnum = 42715 })
      GO('e', 'A Five-Way Intersection', { w = -99, w_realnum = 42716, e = -99, e_realnum = 42718 })""")
    eq(o.ev("NAMES[%d]" % (B + 42717)), "A Five-Way Intersection", "the real name")
    o.lua("""GO('w', 'A Meeting of Corridors', { n = -99, n_realnum = 42706, e = -99, e_realnum = 42717, w = -99, w_realnum = 42715 })
      GO('e', 'Mirrored Hallway', {})""")
    eq(o.ev("NAMES[%d]" % (B + 42717)), "A Five-Way Intersection", "kept")
    # out of the area: the temporary map goes
    o.lua("""gmcp.room = { info = { num = 27937, zone = 'Sigil', name = 'Street', wilds = 'false', coord = { id = 1, name = 'Alyria', x = 435, y = 1226 } } }
      sbo.onRoom()""")
    eq((o.ev("sbo.tempMap"), o.ev("next(AREAS)")), (None, None), "cleared on leaving")
    # one left over from last time: cleared at the start
    o.lua("addAreaName('Oven: Tower of Riga'); sbo.tempCleanup()")
    eq(o.ev("next(AREAS)"), None, "cleared at the start")

    o.lua("""
      function ARB(dir, num, name, exits)
        if dir then sbo.tempNoteSend(dir) end
        gmcp.room.info = {num = num, name = name, zone = "Domain of Arbaces", wilds = "false", exits = exits,
          coord = {id = -1, name = "_empty", x = -1, y = -1}}
        sbo.onRoom()
      end
      sbo.worldWasWild, sbo.mapMode = true, "world"
      ARB(nil, "86834", "An Icy Chamber", {door = {exit = "_empty"}, n = -99, n_realnum = 82077})
      ICY = sbo.mapRoom
      assert(ROOMS[ICY] and not ROOMS[86834] and NAMES[ICY] == "An Icy Chamber")
      assert(STUBS[ICY .. "n"] and sbo.mapMode == "local" and sbo.mapCenter == ICY)
      assert(not sbo.worldHere or sbo.worldHere.map ~= "_empty")
      ARB("n", -99, "A Hidden Room", {s = -99, s_realnum = 81001, e = -99, e_realnum = 82300})
      NORTH = sbo.mapRoom
      assert(ICY ~= NORTH and EXITS[ICY .. "n"] == NORTH and not STUBS[ICY .. "n"])
      assert(not EXITS[NORTH .. "s"] and ROOMS[NORTH].y == ROOMS[ICY].y + 1)
      ARB("s", "86834", "An Icy Chamber", {n = -99, n_realnum = 82077})
      assert(sbo.mapRoom == ICY and EXITS[NORTH .. "s"] == ICY)
      ARB(nil, "86834", "_empty", {n = -99, n_realnum = 82077})
      assert(sbo.mapRoom == ICY and NAMES[ICY] == "An Icy Chamber")
      ARB("n", "82080", "A Hidden Room", {s = -99, s_realnum = 81001, e = -99, e_realnum = 82300})
      assert(sbo.mapRoom == NORTH)
      ARB("e", "82077", "A Different Room", {w = "82080"})
      assert(sbo.mapRoom ~= NORTH and EXITS[NORTH .. "e"] == sbo.mapRoom and EXITS[sbo.mapRoom .. "w"] == NORTH)
      local permanent = addAreaName("Imported")
      addRoom(90001); setRoomArea(90001, permanent); setRoomName(90001, "Imported room")
      ARB(nil, "90001", "An altered name", {n = -99, n_realnum = 90002})
      assert(sbo.mapRoom == 90001 and NAMES[90001] == "Imported room" and sbo.tempMap)
      gmcp.room.info = {num = 27937, zone = "Sigil", name = "Street", wilds = "false"}
      sbo.onRoom()
      assert(not sbo.tempMap and not ROOMS[ICY] and not ROOMS[NORTH] and ROOMS[90001])
    """)


@test
def limbo_entry_clears_only_its_old_map_and_waits_for_a_placeable_room():
    o = Oven()
    o.lua("""
      local areas = { ["Oven: Limbo Maze"] = 37, ["Keepsake"] = 38 }
      local rooms = { [999] = 37, [100] = 38 }
      local nextArea, deleted = 40, {}
      getAreaTable = function() return areas end
      addAreaName = function(name) nextArea = nextArea + 1; areas[name] = nextArea; return nextArea end
      deleteArea = function(id)
        deleted[#deleted + 1] = id
        for name, area in pairs(areas) do if area == id then areas[name] = nil end end
        for room, area in pairs(rooms) do if area == id then rooms[room] = nil end end
      end
      roomExists = function(id) return rooms[tonumber(id)] ~= nil end
      addRoom = function(id) rooms[id] = 0 end
      setRoomArea = function(id, area) rooms[id] = area end
      getRoomArea = function(id) return rooms[tonumber(id)] end
      setRoomName = function() end
      setRoomCoordinates = function() end
      centerview = function(id) CENTER = id end
      local function widget()
        return {shown = true, show = function(self) self.shown = true end, hide = function(self) self.shown = false end}
      end
      sbo.mapWidget, sbo.worldLabel = widget(), widget()
      sbo.mapMode, sbo.mapRoom, sbo.mapSearchFocus = "world", 100, 100
      gmcp.room = {info={num=-99, zone="Limbo Maze", name="A Maze of Twisty Passages", exits={n=-99}, wilds="false"}}
      sbo.onRoom()
      assert(deleted[1] == 37 and not rooms[999] and rooms[100] == 38)
      assert(sbo.mapMode == "local" and not sbo.mapWidget.shown and not sbo.worldLabel.shown)
      assert(not sbo.mapRoom and not sbo.mapSearchFocus and not CENTER)
      gmcp.room.info.exits = {e=-99, e_realnum=10602, w=-99, w_realnum=10600}
      sbo.onRoom()
      assert(CENTER == 2000010601 and sbo.mapWidget.shown)
      local area = sbo.tempMap.area
      sbo.onRoom()
      sbo.startLimbo()
      local graph = assert(sbo.limboMap)
      sbo.stopLimbo()
      sbo.startLimbo()
      assert(sbo.limboMap == graph)
      sbo.stopLimbo()
      assert(#deleted == 1 and sbo.tempMap.area == area and rooms[CENTER] == area)
      gmcp.room.info = {num=-99, zone="Ethereal Void", name="Ethereal Void", exits={}, wilds="false"}
      sbo.onRoom()
      assert(deleted[2] == area and rooms[100] == 38)
      gmcp.room.info = {num=-99, zone="Limbo Maze", name="A Maze of Twisty Passages", exits={w_realnum=10988}, wilds="false"}
      sbo.onRoom()
      assert(sbo.tempMap.area ~= area and CENTER == 2000010989 and sbo.mapWidget.shown)
      assert(not sbo.limboMap)
      gmcp.room.info = {num=100, zone="Limbo Maze", name="A Maze of Twisty Passages", exits={}}
      sbo.onRoom()
      assert(CENTER ~= 100 and rooms[CENTER] == sbo.tempMap.area and rooms[100] == 38)
    """)


@test
def world_map_sigil_display_uses_new_tiles_without_replacing_routing_bitmap():
    o = Oven()
    folder = Path(o.home) / "oven_maps"
    folder.mkdir(exist_ok=True)
    asset = "sigilug-annwn-20261023.bmp"
    o.lua("""
      local map = "Sigil Underground"
      BASE_MAP = {}
      sbo.worldImage = function(name) assert(name == map); return BASE_MAP end
      sbo.worldFetch = function(entry) FETCH = entry; REQUESTS = (REQUESTS or 0) + 1 end
      assert(sbo.worldDisplayImage(map) == BASE_MAP)
      assert(sbo.worldDisplayImage(map) == BASE_MAP and REQUESTS == 1)
      assert(FETCH.url == "https://raw.githubusercontent.com/x/y/main/maps/sigilug-annwn-20261023.bmp")
    """)
    shutil.copyfile(Path(ROOT) / "maps" / asset, folder / asset)
    o.lua("""
      local map = "Sigil Underground"
      local img = sbo.worldDisplayImage(map)
      assert(img ~= BASE_MAP and img.w == 2300 and img.h == 1500)
      local function pixel(x, y)
        local offset = img.off + (img.h - 1 - y) * img.row + x * 3
        return img.data:byte(offset + 1, offset + 3)
      end
      local b, g, r = pixel(1342, 1063)
      assert(b == 128 and g == 128 and r == 128)
      b, g, r = pixel(1319, 1144)
      assert(b == 255 and g == 0 and r == 255)
      assert(sbo.worldDisplayImage(map) == img and sbo.worldImage(map) == BASE_MAP)
      assert(not sbo.worldImages["sigilug-annwn-20261023.bmp"])
    """)


@test
def world_map_draws_alyria_from_annwn_unless_turned_off():
    o = Oven()
    folder = Path(o.home) / "oven_maps"
    folder.mkdir(exist_ok=True)
    asset = "alyria-annwn-20261023.bmp"
    o.lua("""
      BASE_MAP = {}
      sbo.worldImage = function(name) return BASE_MAP end
      sbo.worldFetch = function(entry) FETCH = entry end
      assert(sbo.worldDisplayImage("Alyria") == BASE_MAP)
      assert(FETCH.url == "https://raw.githubusercontent.com/x/y/main/maps/alyria-annwn-20261023.bmp")
    """)
    shutil.copyfile(Path(ROOT) / "maps" / asset, folder / asset)
    o.lua("""
      local img = sbo.worldDisplayImage("Alyria")
      assert(img ~= BASE_MAP and img.w == 2300 and img.h == 1500)
      assert(not sbo.worldImages["alyria-annwn-20261023.bmp"], "never the planner's map")
      sbo.cfg.worldAnnwn = false
      assert(sbo.worldDisplayImage("Alyria") == BASE_MAP, "map.annwn off: Oven's own colours")
    """)


@test
def world_map_follows_through_a_portal():
    o = Oven()
    o.lua("""DL = {}; downloadFile = function(path, url) DL[#DL+1] = url end
      sbo.mapMode = 'world'; sbo.worldLabel = { echo = function() end, setStyleSheet = function() end, show = function() end, hide = function() end }
      local function at(num, map, x, y, wild) gmcp.room = { info = { num = num, wilds = wild, coord = { name = map, x = x, y = y } } }; sbo.worldOnRoom(); sbo.worldDrawNow() end
      AT = at""")
    o.lua("AT('3933989', 'Alyria', 1709, 1710, 'true')")
    o.lua("AT('6102034', 'Faerie Plane', 200, 200, 'true')")
    assert any("faerieplane.bmp" in u for u in o.ev("DL").values()), list(o.ev("DL").values())
    eq(o.ev("sbo.worldV.map"), "Faerie Plane", "the map you are on")


@test
def world_map_names_towns():
    o = Oven()
    o.lua("""roomExists = function() return true end; sbo.isWildRoom = function(id) return tonumber(id) > 1000000 end
      getRoomArea = function(id) return tonumber(id) < 200 and 1 or 2 end
      getRoomAreaName = function(a) return a == 1 and "Towne of Rune" or "Xaventry" end
      sbo.worldNote({ num = '101', wilds = 'false', coord = { name = 'Alyria', x = 435, y = 1226 } })
      sbo.worldNote({ num = '102', wilds = 'false', coord = { name = 'Alyria', x = 435, y = 1226 } })
      sbo.worldNote({ num = '301', wilds = 'false', coord = { name = 'Alyria', x = 1619, y = 540 } })""")
    eq(o.ev("sbo.worldTownAt('Alyria', 435, 1226, 4)"), "Towne of Rune", "on its spot")
    eq(o.ev("sbo.worldTownAt('Alyria', 437, 1227, 4)"), "Towne of Rune", "a few pixels off")
    eq(o.ev("sbo.worldTownAt('Alyria', 445, 1226, 4)"), None, "too far at ×4")
    eq(o.ev("sbo.worldTownAt('Alyria', 445, 1226, 0.5)"), "Towne of Rune", "zoomed out, further counts")
    eq(o.ev("sbo.worldTownAt('Faerie Plane', 435, 1226, 4)"), None, "another map")
    o.lua("sbo.worldNote({ num = '302', wilds = 'false', coord = { name = 'Alyria', x = 1700, y = 600 } })")
    eq(o.ev("sbo.worldTownAt('Alyria', 1700, 600, 4)"), "Xaventry", "a new place counts at once")
    # hovering names it in the footer; a click puts it before the spot
    o.lua("""ST = {}; sbo.mapSearchStatus = { echo = function(_, t) ST[#ST+1] = t end }; sbo.mapMode = 'world'
      sbo.worldView = { x0 = 430, y0 = 1220, zoom = 4 }; sbo.worldV = { zoomI = 7, map = 'Alyria' }
      sbo.worldMove({ x = 20, y = 24 })""")
    assert "Towne of Rune" in o.ev("ST[#ST]"), o.ev("ST[#ST]")
    o.lua("sbo.worldMove({ x = 200, y = 200 })")
    assert "Towne of Rune" not in (o.ev("ST[#ST]") or ""), o.ev("ST[#ST]")
    o.lua("""getMousePosition = function() return 50, 50 end
      sbo.worldPress({ button = 'LeftButton', x = 20, y = 24 }); sbo.worldRelease()""")
    assert "Towne of Rune · 435,1226" in o.ev("ST[#ST]"), o.ev("ST[#ST]")
    # a place the game's map doesn't have (only on Oven's temporary map while you were in it): named by GMCP's zone
    o.lua("""roomExists = function(id) return tonumber(id) < 900000 end
      sbo.worldNote({ num = '917755', zone = 'The Iceberg', wilds = 'false', coord = { name = 'Alyria', x = 2044, y = 150 } })""")
    eq(o.ev("sbo.worldTownAt('Alyria', 2044, 150, 4)"), "The Iceberg", "named after it's gone from the map")
    # and found by a search
    o.lua("sbo.worldFit = function(f) FIT = f end; sbo.worldDraw = function() end")
    eq(o.ev("sbo.worldSearch('iceberg')"), 1, "search finds it")
    # places kept before names were: named from the recordings, once
    home = o.L.globals().OVEN_TEST_HOME
    open(home + "/oven_record.txt", "w").write(
        '@gmcp room.info = {["num"]="917734",["zone"]="The Iceberg",["coord"]={["id"]=1,["x"]=2050,["name"]="Alyria",["y"]=160},["wilds"]="false"}\n'
        '@gmcp room.info = {["num"]="1410178",["zone"]="Alyria",["coord"]={["x"]=2044,["name"]="Alyria",["y"]=151},["wilds"]="true"}\n')
    o.lua("sbo.dbx('INSERT OR REPLACE INTO room_xy (room, map, x, y) VALUES (917734, \\'Alyria\\', 2050, 160)')")
    eq(o.ev("sbo.worldTownAt('Alyria', 2050, 160, 4)"), None, "no name yet")
    eq(o.ev("sbo.worldZoneImport()"), 1, "one place room from the recording")
    eq(o.ev("sbo.worldTownAt('Alyria', 2050, 160, 4)"), "The Iceberg", "named")
    eq(o.ev("sbo.worldZoneImport()"), 0, "once")


@test
def world_waterways():
    o = Oven()
    home = o.L.globals().OVEN_TEST_HOME
    # a colour learned from a waterway before: wrong (it's the land above) - forgotten
    o.lua("sbo.cfg.world = { offsets = {}, terrain = { ['552de2'] = 'sailable-bridge', ['618347'] = 'plain' } }")
    eq(o.ev("sbo.worldWaterUnlearn()"), 1, "one wrong colour")
    eq((o.ev("sbo.cfg.world.terrain['552de2']"), o.ev("sbo.cfg.world.terrain['618347']")), (None, "plain"), "the plain one stays")
    # a sail: each room kept, the steps between joined; not a terrain colour
    o.lua("""local function at(x, y, t) sbo.worldNote({ num = tostring(1060834 + y * 2300 + x), wilds = 'true', terrain = t, coord = { name = 'Alyria', x = x, y = y } }) end
      at(500, 1000, 'plain'); at(514, 1004, 'sailable-bridge'); at(514, 1005, 'sailable-bridge'); at(505, 1014, 'sailable-bridge'); at(600, 1100, 'plain')""")
    W = "sbo.cfg.world.water.Alyria"
    eq(o.ev("(function() local n = 0 for _ in pairs(" + W + ".pts) do n = n + 1 end return n end)()"), 3, "three waterway rooms")
    eq(o.ev("(function() local n = 0 for _ in pairs(" + W + ".segs) do n = n + 1 end return n end)()"), 2, "joined in order")
    eq(o.ev("sbo.cfg.world.terrain['552de2']"), None, "no terrain learned from them")
    # from a recording (hand-written): read once
    open(home + "/oven_record.txt", "w").write(
        '===== 2026-11-16 22:00:00 | cmd= | room=1\n'
        '@gmcp room.info = {["num"]="3480909",["terrain"]="sailable-bridge",["coord"]={["y"]=1052,["x"]=475,["name"]="Alyria"},["wilds"]="true"}\n'
        '@gmcp room.info = {["num"]="3467116",["terrain"]="sailable-bridge",["coord"]={["y"]=1046,["x"]=482,["name"]="Alyria"},["wilds"]="true"}\n')
    eq(o.ev("sbo.worldWaterImport()"), 2, "two from the recording")
    assert o.ev(W + ".segs['475,1052>482,1046']"), "joined"
    eq(o.ev("sbo.worldWaterImport()"), 0, "once")


@test
def world_natural_colours():
    import struct, os as _os
    o = Oven()
    home = o.L.globals().OVEN_TEST_HOME
    _os.makedirs(home + "/oven_maps", exist_ok=True)
    # a 7 x 5 bitmap: green (a forest kind) on the left, magenta (a water kind) on the right
    W_, H_ = 7, 5
    rowb = ((W_ * 3 + 3) // 4) * 4
    def col(x, y): return bytes([200, 0, 200]) if x >= 4 else bytes([0, 160, 0])   # (blue, green, red)
    body = b"".join(b"".join(col(x, y) for x in range(W_)).ljust(rowb, b"\0") for y in range(H_ - 1, -1, -1))
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, W_, H_, 1, 24, 0, len(body), 2835, 2835, 0, 0)
    open(home + "/oven_maps/alyria.bmp", "wb").write(head + body)
    o.lua("sbo.worldImage('Alyria'); sbo.worldHere = { map = 'Alyria', x = 3, y = 2, wild = true }")
    # the game's mini-map round you (you at 3,2): * forest on the left, ~ water on the right
    for l in ["****~~~", "***@~~~", "****~~~"]:
        o.lua("sbo.worldMapLine(%r, nil)" % l)
    o.lua("sbo.worldMapLine('A Leafy Path', nil)")
    eq((o.ev("(next(sbo.cfg.world.pal['00a000'].sym))"), o.ev("sbo.cfg.world.pal['00a000'].sym['*']"), o.ev("(next(sbo.cfg.world.pal['c800c8'].sym))")), ("*", 11, "~"), "each colour's symbol")
    # drawn naturally: the green kind as forest, the magenta kind as water
    r = o.ev("""(function() local img = sbo.worldImage('Alyria') local rows = sbo.worldCut(img, 3, 2, 1, 7, 1)
      local s = rows[1] local function px(i) local b, g, r = s:byte(i * 3 + 1, i * 3 + 3) return r .. ',' .. g .. ',' .. b end
      return px(1) .. ' ' .. px(6) end)()""")
    eq(r, "52,112,52 45,90,170", "forest green, water blue")
    # not seen yet: grey; the game's own colours on request
    o.lua("sbo.cfg.world.pal = {}; sbo.worldNaturalReset()")
    r = o.ev("(function() local s = sbo.worldCut(sbo.worldImage('Alyria'), 3, 2, 1, 7, 1)[1] local b, g, r = s:byte(4, 6) return r .. ',' .. g .. ',' .. b end)()")
    eq(r, "62,62,66", "unknown: grey")
    # (a colour in all four corners is the sea - this little map's corners differ, so there's none here)
    eq(o.ev("next(sbo.worldEdges or {})"), None, "no edge colour")
    o.lua("sbo.cfg.worldColours = 'game'")
    r = o.ev("(function() local s = sbo.worldCut(sbo.worldImage('Alyria'), 3, 2, 1, 7, 1)[1] local b, g, r = s:byte(4, 6) return r .. ',' .. g .. ',' .. b end)()")
    eq(r, "0,160,0", "map.colours game: the bitmap's own")
    # one that is: drawn deep blue - also for a map already loaded by an Oven from before
    o.lua("sbo.worldImages = {}; sbo.cfg.worldColours = 'natural'")
    body2 = b"".join(b"".join(bytes([85, 213, 32]) if (x in (0, W_ - 1) or y in (0, H_ - 1)) else col(x, y) for x in range(W_)).ljust(rowb, b"\0") for y in range(H_ - 1, -1, -1))
    open(home + "/oven_maps/alyria.bmp", "wb").write(head + body2)
    o.lua("sbo.worldImage('Alyria').edgeChecked = nil; sbo.worldEdges = nil; sbo.worldNaturalReset()")
    r = o.ev("(function() local s = sbo.worldCut(sbo.worldImage('Alyria'), 3, 2, 1, 7, 1)[1] local b, g, r = s:byte(4, 6) return r .. ',' .. g .. ',' .. b end)()")
    eq(r, "14,30,82", "the open sea: darker than deep water")
    # still deep blue once the sea has learned its ~ (the mini-map draws all water as ~)
    o.lua("sbo.cfg.world.pal['20d555'] = { sym = { ['~'] = 50 } }; sbo.worldNaturalReset()")
    eq(o.ev("table.concat(sbo.worldNaturalRGB('20d555'), ',')"), "14,30,82", "the open sea with ~: still the darkest")
    # water kinds share ~ but not a colour: told apart by a specific name (deep, shallow, river), else by the
    # game's own colour - "salt water" is both the dark sea (|B blue) and the lighter one (|C cyan)
    o.lua("""sbo.cfg.world.terrain = sbo.cfg.world.terrain or {}
      local pal, ter = sbo.cfg.world.pal, sbo.cfg.world.terrain
      for hex, v in pairs({ aa0001 = { 'deep water' }, aa0002 = { 'shallow water' }, aa0004 = { 'river' },
                            aa0006 = { 'salt water', '0,0,255' }, aa0007 = { 'salt water', '0,255,255' }, aa0008 = { 'salt water' } }) do
        pal[hex] = { sym = { ['~'] = 9 }, rgb = v[2] and { [v[2]] = 9 } or nil }; ter[hex] = v[1]
      end""")
    eq([o.ev("table.concat(sbo.worldNaturalRGB('%s'), ',')" % h) for h in ("aa0001", "aa0002", "aa0004", "aa0006", "aa0007", "aa0008")],
       ["28,58,135", "72,122,190", "50,100,180", "28,58,135", "45,90,170", "45,90,170"],
       "deep, shallow, river, salt water drawn blue (deep), salt water drawn cyan (the sea), salt water not seen yet")
    # two bands of the same "salt water" cyan: the one along the coast is the shallows
    o.lua("""local pal = sbo.cfg.world.pal
      pal['bb0001'] = { sym = { ['~'] = 9 }, rgb = { ['0,255,255'] = 9 } }; sbo.cfg.world.terrain['bb0001'] = 'salt water'
      pal['bb0002'] = { sym = { ['~'] = 9 }, rgb = { ['0,255,255'] = 9 } }; sbo.cfg.world.terrain['bb0002'] = 'salt water'
      pal['bb0003'] = { sym = { ['.'] = 9 } }
      local function b(h) return string.char(tonumber(h:sub(5, 6), 16), tonumber(h:sub(3, 4), 16), tonumber(h:sub(1, 2), 16)) end
      sbo.worldNb = { [b('bb0001')] = { [b('bb0002')] = 50, [b('aa0006')] = 50 },
                      [b('bb0002')] = { [b('bb0001')] = 50, [b('bb0003')] = 40 } }""")
    eq([o.ev("table.concat(sbo.worldNaturalRGB('%s'), ',')" % h) for h in ("bb0001", "bb0002")], ["45,90,170", "72,122,190"], "the sea, the shallows by the beach")
    # (also when drawn as a colour that is two things: its ~ regions keep the shallows)
    o.lua("sbo.cfg.world.reg = { ['alyria.bmp'] = { bb0002 = { ['0,0'] = { ['~'] = 5 }, ['9,9'] = { ['.'] = 5 } } } }; sbo.worldNaturalReset(); sbo.worldAmbig('alyria.bmp')")
    eq(o.ev("(function() local s = sbo.worldRegColour('alyria.bmp', string.char(2, 0, 187), 1, 1) local b, g, r = s:byte(1, 3) return r .. ',' .. g .. ',' .. b end)()"), "72,122,190", "drawn: still the shallows")
    o.lua("sbo.cfg.world.reg = nil; sbo.worldNaturalReset()")
    o.lua("sbo.worldNb = nil")
    # a land colour keeps its symbol's colour whatever its name
    o.lua("sbo.cfg.world.pal['aa0005'] = { sym = { ['*'] = 9 } }; sbo.cfg.world.terrain['aa0005'] = 'deep water'")
    eq(o.ev("table.concat(sbo.worldNaturalRGB('aa0005'), ',')"), "52,112,52", "symbol first on land")
    # a line of game text isn't a map row; one that looks like one isn't read without an @
    # the ASCII colour palette: the mini-map's own colours. The colour GMCP gave the terrain when you stood on it (|B, |C…, as
    # your Mudlet draws them, learned from the mini-map); else the colour the mini-map drew its symbol in there -
    # not the marks over it (a mountain colour with magenta I's on it stays grey); else the symbol's usual colour;
    # else the natural one; the open sea stays the darkest
    o.lua("""sbo.cfg.worldColours = nil
      NATURAL_DEFAULT = sbo.worldColourMode()
      sbo.cfg.worldColours = 'ascii'
      local pal = sbo.cfg.world.pal
      pal['aa0009'] = { sym = { ['*'] = 3 } }
      pal['aa000a'] = { sym = { ['^'] = 616, I = 120 }, sc = { ['^'] = { ['128,128,128'] = 92 }, I = { ['255,0,255'] = 121 } } }
      pal['aa000b'] = { sym = { ['^'] = 5 } }
      pal['aa000c'] = { sym = { ['~'] = 9 }, sc = { ['~'] = { ['0,0,250'] = 9 } } }
      sbo.worldLookNote('aa000c', '~', '|B'); sbo.worldLookNote('aa0007', '~', '|C')
      sbo.worldLookNote('aa000d', '#', '|Y')
      -- (learned before 1.63.1: colours not kept by symbol)
      pal['aa000e'] = { sym = { ['~'] = 9891, ['%'] = 2461 }, rgb = { ['0,0,255'] = 8946, ['0,128,0'] = 2461 } }
      pal['aa000f'] = { sym = { ['^'] = 616, I = 120, ['='] = 182 }, rgb = { ['255,0,255'] = 121, ['128,128,128'] = 92 } }
      sbo.worldNaturalReset()""")
    eq(o.ev("NATURAL_DEFAULT"), "natural", "natural by default")
    eq([o.ev("table.concat(sbo.worldAsciiRGB('%s'), ',')" % h) for h in ("aa000a", "aa000b", "aa000c", "aa0007", "aa000d", "aa0009", "20d555", "aa000e", "aa000f")],
       ["128,128,128", "128,128,128", "0,0,250", "0,255,255", "255,255,0", "52,112,52", "14,30,82", "0,0,255", "128,128,128"],
       "mountain under magenta marks, another ^ not seen in colour, |B as this Mudlet draws it, |C, |Y, * never seen in colour (natural), open sea, old votes: sea mostly blue, mountain not magenta")
    # GMCP's look of the room you're in is kept by the bitmap colour under you
    o.lua("sbo.worldNote({ num = '1027', wilds = 'true', terrain = 'plain', coord = { name = 'Alyria', x = 3, y = 2, sym = '*', color = '|y' } })")
    eq(o.ev("(function() local n = 0 for k, v in pairs(sbo.cfg.world.look) do if v.col == '|y' then n = n + 1 end end return n end)()"), 1, "learned from GMCP")
    # one colour, two things: a wall line (magenta I) in one place, specks in the mountains (^) in another - each
    # drawn as what the mini-map showed for it nearby
    o.lua("""sbo.cfg.world.pal['00a000'] = { sym = { I = 5, ['^'] = 5 }, sc = { I = { ['255,0,255'] = 5 } } }
      sbo.cfg.world.look = {}
      sbo.cfg.world.reg = nil
      for i = 1, 5 do sbo.worldRegNote('alyria.bmp', '00a000', 1, 1, 'I') end
      for i = 1, 5 do sbo.worldRegNote('alyria.bmp', '00a000', 200, 200, '^') end
      sbo.cfg.world.pal['00a000'].sym.I = 6; sbo.cfg.world.pal['00a000'].sc['^'] = { ['128,128,128'] = 4 }
      sbo.worldNaturalReset()""")
    eq(o.ev("sbo.worldRegSym('alyria.bmp', '00a000', 3, 2)"), "I", "near the wall")
    eq(o.ev("sbo.worldRegSym('alyria.bmp', '00a000', 210, 190)"), "^", "in the mountains")
    r = o.ev("(function() local s = sbo.worldCut(sbo.worldImage('Alyria'), 3, 2, 1, 7, 1)[1] local b, g, r = s:byte(10, 12) return r .. ',' .. g .. ',' .. b end)()")
    eq(r, "255,0,255", "drawn as the wall there (2, 2)")
    eq(o.ev("table.concat(sbo.worldAsciiRGB('00a000', '^'), ',')"), "128,128,128", "and as the mountains' ^ elsewhere")
    # a colour that is the deep sea and a jungle walked through every day (seen as % far more often): unseen, it's
    # what it borders - the sea
    o.lua("""local pal = sbo.cfg.world.pal
      pal['cc0001'] = { sym = { ['~'] = 100, ['%'] = 900 } }
      pal['cc0002'] = { sym = { ['~'] = 50 } }; pal['cc0003'] = { sym = { ['.'] = 50 } }
      sbo.cfg.world.reg = nil; sbo.cfg.world.ctx = nil
      local function b(h) return string.char(tonumber(h:sub(5, 6), 16), tonumber(h:sub(3, 4), 16), tonumber(h:sub(1, 2), 16)) end
      sbo.worldNb = { [b('cc0001')] = { [b('cc0002')] = 400, [b('cc0003')] = 30 } }
      sbo.worldNaturalReset()""")
    eq((o.ev("sbo.worldUsualSym('cc0001')"), o.ev("sbo.worldAreaSym('cc0001')")), ("%", "~"), "seen most as jungle, but it lies by the sea")
    o.lua("sbo.worldNb = nil; sbo.worldNaturalReset()")
    eq((o.ev("sbo.worldMapRowLike('The Light Forest')"), o.ev("sbo.worldMapRowLike('   ~~..!!@==')")), (False, True), "rows")


@test
def wilderness_travel_uses_one_mapper():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {}, [101] = {}, [102] = {}, [200] = {}})
      sbo.cfg.map = true; sbo.cfg.mapPanel = true; sbo.createMapPanel()
      sbo.worldNote = function() end
      sbo.tripContinue = function() end
      local centered = {}
      sbo.centerOn = function(id) centered[#centered + 1] = id end
      local function at(id, wild)
        gmcp = {room = {info = {num = tostring(id), wilds = wild}}}
        sbo.onRoom()
      end
      at(100, "true")
      sbo.mapSetMode("local", true)
      sbo.tripStart({200})
      assert(sbo.mapMode == "world")
      at(101, "true")
      assert(#centered == 0)
      sbo.mapSetMode("local", true)
      at(102, "true")
      assert(sbo.mapMode == "world" and #centered == 0)
      sbo.mapSetMode("local")
      at(101, "true")
      assert(sbo.mapMode == "local" and centered[1] == 101)
      at(200, "false")
      assert(sbo.mapMode == "local" and centered[2] == 200)
      at(100, "true")
      assert(sbo.mapMode == "world" and #centered == 2)
    """)


@test
def world_map():
    import struct, os as _os
    o = Oven()
    home = o.L.globals().OVEN_TEST_HOME
    _os.makedirs(home + "/oven_maps", exist_ok=True)
    # a 10 × 6 Alyria: green, with one blue pixel at (7, 2)
    W_, H_ = 10, 6
    rowb = ((W_ * 3 + 3) // 4) * 4
    px = {(7, 2): bytes([200, 0, 0])}
    body = b"".join(b"".join(px.get((x, y), bytes([0, 160, 0])) for x in range(W_)).ljust(rowb, b"\0") for y in range(H_ - 1, -1, -1))
    head = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, W_, H_, 1, 24, 0, len(body), 2835, 2835, 0, 0)
    open(home + "/oven_maps/alyria.bmp", "wb").write(head + body)
    o.lua("""sbo.WORLD_FILES[1].offset = 1000
      roomExists = function(id) return true end; getRoomArea = function(id) return tonumber(id) >= 5000 and 7 or 1 end""")
    # a wild room's number is its pixel; GMCP teaches the numbering and the terrain's colour
    o.lua("""sbo.worldImage('Alyria')
      sbo.worldNote({ num = '1027', wilds = 'true', terrain = 'lake', coord = { name = 'Alyria', x = 7, y = 2 } })""")
    eq(o.ev("sbo.cfg.world.offsets.Alyria"), 1000, "offset learned")
    eq(o.ev("sbo.cfg.world.terrain['0000c8']"), "lake", "the blue pixel is a lake")
    p = o.ev("sbo.worldPos(1000 + 3 * 10 + 4)")
    eq((p.x, p.y), (4, 3), "room → pixel")
    # a town room: where GMCP said it was; another of its area: there too
    o.lua("sbo.worldNote({ num = '5001', wilds = 'false', coord = { name = 'Alyria', x = 2, y = 1 } })")
    eq((o.ev("sbo.worldPos(5001).x"), o.ev("sbo.worldPos(5001).y")), (2, 1), "a visited town room")
    o.lua("sbo.worldRoomXY = {}")
    eq(o.ev("sbo.worldPos(5999).x"), 2, "a room of the same area")
    o.lua("sbo.cfg.worldNatural = false")   # (the bitmap colours here; natural ones: world_natural_colours)
    # the cut-out at ×2, sharp: 4 × 4 screen pixels around (7, 2)
    n, w1, blue = o.ev("""function() local img = sbo.worldImage('Alyria') local r = sbo.worldCut(img, 7, 2, 2, 4, 4)
      return #r, #r[1], r[3]:sub(1 + 2 * 3, 3 + 2 * 3) == string.char(200, 0, 0) end""")()
    eq((n, w1, blue), (4, 12, True), "4 rows of 4 pixels, (7,2) in the middle, two screen pixels a room")
    # the bitmap it writes reads back
    ok = o.ev("""function() local img = sbo.worldImage('Alyria') local r = sbo.worldCut(img, 5, 3, 1, 8, 6) local b = sbo.worldBmp(r, 8)
      local function le(i) return b:byte(i) + b:byte(i + 1) * 256 end
      return b:sub(1, 2) == 'BM' and le(19) == 8 and le(23) == 6 and #b == 54 + 8 * 3 * 6 end""")()
    assert ok, "a 8 × 6 bitmap"
    # the panel: World draws a file with you on it; walking into the wilds switches to World, a town back to Local
    o.lua("""sbo.cfg.map = true; sbo.cfg.mapPanel = true; sbo.createMapPanel()
      gmcp.room = { info = { num = '1027', wilds = 'true', terrain = 'lake', coord = { name = 'Alyria', x = 7, y = 2 } } }
      sbo.worldWasWild = false; sbo.worldOnRoom(); runTimers()""")
    eq(o.ev("sbo.mapMode"), "world", "into the wilds: World")
    css = o.ev("WIDGETS.ovenWorldMap.css") or ""
    assert "border-image" in css and "oven_world_" in css, (css, o.ev("sbo.worldDrawErr"))
    o.lua("""gmcp.room.info = { num = '5001', wilds = 'false', coord = { name = 'Alyria', x = 2, y = 1 } }; sbo.worldOnRoom(); runTimers()""")
    eq(o.ev("sbo.mapMode"), "local", "back in town: Local")
    # the button switches by hand
    o.lua("sbo.mapSetMode('world')")
    eq((o.ev("sbo.mapMode"), o.ev("WIDGETS.ovenWorldMap.shown")), ("world", True), "switched")
    # a place you've been into that the bitmap doesn't show (5001 at 2,1 - plain green) gets a marker; one on its
    # own pixel of the map (the blue 7,2) doesn't; nor does the spot a way in starts from
    o.lua("""sbo.worldNote({ num = '6001', wilds = 'false', coord = { name = 'Alyria', x = 7, y = 2 } })
      sbo.dbx("INSERT OR REPLACE INTO entrances (wild, room, cmd, map, x, y, t) VALUES (1, 5001, 'n', 'Alyria', 4, 4, 0)")
      sbo.worldTownList = nil; getRoomAreaName = function(a) return a == 7 and 'The Iceberg' or 'Rune' end
      PAINTS = {}; local paint = sbo.worldPaint
      sbo.worldPaint = function(rows, w, x, y, sz, col) if col == string.char(200, 140, 255) then PAINTS[#PAINTS+1] = x .. ',' .. y end return paint(rows, w, x, y, sz, col) end
      sbo.worldDrawNow()""")
    eq(list(o.ev("PAINTS").values()), ["2,1"], "only the place the map doesn't show")
    # The current leg is drawn in green alongside the existing route. It vanishes when the trip stops.
    o.lua("""
      local paint = sbo.worldPaint
      sbo.worldPaint = function(rows, w, x, y, sz, col)
        if col == string.char(145, 255, 100) then LEG = x .. ',' .. y end
        if col == string.char(30, 230, 255) then ROUTE = x .. ',' .. y end
        return paint(rows, w, x, y, sz, col)
      end
      local worldPos, worldRoute = sbo.worldPos, sbo.worldRoute
      sbo.worldPos = function(id)
        if id == 6001 then return {map = 'Alyria', x = 7, y = 2} end
        if id == 6002 then return {map = 'Alyria', x = 8, y = 3} end
        return worldPos(id)
      end
      sbo.worldRoute = function() return {{walk = {6002}}} end
      local here, view = sbo.worldHere, sbo.worldV
      sbo.worldHere = {map = "Alyria", x = 2, y = 1}
      sbo.worldV = {map = "Alyria", zoomI = view.zoomI, follow = true}
      sbo.trip = {routeTo = 6001}; sbo.worldDrawNow()
      assert(LEG == '7,2' and ROUTE == '8,3')
      sbo.trip.routeTo = 6002; sbo.worldDrawNow()
      assert(LEG == '8,3')
      sbo.trip, LEG = nil, nil; sbo.worldDrawNow()
      assert(not LEG)
      sbo.worldPos, sbo.worldRoute = worldPos, worldRoute
      sbo.worldHere, sbo.worldV = here, view
    """)
    o.lua("""
      local worldPos = sbo.worldPos
      sbo.worldPos = function(room)
        if tonumber(room) == 6001 then return {map = 'Alyria', x = 7, y = 2} end
        if tonumber(room) == 6002 then return {map = 'Alyria', x = 999, y = 999} end
        return worldPos(room)
      end
      local paint = sbo.worldPaint
      SIGNS = {}
      sbo.worldPaint = function(rows, w, x, y, sz, col)
        if col == string.char(255, 90, 170) then SIGNS[#SIGNS + 1] = x end
        return paint(rows, w, x, y, sz, col)
      end
      sbo.worldDrawNow()
      sbo.signSave(6001, "a signpost", {rune = "east"})
      sbo.signSave(6002, "a signpost", {rune = "east"})
      sbo.worldDrawNow()
      assert(#SIGNS == 1 and SIGNS[1] == 7)
      SIGNS = {}
      local previous = sbo.worldSignPositions
      sbo.worldDrawNow()
      assert(sbo.worldSignPositions == previous and #SIGNS == 1 and SIGNS[1] == 7)
      sbo.worldPaint, sbo.worldPos = paint, worldPos
    """)
    # zoom and drag
    o.lua("sbo.worldZoom(1)")
    eq(o.ev("sbo.worldV.zoomI"), 6, "zoomed in")
    o.lua("""MX, MY = 100, 100; getMousePosition = function() return MX, MY end
      sbo.worldPress({ button = 'LeftButton', x = 10, y = 10 }); MX = 140; sbo.worldMove(); sbo.worldRelease()""")
    eq(o.ev("sbo.worldV.follow"), False, "dragging stops following")
    o.lua("sbo.worldFollow()")
    eq(o.ev("sbo.worldV.follow"), True, "◎ follows again")
    # a search: zoomed and moved to fit its matches
    o.lua("""sbo.mapSearchRooms = function() return { 1000 + 1 * 10 + 1, 1000 + 4 * 10 + 8 } end
      sbo.worldLabel.get_width = function() return 120 end; sbo.worldLabel.get_height = function() return 80 end
      sbo.worldSearch('x')""")
    eq((o.ev("sbo.worldV.cx"), o.ev("sbo.worldV.cy"), o.ev("sbo.worldV.follow")), (5, 3, False), "centred on the matches")
    eq(o.ev("sbo.WORLD_ZOOMS[sbo.worldV.zoomI]"), 4, "as close as fits")
    # a walk that goes under: the underworld's part drawn on Alyria, in blue (the underworld learned from a room there)
    o.lua("""sbo.worldFound = nil; sbo.worldNote({ num = tostring(90000 + 2300 + 5), wilds = 'true', coord = { name = 'Underworld', x = 5, y = 1 } })
      sbo.worldNote({ num = '1027', wilds = 'true', coord = { name = 'Alyria', x = 7, y = 2 } })
      sbo.goAsk = nil; sbo.walk = { path = { 1000 + 2 * 10 + 6, 90000 + 1 * 2300 + 5 }, step = 1 }
      sbo.worldV = { zoomI = 4, follow = false, cx = 5, cy = 2, map = 'Alyria' }
      sbo.worldLabel.get_width = function() return 40 end; sbo.worldLabel.get_height = function() return 24 end
      local here = sbo.worldHere; sbo.worldHere = nil   -- (your marker would cover these few pixels)
      sbo.worldDrawNow(); sbo.worldHere = here""")
    eq(o.ev("sbo.cfg.world.offsets.Underworld"), 90000, "the underworld's numbering, from a room there")
    assert o.ev("sbo.worldStacked('Alyria', 'Underworld')") and not o.ev("sbo.worldStacked('Alyria', 'Faerie Plane')")
    blue = o.ev("""function() local f = io.open(sbo.worldLastFile, 'rb') local d = f:read('*a') f:close()
      return d:find(string.char(255, 150, 60), 55, true) ~= nil, d:find(string.char(30, 230, 255), 55, true) ~= nil end""")()
    assert blue == (True, True), f"the overland part yellow, the underworld part blue: {blue}"
    o.lua("sbo.worldLayer()")
    eq(o.ev("sbo.worldV.map"), "Underworld", "⇅: the layer below, same place")
    o.lua("sbo.worldLayer()")
    eq(o.ev("sbo.worldV.map"), "Alyria", "and back up")
    muted = o.ev("""function() local img = sbo.worldImage('Alyria') local r = sbo.worldCut(img, 7, 2, 1, 4, 4, true)
      local b, g, rr = r[3]:byte(7, 9) return rr + g + b end""")()
    assert muted < 200 * 0.6, f"the blue pixel, muted: {muted}"


    # the wheel zooms toward the mouse: the room under it stays under it
    o.lua("""sbo.worldFound = nil; sbo.walk = nil; sbo.worldLabel.get_width = function() return 200 end; sbo.worldLabel.get_height = function() return 120 end
      sbo.worldV = { zoomI = 3, follow = false, cx = 5, cy = 3, map = 'Alyria' }; sbo.worldDrawNow()
      function UNDER(ex, ey) local vw = sbo.worldView local z = vw.zoom local rp = z >= 1 and 1 / z or math.floor(1 / z + 0.5)
        return math.floor(vw.x0 + ex * rp) .. ',' .. math.floor(vw.y0 + ey * rp) end""")
    for d, ex, ey in [(120, 150, 30), (120, 150, 30), (-120, 150, 30), (120, 20, 100), (-120, 20, 100)]:
        before = o.ev("UNDER(%d, %d)" % (ex, ey))
        o.lua("sbo.worldWheel({ angleDeltaY = %d, x = %d, y = %d }); sbo.worldDrawNow()" % (d, ex, ey))
        eq(o.ev("UNDER(%d, %d)" % (ex, ey)), before, "zoom %+d at %d,%d keeps the room under the mouse" % (d, ex, ey))
    eq(o.ev("sbo.worldV.follow"), False, "and stops following (◎ to follow again)")

@test
def map_search_switches_floors_and_keeps_character_floor_separate():
    o = Oven()
    o.lua("""
      local levels = {[101] = 0, [102] = 2, [103] = -1, [104] = 3, [105] = 1}
      local names = {[101] = "Lobby", [102] = "Upper Study", [103] = "Lower Study",
        [104] = "Distant Study", [105] = "Landing"}
      roomExists = function(id) return levels[id] ~= nil end
      getRoomCoordinates = function(id) return 0, 0, levels[id] end
      getRoomArea = function(id) return id == 104 and 2 or 1 end
      getRoomAreaName = function(id) return id == 1 and "Tower" or "Other Tower" end
      getRoomName = function(id) return names[id] end
      sbo.runTargets = function(q)
        if q == "study" then return {{id = 104}, {id = 103}, {id = 102}} end
        return {}
      end
      searchRoom = function(q)
        if q == "upper" then return {[102] = names[102]} end
        if q == "study" then return {[102] = names[102], [103] = names[103], [104] = names[104]} end
        return {}
      end
      sbo.mapRoom, sbo.mapMode = 101, "local"
      sbo.mapFloorLabel = {echo = function(_, s) FLOORS = s end, hide = function() end, show = function() end}
      sbo.mapSearchStatus = {echo = function(_, s) SEARCH = s end}
      sbo.viewOut = function(rows) RESULTS = rows end
      centerview = function(id, move) SHOWN, MOVE = id, move; return true end
      local function here(id)
        gmcp.room = {info = {num = tostring(id), name = names[id], wilds = "false", zone = "Tower"}}
        sbo.onRoom()
      end
      sbo.mapSearch("upper")
      assert(SHOWN == 102 and MOVE == false and sbo.mapRoom == 101)
      assert(FLOORS == "Viewing +2 · You 0 · 2 floors above you")
      assert(SEARCH:find("1 on floor", 1, true))
      here(101)
      assert(SHOWN == 102)
      sbo.mapSearchShow(104)
      sbo.mapSearch("study")
      assert(RESULTS[2][1][2] == "Lower Study" and RESULTS[4][1][2] == "Upper Study"
        and RESULTS[6][1][2] == "Distant Study")
      local actions, labels = {}, {}
      for _, row in ipairs(RESULTS) do
        for _, seg in ipairs(row) do
          if seg.action then actions[seg[2]] = seg.action end
          labels[seg[2]] = true
        end
      end
      assert(labels["  Floor -1 · 1 floor below you"] and labels["  Floor +3"])
      actions["Lower Study"]()
      assert(SHOWN == 103 and FLOORS == "Viewing -1 · You 0 · 1 floor below you")
      assert(sbo.mapSearchCount.here == 1 and sbo.mapSearchCount.all == 3)
      sbo.centerOn(sbo.mapRoom)
      assert(SHOWN == 101 and FLOORS == "Viewing 0 · You 0")
      actions["Distant Study"]()
      assert(SHOWN == 104 and FLOORS == "Viewing +3 · You 0")
      here(105)
      assert(SHOWN == 105 and FLOORS == "Viewing +1 · You +1")
      sbo.mapSearch("103")
      assert(SHOWN == 103 and sbo.mapSearchCount.all == 1)
    """)


@test
def map_search_refreshes_stale_inspector_results():
    o = Oven()
    o.lua(r"""
      roomExists = function(id) return id == 40369 or id == 40370 end
      getRoomArea = function() return 83 end
      getRoomAreaName = function() return "Mount Vesuvius" end
      getRoomCoordinates = function(id) return 0, 0, id == 40369 and -7 or -6 end
      getRoomName = function(id) return id == 40369 and "A Gang of Thieves" or "A Path" end
      sbo.runTargets = function() return {} end
      searchRoom = function() return KNOWN and {[40369] = "A Gang of Thieves"} or {} end
      centerview = function(id, move)
        SHOWN = id
        return true
      end
      sbo.cfg.window = true
      sbo.mapMode, sbo.mapRoom = "local", 40370
      function result(entry) return table.concat(sbo.segsToDecho(entry.lines), "\n") end
      sbo.mapSearch("gang of thieves")
      SEARCH = sbo.viewHist[sbo.viewPos]
      assert(result(SEARCH):find("No matching rooms.", 1, true))
      KNOWN = true
      sbo.mapSearchLight()
      assert(sbo.viewHist[sbo.viewPos] == SEARCH and SHOWN == 40369)
      assert(result(SEARCH):find("A Gang of Thieves", 1, true))
      assert(result(SEARCH):find("Floor -7", 1, true))
      assert(not result(SEARCH):find("No matching rooms.", 1, true))
      assert(sbo.mapSearchCount.here == 1 and sbo.mapSearchCount.all == 1)
      sbo.mapSearch("40369")
      assert(result(sbo.viewHist[sbo.viewPos]):find("A Gang of Thieves", 1, true))
    """)


@test
def route_plan_text():
    o = Oven()
    o.lua("""sbo.mapRoom = 1
      -- 1-3 Sigil (area 1); 10 the north-gate signpost and 20 Vospire's east gate (area 2, the wilds); 30 Main Street (area 3)
      AREA = { [1] = 1, [2] = 1, [3] = 1, [10] = 2, [20] = 2, [30] = 3, [5] = 1 }
      NAMES = { [1] = 'Library', [10] = 'North Road', [20] = 'East Road', [30] = 'Main Street' }
      roomExists = function(id) return AREA[tonumber(id)] ~= nil end
      getRoomArea = function(id) return AREA[tonumber(id)] end
      getRoomAreaName = function(a) return ({ 'Sigil', 'Alyria', 'Vospire' })[a] end
      getRoomName = function(id) return NAMES[tonumber(id)] or ('room ' .. id) end
      local X = { [1] = { n = 2 }, [2] = { n = 3 }, [3] = { n = 10 }, [10] = {}, [20] = { w = 30 }, [30] = {} }
      local prev = 1
      for i = 1, 59 do local r = 2000 + i; AREA[r] = i < 20 and 1 or 2; X[prev] = X[prev] or {}; X[prev][i == 30 and 'enter mirror' or 'w'] = r; X[r] = {}; prev = r end
      X[prev].w = 30
      MAPSTUB(X)
      sbo.signposts = function() return { { room = 10, dests = { vospire = 'north' } } } end
      sbo.signAt = function(r) if r == 10 then return { sign = "a weatherbeaten signpost outside Sigil's north gate" } end
        if r == 20 then return { sign = "a weatherbeaten signpost outside Vospire's east gate" } end end
      sbo.cfg.runs = { names = { vospire = {} }, ends = { vospire = 20 }, endsFixed = 1 }""")
    lines = o.ev("(sbo.planLines(sbo.planTrip(1, { 30 }, {})))")
    eq(list(lines.values()), ["walk: Library → signpost outside Sigil's north gate (3 steps)",
        "run vospire: signpost outside Sigil's north gate → signpost outside Vospire's east gate",
        "walk: signpost outside Vospire's east gate → Main Street (about 1 step)"], "a run, with its signposts, a line each")
    # printed as numbered lines
    o.lua("LOGS = {}; sbo.log = function(m) LOGS[#LOGS+1] = m end; sbo.sayPlan('walk:', (sbo.planLines(sbo.planTrip(1, { 30 }, {}))), 'about 29')")
    logs = list(o.ev("LOGS").values())
    assert len(logs) == 5 and "1." in logs[1] and "3." in logs[3], logs
    # no run: on foot, the places and the mirror on the way
    o.lua("sbo.cfg.runs.ends = {}; sbo.signposts = function() return {} end")
    lines = o.ev("(sbo.planLines(sbo.planTrip(1, { 30 }, {})))")
    eq(list(lines.values()), ["walk: Library → Main Street (about 60 steps)", "through Sigil → Alyria → enter mirror → Vospire"], "on foot")


@test
def travel_by_ganuk():
    o = Oven()
    # a small map, searched like Mudlet does (Dijkstra): exits cost 1, special exits their weight
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end
      LOGS = {}; sbo.log = function(m) LOGS[#LOGS+1] = m end
      AREA, EX, SPECIAL, WEIGHT = {}, {}, {}, {}
      local NAMES = { 'Towne of Rune', 'Sigil', 'Alyria', 'Lowangen', 'The Towne of New Rigel', 'Megaleios Clan Hall', 'Mandrake Woods' }
      getRoomAreaName = function(a) return NAMES[a] end
      getAreaTable = function() local t = {} for i, n in ipairs(NAMES) do t[n] = i end return t end
      roomExists = function(id) return AREA[tonumber(id)] ~= nil end
      getRoomArea = function(id) return AREA[tonumber(id)] end
      getRoomName = function(id) return 'room ' .. id end
      function CHAIN(area, rooms, dir) for i, r in ipairs(rooms) do AREA[r] = area; EX[r] = EX[r] or {}
        if rooms[i + 1] then EX[r][#EX[r] + 1] = { dir, rooms[i + 1] } end end end
      addSpecialExit = function(a, b, cmd) if not AREA[a] or not AREA[b] then error('no room') end SPECIAL[a] = SPECIAL[a] or {}; SPECIAL[a][cmd] = b end
      removeSpecialExit = function(a, cmd) if SPECIAL[a] then SPECIAL[a][cmd] = nil end; WEIGHT[a .. cmd] = nil end
      setExitWeight = function(a, cmd, w) WEIGHT[a .. cmd] = w end
      CALLS = 0
      getPath = function(a, b)
        CALLS = CALLS + 1
        a, b = tonumber(a), tonumber(b)
        local dist, prev, done = { [a] = 0 }, {}, {}
        while true do
          local u, du
          for r, d in pairs(dist) do if not done[r] and (not du or d < du) then u, du = r, d end end
          if not u then return false end
          if u == b then break end
          done[u] = true
          local function relax(dir, v, w) if not dist[v] or du + w < dist[v] then dist[v] = du + w; prev[v] = { u, dir } end end
          for _, e in ipairs(EX[u] or {}) do relax(e[1], e[2], 1) end
          for cmd, v in pairs(SPECIAL[u] or {}) do relax(cmd, v, WEIGHT[u .. cmd] or 1) end
        end
        local dirs, path, r = {}, {}, b
        while r ~= a do table.insert(dirs, 1, prev[r][2]); table.insert(path, 1, tostring(r)); r = prev[r][1] end
        speedWalkDir, speedWalkPath = dirs, path
        return true
      end
      getRooms = function() local t = {} for id in pairs(AREA) do t[id] = 'room ' .. id end return t end
      getRoomExits = function(id) local t = {} for _, e in ipairs(EX[tonumber(id)] or {}) do t[e[1]] = e[2] end return t end
      getSpecialExitsSwap = function(id) return SPECIAL[tonumber(id)] or {} end
      local RG = sbo.roomGraph; sbo.roomGraph = function() sbo.roomGraphCache = nil; return RG() end
      sbo.signposts = function() return {} end
      sbo.cfg.runs = { names = {}, ends = {}, endsFixed = 1 }
      gmcp.char = gmcp.char or {}; gmcp.char.worth = { gold = 2000, bank = 579098 }
      sbo.walkStep = function() WALK = sbo.walk end
      centerview = function() end; updateMap = function() end; REALWALK = sbo.mapWalkTo
      local tt = tempTimer; tempTimer = function(d, f, r) if d >= 5 then return 0 end return tt(d, f, r) end   -- (no stall checks)
      -- Rune: you (1) and Ganuk (10636); Sigil: its exit (500) and the target (600) - no road between
      CHAIN(1, { 1, 2, 3, 4, 5, 10636 }, 'e'); CHAIN(1, { 10637 }, 'x')
      CHAIN(2, { 500, 501, 502, 600 }, 'n')
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (10636, %s, 0)", "Ganuk's Express Travels")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last) VALUES (10636, 4, 'A token for Sigil passage', 25, 'No limit', 3625, 0)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last) VALUES (10636, 12, 'A token for passage to Irda Isle', 25, 'No limit', 50000, 0)")
      sbo.dbx("INSERT INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('Sigil', 'exit', 500, 0, '', 0)")
      sbo.mapRoom = 1""")
    eq((o.ev("#sbo.travelLinks()"), o.ev("sbo.travelLinks()[1].dest")), (2, "Sigil"), "read from the shop list")
    o.lua("""function ARRIVE(r) sbo.mapRoom = r; gmcp.room = { info = { num = tostring(r), wilds = 'false' } }
        local w = sbo.walk; sbo.walk = nil; if w and w.thenDo then w.thenDo() end; runTimers() end""")
    o.lua("sbo.goTo(600)")
    text = plain("\n".join(o.ev("LOGS").values()))
    assert "walk: room 1 → room 10636 (5 steps)" in text and "Iron Worm: room 10636 → Sigil (3,625 gold)" in text and "→ room 600 (about 3 steps)" in text, text
    assert "costs 3,625 gold in all" in text and "1,625 from the bank" in text and "y to go" in text, text
    eq((o.ev("#SENT"), o.ev("next(SPECIAL[10636] or {})")), (0, None), "nothing sent; the map left as it was")
    eq(o.ev("sbo.goAnswer('n')"), True, "n")
    eq(o.ev("#SENT"), 0, "n: nothing")
    # y: walk to Ganuk, buy, down, give, land, walk on
    o.lua("sbo.goTo(600); sbo.goAnswer('y'); runTimers()")
    eq((o.ev("WALK.path[#WALK.path]"), o.ev("#WALK.dirs")), (10636, 5), "walking to Ganuk")
    o.lua("ARRIVE(10636)")
    eq(o.ev("SENT[#SENT]"), "shop buy 4", "the token")
    o.feed("Ganuk Jr. takes your payment and hands you a token for Sigil passage.")
    o.lua("runTimers()")
    eq(o.ev("SENT[#SENT]"), "down", "down to Ganuk")
    o.lua("sbo.mapRoom = 10637; sbo.travelOnRoom(10637); runTimers()")
    eq(o.ev("SENT[#SENT]"), "give token ganuk", "the token handed over")
    o.lua("runTimers(); WALK = nil; CHAIN(2, { 499, 500 }, 'n'); sbo.mapRoom = 499; sbo.travelOnRoom(499); runTimers()")
    eq((o.ev("WALK.path[#WALK.path]"), o.ev("sbo.travel")), (600, None), "landed: on to the room asked for")
    o.lua("ARRIVE(600)")
    eq(o.ev("sbo.trip"), None, "arrived")
    # two runs in a row (no ride): the trip runs both
    o.lua("""CHAIN(3, { 3000, 3001 }, 'e'); CHAIN(3, { 3100, 3101 }, 'e'); CHAIN(2, { 3200, 3201 }, 'e')
      for i = 1, 200 do EX[3001][#EX[3001] + 1] = nil end
      local long = {} for i = 1, 150 do long[i] = 4000 + i end; long[1] = 3001; long[151] = 3100; CHAIN(3, long, 's')
      local long2 = {} for i = 1, 150 do long2[i] = 5000 + i end; long2[1] = 3101; long2[151] = 3200; CHAIN(3, long2, 's')
      AREA[3200], AREA[3201] = 2, 2
      sbo.signposts = function() return { { room = 3001, dests = { mid = 'south' } }, { room = 3101, dests = { far = 'south' } } } end
      sbo.cfg.runs = { names = { mid = {}, far = {} }, ends = { mid = 3100, far = 3200 }, endsFixed = 1 }
      sbo.signLabel = function(r) return 'signpost ' .. r end
      sbo.cfg.clanHall = nil; sbo.dbx("DELETE FROM shop_items")
      sbo.mapRoom = 3000; LOGS = {}; SENT = {}""")
    o.lua("sbo.goTo(3201)")
    text = "\n".join(o.ev("LOGS").values())
    assert "run mid" in text and "run far" in text and "y to go" in text, text
    o.lua("sbo.goAnswer('y'); runTimers(); ARRIVE(3001)")
    eq(o.ev("SENT[#SENT]"), "run mid", "the first run")
    o.lua("sbo.running.started = true; sbo.mapRoom = 3100; sbo.runStopped(true); runTimers(); ARRIVE(3101)")
    eq(o.ev("SENT[#SENT]"), "run far", "then the second")
    o.lua("sbo.running.started = true; sbo.mapRoom = 3200; sbo.runStopped(true); runTimers()")
    eq(o.ev("WALK.path[#WALK.path]"), 3201, "and the last step")
    o.lua("ARRIVE(3201)")
    eq(o.ev("sbo.trip"), None, "there")
    # a long walk through the wilds: the wild rooms made dearer and looked again - a run wins where there is one;
    # none: the plan says so (rooms 1,000,000 and up are the wilds)
    o.lua("""getRoomWeight = function(r) return RW and RW[r] or 1 end; setRoomWeight = function(r, w) RW = RW or {}; RW[r] = w end
      local function wild(a, b, n) local c = { a } for i = 1, n do c[#c + 1] = 1100000 + a * 1000 + i end c[#c + 1] = b; CHAIN(3, c, 'n') end
      CHAIN(7, { 7000 }, 'x'); CHAIN(5, { 7100 }, 'x'); AREA[7000], AREA[7100] = 7, 5
      wild(7000, 7100, 90); AREA[7000], AREA[7100] = 7, 5
      sbo.signposts = function() return {} end; sbo.cfg.runs = { names = {}, ends = {}, endsFixed = 1 }
      sbo.mapRoom = 7000; LOGS = {}; SENT = {}""")
    o.lua("sbo.goTo(7100)")
    text = "\n".join(o.ev("LOGS").values())
    assert "91 steps" in text and "y to go" in text, text
    # with a signpost run beside that walk: the search takes the run
    o.lua("""CHAIN(3, { 7000, 7050 }, 'e'); CHAIN(3, { 7060, 7100 }, 'e'); AREA[7050], AREA[7060] = 3, 3
      EX[7000] = { { 'e', 7050 }, { 'n', 8100001 } }; AREA[7000], AREA[7100] = 7, 5
      sbo.signposts = function() return { { room = 7050, dests = { townb = 'north' } } } end
      sbo.cfg.runs = { names = { townb = {} }, ends = { townb = 7060 }, endsFixed = 1 }
      LOGS = {}""")
    o.lua("sbo.goTo(7100)")
    text = "\n".join(o.ev("LOGS").values())
    assert "run townb" in text and "rooms of wilds" not in text, text
    # chained: the Worm to Lowangen, Gerry's balloon on to New Rigel (it takes off once bought)
    o.lua("""CHAIN(4, { 700, 701, 702, 703, 16091 }, 'w'); CHAIN(5, { 62439, 62001, 62100 }, 's')
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last) VALUES (10636, 1, 'A token for Lowangen passage', 25, 'No limit', 3625, 0)")
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (16091, %s, 0)", "Gerry's Hot Air Balloon Travels")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last) VALUES (16091, 1, 'A ticket to New Rigel', 1, 'No limit', 2500, 0)")
      sbo.dbx("INSERT INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('Lowangen', 'exit', 700, 0, '', 0)")
      sbo.dbx("INSERT INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('The Towne of New Rigel', 'exit', 62000, 0, '', 0)")
      sbo.mapRoom = 1; LOGS = {}; CALLS = 0""")
    o.lua("sbo.goTo(62100)")
    text = plain("\n".join(o.ev("LOGS").values()))
    assert "→ Lowangen (3,625 gold)" in text and "→ room 16091 (4 steps)" in text and "balloon: " in text and "→ New Rigel (2,500 gold)" in text, text
    assert "costs 6,125 gold in all" in text, text
    # clan gohall: to the hall, out of it into the wilds, the run to Rune - and in the hall, recall list first
    o.lua("""local costs = sbo.gridCosts
      sbo.gridCosts = function(...)
        local G = costs(...)
        G.img = G.img or {}
        return G
      end""")
    o.lua("""CHAIN(6, { 384334 }, 'x'); CHAIN(3, { 1900988 }, 'x'); CHAIN(3, { 1500000 }, 'x'); CHAIN(1, { 10490, 10491, 10495 }, 'e')
      CHAIN(3, { 1558194 }, 'x'); EX[384334] = { { 'n', 1558194 } }
      sbo.cfg.clanHall = 384334
      POS = { [384334] = { map = 'Alyria', x = 560, y = 264 }, [1558194] = { map = 'Alyria', x = 560, y = 263 }, [1900988] = { map = 'Alyria', x = 654, y = 365 }, [1500000] = { map = 'Alyria', x = 560, y = 150 } }
      sbo.worldPos = function(r) return POS[tonumber(r)] end
      sbo.signposts = function() return { { room = 1900988, dests = { rune = 'south' } }, { room = 1500000, dests = { civmar = 'north' } } } end
      sbo.cfg.runs = { names = { rune = {} }, ends = { rune = 10490 }, endsFixed = 1 }
      sbo.runForArea = function(id) return getRoomArea(id) == 1 and 'rune' or nil end
      sbo.signLabel = function(r) return r == 1900988 and 'signpost on the Shadow Road' or 'signpost near the hall' end
      sbo.mapGatesCache = nil; sbo.mapRoom = 600; LOGS = {}; SENT = {}
      gmcp.room = {info = {num = "600", wilds = "false"}}""")
    o.lua("sbo.goTo(10495)")
    text = plain("\n".join(o.ev("LOGS").values()))
    for want in ["→ your clan hall", "→ the wilds outside", "run rune: ", "→ room 10495 (about 2 steps)"]:
        assert want in text, (want, text)
    o.lua("sbo.goAnswer('y'); runTimers()")
    eq(o.ev("SENT[#SENT]"), "clan gohall", "first the hall")
    o.lua("""sbo.cfg.recallReadyAt = nil
      gmcp.room = { info = { num = '384334', wilds = 'false', exits = { n = '1558194' }, coord = { name = 'Alyria', x = 560, y = 264 } } }
      sbo.mapRoomId = function() return 384334 end; sbo.onRoom(); runTimers()""")
    eq(o.ev("SENT[#SENT]"), "n", "in the hall, as planned: straight out (no recall list - the approved plan goes on)")
    o.lua("sbo.cfg.recallReadyAt = os.time() + 10^9; sbo.dirWalk = nil; sbo.trip = nil")
    # in the wilds, nowhere on the map joined to anything: first straight to the nearest signpost, the trip on
    # from there (its run)
    o.lua("""sbo.mapWalkTo = REALWALK; sbo.trip = nil; sbo.travel = nil; sbo.cfg.clanHall = nil
      CHAIN(3, { 1250000 }, 'x'); POS[1250000] = { map = 'Alyria', x = 650, y = 360 }
      sbo.signposts = function() return { { room = 1900988, dests = { rune = 'south' } } } end
      sbo.cfg.runs = { names = { rune = {} }, ends = { rune = 10490 }, endsFixed = 1 }
      gmcp.room = { info = { num = '1250000', wilds = 'true', coord = { name = 'Alyria', x = 650, y = 360 } } }
      sbo.mapRoom = 1250000; LOGS = {}; SENT = {}""")
    o.lua("sbo.goTo(10495)")
    text = plain("\n".join(o.ev("LOGS").values()))
    assert "walk the wilds: Alyria [650, 360] → signpost on the Shadow Road (5 rooms southeast" in text and "run rune" in text and "y to go" in text, text
    o.lua("sbo.goAnswer('y'); runTimers()")
    assert o.ev("SENT[#SENT]") in ("se", "s"), o.ev("SENT[#SENT]")   # (5 rooms either way)
    o.lua("""gmcp.room = { info = { num = '1900988', wilds = 'true', coord = { name = 'Alyria', x = 654, y = 365 } } }
      local w = sbo.dirWalk; sbo.dirWalk = nil; sbo.mapRoom = 1900988; if w and w.done then w.done() end; runTimers(); runTimers()""")
    eq(o.ev("SENT[#SENT]"), "run rune", "there: the run")
    o.lua("sbo.running = nil; sbo.trip = nil; sbo.travel = nil")
    # wilds to wilds (one area, the size of the world): no way on foot between the two shores - the Worm
    o.lua("""sbo.mapWalkTo = REALWALK; sbo.trip = nil; sbo.cfg.clanHall = nil
      sbo.signposts = function() return {} end; sbo.cfg.runs = { names = {}, ends = {}, endsFixed = 1 }
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last) VALUES (10636, 4, 'A token for Sigil passage', 25, 'No limit', 3625, 0)")
      CHAIN(3, { 1200001, 1200002 }, 'e'); EX[1200002][#EX[1200002] + 1] = { 'w', 1 }
      CHAIN(3, { 1300001 }, 'x'); EX[600][#EX[600] + 1] = { 'n', 1300001 }
      gmcp.room = { info = { num = '1200001', wilds = 'true', coord = { name = 'Alyria', x = 1, y = 1 } } }
      sbo.mapRoom = 1200001; LOGS = {}; SENT = {}""")
    o.lua("sbo.goTo(1300001)")
    text = "\n".join(o.ev("LOGS").values())
    text = plain(text)
    assert "Iron Worm: room 10636 → Sigil" in text and "y to go" in text and "no route" not in text, text
    # an island in town (the Iceberg: no way off on the map, nor a ride): recall where you stand, to the nearest
    # signpost, the run from there
    o.lua("""sbo.mapWalkTo = REALWALK; sbo.trip = nil; sbo.travel = nil
      CHAIN(2, { 917741, 917742 }, 'n'); POS[917741] = { map = 'Alyria', x = 655, y = 366 }
      sbo.signposts = function() return { { room = 1900988, dests = { rune = 'south' } } } end
      sbo.cfg.runs = { names = { rune = {} }, ends = { rune = 10490 }, endsFixed = 1 }
      gmcp.room = { info = { num = '917741', wilds = 'false', exits = { n = '917742' }, coord = { name = 'Alyria', x = 655, y = 366 } } }
      sbo.mapRoom = 917741; LOGS = {}; SENT = {}""")
    o.lua("""sbo.cfg.clanHall = nil; sbo.cfg.recallReadyAt = nil; sbo.cfg.recallPoints = { ['Sanctuary of the Road'] = 1900988 }
      sbo.recallReading = { room = 917741, at = os.time(), name = 'Sanctuary of the Road' }; sbo.goTo(10495)""")
    text = plain("\n".join(o.ev("LOGS").values()))
    assert "→ Sanctuary of the Road (recall list" in text and "run rune" in text and "y to go" in text, text
    o.lua("sbo.goAnswer('y'); runTimers()")
    eq(o.ev("SENT[#SENT]"), "cast 'word of recall'", "recalled where you stand")
    o.lua("sbo.cfg.recallReadyAt = os.time() + 10^9; sbo.recallPending = nil")
@test
def quest_shop_in_town_first():
    o = Oven()
    o.lua("""sbo.mapRoom = 1
      AREA = { [1] = 5, [28017] = 5, [10682] = 9, [22434] = 7 }
      roomExists = function(id) return AREA[tonumber(id)] ~= nil end
      getRoomArea = function(id) return AREA[tonumber(id)] end
      getPath = function(a, b) speedWalkDir = {}; for i = 1, (AREA[tonumber(b)] == 5 and 4 or 40) do speedWalkDir[i] = 'n' end return true end
      sbo.dbx("INSERT INTO shops (room, name) VALUES (10682, 'local butcher shop')")
      sbo.dbx("INSERT INTO shops (room, name) VALUES (28017, 'local butcher shop')")
      sbo.dbx("INSERT INTO shops (room, name) VALUES (22434, 'the Wandering Sidhe Bar')")
      sbo.dbx("INSERT INTO shop_items (room, item, cost) VALUES (10682, 'A T-bone steak', 125)")
      sbo.dbx("INSERT INTO shop_items (room, item, cost) VALUES (22434, 'A T-bone steak', 250)")""")
    room, why = o.ev("function() return sbo.questTarget({ n = 1, text = \"Locate and deliver a T-bone steak to Taron, Lord Vendredi's assistant\" }, nil) end")()
    eq(room, 28017, "the butcher's in town: same name as one that sells it")
    assert "likely sells" in why, why
    # a delivery: the HUD shows where to get it and where to take it
    o.lua("""sbo.quests['2452'] = { name = 'I Am On Your Side!', master = 'Lord Vendredi', masterRoom = 28450, total = 1, done = 0,
        phases = { { n = 1, text = "Locate and deliver a T-bone steak to Taron, Lord Vendredi's assistant" } } }
      AREA[28450] = 5; getRoomName = function(id) return 'room ' .. id end
      SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      WALKS = {}; sbo.goTo = function(id) WALKS[#WALKS+1] = id end""")
    import re as _re
    h, w, a = o.ev("function() return sbo.questCardHtml('2452', sbo.quests['2452']) end")()
    plain = [_re.sub("<[^>]+>", "", x).replace("&nbsp;", " ") for x in h.values()]
    get = [k for k, v in a.items() if v.get and not v.markOnly][0]; dl = [k for k, v in a.items() if v.deliver and not v.markOnly][0]
    assert "room 28017" in plain[get - 1] and "get it" in plain[get - 1], plain
    assert "Taron" in plain[dl - 1] and "deliver" in plain[dl - 1], plain
    o.lua("sbo.questGoStep('2452', 1, 'deliver')")
    eq(list(o.ev("WALKS").values()), [28450], "Taron: with Lord Vendredi, where the quest was taken")
    # the step itself: the shop, until the steak's in your inventory - then Taron
    o.lua("WALKS = {}; sbo.questGoStep('2452', 1)")
    o.lua("sbo.cfg.carried = nil; sbo.drawQuestTracker = function() end")
    o.feed("Strecht, the butcher takes your payment and hands you a T-bone steak.")
    o.lua("sbo.questGoStep('2452', 1)")
    eq(list(o.ev("WALKS").values()), [28017, 28450], "shop first, Taron once you've bought it")
    import re as _re2
    h, w, a = o.ev("function() return sbo.questCardHtml('2452', sbo.quests['2452']) end")()
    assert not any("&amp;" in x for x in h.values()), list(h.values())
    # Keep the explicit pickup link for another copy. The default quest Go should still report the unseen recipient.
    o.lua("""sbo.quests['2680'] = { name = 'Outbreak', total = 1, done = 0,
        phases = { { n = 5, text = "Locate and deliver a T-bone steak to an ogre cook" } } }
      sbo.cfg.questPins = { ['2680'] = true }; SAYS = {}""")
    h, w, a = o.ev("function() return sbo.questCardHtml('2680', sbo.quests['2680']) end")()
    plain = [_re.sub("<[^>]+>", "", x).replace("&nbsp;", " ") for x in h.values()]
    assert any(v.get for v in a.values()) and any("get another" in x for x in plain), plain
    assert any("you have it" in x for x in plain) and any("an ogre cook · not seen yet" in x for x in plain), plain
    o.lua("WALKS = {}; sbo.questGo('2680')")
    eq(list(o.ev("WALKS").values()), [], "sbo quest go: not to a shop")
    assert "you have it" in o.ev("SAYS[#SAYS]"), o.ev("SAYS[#SAYS]")
    # delivered (the game marks the step done): it's gone from what you carry - the shop is back
    o.lua("""gmcp.char = { quests = { q2680 = { quest_info = { vnum = 2680, name = "Outbreak", completed = false, abandoned = false },
        goals = { { phase_number = 5, phase_complete = true, goal_string = "*Phase 5: *Locate and deliver a T-bone steak to an ogre cook.\\r\\n" } } } } }
      sbo.onGmcpQuests()""")
    eq(o.ev("(function() for _, n in ipairs(sbo.cfg.carried.inv) do if n:find('T%-bone') then return n end end end)()"), None,
       "delivered: no longer carried")
    o.lua("sbo.quests['2452'].phases[1].done = false; WALKS = {}; sbo.questGoStep('2452', 1)")
    eq(list(o.ev("WALKS").values()), [28017], "another T-bone quest: the shop again")
    # no shop of that kind in town: the nearest that's listed
    o.lua("AREA[1] = 9")
    room, why = o.ev("function() return sbo.shopSelling('a T-bone steak') end")()
    eq(room, 10682, "in your area, and listed")


@test
def quest_panel_resizes_with_dividers():
    o = Oven()
    o.lua("""sbo.cfg.questPins = { ["11"] = true, ["12"] = true }
      sbo.quests["11"] = { name = "First quest" }
      sbo.quests["12"] = { name = "Second quest" }
      sbo.drawQuestTracker()
      assert(sbo.questCards[1].css:find("1px solid rgba", 1, true))
      assert(sbo.questCards[2].css:find("border-bottom: 0px", 1, true))
      local grip = WIDGETS.ovenQuestResize
      local w, h = sbo.questHud:get_width(), sbo.questHud:get_height()
      MOUSE = { 100, 100 }
      grip.click({button = "LeftButton"})
      MOUSE = { 180, 230 }
      grip.onMove()
      grip.onRelease()
      assert(sbo.questHud:get_width() == w + 80 and sbo.questHud:get_height() == h + 130)
      sbo.drawQuestTracker()
      assert(sbo.cfg.questHudDimensions[1] == w + 80 and sbo.questHud:get_height() == h + 130)
      sbo.cfg.questPins = {}
      sbo.drawQuestTracker()
      assert(not grip.shown)
    """)


@test
def quest_panel_scrolls():
    o = Oven()
    o.lua("""getMainWindowSize = function() return 1600, 400 end
      sbo.cfg.questPins = {}
      for i = 1, 12 do
        local id = tostring(100 + i)
        sbo.quests[id] = { name = 'Quest ' .. i, total = 2, done = 0, phases = { { n = 1, text = 'Do a thing' }, { n = 2, text = 'Do another' } } }
        sbo.cfg.questPins[id] = true
      end
      sbo.drawQuestTracker()""")
    shown = lambda: [i for i in range(1, 13) if o.ev(f"sbo.questCards[{i}].shown")]
    first = shown()
    assert 0 < len(first) < 12 and first[0] == 1, first
    assert o.ev("sbo.ScrollDown.shown") and not o.ev("sbo.ScrollUp ~= nil and sbo.ScrollUp.shown"), "only ▼ at the top of the list"
    assert "more" in o.ev("sbo.ScrollDown.html")
    # the wheel (or ▼) moves on a card
    o.lua("sbo.questWheel({ angleDeltaY = -120 })")
    eq(shown()[0], 2, "scrolled down one")
    assert o.ev("sbo.ScrollUp.shown") and "▲ 1 more" in o.ev("sbo.ScrollUp.html")
    o.lua("sbo.questWheel({ angleDeltaY = 120 })")
    eq(shown()[0], 1, "and back")
    # folding cards makes room: all fit, no bars
    o.lua("""getMainWindowSize = function() return 1600, 480 end
      sbo.cfg.questFolded = {} for id in pairs(sbo.cfg.questPins) do sbo.cfg.questFolded[id] = true end sbo.drawQuestTracker()""")
    eq(shown(), list(range(1, 13)), "folded, all twelve fit")
    assert not o.ev("sbo.ScrollDown.shown")
    # lines spaced by Qt's measure of one line (13px here), not the font-size estimate (16 × 1.35)
    o.lua("""local old = Geyser.Label.new
      Geyser.Label.new = function(self, c, p) local t = old(self, c, p)
        if c.name == 'ovenQuestProbe' then t.getSizeHint = function() return 30, 13 end end return t end
      sbo.questProbe = nil; sbo.cfg.questFolded = {}; sbo.drawQuestTracker()""")
    eq(o.ev("sbo.questLineH"), 13, "measured")
    y1, y2 = o.ev("WIDGETS.ovenQuestLine1_2.y"), o.ev("WIDGETS.ovenQuestLine1_3.y")
    eq(y2 - y1, 13, "lines one measured line apart")
    # a title bar to grab it by: an open hand, and a click on it does nothing
    assert o.ev("WIDGETS.ovenQuestTitle.shown") and "Quests" in (o.ev("WIDGETS.ovenQuestTitle.html") or ""), "the title bar"
    assert o.ev("WIDGETS.ovenQuestTitle.y") < o.ev("WIDGETS.ovenQuestCard1.y"), "above the quests"
    o.lua("sbo.questAct({ drag = true })")
    # raised above the panel's background, even with no scroll bars
    o.lua("""RAISED = {}; for _, k in ipairs({ 'questHud', 'questTitle' }) do local w = sbo[k]; w.raise = function() RAISED[#RAISED+1] = k end end
      sbo.ScrollUp, sbo.ScrollDown = nil, nil; sbo.raiseQuestHud()""")
    r = list(o.ev("RAISED").values())
    assert "questTitle" in r and r.index("questTitle") > r.index("questHud"), r
    # the number: bright, not grey
    h = o.ev("select(1, sbo.questCardHtml('101', sbo.quests['101']))[1]")
    assert "<b>" in h and "#101" in h, h


@test
def go_stays_in_town():
    o = Oven()
    o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      SENT = {}; send = function(c) SENT[#SENT+1] = c end
      DENIED = 0; denyCurrentSend = function() DENIED = DENIED + 1 end
      sbo.cfg.map = true; sbo.mapRoom = 1
      -- rooms 1-3 are in town (area 1), 9 is outside (area 2); 5 is in town but only reached through 9
      AREA = { [1] = 1, [2] = 1, [3] = 1, [5] = 1, [9] = 2 }
      MAPSTUB({ [1] = { n = 2 }, [2] = { n = 3, e = 9 }, [3] = {}, [9] = { n = 5 }, [5] = {} })
      roomExists = function(id) return AREA[tonumber(id)] ~= nil end
      getRoomArea = function(id) return AREA[tonumber(id)] end
      getRoomAreaName = function(a) return a == 1 and "Towne of Rune" or "the wilds" end
      getRoomName = function(id) return "room " .. id end
      WALKS = {}; sbo.tripStart = function(t) WALKS[#WALKS+1] = { t[1], sbo.goAsk == nil } end
      gmcp.room = { info = { wilds = "false" } }""")
    walks = lambda: [tuple(w.values()) for w in o.ev("WALKS").values()]
    # a weaker match in town beats a better one outside it: walked at once
    o.lua("""sbo.runTargets = function() return { { id = 9, why = "[Trainer] outside", rank = 1 }, { id = 3, why = "a trainer in town", rank = 2 } }, true end
      sbo.mapRun('trainer')""")
    eq(walks(), [(3, True)], "the one in town, walked (no question)")
    # only outside: asked first
    o.lua("WALKS = {}; sbo.goTo(9)")
    assert walks() == [] and "y to go, n to stay" in o.ev("SAYS[#SAYS]"), o.ev("SAYS[#SAYS]")
    o.lua("sbo.onSend(nil, 'y'); runTimers()")
    eq((walks(), o.ev("DENIED")), ([(9, True)], 1), "y: goes, and isn't sent to the game")
    # n: stays
    o.lua("WALKS = {}; sbo.goTo(5); sbo.onSend(nil, 'n'); runTimers()")
    eq((walks(), o.ev("DENIED")), ([], 2), "n: stays (5 is in town, but the way there leaves it)")
    # anything else: the question's dropped, the command goes to the game
    o.lua("sbo.goTo(9); sbo.onSend(nil, 'look'); sbo.onSend(nil, 'y'); runTimers()")
    eq((walks(), o.ev("DENIED")), ([], 2), "another command: no walk, nothing held back")
    # already in the wilds: no question
    o.lua("gmcp.room.info.wilds = 'true'; sbo.goTo(9)")
    eq(walks(), [(9, True)], "in the wilds: just goes")


@test
def alyrian_top_bar_clock_and_real_time_countdown():
    o = Oven()
    o.lua("""
      T0 = 1000
      os.time = function() return T0 end
      SENT = {}
      send = function(command) SENT[#SENT + 1] = command end
      sbo.cfg.bar, sbo.cfg.barTop, sbo.cfg.window = true, true, false
      sbo.showBar(true)
      assert(sbo.gameClockBar and sbo.gameClockSegs()[2][2] == "sync")
      sbo.gameClockBar.click()
      assert(SENT[#SENT] == "time")
      sbo.command("time until 6:00am Dawn")
      assert(SENT[#SENT] == "time")
      local block = {"It is 3:59 am on Tuesday, May the 2nd, year 1520."}
      sbo.onBlock({lines=block, cmd="time"})
      assert(sbo.gameClockSegs()[2][2] == "3:59 AM")
      assert(sbo.gameClockSegs()[4][2] == "Dawn in 30m 15s")
      T0 = T0 + 15
      assert(sbo.gameClockSegs()[2][2] == "4:00 AM")
      assert(sbo.gameClockSegs()[4][2] == "Dawn in 30m 00s")
      T0 = T0 + 1800
      assert(sbo.gameClockSegs()[4][2] == "Dawn due")
      sbo.noteGameClock({"It is 11:59 pm on Tuesday, May the 2nd, year 1520."})
      sbo.command("time until 00:01")
      assert(sbo.gameClockSegs()[4][2] == "12:01 AM in 0m 30s")
      T0 = T0 + 15
      assert(sbo.gameClockSegs()[2][2] == "12:00 AM")
      sbo.command("time clear")
      assert(sbo.gameCountdown == nil and #sbo.gameClockSegs() == 2)
      sbo.showBar(false)
      assert(sbo.gameClockTimer == nil)
    """)


@test
def eqdb_list_and_lookup():
    o = Oven()
    eq(tuple(o.ev("function() return sbo.classify('check eqlookup 2acf8c203696532d8bdaa1064553483ec0a68fa5') end")()),
       ("item", "eqlookup 2acf8c203696532d8bdaa1064553483ec0a68fa5"), "clicking a result: an item page")
    eq(o.ev("sbo.classify('check time')"), None, "other checks are left alone")
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c end
      R = {}; selectSection = function(a, n) SELN = n; return true end
      replace = function(t) R[#R+1] = t end; deselect = function() end; resetFormat = function() end
      FG = 0; setFgColor = function() FG = FG + 1 end
      GAG = 0; deleteLine = function() GAG = GAG + 1 end""")
    o.lua("T0 = os.time(); os.time = function() return T0 end; sbo.eqdbNoteSend('eqdb wear legs levels 40 60')")
    def ln(text):
        o.L.globals().line = text
        return o.ev("sbo.eqdbLine")(text)
    assert ln(" --- Searching for between levels 40-60 --- ")
    assert "eqdb: levels 40-60" in o.ev("R[1]"), o.ev("R[1]")
    # a result: the number dimmed, the line itself (the link) kept
    assert ln("53   a pearl-inlaid nunchaku                 ") and o.ev("SELN") == 5 and o.ev("#R") == 1
    # the pager: answered
    assert ln("[C]ontinue [R]edraw [B]ack [E]xit: ") and o.ev("SENT[#SENT]") == "c" and o.ev("GAG") == 1
    assert ln("---------- Terminating at 100 results ----------") and "narrow the search" in o.ev("R[2]")
    # done: lines after it are someone else's
    assert not ln("53   something said in a channel")
    eq(o.ev("sbo.eqdbBarSegs()[2][2]"), "10:00", "accepted search starts the countdown")
    o.lua('T0 = T0 + 61; sbo.eqdbNoteSend("eqdb wear legs levels 40 60")')
    eq(o.ev("sbo.eqdbBarSegs()[2][2]"), "8:59", "typing a retry does not restart the countdown")
    o.lua("T0 = T0 + 539")
    eq(o.ev("sbo.eqdbBarSegs()[2][2]"), "ready", "countdown expires")
    o.lua("""
      local saved = sbo.dbGet("eqdb:history")
      assert(#saved == 1 and saved[1].command == "eqdb wear legs levels 40 60")
      sbo.cfg.bar, sbo.cfg.barTop, sbo.cfg.window = true, true, false
      sbo.showBar(true)
      sbo.viewOut = function(rows) HISTORY = table.concat(sbo.segsToDecho(rows), " ") end
      sbo.eqdbBar.click()
      assert(HISTORY:find("EQDB search history", 1, true))
      assert(HISTORY:find("eqdb wear legs levels 40 60", 1, true))
    """)
    o.lua('sbo.eqdbNoteSend("eqdb wear neck levels 100 240")')
    assert not ln("0")
    assert not ln("No results found for that query.")
    eq(o.ev("sbo.eqdbBarSegs()[2][2]"), "10:00", "zero results still spends the cooldown")
    eq(o.ev('#sbo.dbGet("eqdb:history")'), 2, "zero-result search is recorded")
    o.lua('T0 = T0 + 20; sbo.eqdbNoteSend("eqdb wear neck levels 100 240")')
    o.feed("You can reference the equipment database in 09:48.")
    eq(o.ev("sbo.eqdbBarSegs()[2][2]"), "9:48", "server cooldown overrides the local estimate")
    eq(o.ev('#sbo.dbGet("eqdb:history")'), 2, "rejected retry is not recorded")
    eq(o.ev('sbo.dbGet("eqdb:ready-at") - T0'), 588, "server deadline survives reload")
    # clicking a result: the page is read like a look, and the item is known from then on
    o2 = Oven()
    robe = ["Item 'a black monk's robe' is type armor, alignment 0, made of cloth (in (new) condition),[EQDB]",
      "has keywords 'pile black cloth monks robe about cat2', equipped about the body.",
      "This item weighs 0 stones and 5 pebbles, and is valued at 1,125 gold. {Cat. 2}",
      "This level 25 item has no special attributes.", "Armor resistance is 3.", "*This item may be repaired 1 time.",
      "A nondescript black robe, the cowl is large and covers the head and face"]
    o2.lua('sbo.cfg.promptPattern = "<%d+hp"')
    o2.L.globals().ROBE = o2.L.table_from(robe)
    o2.lua("""sbo.onSend(nil, 'check eqlookup 2acf8c203696532d8bdaa1064553483ec0a68fa5')
      for _, l in ipairs(ROBE) do line = l; sbo.onLine() end
      line = '<270hp 550sp 401st>'; sbo.onLine(); runTimers()""")
    eq(o2.ev("sbo.items[\"a black monk's robe\"].level"), "25", "remembered")


@test
def chat_equipment_scrying_formats_shared_items():
    o = Oven()
    o.lua("""
      MAIN = {}
      decho = function(w, t) if t == nil then t = w; w = "main" end if w == "main" then MAIN[#MAIN+1] = t end end
      echo = decho
      sbo.cfg.main, sbo.cfg.window = "replace", false
      sbo.cfg.promptPattern = "<%d+hp"
      sbo.eqNames = {"my own hook"}
      local command = "check equipment scrying " .. string.rep("a", 60)
      assert(sbo.classify("check equipment scrying") == nil)
      assert(sbo.classify(command) == "item")
      sbo.onSend(nil, command)
      for _, raw in ipairs({
        "Item 'the beastmaster's pelt' is type armor, alignment -400, made of reinforced-leather (in (new) condition),[Study][LTB]",
        "has keywords 'bloody disgusting pelt satyr beastmasters necromantic', equipped on the body.",
        "This item weighs 0 stones and 33 pebbles, and is valued at 135,100 gold. {Cat. 8}",
        "This level 241 item has the attributes: nodecay nodecay-vanishes-on-expiry",
        "Armor resistance is 32.",
        "*Your Mark of Assault must be equal to True to use this item.",
        "+++ the beastmaster's pelt will, when its wearer is fighting a beast, deal",
        "20 bonus damage per combat round.",
        "<2093hp 1988sp 1183st>"
      }) do
        line = raw
        sbo.onLine()
      end
      runTimers()
      local item = sbo.items["the beastmaster's pelt"]
      assert(item and item.level == "241" and not item.eqdb)
      assert(#sbo.eqNames == 1 and sbo.eqNames[1] == "my own hook")
    """)
    rendered = "".join(o.ev("MAIN").values())
    assert "the beastmaster's pelt" in rendered, rendered
    assert "Item 'the beastmaster's pelt' is type" not in rendered


@test
def eq_weapon_lines_belong():
    o = Oven()
    shape = o.ev("sbo.shapes.eq")
    for l in ["Your staff will deal High bash damage with Min accuracy, at Low range, with a Max chance to crit for 2x damage.",
              "Your weapon special attribute battering increases base damage on activation by 23% (10 per attack).",
              "Your hand armor special attribute battering-fists increases base damage on activation by 17% (6 per attack).",
              "With hand to hand, you will deal Low water damage with Max accuracy, at Min range, with a High chance to crit for 2x damage."]:
        assert shape(l, l), l
    # someone else's line still doesn't
    assert not shape("Your friend waves.", "Your friend waves.")


@test
def eq_wielded_weapon_block():
    o = Oven()
    lines = ["You are using:", "<wielded>           a sturdy white banded staff (new)", "", "Equipped weapon damage:",
      "Your staff will deal High bash damage with Min accuracy, at Low range, with a Max chance to crit for 2x damage.",
      "57 Damage: (+46 from weapon) (+2 from +damage) (+9 from skill & strength) (+1 from weapon skillpower) (38% chance for +3 from enhanced damage) ",
      "31% Critical Hit chance:  (+31 from staff)",
      "Your weapon special attribute battering increases base damage on activation by 16% (7 per attack)."]
    f = o.ev("function(...) local l = sbo.format('eq', '', {...}, 110) local s = {} for _, r in ipairs(l) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end")
    text = f(*lines)
    assert "Weapon: staff" in text and "Special" in text and "battering increases" in text, text
    assert "enhanced damage (38% of hits)" in text, text
    assert "Your staff will deal" not in text, "the sentence is laid out, not repeated"


@test
def equipment_model_uses_game_status_curves():
    o = Oven()
    o.lua(r"""
      sbo.cfg.char = {combat = {damage = 100, accuracy = 75}}
      sbo.cfg.maxes = {hp = 1000, sp = 1000}
      sbo.cfg.arLoc = {torso = 100}
      sbo.cfg.arRate = 0.55
      sbo.eqNames = {"old"}
      local old = {name = "old", affects = {{"damage", "80"}}}
      sbo.items.old = old
      local new = {affects = {{"damage", "85"}, {"ar-torso", "50"}, {"saving-spell", "15"}}}
      sbo.noteAff({"Displaying all affects and modifiers.",
        "Saving against Spells and Most Spell Effects (help Saves):    30   After modifications: 22"})
      local m = sbo.combatModel(old, new)
      assert(sbo.effectiveDamageBonus(-45) == -44 and sbo.effectiveDamageBonus(85) == 77)
      assert(m.offense.parts.damage[2] == 103)
      assert(math.abs(m.defense.through[1] - 0.25) < 0.0001)
      assert(math.abs(m.defense.through[2] - 0.15) < 0.001)
      assert(m.armorHits[1].ar == 50)
      assert(m.saves[1].now == 22 and m.saves[1].after == 33)
      assert(m.saves[1].raw == 30 and m.saves[1].rawAfter == 45)
    """)


@test
def eq_reads_eq_first():
    o = Oven()
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end
      VIEWS = 0; sbo.charLive = function(kind, make) VIEWS = VIEWS + 1; MAKE = make end
      local q = sbo.quietly; sbo.quietly = function(c, k, fn) QFN = fn; return q(c, k, fn) end
      gmcp.char = { status = { state = "playing" } }; sbo.lastStatusPrompt = "<281hp 696sp 457st>" """)
    o.lua("sbo.command('eq')")
    eq(o.ev("SENT[#SENT]"), "eq", "eq sent first")
    eq(o.ev("VIEWS"), 0, "the page waits for the reply")
    o.ev("QFN")(o.ev("function(...) return {...} end")("You are using:", "<worn on hands>     fists of the Forest (new)", "",
      "With hand to hand, you will deal Low water damage with Max accuracy, at Min range, with a High chance to crit for 2x damage.",
      "42 Damage: (+38 from weapon) (+1 from +damage) (+4 from skill & strength) ",
      "80 Accuracy: (+4 from level) (+25 from weapon skill) (+45 from fists) ",
      "22% Critical Hit chance:  (+22 from hand to hand)"))
    eq(o.ev("VIEWS"), 0, "aff next")
    o.lua("sbo.quietNext = nil; sbo.cap = nil; runTimers()")
    eq(o.ev("SENT[#SENT]"), "aff", "aff, quietly")
    o.lua("VIEWS = 0")   # (the test's timers all run at once: aff's give-up timer has drawn it already)
    o.ev("QFN")(o.ev("function(...) return {...} end")("You are not affected by anything."))
    eq((o.ev("VIEWS"), o.ev("sbo.cfg.char.combat.accuracy"), o.ev("sbo.cfg.char.combat.weapon")), (1, 80, "fists"), "read, then shown")
    page = o.ev("function() local l = MAKE(110) local s = {} for _, r in ipairs(l) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end")()
    assert "Weapon: hand to hand" in page and "Offense" in page and page.index("Weapon: hand to hand") < page.index("Offense"), page
    # sbo eq build reads eq first too (a haste necklace put on since)
    o.lua("SENT = {}; VIEWS = 0; sbo.quietNext = nil; sbo.cap = nil; sbo.command('eq build')")
    eq((o.ev("SENT[#SENT]"), o.ev("VIEWS")), ("eq", 0), "eq sent, the page waits")
    o.ev("QFN")(o.ev("function(...) return {...} end")("You are using:", "<worn around neck>  (Invisible) a holy symbol of Dira (used)", "<worn on hands>     fists of the Forest (new)"))
    assert "a holy symbol of Dira" in list(o.ev("sbo.eqNames").values()), list(o.ev("sbo.eqNames").values())
    eq(o.ev("SENT[#SENT]"), "eq", "aff waits for eq")
    o.lua("sbo.quietNext = nil; sbo.cap = nil; runTimers()")
    eq(o.ev("SENT[#SENT]"), "aff all", "then read the save totals quietly")
    v0 = o.ev("VIEWS")
    o.lua("""sbo.items['a holy symbol of Dira'] = { name = 'a holy symbol of Dira', extra = { { 'Casts', { { 'x', "'haste'" }, { 'x', '  level 122' } } } } }
      sbo.items['a cloak'] = { name = 'a cloak', affects = { { 'attack-speed', '18' } } }
      table.insert(sbo.eqNames, 'a cloak'); sbo.cfg.spellAffects = { haste = { ['attack-speed'] = 10 } }; sbo.aff = nil""")
    eq(o.ev("sbo.wornAttackSpeed()"), 28, "before aff: the help's haste (+10) and the cloak")
    o.ev("QFN")(o.ev("function(...) return {...} end")("You are affected by the following:",
      "Spell:      haste                       - Level 122, modifies attack-speed         by    12.",
      "Racial:     aquatic                     - Level 111, modifies water-res            by    25.",
      "Total of 1 magical and 1 non-magical affects."))
    eq(o.ev("VIEWS"), v0 + 1, "then shown")
    eq(o.ev("sbo.wornAttackSpeed()"), 30, "aff's haste (+12) once, not the item's too, and the cloak")
    eq(o.ev("select(2, sbo.wornTotals())"), True, "hasted")
    o.lua("sbo.noteAff({ 'You are not affected by anything.' })")
    eq((o.ev("sbo.wornAttackSpeed()"), o.ev("select(2, sbo.wornTotals())")), (18, False), "nothing on you: the symbol off")
    o.lua("SENT = {}; send('wear symbol'); runTimers()")
    eq(o.ev("#SENT"), 1, "wearing something sends nothing more")
    # at a login prompt: nothing sent, the page as it was
    o.lua("SENT = {}; VIEWS = 0; sbo.quietNext = nil; sbo.cap = nil; gmcp.char.status.state = 'login'; sbo.lastStatusPrompt = nil; sbo.lastPromptText = nil; sbo.command('eq')")
    eq((o.ev("#SENT"), o.ev("VIEWS")), (0, 1), "not in the game: no eq sent")


@test
def game_sounds():
    import os
    o = Oven()
    o.lua("""PLAYED = {}; playSoundFile = function(t) PLAYED[#PLAYED+1] = t end; STOPPED = 0; stopSounds = function() STOPPED = STOPPED + 1 end
      GAGGED = 0; local d = deleteLine; deleteLine = function() GAGGED = GAGGED + 1 end""")
    # no sounds installed: off the screen, a hint once
    o.feed("!!SOUND(mm_welcome.* V=100 L=1 P=50 T=misc)")
    eq((o.ev("GAGGED"), o.ev("#PLAYED")), (1, 0), "not installed: gagged, nothing played")
    # installed: played (the profile's media/mm)
    d = o.home + "/media/mm"; os.makedirs(d, exist_ok=True); open(d + "/mm_welcome.mp3", "wb").write(b"x")
    o.feed("!!SOUND(mm_welcome.* V=80 L=2 P=50 T=misc)")
    eq((o.ev("GAGGED"), o.ev("#PLAYED"), o.ev("PLAYED[1].volume"), o.ev("PLAYED[1].loops")), (2, 1, 80, 2), "played")
    assert o.ev("PLAYED[1].name").endswith("/media/mm/mm_welcome.mp3")
    o.feed("!!SOUND(Off)")
    eq(o.ev("STOPPED"), 1, "Off: stopped")
    o.feed("A shopkeeper tells you 'hello'", "You tell Wren 'hello'")
    eq(o.ev("#PLAYED"), 1, "no ding for NPC or outgoing tells")
    o.lua("sbo.cfg.sound = false")
    o.feed("Wren tells you 'quiet'")
    eq(o.ev("#PLAYED"), 1, "no tell ding when sounds are off")
    o.lua("sbo.cfg.sound = true")
    # a line that only mentions it, or sounds off: left alone
    o.feed("Bob says '!!SOUND(mm_welcome)'")
    o.lua("sbo.cfg.sound = false"); o.feed("!!SOUND(mm_welcome.* V=100)")
    eq((o.ev("GAGGED"), o.ev("#PLAYED")), (3, 1), "sounds off: shown as is")


@test
def practice_dummy():
    o = Oven()
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end
      gmcp.char = { vitals = { hp = 371, sp = 871, st = 490 }, lasttargeted = { short_descr = "a practice dummy", hp_percent = 100 } }
      function ROUND(hit) gmcp.char.combat_mxp = { opponent_name = "a practice dummy", opponent_hp_percent = 100, you_hit = hit, you_miss = 1 - hit,
        opponent_hits = 0, opponent_misses = 0, you_defend = 0, opponent_defends = 0, your_hp_percent = 100, your_weapon_range = 4, distance_to_opponent = 2 }
        handlers["gmcp.char.combat_mxp"]() end""")
    o.lua("""sbo.cfg.abilitiesRead = 2
      sbo.cfg.abilities = { spark = { name = 'spark', kind = 'spell', sp = 49, base = 2.2, types = 'flames/lightning' },
        kick = { name = 'kick', kind = 'skill', base = 1.3, types = 'bash/bash' }, bash = { name = 'bash', kind = 'skill', base = 2.2, types = 'bash/bash' } }""")
    # a plain swing that hits: your melee
    o.lua("ROUND(1)"); o.feed("A practice dummy says 'I have [9956/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    eq(o.ev("sbo.dummyLog().melee.sum"), 44, "a swing: 44")
    # bash, your swing missing that round: all bash; 109 stamina
    o.lua("send('bash dummy'); gmcp.char.vitals.st = 381; ROUND(0)")
    o.feed("You bash a practice dummy over the head with a scorpion shield.", "A practice dummy says 'I have [9641/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    b = o.ev("sbo.dummyStats('bash')")
    eq((b.avg, b.cost, b.res), (359, 109, "st"), "bash: damage and stamina")
    # kick with the swing hitting too: the swing is taken off
    o.lua("gmcp.char.vitals.st = 487; send('kick dummy'); gmcp.char.vitals.st = 460; ROUND(1)")
    o.feed("You deliver a roundhouse kick to a practice dummy, connecting solidly.", "A practice dummy says 'I have [9643/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    eq(o.ev("sbo.dummyStats('kick').avg"), 357 - 44, "kick: 357 minus a 44 swing")
    # a kick that misses: counted as a try that didn't land
    o.lua("send('kick dummy'); ROUND(0)")
    o.feed("You attempt to kick a practice dummy, but miss.", "A practice dummy says 'I have [10000/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    k = o.ev("sbo.dummyStats('kick')")
    eq((k.n, k.tries, k.misses, round(k.per, 1)), (1, 2, 1, round((357 - 44) / 2, 1)), "kick: 1 of 2 landed")
    # two landings in one round (two kicks sent quickly): the round's damage shared
    o.lua("sbo.dummyLog().kick = nil; gmcp.char.vitals.st = 487; send('kick dummy'); send('kick dummy'); gmcp.char.vitals.st = 460; ROUND(0)")
    o.feed("You deliver a roundhouse kick to a practice dummy, connecting solidly.",
           "You deliver a roundhouse kick to a practice dummy, connecting solidly.",
           "A practice dummy says 'I have [9507/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    k2 = o.ev("sbo.dummyStats('kick')")
    eq((k2.n, round(k2.avg, 1)), (2, 246.5), "493 between two kicks")
    # spark: two fizzles, then it works
    for _ in range(2):
        o.lua("send('cast spark dummy')"); o.feed("You have completed your casting.", "You lose your concentration.")
    o.lua("gmcp.char.vitals.sp = 761; send('cast spark dummy'); gmcp.char.vitals.sp = 712; ROUND(0)")
    o.feed("You have completed your casting.", "A brilliant spark arcs from your fingertips to a practice dummy.",
           "A practice dummy says 'I have [9706/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    sp = o.ev("sbo.dummyStats('spark')")
    eq((sp.avg, sp.tries, sp.fails, sp.cost), (294, 3, 2, 49), "spark: 294, 2 of 3 fizzled, 49 sp")
    # "You cast spark one additional time": two landings in the round
    o.lua("sbo.dummyLog().spark = nil; send('cast spark dummy'); ROUND(0)")
    o.feed("You cast spark one additional time.", "You have completed your casting.", "A brilliant spark arcs from your fingertips to a practice dummy.",
           "A practice dummy says 'I have [9532/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    eq(o.ev("sbo.dummyStats('spark').avg"), 234, "468 between two sparks")
    # faerie fire (a debuff) finishing in the same round as a bash: the bash keeps the round
    o.lua("sbo.dummyLog().bash = nil; send(\"cast 'faerie fire' dummy\"); gmcp.char.vitals.st = 490; send('bash dummy'); gmcp.char.vitals.st = 381; ROUND(0)")
    o.feed("You have completed your casting.", "A practice dummy is outlined by a faint pink glow.",
           "You bash a practice dummy over the head with a scorpion shield.", "A practice dummy says 'I have [9641/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    eq(o.ev("sbo.dummyStats('bash').avg"), 359, "faerie fire doesn't take a share")
    o.lua("send('feed dummy'); ROUND(0)")
    o.feed("You attempt to bite into a practice dummy but can't manage to catch it.", "A practice dummy says 'I have [10000/10000hp 10000/10000sp 9993/10000st and -250 align]'")
    f_ = o.ev("sbo.dummyStats('feeding')")
    eq((f_.n, f_.misses), (0, 1), "a feed that didn't catch it: a miss")
    # another build (a new class, other gear): its own results, the old ones kept as history
    first = o.ev("sbo.dummyBuild()")
    o.lua("sbo.cfg.char = sbo.cfg.char or {}; sbo.cfg.char.class = 'barbarian'; sbo.cfg.char.level = 45")
    assert o.ev("sbo.dummyBuild()") != first and o.ev("sbo.dummyStats('kick')") is None, "a new build starts fresh"
    assert o.ev("sbo.cfg.dummy.builds[%r] ~= nil" % first), "the old build's results kept"
    o.lua("sbo.cfg.char.class = nil; sbo.cfg.char.level = nil")
    eq(o.ev("sbo.dummyBuild()"), first, "back")
    assert o.ev("sbo.dummyStats('kick').age") is not None, "each result has an age"
    # in the attack table
    o.lua("""sbo.cfg.abilitiesRead = 2; sbo.cfg.skills = { spark = { lrnd = 27 }, kick = { lrnd = 78 }, bash = { lrnd = 75 } }
      sbo.cfg.abilities = { spark = { name = 'spark', kind = 'spell', sp = 49, base = 2.2, types = 'flames/lightning' },
        kick = { name = 'kick', kind = 'skill', base = 1.3, types = 'bash/bash' }, bash = { name = 'bash', kind = 'skill', base = 2.2, types = 'bash/bash' } }""")
    f = o.ev("function() local out = {} sbo.abilitySection(out, 100) local s = {} for _, r in ipairs(out) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end")
    text = f()
    assert "359/use" in text and "~109st" in text, text
    assert "most per stamina: kick" in text, f"kick: 156 a use for ~27 st beats bash 359 for 109: {text}"
    o.lua("SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end; sbo.command('eq dummy')")
    assert any("▶" in x for x in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    o.lua("sbo.command('eq dummy reset')")
    eq(o.ev("sbo.dummyStats('kick')"), None, "this build's results cleared")


@test
def herbalism_eat_waits_for_the_confirmed_mixture():
    o = Oven()
    o.lua("""
      SENT = {}; send = function(cmd) SENT[#SENT + 1] = cmd end
      sbo.viewOut = function(rows) ROWS = rows end
      sbo.command("herbalism")
      for _, row in ipairs(ROWS) do
        if row[1][2] == "detect invisibility" then EAT = row[5].action end
        if row[1][2] == "refresh" then REFRESH = row[5].action end
      end
      EAT()
      assert(#SENT == 1 and SENT[1] == "mix 'detect invisibility'")
    """)
    o.feed("You mix several herbs together in a granite mortar and pestle, concentrating carefully...",
           "You have successfully created 1 of a light blue herbal mixture, at a cost of 1,000 gold.")
    eq(o.ev("#SENT"), 1, "the success line alone does not send the eat command")
    o.feed("<2092hp 1835sp 1474st>")
    o.lua("for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end")
    eq(o.ev("SENT[2]"), 'eat "a light blue herbal mixture"')
    o.lua("EAT()")
    o.feed("The herbs react violently when they are mixed together, flaring into nothingness.",
           "<2092hp 1835sp 1474st>")
    eq(o.ev("#SENT"), 3)
    eq(o.ev("sbo.herbalEatPending"), None)
    o.lua("EAT()")
    o.feed("You have successfully created 1 of a sparkling gold herbal mixture.",
           "<2092hp 1835sp 1474st>")
    eq(o.ev("#SENT"), 4, "a mismatched mixture is never eaten")
    eq(o.ev("sbo.herbalEatPending"), None)

    o.lua("REFRESH()")
    eq(o.ev("SENT[5]"), "mix 'refresh'")
    o.feed("You mix several herbs together in a granite mortar and pestle, concentrating carefully...",
           "You have successfully created 1 of a warm brown herbal mixture, at a cost of 1,000 gold.",
           "<2092hp 1835sp 1474st>")
    o.lua("for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end")
    eq(o.ev("SENT[6]"), 'eat "a warm brown herbal mixture"')


@test
def herbalism_lists_documented_mixes_and_observed_names():
    o = Oven()
    o.lua("""
      sbo.cfg.window = false
      sbo.viewOut = function(rows) ROWS = rows end
      sbo.dbx("INSERT INTO items (name, type, seen, data) VALUES (%s, %s, %s, %s)",
        "a test green herbal mixture", "herbal-mixture", 1,
        sbo.ser({keywords = "herbal mixture herb mix test green foster vine"}))
      sbo.command("herbalism")
      local mixes = {}
      assert(#ROWS == 19, "one header and one line per mix")
      for i = 2, #ROWS do mixes[ROWS[i][1][2]] = ROWS[i] end
      assert(mixes.awaken[1].hint:find("a silvery herbal mixture", 1, true))
      assert(mixes["foster vine"][1].hint:find("a test green herbal mixture", 1, true))
      assert(mixes["detect invisibility"][5][2] == "[EAT]")
      assert(mixes["cure light"][5][2] == "[EAT]")
      assert(mixes.refresh[5][2] == "[EAT]" and mixes.refresh[1].hint:find("a warm brown herbal mixture", 1, true))
      assert(not mixes.blindness[5].action and not mixes["foster vine"][5].action)
      assert(mixes.awaken[7][2] == "Ends magical sleep")
      assert(mixes.refresh[7][2] == "Restores stamina")
      assert(mixes["foster vine"][7][2] == "Vine restrains passersby")
      send = function(cmd) SENT = cmd end
      mixes["foster vine"][1].action()
      assert(SENT == "help foster vine")
      mixes["foster vine"][3].action()
      assert(SENT == "mix 'foster vine'")
    """)


@test
def training_highlight_colors_preview_and_config():
    o = Oven()
    o.lua("""
      sbo.viewLive = function(make) ROWS = make(80) end
      sbo.command("training colors")
      assert(ROWS[2].bg[1] == 48 and ROWS[2][2][2]:find("current", 1, true))
      ROWS[4][1].action()
      assert(table.concat(sbo.trainingHighlight(), ",") == "17,51,51")
      sbo.command("config training.highlight #224466")
      assert(table.concat(sbo.trainingHighlight(), ",") == "34,68,102")
      sbo.command("training colors")
      assert(ROWS[8].bg[3] == 102 and ROWS[8][2][2]:find("current", 1, true))
      sbo.command("config training.highlight 256 0 0")
      assert(table.concat(sbo.trainingHighlight(), ",") == "34,68,102")
      sbo.command("config training.highlight 1 2 3")
      assert(table.concat(sbo.trainingHighlight(), ",") == "1,2,3")
      sbo.command("config training.highlight default")
      assert(table.concat(sbo.trainingHighlight(), ",") == "48,30,54")
    """)


@test
def affects_badge_opens_single_line_rows_and_confirms_actions_from_game():
    o = Oven()
    o.lua("""
      sbo.characterName = "tester"
      sbo.cfg.skills = {armor = {lrnd = 75}, ["cure blindness"] = {lrnd = 77}}
      local at = os.time()
      sbo.noteAff({
        "You are affected by the following:",
        "Racial: maladapted, aquatic",
        "Spell: armor - Level 240, modifies ar by 2 for 4 minutes.",
        "Spell: armor - Level 240, modifies ar-torso by 2.",
        "Spell: blindness - Level 240, modifies none by 0.",
        "Spell: pestilence - Level 240, modifies vitality by -2."
      })
      local rows, expired, debuffs = sbo.affectPanelRows(at)
      assert(#rows == 5 and expired == 0 and debuffs == 2)
      assert(rows[1].name == "blindness" and rows[1].command == "cast 'cure blindness'")
      assert(rows[2].name == "pestilence" and not rows[2].command and rows[2].facts[1] == "−2 vitality")
      assert(rows[3].name == "armor" and rows[3].left == 60
        and table.concat(rows[3].facts, ", ") == "+2 AR, +2 AR torso")
      sbo.cfg.bar = true
      sbo.lastPromptText = "<2400hp 1600sp 1400st>"
      sbo.showBar(true)
      local html = sbo.bar.html:gsub("<[^>]+>", "")
      assert(html:find("ST ", 1, true) < html:find("Affects 0/2", 1, true))
      local range = assert(sbo.barAffectsRange)
      sbo.barClick({x = 4 + range.first * sbo.barCellWidth()})
      local updated
      sbo.update = function() updated = true end
      sbo.barClick({x = sbo.bar:get_width() - 2})
      assert(updated)
      local widgets = sbo.affectPanelUI.rows
      assert(widgets[2].name.text:find("Blindness") and widgets[2].timer.shown
        and widgets[2].timer.text:find("Cure"))
      assert(widgets[3].detail.text:find(sbo.hex("minus"), 1, true))
      assert(widgets[5].detail.text:find(sbo.hex("plus"), 1, true))
      assert(widgets[5].name.shown and widgets[5].timer.shown and widgets[5].level.shown)
      assert((widgets[5].detail.text:gsub("<[^>]+>", "")) == "+2 AR")
      assert((widgets[6].detail.text:gsub("<[^>]+>", "")) == "+2 AR torso")
      assert(widgets[6].detail.shown and not widgets[6].name.shown and not widgets[6].timer.shown
        and not widgets[6].level.shown)
      assert(widgets[2].detail.text:find("Blocks vision", 1, true))
      assert(widgets[2].box.windows[1] == "ovenAffectRow2Name" and #widgets[2].box.windows == 4)
      local sent = {}
      sbo.sendOwn = function(command) sent[#sent + 1] = command end
      widgets[2].timer.click()
      widgets[2].timer.click()
      assert(#sent == 1 and sent[1] == "cast 'cure blindness'" and widgets[2].timer.text:find("Waiting"))
      sbo.affectPanelEvent({target = "you", skill = "blindness"}, true)
      assert((sbo.bar.html:gsub("<[^>]+>", "")):find("Affects 0/1", 1, true))
      for _, widget in ipairs(widgets) do
        if widget.row and widget.row.name == "armor" then widget.name.click(); break end
      end
      local later, expiredLater = sbo.affectPanelRows(at + 80)
      assert(expiredLater == 1 and later[2].name == "armor" and later[2].action == "Reapply")
      sbo.affectPanelState.effects.armor.deadline = os.time() - 1
      sbo.affectPanelDraw()
      local expiredTimer = widgets[4].timer
      assert(expiredTimer.text:find("Expired", 1, true) and expiredTimer.css:find(sbo.hex("minus"), 1, true))
      expiredTimer.click()
      assert(sent[2] == "cast 'armor'")
      sbo.affectPanelEvent({target = "you", skill = "armor", duration = 100, modifies = "ar", modifier = 3}, false)
      local after = sbo.affectPanelRows(os.time())
      assert(after[2].action == "Refresh" and after[2].left >= 1499
        and table.concat(after[2].facts, ", ") == "+3 AR, +2 AR torso")
      sbo.command("affects action cure pestilence = remedy")
      local custom = sbo.affectPanelRows(os.time())
      assert(custom[1].command == "remedy")
      sbo.command("affects action cure pestilence = -")
      custom = sbo.affectPanelRows(os.time())
      assert(not custom[1].command)
      sbo.command("affects hide")
      assert(not sbo.affectPanel.shown)
    """)


@test
def affects_footer_summarizes_current_modifiers_and_named_conditions():
    o = Oven()
    o.lua("""
      sbo.affectPanelRead({
        "You are affected by the following:",
        "Spell: armor - Level 240, modifies ar by 2 for 8 minutes.",
        "Spell: shield - Level 120, modifies ar by 5.",
        "Spell: haste - Level 120, modifies attack-speed by 12.",
        "Spell: blindness - Level 100, modifies none by 0.",
        "Spell: xorn blood - Level 100, modifies vitality by -3.",
      })
      sbo.affectPanelToggle()
      local ui = sbo.affectPanelUI
      local function asText(widget) return (widget.text:gsub("<br>", "\\n"):gsub("<[^>]+>", "")) end
      assert(asText(ui.buffSummary):find("Buffs\\n+12 attack speed\\n+7 AR", 1, true))
      assert(asText(ui.debuffSummary):find("Debuffs\\n−3 vitality\\nBlindness", 1, true))
      sbo.affectPanelState.effects.armor.deadline = os.time() - 1
      sbo.affectPanelDraw()
      assert(asText(ui.buffSummary):find("+5 AR", 1, true))
      sbo.affectPanelEvent({target = "you", skill = "xorn blood"}, true)
      assert(not asText(ui.debuffSummary):find("vitality", 1, true))
    """)


@test
def affects_footer_fits_reported_totals_and_has_a_draggable_divider():
    o = Oven()
    o.lua("""
      sbo.affectPanelRead({
        "You are affected by the following:",
        "Spell: armor - Level 240, modifies ar by 2 for 8 minutes.",
        "Spell: armor - Level 240, modifies ar-torso by 3.",
        "Spell: armor - Level 240, modifies ar-head by 4.",
        "Spell: armor - Level 240, modifies ar-legs by 5.",
        "Spell: armor - Level 240, modifies ar-arms by 6.",
        "Spell: armor - Level 240, modifies ar-hands by 7.",
      })
      sbo.affectPanelToggle()
      local ui = sbo.affectPanelUI
      local fitted = ui.summaryHeight
      assert(fitted > 112 and ui.summaryScroll.h == fitted)
      MOUSE = {100, 200}
      ui.divider.click({button = "LeftButton"})
      MOUSE = {100, 150}
      ui.divider.onMove()
      ui.divider.onRelease()
      assert(ui.summaryHeight == fitted + 50 and sbo.cfg.affectSummaryHeight == fitted + 50)
      assert(ui.scroll.h == -(fitted + 69) .. "px")
      ui.divider.click({button = "LeftButton"})
      ui.divider.onRelease()
      assert(ui.summaryHeight == fitted and not sbo.cfg.affectSummaryHeight)
    """)


@test
def affects_only_offers_automatic_refresh_for_timed_buffs():
    o = Oven()
    o.lua("""
      sbo.cfg.skills = {bless = {lrnd = 75}, armor = {lrnd = 75}}
      sbo.affectPanelRead({
        "You are affected by the following:",
        "Spell: bless - Level 87, modifies saving-spell by 2.",
        "Spell: armor - Level 240, modifies ar by 2 for 4 minutes.",
      })
      sbo.affectPanelToggle()
      local widgets = sbo.affectPanelUI.rows
      assert(widgets[2].row.name == "armor" and widgets[2].timer.shown and widgets[2].row.command)
      assert(widgets[3].row.name == "bless" and not widgets[3].timer.shown and not widgets[3].row.command)
      assert(widgets[2].level.text:find("L240", 1, true) and widgets[3].level.text:find("L87", 1, true))
      assert(widgets[3].detail.text:find(sbo.hex("plus"), 1, true))
      sbo.affectPanelEvent({target = "you", skill = "armor", duration = 4, level = 220, modifies = "ar", modifier = 2})
      assert(widgets[2].level.text:find("L220", 1, true))
    """)


@test
def affects_updates_automatically_from_gmcp_and_wear_off_messages():
    o = Oven()
    o.lua("""
      sbo.affectPanelRead({
        "Displaying all affects and modifiers.",
        "Equipped Item 'notes' is enchanted with:",
        "Magic: armor - Level 120, grants skill at 75%.",
      })
      sbo.affectPanelToggle()
      gmcp.char = {affect_application_msg = {
        target = "you", skill = "armor", duration = 140, level = 240, modifies = "ar", modifier = 2,
      }}
      handlers["gmcp.char.affect_application_msg"]()
      local row = sbo.affectPanelUI.rows[2]
      assert(row.row.name == "armor" and row.row.group == "Buffs" and row.row.level == 240)
      assert(row.timer.text:find("35m", 1, true))
      gmcp.char.affect_application_msg = {
        target = "you", skill = "armor", duration = 3, level = 241, modifies = "ar", modifier = 3,
      }
      handlers["gmcp.char.affect_application_msg"]()
      assert(row.timer.text:find("&lt;1m", 1, true) and row.row.level == 241)
      gmcp.char.affect_application_msg = {
        target = "you", skill = "xorn blood", duration = 3, level = 100, modifies = "vitality", modifier = -3,
      }
      handlers["gmcp.char.affect_application_msg"]()
      local _, _, debuffs = sbo.affectPanelRows(os.time())
      assert(debuffs == 1)
      gmcp.char.affect_removal_msg = {target = "you", skill = "xorn blood"}
      handlers["gmcp.char.affect_removal_msg"]()
      local _, _, debuffs = sbo.affectPanelRows(os.time())
      assert(debuffs == 0)
    """)
    o.feed("[Off: You lose ARMOR] The hardened air around you dissipates.")
    o.lua("""
      local rows = sbo.affectPanelRows(os.time())
      assert(#rows == 1 and rows[1].group == "Always active" and rows[1].level == 120)
    """)


@test
def affects_sync_reads_the_game_reply_and_reports_when_no_timers_are_present():
    o = Oven()
    o.lua("""
      local panel = sbo.affectPanelToggle
      local logs = {}
      sbo.log = function(message) logs[#logs + 1] = message end
      SYNC_LOG = logs
      SENT_AFFECTS = 0
      send = function(command)
        if command == "aff all" then
          SENT_AFFECTS = SENT_AFFECTS + 1
          sbo.onSend(nil, command)
        end
      end
      panel()
      assert(SENT_AFFECTS == 0 and sbo.affectPanelUI.status.text:find("Connect"))
      gmcp.char = {status = {state = "playing", enemy = "a dragon"}}
      gmcp.room = {info = {num = "123"}}
      sbo.affectPanelUI.sync.click()
      sbo.affectPanelUI.sync.click()
      assert(SENT_AFFECTS == 1 and sbo.cap.quiet and sbo.affectPanelUI.status.text:find("Reading"))
      assert(logs[#logs - 1]:find("requesting aff all", 1, true))
      assert(logs[#logs]:find("already waiting for aff all", 1, true))
    """)
    o.feed("Displaying all affects and modifiers.",
           "You are affected by the following:",
           "Spell: stone skin - Level 107, modifies ar by 3.",
           "Equipped Item 'a ring' is enchanted with:",
           "Magic: armor - Level 120, grants skill at 75%.",
           "[AFFECTS-LIST-ALL]")
    o.lua("""
      assert(not sbo.cap)
      runTimers()
      assert(sbo.affectPanelUI.status.text:find("2 effects · 0 timed", 1, true))
      assert(table.concat(SYNC_LOG, " "):find("synced 2 · 0 timed", 1, true))
      local rows = sbo.affectPanelRows(os.time())
      assert(rows[1].name == "stone skin" and rows[1].group == "Buffs" and rows[1].facts[1] == "+3 AR")
      assert(rows[2].group == "Always active")
      sbo.affectPanelUI.sync.click()
      sbo.finish("maxtime")
      runTimers()
      assert(SENT_AFFECTS == 2 and sbo.affectPanelUI.status.text:find("No affect list received"))
      assert(#sbo.affectPanelRows(os.time()) == 2)
    """)


@test
def affects_sync_recovers_if_capture_is_cancelled_or_the_send_event_is_missing():
    o = Oven()
    o.lua("""
      gmcp.char = {status = {state = "playing"}}
      gmcp.room = {info = {num = "123"}}
      SENT = 0
      send = function(command)
        if command == "aff all" then SENT = SENT + 1 end
      end
      sbo.affectPanelToggle()
      assert(SENT == 1 and sbo.cap.quiet and sbo.cap.cmd == "aff all")
      sbo.cancelCapture()
      runTimers()
      assert(not sbo.affectPanelState.syncing and not sbo.quietNext)
      assert(sbo.affectPanelUI.status.text:find("No affect list received"))
      sbo.affectPanelUI.sync.click()
      assert(SENT == 2 and sbo.cap.quiet)
    """)
    o.feed("Displaying all affects and modifiers.",
           "You are affected by the following:",
           "Spell: armor - Level 240, modifies ar by 2 for 4 minutes.",
           "[AFFECTS-LIST-ALL]")
    o.lua("""
      for id, timer in pairs(timers) do
        if timer[1] == 0.3 then timers[id] = nil; timer[2]() end
      end
      assert(not sbo.affectPanelState.syncing)
      assert(sbo.affectPanelUI.status.text:find("1 effects · 1 timed", 1, true))
    """)


@test
def affects_sync_rebinds_existing_widgets_and_clears_a_stale_read_after_update():
    o = Oven(prev=SRC + """
      sbo.affectPanelRead({"You are not affected."})
      sbo.affectPanelToggle()
      oldSync = sbo.affectPanelUI.sync
      oldSync:setClickCallback(function() OLD_CLICK = true end)
      sbo.affectPanelState.syncing = true
    """)
    o.lua("""
      assert(sbo.affectPanelUI.sync == oldSync and not sbo.affectPanelState.syncing)
      sbo.affectPanel.hidden = true
      sbo.affectPanelToggle()
      assert(sbo.affectPanelUI.sync == oldSync)
      gmcp.char = {status = {state = "playing"}}
      gmcp.room = {info = {num = "123"}}
      sbo.log = function(text) SYNC_LOG = text end
      send = function(command) if command == "aff all" then SENT = true end end
      oldSync.click()
      assert(SENT and not OLD_CLICK and SYNC_LOG:find("requesting aff all", 1, true))
    """)


@test
def affects_rebuilds_legacy_rows_when_the_panel_survives_an_update():
    o = Oven(prev=SRC + """
      sbo.affectPanelRead({"You are not affected."})
      sbo.affectPanelToggle()
      oldPanel = sbo.affectPanel
      oldContents = sbo.affectPanelUI
      oldContents.layout = nil
      oldContents.rows[1].detail = nil
    """)
    o.lua("""
      assert(sbo.affectPanel == oldPanel and sbo.affectPanelUI == oldContents)
      sbo.affectPanel.hidden = true
      sbo.affectPanelToggle()
      assert(sbo.affectPanel == oldPanel and sbo.affectPanelUI ~= oldContents)
      sbo.affectPanel.hidden = false
      sbo.affectPanelDraw()
      assert(sbo.affectPanelUI.rows[1].detail)
      local read, redrawError = sbo.affectPanelRead({
        "Displaying all affects and modifiers.",
        "Spell: armor - Level 240, modifies ar by 2 for 4 minutes.",
      })
      assert(read and not redrawError)
      local row = sbo.affectPanelUI.rows[2]
      assert(row.name.text:find("Armor", 1, true))
      assert((row.detail.text:gsub("<[^>]+>", "")):find("+2 AR", 1, true)
        and row.timer.text:find("1m", 1, true))
    """)


@test
def aff_all_formats_gear_enchantments_and_extra_modifiers():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"')
    o.ev("sbo.onSend")(None, "aff all")
    o.feed("Displaying all affects and modifiers.",
           "You are affected by the following:",
           "Racial: maladapted, thin-scaled, aquatic, underwater breathing",
           "Spell:      levitation - Level 240, modifies none by 0 for  44 minutes.",
           "Spell:      sanctuary - Level 30, modifies damage-to-evil-prcnt by 3.",
           "Spell:      sanctuary - Level 30, modifies healed-by-others-prc by 3.",
           "Equipped Item 'a ring of magma' is enchanted with:",
           "Magic:      kick - Level 56, alters skill by 5%.",
           " > 'research notes' contains bound relic 'a thesis pertaining to Armor', enchanted with:",
           "Magic:      armor - Level 120, grants skill at 75%.",
           "Additional Modifiers:",
           "Saving against Spells and Most Spell Effects (help Saves):    7   After modifications: 5",
           "Saving against Magic Orbs, Staves, and Wands:                 10   After modifications: 8",
           "Stamina Regeneration                                        2",
           "Acid Penalty: (Resistance to acid)                           -25",
           "Dig Bonus: (ability to discover through digging)             3   After modifications: 11",
           "A distant ariel says 'Hello there.'",
           "Total of 3 magical and 4 non-magical affects.",
           "Total of 2 enchantments.",
           "[AFFECTS-LIST-ALL]")
    o.lua(r"""
      assert(not sbo.cap)
      local cap = sbo.history[#sbo.history]
      assert(#cap.plain == 19, #cap.plain)
      local rows = sbo.formatters.affects(cap.plain, 80)
      local text = {}
      for _, row in ipairs(rows) do
        local parts = {}
        for _, seg in ipairs(row) do parts[#parts + 1] = seg[2] end
        text[#text + 1] = table.concat(parts)
      end
      FORMATTED = (table.concat(text, "\n"):gsub(" +", " "))
    """)
    text = o.ev("FORMATTED")
    for fragment in ("levitation L240 44m", "+3 healed-by-others-prc", "Gear a ring of magma",
                     "Relic a thesis pertaining to Armor · in research notes", "Grants skill 75%",
                     "kick L56 skill +5%", "Spells save 7 → 5", "Magic devices save 10 → 8",
                     "Stamina regen 2", "Acid resistance -25", "Dig 3 → 11", "3 magical · 4 non-magical · 2 enchantments"):
        assert fragment in text, (fragment, text)
    assert "After modifications" not in text and "distant ariel" not in text
    o.feed("<270hp 550sp 401st>")
    o.lua("runTimers()")
    eq(o.ev("sbo.aff.byspell.sanctuary['damage-to-evil-prcnt']"), 3, "combat data still learned")


@test
def training_cost_breakdowns():
    o = Oven()
    o.lua("""sbo.cfg.abilitiesRead = 4
      sbo.noteAbilityHelp({"[1335 ] HIDING", "*Technical proficiency (30% complexity)",
        "*Costs 2.5 practices per percent learned.", "*This proficiency can be practiced to 100% efficacy.",
        "*'hide' is available for practice from the shop: 'Basic Combat Training'."})
      sbo.noteAbilityHelp({"[42 ] WARD", "*Abjuration spell (20% complexity)",
        "*Costs 2.5 practices per percent learned."})
      function TEXT(raw)
        local lines = sbo.formatters.skills(raw, 78)
        local words = {}
        for _, line in ipairs(lines) do
          for _, seg in ipairs(line) do words[#words + 1] = seg[2] end
        end
        return (table.concat(words, " "):gsub("%s+", " "))
      end
      local prof = TEXT({"[ # ] [ Proficiency Name ]", "1 hide  TEC 30% 75%"})
      assert(prof:find("hide ☐ TEC 30% 75% ✓ – ~63", 1, true), prof)
      local raw = {"[ # ] [ Spell Name ]", "1 ward  ABJ 10 20% 70%", "2 long spell name  ABJ 20 50% 98%"}
      local spell = TEXT(raw)
      assert(spell:find("ward ☐ ABJ 10 20% 70% ~13 ? ?", 1, true), spell)
      assert(spell:find("long spell name ☐ ABJ 20 50% 98% ✓ ✓ ?", 1, true), spell)
      local rows = sbo.formatters.skills(raw, 57)
      assert(rows[2][2][2] == "ward" and rows[3][2][2] == "long spell name")
      local sent = {}
      send = function(cmd) sent[#sent + 1] = cmd end
      rows[2][2].action()
      rows[3][2].action()
      local profRows = sbo.formatters.skills({"[ # ] [ Proficiency Name ]", "1 hide  TEC 30% 75%"}, 78)
      profRows[2][2].action()
      assert(sent[1] == "help 42" and sent[2] == "help long spell name" and sent[3] == "help 1335")
      assert(rows[4][1][2]:sub(1, #"─") == "─")
      assert(rows[5][1][2]:find("Total practices", 1, true) and rows[7][1][2]:find("All", 1, true))
      local function assertTotals(row, a, b, c)
        assert(row[2][2]:match("%S+") == a and row[3][2]:match("%S+") == b and row[4][2]:match("%S+") == c)
      end
      assertTotals(rows[5], "~13", "0*", "0*")
      local ward = rows[2]
      assert(ward[#ward - 2][1] ~= ward[#ward - 1][1], "estimated and unknown costs use different colors")
      assert(ward[#ward - 3][1] == sbo.palette.flag, "70% is below the standard base cap")
      local high = rows[3]
      assert(high[#high - 3][1] == sbo.palette.plus, "98% is above the standard base cap")
      local hide = profRows[2]
      assert(hide[#hide - 3][1] == sbo.palette.flag, "75% is below hide's 100% base cap")
      local incomplete = {"[ # ] [ Spell Name ]", "1 ward  ABJ 10 20% 70%", "2 hydroblast  AQA 130 42% 26%"}
      local partial = sbo.formatters.skills(incomplete, 78)
      assertTotals(partial[5], "~13*", "0*", "0*")
      assert(TEXT(incomplete):find("All costs missing · 75%: 1 · 95%: 2 · 100%: 2", 1, true))
      assertTotals(profRows[4], "0", "0", "~63")
      assertTotals(rows[6], "0", "0", "0")
      sbo.characterName = "first"
      local planning = sbo.formatters.skills(raw, 57)
      planning[2][4].action()
      planning = sbo.formatters.skills(raw, 57, true)
      assert(planning[2][4][2] == "☑" and planning[2].bg and planning[2].bgWidth == 57)
      assert(not planning[3].bg, "unchecked rows stay plain")
      assertTotals(planning[6], "~13", "0*", "0*")
      local missing = TEXT(raw)
      assert(missing:find("75%: 0 · 95%: 1 · 100%: 1", 1, true), missing)
      local profRaw = {"[ # ] [ Proficiency Name ]", "1 hide  TEC 30% 75%"}
      local planningProf = sbo.formatters.skills(profRaw, 78)
      planningProf[2][4].action()
      assertTotals(sbo.formatters.skills(profRaw, 78, true)[5], "0", "0", "~63")
      sbo.characterName = "second"
      assertTotals(sbo.formatters.skills(raw, 57, true)[6], "0", "0", "0")
      planning[2][4].action()
      assert(sbo.cfg.trainingPicks.first.ward and not sbo.cfg.trainingPicks.second)
      sbo.characterName = "first"
      planning[2][4].action()
      assertTotals(sbo.formatters.skills(raw, 57, true)[6], "0", "0", "0")
      assert(sbo.cfg.trainingPicks.first.hide and not sbo.cfg.trainingPicks.first.ward)
      local both = sbo.formatters.skills({"[ # ] [ Spell Name ]", "1 ward  ABJ 10 20% 70%",
        "2 ward  ABJ 10 20% 71%"}, 78)
      assertTotals(both[5], "~23", "0*", "0*")
      local text = ""
      for _, seg in ipairs(rows[3]) do text = text .. seg[2] end
      assert(utf8.len(text) <= 57 and not text:find("ABJ", 1, true), text)
      local base, mastery, grandmastery = sbo.skillTrainingCosts(70, {practice = 2, trainCap = 75})
      assert(base == 10 and mastery == "–" and grandmastery == "–")
      local rawTrain = {"You have [100] practice sessions.", "Attribute Name Current Stat Practice Cost",
        "personality 8/10 80", "luck 9/10 80", "hp 1646/2000 30", "sp 1833/2000 27", "st 1990/2000 20"}
      local train = TEXT(rawTrain)
      assert(train:find("to max ~160 pr", 1, true) and train:find("to max 80 pr", 1, true)
        and train:find("to max ~1,080 pr", 1, true) and train:find("to max ~459 pr", 1, true)
        and train:find("to max 20 pr", 1, true) and train:find("Total to max ~1,799 pr", 1, true), train)
      local unitsColumn, count
      for _, row in ipairs(sbo.formatters.skills(rawTrain, 78)) do
        local line = ""
        for _, seg in ipairs(row) do line = line .. seg[2] end
        local beforeUnits = line:match("^(.*%d) pr")
        if beforeUnits then
          unitsColumn = unitsColumn or utf8.len(beforeUnits)
          assert(utf8.len(beforeUnits) == unitsColumn, line)
          count = (count or 0) + 1
        end
      end
      assert(count == 6)
      assert(train:find("~160 pr +1", 1, true) and train:find("~1,080 pr ~+30", 1, true)
        and train:find("20 pr +10", 1, true), train)
      local edge = TEXT({"You have [1,000] practice sessions.", "Attribute Name Current Stat Practice Cost",
        "personality 8/10 80", "hp 1996/2000 30", "sp 1900/2000 1200"})
      assert(edge:find("160 pr ~+2", 1, true) and edge:find("30 pr +4", 1, true)
        and edge:find("12,000 pr +0", 1, true), edge)
    """)


@test
def practice_highlights_selected_abilities_available_at_the_trainer():
    o = Oven()
    o.lua("""
      sbo.characterName = "first"
      sbo.cfg.trainingPicks = {first = {["shield block"] = true, ["battle rage"] = true,
        ["cure light"] = true, dodge = true, meditation = true, ["not here"] = true}, second = {parry = true}}
      sbo.cfg.trainingHighlight = {17, 51, 51}
      sbo.cfg.abilitiesRead = 4
      sbo.noteAbilityHelp({"[1503 ] CURE LIGHT", "*Costs 2.5 practices per percent learned."})
      sbo.noteAbilityHelp({"[1234 ] BATTLE RAGE", "*Costs 3.0 practices per percent learned.",
        "*This proficiency can be practiced to 100% efficacy."})
      RAW = {"the guildmaster can train you in the following skills:",
        "Skill Name           Lrnd  Avail.    Skill Name           Lrnd  Avail.",
        "Second attack        [77%] No limit  Shield block         [78%] No limit",
        "Parry                [ 3%] No limit  Dodge                [78%] 0",
        "Battle rage          [50%] 1000      Cure light           [50%] 20",
        "Meditation           [100%] No limit",
        "You have [399] practice sessions available."}
      function HIGHLIGHTED()
        local highlighted = {}
        for _, row in ipairs(sbo.formatters.skills(RAW, 80)) do
          if row.bg then
            assert(row.bgWidth == 80 and table.concat(row.bg, ",") == "17,51,51")
            highlighted[#highlighted + 1] = row[2][2]
          end
        end
        return table.concat(highlighted, ",")
      end
      assert(HIGHLIGHTED() == "Shield block,Battle rage,Cure light", HIGHLIGHTED())
      local costs = {}
      for _, row in ipairs(sbo.formatters.skills(RAW, 80)) do
        if row.bg then
          costs[row[2][2]] = table.concat({row[#row - 2][2]:match("%S+"), row[#row - 1][2]:match("%S+"),
            row[#row][2]:match("%S+")}, " ")
        end
      end
      assert(costs["Shield block"] == "✓ ? ?")
      assert(costs["Battle rage"] == "– – ~150")
      assert(costs["Cure light"] == "~63 ? ?")
      sbo.characterName = "second"
      assert(HIGHLIGHTED() == "Parry", HIGHLIGHTED())
    """)


@test
def skill_lists_continue_through_the_game_pager():
    for command, heading, first, second in (
        ("skill prof", "Proficiency", "1 hide  TEC 30% 75%", "2 dodge  COM 35% 95%"),
        ("skill spell", "Spell", "1 ward  ABJ 10 20% 70%", "2 heal  ABJ 30 25% 100%"),
    ):
        o = Oven()
        o.lua("""SENT = {}; send = function(cmd) SENT[#SENT + 1] = cmd end
          sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.maxLines = 3""")
        o.ev("sbo.onSend")(None, command)
        o.feed("[ # ] [ " + heading + " Name ]", first,
               "[C]ontinue [R]edraw [B]ack [E]xit: ")
        eq(o.ev("SENT[1]"), "c", command)
        assert o.ev("sbo.cap and sbo.cap.pages") == 2
        o.feed(second, "You have [100] practice sessions.", "<270hp 550sp 401st>")
        assert o.ev("sbo.cap") is None
        o.lua("runTimers()")
        for row in (first, second):
            name = row.split()[1]
            eq(o.ev("sbo.cfg.skills['" + name + "'].lrnd"), int(row.split()[-1][:-1]), name)


@test
def training_advice():
    o = Oven()
    o.lua("""sbo.cfg.char = { class = 'monk', race = 'sahuagin', stats = {
        knowledge = { cur = 12, max = 21 }, agility = { cur = 9, max = 17 }, vitality = { cur = 19, max = 19 },
        luck = { cur = 8, max = 17 } },
        innate = { { stat = 'stamina', mod = -211 }, { stat = 'disease-res', mod = -25 } } }
      sbo.cfg.classPrimary = { monk = 'knowledge' }""")
    # a racial weakness measured in points mustn't swamp everything (it made stamina count 4.3)
    eq(o.ev("select(2, sbo.activeBuild()).stamina"), 0.125, "stamina: its own small weight, a quarter more")
    eq(o.ev("select(2, sbo.activeBuild())['disease-res']"), 0.6, "a resistance weakness as before")
    f = o.ev("function(rows) local s={} for _,r in ipairs(rows) do for _,g in ipairs(r) do s[#s+1]=tostring(g[2]) end s[#s+1]='\\n' end return table.concat(s) end")
    out = f(o.ev("sbo.buildLines(100)"))
    assert "type eq once" in out, "nothing to work from yet"
    o.lua("""sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { head = 5, torso = 16 }; sbo.cfg.arRate = 0.75""")
    out = f(o.ev("sbo.buildLines(100)"))
    assert "damage a round" in out and "effective hp" in out and "sp a tick" in out, out
    assert "score" not in out.lower().replace("type score", ""), f"no gear score: {out}"
    # what one more point of each really changes: agility = +0.5% to hit (help 1747); knowledge has no formula
    assert "next: agility" in out, out
    agi = next(l for l in out.split("\n") if l.strip().startswith("agility"))
    assert "+0.5% hit" in agi and "dodging ?" in agi, agi
    kn = next(l for l in out.split("\n") if l.strip().startswith("knowledge"))
    assert "SCC" in kn or "learning ?" in kn, f"knowledge: what it does to SCC (help 1613): {kn}"
    o.lua("sbo.cfg.char.level = 56; sbo.cfg.char.stats.vitality = { cur = 19, max = 19 }; sbo.cfg.char.stats.knowledge = { cur = 19, max = 21 }")
    kn = next(l for l in f(o.ev("sbo.buildLines(100)")).split("\n") if l.strip().startswith("knowledge"))
    assert "SCC capped" in kn, f"a level 56 monk is at the cap: {kn}"
    o.lua("sbo.cfg.char.stats.knowledge = { cur = 12, max = 21 }")
    vit = next(l for l in out.split("\n") if l.strip().startswith("vitality"))
    assert "max" in vit, "at max: nothing left to train"
    # the page follows the game: train knowledge, and the page on show is drawn again
    o.lua("sbo.cfg.window = true; sbo.command('eq')")
    # (the build page is your character's: in the Character tab)
    page = lambda: o.ev("WIDGETS[sbo.charPg.prefix .. sbo.charPg.flip .. 'Label'].html")
    assert "12/21" in page(), page()
    TRAIN = ["You have 394 practice sessions.", "You may train the following vital statistics:",
             "Attribute Name        Current Stat   Practice Cost", "knowledge                 13/21           60",
             "agility                    9/17           80"]
    o.lua("runTimers()")
    # the train table shows what's trained (gear comes on top, in score): training once more = one more in total
    o.ev("sbo.noteTrain")(o.L.table_from([l.replace("13/21", "8/21") for l in TRAIN]))
    o.ev("sbo.noteTrain")(o.L.table_from([l.replace("13/21", "9/21") for l in TRAIN]))
    o.lua("runTimers()")
    assert "13/21" in page() and "12/21" not in page(), f"redrawn with the new number: {page()}"
    assert "13/21" in page(), page()
    eq(o.ev("sbo.cfg.char.trained.knowledge.cur"), 9, "trained 9 (gear brings it to 13)")
    eq(o.ev("sbo.cfg.char.trainCost.knowledge"), 60, "and what it costs")
    # trained all the way: the table leaves it out - its base is its maximum, not the last number it showed
    o.lua("sbo.cfg.char.stats.strength = { cur = 25, max = 22 }; sbo.cfg.char.trained.strength = { cur = 21, max = 22 }; sbo.cfg.char.trainCost.strength = 80")
    o.ev("sbo.noteTrain")(o.L.table_from(TRAIN))
    eq((o.ev("sbo.cfg.char.trained.strength.cur"), o.ev("sbo.cfg.char.trainCost.strength")), (22, None), "strength: trained to 22")
    st = next(l for l in f(o.ev("sbo.buildLines(100)")).split("\n") if l.strip().startswith("strength"))
    assert "25/22" in st and " 22 " in st and "with gear" in st, st


@test
def help_fetch():
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end
      sbo.lastUserCmdAt = -100""")
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.feed("<270hp 550sp 401st>")
    o.lua('sbo.command("debug help crawl 3480")')
    eq(list(o.ev("SENT").values()), ["help 3480"], "the first page, quietly")
    o.feed("[3480 ] ADVENTURER'S GUIDE XB", "Dodging is 1% per 2 agility.", "SEE ALSO:",
           " [1347] dodge - move out of the way of an attack", "<270hp 550sp 401st>")
    TICK = "local due = {} for id, t in pairs(timers) do if t[1] <= 6 then due[#due + 1] = id end end for _, id in ipairs(due) do local t = timers[id]; if t then timers[id] = nil; t[2]() end end"
    o.lua(TICK); o.lua(TICK)
    text = open(o.ev("sbo.helpFile")).read()
    assert "===== help 3480 [3480]" in text and "Dodging is 1% per 2 agility." in text, text
    eq(list(o.ev("SENT").values())[-1], "help 1347", "crawl: then what it links to")
    # progress on the prompt bar while it reads
    o.lua("""sbo.cfg.bar = true; sbo.cfg.maxes = { hp = 300, sp = 600, st = 450 }
      sbo.bar = setmetatable({ rawEcho = function(self, h) BAR = h end }, { __index = function() return function() end end })
      sbo.lastPromptText = "<270hp 550sp 401st>"; sbo.drawBar()""")
    bar = __import__("re").sub("<[^>]+>", "", o.ev("BAR") or "")
    assert "▄ [v" in bar, f"one character, just left of the version: {bar}"
    o.feed("[1347 ] DODGING ATTACKS", "dodge - move out of the way", "<270hp 550sp 401st>")
    o.lua(TICK); o.lua(TICK); o.lua(TICK)
    assert "DODGING ATTACKS" in open(o.ev("sbo.helpFile")).read()
    assert any("2 pages saved" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # a long page (a list): 3 screens, then out of the pager - not a stream of "c"s
    o.lua('SENT = {}; sbo.cfg.helpSaved = {}; sbo.command("debug help 2488")')
    o.feed("[2488 ] LIST OF ALL HELP ENTRIES", " [1000] magical items - a", "[C]ontinue [R]edraw [B]ack [E]xit: ")
    o.feed(" [1001] more - b", "[C]ontinue [R]edraw [B]ack [E]xit: ")
    o.feed(" [1002] more - c", "[C]ontinue [R]edraw [B]ack [E]xit: ")
    sent = list(o.ev("SENT").values())
    eq(sent, ["help 2488", "c", "c", "e"], f"two more screens, then exit: {sent}")
    o.lua('sbo.command("debug help stop")')
    # you type while it reads: it stops, and your command isn't swallowed
    o.lua('SENT = {}; SAYS = {}; sbo.cfg.helpSaved = {}; sbo.command("debug help 3480, 3481")')
    o.feed("[3480 ] ADVENTURER'S GUIDE", "some text")
    o.lua('sbo.onSend(nil, "look")')
    eq(o.ev("sbo.helpFetch"), None, "stopped")
    eq(o.ev("sbo.cap and sbo.cap.gag"), None, "nothing hidden any more")
    o.lua("runTimers()")
    assert any("you typed" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # nothing before you're in the game
    o.lua('SENT = {}'); o.set_gmcp("char.status", '{ state = "login" }')
    o.lua('sbo.command("debug help haste")')
    eq(len(list(o.ev("SENT").values())), 0, "not at a login prompt")
    o.lua('sbo.command("debug help stop")')
    # stored batches: sbo debug help next reads the first, then the second, then what they link to
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.lua("SENT = {}; SAYS = {}")
    o.lua('sbo.command("debug help next")')
    first = list(o.ev("SENT").values())
    eq(first[0], "help 2438", f"batch 1 starts: {first}")
    eq(o.ev("sbo.helpBatchName.name"), "skill power and defenses", "the stored batch")
    o.lua('sbo.command("debug help stop"); sbo.helpBatchName = nil')
    o.lua("for _, p in ipairs(sbo.HELP_BATCHES[1].pages) do sbo.cfg.helpSaved[p] = true end")
    eq(o.ev("(sbo.helpNextBatch())"), "casting and spell cost", "batch 1 read: batch 2 is next")
    o.lua("for i = 2, #sbo.HELP_BATCHES do for _, p in ipairs(sbo.HELP_BATCHES[i].pages) do sbo.cfg.helpSaved[p] = true end end; sbo.cfg.helpLinked = { '1347', '9001' }")
    eq(o.ev("(sbo.helpNextBatch())"), None, "then done: links aren't followed on their own")


@test
def death_saves_the_fight():
    o = Oven()
    eq(o.ev("sbo.cfg.recWindow"), 3000, "keeps about an hour of hunting")
    o.lua("SAVED = {}; sbo.windowSave = function(why) SAVED[#SAVED + 1] = why return 1 end")
    o.feed("The world goes black as a shifting shadow crushes the life from you, and tears your head from your body.")
    o.feed("Your disembodied soul rises from your ravaged corpse.")
    o.lua("runTimers()")
    eq(list(o.ev("SAVED").values()), ["you died"], "saved the moment you die, not after the maze")


@test
def ship_prompt():
    import re as _re
    o = Oven()
    p = o.ev('sbo.parsePrompt("[Mail](120hull --dir ANCHOR --wind 452, 1210) ")')
    S = p.ship
    eq((S.hull, S.dir, S.state, S.wind, S.x, S.y), (120, "--", "ANCHOR", "--", 452, 1210), "the ship's prompt")
    eq(list(p.tags.values()), ["Mail"], "tags"); eq(p.rest, "", "nothing left over")
    o.set_gmcp("char.status", '{ state = "playing" }')
    eq(o.ev('sbo.inGame("[Mail](120hull --dir ANCHOR --wind 452, 1210) ")'), True, "aboard a ship is in the game")
    o.lua('''sbo.cfg.bar = true; sbo.cfg.maxes = { hp = 300, sp = 700, st = 460 }
      sbo.bar = { rawEcho = function(self, h) BAR = h end }
      gmcp.char.vitals = { hp = 280, sp = 650, st = 400 }
      sbo.lastPromptText = "[Mail](96hull --dir ANCHOR --wind 452, 1210) "''')
    o.feed("Hull Strength:        120/120")
    o.lua("sbo.drawBar()")
    plain = _re.sub("<[^>]+>", "", o.ev("BAR") or "")
    assert "SHIP" in plain and "96/120" in plain and "anchored" in plain and "452,1210" in plain, plain
    assert plain.find("ST ") < plain.find("SHIP"), f"right after your pools, where the mount goes: {plain}"
    assert "(96hull" not in plain, f"not the raw text: {plain}"


@test
def quest_timers():
    import re as _re, time as _time
    o = Oven()
    lines = open(fixture("quest_login_daily.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    o.lua('sbo.cfg.promptPattern = "<%d+hp"')
    o.feed(*lines)
    o.feed("<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    left = o.ev("sbo.quests['3519'].deadline") - int(_time.time())
    assert abs(left - 1984 * 15) <= 5, f"1984 Alyrian minutes = 8h16m: {left}s"
    # GMCP: quest_info.timer is the deadline; -1 is none
    now = int(_time.time())
    o.lua(f"""gmcp.char = {{ quests = {{
        q52 = {{ quest_info = {{ vnum = 52, name = "Jail Time", completed = false, abandoned = false, timer = {now + 40 * 60} }}, goals = {{}} }},
        q60 = {{ quest_info = {{ vnum = 60, name = "Untimed", completed = false, abandoned = false, timer = -1 }}, goals = {{}} }} }} }}
      sbo.onGmcpQuests()""")
    eq(o.ev("sbo.quests['52'].deadline"), now + 40 * 60, "from GMCP")
    eq(o.ev("sbo.quests['60'].deadline"), None, "no limit")
    # the bar: only the soonest
    o.lua("""sbo.bar = { rawEcho = function(self, h) BAR = h end }
             sbo.lastPromptText = "[Mail]<270hp 501sp 401st>"; sbo.drawBar()""")
    plain = _re.sub("<[^>]+>", "", o.ev("BAR") or "")
    top = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "quest 40m" in top or "quest 39m" in top, top
    assert "8h" not in top, f"just the soonest: {top}"
    assert "quest" not in plain, f"on the top bar, not the prompt bar: {plain}"
    # the panel: each pinned quest's time
    o.lua("sbo.cfg.questPins = { ['52'] = true, ['3519'] = true }")
    card = o.lua("local h = sbo.questCardHtml('3519', sbo.quests['3519']); return table.concat(h, '\\n')")
    assert "8h1" in _re.sub("<[^>]+>", "", card) and "left" in card, card
    # turned in: no more timer
    o.lua("sbo.quests['52'].active = false")
    o.lua("sbo.drawBar()")
    top = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "quest 8h" in top, f"the next soonest: {top}"


@test
def quest_time_up():
    import time as _time
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end; sbo.notifyQuest = function(m) SAYS[#SAYS+1] = m end
      SENT = {}
      REPLY = { "                   Quest #3390 : Cooking Spaghetti and Pesto (  9/10  complete).", "A total of [1] quests." }
      send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c); if c == "quest info" then for _, l in ipairs(REPLY) do line = l; sbo.onLine() end end; line = "<281hp 696sp 457st>"; sbo.onLine() end''')
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.feed("<281hp 696sp 457st>")
    now = int(_time.time())
    o.lua(f"""sbo.quests['3519'] = {{ name = 'Daily Quest - Feeding Hungry Mouths', active = true, total = 1, done = 0, deadline = {now - 5} }}
      sbo.quests['3390'] = {{ name = 'Cooking Spaghetti and Pesto', active = true, total = 10, done = 9 }}
      sbo.cfg.questPins = {{ ['3519'] = true, ['3390'] = true }}""")
    o.lua("""
      sbo.drawQuestTracker()
      assert(sbo.questHudSize.quests == 1 and #sbo.questCardLayout == 1)
      assert(sbo.quests['3519'] and sbo.cfg.questPins['3519'])
      sbo.cfg.questPins['3390'] = nil
      sbo.drawQuestTracker()
      assert(not sbo.questHudSize and #sbo.questCardLayout == 0)
      sbo.cfg.questPins['3390'] = true
      local expired = sbo.quests['3519'].deadline
      sbo.quests['3519'].deadline = os.time() + 300
      sbo.drawQuestTracker()
      assert(sbo.questHudSize.quests == 2 and #sbo.questCardLayout == 2)
      sbo.quests['3519'].deadline = expired
    """)
    o.lua("sbo.questTimeUpCheck(); runTimers()")
    eq(list(o.ev("SENT").values()), ["quest info"], "time's up: the quest log checked")
    eq(sorted(o.ev("sbo.cfg.questPins").keys()), ["3390"], "gone from the log: off the panel")
    assert any("no longer in your quest log" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    o.lua("SENT = {}; sbo.questTimeUpCheck(); runTimers()")
    eq(len(o.ev("SENT")), 0, "asked once")


@test
def tabs_auto_off():
    o = Oven()
    o.lua('''sbo.cfg.window = true
      function FRONT() local f = {} for _, k in ipairs({ "view", "help", "log", "chat" }) do if WIDGETS["ovenTabs4Page_" .. k].shown then f[#f + 1] = k end end return table.concat(f, ",") end
      sbo.viewAdd({ lines = { { { "white", "an item" } } }, links = {} })
      sbo.command("tabs auto off")''')
    eq(o.ev("sbo.cfg.tabAuto"), False, "setting saved")
    o.lua('sbo.showHelp("classes", { "[1065 ] CLASSES", "Character classes" })')
    eq(o.ev("FRONT()"), "view", "a help page doesn't take the window")
    eq(o.ev("WIDGETS.ovenTabs4_help.text"), "<center>Help •</center>", "the Help tab is marked")
    assert "(in window)" in o.ev("CREATED[#CREATED]"), "the page was still drawn in its tab"
    o.lua('sbo.command("tab help")')
    eq((o.ev("FRONT()"), o.ev("WIDGETS.ovenTabs4_help.text")), ("help", "<center>Help</center>"), "looking clears the mark")
    o.lua('sbo.viewAdd({ lines = { { { "white", "another" } } }, links = {} })')
    eq((o.ev("FRONT()"), o.ev("WIDGETS.ovenTabs4_view.text")), ("help", "<center>Inspector •</center>"), "an item while reading help")
    o.lua('sbo.command("kills")')
    eq(o.ev("FRONT()"), "log", "sbo kills, typed, still switches")
    o.lua('sbo.command("tabs auto on"); sbo.showHelp("x", { "[1 ] X" })')
    eq(o.ev("FRONT()"), "help", "auto on again")


@test
def help_both_places():
    o = Oven()
    def ask(setting):
        o.lua(f'''sbo.command("helpwindow {setting}"); MAIN = {{}}; sbo.onSend(nil, "help classes")
          sbo.cap.decho = {{ "<192,192,192>[1065 ] CLASSES", "<192,192,192>Character classes in Alyria" }}
          sbo.cap.plain = {{ "[1065 ] CLASSES", "Character classes in Alyria" }}
          sbo.finish("prompt"); runTimers()''')
        return "".join(o.ev("MAIN").values())
    o.lua('''sbo.cfg.window = true; MAIN = {}
      decho = function(w, t) if t == nil then t = w; w = "main" end if w == "main" then MAIN[#MAIN+1] = t end end
      cecho = decho''')
    main = ask("both")   # still accepted: same as sbo mirror help on
    assert "Character classes" in main and "→ help window" not in main, f"both: {main}"
    assert "Character classes" in o.ev("WIDGETS[sbo.helpPg.prefix .. sbo.helpPg.flip .. 'Label'].html"), "both: and in the Help tab"
    main = ask("on")
    assert "Character classes" not in main and "→ help window" in main, f"on: {main}"
    o.lua('sbo.command("mirror help on")'); main = ask("on")
    assert "→ help window" in main, "helpwindow on turns help mirroring off"
    o.lua('sbo.command("mirror help on"); MAIN = {}')
    o.lua('''sbo.onSend(nil, "help x"); sbo.cap.decho = { "<1,1,1>[1 ] X", "<1,1,1>a help line" }; sbo.cap.plain = { "[1 ] X", "a help line" }
             sbo.finish("prompt"); runTimers()''')
    assert "a help line" in "".join(o.ev("MAIN").values()), "sbo mirror help on"


@test
def mirror_tabs():
    o = Oven()
    o.lua('''sbo.cfg.window = true; sbo.cfg.promptPattern = "<%d+hp"; MAIN = {}
      local function keep(w, t) if t == nil then t = w; w = "main" end if w == "main" then MAIN[#MAIN+1] = t end end
      decho = keep; cecho = keep; echo = keep
      sbo.viewAdd({ lines = { { { "white", "x" } } }, links = {} })''')
    eq(dict(o.ev("sbo.cfg.mirror").items()), {"view": True, "help": False, "log": False, "chat": True}, "defaults")
    # log
    o.lua('MAIN = {}; sbo.command("session")')
    assert "Session" not in "".join(o.ev("MAIN").values()), "log off: session only in the Log tab"
    o.lua('sbo.command("mirror log on"); MAIN = {}; sbo.command("session")')
    assert "Session" in "".join(o.ev("MAIN").values()), "log on: session on the main screen too"
    assert "Session" in o.ev("WIDGETS[sbo.logPg.prefix .. sbo.logPg.flip .. 'Label'].html"), "...and in the Log tab"
    # inspector: a score through the capture
    def score():
        o.lua('''MAIN = {}; sbo.onSend(nil, "eq")
          sbo.cap.plain = { "You are using:", "<worn on head>       a cap (new)", "<worn on neck>       nothing" }
          sbo.cap.decho = sbo.cap.plain; sbo.finish("prompt"); runTimers()''')
        return "".join(o.ev("MAIN").values())
    assert "cap" in score(), "inspector on: layout on the main screen"
    o.lua('sbo.command("mirror inspector off")')
    assert "cap" not in score(), "inspector off: only in the window"
    # (eq is your character's: its page is in the Character tab)
    assert "cap" in o.ev("WIDGETS[sbo.charPg.prefix .. sbo.charPg.flip .. 'Label'].html"), "...which still has it"
    # chat
    o.lua('DELETED_LINES = 0; deleteLine = function() DELETED_LINES = DELETED_LINES + 1 end')
    o.feed("[CLAN] Moss: 'hi'")
    eq(o.ev("DELETED_LINES"), 0, "chat on: stays on the main screen")
    o.lua('sbo.command("mirror chat off")')
    o.feed("[CLAN] Moss: 'hi again'", "Moss waves.")
    eq(o.ev("DELETED_LINES"), 1, "chat off: chat taken off the main screen, other lines kept")
    o.feed("[Mail]<270hp 550sp 401st>")
    eq([dict(x.items())["msg"] for x in o.ev("sbo.chat.lines").values()], ["hi", "hi again"], "both in the Chat tab")
    # per channel: CLAN to the Chat tab only, tells still on the main screen
    o.lua("""BOLD = 0; DINGS = {}; selectSection = function(start, length) TELL_HEADER = (REPLACED or line):sub(start+1, start+length); return true end
      replace = function(text) REPLACED = text end
      playSoundFile = function(sound) DINGS[#DINGS+1] = sound.name end
      setBold = function(on) if on then BOLD = BOLD + 1; HIGHLIGHTED = TELL_HEADER end end
      setFgColor = function() end; resetFormat = function() end""")
    o.lua('sbo.command("chat show all"); DELETED_LINES = 0; sbo.command("chat hide clan")')
    o.feed("[CLAN] Moss: 'clan only'", "Wren tells you 'still here'")
    eq(o.ev("DELETED_LINES"), 1, "CLAN hidden, the tell shown")
    eq((o.ev("BOLD"), o.ev("HIGHLIGHTED")), (1, "Wren:"), "highlight the compact sender label")
    eq(o.ev("#DINGS"), 1, "one ding for the incoming tell")
    assert o.ev("DINGS[1]").endswith("/Oven/tell.wav")
    eq(o.ev("sbo.cfg.chatHide.CLAN"), True, "kept")
    o.feed("[Mail]<270hp 550sp 401st>")
    o.lua('sbo.command("chat hide all"); sbo.command("chat show tells"); DELETED_LINES = 0')
    o.feed("[CLAN] Moss: 'x'", "Wren tells you 'y'")
    eq((o.ev("DELETED_LINES"), o.ev("sbo.cfg.mirror.chat")), (1, None), "all hidden, then tells shown: CLAN stays hidden")
    o.feed("[Mail]<270hp 550sp 401st>")
    # the history: kept in oven.db, back in the tab when Mudlet opens again; clear empties the tab, not the history
    n = o.ev("#sbo.chat.lines")
    o.lua("sbo.chat.lines = {}; sbo.chatLoad()")
    eq(o.ev("#sbo.chat.lines"), n, "reloaded from the history")
    eq(dict(o.ev("sbo.chat.lines[#sbo.chat.lines]").items())["msg"], "y", "in order, newest last")
    o.lua('sbo.command("chat clear"); sbo.chat.lines = {}; sbo.chatLoad()')
    eq(o.ev("#sbo.chat.lines"), 0, "cleared stays cleared")
    eq(o.ev("sbo.dbRow('SELECT COUNT(*) AS n FROM chat_log').n"), n, "the history itself is kept")
    o.lua('sbo.command("mirror bogus on")')


GAME = r'''
  SENT = {}
  local function item(n, kind) return { "Item '" .. n .. "' is type " .. kind .. ", alignment 0, made of steel (in (new) condition),",
    "has keywords 'x'.", "This item weighs 1 stones and 0 pebbles, and is valued at 10 gold." } end
  REPLY = {
    ["inventory"] = { " You are carrying:", "     a sword (new)", "(  2) a lime green vial (new)", "     a bag (new)",
                      "A total of 4 items weighing 2 stones, 0 pebbles (0pb gold weight)" },
    ['look "a sword"'] = item("a sword", "weapon"),
    ['look "a lime green vial"'] = item("a lime green vial", "potion"),
    ['look "a bag"'] = item("a bag", "container"),
    ['look in "a bag"'] = { "A bag contains:", "     a ring (new)", "     a cloak (new)", "A total of 2 (30 max) items weighing 0 st, 5 pbs (5 sts, 0 pbs max)." },
  }
  if INSIDE_OK then
    REPLY['look "a ring" in "a bag"'] = item("a ring", "jewelry")
    REPLY['look "a cloak" in "a bag"'] = item("a cloak", "armor")
  end
  send = function(c)
    SENT[#SENT + 1] = c
    sbo.onSend(nil, c)
    -- the game answers at once (the tests' timers all fire together, so a later reply would be too late)
    local r = REPLY[c] or { "You don't see that here." }
    for _, l in ipairs(r) do line = l; sbo.onLine() end
    line = "<270hp 550sp 401st>"; sbo.onLine()
  end
'''


@test
def learn_inventory_and_containers():
    for inside_ok in (True, False):
        o = Oven()
        o.lua(f'sbo.cfg.promptPattern = "<%d+hp"; INSIDE_OK = {"true" if inside_ok else "false"}; SAYS = {{}}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
        o.lua(GAME)
        o.lua('sbo.items["a sword"] = nil; sbo.command("learn inv"); runTimers()')
        sent = list(o.ev("SENT").values())
        known = [n for n in ("a sword", "a lime green vial", "a bag", "a ring", "a cloak") if o.ev(f'sbo.items["{n}"] ~= nil')]
        says = list(o.ev("SAYS").values())
        if inside_ok:
            eq(known, ["a sword", "a lime green vial", "a bag", "a ring", "a cloak"], "everything carried and in the bag")
            assert 'look "a cloak" in "a bag"' in sent, sent
        else:
            eq(known, ["a sword", "a lime green vial", "a bag"], "carried items; the bag's can't be looked at")
            assert 'look "a cloak" in "a bag"' not in sent, f"stops after the first refusal: {sent}"
            assert any("inside a container" in m for m in says), says
        eq(sent[0], "inventory", "starts from the inventory")
        eq(sent[-1], "inventory", "shows the inventory at the end")
        assert any("learned" in m for m in says), says
    # nothing new the second time
    o.lua('SENT = {}; sbo.command("learn inv"); runTimers()')
    assert not any(c.startswith('look "a sword"') for c in o.ev("SENT").values()), "known items aren't looked at again"


@test
def pickup_looks_quietly():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(GAME)
    o.set_gmcp("char.status", '{ state = "playing", position = "standing", enemy = "_empty" }')
    o.lua('sbo.items["a sword"] = nil; sbo.items["a bag"] = nil')
    o.feed("You take a sword from the corpse of a goblin.", "You get 12 gold coins from the corpse of a goblin.",
           "You take note of the directions on a weatherbeaten signpost near Lasler, and head north.",
           "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    sent = list(o.ev("SENT").values())
    eq(sent, ['look "a sword"'], "the new item is looked at, the gold and the signpost aren't")
    assert not any("signpost" in r["item"] for r in o.rows("SELECT item FROM loot")), "a signpost isn't loot"
    assert o.ev('sbo.items["a sword"] ~= nil'), "and remembered"
    assert not any("looking at" in m for m in o.ev("SAYS").values()), "quietly"
    # mid-fight: waits for the fight to end
    o.lua('SENT = {}; sbo.fights = { x = { key = "x" } }')
    o.feed("You get a bag.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(len(o.ev("SENT")), 0, "not during a fight")
    o.lua('sbo.fights = {}')
    o.feed("<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ['look "a bag"'], "after it")
    # known items aren't looked at again; others' pickups aren't ours; off is off
    o.lua('SENT = {}')
    o.feed("You get a sword.", "Moss gets a lime green vial.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(len(o.ev("SENT")), 0, "known, or someone else's")
    o.lua('sbo.command("pickup look off"); sbo.items["a lime green vial"] = nil')
    o.feed("You get 2 of a lime green vial.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(len(o.ev("SENT")), 0, "switched off")
    o.lua('sbo.command("pickup look on")')
    o.feed("You get 2 of a lime green vial.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ['look "a lime green vial"'], "a stack is looked at by its name")
    # not before you're playing
    o.lua('SENT = {}; sbo.items["a ring"] = nil')
    o.set_gmcp("char.status", '{ state = "login" }')
    o.feed("You get a ring.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(len(o.ev("SENT")), 0, "never before you're in the game")
    # an upgrade says so
    o.lua('''SAYS = {}
      sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { torso = 10 }
      local function it(n, str) return { name = n, worn = "on body", level = 1, affects = { { "accuracy", tostring(str) } }, ar = 1, raw = {} } end
      sbo.remember(it("a worn vest", 1)); sbo.remember(it("a fine vest", 9)); sbo.remember(it("a poor vest", 0))
      sbo.eqNames = { "a worn vest" }
      sbo.pickupVerdict(sbo.items["a fine vest"]); sbo.pickupVerdict(sbo.items["a poor vest"])''')
    says = list(o.ev("SAYS").values())
    eq(len(says), 1, f"only the upgrade is mentioned: {says}")
    assert "a fine vest" in says[0] and "a worn vest" in says[0], says


MAP_GAME = r"""
  -- a town (area 2: rooms 1-3), the wilds (area 1: 100-250, signposts at 120, 150 and 250), Rune (area 3: 251-255)
  EXITS, AREA = {}, {}
  local function link(a, b) EXITS[a] = EXITS[a] or {}; EXITS[b] = EXITS[b] or {}; EXITS[a].e = b; EXITS[b].w = a end
  local chain = { 1, 2, 3 }
  for i = 100, 255 do chain[#chain + 1] = i end
  SIGNS = { [120] = true, [150] = true, [250] = true }
  for i = 1, #chain - 1 do link(chain[i], chain[i + 1]) end
  for _, id in ipairs(chain) do AREA[id] = id <= 3 and 2 or (id <= 250 and 1 or 3) end
  roomExists = function(id) return AREA[tonumber(id)] ~= nil end
  getRoomArea = function(id) return AREA[tonumber(id)] end
  getRoomName = function(id) return id == 250 and "Runic Highway" or ("Room " .. tostring(id)) end
  getRoomAreaName = function(a) return a == 3 and "Towne of Rune" or ("Area " .. tostring(a)) end
  centerview = function() end; highlightRoom = function() end; unHighlightRoom = function() end
  -- (this map's wilds are area 1, rooms 100-250 - the game's are numbered from 1,000,000: for the trips' "out of a
  -- place into another" rule)
  sbo.wildAreas = { [1] = true }
  MAPSTUB(EXITS)
  HERE = 1
  local function at(id)
    HERE = id
    gmcp.room = gmcp.room or {}
    gmcp.room.info = { num = tostring(id), wilds = (AREA[id] == 1) and "true" or "false" }
    sbo.onRoom()
  end
  AT = at
  SENT, OUTBOX = {}, {}
  send = function(c) SENT[#SENT + 1] = c; OUTBOX[#OUTBOX + 1] = c end
  local function lines(...) for _, l in ipairs({ ... }) do line = l; sbo.onLine() end end
  LINES = lines
  -- the timers waiting now (not ones they start), like time passing once
  local function tick()
    local snap, fired = {}, false
    for id, t in pairs(timers) do snap[id] = t end
    for id, t in pairs(snap) do if timers[id] then timers[id] = nil; t[2](); fired = true end end
    return fired
  end
  PUMP = function()
    repeat PUMP1() until not tick() and #OUTBOX == 0
  end
  PUMP1 = function()
    while #OUTBOX > 0 do
      local c = table.remove(OUTBOX, 1)
      sbo.onSend(nil, c)
      if EXITS[HERE] and EXITS[HERE][c] then at(EXITS[HERE][c]); lines("<270hp 550sp 401st>")
      elseif c == "run rune" and RUN_HOOK and RUN_HOOK() then
        -- (a test's own handling of this run)
      elseif c == "run rune" then
        if AREA[HERE] ~= 1 then lines("That only works in the wilds!", "<270hp 550sp 401st>")
        elseif not SIGNS[HERE] then lines("You need a signpost to run from.", "<270hp 550sp 401st>")
        else
          lines("You start running.", "<270hp 550sp 401st>")
          at(200); lines("You take note of the directions on a weatherbeaten signpost near Townton, and head east.", "You run eastward.", "<270hp 550sp 401st>")
          at(250); lines("You run eastward.", "     A weatherbeaten signpost is firmly planted here.", "You stop running.",
                         "Your travel abruptly comes to a halt.", "<270hp 550sp 401st>")
        end
      elseif c == "look signpost" then
        lines("You focus your powers of observation on a weatherbeaten signpost on the road:",
              "Item 'a weatherbeaten signpost on the road' is type roadsign, alignment 0, made of wood (in (new) condition),",
              "has keywords 'weatherbeaten signpost roadsign sign post Sepharia'.",
              "* rune is east.", "* townton is west.", "A weatherbeaten signpost is firmly planted here.", "<270hp 550sp 401st>")
      else lines("Huh?", "<270hp 550sp 401st>") end
    end
  end
"""


@test
def signpost_runs():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.map = true; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(MAP_GAME)
    o.set_gmcp("char.status", '{ state = "playing" }')
    # look at a signpost: the run names
    o.lua('AT(120)')
    o.feed("You focus your powers of observation on a weatherbeaten signpost outside Townton's south gate:",
           "Item 'a weatherbeaten signpost outside Townton's south gate' is type roadsign, alignment 0, made of wood (in (new) condition),",
           "has keywords 'weatherbeaten signpost roadsign sign post Sepharia'.",
           "This level 1 item has the attributes: durable nodecay magic-resistant no-equipment-index none",
           "* rune is east.", "* towerofart is east.", "* townton is west.",
           "A weatherbeaten signpost is firmly planted here.", "<270hp 550sp 401st>")
    eq(sorted(o.ev("sbo.runData().names").keys()), ["rune", "towerofart", "townton"], "names from the signpost")
    # the user runs: Oven learns where it ends
    o.lua('SENT = {}; OUTBOX = { "run rune" }; PUMP()')
    eq(o.ev("sbo.runData().ends.rune"), 250, "the run's end is learned")
    assert not o.ev("sbo.runData().ends.towerofart"), "not one that wasn't run"
    # a long walk now uses it: to the signpost, run, the last few steps
    o.lua('AT(1); SENT = {}; sbo.mapWalkTo(255); sbo.goAnswer("y"); PUMP()')
    eq(list(o.ev("SENT").values()), ["e"] * 23 + ["run rune"] + ["e"] * 5, "walk to the signpost, run, walk")
    eq(o.ev("HERE"), 255, "arrived")
    assert any("walk arrived" in m for m in o.ev("SAYS").values())
    # a short one doesn't
    o.lua('AT(1); SENT = {}; sbo.mapWalkTo(110); sbo.goAnswer("y"); PUMP()')
    assert "run rune" not in list(o.ev("SENT").values()), "short walks stay on foot"
    # sbo run <name>: goes to where that run ends
    o.lua('AT(140); SENT = {}; sbo.command("run rune"); sbo.goAnswer("y"); PUMP()')
    eq(o.ev("HERE"), 250, "sbo run rune: to the signpost, then the run")
    eq(list(o.ev("SENT").values())[0], "w", "back to the signpost first")
    # the game refuses: walks instead
    # the game refuses: planned again from there - shown and asked (it may be a long walk now), the run left out
    o.lua('SIGNS[120] = nil; AT(2); SENT = {}; sbo.mapWalkTo(255); sbo.goAnswer("y"); PUMP()')
    assert any("planning again from here" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    eq(o.ev("sbo.goAsk ~= nil"), True, "asked first")
    o.lua('sbo.goAnswer("y"); PUMP()')
    eq(o.ev("HERE"), 255, "then walked")
    o.lua('sbo.command("signposts")')


@test
def mounted_run():
    # on a mount the game says "traveling", not "running" (recorded 2026-11-13: Oven took the run
    # for failed after 6 seconds, and its first step on foot halted the gryphon)
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.map = true; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(MAP_GAME)
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.lua("""
      RUN_HOOK = function()
        if not SIGNS[HERE] then return false end
        LINES("You start traveling with a winged gryphon.", "<270hp 550sp 401st>")
        STEP = 0
        return true
      end
      -- the gryphon moves on a room each time timers tick (a second or so in the game)
      local tick = 0
      MOVE = function()
        if not STEP then return end
        STEP = STEP + 1
        if STEP == 1 then AT(200); LINES("You take note of the directions on a weatherbeaten signpost near Townton, and head east.", "You travel eastward on a winged gryphon.", "<270hp 550sp 401st>")
        elseif STEP == 2 then AT(250); LINES("You travel eastward on a winged gryphon.", "     A weatherbeaten signpost is firmly planted here.", "Your travel abruptly comes to a halt.", "<270hp 550sp 401st>"); STEP = nil end
      end
      sbo.dbx("INSERT OR REPLACE INTO signposts (room, sign, dests, exact, last) VALUES (120, 'a post', 'rune=east', 1, 1)")
    """)
    o.lua("AT(120); SENT = {}; sbo.mapWalkTo(255); local A = sbo.goAsk; sbo.goAsk = nil; sbo.tripStart(A.id); PUMP1()")
    eq(list(o.ev("SENT").values()), ["run rune"], "runs from the signpost")
    # the run's 6-second check fires while the gryphon is still going
    o.lua("for id, t in pairs(timers) do if t[1] == 6 then timers[id] = nil; t[2]() end end")
    eq(o.ev("sbo.running and sbo.running.started"), True, "still running: the start was seen")
    o.lua("MOVE(); MOVE(); PUMP()")
    eq(o.ev("HERE"), 255, "arrived")
    assert not any("walking instead" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    eq(o.ev("sbo.runData().ends.rune"), 250, "the end is learned from a mounted run too")


@test
def run_stops_at_a_signpost_on_the_way():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.map = true; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(MAP_GAME)
    o.set_gmcp("char.status", '{ state = "playing" }')
    # the game halts the run at the signpost at 150 (a junction) the first time
    o.lua("""
      SIGNS[150] = true
      HALTED = false
      RUN_HOOK = function()
        if HALTED or not SIGNS[HERE] then return false end
        HALTED = true
        LINES("You start running.", "<270hp 550sp 401st>")
        AT(150); LINES("You run eastward.", "     A weatherbeaten signpost is firmly planted here.", "You stop running.", "<270hp 550sp 401st>")
        return true
      end
      sbo.dbx("INSERT OR REPLACE INTO signposts (room, sign, dests, exact, last) VALUES (120, 'a post', 'rune=east', 1, 1)")
    """)
    o.lua('AT(1); SENT = {}; sbo.mapWalkTo(255); sbo.goAnswer("y"); PUMP()')
    sent = list(o.ev("SENT").values())
    eq(sent.count("run rune"), 2, f"ran on from the signpost on the way: {sent}")
    eq(o.ev("HERE"), 255, "arrived")
    eq(o.ev("sbo.runData().ends.rune"), 250, "the end is the real end, not the junction")
    assert any("running on" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # ends saved by an older Oven (maybe junctions) are forgotten once, then learned again
    o.lua("sbo.cfg.runs = { names = { rune = {} }, ends = { rune = 150 } }")
    eq(o.ev("sbo.runData().ends.rune"), None, "old ends forgotten")
    o.lua("sbo.runData().ends.rune = 250")
    eq(o.ev("sbo.runData().ends.rune"), 250, "only once")


@test
def interrupted_run_asks_before_taking_an_alternate_route():
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; LOGS = {}
      sbo.log = function(m) LOGS[#LOGS+1] = m end
      sbo.recallToAsk = function() return false end
      sbo.allGates = function() return {} end
      MAPSTUB({ [3324605] = {}, [44168] = {} })
      sbo.placeKey = function() return "Alyria" end
      getRoomName = function(id) return tostring(id) end
      sbo.mapRoom = 3324605
      sbo.planTrip = function(here, targets, used)
        assert(here == 3324605 and targets[1] == 44168)
        assert(used["interrupted run:newkolvir"])
        if ALTERNATE then return { legs = {{kind = "walk", from = here, to = 44168, n = 30}}, cost = 30 } end
      end
      function STOP_RUN()
        sbo.lastRoute = { target = 44168, route = {}, done = {} }
        sbo.trip = { target = 44168, targets = {44168}, used = {}, legs = 0,
          approval = { gold = 0, legs = {} } }
        sbo.running = { name = "newkolvir", target = 3881069, started = true, ours = true, trip = sbo.trip }
      end
      ALTERNATE = true; STOP_RUN()""")
    o.feed("A signpost indicating that everything to the east is CPK is here.", "You stop running.",
           "Your travel abruptly comes to a halt.", "<1722hp 1917sp 1057st>")
    o.lua("runTimers()")
    eq(o.ev("sbo.lastRoute.status"), "Awaiting confirmation", "must ask before walking")
    eq(o.ev("sbo.goAsk.id[1]"), 44168, "kept the destination")
    eq(o.ev("sbo.runData().ends.newkolvir"), None, "did not learn a false endpoint")
    o.lua("""sbo.legStart = function(leg) NEXT_LEG = leg end
      sbo.goAnswer("y"); runTimers()""")
    eq(o.ev("NEXT_LEG.to"), 44168, "the accepted route continues to the destination")
    o.lua("ALTERNATE = false; STOP_RUN(); sbo.runStopped(false); runTimers()")
    eq(o.ev("sbo.lastRoute.status"), "Stopped", "no alternate route")
    eq(o.ev("sbo.lastRoute.target"), 44168, "still available to resume")


@test
def signpost_learning():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.map = true; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(MAP_GAME)
    o.set_gmcp("char.status", '{ state = "playing" }')
    # 0.48 and before logged "You take note…" as loot: it moves to the signposts
    o.lua('''sbo.dbx("INSERT INTO loot (t, who, item, n, room) VALUES (1, 'you', 'note of the directions on a weatherbeaten signpost near Townton, and head east', 1, 130)")
      sbo.dbClose(); sbo.dbOpen()''')
    eq(o.rows("SELECT COUNT(*) AS n FROM loot")[0]["n"], 0, "the old 'You take note…' rows are cleared")
    # standing at a signpost Oven hasn't read: it looks, quietly
    o.lua('AT(150); SENT = {}')
    o.feed("Room 150", "     A weatherbeaten signpost is firmly planted here.", "<270hp 550sp 401st>")
    o.lua('PUMP(); runTimers(); PUMP()')
    eq(list(o.ev("SENT").values()), ["look signpost"], "looked at")
    sp = o.ev("sbo.signAt(150)")
    eq(sorted(sp.dests.keys()), ["rune", "townton"], "its runs, kept with the room")
    assert sp.exact
    o.lua('SENT = {}')
    o.feed("Room 150", "     A weatherbeaten signpost is firmly planted here.", "<270hp 550sp 401st>")
    o.lua('runTimers(); PUMP()')
    eq(len(o.ev("SENT")), 0, "read once")
    # a run whose end isn't known: to the town the target is in, then walk on - and its end is learned
    assert not o.ev("sbo.runData().ends.rune")
    o.lua('AT(1); SENT = {}; sbo.mapWalkTo(255); sbo.goAnswer("y"); PUMP()')
    eq(list(o.ev("SENT").values()), ["e"] * 53 + ["run rune"] + ["e"] * 5, "walk to the signpost, run to the town's name, walk")
    eq(o.ev("HERE"), 255, "arrived")
    eq(o.ev("sbo.runData().ends.rune"), 250, "and learned where it ends")
    assert not o.ev("sbo.signAt(200)"), "a signpost only noted in passing isn't kept"
    o.lua('sbo.command("signposts"); sbo.roomCardLines(150)')


@test
def shop_lists():
    shops = open(fixture("shop_list.txt"), encoding="utf-8").read().rstrip("\n").split("\n---\n")
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"
      roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end''')
    for room, (cmd, text) in zip((10515, 10557, 10636), (("sh li", shops[0]), ("shop list", shops[1]), ("sh i", shops[2]))):
        o.lua(f'sbo.mapRoom = {room}; sbo.onSend(nil, "{cmd}")')
        o.feed(*text.split("\n"), "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq([r["name"] for r in o.rows("SELECT name FROM shops ORDER BY room")],
       ["the Sushi Bar", "local potion shop", "Ganuk's Express Travels"], "the shops, by room")
    eq(o.rows("SELECT item, level, amount, cost FROM shop_items WHERE room = 10557 AND no = 13"),
       [{"item": "A potion of detect illusion", "level": 45, "amount": "No limit", "cost": 890}], "a row")
    eq(o.rows("SELECT COUNT(*) AS n FROM shop_items")[0]["n"], 13, "every item")
    # prices in another currency (the Van Pelt reward shop)
    o.lua('sbo.mapRoom = 10789; sbo.onSend(nil, "sh li")')
    o.feed(*shops[3].split("\n"), "<270hp 550sp 401st>")
    eq(o.rows("SELECT item, cost, currency FROM shop_items WHERE room = 10789 AND no = 4"),
       [{"item": "A voucher for a Skiff ship", "cost": 2, "currency": "rewardunits"}], "reward units")
    eq(o.rows("SELECT COUNT(*) AS n FROM shop_items WHERE room = 10789")[0]["n"], 4, "all of them")
    eq(o.rows("SELECT DISTINCT currency FROM shop_items WHERE room = 10515"), [{"currency": "gold"}], "gold as before")
    out = o.lua('local out = sbo.shopLines(80, "voucher"); local s = {} for _, r in ipairs(out) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = "\\n" end; return table.concat(s)')
    assert "rewardunits" in out, out
    out2 = o.lua('local out = sbo.shopLines(80, "item tuna"); local s = {} for _, r in ipairs(out) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end end; return table.concat(s)')
    assert "A tuna roll" in out2, f"'item' in front is ignored: {out2}"
    # stock changes: the list replaces what that shop had
    o.lua('sbo.mapRoom = 10515')
    o.feed("Welcome to the Sushi Bar!", "No.  Item Name                                    Level Amount       Cost",
           "     1) A tuna roll                                  10    998          [        260 gold]", "<270hp 550sp 401st>")
    eq(o.rows("SELECT item, cost FROM shop_items WHERE room = 10515"), [{"item": "A tuna roll", "cost": 260}], "restocked")
    # where to buy
    out = o.lua('local out, links = sbo.shopLines(80, "potion of cure"); local s = {} for _, r in ipairs(out) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = "\\n" end; return table.concat(s), #links')
    text, nlinks = out
    assert "cure light wounds" in text and "cure serious wounds" in text and "local potion shop" in text, text
    assert text.index("cure light") < text.index("cure serious"), "cheapest first"
    eq(nlinks, 4, "a walk link and a mark link each")
    o.lua('sbo.command("shops"); sbo.command("shops token"); sbo.roomCardLines(10557)')


@test
def command_tree():
    o = Oven()
    o.lua('SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end; SENT = {}; send = function(c) SENT[#SENT+1] = c end')
    def says(cmd, typed=True):
        o.lua('SAYS = {}')
        o.L.globals().CMD = cmd
        o.lua('sbo.typedCommand(CMD)' if typed else 'sbo.command(CMD)')
        return " | ".join(o.ev("SAYS").values())
    # every command in the tree (and the menu, group lists, help all) runs
    for c in ["", "help all", "help eq", "help log", "config", "config bar", "version", "stop", "inspector", "log", "map", "quest", "chat"]:
        says(c)
    for e in o.ev("sbo.CMDS").values():
        if e.subs:
            says(e.name)
            for sub in e.subs.values():
                if not sub.listOnly:
                    r = says(e.name + " " + sub.name)
                    assert "failed" not in r, (e.name, sub.name, r)
    # short forms
    o.lua('sbo.cfg.barWidth = 10')
    says("conf bar.w 12")
    eq(o.ev("sbo.cfg.barWidth"), 12, "conf bar.w 12")
    says("config q.op 80")
    eq(o.ev("sbo.cfg.questHudOpacity"), 80, "config q.op 80")
    says("set eq.stats of")
    eq(o.ev("sbo.cfg.eqStats"), False, "set eq.stats of(f)")
    eq([(r["name"], r["value"], r["how"]) for r in o.rows("SELECT name, value, how FROM setting_log ORDER BY id DESC LIMIT 1")],
       [("eq.stats", "off", "typed")], "setting changes are logged, with how")
    says("off"); says("on")
    eq([r["value"] for r in o.rows("SELECT value FROM setting_log WHERE name = 'formatting' ORDER BY id")], ["off", "on"], "formatting too")
    assert "could be" in says("co"), "co: compare or config"
    assert "could be" in says("g"), "g: go or (0.51's) gear"
    assert "bar.session is" in says("config b.s"), "matched part by part: b.s = bar.session"
    assert "could be" in says("config e.s"), "e.s: eq.stats or eq.slots"
    r = says("config eq.stats")
    assert "eq.stats is off" in r, r
    assert "takes" in says("config eq.slots wide")
    # old commands still work, with a tip once a session
    r = says("eqstats on")
    assert "tip: that's sbo config eq.stats now" in r, r
    eq(o.ev("sbo.cfg.eqStats"), True, "old form works")
    assert "tip" not in says("eqstats off"), "the tip once"
    assert "tip" not in says("kills", typed=False), "not for Oven's own calls"
    # 0.51's names: still work, with a tip once
    r = says("gear items")
    assert "sbo gear is sbo eq now" in r, r
    r = says("ge up")
    assert "no command" not in r and "could be" not in r, f"0.51's short form ge up still works: {r}"
    o.lua('sbo.cfg.mirror.chat = true')
    says("config mirror.chat off")
    eq(o.ev("sbo.cfg.mirror.chat"), False, "an old setting name")
    says("config chat.mirror on")
    eq(o.ev("sbo.cfg.mirror.chat"), True, "the new one")
    assert "tip" in says("window clear"), "window clear -> inspector clear"
    assert "tip" in says("map panel off"), "an old map form"
    eq(o.ev("sbo.cfg.mapPanel"), False, "still works")
    # quest.hud
    says("config quest.hud off")
    eq(o.ev("sbo.cfg.questHud"), False, "quest HUD off")
    # stop
    o.lua('sbo.walk = { dirs = {"e"}, path = {2}, step = 1 }')
    assert "GO stopped" in says("stop")
    eq(o.ev("sbo.walk"), None, "walk cancelled")
    assert "nothing to stop" in says("st")
    # log clear asks first
    o.lua("sbo.dbx(\"INSERT INTO kills (t, key, name, n) VALUES (1, 'x', 'a rat', 1)\")")
    assert "again within 30 seconds" in says("log clear kills")
    eq(o.rows("SELECT COUNT(*) AS n FROM kills")[0]["n"], 1, "not yet")
    says("log cl k")
    eq(o.rows("SELECT COUNT(*) AS n FROM kills")[0]["n"], 0, "cleared on the second ask")
    # learn: worn, then carried
    o.lua('SENT = {}; sbo.eqNames = {}')
    says("eq learn")
    assert "inventory" in list(o.ev("SENT").values()), list(o.ev("SENT").values())
    # compare against
    o.lua('sbo.remember({ name = "a fine vest", worn = "on body", level = 1, affects = {}, raw = {} })')
    says("eq compare against fine vest")
    assert o.ev("sbo.pinned") is not None, "comparing against it"
    assert "no longer comparing" in says("e comp against")
    eq(o.ev("sbo.pinned"), None, "stopped")
    # version
    assert "v" + o.ev("sbo.version") in says("version")


@test
def shop_listed_on_arrival():
    sushi = open(fixture("shop_list.txt"), encoding="utf-8").read().split("\n---\n")[0].split("\n")
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; GAGGED = 0; deleteLine = function() GAGGED = GAGGED + 1 end; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    # as in a real session: the game's last status is from a fight hours ago
    o.set_gmcp("char.status", '{ state = "playing", position = "fighting", enemy = "_empty" }')
    o.L.globals().SUSHI = o.L.table_from(sushi)
    o.lua("""
      roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      centerview = function() end
      SENT = {}
      send = function(c)
        SENT[#SENT + 1] = c
        sbo.onSend(nil, c)
        if c == "shop list" then
          for _, l in ipairs(SUSHI) do line = l; sbo.onLine() end
          line = "<270hp 550sp 401st>"; sbo.onLine()
        end
      end
      function ARRIVE(id)
        gmcp.room = { info = { num = tostring(id), wilds = "false" } }
        sbo.onRoom()
        line = "Kasan's Sushi Bar"; sbo.onLine()
        line = "<270hp 550sp 401st>"; sbo.onLine()
        runTimers()
      end
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10515, 'kasan', 'Kasan stands here.', 'Shop', 1, 1)")
    """)
    o.feed("<270hp 550sp 401st>")          # playing: a status prompt seen
    o.lua("ARRIVE(10515)")
    eq(list(o.ev("SENT").values()), ["shop list"], "listed on arrival")
    assert any("new shop: the Sushi Bar · 5 items" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    eq(o.rows("SELECT COUNT(*) AS n FROM shop_items WHERE room = 10515")[0]["n"], 5, "and saved")
    assert o.ev("GAGGED") >= len([l for l in sushi if l.strip()]), "quietly: off the main screen"
    o.lua('getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end; getRoomExits = function() return {} end')
    col = o.lua('for _, r in ipairs(sbo.roomCardLines(10515)) do for _, g in ipairs(r) do if tostring(g[2]):find("^%$ ") then return g[1] .. "|" .. g[2] end end end')
    eq(col, "oven_slot|$ the Sushi Bar", "a shop with its stock: the usual $ line")
    # not again within the hour; not in a room without a shop
    o.lua("SENT = {}; ARRIVE(1); ARRIVE(10515)")
    eq(len(o.ev("SENT")), 0, "once; none elsewhere")
    # not while walking through, not when switched off
    o.lua("SENT = {}; sbo.shopTried = {}; sbo.dbx('DELETE FROM shops'); sbo.running = { name = 'rune', started = true }; ARRIVE(1); sbo.running = { name = 'rune', started = true }; ARRIVE(10515); sbo.running = nil")
    eq(len(o.ev("SENT")), 0, "not while running past")
    o.lua("sbo.command('config map.shoplist off'); sbo.shopTried = {}; ARRIVE(1); ARRIVE(10515)")
    eq(len(o.ev("SENT")), 0, "switched off")
    # typed: shown as the game sends it
    o.lua("GAGGED = 0; sbo.command('config map.shoplist on'); sbo.onSend(nil, 'sh li')")
    o.feed(*sushi, "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(o.ev("GAGGED"), 0, "a list you ask for stays on the screen")
    o.lua("SAYS = {}")
    o.feed(*sushi, "<270hp 550sp 401st>")
    assert not any("shop" in m for m in o.ev("SAYS").values()), "a known shop you list yourself: no line"
    # listed once: never again by itself, however long ago (your own lists keep it up to date)
    o.lua("SENT = {}; sbo.shopTried = {}; sbo.dbx('UPDATE shops SET last = 1'); sbo.shopCheckedRoom = nil; ARRIVE(1); ARRIVE(10515)")
    eq(len(o.ev("SENT")), 0, "a known shop isn't listed again")
    eq(o.ev("sbo.classify('shout hello')"), None, "shout isn't shop")
    eq(o.ev("(sbo.classify('read sign'))"), "item", "read sign is a look")
    eq(o.ev("(sbo.classify('read'))"), None, "read on its own isn't")
    # fighting: an enemy named just now, not a stale position
    eq(o.ev("sbo.fighting()"), False, "stale 'fighting' with no enemy")
    o.set_gmcp("char.status", '{ state = "playing", position = "fighting", enemy = "a rat", enemypct = 80 }')
    o.lua("sbo.onGmcpStatus()")
    eq(o.ev("sbo.fighting()"), True, "an enemy, just now")
    o.lua("sbo.live.statusAt = os.time() - 120")
    eq(o.ev("sbo.fighting()"), False, "an enemy named two minutes ago and nothing since")
    # in and straight out: both rooms' GMCP before any of their text - asked the moment it's a shop
    o.lua("""SENT = {}; sbo.shopTried = {}; sbo.dbx('DELETE FROM shops')
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10557, 'oldman', 'An old man eyes you greedily.', 'Shop', 1, 1)")
      local send0 = send; send = function(c) SENT[#SENT + 1] = c end
      gmcp.room = { info = { num = "10557" } }; sbo.onRoom()
      gmcp.room = { info = { num = "10556" } }; sbo.onRoom()
      send = send0""")
    eq(list(o.ev("SENT").values()), ["shop list"], "asked inside, before stepping out")
    assert any("shop list sent" in n for n in o.ev("sbo.autoNotes").values()), "noted"
    # a first visit: nothing known about the room until its text shows the keeper's [Shop] tag
    o.lua("""runTimers(); SENT = {}; sbo.shopTried = {}
      gmcp.room = { info = { num = "10690", name = "Thumper Van Pelt's Reward Emporium" } }; sbo.onRoom()
      for _, l in ipairs({ "",
          " Thumper Van Pelt's Reward Emporium                     -      [      -",
          "(-------------------------------------------------)     W <---(M)---> E",
          "                                                        -      -      -",
          "",
          "  All glittering gems, tokens and exotic weapons, the obsidian countertop",
          "here is covered in riches and wealth and beautiful, beautiful money.  ",
          "     A vast mural covers the northern wall.",
          "*[Shop] A tree-sized ogre stares at you passively, avoiding a fight.",
          "'You want be Legend, Pip?' Thumper Van Pelt asks. 'Or Duelist?'",
          "",
          "<270hp 550sp 401st>" }) do line = l; sbo.onLine() end
      runTimers()""")
    eq(list(o.ev("SENT").values()), ["shop list"], "asked once the keeper's tag is read")


@test
def own_errands_wait_for_idle():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.log = function() end')
    o.lua(GAME)
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.lua('sbo.items["a sword"] = nil; sbo.items["a bag"] = nil; SENT = {}')
    # you're typing: picked-up items wait
    o.lua('sbo.onSend(nil, "n")')
    o.feed("You get a sword.", "You get a bag.", "<270hp 550sp 401st>")
    o.L.execute("for id, t in pairs(timers) do if t[1] <= 0.5 then timers[id] = nil; t[2]() end end")
    eq(len(o.ev("SENT")), 0, "nothing while you're typing")
    # quiet for a couple of seconds: one at a time
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ['look "a sword"', 'look "a bag"'], "then each, in turn")
    # Oven's own commands aren't you typing
    o.lua('sbo.lastUserCmdAt = nil; sbo.sendOwn("look x", false)')
    eq(o.ev("sbo.lastUserCmdAt"), None, "its own command doesn't count")
    o.lua('sbo.onSend(nil, "look x")')
    assert o.ev("sbo.lastUserCmdAt") is not None, "the same command typed by you does"


@test
def shop_refuses_you():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; GAGGED = {}; deleteLine = function() GAGGED[#GAGGED + 1] = line end; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.set_gmcp("char.status", '{ state = "playing", level = 23 }')
    o.lua("""
      sbo.live.level = 23
      roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end
      getRoomExits = function() return {} end
      centerview = function() end
      SENT = {}
      send = function(c)
        SENT[#SENT + 1] = c
        sbo.onSend(nil, c)
        if c == "shop list" then
          line = "A Gnomish Travel attendant tells you 'Sorry, but I cannot sell my wares to someone of your level of experience.'"; sbo.onLine()
          line = "<270hp 550sp 401st>"; sbo.onLine()
        end
      end
      function ARRIVE(id)
        gmcp.room = { info = { num = tostring(id) } }
        sbo.onRoom()
        line = "The Gnomish Travel Corporation, Rune Bureau"; sbo.onLine()
        line = "<270hp 550sp 401st>"; sbo.onLine()
        runTimers()
      end
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (111125, 'gnome', 'A Gnomish Travel attendant is here.', 'Shop', 1, 1)")
    """)
    o.feed("<270hp 550sp 401st>")
    o.lua("ARRIVE(111125)")
    eq(list(o.ev("SENT").values()), ["shop list"], "asked")
    eq(o.rows("SELECT said, level FROM shop_refusals"), [{"said": "Sorry, but I cannot sell my wares to someone of your level of experience.", "level": 23}], "remembered, with your level")
    assert any("cannot sell my wares" in g for g in o.ev("GAGGED").values()), "Oven's own ask: the refusal kept off the screen"
    assert any("won't sell to you" in m for m in o.ev("SAYS").values()), "said once, as Oven's note"
    # same level: not asked again, even after the hour
    o.lua("SENT = {}; sbo.shopTried = {}; ARRIVE(1); ARRIVE(111125)")
    eq(len(o.ev("SENT")), 0, "not again at the same level")
    # a new level: once more
    o.lua("sbo.live.level = 24; sbo.shopTried = {}; ARRIVE(1); ARRIVE(111125)")
    eq(list(o.ev("SENT").values()), ["shop list"], "asked again at a new level")
    card = o.lua('local t = {} for _, r in ipairs(sbo.roomCardLines(111125)) do for _, g in ipairs(r) do t[#t+1] = tostring(g[2] or "") end end return table.concat(t)')
    assert "won't sell to you" in card, card
    col = o.lua('for _, r in ipairs(sbo.roomCardLines(111125)) do for _, g in ipairs(r) do if tostring(g[2]):find("^%$ ") then return g[1] end end end')
    eq(col, "oven_minus", "the shop's $ line in red: won't sell to you")
    o.lua('sbo.command("map shops")')
    # the same words from another shopkeeper (the wedding cleric at #10426)
    eq(o.ev("sbo.shopRefusal(\"The wedding cleric tells you 'Sorry, but I cannot sell my wares to someone of your level of experience.'\")") is not None, True, "the cleric too")
    # a player's tell isn't a shop refusal
    eq(o.ev("sbo.shopRefusal(\"Pip tells you 'I won't sell you my sword'\")"), None, "players are one word")


@test
def quiet_reply_once():
    # the reply is picked up at once: its handler runs once, not again as "no reply" later
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; NOTES = {}; send = function(c) sbo.onSend(nil, c) end')
    o.lua('sbo.quietly("shop list", "shop", function(l) NOTES[#NOTES+1] = l and ("reply " .. #l) or "no reply" end)')
    o.feed("There isn't a shopkeeper present.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(list(o.ev("NOTES").values()), ["reply 1"], "once")
    o.lua('NOTES = {}; send = function() end; sbo.quietly("shop list", "shop", function(l) NOTES[#NOTES+1] = l and "reply" or "no reply" end); runTimers()')
    eq(list(o.ev("NOTES").values()), ["no reply"], "and no reply when there is none")


@test
def gohall_refused_plans_again():
    # clan gohall cross-zone on a trip: plan again from here without it, instead of stopping
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.trip = { target = 5, used = { clan = true }, legs = 1 }
      sbo.travel = { stage = "boarding", link = { kind = "clan", anywhere = true, board = { "clan gohall" } }, target = 5 }""")
    o.feed("Magical transport to your clan hall from this location is considered cross-zone.", "To recall cross-zone, type CLAN GOHALL CROSSZONE.", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(o.ev("CONT"), 1, "planned again")
    eq(o.ev("sbo.travel"), None, "the gohall step dropped")
    assert any("trying another way" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # not on a trip: just stops
    o.lua("sbo.trip = nil; SAYS = {}; sbo.travel = { stage = 'boarding', link = { kind = 'clan', anywhere = true, board = { 'clan gohall' } }, target = 5 }")
    o.feed("Magical transport to your clan hall from this location is considered cross-zone.")
    assert any("stopped" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())


@test
def ways_learned():
    # a command that moves you (not a direction): a special exit on the map; a step from the wilds into an area:
    # its way in; a move refused in the wilds: walked around after; a locked door: that exit locked on the map
    o = Oven()
    o.lua("""local costs = sbo.gridCosts
      sbo.gridCosts = function(...)
        local G = costs(...)
        G.img = G.img or {}
        return G
      end""")
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      MAPPED = { [100] = 1, [101] = 1, [200] = 2 }
      roomExists = function(id) return MAPPED[id] ~= nil end
      getRoomArea = function(id) return MAPPED[id] end
      getRoomAreaName = function(a) return a == 2 and "The Proving Grounds" or "Rune" end
      getRoomName = function(id) return "Room " .. id end
      SPECIAL = {}; addSpecialExit = function(a, b, c) SPECIAL[a] = SPECIAL[a] or {}; SPECIAL[a][c] = b end
      getSpecialExitsSwap = function(a) return SPECIAL[a] or {} end
      LOCKED = {}; lockExit = function(r, d, on) LOCKED[r .. d] = on or nil end
      sbo.worldPos = function(r) if r >= 1000000 then local d = r - 1060834; return { map = "Alyria", x = d % 2300, y = math.floor(d / 2300) } end end
      function AT(room, wilds) gmcp.room = { info = { num = tostring(room), wilds = wilds and "true" or "false" } }; sbo.currentRoom = function() return room end; sbo.mapRoom = room; handlers["gmcp.room.info"]("gmcp.room.info"); runTimers() end""")
    o.lua("AT(100); sbo.onSend(nil, 'enter mirror'); AT(101)")
    o.feed("You step through the mirror.", "<1209hp 1300sp 1300st>")
    eq(o.ev("SPECIAL[100]['enter mirror']"), 101, "enter mirror: a special exit")
    assert any("learned a way: 'enter mirror'" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    o.lua("SAYS = {}; AT(100); sbo.onSend(nil, 'look'); AT(101)")
    eq(o.ev("SPECIAL[100]['look']"), None, "not every command")
    # a command of yours (a backstab trigger), then a step of Oven's own walk moves you: the walk's, not a way
    o.lua("AT(100); sbo.onSend(nil, 'sayto bob hi'); sbo.ownCmds = { w = 1 }; sbo.onSend(nil, 'w'); AT(101)")
    eq(o.ev("SPECIAL[100]['sayto bob hi']"), None, "Oven's walk step moved you: not learned")
    o.lua("AT(100); sbo.onSend(nil, 'backstab commoner'); AT(101)")
    eq(o.ev("SPECIAL[100]['backstab commoner']"), None, "a backstab is never a way")
    # one of Oven's own commands (an eqdb lookup) as you walk: not a way
    o.lua("AT(101); sbo.ownCmds = { ['check eqlookup abc'] = 1 }; sbo.onSend(nil, 'check eqlookup abc'); AT(100)")
    eq(o.ev("SPECIAL[101] and SPECIAL[101]['check eqlookup abc']"), None, "Oven's own lookup: not learned")
    # and ones learned before are taken off the map, once
    o.lua("""SPECIAL[100]['check eqlookup e599'] = 101; SPECIAL[100]['backstab commoner'] = 101
      getRooms = function() return { [100] = 'Room 100', [101] = 'Room 101' } end
      removeSpecialExit = function(id, c) SPECIAL[id][c] = nil end
      SPECIAL[100]['y'] = 101; SPECIAL[100]['giv tok gan'] = 101; SPECIAL[100]['sh bu 12'] = 101; SPECIAL[100]['drink ice'] = 101
      SPECIAL[100]['sayto kalied e'] = 101; SPECIAL[100]['kk'] = 101; sbo.cfg.gameAliases = { kk = 'kick' }
      sbo.cfg.wayCleanup1 = nil; sbo.cfg.wayCleanup2 = nil; sbo.cfg.wayCleanup3 = nil; sbo.wayCleanup()""")
    eq(o.ev("SPECIAL[100]['check eqlookup e599']"), None, "cleaned up")
    eq(o.ev("SPECIAL[100]['backstab commoner']"), None, "a backstab learned before: cleaned up")
    for c in ("y", "giv tok gan", "sh bu 12", "drink ice", "kk"):
        eq(o.ev("SPECIAL[100][%r]" % c), None, "not a way: " + c)
    eq(o.ev("SPECIAL[100]['sayto kalied e']"), 101, "a real one kept")
    eq(o.ev("SPECIAL[100]['enter mirror']"), 101, "real ways kept")
    # from the wilds into an area: its way in
    wild = 1060834 + 686 * 2300 + 1328
    o.lua(f"AT({wild}, true); sbo.wayPrev.info.exits = {{n = '200'}}; sbo.wayPrev.info.coord = {{x = 1328, y = 686, name = 'Alyria'}}; sbo.onSend(nil, 'n'); AT(200)")
    row = o.rows("SELECT wild, room, cmd, x, y FROM entrances WHERE room = 200")[0]
    eq((row["wild"], row["room"], row["cmd"], row["x"], row["y"]), (wild, 200, "n", 1328, 686), "the way in")
    near = 1060834 + 690 * 2300 + 1330
    o.lua("sbo.entranceRows = nil; G = nil; for _, g in ipairs(sbo.allGates()) do if g.room == 200 then G = g end end")
    eq((o.ev("G.wild"), o.ev("G.cmd")), (wild, "n"), "a gate for the planner, with the step in")
    # refused in the wilds (GMCP room.wrongdir): remembered, and the next step goes around it
    o.lua(f"AT({near}, true); sbo.onSend(nil, 'n')")
    o.set_gmcp("room.wrongdir", '{ wrongdir = "n" }')
    o.lua("handlers['gmcp.room.wrongdir']('gmcp.room.wrongdir')")
    eq(o.ev(f"sbo.wildBlocked({near}, 'n')"), True, "remembered")
    d = o.ev("sbo.gridLegDirs('Alyria', 1330, 690, 1330, 680)[1]")
    assert d in ("ne", "nw"), d
    # a locked door
    o.lua("AT(100); sbo.onSend(nil, 'n')")
    o.feed("You attempt to open the north door, but it is locked.")
    eq(o.ev("LOCKED['100n']"), True, "locked on the map")
    o.lua("AT(100); sbo.wayPrev.info.exits = {n = '101'}; sbo.onSend(nil, 'n'); AT(101)")
    eq(o.ev("LOCKED['100n']"), None, "been through it: open again")
    # a trip through a learned way in: to the gate's cell of the wilds, the step in, there
    o.lua(f"""SENT = {{}}; send = function(c) SENT[#SENT+1] = c end; getPath = getPath or function() return false end
      gmcp.room = {{ info = {{ num = "{wild + 1}", wilds = "true", coord = {{ x = 1329, y = 686, name = "Alyria" }} }} }}; sbo.mapRoom = {wild + 1}
      sbo.tripStart({{ 200 }})""")
    eq(o.ev("SENT[#SENT]"), "w", "toward the gate")
    o.lua(f"""gmcp.room = {{ info = {{ num = "{wild}", wilds = "true", coord = {{ x = 1328, y = 686, name = "Alyria" }} }} }}; sbo.mapRoom = {wild}
      local w = sbo.dirWalk; sbo.dirWalk = nil; w.done()""")
    eq(o.ev("SENT[#SENT]"), "n", "at the gate: the step in")
    o.lua("""gmcp.room = { info = { num = '200', wilds = 'false' } }; sbo.mapRoom = 200
      local w = sbo.dirWalk; sbo.dirWalk = nil; w.done()""")
    eq(o.ev("sbo.trip"), None, "inside: there")
    # a step that goes nowhere (Kalied's riddle), then a command that takes you where it leads: the direction
    # is locked on the map, so routes use the command
    o.lua("""EXITS = { [100] = { east = 101 } }; getRoomExits = function(r) return EXITS[r] or {} end
      LOCKED = {}; SPECIAL = {}; SAYS = {}
      AT(100); sbo.onSend(nil, 'e')""")
    eq(o.ev("sbo.stepBlocked"), None, "not before its reply has ended")
    o.feed("Kalied blocks your way, asking a riddle.", "<1209hp 1300sp 1300st>")
    eq(o.ev("sbo.stepBlocked and sbo.stepBlocked.dir"), "east", "the prompt came, same room: east went nowhere")
    o.lua("sbo.onSend(nil, 'sayto kalied e'); AT(101)")
    o.feed("Kalied says 'Correct. You may pass.'", "<1209hp 1300sp 1300st>")
    eq(o.ev("SPECIAL[100]['sayto kalied e']"), 101, "the answer: a way")
    eq(o.ev("LOCKED['100e']"), True, "east locked")
    assert any("east from Room 100 is blocked" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # a step that moves you: the room comes before its prompt - not blocked
    o.lua("sbo.stepBlocked = nil; AT(100); sbo.onSend(nil, 'e'); AT(101)")
    o.feed("<1209hp 1300sp 1300st>")
    eq(o.ev("sbo.stepBlocked"), None, "moved: not blocked")
    # a command somewhere else after a blocked step: nothing locked
    o.lua("""EXITS[101] = { west = 100 }; LOCKED = {}
      AT(101); sbo.onSend(nil, 'w')""")
    o.feed("<1209hp 1300sp 1300st>")
    o.lua("sbo.onSend(nil, 'enter mirror'); AT(200)")
    eq(o.ev("LOCKED['101w']"), None, "the command went elsewhere: west not locked")
    # following someone: your last command didn't move you - not learned
    o.lua("AT(100); sbo.onSend(nil, 'say hello')")
    o.lua("gmcp.room = { info = { num = '101', wilds = 'false' } }; sbo.currentRoom = function() return 101 end; handlers['gmcp.room.info']('gmcp.room.info')")
    o.feed("Visage drifts east.", "You follow Visage.")
    o.L.execute("runTimers()")
    eq(o.ev("SPECIAL[100]['say hello']"), None, "following: not a way")


@test
def mount_left_marked():
    # dismount / hitch: the room is marked (lit, bookmark "mount"); mount again: the mark goes
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; roomExists = function() return true end
      LIT = {}; highlightRoom = function(id) LIT[id] = true end; unHighlightRoom = function(id) LIT[id] = nil end
      sbo.currentRoom = function() return 27888 end""")
    o.feed("You dismount from a tame dragon.", "You hitch a tame dragon to a weathered hitching post.", "<270hp 550sp 401st>")
    eq(o.ev("sbo.cfg.mountLeft.room"), 27888, "marked")
    eq(o.ev("sbo.cfg.mountLeft.hitched"), True, "hitched")
    eq(o.ev("LIT[27888]"), True, "lit on the map")
    eq(o.rows("SELECT room FROM marks WHERE name = 'mount'")[0]["room"], 27888, "bookmark: sbo go mount")
    o.feed("You mount a tame dragon, and start riding him.", "<270hp 550sp 401st>")
    eq(o.ev("sbo.cfg.mountLeft"), None, "mounted: gone")
    eq(o.ev("LIT[27888]"), None, "no longer lit")
    eq(len(o.rows("SELECT room FROM marks WHERE name = 'mount'")), 0, "bookmark gone")


@test
def every_setting_is_listed():
    # sbo config lists every setting (each one's group is among the groups shown); sbo config go lists the go ones
    o = Oven()
    missing = o.ev("""(function() local g = {} for _, x in ipairs(sbo.SETTING_GROUPS) do g[x] = true end
      local out = {} for _, s in ipairs(sbo.SETTINGS) do if not g[s[2]] then out[#out+1] = s[1] .. " (" .. s[2] .. ")" end end
      return table.concat(out, ", ") end)()""")
    eq(missing, "", "settings in no listed group")
    o.lua("sbo.cfg.window = true; sbo.config('go')")
    page = "\n".join("".join(seg[2] for seg in r.values()) for r in o.ev("sbo.viewHist[#sbo.viewHist].lines").values())
    assert "go.rest" in page and "go.stamina.walk" in page and "go.goldmargin" in page, page


@test
def trip_stamina():
    # sbo go: what a room costs is learned from your stamina as you move; short of it before a run, Oven rests
    # until there's enough, stands and goes on; a run cut short by exhaustion: rest, then plan on
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; SENT = {}; send = function(c) SENT[#SENT+1] = c end
      sbo.inGame = function() return true end; sbo.cfg.maxes = { st = 1000 }
      NOTES = {}; sbo.notifyWalk = function(m) NOTES[#NOTES+1] = m end""")
    def at(room, st):
        o.set_gmcp("char.vitals", "{ st = %d }" % st)
        o.set_gmcp("room.info", '{ num = "%d" }' % room)
        o.lua("handlers['gmcp.room.info']('gmcp.room.info')")
    st = 900
    for r in range(1, 10):
        st -= 4; at(r, st)
    eq(round(o.ev("sbo.cfg.stCost.walkin.avg")), 4, "walking in a place: 4 a room (learned apart from the wilds)")
    o.lua("sbo.running = { started = true, name = 'x' }")
    for r in range(10, 20):
        st -= 2; at(r, st)
    o.lua("sbo.running = nil")
    eq(round(o.ev("sbo.cfg.stCost.run.avg")), 2, "running: 2 a room")
    # a run in the wilds is reported every dozen rooms (recorded 2026-11-25: 12 stamina each, x 1193 -> 1205 -> ...):
    # a room, not twelve
    o.lua("sbo.cfg.stCost.run = nil; sbo.running = { started = true, name = 'x' }")
    for i in range(8):
        st -= 12
        o.set_gmcp("char.vitals", "{ st = %d }" % st)
        o.set_gmcp("room.info", '{ num = "%d", wilds = "true", terrain = "paved road", coord = { x = %d, y = 540 } }' % (2000 + i, 1193 + 12 * i))
        o.lua("handlers['gmcp.room.info']('gmcp.room.info')")
    eq(round(o.ev("sbo.cfg.stCost.run.avg")), 1, "running in the wilds: 1 a room")
    eq(round(o.ev("sbo.cfg.stTerrain.foot['@run:paved road'].avg")), 1, "a road room on a run: 1")
    # a bridge costs more (recorded 2026-11-26: ~43 a jump of 12 over the sailable bridge)
    for i in range(8, 11):
        st -= 42
        o.set_gmcp("char.vitals", "{ st = %d }" % st)
        o.set_gmcp("room.info", '{ num = "%d", wilds = "true", terrain = "sailable-bridge", coord = { x = %d, y = 540 } }' % (2000 + i, 1193 + 12 * i))
        o.lua("handlers['gmcp.room.info']('gmcp.room.info')")
    eq(round(o.ev("sbo.cfg.stTerrain.foot['sailable-bridge'] == nil and sbo.cfg.stTerrain.foot['@run:sailable-bridge'].avg")), 4, "a bridge room: ~3.5")
    eq(dict(o.ev("sbo.running.route").items()), {"paved road": 84, "sailable-bridge": 36}, "the run's road rooms, by terrain")
    # the run's end: what it went over is kept, from the signpost it started at
    o.lua("roomExists = roomExists or function() return false end; sbo.running.from = 1; sbo.running.name = 'sigil'; sbo.mapRoom = 7; sbo.runStopped(true)")
    eq(dict(o.ev("sbo.runData().routes.sigil['1']").items()), {"paved road": 84, "sailable-bridge": 36}, "kept")
    need = o.ev("sbo.runNeed('sigil', 1)")
    assert 200 < need < 260, need   # (84 × 1 + 36 × 3.5) × 1.1 + 20
    eq(o.ev("sbo.runNeed('sigil', 9)"), None, "not run from there: not known")
    # short of what it needs: rest first
    o.lua("""RAN = nil; sbo.runStart = function(n, t) RAN = n end
      sbo.trip = { target = 5, used = {}, legs = 1 }""")
    o.set_gmcp("char.vitals", "{ st = 100 }")
    o.lua("SENT = {}; RUNLEG = { kind = 'run', name = 'sigil', from = 1, to = 2, rooms = 200 }; sbo.legStart(RUNLEG, sbo.trip)")
    eq(list(o.ev("SENT").values()), ["rest"], "short: rest")
    eq(o.ev("RAN"), None, "not run yet")
    o.set_gmcp("char.vitals", "{ st = 600 }")
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ["rest", "stand"], "enough: stand")
    eq(o.ev("RAN"), "sigil", "and run")
    # enough already: straight on
    o.lua("RAN = nil; SENT = {}; sbo.trip = { target = 5, used = {}, legs = 1 }; sbo.legStart(RUNLEG, sbo.trip)")
    eq((o.ev("RAN"), len(o.ev("SENT") or {})), ("sigil", 0), "no rest needed")
    # more than you have, but over half your stamina: go (a run that runs out stops, and rests there)
    o.lua("sbo.runData().routes.sigil['1'] = { ['paved road'] = 900 }; RAN = nil; SENT = {}; sbo.trip = { target = 5, used = {}, legs = 1 }")
    o.set_gmcp("char.vitals", "{ st = 700 }")
    o.lua("sbo.legStart(RUNLEG, sbo.trip)")
    eq((o.ev("RAN"), len(o.ev("SENT") or {})), ("sigil", 0), "700 of 1000: no rest first")
    # not run from here before: no rest first, however little you have
    o.lua("RAN = nil; SENT = {}")
    o.set_gmcp("char.vitals", "{ st = 10 }")
    o.lua("sbo.trip = { target = 5, used = {}, legs = 1 }; sbo.legStart({ kind = 'run', name = 'sigil', from = 9, to = 2, rooms = 200 }, sbo.trip)")
    eq(o.ev("RAN"), "sigil", "not known: goes")
    o.lua("""RAN = nil; SENT = {}
      sbo.trip = { target = 5, used = { afterDefaultRecall = true }, legs = 1 }
      sbo.legStart(RUNLEG, sbo.trip)""")
    eq((o.ev("RAN"), len(o.ev("SENT") or {})), ("sigil", 0), "after recall: run immediately at low stamina")
    # cut short by exhaustion mid-run: rest, then plan on
    o.lua("""CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end; SENT = {}
      sbo.trip = { target = 5, used = { afterDefaultRecall = true }, legs = 1 }; sbo.mapRoom = 3
      sbo.running = { name = 'sigil', target = 5, started = true, trip = sbo.trip, exhausted = true }
      sbo.runStopped(false)""")
    eq(list(o.ev("SENT").values()), ["rest"], "exhausted: rest")
    assert not o.ev("sbo.trip.used.afterDefaultRecall")
    o.set_gmcp("char.vitals", "{ st = 950 }")
    o.L.execute("runTimers()")
    eq((list(o.ev("SENT").values()), o.ev("CONT")), (["rest", "stand"], 1), "rested: on from here")
    # sbo config go.rest off: no rest - a run cut short just plans on
    o.lua("""sbo.config('go.rest off'); CONT = 0; SENT = {}
      sbo.trip = { target = 5, used = {}, legs = 1 }
      sbo.running = { name = 'sigil', target = 5, started = true, trip = sbo.trip, exhausted = true }
      sbo.runStopped(false)""")
    o.L.execute("runTimers()")
    eq((len(o.ev("SENT") or {}), o.ev("CONT")), (0, 1), "go.rest off: no rest, on from here")
    eq(o.ev("sbo.stNeed('run', 200)"), None, "and no stamina check")
    o.lua("sbo.config('go.rest on')")
    # floating: its own costs, once learned
    o.lua("""sbo.cfg.stCost = { walk = { avg = 4, n = 9 }, ["walk+lev"] = { avg = 1, n = 9 } }
      sbo.affNow = function() return { spells = { levitation = true }, mods = {} } end""")
    eq(o.ev("sbo.stNeed('walk', 100)"), 135, "levitating: its own cost (1 a room)")
    o.lua("sbo.affNow = function() return nil end")
    eq(o.ev("sbo.stNeed('walk', 100)"), 480, "not: 4 a room")
    # the numbers, shown and set in sbo config
    eq(o.ev("sbo.stCostText('walk')"), "4.0", "learned, shown short")
    o.lua("sbo.config('go.stamina.walk 2')")
    eq(o.ev("sbo.stNeed('walk', 100)"), 250, "yours: 2 a room")
    eq(o.ev("sbo.stCostText('walk')"), "2 set", "yours")
    o.lua("sbo.config('go.stamina.walk default')")
    eq(o.ev("sbo.stNeed('walk', 100)"), 480, "default: learned again")


@test
def traveling_sellers():
    o = Oven()
    o.lua('''roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end; getRoomExits = function() return {} end
      local hg = "A slender, older man is here, turning the handle of a hurdy-gurdy."
      for _, r in ipairs({ 10475, 10476, 10477 }) do
        sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (%s, %s, %s, 'Shop', 1, %s)", r, hg:lower(), hg, r)
      end
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10477, 'stumpy', 'A short, stumpy man is here.', 'Boss', 1, 1)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10515, 'kasan', 'Kasan the samurai is here.', 'Shop', 1, 1)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10515, %s, %s, 'Shop', 1, 1)",
        hg:lower(), hg)''')
    eq(o.ev("sbo.isShopRoom(10476)"), False, "a street he walks through isn't a shop")
    eq(o.ev("sbo.isShopRoom(10515)"), True, "a room with its own shopkeeper still is")
    card = o.lua('local t = {} for _, r in ipairs(sbo.roomCardLines(10476)) do local x = "" for _, g in ipairs(r) do x = x .. tostring(g[2] or "") end t[#t+1] = x end return table.concat(t, "\\n")')
    assert "[Shop] [Traveling] A slender, older man" in card and "seen in 4 rooms" in card, card
    out = o.lua('local out = sbo.shopLines(80, ""); local s = {} for _, r in ipairs(out) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = "\\n" end; return table.concat(s)')
    assert "Traveling sellers" in out and "hurdy-gurdy" in out and "seen in 4 rooms" in out, out
    assert "sbo map highlight hurdy-gurdy" in out, "the command, on its line"
    first = o.lua('local _, links = sbo.shopLines(80, ""); return links[1][1]')
    assert first.startswith("highlight the path of A slender"), first
    eq(o.ev("sbo.isTraveler('kasan the samurai is here.')"), False, "one room: a shopkeeper")
    # light up his path on the map; centred on the latest sighting; cleared again
    o.lua("""LIT = {}; highlightRoom = function(id) LIT[id] = true end; unHighlightRoom = function(id) LIT[id] = nil end
      CENTRE = nil; sbo.centerOn = function(id) CENTRE = id end; sbo.log = function() end""")
    o.lua('sbo.command("map highlight hurdy-gurdy")')
    eq(sorted(o.ev("LIT").keys()), [10475, 10476, 10477, 10515], "every room he's been seen in")
    eq(o.ev("CENTRE"), 10477, "centred on where he was last seen")
    # a highlight that's showing picks up a new match by itself, without moving the map
    o.lua("CENTRE = nil; sbo.command('map highlight hurdy-gurdy')")
    o.lua('''CENTRE = nil
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10600, %s, %s, 'Shop', 1, 1)",
        "a slender, older man is here, turning the handle of a hurdy-gurdy.", "A slender, older man is here, turning the handle of a hurdy-gurdy.")
      sbo.mapLearned(); runTimers()''')
    assert o.ev("LIT[10600]"), "the new room lit up"
    eq(o.ev("CENTRE"), None, "the map didn't move")
    o.lua('sbo.command("map hi")')
    eq(len(o.ev("LIT")), 0, "cleared")
    # many different matches: centred on the nearest to you; "in {area}" narrows it
    o.lua('''sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (900, 'tmpl', 'A Templeton trainer.', 'Trainer', 1, 99999)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (10560, 'rune', 'A Rune trainer.', 'Trainer', 1, 1)")
      getRoomArea = function(id) return id == 900 and 2 or 1 end
      getRoomAreaName = function(a) return a == 2 and "Templeton" or "Towne of Rune" end
      sbo.mapRoom = 10500
      getPath = function(a, b) speedWalkDir = {} for i = 1, (b == 900 and 300 or 4) do speedWalkDir[i] = "e" end return true end''')
    o.lua('sbo.command("map highlight trainer")')
    eq(sorted(o.ev("LIT").keys()), [900, 10560], "every trainer")
    eq(o.ev("CENTRE"), 10560, "centred on the nearest, not the latest seen")
    o.lua('sbo.command("map highlight trainer in rune")')
    eq(sorted(o.ev("LIT").keys()), [10560], "only Rune's")


@test
def travel_uses_configured_ganuk_mayor_destination():
    o = Oven()
    o.lua(r"""
      MAPSTUB({[10636] = {}, [18892] = {}})
      getAreaTable = function() return {Atlantis = 2, Sigil = 3} end
      getAreaRooms = function() return {18892} end
      sbo.signposts = function() return {} end
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (10636, %s, 0)", "Ganuk's Express Travels")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last) VALUES (10636, 11, %s, 25, 'No limit', 22500, 0)",
        "A token for passage to the Mayor's Destinat")
      assert(#sbo.travelLinks() == 0)
    """)
    o.feed("*The Rune Mayor's Iron Worm destination of choice is Atlantis's recall.")
    o.lua(r"""
      local edges = sbo.tripEdges(10636, 18892, {})
      assert(#edges == 1 and edges[1].to == 18892)
      local link = edges[1].link
      assert(link.mayor and link.dest == "Atlantis" and link.no == 11 and link.cost == 22500)
      sbo.mapRoom = 10636
      sbo.sendOwn = function(cmd) SENT = cmd end
      sbo.travelStart({legs = {{link = link}}}, 18892)
      assert(SENT == "look gan")
      sbo.mayorDestinationLine("*The Rune Mayor's Iron Worm destination of choice is Sigil's recall.")
      assert(SENT == "look gan" and sbo.travel.stage == "checkingMayor" and sbo.cfg.mayorsDestination == "Sigil")
      sbo.mayorDestinationLine("+++ The Rune Mayor's destination of choice is Sigil's recall.")
      assert(SENT == "look gan" and not sbo.travel and sbo.cfg.mayorsDestination == "Sigil")
      sbo.travelStart({legs = {{link = link}}}, 18892)
      assert(SENT == "look gan")
      sbo.mayorDestinationLine("+++ The Rune Mayor's destination of choice is Atlantis's recall.")
      assert(SENT == "shop buy 11")
      sbo.travelStart({legs = {{link = link}}}, 18892)
      runTimers()
      assert(SENT == "look gan" and not sbo.travel)
      assert(not sbo.rideTicketNote("a token for passage to the Mayor's Destination"))
      sbo.command("travel mayor off")
      assert(#sbo.travelLinks() == 0)
    """)


@test
def quest_annwn_source_keeps_game_waypoint_and_filters_sightings():
    o = Oven()
    o.lua("""
      MAPSTUB({[16101] = {}, [16102] = {}, [99999] = {}})
      getRoomArea = function(id) return id == 99999 and 2 or 1 end
      sbo.areaNameOf = function(area) return area == 1 and "Lowangen" or "Town of Rune" end
      getRoomName = function() return "Junction of Keep Street and Boron Street" end
      local ph = {n = 6, text = "Recover and Keep a magic mandolin", area = "Lowangen"}
      local q = {name = "A World Without Melody", phases = {ph}, gameRooms = {[6] = 16101}}
      sbo.quests["851"] = q
      local html, _, acts = sbo.questCardHtml("851", q)
      assert(acts[1].annwnUrl == "https://annwn.info/quest/1914")
      assert(table.concat(html):find("the traveling bard · Lowangen", 1, true))
      assert(not table.concat(html):find("Sightings", 1, true))
      openUrl = function(url) OPENED = url end
      sbo.questAct({id = "851", url = acts[1].annwnUrl})
      assert(OPENED == "https://annwn.info/quest/1914")
      sbo.dbx("INSERT INTO room_mobs (room,key,text,seen,last,ok) VALUES (99999,'the traveling bard','A bard.',1,1,1)")
      sbo.dbx("INSERT INTO kills(t,key,name,room,n) VALUES (1,'traveling bard','The traveling bard',16102,1)")
      html, _, acts = sbo.questCardHtml("851", q)
      assert(table.concat(html):find("Sightings", 1, true))
      local mobs = sbo.mobsFind("the traveling bard", "Lowangen")
      assert(#mobs == 1 and #mobs[1].rooms == 1 and mobs[1].rooms[1] == 16102)
      sbo.mobsShow = function(mob, area) assert(mob == "the traveling bard" and area == "Lowangen"); SIGHTINGS = true end
      sbo.goTo = function(room) assert(room == 16101); WENT = true end
      sbo.mapShow = function(room) assert(room == 16101); MARKED = true end
      for _, act in pairs(acts) do if act.sightings then sbo.questAct(act) end end
      sbo.questGoStep("851", 6)
      sbo.questGoStep("851", 6, nil, true)
      assert(SIGHTINGS and WENT and MARKED)
      ph.text = "Recover and Keep a lyre"
      html = sbo.questCardHtml("851", q)
      assert(not table.concat(html):find("traveling bard", 1, true))
      local lookup
      sbo.lookupItemSource = function(item, ready) lookup = ready; assert(item == "a lyre") end
      sbo.questAct({id = "851", url = acts[1].annwnUrl})
      assert(lookup)
      sbo.drawQuestTracker = function() REFRESHED = true end
      local saved = {at = os.time(), sources = {"Lowangen · sold by A music merchant"}}
      sbo.dbSet("annwn:item:a lyre", saved)
      lookup(saved)
      assert(REFRESHED)
      html = sbo.questCardHtml("851", q)
      assert(table.concat(html):find("A music merchant · Lowangen", 1, true))
    """)


@test
def map_mark_previews_and_replaces_a_route_without_moving():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {e = 101}, [101] = {e = 102}, [102] = {}, [200] = {}})
      gmcp = {room = {info = {num = "100"}}}
      sbo.mapRoom, sbo.mapMode = 100, "local"
      sbo.nearbyMappedWalk = function() end
      sbo.callTripPlanner = function(from, targets)
        assert(from == 100)
        if targets[1] == 102 then return true, {legs = {{kind = "walk", from = 100, to = 102}}} end
        return true, nil
      end
      sbo.goTo = function() error("Mark started a route") end
      sbo.sendOwn = function() error("Mark sent a command") end
      centerview = function() return true end
      local lit = {}
      highlightRoom = function(id, r) lit[id] = r end
      unHighlightRoom = function(id) lit[id] = nil end
      sbo.mapMarkRoute(102)
      assert(lit[101] == 255 and lit[102] == 64 and sbo.mapRoom == 100)
      assert(sbo.worldRoute()[1].walk[1] == 101)
      sbo.mapMarkRoute(200)
      assert(not lit[101] and not lit[102] and lit[200] == 64 and not sbo.markedRoute)
    """)


@test
def map_mark_world_preview_preserves_exact_wilderness_steps():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {}, [400] = {}})
      gmcp = {room = {info = {num = "100"}}}
      sbo.mapRoom, sbo.mapMode = 100, "local"
      sbo.worldLabel = {show = function() end}
      sbo.nearbyMappedWalk = function() end
      sbo.worldPos = function(id) return { map = "Alyria", x = id == 100 and 10 or 20, y = 10 } end
      sbo.cellRoom = function(map, x, y) return y * 100 + x end
      sbo.worldFit = function(ids) assert(ids[1] == 100 and ids[2] == 400); FIT = true end
      sbo.callTripPlanner = function()
        return true, {legs = {
          {kind = "wild", from = 100, to = 1111, dirs = {"s", "e"}},
          {kind = "run", from = 1111, to = 400},
        }}
      end
      centerview = function() error("world preview moved the native map") end
      sbo.mapMarkRoute(400)
      local segments = sbo.worldRoute()
      assert(FIT and sbo.mapMode == "world" and sbo.markedRoute.target == 400)
      assert(segments[1].walk[1] == 1110 and segments[1].walk[2] == 1111)
      assert(segments[2].run[1] == 1111 and segments[2].run[2] == 400)
    """)


@test
def world_route_keeps_completed_and_pending_legs_without_recalculating_paths():
    o = Oven()
    o.lua("""
      MAPSTUB({[1]={}, [2]={}, [3]={}, [4]={}, [9]={}})
      sbo.worldPos = function(id)
        return {map = id == 9 and "Abyss" or "Alyria", x = id, y = 10}
      end
      getPath = function() error("drawing a route must reuse the planned path") end
      sbo.isWildRoom = function() return true end
      sbo.placeKey = function() return nil end
      sbo.legStart = function() end
      sbo.drawTripPanel = function() end
      sbo.planLines = function() return {"route"}, {} end
      sbo.sayPlan = function() end
      sbo.worldDraw = function() end
      sbo.mapRoom = 1
      local wild = {kind="wild", from=1, to=2, dirs={"s","e"}, cost=2, n=2}
      local run = {kind="run", from=2, to=3, name="rune", cost=2}
      local ride = {kind="ride", from=3, to=9, cost=0, link={dest="Elsewhere",kind="balloon",cost=2500}}
      local plan = {legs={wild,run,ride}, cost=4, gold=2500, seconds=30}
      sbo.askTrip(plan, {9}, "The way")
      local preview = sbo.worldRoute()
      assert(#preview == 3 and preview[1].points[2].y == 11 and preview[1].points[3].x == 2)
      assert(preview[2].run[2] == 3 and preview[3].run[2] == 9 and preview[3].mapOnly)
      sbo.goAsk = nil
      sbo.trip = {targets={9}, legs=0, used={}, rest={at=1,legs=plan.legs,cost=4,gold=2500}}
      sbo.tripContinueInner()
      local during = sbo.worldRoute()
      assert(#during == 3 and during[1].run[2] == 3 and during[3].routeState == "active")
      sbo.mapRoom = 2
      sbo.tripContinueInner()
      during = sbo.worldRoute()
      assert(#during == 3 and during[1].routeState == "done" and during[3].run[2] == 3)
      assert(during[3].routeState == "active")
      sbo.mapRoom = 4
      sbo.callTripPlanner = function()
        return true, {legs={{kind="recall",from=4,to=9,cost=0,name="new route"}},cost=0,gold=0,seconds=3}
      end
      sbo.tripContinueInner()
      during = sbo.worldRoute()
      assert(#during == 2 and during[1].routeState == "done")
      assert(during[2].run[1] == 4 and during[2].run[2] == 9 and during[2].routeState == "active")
    """)


@test
def quest_mark_reveals_local_room_from_world_map():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {}, [44150] = {}})
      gmcp.room = {info = {num = "100"}}
      sbo.mapRoom, sbo.mapMode = 100, "world"
      sbo.quests["42"] = {phases = {{n = 1, text = "Journey to Kolvir's Grand Armory."}}}
      sbo.gmcpQuestRoom = function() return 44150 end
      sbo.goTo = function() error("Mark started a walk") end
      sbo.nearbyMappedWalk = function() end
      sbo.callTripPlanner = function() return true, nil end
      sbo.mapPanel, sbo.cfg.mapPanel = {}, true
      sbo.showMapPanel = function(on, keepView) assert(on and keepView) end
      centerview = function(id, move) assert(move == false); SHOWN = id; return true end
      highlightRoom = function(id) HIGHLIGHTED = id end
      sbo.questAct({id = "42", n = 1, markOnly = true})
      assert(sbo.mapMode == "local" and sbo.mapRoom == 100)
      assert(sbo.mapSearchFocus == 44150 and SHOWN == 44150 and HIGHLIGHTED == 44150)
      PLAYER = 100
      getPlayerRoom = function() return PLAYER end
      centerview = function(id) PLAYER = id end
      sbo.worldLabel = {show = function() end, hide = function() end}
      sbo.worldPos = function() return {map = "Alyria", x = 130, y = 40} end
      sbo.worldFit = function(ids) WORLD_MARK = ids[1] end
      sbo.questAct({id = "42", n = 1, markOnly = true})
      assert(PLAYER == 44150 and sbo.mapMode == "local" and not WORLD_MARK)
      sbo.centerMapOnPlayer()
      assert(PLAYER == 100 and sbo.mapRoom == 100)
    """)


@test
def walk_pauses_for_healing_in_the_clear_and_can_resume():
    for clicked in (False, True):
        o = Oven()
        o.lua(r"""
          MAPSTUB({[1] = {e = 2}, [2] = {e = 3}, [3] = {e = 4}, [4] = {}})
          gmcp = {room = {info = {num = "1"}}, char = {vitals = {hp = 100}}}
          sbo.mapRoom = 1
          sbo.lastStatusPrompt = "<100hp 50sp 50st>"
          centerview = function() end
          sbo.inGame = function() return true end
          sbo.signThen = function(_, fn) fn() end
          SENT = {}
          sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
          sbo.walk = {dirs = {"e", "e", "e"}, path = {2, 3, 4}, step = 1}
          function ARRIVE(id, occupants)
            gmcp.room.info = {num = tostring(id), name = "Room " .. id}
            sbo.onRoom()
            assert(#SENT == id - 1 and sbo.walkCheck)
            local lines = {"Room " .. id, "(----------------)", "", "  A stone room.  "}
            for _, line in ipairs(occupants) do lines[#lines + 1] = line end
            lines[#lines + 1] = sbo.lastStatusPrompt
            sbo.onBlock({room = id, prompt = true, lines = lines, cmds = {}})
            for id, timer in pairs(timers) do
              if timer[1] == 0 then timers[id] = nil; timer[2]() end
            end
          end
        """)
        if clicked:
            o.lua('sbo.walk.clicked = 4')
        else:
            o.lua('sbo.trip = {targets = {4}}; sbo.lastRoute = {target = 4, route = {}, done = {}}')
        o.lua(r"""
          sbo.walkStep()
          gmcp.char.vitals.hp = 80
          ARRIVE(2, {"*An arachnid lunges at you from the shadows."})
          assert(#SENT == 2 and sbo.walk)
          ARRIVE(3, {})
          assert(#SENT == 2 and not sbo.walk and not sbo.trip)
          assert(sbo.lastRoute.status == "Stopped" and sbo.lastRoute.target == 4)
          sbo.busyWhy = function() end
          sbo.goTo = function(id) assert(id == 4 and sbo.mapRoom == 3); RESUMED = true end
          sbo.goResume()
          assert(RESUMED)
        """)


@test
def go_can_disable_healing_pause():
    for clicked in (False, True):
        o = Oven()
        o.L.globals().CLICKED = clicked
        o.lua("""
          local walk = CLICKED and {clicked = 3} or {}
          sbo.walk, sbo.trip, sbo.mapRoom = walk, not CLICKED and {} or nil, 2
          sbo.lastStatusPrompt = "<100hp 50sp 50st>"
          sbo.inGame = function() return true end
          local advanced = 0
          local function advance() advanced = advanced + 1 end
          sbo.walkArrival(walk, 2, 3, advance)
          assert(sbo.walkCheck and advanced == 0)
          sbo.command("config go.heal off")
          sbo.finishWalkArrival(sbo.walkCheck)
          sbo.walkArrival(walk, 2, 3, advance)
          assert(not sbo.walkCheck and advanced == 2 and sbo.walk == walk)
          sbo.command("config go.heal on")
          sbo.walkArrival(walk, 2, 3, advance)
          assert(sbo.walkCheck and advanced == 2)
        """)


@test
def go_centers_map_on_the_player():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {}, [200] = {}})
      gmcp.room = {info = {num = "100"}}
      sbo.mapRoom, sbo.mapSearchFocus, sbo.mapMode = 200, 200, "local"
      centerview = function(id) CENTERED = id end
      sbo.mapRun = function() assert(CENTERED == 100 and not sbo.mapSearchFocus) end
      sbo.command("go somewhere")
      sbo.mapMode, sbo.mapSearchFocus = "world", 200
      sbo.worldFollow = function() FOLLOWED = true end
      sbo.goResume = function() assert(FOLLOWED and not sbo.mapSearchFocus) end
      sbo.command("go resume")
    """)


@test
def go_preview_keeps_world_map_following_the_player():
    o = Oven()
    o.lua("""
      MAPSTUB({[1000100] = {}, [200] = {}})
      getRoomArea = function() return 1 end
      getRoomAreaName = function() return "Town" end
      getRoomName = function() return "Town square" end
      gmcp.room = {info = {num = "1000100", wilds = "true"}}
      sbo.mapRoom, sbo.mapMode, sbo.worldWasWild = 1000100, "world", true
      sbo.mapPanel, sbo.cfg.mapPanel = {}, true
      sbo.showMapPanel = function(on, keepView) assert(on and keepView) end
      sbo.worldFollow = function() FOLLOWED = true end
      sbo.mapSetMode = function(mode) error("preview switched to " .. mode) end
      centerview = function() CENTERED = true end
      highlightRoom = function(id) HIGHLIGHTED = id end
      sbo.recallToAsk = function() return false end
      sbo.planTrip = function()
        return {legs = {{kind = "step", cmd = "s", from = 1000100, to = 200, cost = 1}}, cost = 1, gold = 0}
      end
      sbo.askTrip = function(plan, targets) assert(targets[1] == 200); PREVIEW = true end
      sbo.mapRun = function() sbo.goTo(200) end
      sbo.command("go town")
      assert(PREVIEW and FOLLOWED and HIGHLIGHTED == 200 and not CENTERED and sbo.mapMode == "world")
    """)


@test
def map_double_click_uses_live_room_after_preview():
    o = Oven()
    o.lua(r"""
      MAPSTUB({[100] = {n = 101}, [101] = {}, [200] = {s = 101}})
      gmcp = {room = {info = {num = "100"}}}
      sbo.mapRoom = 100
      PLAYER = 100
      getPlayerRoom = function() return PLAYER end
      centerview = function(id, move)
        SHOWN = id
        if move ~= false then PLAYER = id end
        return true
      end
      sbo.centerOn(101)
      assert(SHOWN == 101 and PLAYER == 100 and sbo.mapCenter == 101)
      centerview = function(id) PLAYER = id end
      sbo.centerOn(200)
      assert(PLAYER == 100 and sbo.mapCenter == 101)
      sbo.sendOwn = function(cmd) SENT = cmd end
      sbo.notifyWalk = function(msg) NOTICE = msg end
      sbo.recordRouteFailure = function(room, targets, reasons)
        assert(room == 100 and targets[1] == 101)
        FAILURE = reasons[1]
      end
      assert(getPath(200, 101))
      sbo.mapRoom = 200
      sbo.doSpeedWalk()
      assert(SENT == "n" and sbo.walk.from == 100)
      sbo.wrongDir("north")
      assert(sbo.walk == nil and FAILURE:find("next room #101", 1, true))
      assert(NOTICE:find("refused in #100", 1, true))
      speedWalkFrom, speedWalkTo, speedWalkPath = 200, 101, {}
      SENT = nil
      sbo.doSpeedWalk()
      assert(SENT == "n" and speedWalkTo == nil)
    """)


@test
def map_search_box():
    o = Oven()
    o.lua("""LIT = {}; highlightRoom = function(id) LIT[id] = true end; unHighlightRoom = function(id) LIT[id] = nil end
      roomExists = function(id) return id and id < 1000 end
      getRoomArea = function(id) return id < 100 and 1 or 2 end
      getRoomAreaName = function(a) return a == 1 and "Towne of Rune" or "Templeton" end
      getRoomName = function(id) return "a bakery" end
      searchRoom = function(q) if q == "bakery" then return { [5] = "a bakery", [6] = "the bakery", [500] = "Templeton bakery" } end return {} end
      centerview = function() return true end; getPath = function() return false end
      SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      sbo.cfg.mapPanel = true; sbo.cfg.map = false; sbo.mapRoom = 1""")
    o.lua('sbo.createMapPanel()')
    o.lua('WIDGETS["ovenMapSearch"].action("bakery")')
    eq(sorted(o.ev("LIT").keys()), [5, 6], "the matches in the area on show light up")
    st = o.ev("WIDGETS['ovenMapFindStatus'].text")
    assert "2 here" in st and "3 total" in st, st
    o.lua('sbo.centerOn(400)')
    eq(sorted(o.ev("LIT").keys()), [500], "another area: its matches")
    o.lua("""sbo.dbx("INSERT INTO room_npcs (room, key, text, tags, seen, last) VALUES (450, 'b', 'A baker of bakery goods.', '', 1, 1)")
      sbo.mapLearned(); runTimers()""")
    eq(sorted(o.ev("LIT").keys()), [450, 500], "a new match lights up")
    o.lua('WIDGETS["ovenMapFindClear"].click()')
    eq(len(o.ev("LIT")), 0, "cleared")
    eq(o.ev("WIDGETS['ovenMapFindStatus'].text"), "", "status cleared")


@test
def map_search_limits_highlights_and_orders_by_distance():
    o = Oven()
    o.lua(r"""
      local exits, matches = {}, {}
      for id = 1, 100 do
        exits[id] = id > 2 and {w = id - 1} or {}
        if id > 1 then matches[id] = "Match " .. id end
      end
      exits[1] = {n = 70, e = 71}
      exits[70] = {w = 69}
      exits[71] = {e = 72}
      MAPSTUB(exits)
      getRoomArea = function(id) return id <= 80 and 1 or id end
      getRoomAreaName = function() return "Test area" end
      getRoomName = function(id) return matches[id] or "Here" end
      getRoomCoordinates = function(id) return id, 0, 0 end
      sbo.runTargets = function() return {} end
      searchRoom = function() return matches end
      local lit = {}
      highlightRoom = function(id) lit[id] = true end
      unHighlightRoom = function(id) lit[id] = nil end
      sbo.mapRoom, sbo.mapCenter, sbo.mapMode = 1, 1, "local"
      sbo.viewOut = function(rows) ROWS = rows end
      sbo.mapSearch("match")
      assert(sbo.mapSearchCount.all == 99 and #sbo.mapSearchLit == 25)
      assert(#sbo.mapSearchShown == 25 and sbo.mapSearchShown[1] == 70 and sbo.mapSearchShown[2] == 71)
      assert(lit[70] and not lit[2] and not lit[99])
      assert(table.concat(sbo.segsToDecho(ROWS), "\n"):find("closest 25 of 99", 1, true))
      local nearest, total = sbo.mapSearchRank({81, 82})
      assert(total == 2)
      sbo.worldPos = function() return {map = "Alyria", x = 10, y = 10} end
      sbo.dbx("INSERT INTO room_xy (room, map, x, y) VALUES (81, 'Alyria', 50, 10), (82, 'Alyria', 12, 10)")
      nearest = sbo.mapSearchRank({81, 82})
      assert(nearest[1] == 82 and nearest[2] == 81)
      sbo.placesFind("match")
      assert(sbo.mapSearchCount.all == 99 and #sbo.mapSearchLit == 25)
    """)


@test
def ways_require_a_confirmed_response():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {}, [101] = {}, [102] = {}})
      sbo.cfg.promptPattern = "<%d+hp"
      function AT(id)
        sbo.mapRoom = id
        gmcp.room = { info = {num = tostring(id), wilds = "false"} }
        sbo.wayRoom()
      end
      AT(100); sbo.onSend(nil, "enter portal"); AT(101)
    """)
    o.feed("<1209hp 1300sp 1300st>")
    assert not o.rows("SELECT * FROM room_enters")
    eq(o.ev("sbo.cfg.exitCandidates['100:enter portal'].to"), 101)
    o.lua('AT(100); sbo.onSend(nil, "enter mirror"); AT(102)')
    o.feed("You step through the mirror.", "You follow Visage.", "<1209hp 1300sp 1300st>")
    assert not o.rows("SELECT * FROM room_enters")
    eq(o.ev("sbo.cfg.exitCandidates['100:enter mirror']"), None)
    o.lua('AT(100); sbo.onSend(nil, "enter mirror")')
    o.feed("You do not see a mirror here.", "<1209hp 1300sp 1300st>")
    o.lua('AT(102)')
    o.feed("<1209hp 1300sp 1300st>")
    assert not o.rows("SELECT * FROM room_enters")
    eq(o.ev("sbo.cfg.exitCandidates['100:enter mirror']"), None)
    o.lua('AT(100); sbo.onSend(nil, "enter mirror"); sbo.onSend(nil, "look"); AT(102)')
    o.feed("You step through the mirror.", "<1209hp 1300sp 1300st>")
    assert not o.rows("SELECT * FROM room_enters")
    o.lua('sbo.storeWay(100, 101, "enter portal")')
    eq(o.rows("SELECT dest FROM room_enters")[0]["dest"], 101)
    eq(o.ev("sbo.cfg.exitCandidates['100:enter portal']"), None)


@test
def wilderness_water_crossings_end_on_land():
    o = Oven()
    o.lua("""
      local land = {[1] = true, [15] = true, [19] = true, [20] = true}
      local dry = {cost = function(cell) return land[cell] and 1 end}
      local path = {}
      for i = 1, 15 do path[i] = i end
      assert(sbo.wildWaterTiles(path, dry) == 13)
      land[15] = nil
      assert(not sbo.wildWaterTiles(path, dry), "cannot end in water")
      for i = 16, 19 do path[i] = i end
      assert(sbo.wildWaterTiles(path, dry) == 17, "no length limit: water is walked like land")
      land[1] = nil
      assert(sbo.wildWaterTiles(path, dry) == 17, "may start in water when it ends on land")
      assert(sbo.wildWaterTiles({19, 20}, dry) == 0)
    """)


@test
def templeton_walk_stops_at_open_ocean():
    o = Oven()
    o.lua(r"""
      local road, surf, ocean, goal = 2309054, 2306753, 2212412, 2210111
      local function arrive(id, terrain, color, wilds)
        gmcp.room.info = {
          num = tostring(id), name = "Templeton coast", zone = "Alyria", terrain = terrain,
          wilds = wilds, coord = {name = "Alyria", x = 1619, y = 541, sym = "~", color = color}
        }
        sbo.onRoom()
      end
      MAPSTUB({[road] = {nw = surf}, [surf] = {nw = ocean}, [ocean] = {nw = goal}, [goal] = {}})
      centerview = function() return true end
      gmcp = {room = {}}
      sbo.worldOnRoom = function() end
      sbo.signThen = function(_, fn) fn() end
      sbo.worldPos = function(id) return {map = "Alyria", x = id == ocean and 1 or 0, y = 0} end
      sbo.worldImage = function()
        return {data = string.char(255, 255, 0, 255, 0, 0), w = 2, h = 1, off = 0, row = 6}
      end
      sbo.gridBlocked = function() return {} end
      sbo.cfg.world = {
        terrain = {["00ffff"] = "salt water", ["0000ff"] = "deep water"},
        look = {["00ffff"] = {sym = "~", col = "|C"}, ["0000ff"] = {sym = "~", col = "|B"}}
      }
      -- open ocean is what the game names so; blue salt water is walked (Hellbent's gate is across it)
      assert(not sbo.openOcean("salt water", {sym = "~", col = "|B"}) and sbo.openOcean("deep water"))
      local G = sbo.gridCosts("Alyria")
      assert(G.cost(0) and not G.cost(1))
      assert(not sbo.gridLegDirs("Alyria", 0, 0, 1, 0))
      sbo.recordRouteFailure = function(from, targets, details)
        assert(targets[1] == goal)
        FAILURE = details[1]
      end
      local sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      arrive(road, "paved road", "|D", "true")
      speedWalkTo = goal
      sbo.doSpeedWalk()
      assert(#sent == 0 and FAILURE:find("map double-click", 1, true))

      -- An unlearned bitmap color permits the first ocean step, until live GMCP reveals it.
      sbo.cfg.world.look["0000ff"], sbo.cfg.world.terrain["0000ff"] = nil, nil
      speedWalkTo = goal
      sbo.doSpeedWalk()
      arrive(surf, "salt water", "|C", "true")
      assert(#sent == 2 and sbo.walk)
      arrive(ocean, "deep water", "|B", "true")
      assert(#sent == 2 and not sbo.walk and FAILURE:find("#" .. ocean, 1, true))

      arrive(road, "paved road", "|D", "true")
      sbo.trip = {targets = {goal}, used = {}}
      sbo.walkDirs({"nw", "nw", "nw"})
      sbo.dirWalk.wildOnly = true
      arrive(surf, "salt water", "|C", "true")
      arrive(ocean, "deep water", "|B", "true")
      assert(#sent == 4 and not sbo.trip and not sbo.dirWalk and FAILURE:find("sbo go", 1, true))
    """)


@test
def a_wall_next_to_you_in_the_wilds_is_walked_round_without_planning_again():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      W, H = 10, 10
      sbo.worldImage = function() return { data = string.rep(string.char(10, 20, 30), W * H), w = W, h = H, off = 0, row = W * 3 } end
      sbo.worldPos = function(id) if id and id >= 1000 and id < 1100 then return { map = "Sigil Underground", x = (id - 1000) % W, y = math.floor((id - 1000) / W) } end end
      sbo.isWildRoom = function(id) return id and id >= 1000 and id < 1100 end
      sbo.cfg.world = { terrain = { ["1e140a"] = "gravel road" } }
      WALLS = {}
      sbo.gridBlocked = function() return WALLS end
      sbo.gridBlockedCache = nil
      -- (from 2,5 east to 6,5: a wall east of 3,5)
      local G = sbo.gridCosts("Sigil Underground")
      WALLS[(5 * W + 3) * 8 + sbo.GRID_DIR.e - 1] = true
      ROUND, N = sbo.wildDetourDirs(1000 + 5 * W + 3, { "e", "e", "e" }, { w = "1", ne = "1", se = "1", n = "1", s = "1", nw = "1", sw = "1" })
    """)
    rnd = list(o.ev("ROUND").values())
    x, y = 3, 5
    D = {"n": (0, -1), "s": (0, 1), "e": (1, 0), "w": (-1, 0), "ne": (1, -1), "nw": (-1, -1), "se": (1, 1), "sw": (-1, 1)}
    assert rnd[0] != "e", rnd
    for d in rnd: x, y = x + D[d][0], y + D[d][1]
    eq((x, y), (6, 5), "back on the path, at its end")
    eq(o.ev("N"), 3, "it replaces the three blocked steps")
    # on a trip: the walk goes round it, no planning again
    o.lua("""
      CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.trip = { targets = { 1056 }, used = {}, legs = 0 }
      sent = {}; sbo.sendOwn = function(c) sent[#sent + 1] = c end
      sbo.signThen = function(_, fn) fn() end
      sbo.mapRoom = 1053
      gmcp.room = { info = { num = "1053", wilds = "true", exits = { w = "1052", ne = "1044", se = "1064", n = "1043", s = "1063" } } }
      sbo.walkDirs({ "e", "e", "e" }, function() DONE = true end)
    """)
    eq(o.ev("CONT"), 0, "not planned again")
    assert o.ev("sent[1]") in ("ne", "se"), o.ev("sent[1]")
    eq(o.ev("#sbo.dirWalk.dirs"), len(rnd), "the walk's rest: the way round")


@test
def places_far_apart_in_the_wilds_are_joined_by_a_long_walk():
    o = Oven()
    o.lua("""
      MAPSTUB({ [500] = {}, [600] = {} })
      W, H = 700, 20
      sbo.worldImage = function() return { data = string.rep(string.char(10, 20, 30), W * H), w = W, h = H, off = 0, row = W * 3 } end
      sbo.isWildRoom = function(id) return id and id >= 100000 end
      sbo.worldPos = function(id)
        if id and id >= 100000 then return { map = "Sigil Underground", x = (id - 100000) % W, y = math.floor((id - 100000) / W) } end
        if id == 500 or id == 600 then return { map = "Sigil Underground", x = 0, y = 0 } end
      end
      sbo.cfg.world = { terrain = { ["1e140a"] = "gravel road" } }
      sbo.gridBlocked = function() return {} end
      sbo.placeKey = function(id) return id end
      -- (Gath at the west end, Renn 600 cells east: further than any walk the planner tries)
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, out, map, x, y, t) VALUES (%s, 500, 'sw', 'ne', 'Sigil Underground', 10, 10, 1)", 100000 + 10 * W + 10)
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, out, map, x, y, t) VALUES (%s, 600, 's', 'n', 'Sigil Underground', 610, 10, 1)", 100000 + 10 * W + 610)
      BRIDGES = sbo.longWildBridges(500, { 600 }, {})
    """)
    eq(o.ev("#BRIDGES"), 1)
    eq(o.ev("#BRIDGES[1].dirs"), 600, "600 cells, walked")
    eq(o.ev("BRIDGES[1].from"), 100000 + 10 * 700 + 10, "from Gath's door")
    eq(o.ev("BRIDGES[1].to"), 100000 + 10 * 700 + 610, "to Renn's")


@test
def the_sigil_underground_is_planned_on_annwns_rock():
    o = Oven()
    folder = Path(o.home) / "oven_maps"
    folder.mkdir(exist_ok=True)
    import struct
    def bmp(path, w, h, colour_at):
        row = (w * 3 + 3) // 4 * 4
        data = bytearray()
        for y in range(h - 1, -1, -1):
            line = bytearray()
            for x in range(w): line += bytes(colour_at(x, y)[::-1])
            data += line + b"\0" * (row - len(line))
        head = b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(data), 0, 0, 0, 0)
        open(path, "wb").write(head + data)
    # the game's: one colour; Annwn's: a tunnel along y = 2, rock elsewhere
    bmp(folder / "sigilug.bmp", 8, 5, lambda x, y: (0x73, 0x3b, 0x71))
    bmp(folder / "sigilug-annwn-20261023.bmp", 8, 5, lambda x, y: (128, 128, 128) if y == 2 else (0, 0, 0))
    o.lua("""
      sbo.cfg.world = { offsets = { ["Sigil Underground"] = 5000 }, terrain = { ["733b71"] = "gravel road" } }
      sbo.worldFileFor = function(name) return { file = "sigilug.bmp" } end
      sbo.gridBlocked = function() return {} end
      sbo.dbx("INSERT OR REPLACE INTO wild_blocked (room, dir, t) VALUES (%s, 'n', 1)", 5000 + 4 * 8 + 6)   -- (stood in, at 6,4)
      local G = sbo.gridCosts("Sigil Underground")
      TUNNEL, ROCK, STOOD = G.cost(2 * 8 + 3) ~= nil, G.cost(0 * 8 + 3) ~= nil, G.cost(4 * 8 + 6) ~= nil
      local base = sbo.worldImage("Sigil Underground", true)
      BASE_UNTOUCHED = not base.rock
    """)
    assert o.ev("TUNNEL"), "the tunnel is walked"
    assert not o.ev("ROCK"), "rock isn't"
    assert o.ev("STOOD"), "a cell you've stood in is open, rock on Annwn's or not"
    assert o.ev("BASE_UNTOUCHED"), "the game's own bitmap is kept for colours and the view"
    assert (folder / "sigilug-route.bmp").exists(), "saved for the Rust planner"


@test
def no_rest_is_tried_in_the_sigil_undergrounds_wilds():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.isWildRoom = function(id) return id >= 17000000 end
      sbo.worldPos = function(id) return { map = id >= 17000000 and "Sigil Underground" or "Alyria", x = 1, y = 1 } end
      sbo.cfg.stNoRegen = {}
      sbo.lastStatusPrompt = "<3016hp 2246sp 100st>"
      sbo.inGame = function() return true end
      sbo.stNow = function() return 100 end
      sbo.stMax = function() return 1500 end
      sent = {}; sbo.sendOwn = function(c) sent[#sent + 1] = c end
      sbo.herbalEat = function(name) sent[#sent + 1] = "eat " .. name end
      gmcp.room = { info = { num = "17000001" } }; sbo.mapRoom = 17000001
      sbo.stRest(800, function() end, "before the walk")
    """)
    eq(o.ev("sent[1]"), "eat refresh", "refresh, not rest")
    o.lua("sbo.stResting = nil; sent = {}; gmcp.room = { info = { num = '500' } }; sbo.mapRoom = 500; sbo.stRest(800, function() end)")
    eq(o.ev("sent[1]"), "rest", "inside a place: rest")


@test
def water_that_needs_a_vessel_is_routed_round_but_water_you_swim_isnt():
    o = Oven()
    folder = Path(o.home) / "oven_maps"
    folder.mkdir(exist_ok=True)
    import struct
    def bmp(path, w, h, colour_at):
        row = (w * 3 + 3) // 4 * 4
        data = bytearray()
        for y in range(h - 1, -1, -1):
            line = bytearray()
            for x in range(w): line += bytes(colour_at(x, y)[::-1])
            data += line + b"\0" * (row - len(line))
        head = b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(data), 0, 0, 0, 0)
        open(path, "wb").write(head + data)
    # two pools of Annwn's water: x 1-2 (a lake) and x 5-6 (swum in), land between
    bmp(folder / "sigilug.bmp", 8, 4, lambda x, y: (0x73, 0x3b, 0x71))
    bmp(folder / "sigilug-annwn-20261023.bmp", 8, 4, lambda x, y: (0, 255, 255) if x in (1, 2, 5, 6) else (128, 128, 128))
    o.lua("""
      sbo.cfg.world = { offsets = { ["Sigil Underground"] = 5000 }, terrain = { ["733b71"] = "gravel road" } }
      sbo.cfg.world.vesselImport1 = true
      sbo.worldFileFor = function(name) return { file = "sigilug.bmp" } end
      sbo.isWildRoom = function(id) return id >= 5000 end
      sbo.worldPos = function(id) return { map = "Sigil Underground", x = (id - 5000) % 8, y = math.floor((id - 5000) / 8) } end
      sbo.gridBlocked = function() return {} end
      sbo.dbx("INSERT OR REPLACE INTO wild_blocked (room, dir, t) VALUES (%s, 'n', 1)", 5000 + 1 * 8 + 6)   -- (swum in, at 6,1)
      local G = sbo.gridCosts("Sigil Underground")
      BEFORE = G.cost(2 * 8 + 1) ~= nil
      -- refused: from 3,2 west into the lake
      sbo.mapRoom = 5000 + 2 * 8 + 3
      sbo.lastMoveSent = { dir = "w", from = sbo.mapRoom }
      sbo.vesselNote(sbo.mapRoom, "w")
      G = sbo.gridCosts("Sigil Underground")
      LAKE, LAKE_FAR, SWUM, LAND = G.cost(2 * 8 + 2) ~= nil, G.cost(0 * 8 + 1) ~= nil, G.cost(3 * 8 + 5) ~= nil, G.cost(2 * 8 + 4) ~= nil
    """)
    assert o.ev("BEFORE"), "water's swum until refused"
    assert not o.ev("LAKE") and not o.ev("LAKE_FAR"), "the refused pool, all of it, is routed round"
    assert o.ev("SWUM"), "a pool you've been in stays open"
    assert o.ev("LAND")


@test
def trip_avoids_deep_water_after_sailing_refusal_and_reuses_recall_check():
    o = Oven()
    o.lua("""
      sbo.mapRoom = 2532016
      sbo.trip = {targets = {10490}, used = {}, rest = {}, legs = 0}
      sbo.dirWalk = {wildOnly = true}
      sbo.worldImage = function()
        return {data = string.char(255, 0, 0, 0, 255, 0, 0, 0), w = 2, h = 1, off = 0, row = 8}
      end
      sbo.gridBlocked = function() return {} end
      sbo.cfg.world = {terrain = {["0000ff"] = "salt water", ["00ff00"] = "plain"}}
      assert(sbo.gridCosts("Alyria").cost(0))
      CONTINUE = sbo.tripContinue
      sbo.tripContinue = function()
        assert(sbo.trip.used.noSailing and not sbo.trip.rest)
        REPLANS = (REPLANS or 0) + 1
      end
    """)
    o.feed("You need a sailing vessel to go there.")
    o.lua("""
      runTimers()
      assert(REPLANS == 1 and not sbo.dirWalk)
      local G = sbo.gridCosts("Alyria", sbo.trip.used.noSailing)
      assert(not G.cost(0) and G.cost(1))
      assert(not sbo.gridLegCost("Alyria", 1, 0, 0, 0, G))
    """)
    o.lua("""
      sbo.placeKey = function() end
      sbo.worldPos = function() return {map = "Alyria", x = 1, y = 0} end
      sbo.recallToAsk = function() return true end
      sbo.recallRefresh = function(fn)
        ASKED = (ASKED or 0) + 1
        fn()
      end
      sbo.planTrip = function(here)
        return {legs = {{kind = "run", name = "rune", from = here, to = 10490}}, cost = 1, gold = 0}
      end
      sbo.legStart = function() end
    """)
    o.lua("""
      local walk = sbo.walkDirs
      sbo.walkDirs = function(dirs)
        assert(table.concat(dirs, ",") == "se,e")
        RETREATED = true
      end
      sbo.trip.sailingRetreat = {"e", "se"}
      CONTINUE()
      assert(RETREATED)
      sbo.walkDirs = walk
    """)
    o.lua("sbo.tripContinue = CONTINUE")
    o.lua("sbo.tripContinue(); sbo.mapRoom = 2529715; sbo.tripContinue(); assert(ASKED == 1)")


@test
def trip_replans_after_a_special_exit_fails():
    o = Oven()
    o.lua("""
      MAPSTUB({[100] = {["enter portal"] = 101}, [101] = {}})
      sbo.mapRoom = 100
      local trip = {targets = {101}, used = {}}
      sbo.trip = trip
      sbo.tripContinue = function()
        assert(sbo.trip == trip and trip.targets[1] == 101)
        assert(not sbo.mapSteps(100, false, nil, trip.used)[101])
        REPLANNED = true
      end
      sbo.legStart({kind = "step", from = 100, to = 101, cmd = "enter portal"}, trip)
      runTimers()
      assert(REPLANNED)
      sbo.windowSave("exit failure")
    """)
    assert "exit 'enter portal' did not reach #101" in (Path(o.home) / "oven_record.txt").read_text()


@test
def travel_rejects_a_false_shortcut_through_death_limbo():
    o = Oven()
    o.lua("""
      local sigil, kolvir, rune, limbo = 3881069, 3324605, 2809518, 5836
      MAPSTUB({[sigil] = {}, [kolvir] = {softbuns = limbo}, [limbo] = {up = rune}, [rune] = {}})
      getRoomName = function(id) return id == limbo and "Limbo" or tostring(id) end
      getRoomArea = function() return 1 end
      getRoomAreaName = function() return "Alyria" end
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y) VALUES (3324605, 5836, 'softbuns', 'Alyria', 571, 984)")
      sbo.dbx("INSERT INTO room_enters (room, cmd, dest) VALUES (3324605, 'softbuns', 5836)")
      sbo.worldPos = function() end
      sbo.tripEdges = function()
        return {{from = sigil, to = kolvir, run = "newkolvir"}, {from = sigil, to = rune, run = "rune"},
          {from = kolvir, to = rune, run = "rune"}}
      end
      sbo.stRunRooms = function(from, to)
        return to == kolvir and 360 or (from == sigil and 742 or 411), true
      end
      sbo.runForArea = function() end
      assert(#sbo.allGates() == 0)
      assert(not sbo.mapSteps(kolvir)[limbo] and sbo.mapSteps(limbo)[rune] == 1)
      local plan = sbo.planTrip(sigil, {rune})
      assert(#plan.legs == 1 and plan.legs[1].name == "rune")
      plan = sbo.planTrip(kolvir, {rune})
      assert(#plan.legs == 1 and plan.legs[1].name == "rune")
      sbo.worldPos = function() return {map = "Alyria", x = 435, y = 1226} end
      sbo.wayAttempt = {from = sigil, to = limbo, cmd = "enter portal", proof = true, at = 0}
      sbo.wayPrompt(limbo)
      assert(not sbo.dbRow("SELECT cmd FROM entrances WHERE wild = 3881069 AND room = 5836"))
    """)


@test
def travel_ignores_saved_chat_room_transitions():
    o = Oven()
    o.lua("""
      MAPSTUB({[111190] = {["chat enter"] = 26941, ["enter portal"] = 500},
        [26941] = {["chat exit"] = 111190}, [500] = {}})
      assert(not sbo.wayCommand("chat enter") and not sbo.wayCommand("chat exit"))
      local graph = sbo.roomGraph()
      assert(#graph.fwd[111190] == 1 and graph.fwd[111190][1][2] == "enter portal")
      assert(#graph.fwd[26941] == 0)
      assert(not sbo.mapSteps(111190)[26941] and sbo.mapSteps(111190)[500] == 1)
    """)


@test
def travel_rebuilds_cached_exits_after_an_in_session_update():
    previous = previous_release()
    if not previous:
        return "skipped (no previous release in git)"
    o = Oven(prev=previous.replace("@@REPO@@", "x/y") + """
      MAPSTUB({[111190] = {["chat enter"] = 26941, ["enter portal"] = 500},
        [26941] = {["chat exit"] = 111190}, [500] = {}})
      sbo.roomGraphCache = {
        fwd = {[111190] = {{26941, "chat enter"}}, [26941] = {{111190, "chat exit"}}},
        rev = {}, at = os.time(),
      }
      assert(sbo.roomGraph().fwd[111190][1][2] == "chat enter")
    """)
    assert o.ev("sbo.roomGraph().fwd[111190][1][2]") == "enter portal"
    assert o.ev("#sbo.roomGraph().fwd[26941]") == 0


@test
def map_exit_preparation_waits_for_reply_then_verifies_arrival():
    o = Oven()
    o.lua("""
      MAPSTUB({[40112] = {n = 40113}, [40113] = {s = 40112}, [40114] = {}})
      centerview = function() end
      getRoomName = function(id) return "Room " .. id end
      lockExit = function() end
      saveMap = function() return true end
      addSpecialExit = function(room, dest, cmd) MAP_EXITS[room][cmd] = dest end
      removeSpecialExit = function(room, cmd) MAP_EXITS[room][cmd] = nil end
      hasExitLock = function(room, dir) return room == 40112 and dir == "north" end
      sbo.mapRoom = 40112
      gmcp = {room = {info = {num = "40112"}}}
      sbo.command("map exits add n say gate")
      local command = "oven-prep:n say gate"
      local edges = sbo.roomGraph().fwd[40112]
      assert(#edges == 1 and edges[1][1] == 40113 and edges[1][2] == command)
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT+1] = cmd end
      sbo.walkDirs({command}, function() DONE = true end, 40113)
      assert(table.concat(SENT, ",") == "say gate" and not DONE)
      sbo.preparedPrompt()
      for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end
      assert(table.concat(SENT, ",") == "say gate,n" and not DONE)
      gmcp.room.info.num = "40113"
      sbo.onRoom()
      runTimers()
      assert(DONE)
      gmcp.room.info.num, sbo.mapRoom = "40112", 40112
      SENT = {}
      sbo.walkDirs({"n"}, function() error("must not arrive") end, 40113)
      assert(table.concat(SENT, ",") == "say gate")
      sbo.preparedPrompt()
      for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end
      sbo.doorLocked("You attempt to open the north gate, but it is locked.")
      assert(not sbo.dirWalk)
      sbo.command("map exits remove n")
      assert(not MAP_EXITS[40112][command] and #sbo.roomGraph().fwd[40112] == 0)
    """)


@test
def route_barrier_keeps_the_goal_and_handles_the_doorway():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {e = 2}, [2] = {se = 3}, [3] = {sw = 4}, [4] = {}})
      getRoomName = function(id) return "Room " .. id end
      roomLocked = function() return false end
      hasExitLock = function(room) return room == 2 end
      local response = "route 1 1 0|Walk 1 2 1 1 1 0 0 - 2:65|Barrier 2 3 0 0 0 0 0 7365:4"
      assert(not sbo.routeSnapshotDecode(response, {}, 1, {4}))
      local plan = assert(sbo.routeSnapshotDecode(response, {}, 1, {4}, nil, nil, nil, true))
      assert(plan.blockedGoal == 4 and #plan.legs == 2 and plan.legs[1].to == 2)
      assert(not sbo.routeSnapshotDecode(response, {}, 1, {3}, nil, nil, nil, true))

      local door = plan.legs[2]
      local sent = {}
      sbo.sendOwn = function(command) sent[#sent + 1] = command end
      sbo.mapRoom = 2
      gmcp.room = {info = {num = "2", exits = {se = -99}}}
      sbo.trip = {}
      sbo.legStart(door, sbo.trip)
      assert(not sbo.trip and #sent == 0)

      sbo.preparedByRoom = {[2] = {se = "say gate"}}
      sbo.trip = {}
      gmcp.room.info.exits.se = 3
      sbo.legStart(door, sbo.trip)
      assert(sent[1] == "se" and #sent == 1)
      sbo.wrongDir("se")
      for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end
      assert(sent[2] == "say gate")
      sbo.preparedPrompt()
      for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end
      assert(sent[3] == "se")
      sbo.wrongDir("se")
      assert(not sbo.trip and not sbo.dirWalk)
    """)


@test
def garden_partial_route_warns_and_keeps_the_quest_destination():
    o = Oven()
    o.lua("""
      MAPSTUB({[61967] = {}, [73290] = {}, [73313] = {}})
      sbo.mapRoom = 61967
      sbo.placeLabel = function() return "Xaventry" end
      getRoomName = function(id) return "Room " .. id end
      sbo.recallToAsk = function() return false end
      sbo.worldgateCells = function() return nil, nil, 0 end
      sbo.routeJob = {}
      local calls = {}
      sbo.callTripPlanner = function(here, targets, used)
        calls[#calls + 1] = { targets[1], used.barriers }
        if targets[1] == 73290 then
          return true, { legs = {{kind = "walk", from = here, to = 73290, n = 12}}, cost = 12, gold = 0 }
        end
        return true
      end
      local output = {}
      sbo.log = function(line) output[#output + 1] = line end
      sbo.goToInner({73313}, function() error("the quest has not been reached") end)
      assert(calls[1][1] == 73313 and calls[2][2] and calls[3][1] == 73290)
      local ask = assert(sbo.goAsk)
      assert(not sbo.trip and ask.id[1] == 73290 and ask.plan.manualGoal == 73313)
      assert(output[#output - 1]:find("<oven_minus>   ⚠ Partial route", 1, true))
      assert(output[#output]:find("y to go", 1, true))
      sbo.goAsk = nil
      local continue = sbo.tripContinue
      sbo.tripContinue = function() end
      sbo.tripStart(ask.id, ask.approval, ask.lines, ask.arrived, ask.goalName, ask.plan)
      sbo.tripContinue = continue
      sbo.mapRoom = 73290
      sbo.tripContinueInner()
      assert(not sbo.trip and sbo.lastRoute.status == "Stopped" and sbo.lastRoute.target == 73313)
      assert(output[#output]:find("Manual", 1, true) or output[#output]:find("Partial route", 1, true))
      sbo.busyWhy = function() end
      sbo.goTo = function(target) RESUME_TARGET = target end
      sbo.goResume()
      assert(RESUME_TARGET == 73313)
    """)


@test
def map_exit_manager_adds_and_removes_exact_edges():
    o = Oven()
    o.lua("""
      MAPSTUB({[28024] = {softbuns = 5836, ["enter panel"] = 200},
        [3324605] = {softbuns = 5836}, [5836] = {}, [200] = {}, [201] = {}})
      addSpecialExit = function(room, dest, cmd) MAP_EXITS[room][cmd] = dest end
      removeSpecialExit = function(room, cmd) MAP_EXITS[room][cmd] = nil end
      getRoomName = function(id) return "Room " .. id end
      printCmdLine = function(text) PREFILL = text end
      SAVES = 0
      saveMap = function() SAVES = SAVES + 1; return true end
      sbo.viewOut = function(rows) EXIT_ROWS = rows end
      sbo.mapRoom = 28024
      sbo.dbx([[INSERT INTO room_enters (room, cmd, dest) VALUES
        (28024, 'softbuns', 5836), (28024, 'enter stairs', 200), (3324605, 'softbuns', 5836)]])
      sbo.command("map exits 28024")
      function action(label, hint)
        for _, row in ipairs(EXIT_ROWS) do
          for _, seg in ipairs(row) do
            if seg[2] == label and (not hint or seg.hint == hint) then return seg.action end
          end
        end
      end
      action("[Add]")()
      assert(PREFILL == "sbo map exits add 28024 ")
      local remove = action("[Remove]", "Remove 'softbuns' from #28024")
      assert(remove and action("[Remove]", "Remove 'enter stairs' from #28024"))
      MAP_EXITS[28024].softbuns = 201
      remove()
      assert(SAVES == 0 and MAP_EXITS[28024].softbuns == 201)
      MAP_EXITS[28024].softbuns = 5836
      sbo.roomGraph()
      remove()
      assert(SAVES == 1 and not sbo.roomGraphCache)
      assert(not MAP_EXITS[28024].softbuns and MAP_EXITS[28024]["enter panel"] == 200)
      assert(MAP_EXITS[3324605].softbuns == 5836)
      assert(not sbo.dbRow("SELECT dest FROM room_enters WHERE room = 28024 AND cmd = 'softbuns'"))
      action("[Remove]", "Remove 'enter stairs' from #28024")()
      assert(SAVES == 1 and not sbo.dbRow("SELECT dest FROM room_enters WHERE cmd = 'enter stairs'"))
      sbo.command("map exits add 28024 201 enter trapdoor")
      assert(SAVES == 2 and MAP_EXITS[28024]["enter trapdoor"] == 201)
      sbo.command("map exits add 28024 200 enter trapdoor")
      assert(SAVES == 2 and MAP_EXITS[28024]["enter trapdoor"] == 201)
      sbo.command("map exits remove 3324605 softbuns")
      assert(SAVES == 3 and not MAP_EXITS[3324605].softbuns)
      assert(not sbo.dbRow("SELECT dest FROM room_enters WHERE room = 3324605 AND cmd = 'softbuns'"))
    """)


@test
def map_exit_manager_removes_selected_matches_in_one_save():
    o = Oven()
    o.lua("""
      local rooms = {[500] = {}, [501] = {}}
      for id = 100, 120 do rooms[id] = {["chat enter"] = 500, ["enter portal"] = 501} end
      MAPSTUB(rooms)
      removeSpecialExit = function(room, cmd) MAP_EXITS[room][cmd] = nil end
      getRoomName = function(id) return "Room " .. id end
      printCmdLine = function(text) PREFILL = text end
      SAVES = 0
      saveMap = function() SAVES = SAVES + 1; return true end
      sbo.viewOut = function(rows) EXIT_ROWS = rows end
      sbo.dbx("INSERT INTO room_enters (room, cmd, dest) VALUES (110, 'chat enter', 500)")
      local function click(label)
        for _, row in ipairs(EXIT_ROWS) do
          for _, seg in ipairs(row) do
            if seg[2] == label and seg.action then return seg.action() end
          end
        end
        error("missing " .. label)
      end
      sbo.command("map exits")
      click("[Search]")
      assert(PREFILL == "sbo map exits find ")
      sbo.command("map exits find CHAT")
      click("[Next]")
      click("[ ] ")
      click("[Remove selected]")
      assert(SAVES == 0 and MAP_EXITS[120]["chat enter"] == 500)
      click("[Cancel]")
      click("[Select all matches]")
      click("[Remove selected]")
      assert(SAVES == 0)
      click("[Confirm removal]")
      assert(SAVES == 1 and not sbo.dbRow("SELECT dest FROM room_enters WHERE room = 110"))
      for id = 100, 120 do
        assert(not MAP_EXITS[id]["chat enter"] and MAP_EXITS[id]["enter portal"] == 501)
      end
    """)


@test
def map_exit_paging_updates_the_mirrored_console():
    o = Oven()
    o.lua("""
      local rooms = {[500] = {}}
      for id = 100, 120 do rooms[id] = {["enter portal"] = 500} end
      MAPSTUB(rooms)
      getRoomName = function(id) return "Room " .. id end
      sbo.cfg.window, sbo.cfg.mirror.view = true, true
      local log = {}
      echo = function(window, text) if window == "main" and text then log[#log+1] = text end end
      echoLink = function(window, label, action)
        if window == "main" then
          log[#log+1] = label
          if label == "[Next]" then NEXT = action end
          if label == "[Previous] " then PREVIOUS = action end
        end
      end
      sbo.command("map exits")
      assert(table.concat(log):find("1–20 of 21", 1, true))
      local history = #sbo.viewHist
      log = {}
      NEXT()
      assert(table.concat(log):find("21–21 of 21", 1, true) and #sbo.viewHist == history)
      sbo.cfg.mirror.view = false
      log = {}
      PREVIOUS()
      assert(#log == 0 and #sbo.viewHist == history)
    """)


@test
def map_reset_current_automap():
    o = Oven()
    o.lua("""roomExists = function() return false end
      sbo.createMapPanel()
      local removed = {}
      local fail = true
      local areas = { ["Oven: Hidden"] = 37, ["Oven: Other"] = 39 }
      getAreaTable = function() return areas end
      deleteArea = function(id)
        if fail then return nil, "cannot delete area" end
        removed[#removed + 1] = id
        areas["Oven: Hidden"] = nil
        -- Some Mudlet builds do not return a success value.
      end
      local reset = WIDGETS.ovenMapResetAuto
      local click = reset.click
      click()
      assert(#removed == 0 and reset.text == "No automap")
      local limbo = {}
      sbo.limboMap = limbo
      sbo.tempMap = {area = 36, zone = "Hidden"}
      sbo.roomGraphCache = {}
      click()
      assert(reset.text == "Reset failed" and sbo.tempMap.area == 36)
      fail = false
      sbo.mapMode = "world"
      sbo.mapRoomId = function()
        assert(not sbo.tempMap and not sbo.roomGraphCache)
        sbo.tempMap = {area = 38}
        return 2000000123
      end
      sbo.centerOn = function(id) assert(id == 2000000123 and sbo.mapMode == "local") end
      click()
      assert(#removed == 1 and removed[1] == 37 and reset.text == "Reset done")
      assert(sbo.tempMap.area == 38 and sbo.limboMap == limbo and areas["Oven: Other"] == 39)
      gmcp.room = {info={num=-99, zone="Limbo Maze", name="A Maze of Twisty Passages", exits={n=-99}}}
      sbo.tempMap = nil
      sbo.limbo = {map = limbo}
      sbo.onRoom = function()
        assert(not sbo.limboMap and not sbo.limbo and sbo.mapAwaitLimboRoom)
        assert(sbo.mapInLimbo and not sbo.mapRoom and not sbo.mapSearchFocus)
        REDRAWN = true
      end
      click()
      assert(REDRAWN and reset.text == "Reset done")
    """)


@test
def combat_plan_toggles_are_independent_by_plan_and_character():
    o = Oven()
    o.lua(r"""
      sbo.characterName = "first"
      sbo.cfg.abilitiesRead = 6
      sbo.cfg.abilities = {armor={kind="spell",tags="Buff",duration=60,time=2,mods={ar=3}},
        ["spell shield"]={kind="spell",tags="Buff",duration=20,time=4,reagents="1 earth reagent"}}
      sbo.formatters.skills({"[ # ] [ Spell Name ]", "1 armor  AIR 20 10% 80%",
        "2 spell shield  NEG 100 50% 75%"}, 100)
      function PLAN(who, profile, plan, details)
        local lines = {}
        for _, row in ipairs(sbo.combatPlanLines(who, profile, plan or {}, 100, details)) do
          for _, segment in ipairs(row) do lines[#lines + 1] = segment[2] end
          lines[#lines + 1] = "\n"
        end
        return table.concat(lines)
      end
      assert(PLAN("first", "general"):find("1. armor", 1, true))
      sbo.command("combat plan general off armor")
      assert(sbo.cfg.combatPlans.first.general.off.armor)
      assert(not PLAN("first", "general", sbo.cfg.combatPlans.first.general):find("1. armor", 1, true))
      sbo.command("combat plan boss traits spells")
      local boss = PLAN("first", "boss", sbo.cfg.combatPlans.first.boss)
      assert(boss:find("1. armor", 1, true) < boss:find("2. spell shield", 1, true))
      sbo.command("combat plan boss reagents off")
      assert(PLAN("first", "boss", sbo.cfg.combatPlans.first.boss):find("1. armor", 1, true))
      assert(not PLAN("first", "boss", sbo.cfg.combatPlans.first.boss):find("spell shield", 1, true))
      assert(PLAN("first", "boss", sbo.cfg.combatPlans.first.boss, true):find("spell shield", 1, true))
      sbo.characterName = "second"
      assert(not PLAN("second", "general"):find("armor", 1, true))
      sbo.formatters.skills({"[ # ] [ Spell Name ]", "1 armor  AIR 20 10% 62%"}, 100)
      sbo.command("combat plan general")
      assert(not sbo.cfg.combatPlans.second.general.off)
      assert(PLAN("second", "general", nil, true):find("62%", 1, true))
      assert(not PLAN("second", "boss"):find("spell shield", 1, true))
      sbo.characterName = "first"
      sbo.command("combat plan general on armor")
      assert(not sbo.cfg.combatPlans.first.general.off.armor)
      assert(PLAN("first", "general", nil, true):find("80%", 1, true))
    """)


@test
def combat_plan_uses_measured_amounts_and_recalculates_the_survival_scenario():
    o = Oven()
    o.lua(r"""
      sbo.characterName, sbo.combatPlanScoreOwner, sbo.combatPlanGearOwner = "first", "first", "first"
      sbo.cfg.maxes = {hp=1000, sp=1000, st=1000}
      sbo.cfg.char = {combat={dmgType="pierce"}}
      sbo.cfg.abilitiesRead = 6
      sbo.cfg.abilities = {
        kick={kind="skill",types="bash",base=2,time=1,st=2000},
        backstab={kind="skill",types="pierce",time=2},
        ["cure light"]={kind="spell",tags="Heal",time=2,sp=40},
      }
      sbo.cfg.combatPlanSkills = {first={kick={lrnd=70},backstab={lrnd=75},["cure light"]={lrnd=80}}}
      local plan = {seconds=20, melee=10, incoming=60,
        measurements={backstab={amount=500}, ["cure light"]={amount=400}}}
      function REPORT(p)
        local out = {}
        for _, row in ipairs(sbo.combatPlanLines("first","combat",p,100)) do
          for _, segment in ipairs(row) do out[#out + 1] = segment[2] end
          out[#out + 1] = "\n"
        end
        return table.concat(out)
      end
      local active = REPORT(plan)
      assert(active:find("Open with backstab",1,true))
      assert(active:match("Uses[^\n]*cure light"))
      assert(not active:match("Uses[^\n]*kick"))
      plan.off = {["cure light"]=true,backstab=true}
      assert(REPORT(plan):find("unable to survive",1,true))
      assert(not REPORT(plan):find("Uses · backstab",1,true))
    """)


@test
def combat_plan_ranks_build_formulas_without_dummy_data_and_keeps_auto_attacks():
    o = Oven()
    o.lua(r"""
      sbo.characterName, sbo.combatPlanScoreOwner, sbo.combatPlanGearOwner = "first", "first", "first"
      sbo.cfg.char = {stats={personality={cur=20}},combat={damage=100,dmgType="pierce"}}
      sbo.cfg.abilities = {
        kick={kind="skill",types="bash",base=2,time=1},
        backstab={kind="skill",types="pierce",time=2},
        ["slit throat"]={kind="skill",time=2},
      }
      sbo.cfg.combatPlanSkills = {first={kick={lrnd=100},backstab={lrnd=80},["slit throat"]={lrnd=75}}}
      sbo.combatClassAnalysis = function() return {["slit throat"]={power=34}} end
      sbo.dummyStats = function() return nil end
      local plan = {seconds=12, melee=10}
      local function report()
        local text = {}
        for _, row in ipairs(sbo.combatPlanLines("first", "combat", plan, 100, true)) do
          for _, segment in ipairs(row) do text[#text + 1] = segment[2] end
        end
        return table.concat(text, " ")
      end
      local both = report()
      assert(both:match("Open with%s+backstab") and both:find("kick ×3",1,true), both)
      assert(both:find("~2160 damage",1,true) and both:find("at 11% HP",1,true), both)
      plan.off = {backstab=true}
      assert(report():find("kick ×4",1,true) and report():find("~600 damage",1,true))
      sbo.cfg.abilities.kick.time = 4
      assert(report():find("kick ×2",1,true) and report():find("~360 damage",1,true))
      plan.threats = {["immune-bash"]=true}
      assert(report():find("~120 damage",1,true) and report():find("target immune",1,true))
      plan.threats = {["blood-kicks"]=true, headless=true}
      plan.freekicks, plan.kicklocation = 0.5, 150
      sbo.cfg.combatPlanSkills.first["martial arts"] = {lrnd=75}
      sbo.affNow = function()
        return {character="first", mods={}, spells={}, byspell={concealment={["damage-kick"]=20}}}
      end
      local modified = report()
      assert(modified:find("~960 damage",1,true) and modified:find("target has no head",1,true), modified)
      plan.off["martial arts"] = true
      assert(report():find("~680 damage",1,true), report())
      plan.resists = {bash=50}
      assert(report():find("~400 damage",1,true), report())
      plan.resists, plan.threats, plan.freekicks = nil, nil, nil
      plan.kickstumble = 100
      plan.seconds = 15
      assert(report():find("recover balance",1,true), report())
      plan.kickstumble, plan.targethp, plan.throatland = nil, 160, 50
      plan.melee, plan.seconds = 0, 12
      sbo.cfg.abilities.kick.time = 1
      plan.measurements = {kick={amount=150}}
      sbo.cfg.abilities.kick.st, plan.st = 5, 5
      assert(report():find("target defeated if Slit Throat lands",1,true), report())
      plan.threats = {headless=true}
      assert(not report():find("slit throat ×",1,true), report())
      plan.throatland, plan.targethp, plan.measurements, plan.threats = nil, nil, nil, nil
      plan.off.backstab, plan.st = nil, 4
      sbo.cfg.abilities.kick = {kind="skill",types="bash",base=4,time=1,st=4,cooldown=30}
      sbo.cfg.abilities["cheap strike"] = {kind="skill",types="bash",base=2.4,time=1,st=2}
      sbo.cfg.combatPlanSkills.first["cheap strike"] = {lrnd=100}
      local search = report()
      assert(search:match("Open with%s+backstab") and search:find("cheap strike ×2",1,true), search)
      plan.off.backstab, plan.off["cheap strike"], plan.st = true, true, nil
      sbo.affNow = function() return nil end
      sbo.cfg.abilities.kick = {kind="skill",types="bash",base=2,time=1}
      sbo.cfg.abilities.concealment = {kind="spell",tags="Buff",time=1,duration=1,mods={["damage-kick"]=100}}
      sbo.cfg.combatPlanSkills.first.concealment = {lrnd=100}
      local setup = report()
      assert(setup:match("Open with%s+concealment") and setup:find("~660 damage",1,true), setup)
      plan.off.concealment = true
      assert(report():find("~480 damage",1,true), report())
    """)


@test
def map_town_by_name():
    # "sbo map vir": the town Vir, not the shop selling "virga pastoris" nor New Kolvir
    o = Oven()
    o.lua("""roomExists = function(id) return id ~= nil end
      getAreaTable = function() return { ["Vir"] = 7, ["New Kolvir"] = 8, ["The Towne of Rune"] = 9 } end
      getAreaExits = function(a) if a == 7 then return { 701, 702 } end if a == 8 then return { 801 } end return {} end
      getAreaRooms = function(a) return { a * 100 } end
      getRoomArea = function(id) return math.floor(id / 100) end
      getRoomAreaName = function(a) return ({ [7] = "Vir", [8] = "New Kolvir", [1] = "Towne of Rune" })[a] or "" end
      getRoomName = function(id) return "room " .. id end
      searchRoom = function() return {} end
      SHOWN = nil; sbo.mapShow = function(id) SHOWN = id end
      local X = { [150] = { e = 151, w = 149, s = 160 }, [151] = { e = 152 }, [152] = { e = 702 }, [702] = {}, [160] = {} }
      for r = 149, 142, -1 do X[r] = { w = r - 1 } end; X[141] = { w = 701 }; X[701] = {}
      MAPSTUB(X)
      sbo.viewOut = function() end
      SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      sbo.cfg.map = true; sbo.mapRoom = 150""")
    o.lua("""sbo.dbx("INSERT INTO shops (room, name) VALUES (160, 'herbs')")
      sbo.dbx("INSERT INTO shop_items (room, no, item, cost) VALUES (160, 1, 'A sprig of virga pastoris', 5)")""")
    ids = o.lua("local t = sbo.runTargets('Vir') local o = {} for _, x in ipairs(t) do if x.rank == 0.6 then o[#o+1] = x.id end end table.sort(o) return table.concat(o, ',')")
    eq(ids, "701,702", "Vir's ways in, not New Kolvir's")
    eq(o.ev("sbo.areasNamed('rune')[1].name"), "The Towne of Rune", "'Towne of' is skipped")
    o.lua('sbo.command("map Vir")')
    eq(o.ev("SHOWN"), 701, "sbo map vir shows the town")
    o.lua('SAYS = {}; sbo.command("map on")')
    assert any("following you" in x for x in o.ev("SAYS").values()), "sbo map on still works"
    o.lua('sbo.mapRoom = 150; GOTO = sbo.goTo; sbo.goTo = function(id) GONE = id end; sbo.command("go vir")')
    eq(sorted(o.ev("GONE").values()), [701, 702], "sbo go vir: Vir's ways in (not the shop)")
    eq(o.ev("sbo.planTrip(150, GONE, {}).legs[1].to"), 702, "the nearest of them")


@test
def skill_progress_from_use_is_decorated():
    o = Oven()
    o.lua("""
      selectSection = function(start, length) START, LENGTH = start, length; return true end
      setBgColor = function(r, g, b) BG = {r, g, b} end
      replace = function(s) DECORATED = s end
      setFgColor = function(r, g, b) FG = {r, g, b} end
      setBold = function(on) BOLD = on end
    """)
    o.feed("You have made some progress towards improving your skill in 'cure light'!")
    eq(o.ev("DECORATED"), "-=[cure light ++]=-")
    eq((o.ev("START"), o.ev("LENGTH")), (3, 13))
    assert o.ev("BG") is None
    eq(list(o.ev("FG").values()), [255, 255, 0])
    assert o.ev("BOLD")
    o.lua('sbo.cfg.skills = {kick = {lrnd = 87}}')
    o.feed("You have become more learned at 'kick' (88%).")
    eq(o.ev("DECORATED"), "-=[kick +1%]=-")
    eq(o.ev("sbo.cfg.skills.kick.lrnd"), 88)
    o.feed("You have become more learned at 'hook' (85%).")
    eq(o.ev("DECORATED"), "-=[hook -> 85%]=-")
    o.lua("DECORATED = nil")
    o.feed("Using 15 practices, you have increased your knowledge of 'backstab' to 86%.")
    assert o.ev("DECORATED") is None
    o.lua("sbo.cfg.enabled = false")
    o.feed("You have made some progress towards improving your skill in 'kick'!")
    assert o.ev("DECORATED") is None


@test
def status_shows_storage_counts_and_worker_availability():
    o = Oven()
    home = Path(o.home)
    (home / "map").mkdir(exist_ok=True)
    (home / "map" / "autosave.dat").write_bytes(bytes(2048))
    maps = home / "oven_maps"
    maps.mkdir(exist_ok=True)
    (maps / "alyria.bmp").write_bytes(bytes(4096))
    o.lua("""
      spawn = function() error("no worker to start") end
      sbo.cfg.routeTrace = true
      sbo.cfg.routeWorker = true
      sbo.dbx("INSERT INTO items(name) VALUES ('a test hat')")
      sbo.dbx("INSERT INTO item_stats(name,stat,value) VALUES ('a test hat','armor',2), ('a test hat','health',3)")
      sbo.viewOut = function(lines)
        local output = {}
        for _, row in ipairs(lines) do
          local text = {}
          for _, segment in ipairs(row) do text[#text + 1] = segment[2] end
          output[#output + 1] = table.concat(text)
        end
        STATUS = output
      end
      sbo.command("status")
    """)
    text = "\n".join(o.ev("STATUS").values())
    assert "Lua · Rust worker unavailable · trace on" in text
    assert re.search(r"Rust worker +not installed", text)
    assert re.search(r"Mudlet map +2\.0 KiB", text)
    assert re.search(r"World maps +1 · 4\.0 KiB", text)
    assert re.search(r"\bitems +1\b", text)
    assert re.search(r"\bitem_stats +2\b", text)
    assert re.search(r"\bshops +0\b", text)
    o.lua("""
      sbo.routeWorker = {process = {isRunning = function() return true end}}
      sbo.command("status")
    """)
    assert any("Rust running" in row for row in o.ev("STATUS").values())


@test
def colors_previews_live_skill_badge_and_configured_training_color():
    o = Oven()
    o.lua(r"""
      OUT, BACKGROUNDS, SENT = {}, {}, {}
      echo = function(_, text) OUT[#OUT + 1] = text end
      setFgColor = function() end
      setBgColor = function(_, r, g, b)
        BACKGROUNDS[#BACKGROUNDS + 1] = table.concat({r, g, b}, ",")
      end
      setBold = function() end
      send = function(cmd) SENT[#SENT + 1] = cmd end
      sbo.cfg.trainingHighlight = {21, 35, 67}
      sbo.command("colors")
      assert(#SENT == 0)
      local preview = table.concat(OUT)
      assert(preview:find("-=[kick ++]=-", 1, true))
      assert(preview:find("-=[cure light +1%]=-", 1, true))
      assert(table.concat(BACKGROUNDS, ";") == "21,35,67")
    """)


@test
def scan_marks():
    o = Oven()
    o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      SEL = {}; selectString = function(s) SEL[#SEL+1] = s; return 0 end
      BG = nil; setBgColor = function(r, g, b) BG = r .. "," .. g .. "," .. b end""")
    o.lua('sbo.command("scan mark centipede"); sbo.command("sc mark Wavering Shadow")')
    eq(list(o.ev("sbo.cfg.scanMarks").values()), ["centipede", "Wavering Shadow"], "kept")
    o.feed("A burrowing centipede is close by to the east.", "An undead corpse is right here to the west.",
           "A wavering shadow is a brief walk away to the west.", "You don't see anything to the north.")
    eq(list(o.ev("SEL").values()), ["A burrowing centipede", "A wavering shadow"], "marked names light up, others don't")
    eq(o.ev("BG"), "110,20,20", "on a dark red")
    o.lua('sbo.command("scan unmark centipede")')
    eq(list(o.ev("sbo.cfg.scanMarks").values()), ["Wavering Shadow"], "unmarked")
    o.lua('SAYS = {}; sbo.command("scan list")')
    assert "Wavering Shadow" in o.ev("SAYS[1]"), "sbo scan list"
    eq(o.ev("(sbo.scanParse('A priestess is not far off to the south.'))"), "A priestess", "a scan line")
    eq(o.ev("(sbo.scanParse('You say the priest is fine.'))"), None, "not a scan line")
    o.lua('SAYS = {}; sbo.command("st")')
    assert "nothing to stop" in o.ev("SAYS[1]"), "sbo st is still stop"


@test
def eq_stat_totals():
    o = Oven()
    o.lua("""sbo.cfg.eqStats = true
      sbo.items["a silver ring"] = { ar = 2, affects = { { "strength", 2 }, { "hit-roll", 1 } }, weight = { "0", "40" } }
      sbo.items["a cloak"] = { ar = 5, affects = { { "strength", 1 }, { "dexterity", -1 }, { "fire-damage", 2 } }, weight = { "1", "75" } }""")
    def eqtext(*lines):
        o.L.globals().EQL = o.L.table_from(list(lines))
        return o.lua("""local raw = {} for _, l in ipairs(EQL) do raw[#raw+1] = l end
          local rows = sbo.formatters.eq(raw, 90)
          local s = {} for _, r in ipairs(rows) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = "\\n" end
          return table.concat(s)""")
    out = eqtext("You are using:", "<worn on finger>      a silver ring (new)..it glows blue!",
        "<worn about body>    a cloak (badly worn)", "<held>               a torch", "",
        "(Torso   )  20  (Reduces damage taken by 15.000%)", "(Arms    )  19  (Reduces damage taken by 14.250%)")
    lines = out.split("\n")
    # the headings once at the top: a column per stat the gear has
    head = next(l for l in lines if "other" in l)
    assert lines.index(head) < next(i for i, l in enumerate(lines) if l.startswith("── ")), out
    assert head.split() == ["AR", "sr", "kn", "wi", "ag", "vi", "pe", "co", "lu", "sa", "other"], head
    # the parts of the body follow the armour locations, their AR and damage cut in the header
    assert any(l.startswith("── torso") and "AR 20" in l and "15.00%" in l for l in lines), out
    assert any(l.startswith("── arms") and "AR 19" in l for l in lines), out
    ring = next(l for l in lines if "silver ring" in l)
    assert ring.split()[-3:] == ["2", "2", "(1)"], f"AR 2, str 2, one other (hit-roll): {ring}"
    cloak = next(l for l in lines if "a cloak" in l)
    assert cloak.split()[-3:] == ["5", "1", "(2)"], cloak
    assert "(badly worn)" in out and "glows" not in out, out
    assert "?" in next(l for l in lines if "a torch" in l), "never looked at"
    tot = next(l for l in lines if l.startswith("total"))
    assert "2 st 15 pb (from 2 of 3)" in tot and tot.split()[-3:] == ["7", "3", "(3)"], f"AR 7, str 3, three others: {tot}"
    assert "Armor " not in out, "no AR table at the bottom: it's in the headers"
    o.lua('sbo.cfg.showEmpty = true; sbo.items["a ring of magma"] = {ar = 52}')
    out = eqtext("You are using:", "<fastened to tail>   a ring of magma (new)", "<held>               a torch",
        "(Tail    )  71  (Reduces damage taken by 53.250%)")
    tail = out[out.index("── tail"):out.index("── held")]
    assert "AR 71" in tail and "a ring of magma" in tail and "52" in tail and "empty" not in tail, tail
    # the column off (sbo config eq.stats off): no table, the weight still there
    o.lua("sbo.command('config eq.stats off')")
    out = eqtext("You are using:", "<worn on finger>      a silver ring", "<worn about body>    a cloak")
    assert not any("AR" in l and l.rstrip().endswith("other") for l in out.split("\n")) and "2 st 15 pb" in out, out


WHERE_LIST = """Where is what? Features that Towne of Rune might contain that you may be interested in:
healer              post-office         lockers             bank                
food                blacksmith          questmaster         music-venue         
When you do find what you're looking for, you might also try WHERE IS <feature> TRACK to track towards your destination automatically."""


@test
def go_tab_completion():
    o = Oven()
    o.lua("""
      SUGG = {}
      addCmdLineSuggestion = function(w) SUGG[w] = true end
      removeCmdLineSuggestion = function(w) SUGG[w] = nil end
      sbo.say = function() end
    """)
    o.lua("""
      for _, f in ipairs({ "food", "post-office" }) do
        sbo.dbx("INSERT OR IGNORE INTO where_features (area, feature) VALUES (%s, %s)", "Towne of Rune", f)
      end
      sbo.dbx("INSERT OR REPLACE INTO marks (name, room, t) VALUES (%s, %s, %s)", "home", 7, 1)
      sbo.dbx("INSERT OR REPLACE INTO marks (name, room, t) VALUES (%s, %s, %s)", "my house", 8, 1)
      sbo.cfg.friends = { "roarke" }
      sbo.goSuggestRefresh()
    """)
    have = sorted(k for k in o.ev("SUGG").keys())
    for w in ("food", "post-office", "home", "roarke"):
        assert w in have, (w, have)
    assert "my house" not in have and "my" not in have, have   # Tab completes one word: multi-word names left out
    # a bookmark removed and a friend dropped: their suggestions go; the rest stay
    o.lua('sbo.unmarkRoom("home"); sbo.friendRemove("roarke"); runTimers()')
    have = sorted(k for k in o.ev("SUGG").keys())
    assert "home" not in have and "roarke" not in have and "food" in have, have
    # Oven's teardown takes only its own suggestions away
    o.lua('addCmdLineSuggestion("someone-elses"); sbo.goSuggestClear()')
    eq(sorted(k for k in o.ev("SUGG").keys()), ["someone-elses"], "teardown leaves other packages' suggestions")


@test
def where_is():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.L.globals().WL = o.L.table_from(WHERE_LIST.split("\n"))
    o.lua("""
      -- a street: 1 -s-> 2 -s-> 3 -w-> 4 -w-> 5 (the food)
      EX = { [1] = { south = 2 }, [2] = { north = 1, south = 3 }, [3] = { north = 2, west = 4 }, [4] = { east = 3, west = 5 }, [5] = { east = 4 } }
      roomExists = function(id) return EX[tonumber(id)] ~= nil end
      MAPSTUB({ [1] = { s = 2 }, [2] = { n = 1, s = 3 }, [3] = { n = 2, w = 4 }, [4] = { e = 3, w = 5 }, [5] = { e = 4 } })
      getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end
      centerview = function() end; highlightRoom = function() end; unHighlightRoom = function() end
      sbo.cfg.map = true
      function AT(id) gmcp.room = { info = { num = tostring(id), zone = "Towne of Rune" } }; sbo.onRoom() end
      SENT = {}
      REPLY = { ["where is"] = WL, ["where is food"] = { "You sense that food may be located s, s, w, w." },
                ["where is bank"] = { "You sense that bank may be located s, s, w, w, w, w, w, w, w, w, w, s." },
                ["where is questmaster"] = { "You sense that questmaster may be located n, n." } }
      send = function(c)
        SENT[#SENT + 1] = c
        sbo.onSend(nil, c)
        for _, l in ipairs(REPLY[c] or { "Huh?" }) do line = l; sbo.onLine() end
        line = "<281hp 696sp 457st>"; sbo.onLine()
      end
      AT(1)
    """)
    o.feed("<281hp 696sp 457st>")
    # you type it: the area's features, and where food is (worked out on the map)
    o.lua('send("where is"); send("where is food")')
    eq(sorted(r["feature"] for r in o.rows("SELECT feature FROM where_features WHERE area = 'Towne of Rune'")),
       ["bank", "blacksmith", "food", "healer", "lockers", "music-venue", "post-office", "questmaster"], "the features")
    eq(o.rows("SELECT room, start, dirs FROM where_rooms WHERE feature = 'food'"), [{"room": 5, "start": 1, "dirs": "s, s, w, w"}], "food: room 5")
    # directions off the map: kept, no room
    o.lua('send("where is bank")')
    eq([r.get("room") for r in o.rows("SELECT room, dirs FROM where_rooms WHERE feature = 'bank'")], [None], "off the map: no room, directions kept")
    # sbo go food: from anywhere, the room it learned
    # sbo go food, in a place that has food: the game's own path, walked (not a room Oven knows of elsewhere)
    o.lua("AT(1); SENT = {}; sbo.busyWhy = function() return nil end")
    o.lua('sbo.command("go food"); runTimers()')
    sent = list(o.ev("SENT").values())
    assert sent[:2] == ["where is food", "s"], sent
    o.lua("sbo.dirWalk = nil")
    # something Oven hasn't found yet but the area has: it asks the game
    o.lua('SENT = {}; sbo.command("go questmaster")')
    assert "where is questmaster" in list(o.ev("SENT").values()), list(o.ev("SENT").values())
    # learning by itself while you're idle: one feature at a time
    o.lua("runTimers(); sbo.whereAsked = {}; SENT = {}; sbo.lastUserCmdAt = nil; sbo.whereLearnTick()")
    sent = list(o.ev("SENT").values())
    eq(len(sent), 1, f"one question: {sent}")
    assert sent[0].startswith("where is ") and sent[0] not in ("where is food",), sent
    o.lua("SENT = {}; sbo.cfg.whereLearn = false; sbo.whereLearnTick()")
    eq(len(o.ev("SENT")), 0, "switched off")
    # typing: no learning
    o.lua("sbo.cfg.whereLearn = true; SENT = {}; sbo.onSend(nil, 'look'); sbo.whereLearnTick()")
    eq(len([c for c in o.ev("SENT").values() if c.startswith("where")]), 0, "not while you're typing")
    # where is (players) isn't read as a feature question
    eq(o.ev("sbo.classify('where')"), None, "plain where")
    card = o.lua('getRoomExits = function() return {} end; local t = {} for _, r in ipairs(sbo.roomCardLines(5)) do for _, g in ipairs(r) do t[#t+1] = tostring(g[2] or "") end end return table.concat(t)')
    assert "where is food" in card, card


@test
def loot_that_binds():
    o = Oven()
    f = lambda l: o.ev(f'(function() local e = sbo.parseLoot([[{l}]]) return e and (e.who .. "|" .. e.item) or "nil" end)()')
    eq(f("A bottle of pesto emits a bright flare of white light as you take it and it binds with you."), "you|a bottle of pesto", "a binding pickup")
    eq(f("A pair of boots glows softly as you take it."), "you|a pair of boots", "a name with an -s word")
    eq(f("A bottle of pesto: you can't carry so much weight."), "nil", "not picked up")
    eq(f("You get a sword."), "you|a sword", "as before")



@test
def map_room_info_docks_and_shares_selected_room_notes():
    o = Oven()
    o.lua("""
      MAPSTUB({ [100] = { n = 101 }, [101] = { s = 100 } })
      getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Test area" end
      sbo.mapRoom, sbo.mapSelected = 100, nil
      sbo.cfg.window, sbo.cfg.tabs, sbo.cfg.mapPanel = true, true, true
      sbo.createMapPanel()
      local selected = 101
      getMapSelection = function() return {rooms = {selected}} end
      echo = function(window, text)
        if window == sbo.roomCardConsole.name then
          sbo.roomCardConsole.text = sbo.roomCardConsole.text .. text
        end
      end
      sbo.mapSelectTick()
      assert(sbo.roomCardId == 101)
      assert(sbo.roomCardConsole.text:find("Room 101", 1, true))
      assert(not WIDGETS.ovenRoomCard)
      sbo.noteEdit = {room = 100, lines = {"", " "}}
      sbo.roomNoteButton.click()
      assert(sbo.noteEdit.room == 101)
      sbo.noteEdit.lines = {"draft in progress"}
      local draft = sbo.noteEdit
      local warnings = 0
      sbo.say = function(message)
        if message == "save or cancel your current note first" then warnings = warnings + 1 end
      end
      sbo.roomNoteButton.click()
      assert(sbo.noteEdit == draft and warnings == 0)
      selected = 100
      sbo.mapSelectTick()
      sbo.roomNoteButton.click()
      assert(sbo.noteEdit == draft and warnings == 1)
      sbo.noteEdit.lines = {}
      selected = 101
      sbo.mapSelectTick()
      sbo.noteEditSave("Gate opens from the south")
      local note = sbo.notesParse(sbo.notesText())[1]
      assert(note.room == 101 and note.lines[1] == "Gate opens from the south")
      assert(sbo.roomCardConsole.text:find(note.lines[1], 1, true))
      assert(sbo.notesConsole.text:find(note.lines[1], 1, true))
      sbo.noteEditStart(1)
      sbo.noteEditSave("Gate opens from the north")
      assert(sbo.roomCardConsole.text:find("Gate opens from the north", 1, true))
      sbo.noteRemove(1)
      assert(not sbo.roomCardConsole.text:find("Gate opens", 1, true))
      selected = 100
      sbo.mapSelectTick()
      assert(sbo.roomCardId == 100 and sbo.roomCardConsole.text:find("Room 100", 1, true))
    """)

@test
def notes_tab():
    o = Oven()
    o.lua('''sbo.cfg.window = true; sbo.cfg.tabs = true; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      roomExists = function() return true end; getRoomName = function(id) return "Palace Kitchen and Bakery" end
      gmcp.room = { info = { num = "28840", zone = "Palace of Diocletian" } }; sbo.mapRoom = 28840
      WALKED = nil; sbo.mapWalkTo = function(id) WALKED = id end
      OPENED = nil; openUrl = function(u) OPENED = u end
      BOXTEXT = ''
      printCmdLine = function(n, t) BOXTEXT = t end; appendCmdLine = function(n, t) BOXTEXT = BOXTEXT .. t end
      getCmdLine = function() return BOXTEXT end; clearCmdLine = function() BOXTEXT = '' end
      -- (like Mudlet: Enter hands the box's text over once a line)
      function ENTER() for l in (BOXTEXT .. '\\n'):gmatch('(.-)\\n') do WIDGETS['ovenNotesInput'].action(l) end runTimers() end
      function TYPE(t) BOXTEXT = BOXTEXT .. t end''')
    # notes kept before 1.49 (in the database): copied into the file the first time
    o.lua('''sbo.dbx("INSERT INTO notes (t, text, room, room_name, area) VALUES (%s, %s, %s, %s, %s)", os.time(), "an old note", 28840, "Palace Kitchen and Bakery", "Palace of Diocletian")''')
    o.lua('sbo.command("notes")')
    eq(o.ev("WIDGETS['ovenTabs4Page_notes'].shown"), True, "sbo notes: the Notes tab")
    f = o.home + "/oven_notes.md"
    text = open(f).read()
    assert "an old note" in text and "Palace Kitchen and Bakery · Palace of Diocletian #28840" in text, text
    # typing straight into the box: Enter adds lines, nothing's saved until Save
    o.lua("TYPE('cook gives pesto'); ENTER(); TYPE('for 250 gold'); ENTER()")
    assert "pesto" not in open(f).read(), "Enter never saves"
    eq(o.ev("BOXTEXT"), "cook gives pesto\nfor 250 gold\n", "the lines in the box")
    eq((o.ev("WIDGETS['ovenNotesSave'].shown"), o.ev("WIDGETS['ovenNotesCancel'].shown")), (True, True), "Save, Cancel: with text in the box")
    o.lua("WIDGETS['ovenNotesSave'].click()")
    text = open(f).read()
    assert text.rstrip().endswith("#28840\ncook gives pesto\nfor 250 gold"), text
    eq((o.ev("sbo.noteEdit"), o.ev("BOXTEXT")), (None, ""), "saved, the box empty")
    eq((o.ev("WIDGETS['ovenNotesSave'].shown"), o.ev("WIDGETS['ovenNotesCancel'].shown")), (False, False), "nothing to save: no buttons")
    # written straight into the file: several lines - the tab follows the file
    open(f, "a").write("\n## 2026-11-16 02:00 · the abbot\nwolf kills me in 2 rounds\ntreant guards the lemon tree\n")
    o.lua("sbo.notesTimer = nil; sbo.notesWatch(); runTimers()")   # (the test's timers don't repeat)
    shown = o.ev("WIDGETS['ovenNotesConsole'].text")
    assert "wolf kills me in 2 rounds\ntreant guards the lemon tree" in shown, shown
    links = o.ev("WIDGETS['ovenNotesConsole'].links")
    [l for l in links.values() if "[go]" in l[1]][0][2]()
    eq(o.ev("WALKED"), 28840, "[go] walks to where it was written")
    # [edit]: the note in the box; another line; Save puts it back in its place
    [l for l in links.values() if "[edit]" in l[1]][-1][2]()
    eq(o.ev("BOXTEXT"), "wolf kills me in 2 rounds\ntreant guards the lemon tree", "the note in the box")
    assert "editing note #3" in (o.ev("WIDGETS['ovenNotesStatus'].text") or "")
    o.lua("ENTER(); TYPE('ask the abbot'); WIDGETS['ovenNotesSave'].click()")
    text = open(f).read()
    assert "the abbot\nwolf kills me in 2 rounds\ntreant guards the lemon tree\nask the abbot" in text, text
    eq(text.count("ask the abbot"), 1, "saved once")
    # Cancel: left as it was; the commands too
    o.lua("sbo.noteEditStart(1); TYPE(' changed'); WIDGETS['ovenNotesCancel'].click()")
    assert "changed" not in open(f).read(), "Cancel: left as it was"
    o.lua("TYPE('from the command'); sbo.command('notes save')")
    assert "from the command" in open(f).read()
    o.lua("TYPE('not this'); sbo.command('notes cancel')")
    assert "not this" not in open(f).read()
    # a Mudlet whose box can't be refilled: the box empties on Enter - the lines are kept, shown above, saved
    o.lua("""sbo.noteBoxWorks = nil; printCmdLine = function() end
      TYPE('first line'); ENTER(); BOXTEXT = ''; TYPE('second line'); ENTER(); BOXTEXT = ''""")
    shown = o.ev("WIDGETS['ovenNotesConsole'].text")
    assert "writing a new note" in shown and "first line\nsecond line" in shown, shown
    o.lua("TYPE('third'); WIDGETS['ovenNotesSave'].click()")
    assert open(f).read().rstrip().endswith("first line\nsecond line\nthird"), open(f).read()
    o.lua("sbo.noteBoxWorks = nil; printCmdLine = function(n, t) BOXTEXT = t end")
    o.lua('sbo.command("notes find pesto")')
    shown = o.ev("WIDGETS['ovenNotesConsole'].text")
    assert "pesto" in shown and "treant" not in shown, shown
    o.lua('sbo.command("notes remove 1")')
    text = open(f).read()
    assert "an old note" not in text and "pesto" in text and "treant" in text, text


@test
def tab_dragged_out():
    o = Oven()
    o.lua('''sbo.cfg.window = true; sbo.cfg.tabs = true; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end''')
    o.lua('sbo.command("log")')
    eq(o.ev("WIDGETS['ovenViewer'].titleText"), "⠿⠿ Oven", "the window isn't called Inspector too (the grip like the quest panel's)")
    # a click is just a click
    o.lua('MOUSE = {950, 50}; WIDGETS["ovenTabs4_log"].click(); MOUSE = {955, 52}; sbo.tabRelease("log")')
    eq(o.ev("sbo.tabIsOut('log')"), False, "clicked, not dragged")
    # dragged and let go inside the window: still a tab
    o.lua('MOUSE = {950, 50}; WIDGETS["ovenTabs4_log"].click(); MOUSE = {1100, 200}; sbo.tabRelease("log")')
    eq(o.ev("sbo.tabIsOut('log')"), False, "dropped inside the window")
    # dragged out
    o.lua('MOUSE = {950, 50}; WIDGETS["ovenTabs4_log"].click(); MOUSE = {300, 300}; sbo.tabRelease("log")')
    eq(o.ev("sbo.tabIsOut('log')"), True, "dropped outside: its own window")
    eq(o.ev("WIDGETS['ovenTab_log'].titleText"), "⠿⠿ Log", "titled by its tab")
    eq(o.ev("WIDGETS['ovenTab_log'].x0"), 260, "where it was dropped")
    eq(o.ev("WIDGETS['ovenTabs4_log'].shown"), False, "its tab leaves the bar")
    eq(o.ev("sbo.tabOn"), "view", "the Oven window shows another tab")
    eq(o.ev("sbo.cfg.tabsOut.log"), True, "remembered")
    # the window follows the mouse while the tab is dragged; Mudlet may not say when it's let go
    o.lua('WIDGETS["ovenTab_log"].items["dock into the Oven window"]()')
    o.lua('MOUSE = {950, 50}; WIDGETS["ovenTabs4_log"].click(); MOUSE = {960, 60}; sbo.tabDragMove("log")')
    eq(o.ev("sbo.tabIsOut('log')"), False, "a small move: still a tab")
    o.lua('MOUSE = {700, 100}; sbo.tabDragMove("log")')
    eq(o.ev("sbo.tabIsOut('log')"), True, "past the window's edge: torn off")
    eq(o.ev("WIDGETS['ovenTabs4_log'].shown"), True, "its tab stays while still held")
    o.lua('MOUSE = {400, 500}; sbo.tabDragMove("log")')
    eq(o.ev("WIDGETS['ovenTab_log'].x0"), 360, "follows the mouse")
    o.lua('runTimers()')
    eq(o.ev("WIDGETS['ovenTabs4_log'].shown"), False, "stopped moving: its tab leaves the bar")
    eq(o.ev("sbo.tabDrag"), None, "drag over")
    # its window dragged back onto the tabs: a tab again (the tab bar sits at the top of the window)
    o.lua('WIDGETS["ovenTabs4Bar"].get_x = function() return 900 end; WIDGETS["ovenTabs4Bar"].get_y = function() return 60 end')
    o.lua('WIDGETS["ovenTabs4Bar"].get_width = function() return 500 end; WIDGETS["ovenTabs4Bar"].get_height = function() return 24 end')
    o.lua('MOUSE = {600, 400}; handlers["AdjustableContainerRepositionFinish"]("AdjustableContainerRepositionFinish", "ovenTab_log", 500, 400)')
    eq(o.ev("sbo.tabIsOut('log')"), True, "let go elsewhere: stays a window")
    o.lua('MOUSE = {1000, 70}; handlers["AdjustableContainerRepositionFinish"]("AdjustableContainerRepositionFinish", "ovenTab_log", 520, 400)')
    eq(o.ev("sbo.tabIsOut('log')"), True, "resized, not moved: stays a window")
    o.lua('MOUSE = {1000, 70}; handlers["AdjustableContainerRepositionFinish"]("AdjustableContainerRepositionFinish", "ovenTab_log", 520, 400)')
    eq(o.ev("sbo.tabIsOut('log')"), False, "dropped on the tabs: a tab again")
    eq(o.ev("WIDGETS['ovenTabs4_log'].shown"), True, "its tab is back")
    o.lua('sbo.tabUndock("log", 300, 300); sbo.tabDragEnd("log")')
    # new content for it shows its window, and leaves the Oven window's tab alone
    o.lua('WIDGETS["ovenTab_log"]:hide(); sbo.command("log session")')
    eq(o.ev("WIDGETS['ovenTab_log'].shown"), True, "its window comes back for new content")
    eq(o.ev("sbo.tabOn"), "view", "...not the Oven window's tab")
    eq(o.ev("WIDGETS['ovenTabs4Page_view'].shown"), True, "the Inspector still in front")
    # docked back from its right-click menu
    o.lua('WIDGETS["ovenTab_log"].items["dock into the Oven window"]()')
    eq(o.ev("sbo.tabIsOut('log')"), False, "back in the Oven window")
    eq(o.ev("WIDGETS['ovenTabs4_log'].shown"), True, "its tab is back")
    eq(o.ev("WIDGETS['ovenTab_log'].shown"), False, "its window gone")
    eq(o.ev("sbo.cfg.tabsOut.log"), None, "forgotten")
    # and by command
    o.lua('sbo.command("window undock notes")')
    eq(o.ev("sbo.tabIsOut('notes')"), True, "sbo window undock notes")
    o.lua('sbo.command("window dock notes")')
    eq(o.ev("sbo.tabIsOut('notes')"), False, "sbo window dock notes")
    # an update mid-session keeps the tab labels: they're wired to the new code again
    o.lua('WIDGETS["ovenTabs4_help"].click = function() end; sbo.createWindow()')
    o.lua('MOUSE = {950, 50}; WIDGETS["ovenTabs4_help"].click(); MOUSE = {300, 300}; sbo.tabRelease("help")')
    eq(o.ev("sbo.tabIsOut('help')"), True, "old labels drag too")
    o.lua('sbo.runTimers = nil'); o.lua('runTimers()')


@test
def crystal_scroll_aligns_terrain_and_preserves_an_unresolved_clue():
    import random

    o = Oven()
    rng = random.Random(23918)
    world = ["".join(rng.choices('~"*^-#', k=55)) for _ in range(25)]
    rows = [row[13:38] for row in world[7:16]]
    rows[0] = "    " + rows[0][4:-4]
    rows[2] = " " + rows[2][:-1]
    rows[4] = rows[4][:9] + "X" + rows[4][10:]
    rows[6] = rows[6][:14] + "?" + rows[6][15:]
    lines = ["Item 'a tightly-rolled scroll' is type parchment, alignment 0, made of paper.",
             "It looks like this map depicts an area closest to Western Sepharia.", *rows]
    it = o.sbo.parseItem(o.L.table_from(lines))
    eq(list(it.crystalMap.rows.values()), rows, "map keeps its columns and punctuation")
    eq(len(it.notes), 0, "a terrain row beginning with a star is not an item note")
    o.L.globals().TERRAIN = o.L.table_from(world)
    o.lua("""sbo.worldImage = function(name)
      if name == "alyria" then return {name=name, w=55, h=25, crystalRows=TERRAIN} end
    end""")
    def text(output):
        return ["".join(line[i][2] for i in range(1, len(line) + 1)) for line in output.values()]

    output, _ = o.sbo.format("item", "map", o.L.table_from(lines), 96, None, False, False)
    plain = text(output)
    assert "X · Alyria [22, 11]  Go ▸" in plain, plain
    eq(plain[-9], world[7][13:38], "masked edges filled from the aligned map")
    eq(plain[-7], world[9][13:38], "one-column row shift corrected")
    assert any(seg[2] == "X" and seg[1][1] == 255 for key, seg in output[len(output)-4].items() if isinstance(key, int))

    eq([output[i].fixedWidth for i in range(len(output) - 8, len(output) + 1)],
       [25] * 9, "Inspector keeps each terrain row on a single line")
    transcript, _ = o.sbo.format("item", "map", o.L.table_from(lines), 96, None, False, "Crystal Map")
    assert "Crystal map · Western Sepharia · opened in Crystal Map" in text(transcript)
    assert all(line.fixedWidth is None for line in transcript.values())
    o.L.globals().SCROLL_LINES = o.L.table_from(lines)
    o.lua("""sbo.cfg.tabs = true; sbo.cfg.window = true
      sbo.onSend(nil, "l map")
      sbo.cap.plain = SCROLL_LINES; sbo.cap.decho = SCROLL_LINES
      sbo.finish("prompt"); runTimers()""")
    eq(o.ev("sbo.tabOn"), "crystal", "reading the scroll opens the Crystal Map tab")
    assert o.ev("sbo.crystalPg.container == sbo.tabPages.crystal")
    assert "X · Alyria [22, 11]  Go ▸" in text(o.sbo.crystalLines)
    o.lua("""sbo.command = function(command) CRYSTAL_GO = command end
      sbo.crystalLines[2][2].action()""")
    eq(o.ev("CRYSTAL_GO"), "go 1061461", "link routes to X from the displayed scroll")
    second_scroll = list(lines)
    second_scroll[6] = world[11][13:25] + "X" + world[11][26:38]
    o.L.globals().SCROLL_LINES = o.L.table_from(second_scroll)
    o.lua("""sbo.onSend(nil, "l map")
      sbo.cap.plain = SCROLL_LINES; sbo.cap.decho = SCROLL_LINES
      sbo.finish("prompt"); runTimers()
      sbo.crystalLines[2][2].action()""")
    eq(o.ev("CRYSTAL_GO"), "go 1061464", "new scroll replaces the old destination")
    assert all(line.fixedWidth is None for line in o.ev("sbo.viewHist[#sbo.viewHist].lines").values())

    o.lua("""sbo.cfg.world = {pal = {aabbcc = {sc = {["#"] = {["31,42,53"] = 3}}}}}
      sbo.worldNaturalReset()
      sbo.worldImage = function(name)
      local doubled = {}
      for i, row in ipairs(TERRAIN) do doubled[i] = row .. row end
      return {name=name, w=110, h=25, crystalRows=doubled}
    end""")
    output, _, _ = o.sbo.renderItem(it, 96, None)
    plain = text(output)
    assert "Location unresolved · Multiple plausible locations" in plain, plain
    assert all("Go ▸" not in line for line in plain)
    eq(plain[-9:], rows, "ambiguous clue keeps original terrain and X")
    colors = [tuple(seg[1].values()) for i in range(len(output) - 8, len(output) + 1)
              for key, seg in output[i].items() if isinstance(key, int) and "#" in seg[2]]
    assert colors and all(color == (31, 42, 53) for color in colors), colors


@test
def crystal_scroll_matches_the_confirmed_auryn_pass():
    import json

    data = json.loads(Path(fixture("crystal-auryn.json")).read_text())
    o = Oven()
    palette = {tag: bytes.fromhex(pixel) for tag, pixel in data["palette"].items()}
    x, y = data["x"], data["y"]
    width = x + len(data["bitmap"][0])
    height = y + len(data["bitmap"])
    stride = (width * 3 + 3) // 4 * 4
    pixels = bytearray(stride * height)
    for offset, line in enumerate(data["bitmap"]):
        start = (height - 1 - y - offset) * stride + x * 3
        pixels[start:start + len(line) * 3] = b"".join(palette[code] for code in line)

    o.L.globals().IMAGE = o.L.table_from({
        "name": "Alyria", "data": bytes(pixels), "w": width, "h": height,
        "row": stride, "off": 0,
    })
    o.lua("""sbo.worldImage = function(name)
      if name == "alyria" then return IMAGE end
    end""")
    lines = ["Item 'a tightly-rolled scroll' is type parchment, alignment 0, made of paper.",
             "It looks like this map depicts an area closest to Auryn.", *data["scroll"]]
    output, _ = o.sbo.format("item", "map", o.L.table_from(lines), 96, None, False, False)
    plain = ["".join(segment[2] for segment in row.values()
                     if hasattr(segment, "items")) for row in output.values()]
    assert "X · Alyria [257, 1124]  Go ▸" in plain, plain


@test
def crystal_scroll_combines_coastline_rows_with_sparse_forest_tiles():
    o = Oven()
    shoreline = [9, 12, 10, 14, 11, 16, 13, 15, 8]
    terrain = ['"' * edge + "~" * (32 - edge) for edge in shoreline]
    terrain[-1] = terrain[-1][:3] + "*" + terrain[-1][4:]
    clue = list(terrain)
    clue[4] = clue[4][:18] + "X" + clue[4][19:]
    clue[5] = "  " + clue[5][2:-2]
    clue[7] = clue[7][:6] + "?" + clue[7][7:]
    decoy = list(terrain)
    decoy[-1] = decoy[-1].replace("*", '"')
    world = ["^" * 40] * 2 + ["^^" + row + "^^^^^^" for row in terrain]
    world += ["^" * 40] + ["^^" + row + "^^^^^^" for row in decoy]
    o.L.globals().TERRAIN = o.L.table_from(world)
    o.lua("""sbo.worldImage = function(name)
      if name == "alyria" then return {name=name, w=40, h=#TERRAIN, crystalRows=TERRAIN} end
    end""")
    clue = o.L.table_from({"area": "Western Sepharia", "rows": o.L.table_from(clue)})
    match = o.sbo.matchCrystalScroll(clue)
    assert match, "the candidate must match the coastline and the sparse forest together"
    eq((match.x, match.y), (3, 3))


@test
def crystal_scroll_of_lookalike_forest_rows_is_one_place_not_several():
    # (forest and hills whose edge moves a cell every few rows: one row up or down scores nearly as well - that's
    # the same place, not a second one)
    o = Oven()
    edges = [10 + j // 3 for j in range(24)]
    terrain = ["*" * e + "%" * (34 - e) for e in edges]
    clue = list(terrain)
    for j in range(0, 24, 4):   # (a few cells the scroll shows differently: no exact match)
        row = clue[j]
        clue[j] = row[:2 + j % 5] + "=" + row[3 + j % 5:]
    clue[12] = clue[12][:20] + "X" + clue[12][21:]
    world = ["=" * 50] * 6 + ["===" + row + "=" * 13 for row in terrain] + ["=" * 50] * 6
    o.L.globals().TERRAIN = o.L.table_from(world)
    o.lua("""sbo.worldImage = function(name)
      if name == "alyria" then return {name=name, w=50, h=#TERRAIN, crystalRows=TERRAIN} end
    end""")
    o.L.globals().CLUE = o.L.table_from({"area": "Beltane", "rows": o.L.table_from(clue)})
    eq(o.ev("(function() local m, why = sbo.matchCrystalScroll(CLUE) return m and (m.x .. ',' .. m.y) or why end)()"), "4,7")


@test
def crystal_scroll_downloads_world_map_and_uses_the_shared_palette():
    import random

    o = Oven()
    rng = random.Random(8237)
    world = ["".join(rng.choices('~"*^-#', k=40)) for _ in range(20)]
    rows = [row[8:33] for row in world[5:14]]
    rows[4] = rows[4][:13] + "X" + rows[4][14:]
    o.L.globals().WORLD = o.L.table_from(world)
    o.L.globals().CLUE = o.L.table_from({"area": "Western Sepharia", "rows": o.L.table_from(rows)})
    o.lua(r'''
      sbo.cfg.tabs = true; sbo.cfg.window = true
      sbo.cfg.world = {pal = {}, reg = {}, terrain = {}}
      FETCHED, AVAILABLE = {}, false
      sbo.worldFetch = function(file) FETCHED[#FETCHED + 1] = file.file end
      local colors = {["~"]="000000", ['"']="1912c4", ["*"]="1036af", ["^"]="12967e", ["-"]="1374d2", ["#"]="1b7293"}
      local pixels = {}
      for i = #WORLD, 1, -1 do
        pixels[#pixels + 1] = WORLD[i]:gsub(".", function(symbol)
          local rgb = colors[symbol]
          return string.char(tonumber(rgb:sub(5, 6), 16), tonumber(rgb:sub(3, 4), 16), tonumber(rgb:sub(1, 2), 16))
        end)
      end
      local bitmap = {name="alyria", data=table.concat(pixels), off=0, w=40, h=20, row=120}
      sbo.worldImage = function(name) if name == "alyria" and AVAILABLE then return bitmap end end
      sbo.openCrystalTab(CLUE)
    ''')
    eq(list(o.ev("FETCHED").values()), ["alyria.bmp"], "only the hinted bitmap is requested")
    eq(o.ev("sbo.crystalLines[2][1][2]"), "Loading world map…", "shows the pending download")
    o.lua('sbo.onDownload("sysDownloadError", "offline", OVEN_TEST_HOME .. "/oven_maps/alyria.bmp"); runTimers()')
    eq(o.ev("sbo.crystalLines[2][1][2]"), "Location unresolved · World map download failed")
    eq(len(o.ev("FETCHED")), 1, "failed requests are not looped")
    o.lua('sbo.openCrystalTab(CLUE); sbo.tabShow("help", true); AVAILABLE = true')
    o.lua('sbo.onDownload("sysDownloadDone", OVEN_TEST_HOME .. "/oven_maps/alyria.bmp"); runTimers()')
    eq(o.ev("sbo.crystalLines[2][1][2]"), "X · Alyria [21, 9]", "fresh profile aligns without exploration")
    eq(o.ev("sbo.tabOn"), "help", "background retry keeps the current tab")
    eq(len(o.ev("sbo.cfg.world.pal")), 0, "shared terrain never overwrites learned data")


@test
def item_sets():
    o = Oven()
    lines = ["You focus your powers of observation on a city guard signet ring:",
             "Item 'a city guard signet ring' is type jewelry, alignment 0, made of iron (in (new) condition),",
             "has keywords 'city guard cityguard id ring signet', equipped on the finger.",
             "This item weighs 0 stones and 2 pebbles, and is valued at 2,250 gold. {Cat. 2}",
             "This level 20 item has no special attributes.",
             "Affects saving-spell by 1.", "Affects personality by 2.",
             "*This item may be repaired 3 times.",
             "This is part of the 'Runic Cityguard's Full Regalia' set.",
             "You are currently wearing 1 of 13 items from the set.",
             "- Item 'a standard issue sword'", "* Item 'a city guard signet ring'", "- Item 'a war banner'",
             "Affects knowledge by 1 (Requires 10 items).",
             "When wielding a sword, increases damage by 10% (Requires 10 items).",
             "Forged from iron, this ring is the only true piece of equipment."]
    o.L.globals().R = o.L.table_from(lines)
    it = o.lua("local raw = {} for _, l in ipairs(R) do raw[#raw+1] = l end return sbo.parseItem(raw)")
    eq(it.set.name, "Runic Cityguard's Full Regalia", "the set")
    eq((it.set.worn, it.set.total), ("1", "13"), "wearing 1 of 13")
    eq([(p.name, p.worn) for p in it.set.pieces.values()],
       [("a standard issue sword", False), ("a city guard signet ring", True), ("a war banner", False)], "the pieces")
    eq([b.text for b in it.set.bonus.values()], ["+1 knowledge", "sword damage +10%"], "the bonuses")
    eq([a[1] for a in it.affects.values()], ["saving-spell", "personality"], "set bonuses aren't the item's own stats")
    assert not any("Item '" in n for n in it.notes.values()), list(it.notes.values())


@test
def item_search():
    o = Oven()
    o.lua("""sbo.cfg.window = false; OUT = {}
      sbo.viewOut = function(lines, links) local t = {} for _, r in ipairs(lines) do for _, g in ipairs(r) do t[#t+1] = tostring(g[2] or "") end t[#t+1] = "\\n" end OUT = { table.concat(t), links } end
      roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end
      local X = { [10500] = { e = 10501, w = 11000 }, [10501] = { e = 10502 }, [10502] = { e = 10503 }, [10503] = { e = 10468 }, [10468] = {} }
      for i = 0, 38 do X[11000 + i] = { w = 11001 + i } end; X[11039] = { w = 900 }; X[900] = {}
      MAPSTUB(X)
      sbo.mapRoom = 10500
      sbo.cfg.carried = { inv = { "a cute little pixie bag" }, bags = { ["a cute little pixie bag"] = { "a hunk of cheese" } }, at = 1 }
      sbo.remember({ name = "a hunk of cheese", type = "food", level = 1, affects = {}, raw = {} })
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (10468, 'local general store', 1)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last, currency) VALUES (10468, 1, 'A hunk of cheese', 1, 'No limit', 25, 1, 'gold')")
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (900, 'a far store', 1)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last, currency) VALUES (900, 1, 'A hunk of cheese', 1, 'No limit', 20, 1, 'gold')")
      sbo.dbx("INSERT INTO loot (t, who, item, src, n, room) VALUES (1, 'you', 'a hunk of cheese', 'a rat', 1, 10600)")
      sbo.quests = { ["2682"] = { name = "Cheese and Wine", phases = { { n = 3, text = "Recover and Keep a hunk of cheese", done = true } } } }""")
    o.lua('sbo.command("it cheese")')
    text = o.ev("OUT[1]")
    for want in ("You have", "in a cute little pixie bag", "Known", "Sold at", "local general store", "25 gold",
                 "Picked up", "from a rat", "Quests", "Cheese and Wine"):
        assert want in text, (want, text)
    assert text.index("local general store") < text.index("a far store"), "nearest shop first"
    links = [l[1] for l in o.ev("OUT[2]").values()]
    assert any(l.startswith("go to local general store") for l in links), links
    # short forms: i is still the Inspector, it is item
    eq(o.ev("sbo.cmdPick(sbo.CMDS, 'i').name"), "inspector", "i stays inspector")
    eq(o.ev("sbo.cmdPick(sbo.CMDS, 'it').name"), "item", "it is item")
    # sbo go cheese: the nearest shop that sells it
    o.lua("WALKED = nil; sbo.goTo = function(id) WALKED = id end; sbo.cfg.map = true; sbo.log = function() end")
    o.lua('sbo.command("go cheese")')
    eq(o.ev("sbo.planTrip(10500, WALKED, {}).legs[1].to"), 10468, "sbo go cheese: the nearest shop")


@test
def help_ends_at_see_also():
    # help look during the game's auto-run: the next step arrived before any prompt
    lines = open(fixture("help_then_autorun.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    o = Oven()
    o.lua('''sbo.cfg.window = true; sbo.cfg.promptPattern = "<%d+hp"; GAGGED = {}
      deleteLine = function() GAGGED[#GAGGED + 1] = line end''')
    o.lua('sbo.onSend(nil, "help look")')
    o.feed(*lines)
    o.feed("<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    gagged = list(o.ev("GAGGED").values())
    assert not any("Great North Road" in g or "You travel" in g or "runs in" in g for g in gagged), \
        f"the auto-run step was taken off the main screen: {[g for g in gagged if 'Road' in g or 'travel' in g]}"
    assert any("[1132] description" in g for g in gagged), "the help page itself went to the Help tab"
    page = o.ev("WIDGETS[sbo.helpPg.prefix .. sbo.helpPg.flip .. 'Label'].html") or ""
    assert "Great North Road" not in page and "LOOK" in page, "the Help tab has only the help page"


@test
def help_waits_for_its_page():
    # running: help typed, the next room (and another command's answer) arrives before the page -
    # they stay in the main window, the page alone goes to the Help tab
    room = [" Ayara Lake                                             NW     N     NE",
            "(-------------------------------------------------)     W <---(M)---> E",
            "                                                        SW     S     SE",
            "",
            "        ~~~~~~~~~~~~~~~",
            "~~~~~~~~~~~~~~~@~~~~~~~~~~~~~~~",
            "        ~~~~~~~~~~~~~~~",
            "A small speckled fish darts in and out of view."]
    page = ["[1345 ] BACKSTAB", "Last Updated [Tue Dec 17 15:06:29 2024]",
            "*Combat proficiency (10% complexity)", "*(No Specific Target) target, 2 second usage time",
            "", "Backstab is an attack from behind.", "", "SEE ALSO:", " [1347] dodge - move out of the way of an attack"]
    for before in (room, ["Whom do you wish to kick?"], room + ["<270hp 550sp 401st>"] + room):
        o = Oven()
        o.lua('''sbo.cfg.window = true; sbo.cfg.promptPattern = "<%d+hp"; GAGGED = {}
          deleteLine = function() GAGGED[#GAGGED + 1] = line end''')
        o.lua('sbo.onSend(nil, "help backstab")')
        o.feed(*before)
        o.feed("<270hp 550sp 401st>")
        o.feed(*page)
        o.feed("<270hp 550sp 401st>")
        o.L.execute("runTimers()")
        gagged = [g for g in o.ev("GAGGED").values() if not g.startswith("<270hp")]
        assert not any(g in before for g in gagged if g.strip()), f"taken off the main screen: {[g for g in gagged if g in before]}"
        assert "[1345 ] BACKSTAB" in gagged and "Backstab is an attack from behind." in gagged, f"the page went to the Help tab: {gagged}"
        html = o.ev("WIDGETS[sbo.helpPg.prefix .. sbo.helpPg.flip .. 'Label'].html") or ""
        assert "BACKSTAB" in html and "Ayara" not in html and "kick" not in html, "the Help tab has only the page"
    # other help replies start it too
    for first in ("2 help entries match the specified search criteria. To view a specific",
                  "These help entries match your specified search criteria. To view a specific",
                  "There were no direct matches for your search criteria. Here are some possible",
                  "That help entry does not exist."):
        assert Oven().ev('sbo.helpOpener(%r)' % first), first
    for other in ("Whom do you wish to kick?", "You do not see that here.", "Bob tells you 'help me'", "[CLAN] Bob: 'help'"):
        assert not Oven().ev('sbo.helpOpener(%r)' % other), other


@test
def help_facts_laid_out():
    # the "*" lines atop a skill's help page: type and target on top, "label: value" rows aligned,
    # the shops in one list, the rest as a list - every value kept
    page = ["[1345 ] BACKSTAB", "Last Updated [Tue Dec 17 15:06:29 2024]",
            "*Combat proficiency (10% complexity)", "*(No Specific Target) target, 2 second usage time",
            "*Classes granted this proficiency: Wizard, Priest, Rogue, Barbarian, Paladin, Ranger,",
            "                  Psionic, Monk (at 1% complexity)",
            "*Races afflicted by this proficiency: (No player races)", "*Stamina Required: 50",
            "*Skill Power: Every point of skill power correlates to a 3% chance that a successful backstab will result in an additional bleeding effect.",
            "*This proficiency is short ranged.",
            "*'backstab' is available for practice from the shop: 'Basic Combat Training'.",
            "*'backstab' is available for practice from the shop: 'the Way of the Whale - Atlantis'.",
            "*Saving throws are valued at a rate of (saving^0.92).", "      15^0.92 = 12", "     100^0.92 = 69",
            "", "NAME", "backstab - stab an opponent in the back"]
    o = Oven()
    o.lua('function FACTS(t, cols) local out, ours = sbo.helpFacts(t, cols) local r = {} for k, d in ipairs(out) do local p = "" for _, x in ipairs(sbo.dechoRuns(d)) do p = p .. x[2] end r[#r+1] = (ours[k] and "|" or " ") .. p end return table.concat(r, "\\n") end')
    got = o.L.globals().FACTS(o.L.table_from(page), 60).split("\n")
    want = [" [1345 ] BACKSTAB", " Last Updated [Tue Dec 17 15:06:29 2024]",
            "|Combat proficiency (10% complexity)", "|(No Specific Target) target, 2 second usage time", "|",
            "|Classes granted     Wizard, Priest, Rogue, Barbarian,",
            "|                    Paladin, Ranger, Psionic, Monk (at 1%",
            "|                    complexity)",
            "|Races afflicted by  (No player races)",
            "|Stamina Required    50",
            "|Skill Power         Every point of skill power correlates to",
            "|                    a 3% chance that a successful backstab",
            "|                    will result in an additional bleeding",
            "|                    effect.",
            "|Practice at         Basic Combat Training",
            "|                    the Way of the Whale - Atlantis", "|",
            "|· This proficiency is short ranged.",
            "|· Saving throws are valued at a rate of (saving^0.92).",
            "|     15^0.92 = 12", "|    100^0.92 = 69",
            " ", " NAME", " backstab - stab an opponent in the back"]
    eq(got, want, "help facts")
    # a "* " bullet in a page's text (rules lists) isn't a fact
    eq(o.L.globals().FACTS(o.L.table_from(["* Anti-idle scripts."]), 60), " * Anti-idle scripts.", "a bullet")
    shops = ["*'heal' is available for practice from the shop: 'Temple'.",
             "    Only during daylight.",
             "*'heal' is available for practice from the shop: 'Guild'."]
    eq(o.L.globals().FACTS(o.L.table_from(shops), 60),
       "|Practice at  Temple\n|               Only during daylight.\n|             Guild", "shop continuation")


@test
def upgrade_armor_tradeoffs():
    o = Oven()
    o.lua("""
      sbo.cfg.char = { total = 220, combat = { damage = 168, accuracy = 75 } }
      sbo.cfg.maxes = { hp = 1588 }
      sbo.cfg.arLoc = { head = 53, torso = 52, arms = 33, legs = 48, tail = 50 }
      sbo.cfg.arRate = 0.75
      local function armor(name, ar, affects)
        sbo.remember({ name = name, type = "armor", worn = "on the body", level = 45, ar = ar, affects = affects })
      end
      armor("a knight's breastplate", 22)
      armor("orc platemail", 7, { { "ar-torso", "3" }, { "accuracy", "5" } })
      armor("a reinforced breastplate", 23)
      armor("a New Kolvir breastplate", 16, { { "stamina", "68" } })
      sbo.eqNames = { "a knight's breastplate" }
      function upgrades(role)
        local lines = {}
        for _, row in ipairs(sbo.upgradeLines(100, true, role)) do
          local line = {}
          for _, seg in ipairs(row) do line[#line + 1] = seg[2] end
          lines[#lines + 1] = table.concat(line)
        end
        return table.concat(lines, "\\n")
      end
    """)
    main, tradeoffs = o.ev("upgrades(nil)").split("Offense trade-offs")
    assert "a reinforced breastplate" in main and "orc platemail" not in main, main
    assert "orc platemail" in tradeoffs and "torso hit damage +14.8%" in tradeoffs, tradeoffs
    assert "avg. hit gets through" in tradeoffs, tradeoffs
    o.lua("""
      local _, w = sbo.activeBuild()
      local pairs = sbo.upgradePairs(sbo.upgradeStock(), w, { level = 220, limit = 220 })
      for _, pair in ipairs(pairs) do
        assert(pair.name ~= "a New Kolvir breastplate", "unscored stamina masked an armor loss")
      end
    """)
    eq(o.ev("sbo.lastUpgrades[2].best"), "orc platemail", "trade-off keeps the compare link")
    offense = o.ev("upgrades('offense')")
    assert "orc platemail" in offense and "Offense trade-offs" not in offense, offense
    defense = o.ev("upgrades('defense')")
    assert "a reinforced breastplate" in defense and "orc platemail" not in defense, defense


@test
def upgrade_primary_stats_first():
    o = Oven()
    o.lua("""
      sbo.noteCombat({ "100 Damage: (+90 from weapon) (+10 from skill & strength)",
                        "75 Accuracy: (+24 from weapon) (+25 from weapon skill)",
                        "22% Critical Hit chance:" })
      sbo.cfg.char.total = 230
      sbo.cfg.maxes = { hp = 1600 }
      sbo.cfg.arLoc = { torso = 50, arms = 35 }
      local function armor(name, ar, accuracy)
        sbo.remember({ name = name, type = "armor", worn = "on the body", level = 100,
          ar = ar, affects = { { "accuracy", tostring(accuracy) } } })
      end
      local function weapon(name, damage, accuracy)
        sbo.remember({ name = name, type = "weapon", worn = "wielded as a weapon", level = 100,
          weapon = { name = "hook", stats = {
            { "Damage", tostring(damage + 10), { { tostring(damage), "weapon" }, { "+10", "skill & strength" } } },
            { "Accuracy", tostring(accuracy + 25), { { tostring(accuracy), "weapon" }, { "+25", "weapon skill" } } }
          } } })
      end
      armor("old breastplate", 22, 0)
      armor("more armor", 25, -15)
      armor("less extra armor", 24, 80)
      armor("worse armor", 12, 95)
      weapon("old hook", 90, 24)
      weapon("heavy hitter", 95, 8)
      weapon("accurate hook", 94, 45)
      weapon("weak hook", 85, 60)
      sbo.eqNames = { "old breastplate", "old hook" }
      function ranked()
        local _, w = sbo.activeBuild()
        return sbo.upgradePairs(sbo.upgradeStock(), w, { level = 230, limit = 230 })
      end
    """)
    pairs = list(o.ev("ranked()").values())
    armor = [p for p in pairs if p.old == "old breastplate" and not p.tradeoff]
    hooks = [p for p in pairs if p.old == "old hook"]
    assert [p.name for p in armor] == ["more armor", "less extra armor"]
    assert [p.name for p in hooks] == ["heavy hitter", "accurate hook"]
    assert next(p for p in pairs if p.name == "worse armor").tradeoff
    o.lua("""
      sbo.remember({ name = "equal armor, better recovery", type = "armor", worn = "on the body",
        level = 100, ar = 22, affects = { { "hp-regen", "20" } } })
    """)
    assert any(p.name == "equal armor, better recovery" for p in o.ev("ranked()").values())


@test
def raw_upgrades_list_all_positive_deltas_and_annwn_sources():
    o = Oven()
    o.lua(r"""
      sbo.cfg.window, sbo.cfg.tabs, sbo.cfg.tabAuto = true, true, false
      sbo.cfg.char = {total = 160}
      downloads = {}
      downloadFile = function(path, url) downloads[#downloads+1] = {path, url} end
      openUrl = function(url) OPENED = url end
      local function armor(name, worn, ar, level)
        sbo.remember({name = name, type = "armor", worn = worn, ar = ar, level = level,
          affects = {{"hp", "20"}, {"hp-regen", "3"}}})
      end
      local function weapon(name, kind, damage, accuracy)
        sbo.remember({name = name, type = "weapon", worn = "wielded as a weapon", level = 150,
          weapon = {name = kind, stats = {
            {"Damage", "555", {{tostring(damage), "weapon"}, {"50", "skill & strength"}}},
            {"Accuracy", "95", {{tostring(accuracy), "weapon"}}}, {"Critical Hit chance", "22%", {}},
          }}})
      end
      armor("worn plate", "on the body", 22, 150)
      armor("worn cap", "on the head", 5, 150)
      armor("a bad plate", "on the body", 21, 150)
      sbo.remember({name = "an archon-only plate", type = "armor", worn = "on the body", ar = 100, level = 150,
        extra = {{"Requires", {{"white", "archon-level greater than or equal to 61"}}}}})
      armor("a better cap", "on the head", 99, 150)
      armor("a future plate", "on the body", 28, 241)
      for i = 1, 17 do armor("a greater plate " .. i, "on the torso", 22 + i, 155) end
      weapon("old hook", "hook", 94, 24)
      weapon("new hook", "hook", 103, 38)
      weapon("strong dagger", "dagger", 140, 45)
      weapon("weak hook", "hook", 85, 45)
      sbo.eqNames = {"worn plate", "worn cap", "old hook"}
      local show = sbo.showSegmentPage
      sbo.showSegmentPage = function(pg, lines, links, keepScroll)
        if pg == sbo.upgradePg then UPROWS, UPLINKS = lines, links end
        show(pg, lines, links, keepScroll)
      end
      function findAction(text)
        for _, row in ipairs(UPROWS) do
          for _, seg in ipairs(row) do if seg[2] == text and seg.action then return seg.action end end
        end
      end
      function annwnReply(html)
        local path = downloads[#downloads][1]
        local f = assert(io.open(path, "wb")); f:write(html); f:close()
        sbo.onDownload("sysDownloadDone", path)
        for id, timer in pairs(timers) do
          if id == sbo.annwnTimer then timers[id] = nil; timer[2](); break end
        end
      end
      function viewText()
        return (table.concat(sbo.segsToDecho(UPROWS), "\n"):gsub("<%d+,%d+,%d+>", ""))
      end
      sbo.createWindow()
      sbo.tabShow("log", true)
      sbo.command("eq upg ar slot torso")
      assert(sbo.tabOn == "upgrades" and sbo.upgradePg.container == sbo.tabPages.upgrades)
      assert(#sbo.viewHist == 0 and not UPLINKS and #downloads == 1)
    """)
    eq(o.ev("#sbo.annwnPage.rows"), 18, "all raw increases in the selected wear slot")
    text = o.ev("viewText()")
    assert "AR 22 → 39 (+17)" in text and "HP +20" in text and "level 241 required" in text
    assert "a better cap" not in text and "a bad plate" not in text
    assert "an archon-only plate" not in text and "1 restricted item hidden" in text
    assert "Annwn lookup pending" in text
    assert "a%20greater%20plate%2017" in o.ev("downloads[1][2]")
    last_path = o.ev("downloads[1][1]")
    o.lua('findAction("Page 2 ▶")()')
    assert "17–18 of 18 · Page 2/2" in o.ev("viewText()")
    o.lua("""
      findAction("Damage")()
      assert(sbo.annwnPage.metric == "damage")
      findAction("[Type · All]")()
      findAction("hook")()
      findAction("AR")()
      assert(sbo.annwnPage.filter == "torso" and sbo.annwnPage.page == 2)
      findAction("◀ Page 1")()
      findAction("Damage")()
      assert(sbo.annwnPage.filter == "hook")
    """)
    eq(o.ev("#sbo.annwnPage.rows"), 1, "include matching weapons with flat damage gains only")
    assert "Damage 94 → 103 (+9)" in o.ev("viewText()")
    assert "Acc 24 → 38" in o.ev("viewText()") and "Crit 22%" in o.ev("viewText()")
    assert "strong dagger" not in o.ev("viewText()")
    o.lua('annwnReply("<h2>Item search results</h2>")')  # obsolete armor request yields to the hook
    assert "new%20hook" in o.ev("downloads[#downloads][2]")
    assert last_path != o.ev("downloads[#downloads][1]")
    o.lua('findAction("[Annwn]")()')
    assert "search/?search=name" in o.ev("OPENED")
    o.lua("""
      sbo.currentRoom = function() return 99 end
      sbo.placeOf = function(room)
        if tonumber(room) == 99 then return 12, "The Rune & Forest" end
      end
      sbo.windowSave = function() end
      sbo.dbx("INSERT INTO deaths (room, area) VALUES (%s, %s)", 99, "The Rune & Forest")
      sbo.dbx("INSERT INTO deaths (room) VALUES (99), (99), (100)")
      sbo.noteRoomDeath()
    """)
    o.feed("Player Information for: Another the Brave")
    o.lua("sbo.noteRoomDeath()")
    o.feed("Player Information for: Tester the Brave")
    o.lua("sbo.noteRoomDeath(); sbo.noteRoomDeath()")
    o.lua("""
      annwnReply([[<h2>Item search results</h2><a href="/item/4321">new hook</a>]])
      assert(downloads[#downloads][2] == "https://annwn.info/item/4321")
      annwnReply([[<h2>Item: new hook</h2>
        This item can be found in <a href="/area/99">Rune &amp; Forest</a>.<br />
        <span>*</span>This item is dropped in <a href="/area/99">Rune &amp; Forest</a> by the mob '<a href="/npc/3">Kaine&#39;s opponent</a>'.<br />]])
      findAction("[Annwn]")()
    """)
    text = o.ev("viewText()")
    assert "Rune & Forest · drops from Kaine's opponent" in text
    assert text.count("Rune & Forest") == 1
    assert " · 7 deaths (all characters)" in text
    o.feed("Player Information for: Another the Brave")
    o.lua('findAction("[Show restricted gear]")()')
    assert " · 7 deaths (all characters)" in o.ev("viewText()")
    o.lua("""
      sbo.pageCols = function() return 30 end
      findAction("[Hide restricted gear]")()
    """)
    assert "\n  7 deaths (all characters)" in o.ev("viewText()")
    assert all(len(line) <= 30 for line in o.ev("viewText()").splitlines() if "deaths (all characters)" in line)
    o.lua('sbo.pageCols = function() return 110 end; findAction("[Show restricted gear]")()')
    o.lua("""
      sbo.mapRun = function(q, planned) assert(planned); DEST = q end
      findAction("Rune & Forest")()
      assert(DEST == "Rune & Forest")
      findAction("Kaine's opponent")()
      assert(DEST == "Kaine's opponent")
    """)
    eq(o.ev("OPENED"), "https://annwn.info/item/4321", "confirmed item link")
    o.lua("""
      sbo.cfg.tabAuto, sbo.cfg.mirror.view = true, true
      local scroll, rows, page = sbo.upgradePg.scroll, UPROWS, sbo.annwnPage.page
      local transcript = {}
      local originalEcho = echo
      echo = function(win, text)
        if win == "main" and text then transcript[#transcript + 1] = text end
        return originalEcho(win, text)
      end
      findAction("[Details]")()
      assert(table.concat(transcript):find("new hook", 1, true))
      transcript = {}
      findAction("[Compare]")()
      assert(table.concat(transcript):find("Compare", 1, true))
      transcript = {}
      sbo.cfg.mirror.view = false
      findAction("[Details]")()
      assert(#transcript == 0)
      sbo.cfg.mirror.view = true
      echo = originalEcho
      assert(sbo.tabOn == "upgrades" and UPROWS == rows and sbo.upgradePg.scroll == scroll)
      assert(sbo.annwnPage.page == page and sbo.annwnPage.filter == "hook")
      local details = sbo.viewHist[sbo.viewPos].lines
      assert(table.concat(sbo.segsToDecho(details)):find("new hook", 1, true))
      assert(sbo.viewStale and sbo.tabNew.view)
      sbo.tabShow("view")
      sbo.tabShow("upgrades")
      assert(sbo.upgradePg.scroll == scroll and sbo.annwnPage.page == page)
    """)
    o.lua('sbo.command("eq upgrades damage weapon hook")')
    assert "drops from" in o.ev("viewText()") and o.ev("#downloads") == 3
    o.lua('sbo.command("eq upgrades damage weapon dagger")')
    o.lua('annwnReply([[<h2>Item search results</h2><a href="/item/1">strong dagger</a><a href="/item/2">strong dagger</a>]])')
    o.lua('findAction("[Annwn]")()')
    assert "search/?search=name" in o.ev("OPENED") and o.ev("#downloads") == 4
    assert "No unique Annwn match" in o.ev("viewText()")
    o.lua('sbo.command("eq upg dam")')
    text = o.ev("viewText()")
    assert "drops from" in text
    assert text.index("Dagger · replacing old hook") < text.index("strong dagger")
    assert text.index("Hook · replacing old hook") < text.index("new hook")
    assert text.index("strong dagger") < text.index("Hook · replacing old hook")
    o.lua("""
      sbo.command("eq upg ar slot torso")
      assert(viewText():find("an archon-only plate", 1, true))
      assert(viewText():find("archon-level greater than or equal to 61", 1, true))
      findAction("[Hide restricted gear]")()
      if downloads[#downloads][2]:find("archon%-only") then
        annwnReply([[<h2>Item search results</h2>]])
      end
      annwnReply([[<h2>Item search results</h2><a href="/item/14">a greater plate 17</a>]])
      annwnReply([[<h2>Item: a greater plate 17</h2>This item can be found in <a href="/area/20">Temple Crypt</a>.<br />]])
    """)
    assert "Temple Crypt" in o.ev("viewText()") and "Annwn lookup pending" in o.ev("viewText()")
    assert "plate%2016" in o.ev("downloads[#downloads][2]")
    o.lua('annwnReply("<h2>Service unavailable</h2>")')
    assert "Annwn lookup unavailable" in o.ev("viewText()")
    o.lua('findAction("Temple Crypt")()')
    eq(o.ev("DEST"), "Temple Crypt", "an area with no known mob still links to Go")
    o.lua('sbo.command("eq upg ar")')
    text = o.ev("viewText()")
    assert text.index("Head · replacing worn cap") < text.index("a better cap")
    assert text.index("Torso · replacing worn plate") < text.index("a greater plate 17")


@test
def upgrades_current_area_finds_cached_and_late_sources():
    o = Oven()
    o.lua(r"""
      sbo.cfg.window, sbo.cfg.tabs = true, true
      sbo.cfg.char = {total = 240}
      CURRENT = "The Towne of Rune"
      sbo.currentRoom = function() return 99 end
      sbo.placeOf = function() return 12, CURRENT end
      local function armor(name, ar, extra)
        sbo.remember({name = name, type = "armor", worn = "on the body", ar = ar, level = 150, extra = extra})
      end
      local function hook(name, damage)
        sbo.remember({name = name, type = "weapon", worn = "wielded as a weapon",
          weapon = {name = "hook", stats = {{"Damage", "", {{tostring(damage), "weapon"}}}}}})
      end
      local function source(name, ...)
        sbo.dbSet("annwn:item:" .. name, {at = os.time(), id = 3, sources = {...}})
      end
      armor("worn plate", 10)
      armor("distant plate", 13)
      armor("local plate", 12)
      armor("unknown plate", 14)
      armor("another unknown plate", 11)
      armor("restricted plate", 15, {{"Max level", {{"white", "200"}}}})
      hook("worn hook", 10)
      hook("local hook", 12)
      source("local plate", "Rune · sold by a merchant", "Sigil")
      source("distant plate", "Sigil")
      source("local hook", "Rune")
      sbo.eqNames = {"worn plate", "worn hook"}
      DOWNLOADS = {}
      downloadFile = function(path, url) DOWNLOADS[#DOWNLOADS + 1] = url end
      sbo.showSegmentPage = function(_, lines) UPROWS = lines end
      function click(label)
        for _, row in ipairs(UPROWS) do
          for _, seg in ipairs(row) do
            if seg[2] == label and seg.action then return seg.action() end
          end
        end
        error("missing " .. label)
      end
      function viewText() return (table.concat(sbo.segsToDecho(UPROWS), "\n"):gsub("<%d+,%d+,%d+>", "")) end
      function reply(html)
        local req = sbo.annwnRequest
        if html then
          local file = assert(io.open(req.path, "w")); file:write(html); file:close()
        end
        sbo.onDownload(html and "sysDownloadDone" or "sysDownloadError", req.path)
        local timer = sbo.annwnTimer
        local callback = timers[timer][2]; timers[timer] = nil; callback()
      end
      sbo.command("eq upg ar slot torso")
      click("[Current area]")
      CURRENT = "Sigil"
    """)
    text = o.ev("viewText()")
    assert "Area · The Towne of Rune" in text and "2 of 4 Annwn sources checked" in text
    assert "local plate" in text and "sold by a merchant" in text and "Sigil" not in text
    assert "distant plate" not in text and "unknown plate" not in text
    o.lua("""
      reply([[<h2>Item search results</h2><a href="/item/9">unknown plate</a>]])
      reply([[<h2>Item: unknown plate</h2>
        This item is dropped in Rune by the mob 'a guard'.<br />]])
    """)
    text = o.ev("viewText()")
    assert "3 of 4 Annwn sources checked" in text and "drops from a guard" in text
    assert text.index("unknown plate") < text.index("local plate")
    o.lua("reply()")
    assert "4 of 4 Annwn sources checked" in o.ev("viewText()")
    assert "1 Annwn lookup unavailable" in o.ev("viewText()")
    assert o.ev("#DOWNLOADS") == 3
    o.lua('click("Damage")')
    assert "local hook" in o.ev("viewText()") and "Area · The Towne of Rune" in o.ev("viewText()")
    o.lua('click("[Clear area filter]"); click("AR")')
    assert "distant plate" in o.ev("viewText()") and "Area · " not in o.ev("viewText()")
    o.lua('click("[Current area]")')
    assert "Area · Sigil" in o.ev("viewText()") and "distant plate" in o.ev("viewText()")


@test
def armor_upgrades_rank_by_overall_ar_and_show_slot_ar():
    o = Oven()
    o.lua("""
      sbo.cfg.window = true
      downloadFile = function() end
      sbo.showSegmentPage = function(_, lines) ARROWS = lines end
      local function armor(name, base, affects, relics)
        sbo.remember({name = name, worn = "on the body", type = "armor",
          ar = base, affects = affects, relicAffects = relics})
      end
      armor("worn plate", 22, {{"ar", "2"}, {"ar-torso", "1"}, {"ar-head", "2"}})
      armor("lower base plate", 20, {{"ar", "1"}, {"ar-torso", "6"}, {"ar-head", "8"}})
      armor("head-only gain", 24, {{"ar-head", "20"}})
      armor("stronger torso plate", 22, {{"ar", "4"}, {"ar-torso", "9", nil, "High Freq"}},
        {{"ar-torso", "4"}})
      sbo.eqNames = {"worn plate"}
      sbo.command("eq upg ar slot torso")
      local rows = sbo.annwnPage.rows
      assert(#rows == 3 and rows[1].item.name == "head-only gain" and rows[1].delta == -1)
      assert(rows[2].item.name == "stronger torso plate" and rows[2].delta == 5)
      assert(rows[3].item.name == "lower base plate" and rows[3].delta == 2)
    """)
    lines = list(o.ev("sbo.segsToDecho(ARROWS)").values())
    page = "\n".join(lines)
    assert "Torso AR 25 → 30 (+5)" in page and "Torso AR 25 → 27 (+2)" in page
    assert "Base AR 22 → 20" in page and "Head +5" in page and "Arms -1" in page
    assert "+1 ar" in page and "+6 ar-torso" in page and "+8 ar-head" in page
    assert "+4 ar-torso (relic)" in page and "+9 ar-torso (roll)" in page
    assert page.index("Torso AR 25 → 27 (+2)") < page.index("Base AR 22 → 20")


@test
def global_armor_outweighs_a_local_wrist_gain_in_bazaar_upgrades():
    o = Oven()
    o.lua("""
      local function wrist(name, affects)
        sbo.remember({name = name, type = "jewelry", worn = "on the wrist", level = 80, affects = affects})
      end
      wrist("a bracelet made of white marble", {{"ar", "2"}})
      wrist("a Darkland bracer", {{"ar-arms", "3"}})
      wrist("a bracelet with stronger global armor", {{"ar", "3"}})
      sbo.eqNames = {"a bracelet made of white marble"}
      sbo.cfg.char = {total = 240, combat = {damage = 264, accuracy = 74}}
      sbo.cfg.maxes = {hp = 2433}
      sbo.cfg.arLoc = {head = 92, torso = 79, arms = 87, legs = 79, tail = 76}
      local rows = sbo.rawUpgradeRows("ar")
      assert(#rows == 2 and rows[1].item.name == "a bracelet with stronger global armor")
      local darkland = rows[2]
      assert(darkland.item.name == "a Darkland bracer" and darkland.delta == 1)
      assert(darkland.armorTradeoff and darkland.armorProtection < 0)
      local compare = sbo.combatModel(darkland.old.item, darkland.item)
      assert(math.abs(darkland.armorProtection - compare.armorProtection) < 1e-8)
      sbo.lastStatusPrompt = "<200hp 200sp 200st>"
      gmcp.char = {status = {state = "playing"}}
      sbo.command("vendor upgrades 1000 10000 slot wrist")
      assert(sbo.vendorSearch.names["a bracelet with stronger global armor"])
      assert(not sbo.vendorSearch.names["a darkland bracer"])
    """)


@test
def upgrade_tab_filters_race_and_past_maximum_levels():
    o = Oven()
    o.lua(r"""
      sbo.cfg.window = true
      sbo.cfg.char = {race = "Sahuagin", total = 240, stats = {strength = {cur = 20}}}
      sbo.cfg.wearMargin = 5
      downloadFile = function() end
      sbo.showSegmentPage = function(_, lines) UPROWS = lines end
      local function armor(name, ar, level, extra)
        sbo.remember({name = name, worn = "on the body", type = "armor", ar = ar, level = level, extra = extra})
      end
      local function weapon(name, damage, extra)
        sbo.remember({name = name, worn = "wielded as a weapon", type = "weapon", extra = extra,
          weapon = {name = "hook", stats = {{"Damage", "", {{tostring(damage), "weapon"}}}}}})
      end
      local race = {"Requires", {{"white", "race equal to ogre"}}}
      local past = {"Max level", {{"white", "100"}, {"white", "(Enforced)"}}}
      local strength = {"Requires", {{"white", "strength equal to 25"}}}
      armor("worn armor", 20, 200)
      armor("elsewhere armor", 25, 200, {{"Requires", {{"white", "current location equal to rune"}}}})
      armor("ogre armor", 32, 200, {strength, race})
      armor("old armor", 29, 100, {past})
      armor("an ice girdle", 28, 130, {{"Max level", {{"white", "200"}, {"white", ""}}}})
      armor("at cap armor", 26, 200, {{"Max level", {{"white", "240"}}}})
      armor("future armor", 24, 241, {{"Min level", {{"white", "250"}}}})
      sbo.remember({name = "worn ring", worn = "on the finger", type = "armor", ar = 0, level = 100})
      sbo.remember({name = "a cavalier's combat kit", worn = "on the finger", type = "armor", ar = 32, level = 241,
        extra = {{"Requires", {{"oven_item", "archon-level greater than or equal to 75"}, {"oven_dim", ""}}}}})
      sbo.remember({name = "a hero's ring", worn = "on the finger", type = "armor", ar = 1, level = 241})
      weapon("worn hook", 100)
      weapon("ogre hook", 120, {race})
      weapon("past requirement hook", 120,
        {{"Requires", {{"white", "level less than 150"}, {"white", ""}}}})
      weapon("usable hook", 115)
      sbo.eqNames = {"worn armor", "worn hook", "worn ring"}
      function click(label)
        for _, row in ipairs(UPROWS) do
          for _, seg in ipairs(row) do
            if seg[2] == label and seg.action then return seg.action() end
          end
        end
        error("missing " .. label)
      end
      function report() return table.concat(sbo.segsToDecho(UPROWS), "\n") end
      sbo.command("eq upg ar slot torso")
    """)
    page = o.ev("report()")
    assert "3 restricted items hidden" in page
    assert "future armor" in page and "min level 250" in page and "elsewhere armor" in page
    assert "at cap armor" in page and "ice girdle" not in page and "ogre armor" not in page and "old armor" not in page
    o.lua('click("[Show restricted gear]")')
    page = o.ev("report()")
    assert "ogre armor" in page and "ogre only" in page and "strength equal to 25" in page
    assert "old armor" in page and "max level 100" in page
    assert "ice girdle" in page and "max level 200" in page
    o.lua('click("Damage")')
    page = o.ev("report()")
    assert "ogre hook" in page and "past requirement hook" in page
    o.lua('click("[Hide restricted gear]")')
    page = o.ev("report()")
    assert "usable hook" in page and "ogre hook" not in page and "past requirement hook" not in page
    o.lua('click("AR")')
    assert "ogre armor" not in o.ev("report()")
    o.lua('sbo.cfg.char.race = nil; sbo.command("eq upg dam weapon hook")')
    page = o.ev("report()")
    assert "ogre hook" in page and "check requirements" in page
    assert "past requirement hook" not in page
    o.lua('sbo.command("eq upg ar slot finger")')
    page = o.ev("report()")
    assert "a hero's ring" in page and "combat kit" not in page
    o.lua('click("[Show restricted gear]")')
    assert "combat kit" in o.ev("report()")
    o.lua('click("[Hide restricted gear]")')
    assert "combat kit" not in o.ev("report()")
    o.lua("sbo.dropPages(); assert(sbo.upgradePg == nil)")


@test
def damage_search_includes_equal_damage_after_upgrades():
    o = Oven()
    o.lua("""
      sbo.cfg.window = true
      downloadFile = function() end
      sbo.showSegmentPage = function(_, lines) UPROWS = lines end
      local function hook(name, base)
        sbo.remember({name = name, type = "weapon", worn = "wielded as a weapon",
          weapon = {name = "hook", stats = {{"Damage", "360", {{tostring(base), "weapon"}}}}}})
      end
      hook("wearing", 185)
      hook("equal hook", 185)
      hook("lower hook", 175)
      hook("higher hook", 190)
      sbo.eqNames = {"wearing"}
      sbo.command("eq upg dam weapon hook")
      local result = sbo.annwnPage.rows
      assert(#result == 2 and result[1].item.name == "higher hook" and result[2].item.name == "equal hook")
      local colors = {}
      for _, row in ipairs(UPROWS) do
        for _, seg in ipairs(row) do
          if seg[2]:find("Damage 185", 1, true) then colors[#colors+1] = seg[1] end
        end
      end
      assert(#colors == 2 and colors[1] ~= colors[2])
    """)
    page = "\n".join(o.ev("sbo.segsToDecho(UPROWS)").values())
    assert "Damage 185 → 190 (+5)" in page
    assert "Damage 185 → 185 (equal)" in page


@test
def shared_weapon_upgrades_respect_proficiency_and_flag_backstab_loss():
    o = Oven()
    o.lua("""
      sbo.cfg.char = {total = 240, combat = {damage = 100, accuracy = 50, crit = 0,
        dmgParts = {weapon = 100}, accParts = {weapon = 25, ["weapon skill"] = 25}}}
      sbo.cfg.skills = {hook = {lrnd = 75}, axe = {lrnd = 100}, sword = {lrnd = 1}}
      local function weapon(name, kind, dtype, damage)
        sbo.remember({name = name, worn = "wielded as a weapon", type = "weapon", level = 150,
          weapon = {name = kind, dmgType = dtype, critMult = "2x", stats = {
            {"Damage", tostring(damage), {{tostring(damage), "weapon"}}},
            {"Accuracy", "25", {{"25", "weapon"}}},
          }}})
      end
      weapon("worn hook", "hook", "pierce", 100)
      weapon("nimble axe", "axe", "slash", 98)
      weapon("untrained sword", "sword", "slash", 105)
      weapon("piercing sword", "sword", "pierce", 120)
      sbo.eqNames = {"worn hook"}
      local rows = sbo.rawUpgradeRows("damage")
      assert(#rows == 1 and rows[1].item.name == "nimble axe")
      assert(rows[1].offense.after > rows[1].offense.now and rows[1].losesBackstab)
      assert(sbo.backstabCompatible(sbo.items["piercing sword"]))
      assert(not sbo.backstabCompatible(sbo.items["untrained sword"]))
      sbo.cfg.window, sbo.cfg.tabs = true, true
      sbo.tabWindowShow, sbo.tabShow = function() end, function() end
      local messages = {}
      sbo.say = function(text) messages[#messages + 1] = text end
      sbo.command("upg all")
      assert(sbo.annwnPage.metric == "all" and sbo.annwnPage.rows[1].losesBackstab)
      assert(messages[1]:find("Comparing your equipment", 1, true))
      assert(messages[2]:find("1 upgrade candidate · Upgrades tab", 1, true))
      assert(messages[2]:find("checking Annwn sources for page 1 (0/1)", 1, true))
    """)


@test
def upgrade_favorites_remain_visible_after_equipping_the_item():
    o = Oven()
    o.lua("""
      sbo.cfg.window, sbo.cfg.tabs = true, true
      sbo.cfg.char = {total = 200}
      downloadFile = function() end
      sbo.showSegmentPage = function(_, lines) FAVORITE_PAGE = lines end
      local function click(text)
        for _, row in ipairs(FAVORITE_PAGE) do
          for _, seg in ipairs(row) do
            if seg[2] == text and seg.action then return seg.action() end
          end
        end
        error("missing " .. text)
      end
      sbo.remember({name="old plate", type="armor", worn="on the body", ar=20})
      sbo.remember({name="favorite plate", type="armor", worn="on the body", ar=25})
      sbo.eqNames = {"old plate"}
      sbo.command("eq upg ar")
      click("[Favorite]")
      assert(sbo.dbGet("upgrades:favorites")["favorite plate"])
      click("Favorites")
      assert(#sbo.annwnPage.rows == 1 and sbo.annwnPage.rows[1].delta == 5)

      sbo.eqNames = {"favorite plate"}
      sbo.command("upg favorites")
      local row = sbo.annwnPage.rows[1]
      assert(row and row.item.name == "favorite plate" and row.old == nil)
      click("[Remove favorite]")
      assert(#sbo.annwnPage.rows == 0 and not next(sbo.dbGet("upgrades:favorites")))
    """)


@test
def an_empty_slot_counts_as_wearing_nothing():
    o = Oven()
    o.lua("""
      sbo.cfg.char = { total = 234 }
      sbo.cfg.arLoc = { torso = 52, legs = 30 }
      sbo.remember({ name = "worn breastplate", type = "armor", worn = "on the body", level = 10, ar = 22 })
      sbo.remember({ name = "ebony boots", type = "armor", worn = "on the feet", level = 10, ar = 6 })
      sbo.remember({ name = "bare sandals", type = "armor", worn = "on the feet", level = 10, ar = 0 })
      sbo.eqNames = { "worn breastplate" }
      ROWS = {}
      for _, row in ipairs(sbo.rawUpgradeRows("ar")) do ROWS[#ROWS + 1] = row.item.name .. "|" .. row.old.item.name end
    """)
    eq(list(o.ev("ROWS").values()), ["ebony boots|nothing (feet empty)"], "bare feet: boots with AR are an upgrade")


@test
def vendor_upgrades_uses_every_candidate():
    o = Oven()
    o.lua("""
      sbo.lastStatusPrompt = "<1653hp 1686sp 1600st>"
      gmcp.char = { status = { state = "playing" } }
      sbo.cfg.char = { total = 234, combat = { damage = 168, accuracy = 75 } }
      sbo.cfg.maxes = { hp = 1653 }
      sbo.cfg.arLoc = { torso = 52, arms = 33 }
      local function armor(name, ar, relics, affects, extra)
        sbo.remember({ name = name, type = "armor", worn = "on the body", level = 110,
          ar = ar, relicAffects = relics, affects = affects, extra = extra })
      end
      armor("worn breastplate", 22)
      armor("a New Kolvir breastplate", 16)
      armor("Divusmors' Clawguards", 20, nil, {{"ar-torso", "5"}})
      armor("the claws of a dracolich", 23, { { "hp", "3" } })
      armor("an archon claw breastplate", 30, nil, nil,
        {{"Requires", {{"white", "archon-level greater than or equal to 61"}}}})
      sbo.eqNames = { "worn breastplate" }
      local combatModel = sbo.combatModel
      sbo.combatModel = function(old, new, offenseOnly)
        assert(offenseOnly and new.type == "weapon", "only weapons use the offense model")
        return combatModel(old, new, offenseOnly)
      end
      sbo.dbSet("annwn:item:divusmors' clawguards", {at = os.time(), id = 4321,
        sources = {"Rune Forest · drops from a feral wolverine mother"}})
      sent = {}
      send = function(cmd) sent[#sent+1] = cmd; sbo.onSend(nil, cmd) end
      local function capture(lines)
        local text = {}
        VENDOR_ROWS = lines
        for _, row in ipairs(lines) do
          local parts = {}
          for _, seg in ipairs(row) do parts[#parts+1] = seg[2] end
          text[#text+1] = table.concat(parts)
        end
        report = table.concat(text, "\\n")
      end
      local viewOut = sbo.viewOut
      sbo.viewOut = function(lines, links, background)
        if background then return viewOut(lines, links, background) end
        capture(lines)
      end
      local show = sbo.showSegmentPage
      sbo.showSegmentPage = function(pg, lines, links, keepScroll)
        if pg == sbo.upgradePg then capture(lines) end
        return show(pg, lines, links, keepScroll)
      end
      function vendorAction(label)
        for _, row in ipairs(VENDOR_ROWS) do
          for _, cell in ipairs(row) do
            if cell[2] == label and cell.action then return cell.action end
          end
        end
      end
      function fireVendorTimer()
        local id = assert(sbo.vendorSearch.timer)
        local timer = timers[id]
        timers[id] = nil
        CLOCK_OFFSET = CLOCK_OFFSET + timer[1]
        timer[2]()
        return timer[1]
      end
      function startVendor()
        local sentBefore = #sent
        sbo.command("vendor upgrades 10,000 250,000")
        if #sent == sentBefore then fireVendorTimer() end
        assert(sent[#sent] == "vendor search *claw*")
      end
    """)
    o.lua("startVendor()")
    assert o.ev("sbo.vendorSearch.names['an archon claw breastplate']") is None
    o.feed(
        "* Item 'Divusmors' Clawguards' [240,000 gp], found with vendor #38: 'A Shop', leased by Seller.",
        "* Item 'Divusmors' Clawguards' [2,000,000 gp], found with vendor #39: 'Another Shop', leased by Seller.",
        "* Item 'the claws of a dracolich' [100,000 gp], found with vendor #60: 'Someone's shop', leased by Seller.",
        "* Item 'the claws of a dracolich' [100,000 gp], found with vendor #61: 'The shop', leased by Clan 166, A Clan.",
        "* Item 'the claws of a dracolich' [130,000 gp], found with vendor #52: 'The shop', leased by Seller.",
        "* Item 'an ordinary claw' [150,000 gp], found with vendor #2: 'A Shop', leased by Seller.",
        "* Item 'a New Kolvir breastplate' [30,300 gp], found with vendor #41: 'A Shop', leased by Seller.",
        "A total of [7] items out of a maximum of 2500.",
    )
    o.lua("runTimers()")
    report = o.ev("report")
    assert "2 of 2 database candidates checked" in report
    assert "Divusmors' Clawguards" in report and "240,000 gp" in report and "2,000,000 gp" not in report
    assert "Torso AR 22 → 25 (+3)" in report
    assert "Rune Forest" in report and "drops from a feral wolverine mother" in report
    assert "Needs inspection" in report and "Check this copy's relics" in report
    assert "Torso · replacing worn breastplate" in report and "Wearing" in report and "For sale" in report
    assert all(f"#{vendor} ·" in report for vendor in (60, 61, 52))
    assert "Clan 166, A Clan" in report and "Someone's shop" in report
    assert "an ordinary claw" not in report and "a New Kolvir breastplate" not in report

    o.lua("""
      assert(sbo.tabOn == "upgrades" and sbo.upgradePg.container == sbo.tabPages.upgrades)
      sbo.tabShow("log")
      sbo.tabShow("upgrades")
      local scroll, rows = sbo.upgradePg.scroll, VENDOR_ROWS
      vendorAction("[Details]")()
      vendorAction("[Compare]")()
      assert(sbo.tabOn == "upgrades" and sbo.upgradePg.scroll == scroll and VENDOR_ROWS == rows)
      local compare = table.concat(sbo.segsToDecho(sbo.viewHist[sbo.viewPos].lines))
      assert(compare:find("worn breastplate", 1, true) and compare:find("Divusmors' Clawguards", 1, true))
      vendorAction("[Directions]")()
      assert(sent[#sent] == "vendor where Seller")
      sbo.cfg.tabs = false
    """)

    o.lua("startVendor()")
    sent = o.ev("#sent")
    o.feed("You will be able to search for vendor items again in 6 seconds.",
           "[SAFE]<1653hp 1686sp 1600st>")
    assert o.ev("#sent") == sent
    assert o.ev("sbo.vendorSearch.checkedCount") == 0
    assert o.ev("fireVendorTimer()") >= 6.99
    assert o.ev("#sent") == sent + 1 and o.ev("sent[#sent]") == "vendor search *claw*"
    o.feed("You will be able to search for vendor items again in 1 second.")
    assert o.ev("#sent") == sent + 1
    assert o.ev("fireVendorTimer()") > 6
    assert o.ev("sent[#sent]") == "vendor search *claw*"
    o.feed(
        "* Item 'Divusmors' Clawguards' [250,000 gp], found with vendor #38: 'A Shop', leased by Seller.",
        "A total of [1] item out of a maximum of 1.",
    )
    assert o.ev("sbo.vendorSearch.checkedCount") == 0
    assert o.ev("fireVendorTimer()") > 6
    assert o.ev("sent[#sent]") == "vendor search *clawguards*"
    o.feed(
        "* Item 'Divusmors' Clawguards' [250,000 gp], found with vendor #38: 'A Shop', leased by Seller.",
        "[C]ontinue [R]edraw [B]ack [E]xit:",
    )
    sent = o.ev("#sent")
    o.feed("[C]ontinue [R]edraw [B]ack [E]xit:")
    assert o.ev("fireVendorTimer()") < 1
    assert o.ev("#sent") == sent + 1 and o.ev("sent[#sent]") == "c"
    assert o.ev("sbo.vendorSearch")
    o.feed("[C]ontinue [R]edraw [B]ack [E]xit: c")
    assert not o.ev("sbo.vendorSearch.pager")
    o.feed(
        "* Item 'an ordinary claw' [150,000 gp], found with vendor #2: 'A Shop', leased by Seller.",
        "[C]ontinue [R]edraw [B]ack [E]xit:",
    )
    o.lua('send("c")')
    assert not o.ev("sbo.vendorSearch.pager") and o.ev("#sent") == sent + 2
    o.feed("A total of [2] items out of a maximum of 2500.")
    o.lua("fireVendorTimer()")
    assert o.ev("sent[#sent]") == "vendor search *dracolich*"
    o.feed("A total of [2] items out of a maximum of 2500.")
    assert o.ev("sbo.vendorSearch.checkedCount") == 1
    o.lua('sbo.command("stop")')
    assert not o.ev("sbo.vendorSearch")
    assert "1 of 2 database candidates checked" in o.ev("report")
    assert o.ev("report").count("250,000 gp\n") == 1
    assert o.ev("report").count("#38 ·") == 1

    o.lua("startVendor()")
    o.feed("Unacceptable use of wildcards.", "Type 'HELP VENDOR' for more information.",
           "[SAFE]<1653hp 1686sp 1600st>")
    assert o.ev("sbo.vendorSearch.checkedCount") == 0
    o.lua("fireVendorTimer()")
    assert o.ev("sent[#sent]") != "vendor search *claw*"
    o.lua('sbo.command("stop")')

    o.lua('startVendor(); send("look")')
    assert "interrupted" in o.ev("report")
    assert not o.ev("sbo.vendorSearch")

    o.lua("""
      sbo.noteCombat({ "100 Damage: (+90 from weapon) (+10 from skill & strength)",
        "49 Accuracy: (+24 from weapon) (+25 from weapon skill)" })
      local function weapon(name, kind, damage, level, extra)
        sbo.remember({name = name, worn = "wielded as a weapon", type = "weapon", level = level or 100, extra = extra,
          weapon = {name = kind, stats = {
            { "Damage", tostring(damage + 10), {{ tostring(damage), "weapon" }, { "+10", "skill & strength" }} },
            { "Accuracy", "49", {{ "24", "weapon" }, { "+25", "weapon skill" }} },
          }}})
      end
      weapon("worn hook", "hook", 90)
      weapon("superior hook", "hook", 99)
      weapon("equal hook", "hook", 90)
      weapon("weaker hook", "hook", 89)
      weapon("future hook", "hook", 120, 300)
      weapon("overleveled hook", "hook", 125, 100, {{"Max level", {{"white", "150"}}}})
      weapon("hook-shaped blade", "dagger", 115)
      local function armor(name, slot, ar, attr)
        sbo.remember({name = name, worn = "on the " .. slot, type = "armor", level = 100,
          ar = ar, extra = attr and { {"Also", {{"white", attr}}} } })
      end
      armor("worn gauntlets", "hands", 5)
      armor("battering gauntlets", "hands", 12, "battering-fists")
      armor("plain gauntlets", "hands", 12)
      armor("wrong-slot fists", "body", 30, "battering-fists")
      sbo.eqNames = {"worn breastplate", "worn gauntlets", "worn hook"}
      sbo.command("vendor upgrades 10000 250000 weapon hook")
    """)
    candidates = list(o.ev("sbo.vendorSearch.candidates").values())
    assert [pair.name for pair in candidates] == ["superior hook", "equal hook"]
    assert all("Est. damage/round" in pair.change for pair in candidates)
    assert [round(pair.delta, 5) for pair in candidates] == [4.41, 0]
    assert not candidates[0].row.losesBackstab
    o.lua('sbo.command("stop"); sbo.command("vendor upgrades 10000 250000 slot hands attr *-fists")')
    candidates = list(o.ev("sbo.vendorSearch.candidates").values())
    assert [pair.name for pair in candidates] == ["battering gauntlets"], [pair.name for pair in candidates]
    o.lua("fireVendorTimer()")
    o.feed(
        "* Item 'battering gauntlets' [15,000 gp], found with vendor #38: 'A Shop', leased by Seller.",
        "[C]ontinue [R]edraw [B]ack [E]xit:",
    )
    sent = o.ev("#sent")
    o.lua('sbo.command("stop"); runTimers()')
    assert o.ev("#sent") == sent
    report = o.ev("report")
    assert "Hands · replacing worn gauntlets" in report and "Attributes battering-fists" in report, report


@test
def upgrades_up_to_a_level():
    # sbo upgrades eqdb 175: what you can wear now, then what's better up to that level in its own section
    o = Oven()
    o.lua('''
      sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { torso = 10 }; sbo.cfg.char = sbo.cfg.char or {}; sbo.cfg.char.total = 142
      local function it(n, lvl, acc, eqdb) return { name = n, worn = "on body", level = lvl, affects = { { "accuracy", tostring(acc) } }, ar = 1, raw = {}, eqdb = eqdb } end
      sbo.remember(it("a worn vest", 100, 1))
      sbo.remember(it("a fine vest", 140, 4, "h1"))      -- wearable now
      sbo.remember(it("a great vest", 170, 9, "h2"))     -- later
      sbo.remember(it("a far vest", 200, 20, "h3"))      -- past the asked level
      sbo.eqNames = { "a worn vest" }
      function UP(mx) local t = {} for _, r in ipairs(sbo.upgradeLines(100, true, nil, "eqdb", mx)) do local x = {} for _, seg in ipairs(r) do x[#x+1] = seg[2] end t[#t+1] = table.concat(x) end return table.concat(t, "\\n") end''')
    plain = o.ev("UP(nil)")
    assert "a fine vest" in plain and "a great vest" not in plain, plain
    assert "a worn vest  (lv 100 · ar 1)" in plain and "a fine vest  (lv 140 · ar 1)" in plain, plain
    up = o.ev("UP(175)")
    now, later = up.split("Up to level 175")
    assert "Wearable now" in now and "a fine vest" in now and "a great vest" not in now, up
    assert "a great vest" in later and "(lv 170 · ar 1)" in later and "a far vest" not in later, up
    assert "up to level 175" in up.split("\n")[0], up
    # the command reads the level; a number alone still compares
    o.lua('SEEN = nil; local u = sbo.upgradeLines; sbo.upgradeLines = function(w, a, r, s, m) SEEN = m; return u(w, a, r, s, m) end; sbo.command("eq upgrades eqdb 175")')
    eq(o.ev("SEEN"), 175, "sbo eq upgrades eqdb 175")
    # the game's rule, learned from its refusal: wearable up to 5 above your level
    o.lua('sbo.remember({ name = "a near vest", worn = "on body", level = 146, affects = { { "accuracy", "6" } }, ar = 1, raw = {}, eqdb = "h4" })')
    assert "a near vest" not in o.ev("UP(175)").split("Up to level")[0], "margin unknown: not yet"
    o.feed("A book of lottery tickets is level 241; you are too low a level to wear it until you reach level 236.")
    eq(o.ev("sbo.cfg.wearMargin"), 5, "learned: 5")
    now = o.ev("UP(175)").split("Up to level")[0]
    assert "a near vest" in now and "up to level 147: your 142 + 5" in now, now
    # the lean: set, shown in the title; an unknown role lists the real ones
    o.lua('SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end; sbo.command("eq build role defense 1.5")')
    assert "defense ×1.5" in o.ev("UP(nil)").split("\n")[0], o.ev("UP(nil)").split("\n")[0]
    o.lua('sbo.command("eq build role utility 2")')
    assert any("recovery" in m and "utility" not in m.split(" - ")[0] for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())


@test
def upgrade_requirements_and_paired_slots():
    o = Oven()
    o.lua("""
      sbo.cfg.char = { total = 180, combat = { damage = 100, accuracy = 75, crit = 10 } }
      sbo.cfg.maxes = { hp = 1000 }
      sbo.cfg.arLoc = { torso = 20 }
      local function ring(name, affects, extra)
        sbo.remember({ name = name, worn = "on a finger", level = 120, affects = affects, raw = {}, extra = extra })
      end
      ring("small ring", { { "hp", "10" } })
      ring("knife ring", { { "damage", "5" } })
      ring("new ring", { { "damage", "10" } })
      ring("life ring", { { "melee-vamp-prcnt", "10" }, { "hp", "10" } })
      ring("restricted ring", { { "damage", "80" } }, { { "Min level", { { "white", "200" } } } })
      sbo.eqNames = { "knife ring", "small ring" }
      function upgrades(level)
        local lines = {}
        for _, row in ipairs(sbo.upgradeLines(100, true, nil, nil, level)) do
          local parts = {}
          for _, seg in ipairs(row) do parts[#parts + 1] = seg[2] end
          lines[#lines + 1] = table.concat(parts)
        end
        return table.concat(lines, "\\n")
      end
    """)
    now, later = o.ev("upgrades(200)").split("Up to level 200")
    assert "restricted ring" not in now and "restricted ring" in later
    o.ev("upgrades(nil)")
    swaps = {row["best"]: row["cur"] for row in o.ev("sbo.lastUpgrades").values()}
    eq(swaps["new ring"], "small ring", "swap that gives the bigger measured improvement")
    assert "Also review life ring" in now or "Review effects" in now, now
    assert "melee-vamp-prcnt" in now, now
    o.lua("""
      R = sbo.items["restricted ring"]
      R.extra = { { "Requires", { { "white", "level greater than 185" }, { "white", "  (Enforced)" } } } }
    """)
    eq(o.ev("(sbo.itemUsable(R, 185))"), False, "strict minimum keeps the requirement suffix out")
    eq(o.ev("(sbo.itemUsable(R, 186))"), True, "future character level passes")
    o.lua('R.extra = { { "Requires", { { "white", "race equal to ogre" } } } }')
    eq(o.ev("select(3, sbo.itemUsable(R))[1]"), "race equal to ogre", "missing race is reported")


@test
def weapons_against_fists():
    # fighting unarmed: a weapon is weighed against your fists - hand to hand's damage, accuracy, crit and skill
    # against the weapon's own and its proficiency
    o = Oven()
    o.lua("""sbo.cfg.skills = { ['hand to hand'] = { lrnd = 80, cmplx = 1 }, hook = { lrnd = 75, cmplx = 9 }, dagger = { lrnd = 2, cmplx = 1 } }""")
    o.ev("sbo.noteCombat")(o.ev("function(...) return {...} end")(
      "With hand to hand, you will deal Low water damage with Max accuracy, at Min range, with a High chance to crit for 2x damage.",
      "132 Damage: (+102 from weapon) (+30 from skill & strength)",
      "95 Accuracy: (+25 from weapon skill) (+45 from fists) (+11 from agility)",
      "22% Critical Hit chance:  (+22 from hand to hand)"))
    o.lua('''
      sbo.cfg.maxes = { hp = 365 }; sbo.cfg.arLoc = { torso = 10 }; sbo.cfg.char.total = 50
      local function w(n, kind, d, a, c) return { name = n, worn = "wielded as a weapon", level = 10, raw = {}, affects = {}, keywords = kind,
        weapon = { summary = "Your " .. kind .. " will deal " .. d .. " pierce damage", dmgLevel = d, accuracy = a, critChance = c } } end
      sbo.remember({ name = "a worn vest", worn = "on body", level = 10, affects = {}, ar = 1, raw = {} })
      sbo.remember(w("a sharp hook", "hook", "Max", "Max", "Max"))
      sbo.remember(w("a dull dagger", "dagger", "Max", "Max", "Max"))
      sbo.eqNames = { "a worn vest" }''')
    eq(o.ev("sbo.cfg.char.combat.wpn.dmgLevel"), "Low", "eq's words for your fists are kept")
    # the hook: Max (112) damage against Low (85); same accuracy; skill 75 is still 25, + 9/30
    dmg = o.ev("sbo.combatModel(nil, sbo.items['a sharp hook']).offense.parts.damage[2]")
    assert abs(dmg - (132 + 102 * (112 / 85 - 1))) < 0.01, dmg
    acc = o.ev("sbo.combatModel(nil, sbo.items['a sharp hook']).offense.parts.accuracy[2]")
    assert abs(acc - (95 + 9 / 30)) < 0.01, acc
    # the dagger: barely learned - 2/3 accuracy instead of 25
    acc = o.ev("sbo.combatModel(nil, sbo.items['a dull dagger']).offense.parts.accuracy[2]")
    assert abs(acc - (95 - 25 + 2 / 3 + 1 / 30)) < 0.01, acc
    up = "\n".join("".join(str(g[2]) for g in r.values()) for r in o.ev("(sbo.upgradeLines(100, true))").values())
    assert "your fists" in up and "a sharp hook" in up, up
    assert "a sharp hook  (lv 10)" in up and "your fists  (lv 50)" in up, up
    assert "weapon hand to hand 80%→hook 75%  damage type water→pierce" in up, up
    assert "hand to hand 80%→hook 75%" in up and "weapon skill's part of damage" in up, up
    # the item's page measured what you'd deal with it: those parts are used (skill and strength included)
    o.lua("""sbo.cfg.skills['martial arts'] = { lrnd = 76 }; sbo.cfg.skills['two-handed axe'] = { lrnd = 42, cmplx = 1 }; sbo.cfg.skills.axe = { lrnd = 5 }
      sbo.remember({ name = "a heavy battleaxe", worn = "wielded as a weapon", level = 10, raw = {}, affects = {},
        keywords = "heavy battleaxe two-handed axe", weapon = { name = "two-handed axe",
          summary = "Your two-handed axe will deal Max slash damage", dmgLevel = "Max", accuracy = "High", critChance = "Low",
          stats = { { "Damage", "121", { { "+134", "weapon" }, { "-13", "skill & strength" } } },
                    { "Accuracy", "76", { { "+13", "weapon skill" }, { "+38", "weapon" } } } } } })
      M_ = sbo.combatModel(sbo.FISTS, sbo.items['a heavy battleaxe'])""")
    eq(o.ev("M_.offense.parts.damage[2]"), 121, "fists 132 - (102 + 30) + (134 - 13)")
    eq(o.ev("M_.offense.parts.accuracy[2]"), 76, "95 - (25 + 45) + (13 + 38)")
    eq(o.ev("M_.skill[3]"), "two-handed axe", "the page's own kind, not 'axe' from its keywords")
    eq(o.ev("M_.notCalc"), None, "skill's part of damage: measured")
    # eqdb's "{High Freq}" bonuses: some copies roll them - shown as such, not counted
    o.lua("""sbo.items['a heavy battleaxe'].affects = { { "damage", "125", 1, "High Freq" }, { "hp", "50", 2, "Always" } }
      M_ = sbo.combatModel(sbo.FISTS, sbo.items['a heavy battleaxe'])""")
    eq(o.ev("M_.offense.parts.damage[2]"), 121, "the +125 isn't counted")
    eq(o.ev("M_.defense.hp[2]"), 415, "{Always} is")
    gain = o.ev("function() local g = sbo.upgradeDiff(sbo.FISTS, sbo.items['a heavy battleaxe'], {}) local t = {} for _, x in ipairs(g) do t[#t+1] = x.text end return table.concat(t, ',') end")()
    assert "may roll 125 damage (high freq)" in gain and "+125 damage" not in gain and "+50 hp" in gain, gain
    # crit from the page too, even before eq's weapon words were saved
    o.lua("""sbo.items['a heavy battleaxe'].weapon.stats[3] = { "Critical Hit chance", "7%", { { "+7", "two-handed-axe" } } }
      sbo.cfg.char.combat.wpn = nil
      M_ = sbo.combatModel(sbo.FISTS, sbo.items['a heavy battleaxe'])""")
    eq(o.ev("M_.offense.parts.crit[2]"), 7, "22% with fists, 7% with it")
    # one weapon type: sbo upgrades all two-handed axe - only those, its best even when it's worse (▼)
    o.lua("""SEEN = nil; sbo.viewLive = function(f) SEEN = f(100) end
      sbo.eqNames = { "a worn vest" }; sbo.command("upgrades all two-handed axes")""")
    up = "\n".join("".join(str(g[2]) for g in r.values()) for r in o.ev("SEEN").values())
    assert "two-handed axes only" in up and "a heavy battleaxe" in up and "a sharp hook" not in up, up
    assert "Offense ▼" in up and "martial arts active round" in up, up
    o.lua('sbo.command("upgrades all hook")')
    up = "\n".join("".join(str(g[2]) for g in r.values()) for r in o.ev("SEEN").values())
    assert "hooks only" in up and "a sharp hook" in up and "battleaxe" not in up and "dagger" not in up, up
    eq(o.ev("sbo.weaponKind(sbo.items['a heavy battleaxe'])"), "two-handed axe", "the page's word, not 'axe'")
    # wielding a weapon: no fists row
    o.lua('sbo.eqNames = { "a worn vest", "a dull dagger" }')
    up = "\n".join("".join(str(g[2]) for g in r.values()) for r in o.ev("(sbo.upgradeLines(100, true))").values())
    assert "your fists" not in up and "dagger 2%→hook 75%" in up, up


@test
def unknown_item_spell_help_read():
    # an item casting a spell Oven doesn't know: its help page is read quietly once you're idle, and counts after
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(GAME)
    o.lua("""REPLY["help stone skin"] = { "[1600 ] STONE SKIN", "*Earth spell (40% complexity)",
        "*When you stone skin, you will apply +5 ar for 20 minutes]" }
      sbo.lastStatusPrompt = "<270hp 550sp 401st>"; sbo.inGame = function() return true end; sbo.lastUserCmdAt = -1000""")
    o.lua("""sbo.remember(sbo.parseItem({ "Item 'the lieutenant's gauntlets' is type armor, alignment 0, made of leather (in (new) condition),[EQDB]",
        "has keywords 'gauntlets', equipped on the hands.", "Armor resistance is 9.", "Casts the level 80 spell, 'stone skin'. {Med. Freq}" }))""")
    eq(o.ev("sbo.spellQueue[1]"), "stone skin", "queued")
    o.lua("SENT = {}; sbo.spellHelpTick()")
    eq(list(o.ev("SENT").values()), ["help stone skin"], "read quietly")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.spellAffects('stone skin') and sbo.spellAffects('stone skin').ar"), 5, "learned: +5 ar")
    eq(o.ev("sbo.cfg.spellHelpChecked['stone skin']"), True, "and not asked again")
    o.lua("SENT = {}; sbo.spellHelpNeed(sbo.items[\"the lieutenant's gauntlets\"]); sbo.spellHelpTick()")
    eq(len(o.ev("SENT") or {}), 0, "known now: nothing sent")
    # typing, or a fight: waits
    o.lua("sbo.cfg.spellHelpChecked = {}; sbo.cfg.spellAffects = {}; sbo.spellQueue = { 'float' }; SENT = {}; sbo.lastUserCmdAt = os.time()")
    o.lua("local n = sbo.userIdle; sbo.userIdle = function() return false end; sbo.spellHelpTick(); sbo.userIdle = n")
    eq(len(o.ev("SENT") or {}), 0, "you're typing: waits")
    # you read a page yourself (formatting off, too): learned, and not looked up again
    o.lua("sbo.cfg.spellHelpChecked = {}; sbo.spellQueue = { 'float' }; sbo.cfg.enabled = false")
    o.lua("sbo.onSend(nil, 'help float')")
    o.feed("[1518 ] FLOAT", "*Air spell (20% complexity)", "*When you float, you will apply +1 mount-speed for 10 minutes]", "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.spellAffects('float') and sbo.spellAffects('float')['mount-speed']"), 1, "read with formatting off")
    eq(o.ev("sbo.cfg.spellHelpChecked['float']"), True, "marked as read")
    eq(o.ev("#sbo.spellQueue"), 0, "taken off the queue")


@test
def set_bonus_in_upgrades():
    # a set's level range is read; inside it, the bonuses a swap turns off count (+60 hp) or are named
    # (sanctuary); outside it, nothing; range unknown: said so
    o = Oven()
    page = ["Item 'a recruit helm' is type armor, alignment 0, made of steel (in (new) condition),",
            "has keywords 'helm', equipped over the head.", "This level 110 item has no special attributes.", "Armor resistance is 10.",
            "This is part of the 'Recruit's Attire' set.", "Requires level range of 105 to 140 to activate.",
            "- Item 'a recruit helm'", "- Item 'some recruit boots'",
            "Affects ar by 2 (Requires 1 items).", "Affects hp by 60 (Requires 2 items).", "Casts the level 20 spell, 'sanctuary' (Requires 2 items)."]
    o.L.globals().PAGE = o.L.table_from(page)
    o.lua('''
      sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { head = 10 }; sbo.cfg.char = sbo.cfg.char or {}
      HELM = sbo.parseItem(PAGE); sbo.remember(HELM)
      local boots = { name = "some recruit boots", worn = "on the feet", level = 110, affects = {}, ar = 5, raw = {}, set = HELM.set }
      sbo.remember(boots)
      sbo.remember({ name = "a plain cap", worn = "over the head", level = 110, affects = {}, ar = 12, raw = {} })
      sbo.eqNames = { "a recruit helm", "some recruit boots" }''')
    eq(o.ev("HELM.set.minLevel"), 105, "range read"); eq(o.ev("HELM.set.maxLevel"), 140, "to 140")
    o.lua('sbo.cfg.char.total = 130; S, G, L, U = sbo.setDelta(sbo.items["a recruit helm"], sbo.items["a plain cap"])')
    eq(o.ev("#S .. ' ' .. S[1][1] .. ' ' .. S[1][2]"), "1 hp -60", "in range: the numbers lost (one piece left keeps +2 ar)")
    eq(o.ev("L[1]"), "casts 'sanctuary'", "and what has none, named")
    o.lua('V130, M130 = sbo.upgradeValue(sbo.items["a recruit helm"], sbo.items["a plain cap"], select(2, sbo.activeBuild()))')
    o.lua('sbo.cfg.char.total = 145; S, G, L, U = sbo.setDelta(sbo.items["a recruit helm"], sbo.items["a plain cap"])')
    eq(o.ev("#S + #G + #L + #U"), 0, "past the range: nothing")
    o.lua('V145, M145 = sbo.upgradeValue(sbo.items["a recruit helm"], sbo.items["a plain cap"], select(2, sbo.activeBuild()))')
    assert o.ev("V130 < V145"), (o.ev("V130"), o.ev("V145"))
    assert "set-bonus" not in " ".join(o.ev("M145.estNames").values()), "not listed as not calculated"
    # A weaker piece gives no benefit just for belonging to an inactive set.
    o.lua("""sbo.eqNames = { "a plain cap" }
      V, M_ = sbo.upgradeValue(sbo.items["a plain cap"], HELM, (select(2, sbo.activeBuild())))
      sbo.upgradeLines(100, true)
    """)
    assert o.ev("V < 0 and not M_.unscoredGain")
    eq(o.ev("#sbo.lastUpgrades"), 0, "inactive set piece is not suggested over better armor")
    o.lua('sbo.eqNames = { "a recruit helm", "some recruit boots" }')
    # a piece saved before ranges were read: said so
    o.lua('for _, n in ipairs({"a recruit helm", "some recruit boots"}) do local S = sbo.items[n].set; S.minLevel, S.maxLevel, S.rangeRead = nil, nil, nil end')
    o.lua('sbo.setRanges = nil; S, G, L, U = sbo.setDelta(sbo.items["a recruit helm"], sbo.items["a plain cap"])')
    eq(o.ev("U[1]"), "a recruit helm", "range unknown: the item to look at")
    # a page with no range line (read now): every level
    o.lua('sbo.items["a recruit helm"].set.rangeRead = true; sbo.setRanges = nil; S, G, L, U = sbo.setDelta(sbo.items["a recruit helm"], sbo.items["a plain cap"])')
    eq(o.ev("#U .. ' ' .. #S"), "0 1", "no range: always on")
    # looked at again at 145 and the set is gone from the page: off from now on, for every piece of it
    o.lua('sbo.items["some recruit boots"].set.rangeRead = nil; sbo.items["a recruit helm"].set.rangeRead = nil')
    o.lua('local b = sbo.parseItem({ "Item \'some recruit boots\' is type armor, alignment 0, made of steel (in (new) condition),", "has keywords \'boots\', equipped on the feet.", "Armor resistance is 5." }); sbo.remember(b)')
    eq(o.ev("sbo.items['some recruit boots'].set.off"), 145, "the set kept, off from 145")
    o.lua('S, G, L, U = sbo.setDelta(sbo.items["a recruit helm"], sbo.items["a plain cap"])')
    eq(o.ev("#S + #G + #L + #U"), 0, "the helm's set is off too")
    # a piece Oven had no set for (only another piece's page lists it): its page without the set turns it off too
    o2 = Oven()
    o2.L.globals().PAGE = o2.L.table_from(page)
    o2.lua('''sbo.cfg.char = { total = 145 }; local h = sbo.parseItem(PAGE); h.set.minLevel, h.set.maxLevel, h.set.rangeRead = nil, nil, nil; sbo.remember(h)
      sbo.remember(sbo.parseItem({ "Item 'some recruit boots' is type armor, alignment 0, made of steel (in (new) condition),", "has keywords 'boots', equipped on the feet.", "Armor resistance is 5." }))
      sbo.eqNames = { "a recruit helm", "some recruit boots" }
      S, G, L, U = sbo.setDelta(sbo.items["a recruit helm"], { name = "a cap", worn = "over the head", affects = {} })''')
    eq(o2.ev("sbo.items['some recruit boots'].set and sbo.items['some recruit boots'].set.off"), 145, "the boots' page: the set is off")
    eq(o2.ev("#S + #G + #L + #U"), 0, "so the helm's is too")


@test
def item_lookup_shows_saved_stats_from_a_cold_cache():
    o = Oven()
    o.lua(r"""
      sbo.storeItem({name="a silver hook", type="weapon", level="180", worn="wielded as a weapon",
        affects={{"strength", "7"}}, relicAffects={{"agility", "2"}},
        weapon={dmgLevel="High", dmgType="pierce", stats={{"Damage","148",{}}}}})
      sbo.storeItem({name="a bronze hook", type="weapon", level="120", special="poisoned"})
      sbo.loadItems()
      assert(next(sbo.items) == nil)
      function page()
        local text = {}
        for _, row in ipairs(sbo.viewHist[#sbo.viewHist].lines) do
          for _, seg in ipairs(row) do text[#text + 1] = seg[2] end
        end
        return table.concat(text)
      end
      sbo.cfg.window = true
      sbo.command("item silver hook")
      local text = page()
      assert(text:find("Saved stats", 1, true) and text:find("+7 strength", 1, true))
      assert(text:find("Relics", 1, true) and text:find("+2 agility", 1, true))
      assert(text:find("Weapon", 1, true) and text:find("148", 1, true))
      sbo.command("item hook")
      text = page()
      assert(text:find("a silver hook", 1, true) and text:find("a bronze hook", 1, true))
      assert(not text:find("Saved stats", 1, true))
      local found
      for _, link in ipairs(sbo.viewHist[#sbo.viewHist].links) do
        if link[1] == "view saved stats for a bronze hook" then found = link[2]; break end
      end
      assert(found)
      found()
      assert(page():find("Saved stats", 1, true) and page():find("poisoned", 1, true))
    """)


@test
def item_lookup_shares_annwn_sources_and_updates_its_own_page():
    o = Oven()
    o.lua(r"""
      sbo.cfg.window = true
      sbo.cfg.mirror.view = false
      sbo.storeItem({name = "a silver hook", type = "weapon"})
      sbo.storeItem({name = "a bronze hook", type = "weapon"})
      sbo.dbSet("annwn:item:a bronze hook", {at = os.time(), id = 32, sources = {"Sigil · sold by a smith"}})
      DOWNLOADS = {}
      downloadFile = function(path, url) DOWNLOADS[#DOWNLOADS + 1] = {path, url} end
      function page(entry)
        return (table.concat(sbo.segsToDecho(entry.lines), "\n"):gsub("<%d+,%d+,%d+>", ""))
      end
      function reply(html)
        local path = DOWNLOADS[#DOWNLOADS][1]
        local f = assert(io.open(path, "wb")); f:write(html); f:close()
        sbo.onDownload("sysDownloadDone", path)
        local timer = sbo.annwnTimer
        local callback = timers[timer][2]; timers[timer] = nil; callback()
      end
      sbo.command("item hook")
      assert(#DOWNLOADS == 0)
      for _, link in ipairs(sbo.viewHist[sbo.viewPos].links) do
        if link[1] == "view saved stats for a silver hook" then link[2](); break end
      end
      FIRST = sbo.viewHist[sbo.viewPos]
      assert(page(FIRST):find("Annwn lookup pending", 1, true) and #DOWNLOADS == 1)
      sbo.command("item a silver hook")
      SECOND = sbo.viewHist[sbo.viewPos]
      assert(#DOWNLOADS == 1)
      sbo.command("item bronze hook")
      BRONZE = sbo.viewHist[sbo.viewPos]
      assert(page(BRONZE):find("Sigil · sold by a smith", 1, true) and #DOWNLOADS == 1)
      reply([[<h2>Item search results</h2><a href="/item/12">a silver hook</a>]])
      assert(#DOWNLOADS == 2 and DOWNLOADS[2][2] == "https://annwn.info/item/12")
      reply([[<h2>Item: a silver hook</h2>
        This item can be found in Rune.<br />
        This item is dropped in Rune by the mob 'a guard'.<br />]])
      assert(sbo.viewHist[sbo.viewPos] == BRONZE)
      assert(not page(BRONZE):find("drops from a guard", 1, true))
      assert(page(FIRST):find("Rune · drops from a guard", 1, true))
      assert(page(SECOND):find("Rune · drops from a guard", 1, true))
      assert(not page(SECOND):find("Annwn lookup pending", 1, true))
      sbo.mapRun = function(target, planned) assert(planned); DEST = target end
      for _, line in ipairs(SECOND.lines) do
        for _, seg in ipairs(line) do if seg[2] == "a guard" then seg.action() end end
      end
      assert(DEST == "a guard")
      local saved = sbo.dbGet("annwn:item:a silver hook")
      assert(saved.id == "12" and #saved.sources == 2)
      sbo.command("item a silver hook")
      assert(#DOWNLOADS == 2 and page(sbo.viewHist[sbo.viewPos]):find("drops from a guard", 1, true))
    """)


@test
def crossing_back_to_shore_from_the_water():
    # afloat (a crossing stopped at open ocean): the way back to shore is a crossing that starts in the water; one that
    # ends in the water still isn't (2026-12-06: from the sea there was no way but recall)
    o = Oven()
    o.lua("""DRY = { cost = function(c) return c >= 6 or nil end }""")
    eq(o.ev("sbo.wildWaterTiles({0, 1, 2, 3, 4, 5, 6, 7}, DRY)"), 5, "from the water to the shore: 5 water tiles")
    eq(o.ev("sbo.wildWaterTiles({7, 6, 5, 4}, DRY)"), None, "from the shore out to sea: not a crossing")
    eq(o.ev("sbo.wildWaterTiles({6, 5, 4, 7}, DRY)"), 2, "shore to shore, as before")


@test
def crossing_to_hellbent_is_not_capped():
    # 2026-12-07: Hellbent's gate is 47 water tiles out; water is walked and rested in like land
    o = Oven()
    o.lua("""
      DRY = { cost = function(c) return (c == 0 or c >= 49) and 1 or nil end }
      PATH = {}
      for i = 0, 50 do PATH[#PATH + 1] = i end   -- shore, 48 water tiles, shore
    """)
    eq(o.ev("sbo.wildWaterTiles(PATH, DRY)"), 48, "48 water tiles, shore to shore")


@test
def walk_rests_on_the_shore_before_water():
    # 2026-12-07: walking water costs more and resting in it is slower - short of stamina for the water ahead,
    # sbo go rests on the shore first, then steps in
    o = Oven()
    o.lua("""
      -- x 0-1 land, 2-4 water (25 st a step), 5 land
      sbo.worldPos = function() return {map = "Alyria", x = X, y = 0} end
      local function grid(dryOnly) return {img = {}, w = 10, h = 1,
        cost = function(c) if c <= 1 or c == 5 then return 2 end; if not dryOnly then return 25 end end} end
      sbo.gridCosts = function(_, dryOnly) return grid(dryOnly) end
      sbo.stMax = function() return 1400 end
      sbo.mounted = function() return false end
      ST = 50
      sbo.stNow = function() return ST end
      RESTS = {}
      sbo.stRest = function(need, fn, what) RESTS[#RESTS + 1] = {need, what}; ST = need; fn() end
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
      gmcp = {room = {}}
      sbo.trip = {targets = {1}, used = {}}
      X = 0
      sbo.walkDirs({"e", "e", "e", "e", "e"})
      sbo.dirWalk.wildOnly = true
    """)
    eq(o.ev("#RESTS"), 0, "not at the shore yet: no rest")
    eq(o.ev("#SENT"), 1)
    o.lua("X = 1; sbo.dirWalkStep()")
    eq((o.ev("#RESTS"), o.ev("RESTS[1][1]"), o.ev("RESTS[1][2]")), (1, 107, "on the shore before the water"),
       "75 st of water ahead (x 1.15 + 20): rest to 107 on land")
    eq(o.ev("#SENT"), 2, "then steps into the water")
    o.lua("X = 2; sbo.dirWalkStep()")
    eq(o.ev("#RESTS"), 1, "in the water: no rest")
    o.lua("ST = 1000; X = 0; sbo.walkDirs({'e', 'e'}); sbo.dirWalk.wildOnly = true; X = 1; sbo.dirWalkStep()")
    eq(o.ev("#RESTS"), 1, "enough stamina: no rest")


@test
def walk_rests_when_stamina_is_short_of_the_next_step():
    # stamina (GMCP) below what the next step costs: rest where you are, then go on - in the water only to what
    # reaches land (resting there is slower); never a step sent that can't be taken
    o = Oven()
    o.lua("""
      -- x 0-1 land, 2-4 water (25 st a step), 5-7 land (2)
      sbo.worldPos = function() return {map = "Alyria", x = X, y = 0} end
      local function grid(dryOnly) return {img = {}, w = 10, h = 1,
        cost = function(c) if c <= 1 or c >= 5 then return 2 end; if not dryOnly then return 25 end end} end
      sbo.gridCosts = function(_, dryOnly) return grid(dryOnly) end
      sbo.stMax = function() return 1400 end
      sbo.mounted = function() return false end
      sbo.stNow = function() return ST end
      RESTS = {}
      sbo.stRest = function(need, fn, what) RESTS[#RESTS + 1] = {need, what}; ST = need; fn() end
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
      gmcp = {room = {}}
      sbo.trip = {targets = {1}, used = {}}
      ST, X = 30, 3
      sbo.walkDirs({"e", "e", "e", "e"})   -- water 4, land 5, 6, 7
      sbo.dirWalk.wildOnly = true
    """)
    eq((o.ev("#RESTS"), o.ev("#SENT")), (0, 1), "30 st covers a 25 st step")
    o.lua("ST, X = 1, 4; sbo.dirWalkStep()")
    eq((o.ev("#RESTS"), o.ev("RESTS[1][1]"), o.ev("RESTS[1][2]")),
       (1, 23, "in the water: not enough stamina for the next step"), "only to reach land: 2 st x 1.15 + 20")
    eq(o.ev("#SENT"), 2, "then the step")
    o.lua("ST, X = 1, 5; sbo.dirWalkStep()")
    eq((o.ev("#RESTS"), o.ev("RESTS[2][1]"), o.ev("RESTS[2][2]")),
       (2, 25, "not enough stamina for the next step"), "on land: the rest of the walk (4 st)")
    o.lua("ST, X = 1, 6; sbo.mounted = function() return true end; sbo.dirWalkStep()")
    eq(o.ev("#RESTS"), 2, "mounted: the mount walks")


@test
def every_go_has_a_mark():
    # a mark beside every go: by room, by a list of rooms (the cheapest, as go picks), by name, on a mark's card; a name
    # Oven can't place says so
    o = Oven()
    o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      roomExists = function() return true end; getRoomName = function(id) return 'room ' .. id end
      sbo.mapRoom = 1; sbo.liveMapRoom = function() return 1 end
      sbo.runRouteJob = function(f, ...) return f(...) end; sbo.nearbyMappedWalk = function() end
      sbo.planRoute = function() return {} end
      sbo.callTripPlanner = function(here, targets) PLANNED = targets; return true, { legs = { { to = targets[#targets] } } } end
      MARKED, WALKS, RAN = {}, {}, {}
      sbo.mapShow = function(id) MARKED[#MARKED+1] = id end
      sbo.mapWalkTo = function(id) WALKS[#WALKS+1] = id end; sbo.goTo = sbo.mapWalkTo
      sbo.mapRun = function(q) RAN[#RAN+1] = q end
      sbo.dbx("INSERT INTO marks (name, room, t) VALUES ('kezathin', 500, 1)")""")
    o.lua("sbo.mapMarkRoute({ 500, 600 })")
    eq((list(o.ev("PLANNED").values()), list(o.ev("MARKED").values())), ([500, 600], [600]), "a list: planned together, the chosen one marked")
    o.lua("MARKED = {}; sbo.mapMarkPlace('kezathin')")
    eq(list(o.ev("MARKED").values()), [500], "a name: its room marked")
    o.lua("MARKED = {}; SAYS = {}; sbo.mapMarkPlace('nowhere at all')")
    assert len(o.ev("MARKED")) == 0 and "can't mark 'nowhere at all'" in o.ev("SAYS[1]"), o.ev("SAYS[1]")
    # a mark's card on the quest panel: its "go ▸" line has the mark label too, which marks instead of going
    acts = o.ev("(function() local _, _, a = sbo.markCardHtml('mark:k', { name = 'K', located = { { area = 'kezathin' } } }) for _, x in pairs(a) do if x.go then return x.canMark end end end)()")
    assert acts, "the mark card's go line can mark"
    o.lua("MARKED = {}; sbo.questAct({ mark = 'k', go = 'kezathin', markOnly = true }); sbo.questAct({ mark = 'k', go = 'kezathin' })")
    eq((list(o.ev("MARKED").values()), list(o.ev("RAN").values())), ([500], ["kezathin"]), "mark marks, go goes")


@test
def item_rows_go_to_their_room():
    # sbo item: a row with a room (sold at, picked up) is itself a link there - in the Inspector and on the main screen
    o = Oven()
    o.lua("""roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Rune" end
      getPath = function() return false end
      WALKS = {}; sbo.mapWalkTo = function(id) WALKS[#WALKS+1] = id end
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (300, 'Randol''s Fine Wines', 1)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last, currency) VALUES (300, 1, 'A bottle of white wine', 1, '5', 500, 1, 'gold')")
      sbo.dbx("INSERT INTO loot (t, who, item, src, n, room) VALUES (1, 'you', 'a white wine cork', 'a crate', 1, 400)")
      sbo.cfg.window = true; ECHOLINKS = {}
      sbo.command("item white")""")
    rows = o.ev("(function() local n = 0 for _, l in ipairs(sbo.viewHist[#sbo.viewHist].lines) do if l.link then n = n + 1 end end return n end)()")
    assert rows >= 2, rows
    # the Inspector: a see-through label over each linked row; a click walks there
    o.lua("for k = 1, %d do WIDGETS[sbo.viewPg.prefix .. sbo.viewPg.flip .. 'Row' .. k].click({ button = 'LeftButton' }) end" % rows)
    eq(sorted(set(o.ev("WALKS").values())), [300, 400], "each row goes to its room")
    # only the "go ▸" is underlined (as on the quest panel), not the whole row
    html = o.ev("WIDGETS[sbo.viewPg.prefix .. sbo.viewPg.flip .. 'Label'].html")
    eq(html.count("<u>"), rows and html.count("<u>go ▸</u>"), "only go ▸ underlined")
    assert html.count("<u>go ▸</u>") >= 2, html
    # the main screen (mirror): its "go ▸" is the link, and a mark beside it; nothing else on the row
    texts = [x[1] for x in o.ev("ECHOLINKS").values()]
    assert texts and all(t in ("go ▸", "  mark") for t in texts) and texts.count("go ▸") == texts.count("  mark"), texts
    o.lua("WALKS = {}; for _, l in ipairs(ECHOLINKS) do if l[1] == 'go ▸' and type(l[2]) == 'function' then l[2]() end end")
    assert 300 in o.ev("WALKS").values(), list(o.ev("WALKS").values())
    # its marks: the route previewed, nothing walked
    o.lua("""WALKS, MARKED = {}, {}; sbo.mapShow = function(id) MARKED[#MARKED+1] = id end
      for _, l in ipairs(ECHOLINKS) do if l[1] == '  mark' and type(l[2]) == 'function' then l[2]() end end""")
    eq((sorted(set(o.ev("MARKED").values())), len(o.ev("WALKS"))), ([300, 400], 0), "each row's mark, without walking")
    o.lua("""
      WALKS, MARKED = {}, {}
      sbo.mapShow = function(id) MARKED[#MARKED+1] = id end
      for _, link in ipairs(sbo.viewHist[#sbo.viewHist].links) do
        if link[1]:match("^mark ") then link[2]() end
      end
    """)
    eq((list(o.ev("MARKED").values()), len(o.ev("WALKS"))), ([300, 400], 0), "mark the item locations without walking")


@test
def strength_damage_learned():
    # strength's part of damage, learned from eq reads at two strengths (same weapon and skill)
    o = Oven()
    o.lua("""sbo.cfg.skills = { ["hand to hand"] = { lrnd = 100 } }
      sbo.noteCombat({ "With hand to hand, you will deal Low water damage with Max accuracy, at Min range.",
        "131 Damage: (+102 from weapon) (+29 from skill & strength)", "94 Accuracy: (+4 from strength)" })""")
    eq(o.ev("sbo.cfg.strDmg.k"), None, "one strength: not yet")
    o.lua("""sbo.noteCombat({ "With hand to hand, you will deal Low water damage with Max accuracy, at Min range.",
        "133 Damage: (+102 from weapon) (+31 from skill & strength)", "95 Accuracy: (+5 from strength)" })""")
    eq(round(o.ev("sbo.cfg.strDmg.k"), 4), round(2 / 102, 4), "one more strength: 2 more on 102")
    # in a swap: +1 strength = +2 damage
    o.lua("""sbo.cfg.char.stats = { strength = { cur = 25, max = 22 } }
      sbo.cfg.maxes = { hp = 365, sp = 875 }
      M1 = sbo.combatModel(nil, { affects = { { 'strength', '1' } } })""")
    eq(round(o.ev("M1.offense.parts.damage[2]") - o.ev("M1.offense.parts.damage[1]"), 1), 2.0, "+1 strength: +2 damage")


@test
def spell_strength_from_aff():
    # what aff shows a spell giving you (haste at level 122: +12) is used over the help page's +10
    o = Oven()
    eq(o.ev("sbo.spellAffects('haste')['attack-speed']"), 10, "before: the help page's")
    o.lua("""sbo.noteAff({ "You are affected by the following:",
      "Spell:      haste                       - Level 122, modifies attack-speed         by    12.",
      "Spell:      shield                      - Level  54, modifies ar                   by     3." })""")
    eq(o.ev("sbo.spellAffects('haste')['attack-speed']"), 12, "aff's: +12")
    eq(o.ev("sbo.spellAffects('shield').ar"), 3, "and others too")


@test
def spell_you_already_have_adds_nothing():
    # an item casting haste when another worn item already hastes you: no extra attacks (spells don't stack)
    o = Oven()
    o.lua('''
      sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }
      local function caster(n) return { name = n, worn = "around the neck", level = 1, affects = {}, raw = {},
        extra = { { "Casts", { { "oven_slot", "'haste'" }, { "oven_dim", "  level " }, { "oven_num", "40" } } } } } end
      sbo.remember(caster("a holy symbol"))
      sbo.remember({ name = "a pendant", worn = "around the neck", level = 1, affects = {}, raw = {} })
      sbo.remember(caster("a tornado amulet"))
      sbo.affNow = function() return nil end
      sbo.eqNames = { "a holy symbol", "a pendant" }
      M1 = sbo.combatModel(sbo.items["a pendant"], sbo.items["a tornado amulet"])
      sbo.eqNames = { "a pendant" }
      M2 = sbo.combatModel(sbo.items["a pendant"], sbo.items["a tornado amulet"])''')
    eq(o.ev("M1.offense.parts.attacks[1] == M1.offense.parts.attacks[2]"), True, "already hasted: no change")
    eq(o.ev("M2.offense.parts.attacks[2] > M2.offense.parts.attacks[1]"), True, "not hasted: more attacks")


@test
def kills_sorted():
    # sbo log kills recent: latest first; exp: most exp first; plain: most kills first
    o = Oven()
    o.lua("""sbo.dbx("INSERT INTO kills (t, key, name, n, exp) VALUES (100, 'a rat', 'a rat', 5, 10)")
      sbo.dbx("INSERT INTO kills (t, key, name, n, exp) VALUES (300, 'a bat', 'a bat', 1, 50)")
      sbo.dbx("INSERT INTO kills (t, key, name, n, exp) VALUES (200, 'a cat', 'a cat', 2, 90)")
      function ORDER(by) local t = {} for _, r in ipairs(sbo.killLines(100, true, by)) do local x = "" for _, sg in ipairs(r) do x = x .. sg[2] end
        local n = x:match("^  (a %a+)") if n then t[#t+1] = n end end return table.concat(t, ",") end""")
    eq(o.ev("ORDER(nil)"), "a rat,a cat,a bat", "by count")
    eq(o.ev("ORDER('recent')"), "a bat,a cat,a rat", "latest first")
    eq(o.ev("ORDER('exp')"), "a cat,a bat,a rat", "most exp first")


@test
def marks_list_is_read_and_checks_mark_requirements():
    o = Oven()
    o.lua("""sbo.characterName = "Softbuns"
      sbo.cfg.char = { class = "rogue", path = { "monk", "rogue" } }
      local function it(t) return { name = "x", extra = { { "Requires", { { "oven_item", t } } } } } end
      function U(t) local ok, why, unknown = sbo.itemUsable(it(t)) return tostring(ok) .. "|" .. tostring(why) .. "|" .. #(unknown or {}) end""")
    eq(o.ev("U('Mark of Barrier equal to True')"), "true|nil|1", "marks not read yet: check requirements")
    G, Y = [0, 255, 0], [255, 255, 0]
    # page 1 (green: yours), then the last page with the count (the game pages 80 rows at a time)
    page1 = ["[Mark Tutorial Name        ] - Level Range             Pracs  Hint",
             "[Barrier                         ] - Levels   1 - 241               Find a place in Lowangen.",
             "[Astronomy                       ] - Levels 200 - 241               Help a visitor to Lowangen.",
             "[C]ontinue [R]edraw [B]ack [E]xit: "]
    o.block(page1, cmds=["marks list"], fg={1: o.L.table_from(Y), 2: o.L.table_from(G), 3: o.L.table_from(Y)})
    o.block(page1, cmds=["b"], fg={1: o.L.table_from(Y), 2: o.L.table_from(G), 3: o.L.table_from(Y)})
    page2 = ["[Light                           ] - Levels   1 - 241               Shine.",
             "[Valor                           ] - Levels   1 - 241               Be brave.",
             "You have 2 of the 4 listed Marks.", "<1hp>"]
    o.block(page2, cmds=["c"], fg={1: "0,255,0", 2: "255,255,0"})   # (live: colours as text)
    eq(o.ev("sbo.marksHave().n"), 2, "two green rows, a page seen twice counted once")
    eq(o.ev("U('Mark of Barrier equal to True')"), "true|nil|0", "have it")
    eq(o.ev("U('Mark of Astronomy equal to True')"), "false|needs Mark of Astronomy|0", "don't")
    eq(o.ev("U('Mark of Light equal to False')"), "false|not with Mark of Light|0", "must not have it")
    eq(o.ev("U('Mark of Light something other than True')"), "false|not with Mark of Light|0")
    eq(o.ev("U('Mark of Astronomy equal to False')"), "true|nil|0")
    eq(o.ev("U('mark of astronomy or mark of barrier equal to 1')"), "true|nil|0", "either one")
    eq(o.ev("U('Paladin or Mark of Valor equal to 1')"), "false|needs paladin or Mark of Valor|0", "a class or a mark")
    eq(o.ev("U('Rogue or Mark of Valor equal to 1')"), "true|nil|0")
    eq(o.ev("U('Mark of Spaghetti equal to True')"), "true|nil|1", "a mark the list didn't show: check requirements")
    # a filtered list (its count doesn't add up) isn't kept
    o.block(["[Yeoman-1                        ] - Levels   1 - 241               Gain marks.",
             "You have 0 of the 30 listed Marks.", "<1hp>"], cmds=["marks list yeoman"], fg={1: o.L.table_from(Y)})
    eq(o.ev("sbo.marksHave().n"), 2, "kept the full list")
    # score mark: every mark you have, one page - complete, so a mark not on it is one you don't have
    o.lua("sent = {}; sbo.sendOwn = function(c) sent[#sent+1] = c end; sbo.userIdle = function() return true end; sbo.mayAutoSend = function() return true end")
    o.lua("sbo.marksScore(3)")
    for id in list(o.ev("timers").keys()): o.lua("local t = timers[%d]; if t then timers[%d] = nil; t[2]() end" % (id, id))
    eq(list(o.ev("sent").values()), ["score mark"], "score's count isn't what's kept: score mark read quietly")
    o.block(["You have obtained the following Marks:",
             "[Barrier                         ] [Light                           ] [Spaghetti                       ]",
             "You have 3 of the 912 listed Marks.", "", "<1hp>"], cmds=["score mark"])
    eq(o.ev("sbo.marksHave().n"), 3)
    eq(o.ev("U('Mark of Spaghetti equal to True')"), "true|nil|0", "now known")
    eq(o.ev("U('Mark of Dragon equal to True')"), "false|needs Mark of Dragon|0", "not on score mark: you don't have it")
    o.lua("sent = {}; sbo.marksScore(3)")
    eq(o.ev("#sent"), 0, "same count: nothing to read")
    o.block(page2, cmds=["c"], fg={1: "0,255,0", 2: "255,255,0"})
    eq(o.ev("sbo.marksHave().n"), 3, "marks list doesn't replace score mark's")


@test
def marks_to_work_on_next_by_area():
    # the record's mark list and mark info: the marks you can still get, grouped by where mark info says they are
    o = Oven()
    o.lua("""sbo.characterName = "Softbuns"
      sbo.cfg.char = { race = "sahuagin", class = "archon", total = 241 }""")
    G, Y = [0, 255, 0], [255, 255, 0]
    page = ["[Mark Tutorial Name        ] - Level Range             Pracs  Hint",
            "[Abstraction                     ] - Levels 110 - 250       200-200 For seeking out an academic advisor with which to continue studying, the Powers have granted thee a Mark.",
            "[Air                             ] - Levels 180 - 241        35-50  Return a pair of wings to its rightful owner.",
            "Gift a pair of couatl wings to a nefarious sibling.",
            "[Alchemy                         ] - Levels   1 - 241        75-99  For finding a local supplier of herbs, the Powers granted thee a Mark. ",
            "[Orienteering                    ] - Levels   1 - 19                Find your way.",
            "[Vision                          ] - Levels   1 - 241               Help a faerie treasure hunter find a massive amount of his prized crystals. ",
            "[Vitality                        ] - Levels  90 - 241               Eliminate a frequent committer of medical malpractice.",
            "[Yeoman-3                        ] - Levels  61 - 250        75-75  For exploring the experience of a yeoman, the Powers have granted thee a Mark.",
            "You have 1 of the 7 listed Marks.", "<1hp>"]
    fg = {i + 1: o.L.table_from(Y) for i in range(len(page))}
    fg[2] = o.L.table_from(G)
    o.block(page, cmds=["mark list"], fg=fg)
    eq(o.ev("sbo.dbRow(\"SELECT hint FROM game_marks WHERE key = 'air'\").hint"),
       "Return a pair of wings to its rightful owner. Gift a pair of couatl wings to a nefarious sibling.", "a hint over two lines")
    eq(o.ev("sbo.dbRow(\"SELECT pracs FROM game_marks WHERE key = 'abstraction'\").pracs"), "200-200", "practices")
    o.lua("""SHOWN = {}
      sbo.viewOut = function(out) SHOWN = {} for _, row in ipairs(out) do local t = {} for _, seg in ipairs(row) do t[#t+1] = tostring(seg[2]) end SHOWN[#SHOWN+1] = table.concat(t) end end""")
    def show(args=""):
        o.lua("sbo.marksShow(%r)" % args)
        return list(o.ev("SHOWN").values())
    shown = "\n".join(show())
    assert "5 marks you can still get (you have 1 of 7)" in shown, shown
    assert "area not known yet   5 marks" in shown, "no mark info yet"
    # sbo marks learn: mark info for each, one after the other, each on the last one's answer
    INFO = {
      "Air": ["[Air                       ] - Levels 180 - 241", "Return a pair of wings to its rightful owner.",
              "  Grants 35-50 practices.", "  * Located in 'Towne of Rune', Alyria"],
      "Alchemy": ["[Alchemy                   ] - Levels   1 - 241", "  * Located in 'Vospire', Alyria",
                  "  * You must currently be a mage to obtain this mark."],
      "Vision": ["[Vision                    ] - Levels   1 - 241", "Help a faerie treasure hunter find a massive amount of his prized crystals. ",
                 "  * Located in 'Towne of Rune', Alyria"],
      "Vitality": ["[Vitality                  ] - Levels  90 - 241", "  Grants 75-90 practices. Grants 30 Archon Points. Grants 250,000 experience. ",
                   "  * Located in 'Maldra Keep', Alyria"],
      "Yeoman-3": ["[Yeoman-3                  ] - Levels  61 - 250", "  * Located in 'Lowangen', Alyria", "", "  Restrictions:", "  Must not be Sahuagin."],
    }
    for k, v in INFO.items(): o.L.globals()["INFO_" + k.replace("-", "_")] = o.L.table_from(v)
    o.lua("""ASKED = {}; sbo.mayAutoSend = function() return true end; sbo.fighting = function() return false end
      sbo.quietly = function(cmd, kind, fn) ASKED[#ASKED+1] = cmd; PENDING = { cmd = cmd, fn = fn } end""")
    o.lua("sbo.marksShow('learn')")
    asked = []
    while o.ev("PENDING") is not None:
        cmd = o.ev("PENDING.cmd"); asked.append(cmd)
        name = cmd.replace("mark info ", "").replace("-", "_")
        o.lua("local p = PENDING; PENDING = nil; local t = {} for _, l in ipairs(INFO_%s) do t[#t+1] = l end p.fn(t)" % name)
    eq(asked, ["mark info Air", "mark info Alchemy", "mark info Vision", "mark info Vitality", "mark info Yeoman-3"],
       "each on the last one's answer, not the one you have or the one below your level")
    eq(o.ev("sbo.marksLearning"), None, "done")
    shown = show()
    text = "\n".join(shown)
    assert "Alchemy" not in text and "Yeoman-3" not in text, "a mage's, and one sahuagins can't have, left out\n" + text
    rune = next(i for i, l in enumerate(shown) if l.startswith("▸ Towne of Rune"))
    keep = next(i for i, l in enumerate(shown) if l.startswith("▸ Maldra Keep"))
    assert rune < keep and "2 marks" in shown[rune], "the area with the most first\n" + text
    assert "area not known yet" not in text, text
    shown = show("towne of rune")
    rows = [l for l in shown if l.startswith("  Air") or l.startswith("  Vision")]
    assert rows[0].startswith("  Air") and "pin ▸" in rows[0], "an area's marks, most practices first\n" + "\n".join(shown)
    shown = show("malpractice")
    assert any(l.startswith("  Vitality") for l in shown), "a word in the hint\n" + "\n".join(shown)
    # interrupted: sbo stop ends it, and the next learn reads only what's left
    o.lua("sbo.dbx(\"UPDATE game_marks SET info_at = NULL WHERE key = 'vision'\"); sbo.marksShow('learn')")
    eq(o.ev("PENDING.cmd"), "mark info Vision", "only what's left")
    o.lua("PENDING = nil; sbo.stopAll()")
    # a place the game gives no plane for ("* Located in 'Discord'" - not the Mark of Discord): its name without the
    # quotes; a row kept by 1.99.405 with the quotes still in reads the same
    Mk = o.lua("return sbo.markParse({\"[Documentation             ] - Levels   1 - 250\", \"  * Located in 'Discord'\"})")
    eq((Mk.located[1].area, Mk.located[1].plane), ("Discord", None), "the name, no plane")
    o.lua("sbo.dbx(\"UPDATE game_marks SET areas = '''Discord''' || char(9), info_at = 1 WHERE key = 'vision'\")")
    shown = show()
    line = next((l for l in shown if "Discord" in l), "")
    assert line.startswith("▸ Discord ") and "1 mark: Vision" in line and "'" not in line and "go ▸" in line, "\n".join(shown)
    assert any(l.startswith("▸ Towne of Rune") and "go ▸" in l for l in shown), "\n".join(shown)
    eq(o.ev("sbo.marksLearning"), None, "sbo stop ends it")


@test
def marks_you_cant_get_are_left_out_and_ones_that_need_something_first_greyed():
    # the real limits mark info gives: your race or a mark you have rules one out for good (left out); alignment, a
    # stat, a mark to get first, a past class, archon level are things you could change (greyed, with what)
    o = Oven()
    o.lua("""sbo.characterName = "Softbuns"
      sbo.cfg.char = { race = "sahuagin", class = "archon", level = 84, total = 241, planAlignment = "211 (+kind)",
        path = { "monk", "barbarian", "rogue", "knave" }, stats = { courage = { cur = 21, max = 18 }, wisdom = { cur = 21, max = 18 } } }
      sbo.cfg.raceStats = { drow = {}, sidhe = {}, sahuagin = {} }
      sbo.cfg.npcRaces = { Flam = "dracon" }
      sbo.cfg.marksHave = { Softbuns = { names = { courage = true, cruelty = true, fear = true }, n = 3, complete = true } }""")
    def needs(limits):
        never, need = o.lua("local a, b = sbo.markNeeds(%r) return a, b" % limits)
        return ("never" if never else None), need
    cases = {
      "Must be a Sidhe.": ("never", None),
      "Must be Drow.": ("never", None),
      "Must be Dracon.": ("never", None),                              # a race learnt from an NPC you looked at
      "Must be fey or sidhe.": ("never", None),
      "Cannot be Fey.  Cannot be Sidhe": (None, None),
      "Must not be Sahuagin.": ("never", None),
      "Your race must be something other than gnome to obtain this mark. (Enforced)": (None, None),
      "Must not have the Mark of Cruelty.": ("never", None),           # a mark you have: never lost
      "Must not have Mark of Barrier.": (None, None),
      "Your Mark of Fear must be equal to False to obtain this mark. (Enforced)": ("never", None),
      "Must have Mark of Fear.": (None, None),
      "Must have Mark of Kindness.": (None, "the Mark of Kindness first"),
      "Alignment must be equal to -1000.  Must have Mark of Chaos.": (None, "alignment = -1000 · the Mark of Chaos first"),
      "Your alignment must be greater than or equal to 350 to obtain this mark. (Enforced)": (None, "alignment ≥ 350"),
      "Must be positively aligned.": (None, None),
      "Must be evil.": (None, "evil alignment"),
      "Must be of negative alignment.": (None, "evil alignment"),
      "Cannot be evilly aligned.": (None, None),
      "Your courage must be less than or equal to 18 to obtain this mark. (Enforced)": (None, "courage ≤ 18"),
      "Wisdom must be greater than 18.": (None, None),
      "Must be, or once have been, a barbarian.": (None, None),
      "Must be, or have been, a Valkyrie.": (None, "a valkyrie in your past"),
      "Your class must be equal to knave to obtain this mark.": (None, None),   # a class you've been
      "Your archon level must be greater than or equal to 90.": (None, "archon level 90"),
      "Your archon level must be level 70 or greater.": (None, None),
      "Must currently be a mage, hero or archon.": (None, None),
      # what Oven can't tell stays as it is
      "Must be neutrally aligned.": (None, None), "Must be daytime.": (None, None),
      "Your religion must be equal to Death, the Releaser of Life and Ender of All Things to obtain this mark.": (None, None),
      "Both Moons must be Full. Must have the Mark of Passion.": (None, "the Mark of Passion first"),
    }
    for limits, want in cases.items(): eq(needs(limits), want, limits)
    # in sbo marks: the one you can't get isn't there, the one that needs something is grey, after the rest, not counted
    o.lua("""SHOWN = {} COLOURS = {}
      sbo.viewOut = function(out) SHOWN = {} for _, row in ipairs(out) do local t = {} for _, seg in ipairs(row) do t[#t+1] = tostring(seg[2]) end SHOWN[#SHOWN+1] = table.concat(t); COLOURS[#SHOWN] = row[1] and row[1][1] end end
      sbo.dbOpen()
      for _, m in ipairs({ { "vicarship", "Vicarship", "Your alignment must be greater than or equal to 350 to obtain this mark. (Enforced)", "90-90" },
          { "anguish", "Anguish", "Must be a Sidhe.", "80-80" }, { "vision", "Vision", "", "10-10" } }) do
        sbo.dbx("INSERT INTO game_marks (key, name, lo, hi, pracs, hint, areas, limits, list_at) VALUES (%s, %s, 1, 241, %s, 'a hint', %s, %s, 1)",
          m[1], m[2], m[4], "Towne of Rune" .. string.char(9) .. "Alyria", m[3])
      end
      sbo.marksShow("")""")
    shown = list(o.ev("SHOWN").values())
    text = "\n".join(shown)
    assert "1 marks you can still get (you have 3 of 3) · 1 more need something first (grey)" in text, text
    rune = next(l for l in shown if l.startswith("▸ Towne of Rune"))
    assert "1 mark: Vision · 10 practices · 1 need something first" in rune, rune
    o.lua("sbo.marksShow('towne of rune')")
    shown = list(o.ev("SHOWN").values())
    rows = [i for i, l in enumerate(shown, 1) if l.startswith("  Vision") or l.startswith("  Vicarship") or l.startswith("  Anguish")]
    eq([shown[i - 1].split()[0] for i in rows], ["Vision", "Vicarship"], "the one you can't get left out; the greyed last")
    assert "needs alignment ≥ 350" in shown[rows[1] - 1], shown[rows[1] - 1]
    assert o.ev("COLOURS[%d]" % rows[1]) != o.ev("COLOURS[%d]" % rows[0]), "greyed: not the colour of the one you can get"


@test
def items_you_cant_use():
    # the page's requirements: another race or class, a set place, too little of an attribute - not for you
    o = Oven()
    o.lua("""sbo.cfg.char = { race = "sahuagin", class = "rogue", path = { "monk", "barbarian", "rogue" },
        stats = { strength = { cur = 22 } } }
      local function it(...) local ex = {} for _, t in ipairs({...}) do ex[#ex+1] = { "Requires", { { "oven_item", t } } } end return { name = "x", extra = ex } end
      function U(...) local ok, why = sbo.itemUsable(it(...)) return tostring(ok) .. "|" .. tostring(why) end""")
    eq(o.ev("U('class equal to barbarian', 'race equal to ogre')"), "false|ogre only", "splints: ogre only")
    eq(o.ev("U('class equal to barbarian')"), "true|nil", "a class you have")
    eq(o.ev("U('class equal to ranger')"), "false|ranger only", "one you don't")
    eq(o.ev("U('race something other than dwarf')"), "true|nil", "not a dwarf")
    eq(o.ev("U('race something other than sahuagin')"), "false|race something other than sahuagin", "not for you")
    eq(o.ev("U('current location equal to old dragon clan hall  (enforced)')"), "false|only in old dragon clan hall  (enforced)", "a set place")
    eq(o.ev("U('strength greater than or equal to 25')"), "false|strength greater than or equal to 25", "too weak")
    o.lua("sbo.cfg.char.total = 151")
    eq(o.ev("U('level less than or equal to 210')"), "true|nil", "under a most")
    eq(o.ev("U('level less than or equal to 130')"), "false|level less than or equal to 130", "past a most")
    eq(o.ev("U('level greater than or equal to 175')"), "false|level greater than or equal to 175", "explicit minimum is enforced")
    o.lua("WRAPS = { name = 'wraps', extra = { { 'Requires', { { 'white', 'Mark of Ferocity equal to True' } } }, { 'Max level', { { 'cyan', '60' }, { 'dim_grey', '  (Enforced)' } } } } }")
    eq(o.ev("select(2, sbo.itemUsable(WRAPS))"), "max level 60", "Max level 60: not at 151")
    req = "U('archon-level greater than or equal to 61')"
    eq(o.ev(req), "false|archon-level greater than or equal to 61", "non-Archon has rank zero")
    o.lua('sbo.updateMaxes({"Class Level: 60    Total Level: 241", "Class: archon    Alignment: 996"})')
    eq(o.ev(req), "false|archon-level greater than or equal to 61", "below the required rank")
    o.lua('sbo.updateMaxes({"Class Level: 61    Total Level: 241", "Class: archon    Alignment: 996"})')
    eq(o.ev(req), "true|nil", "exactly the required rank")


@test
def upgrades_from_what_you_carry():
    o = Oven()
    o.lua('''
      -- (accuracy: something the model calculates - help 1747)
      sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { torso = 10 }
      local function it(n, ar, str) return { name = n, worn = "on body", level = 1, affects = { { "accuracy", tostring(str) } }, ar = ar, raw = {} } end
      sbo.remember(it("a worn vest", 1, 1))
      sbo.remember(it("a shop breastplate", 1, 9))     -- looked at in a shop
      sbo.remember(it("a bagged hauberk", 1, 5))       -- in your backpack
      sbo.remember(it("a dropped tunic", 1, 7))        -- in a bag you no longer have
      sbo.eqNames = { "a worn vest" }
      function UP(all) local t = {} for _, r in ipairs(sbo.upgradeLines(100, all)) do local x = {} for _, seg in ipairs(r) do x[#x+1] = seg[2] end t[#t+1] = table.concat(x) end return table.concat(t, "\\n") end''')
    eq("type i" in o.ev("UP(false)"), True, "before any inventory: asks for one")
    def contents(cmd, lines):
        o.lua(f'sbo.onSend(nil, "{cmd}")')
        o.lua("sbo.cap.plain = {" + ",".join(repr(l).replace("\\'", "'") for l in lines) + "}; sbo.cap.decho = sbo.cap.plain; sbo.finish('prompt'); runTimers()")
    contents("i", [" You are carrying:", "     a leather backpack (new)", "A total of 1 items weighing 1 stones, 0 pebbles (0pb gold weight)"])
    contents("l in backpack", ["A leather backpack contains:", "     a bagged hauberk (new)", "A total of 1 (30 max) items weighing 0 st, 5 pbs (5 sts, 0 pbs max)."])
    contents("l in pouch", ["A small pouch contains:", "     a dropped tunic (new)", "A total of 1 (30 max) items weighing 0 st, 5 pbs (5 sts, 0 pbs max)."])
    mine = o.ev("UP(false)")
    assert "a bagged hauberk" in mine and "in a leather backpack" in mine, mine
    assert "a shop breastplate" not in mine and "a dropped tunic" not in mine, f"only what you carry: {mine}"
    every = o.ev("UP(true)")
    assert "a shop breastplate" in every, f"sbo upgrades all: the best of everything seen: {every}"
    # the command: in the Inspector and (sbo mirror inspector on, the default) on the main screen
    o.lua('''sbo.cfg.window = true; MAIN = {}
      echo = function(w, t) if t == nil then t = w; w = "main" end if w == "main" then MAIN[#MAIN+1] = t end end
      sbo.command("upgrades")''')
    assert "a bagged hauberk" in "".join(o.ev("MAIN").values()), "sbo upgrades on the main screen"
    assert "a bagged hauberk" in o.ev("WIDGETS[sbo.viewPg.prefix .. sbo.viewPg.flip .. 'Label'].html"), "...and in the Inspector"
    o.lua('sbo.command("mirror inspector off"); MAIN = {}; sbo.command("upgrades")')
    assert "a bagged hauberk" not in "".join(o.ev("MAIN").values()), "mirror inspector off: only in the Inspector"
    assert "+4 accuracy" in mine and "hit 55→57.7%" in mine, f"why: the stats, and what they change: {mine}"
    eq(o.ev("#sbo.viewHist[#sbo.viewHist].links") >= 1, True, "a link per upgrade")
    o.lua('sbo.command("upgrades compare 1")')
    page = o.ev("WIDGETS[sbo.viewPg.prefix .. sbo.viewPg.flip .. 'Label'].html")
    assert "wearing B instead of A" in page and "a bagged hauberk" in page, "sbo upgrades compare 1: the full comparison"
    o.lua('sbo.viewHist[#sbo.viewHist - 1].links[1][2]()')   # the link on the list does the same
    assert "wearing B instead of A" in o.ev("WIDGETS[sbo.viewPg.prefix .. sbo.viewPg.flip .. 'Label'].html")


@test
def compare_score_breakdown():
    # no gear score: what the swap changes, by category, in the game's numbers
    o = Oven()
    o.lua('''
      sbo.noteCombat({ "57 Damage: (+46 from weapon)", "55 Accuracy: (+16 from weapon)", "31% Critical Hit chance:" })
      sbo.cfg.maxes = { hp = 365, sp = 875 }; sbo.cfg.arLoc = { torso = 10, legs = 10 }; sbo.cfg.arRate = 0.75
      local function it(n, aff) return { name = n, worn = "on body", level = 1, affects = aff, raw = {} } end
      A = it("a vest", { { "accuracy", "1" }, { "hp", "20" } })
      B = it("a hauberk", { { "accuracy", "4" } })
      local t = {} for _, r in ipairs(sbo.compareLines(A, B, 90)) do local x = {} for _, seg in ipairs(r) do x[#x+1] = seg[2] end t[#t+1] = table.concat(x) end
      TEXT = table.concat(t, "\\n")''')
    text = o.ev("TEXT")
    assert "wearing B instead of A" in text and "Score" not in text and "score" not in text, text
    off = next(l for l in text.split("\n") if l.strip().startswith("Offense"))
    assert "hit 55→57%" in off and "per round" in off, off
    de = next(l for l in text.split("\n") if l.strip().startswith("Defense"))
    assert "hp 365→345" in de, de


@test
def quest_request_pins():
    reply = open(fixture("quest_request.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    for cmd, setting, want in (("quest request", "on", True), ("que req", "on", True), ("que re", "on", True), ("quest request", "off", None), ("quest info 1547", "on", None),
                               ("quest undertake 1547", "on", True)):
        o = Oven()
        o.lua(f'sbo.cfg.promptPattern = "<%d+hp"; sbo.command("quest autopin {setting}"); sbo.onSend(nil, "{cmd}")')
        o.feed(*reply, "<270hp 550sp 401st>")
        o.L.execute("runTimers()")
        eq(o.ev("(sbo.cfg.questPins or {})['1547']"), want, f"{cmd} with autopin {setting}")
        eq(o.ev("sbo.quests['1547'] and sbo.quests['1547'].name"), "War and Peace", "the quest is read either way")


@test
def quest_login_daily_pins():
    # the daily quest handed out at login: no command typed
    lines = open(fixture("quest_login_daily.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    for setting, want in (("on", True), ("off", None)):
        o = Oven()
        o.lua(f'sbo.cfg.promptPattern = "<%d+hp"; sbo.command("quest autopin {setting}")')
        o.feed(*lines)
        o.feed("<281hp 696sp 457st>")
        o.L.execute("runTimers()")
        eq(o.ev("(sbo.cfg.questPins or {})['3519']"), want, f"pinned with autopin {setting}")
        eq(o.ev("sbo.quests['3519'] and sbo.quests['3519'].name"), "Daily Quest - Feeding Hungry Mouths", "read")
        eq(o.ev("sbo.quests['3519'].total"), 1, "its one phase")
        ph = o.ev("sbo.quests['3519'].phases[1]")
        eq((ph.text, ph.area), ("Locate and deliver sprutter spritz [Cooking Adventurers] to a bag lady", "Towne of Rune"),
           "the area is the last bracket; the item's bracket stays in the text")
    # [Group] is a tag, not an area; and steps saved wrong by 0.52.0 are read again
    p = o.ev('sbo.phaseFromText("*Defeat 5/5 of a lost demon [Rune Forest] [Group].")')
    eq((p.text, p.area, list(p.tags.values()), p.done), ("Defeat 5/5 of a lost demon", "Rune Forest", ["Group"], True), "tags")
    o.lua('''sbo.quests["9"] = { name = "x", phases = { { n = 1, text = "Defeat 5/5 of a lost demon", area = "Rune Forest] [Group" } } }
      sbo.fixQuestPhases()''')
    eq((o.ev('sbo.quests["9"].phases[1].area'), o.ev('sbo.phaseLabel(sbo.quests["9"].phases[1])')),
       ("Rune Forest", "1. Defeat 5/5 of a lost demon · Rune Forest · Group"), "fixed on load")


@test
def quest_given_by_another_command():
    # "use card spaghetti and pesto" hands you a new quest, its details in full
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end')
    o.set_gmcp("char.status", '{ state = "playing" }')
    o.feed("<281hp 696sp 457st>")
    o.lua('sbo.onSend(nil, "use card spaghetti and pesto")')
    o.feed("This index card will now allow you to cook spaghetti and pesto when it is held.",
           "This quest [3390] is called 'Cooking Spaghetti and Pesto',",
           "for Adventurers levels 20 to 240.",
           "Spaghetti and pesto is an easy meal with a ton of flavor.  It is a popular",
           "meal in Alyria, and all of the ingredients are fairly easy to find.  ",
           "Upon successful completion of this quest you can receive:",
           "*Up to 0 quest points, 0 practice points, 0 experience points,",
           "0 build points, 0 piety, and 0 gold pieces.",
           "This quest has no time limit.",
           "Cooking Spaghetti and Pesto consists of:",
           "Phase 1: Journey to Li's Diner [The Towne of Xaventry].",
           "Phase 2: Recover and Keep a plate of spaghetti [Cooking Adventurers].",
           "Phase 5: Journey to Dlerick's Restaurant.",
           "For beginning your career as a cook, the Powers have granted thee a Mark.",
           "",
           "You have gained the Mark of Cooking!",
           "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.quests['3390'] and sbo.quests['3390'].name"), "Cooking Spaghetti and Pesto", "read")
    eq(o.ev("(sbo.cfg.questPins or {})['3390']"), True, "pinned")
    ph = o.ev("sbo.quests['3390'].phases[1]")
    eq((ph.text, ph.area), ("Journey to Li's Diner", "The Towne of Xaventry"), "its steps")
    assert "quest info" in list(o.ev("SENT").values()), "and the quest log checked quietly"
    # a quest command's own reply isn't read twice
    o.lua('SENT = {}; sbo.cfg.questPins = {}; sbo.onSend(nil, "quest info 3390")')
    o.feed("This quest [3390] is called 'Cooking Spaghetti and Pesto',", "for Adventurers levels 20 to 240.", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("(sbo.cfg.questPins or {})['3390']"), None, "quest info doesn't pin")


@test
def quest_list_with_daily():
    import time as _time
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.log = function() end')
    o.lua("sbo.quests['3519'] = { name = 'Daily Quest - Feeding Hungry Mouths', active = true }")
    o.lua('sbo.onSend(nil, "quest info")')
    o.feed("             Daily Quest #3519 : Daily Quest - Feeding Hungr (  0/1   complete).  [2h 16min 58s]",
           "                   Quest #3390 : Cooking Spaghetti and Pesto (  0/10  complete).",
           "A total of [2] quests.",
           "Type QUEST STATUS <#> for complete information on that quest.",
           "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.quests['3519'].name"), "Daily Quest - Feeding Hungry Mouths", "the whole name kept, not 'Feeding Hungr'")
    eq((o.ev("sbo.quests['3519'].done"), o.ev("sbo.quests['3519'].total")), (0, 1), "its progress")
    left = o.ev("sbo.quests['3519'].deadline") - int(_time.time())
    assert abs(left - (2 * 3600 + 16 * 60 + 58)) <= 5, f"time left from [2h 16min 58s]: {left}"
    eq(o.ev("sbo.quests['3390'].active"), True, "the other quest")
    # pin all: both
    o.lua("sbo.cfg.questPins = {}; sbo.pinAllFromList = true; sbo.questPin('all', true); sbo.pinAllFromList = nil")
    eq(sorted(o.ev("sbo.cfg.questPins").keys()), ["3390", "3519"], "pin all pins the daily too")


@test
def quest_hint_paragraphs_and_folding():
    import re as _re
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.log = function() end; sbo.cfg.questHudBlurb = true')
    o.lua('sbo.onSend(nil, "quest info 3390")')
    o.feed("This quest [3390] is called 'Cooking Spaghetti and Pesto',",
           "for Adventurers levels 20 to 240.",
           "Spaghetti and pesto is an easy meal with a ton of flavor.  It is a popular",
           "meal in Alyria, and all of the ingredients are fairly easy to find.  ",
           "",
           "Your journey begins at Li's Diner in Xaventry.  They serve a plate of",
           "spaghetti there, but their cooks do not season it very well.  ",
           "",
           "The cooks in the Palace of Diocletian are known to use a lot of pesto in",
           "their creations, and they undoubtedly have some.  ",
           "Upon successful completion of this quest you can receive:",
           "This quest has no time limit.",
           "Cooking Spaghetti and Pesto consists of:",
           "Phase 1: Journey to Li's Diner [The Towne of Xaventry].",
           "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    desc = list(o.ev("sbo.quests['3390'].desc").values())
    assert "" in desc, f"the paragraph breaks are kept: {desc}"
    card = lambda: [_re.sub("<[^>]+>", "", x).replace("\xa0", " ") for x in o.lua("return (sbo.questCardHtml('3390', sbo.quests['3390']))").values()]
    folded = card()
    assert any("more line" in x and "click to open" in x for x in folded), folded
    assert not any("Palace of Diocletian" in x for x in folded), "folded: the rest hidden"
    o.lua("sbo.questHudClick('3390')")
    opened = card()
    assert any("Palace of Diocletian" in x for x in opened), opened
    i = next(k for k, x in enumerate(opened) if "Li's Diner in Xaventry" in x)
    assert opened[i - 1].strip() == "", f"a gap between paragraphs: {opened[i-2:i+1]}"
    assert any("click to fold" in x for x in opened), opened
    o.lua("sbo.questHudClick('3390')")
    assert any("click to open" in x for x in card()), "folded again"
    # paragraphs with no blank line between them (the daily quest): a line ending in two spaces, or one
    # longer than the game wraps at, ends its paragraph
    lines = open(fixture("quest_login_daily.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    o.feed(*lines, "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    desc = list(o.ev("sbo.quests['3519'].desc").values())
    eq(desc[1], "", f"after the DAILY line: {desc}")
    eq(desc[desc.index("sustenance they need to thrive.") + 1], "", "after 'thrive.  '")
    assert not any("velocity token" in d for d in desc), f"rewards aren't the hint: {desc}"
    eq(list(o.ev("sbo.quests['3519'].rewardItems").values()), ["a velocity token", "a dusty curious coin"], "they're rewards")
    o.lua("sbo.cfg.questHintOpen = { ['3519'] = true }")
    panel = " ".join(_re.sub("<[^>]+>", "", x).replace("\xa0", " ") for x in o.lua("return (sbo.questCardHtml('3519', sbo.quests['3519']))").values())
    panel = _re.sub(r"\s+", " ", panel)   # a phrase can wrap across lines
    assert "you areAdventurer" not in panel and "you are Adventurer" in panel, f"lines don't glue together: {panel}"
    assert "Up to" in panel and "25,000 gold pieces" in panel and "a velocity token" in panel, panel
    assert "0 piety" not in panel, "rewards of nothing left out"
    # and the quest info layout shows them, and the time left
    o.L.globals().LINES = o.L.table_from(lines[lines.index(next(l for l in lines if l.startswith("This quest"))):])
    lay = o.lua('local raw = {} for _, l in ipairs(LINES) do raw[#raw+1] = l end local out = sbo.formatters.quest(raw, 100) local t = {} for _, r in ipairs(out) do for _, g in ipairs(r) do t[#t+1] = tostring(g[2] or "") end t[#t+1] = "\\n" end return table.concat(t)')
    assert "a velocity token" in lay and "a dusty curious coin" in lay, lay
    assert "Time left" in lay and "8h" in lay, lay
    # a link to look the quest up on annwn.info (searched by name: its numbers aren't the game's)
    links = [l[1] for l in o.ev("sbo.pendingLinks").values()]
    assert "look it up on annwn.info" in links, links
    eq(o.ev("sbo.questLookupUrl(\"Bob's Quest - Part 2!\")"),
       "https://annwn.info/quest/search/?search=quest&keyword=Bob%27s+Quest+-+Part+2%21&sort=questname", "the name, escaped")
    o.lua("LINKS = {}; cechoLink = function(w, t, f, h) LINKS[#LINKS+1] = t; F = f end; OPENED = nil; openUrl = function(u) OPENED = u end")
    o.lua("sbo.questLookupOffer({ \"This quest [1640] is called 'Distance Education',\" })")
    assert "annwn.info" in o.ev("LINKS[1]"), o.ev("LINKS[1]")
    o.lua("F()")
    eq(o.ev("OPENED"), "https://annwn.info/quest/search/?search=quest&keyword=Distance+Education&sort=questname", "opens the search")


@test
def quest_hint_colours():
    import re as _re
    o = Oven()
    o.lua('sbo.cfg.questHudBlurb = true; sbo.log = function() end')
    plain = ["This quest [3390] is called 'Cooking Spaghetti and Pesto',",
             "that they don't mind the public using.  Type where is cooking-mixing-bowl",
             "to get directions, and then journey to that kitchen and enter the command",
             "cook spaghetti and pesto.  ",
             "Cooking Spaghetti and Pesto consists of:", "Phase 1: Journey to Li's Diner [The Towne of Xaventry]."]
    decho = ["<192,192,192:0,0,0>This quest [3390] is called 'Cooking Spaghetti and Pesto',<r>",
             "<192,192,192:0,0,0>that they don't mind the public using.  Type <r><0,255,255:0,0,0>where is cooking-mixing-bowl<r>",
             "<192,192,192:0,0,0>to get directions, and then journey to that kitchen and enter the command<r>",
             "<0,255,255:0,0,0>cook spaghetti and pesto<r><192,192,192:0,0,0>.  <r>",
             "<192,192,192:0,0,0>Cooking Spaghetti and Pesto consists of:<r>", "<192,192,192:0,0,0>Phase 1: Journey to Li's Diner [The Towne of Xaventry].<r>"]
    o.L.globals().P = o.L.table_from(plain); o.L.globals().D = o.L.table_from(decho)
    o.lua("local q = sbo.parseQuests(P, D); sbo.rememberQuests(q, false); sbo.cfg.questHintOpen = { ['3390'] = true }")
    html = "\n".join(o.lua("return (sbo.questCardHtml('3390', sbo.quests['3390']))").values())
    assert 'rgb(0,255,255)">where' in html and 'rgb(0,255,255)">cooking-mixing-bowl' in html, html
    text = _re.sub("<[^>]+>", "", html)
    assert "pesto." in text and "pesto ." not in text, f"no space before the full stop: {text}"


@test
def quest_done_before_taken_again():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.log = function() end')
    # done in the past: complete, turned in, every step done
    o.lua("""sbo.quests['1348'] = { name = 'Again', active = false, complete = true, turnedIn = 1, turnIn = 'Someone', done = 2, total = 2,
      phases = { { n = 1, text = 'Visit A', done = true }, { n = 2, text = 'Visit B', done = true } } }""")
    # taken again
    o.feed("You undertake the quest 'Again', #1348.", "This quest [1348] is called 'Again',", "for Adventurers levels 1 to 250.",
           "Again consists of:", "Phase 1: Visit A.", "Phase 2: Visit B.", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq((o.ev("sbo.quests['1348'].complete"), o.ev("sbo.quests['1348'].turnedIn")), (None, None), "not complete any more")
    eq(o.ev("sbo.questFinished(sbo.quests['1348'])"), False, "in progress")
    eq(o.ev("(sbo.cfg.questPins or {})['1348']"), True, "pinned")
    # pin all takes it too, from the list
    o.lua("sbo.quests['1348'].complete = true; sbo.cfg.questPins = {}")
    o.lua('sbo.onSend(nil, "quest info")')
    o.feed("                   Quest #1348 : Again (  0/2  complete).", "A total of [1] quests.", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.questFinished(sbo.quests['1348'])"), False, "the list says 0/2: in progress")
    o.lua("sbo.pinAllFromList = true; sbo.questPin('all', true); sbo.pinAllFromList = nil")
    eq(list(o.ev("sbo.cfg.questPins").keys()), ["1348"], "pin all")
    o.lua('sbo.command("quest clear 1348")')
    eq((o.ev("sbo.quests['1348']"), o.ev("sbo.cfg.questPins['1348']")), (None, None), "sbo quest clear")


@test
def pin_unknown_quest():
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      sbo.notifyQuest = function(m) SAYS[#SAYS+1] = m end
      REPLY = {
        ["quest info 1348"] = { "This quest [1348] is called 'The Lord's New Clothes',", "for Adventurers levels 40 to 90.",
                                "The Lord's New Clothes consists of:", "Phase 1: Recover and Keep a big sombrero." },
        ["quest info 9999"] = { "You are not on that quest." } }
      SENT = {}
      send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c); for _, l in ipairs(REPLY[c] or {}) do line = l; sbo.onLine() end; line = "<281hp 696sp 457st>"; sbo.onLine() end""")
    o.lua('sbo.command("quest pin 1348"); runTimers()')
    eq(list(o.ev("SENT").values()), ["quest info 1348"], "asked the game")
    eq(o.ev("sbo.quests['1348'].name"), "The Lord's New Clothes", "the card has the quest")
    eq(o.ev("sbo.cfg.questPins['1348']"), True, "pinned")
    o.lua('sbo.command("quest pin 9999"); runTimers()')
    eq(o.ev("sbo.cfg.questPins['9999']"), None, "not yours: unpinned")
    assert any("isn't a quest you have" in m and "You are not on that quest" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())


@test
def formatting_off_still_reads():
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.enabled = false; GAGGED = 0; deleteLine = function() GAGGED = GAGGED + 1 end')
    o.lua('sbo.onSend(nil, "quest info 1348")')
    o.feed("This quest [1348] is called 'The Lord's New Clothes',", "for Adventurers levels 40 to 90.",
           "The Lord's New Clothes consists of:", "Phase 1: Recover and Keep a big sombrero [Towne of Rune].", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.quests['1348'] and sbo.quests['1348'].name"), "The Lord's New Clothes", "formatting off: still read")
    eq(o.ev("GAGGED"), 0, "and the game's text left alone")


@test
def formatting_off_leaves_every_line():
    # sbo off: no part of Oven changes the main window - prompt, blank lines, hidden chat, scan marks
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.bar = true; sbo.cfg.barBlank = true; sbo.command("off")')
    o.lua('GAGGED = 0; deleteLine = function() GAGGED = GAGGED + 1 end; BARS = 0; local bu = sbo.barUpdate; sbo.barUpdate = function(...) BARS = BARS + 1; return bu(...) end')
    o.feed("", "<281hp 696sp 457st>")
    eq(o.ev("GAGGED"), 0, "prompt and the blank line above it stay")
    assert o.ev("BARS") >= 1, "the bar still updates"
    o.lua('sbo.cfg.chatHide = { CLAN = true }')
    o.feed("[CLAN] Someone: 'hello'")
    eq(o.ev("GAGGED"), 0, "hidden chat stays in the game text")
    o.lua('sbo.command("on"); GAGGED = 0')
    o.feed("", "<281hp 696sp 457st>")
    assert o.ev("GAGGED") >= 1, "formatting on: the prompt goes to the bar again"


@test
def eqdb_results_learned():
    # eqdb's results are links: Mudlet's mxp.send event hands Oven each one's lookup, and sbo eq learn eqdb
    # looks at them all quietly, remembered as from eqdb
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o.lua(GAME)
    o.lua("""REPLY["check eqlookup 188ec1"] = { "Item 'a fiery red robe of Vyst' is type armor, alignment -430, made of silk (in (new) condition),[EQDB]",
        "has keywords 'red robe priestess vyst', equipped about the body.", "This level 180 item has the attributes: rot-death", "Armor resistance is 19." }
      REPLY["check eqlookup aa77ff"] = { "Item 'a ring of magma' is type armor, alignment 0, made of stone (in (new) condition),[EQDB]",
        "has keywords 'ring magma', equipped on the finger.", "This level 170 item has the attributes: none" }""")
    o.lua('sbo.onSend(nil, "eqdb type armor level 150 180")')
    def link(h):
        o.lua('mxp = { send = { actions = { "send([[check eqlookup %s]], true)" } } }; handlers["mxp.send"]("mxp.send")' % h)
    o.feed(" --- Searching for an armor between levels 150-180 --- ", "1    a fiery red robe of Vyst                ")
    link("188ec1")
    o.feed("2    a ring of magma                         ")
    link("aa77ff")
    o.lua('mxp = { send = { actions = { "send([[c]], true)" } } }; handlers["mxp.send"]("mxp.send")')   # not a result
    o.lua('SENT = {}')
    o.feed("---------- 2 results ----------", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("#sbo.eqdbHits"), 2, "both lookups kept, in order")
    eq(list(o.ev("SENT").values()), ["check eqlookup 188ec1", "check eqlookup aa77ff"], "each looked at, quietly, by itself")
    assert any("adding 2 eqdb results" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # mid-fight: nothing sent by itself (a link to do it after)
    o2 = Oven()
    o2.lua('sbo.cfg.promptPattern = "<%d+hp"; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end')
    o2.lua(GAME)
    o2.lua('sbo.fights = { x = { key = "x" } }; sbo.onSend(nil, "eqdb type armor"); SENT = {}')
    o2.feed("1    a fiery red robe of Vyst                ")
    o2.lua('mxp = { send = { actions = { "send([[check eqlookup 188ec1]], true)" } } }; handlers["mxp.send"]("mxp.send")')
    o2.feed("---------- 1 results ----------", "<281hp 696sp 457st>")
    o2.L.execute("runTimers()")
    eq(len(o2.ev("SENT") or {}), 0, "fighting: not by itself")
    eq(o.ev("sbo.items['a fiery red robe of Vyst'] and sbo.items['a fiery red robe of Vyst'].eqdb"), "188ec1", "remembered, from eqdb")
    eq(o.ev("sbo.items['a ring of magma'] and sbo.items['a ring of magma'].eqdb"), "aa77ff", "both")
    assert any("learned 2 items" in m for m in o.ev("SAYS").values()), list(o.ev("SAYS").values())
    # again: nothing new to look at
    o.lua('SENT = {}; sbo.command("eq learn eqdb"); runTimers()')
    eq(len(o.ev("SENT") or {}), 0, "already known")
    # one you've looked at yourself isn't replaced by eqdb's
    o.lua('sbo.remember({ name = "a ring of magma", worn = "on finger", level = 170, affects = {}, raw = {}, mine = true }); sbo.items["a fiery red robe of Vyst"].eqdb = nil')
    o.lua('sbo.items["a ring of magma"].eqdb = nil; SENT = {}; sbo.command("eq learn eqdb"); runTimers()')
    eq(o.ev("sbo.items['a ring of magma'].mine"), True, "yours kept")
    o.L.execute("local ok, e = pcall(sbo.upgradeLines, 100, true, nil, 'eqdb'); assert(ok, e)")
    # read before 1.81.1 (stats tagged {High Freq} were missed): looked at again, from the saved lookup
    o.lua('sbo.eqdbHits = {}; sbo.items["a fiery red robe of Vyst"].eqdb = "188ec1"; sbo.items["a fiery red robe of Vyst"].eqdbRead = nil')
    o.lua('sbo.remember(sbo.items["a fiery red robe of Vyst"]); SENT = {}; sbo.command("eq learn eqdb"); runTimers()')
    eq(list(o.ev("SENT").values()), ["check eqlookup 188ec1"], "the stale one, again")
    eq(o.ev("sbo.items['a fiery red robe of Vyst'].eqdbRead"), o.ev("sbo.EQDB_READ"), "now up to date")


@test
def item_stats_with_frequency():
    # eqdb pages tag each stat with how often the item has it
    o = Oven()
    o.lua("""IT = sbo.parseItem({
      "Item 'a demonhide cloak' is type armor, alignment 0, made of leather (in (new) condition),[EQDB]",
      "has keywords 'demon hide demonhide cloak', equipped about the body.",
      "This level 150 item has the attributes: invis no-sac", "Armor resistance is 17.",
      "Affects stamina by -40. {High Freq}", "Affects spell-points by -10. {Med. Freq}", "Affects ar-torso by 3. {Always}",
      "Affects saving-spell by 5." })""")
    eq(o.ev("#IT.affects"), 4, "every stat read")
    eq(o.ev("IT.affects[1][1] .. ' ' .. IT.affects[1][2] .. ' ' .. IT.affects[1][4]"), "stamina -40 High Freq", "with its frequency")
    eq(o.ev("IT.affects[2][4]"), "Med. Freq", "medium")
    eq(o.ev("IT.affects[3][4]"), "Always", "always")
    eq(o.ev("IT.affects[4][4]"), None, "an item's own page: no tag")
    eq(o.ev("sbo.fromEqdb(IT)"), True, "from eqdb (its page says so)")


@test
def formatting_off_no_compare():
    # sbo off: an item you look at is remembered, but no comparison is drawn
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.command("off")')
    o.lua('sbo.remember({ name = "a fine vest", worn = "on body", level = 1, affects = {}, raw = {} }); sbo.pinned = "a fine vest"')
    o.lua('COMPARED = 0; sbo.compare = function() COMPARED = COMPARED + 1; return true end')
    o.lua('sbo.onSend(nil, "look robe")')
    o.feed("Item 'a black monk's robe' is type armor, alignment 0, made of cloth (in (new) condition),",
           "It can be worn on the body.", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    assert o.ev("sbo.items[\"a black monk's robe\"]") is not None, "remembered"
    eq(o.ev("COMPARED"), 0, "no comparison while formatting is off")


@test
def quest_delivery_shows_recorded_item_sources():
    o = Oven()
    o.lua("""
      MAPSTUB({[10861] = {}, [10842] = {}, [10478] = {}, [47421] = {}})
      getAreaTable = function() return {["Desert Thorn"] = 1, Rune = 2, Templeton = 3} end
      getRoomArea = function(id) return id == 10478 and 2 or id == 47421 and 3 or 1 end
      getRoomAreaName = function(id) return ({"Desert Thorn", "Rune", "Templeton"})[id] end
      getRoomName = function(id) return "Room " .. id end
      sbo.mapRoom = 10478
      P = sbo.phaseFromText("Locate and deliver a sand-colored ring [Desert Thorn] to Lady Templeton [Templeton].")
      P.n = 3
      sbo.quests["1039"] = {name = "Gifts for a Queen!", phases = {P}}
      sbo.dbx("INSERT INTO room_npcs (room, key, text, last) VALUES (47421, 'lady templeton', 'Lady Templeton', 1)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, cost, currency) VALUES (10478, 1, 'A sand-colored ring', 100, 'gold')")
      sbo.dbx("INSERT INTO loot (room, item, area, src, t) VALUES (10861, 'a sand-colored ring', 'Desert Thorn', 'a creature', 1)")
      sbo.dbx("INSERT INTO loot (room, item, area, t) VALUES (10842, 'a damaged sand-colored ring', 'Desert Thorn', 9)")
      sbo.mapShow = function(id) MARKED = id end
      sbo.goTo = function(id) WALKED = id end
      function card()
        local h = sbo.questCardHtml("1039", sbo.quests["1039"])
        return table.concat(h, " ")
      end
    """)
    html = o.ev("card()")
    assert html.index("Room 10861") < html.index("Previously looted")
    assert "Room 10478" not in html and "deliver" in html
    o.lua('sbo.questAct({id = "1039", n = 3, get = true, markOnly = true})')
    eq((o.ev("MARKED"), o.ev("WALKED")), (10861, None), "Mark targets the pickup room without traveling")
    o.lua('sbo.questAct({id = "1039", n = 3, get = true})')
    eq(o.ev("WALKED"), 10861, "Go targets the pickup room")
    o.lua('sbo.questAct({id = "1039", n = 3, deliver = true, markOnly = true})')
    eq(o.ev("MARKED"), 47421, "delivery still targets the recipient")
    o.lua("""
      sbo.dbx("INSERT INTO quest_targets (kind, key, room, text, holder, t) VALUES ('worn', 'sand-colored ring', 10842, 'a sand-colored ring', 'a sandwalker', 1)")
    """)
    html = o.ev("card()")
    assert "Room 10842" in html and "Quest item worn by a sandwalker" in html
    o.lua('sbo.carriedItems = function() return {["a sand-colored ring"] = ""} end')
    html = o.ev("card()")
    assert "you have it" in html and "Room 10842" in html and "get another" in html
    o.lua('sbo.questAct({id = "1039", n = 3, get = true})')
    eq(o.ev("WALKED"), 10842, "Go can pick up another copy while carrying the item")
    o.lua('P.text = "Locate and deliver a ring of protection [Dungeon Avarice] to Lady Templeton"')
    assert "Look for it in Dungeon Avarice" in o.ev("card()")


@test
def quest_go_game_room_first_then_shop():
    o = Oven()
    o.lua("""roomExists = function() return true end; getRoomName = function(id) return "Room " .. id end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Rune" end
      getPath = function(a, b) speedWalkDir = {} for i = 1, (b == 300 and 9 or 3) do speedWalkDir[i] = "e" end return true end
      sbo.mapRoom = 1
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (62538, 'Jepar''s Imported Cuisine', 1)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last, currency) VALUES (62538, 1, 'A bottle of white wine', 1, 'No limit', 145, 1, 'gold')")
      gmcp.char = { quests = { q2682 = { quest_info = { vnum = 2682 }, goals = { { phase_number = 4, room_target = 62538 } } } } }""")
    ph = "{ n = 4, text = 'Recover and Keep a bottle of Sepharian white wine' }"
    # no shop sells it: the game's room
    eq(o.ev(f"(sbo.questTarget({ph}, '2682'))"), 62538, "the game's room when no shop has it")
    # a shop that sells exactly it: there instead; plain white wine doesn't count
    o.lua("""sbo.questTargetCache = {}
      sbo.dbx("INSERT INTO shops (room, name, last) VALUES (300, 'Randol''s Fine Wines', 1)")
      sbo.dbx("INSERT INTO shop_items (room, no, item, level, amount, cost, last, currency) VALUES (300, 1, 'A bottle of Sepharian white wine', 1, '5', 500, 1, 'gold')")""")
    # the game's room stays first (user, 1.88.0); the shop is what Oven works out - second
    eq(o.ev(f"(sbo.questTarget({ph}, '2682'))"), 62538, "the game's room first, always")
    room = o.ev(f"(sbo.questGuess({ph}, '2682'))")
    eq(room, 300, "the shop that sells it: second")
    why = o.lua(f"local _, w = sbo.questGuess({ph}, '2682') return w")
    assert "Randol" in why and "Sepharian" in why, why
    # no room from the game: the shop
    o.lua("gmcp.char = { quests = {} }; sbo.questTargetCache = {}")
    eq(o.ev(f"(sbo.questTarget({ph}, '2682'))"), 300, "no game room: the shop")
    # the quest panel: the game's room first (always shown), Oven's find under it, both links
    o.lua("""gmcp.char = { quests = { q2682 = { quest_info = { vnum = 2682 }, goals = { { phase_number = 4, room_target = 62538 } } } } }
      sbo.questTargetCache = {}
      sbo.quests['2682'] = { name = 'Wine', total = 4, done = 3, phases = { { n = 4, text = 'Recover and Keep a bottle of Sepharian white wine' } } }
      local h, _, a = sbo.questCardHtml('2682', sbo.quests['2682'])
      HTML = table.concat(h, "\\n"); GUESS = 0; for _, v in pairs(a) do if v.guess and not v.markOnly then GUESS = GUESS + 1 end end""")
    html = o.ev("HTML")
    assert html.index("Room 62538") < html.index("Room 300") and "quest room" in html and "also" in html, html
    eq(o.ev("GUESS"), 1, "Oven's find is its own link")
    o.lua("WALK = nil; sbo.goTo = function(r) WALK = r end; sbo.questGoStep('2682', 4, 'guess')")
    eq(o.ev("WALK"), 300, "and goes to it")
    o.lua("sbo.questGoStep('2682', 4)")
    eq(o.ev("WALK"), 62538, "the step itself: the game's room")
    # finished steps keep the game's room in view, even once the game no longer sends it
    o.lua("""gmcp.char = { quests = { q2682 = { quest_info = { vnum = 2682, name = 'Wine' }, goals = {
        { phase_number = 3, room_target = 777, phase_complete = true }, { phase_number = 4, room_target = 62538 } } } } }
      sbo.onGmcpQuests()
      gmcp.char = { quests = {} }
      sbo.quests['2682'].phases = { { n = 3, text = 'Speak with the vintner', done = true }, { n = 4, text = 'Recover and Keep a bottle of Sepharian white wine' } }
      local h = sbo.questCardHtml('2682', sbo.quests['2682']); HTML = table.concat(h, "\\n")""")
    html = o.ev("HTML")
    assert "Room 777" in html and html.index("Room 777") < html.index("Room 62538"), html


@test
def quest_request_after_quest_timer():
    # quest timer's reply isn't one Oven reads; the request typed after it must still be read as the request
    reply = open(fixture("quest_request.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.log = function() end; sbo.notifyQuest = function() end')
    o.lua('sbo.onSend(nil, "quest timer")')
    o.feed("You are unburdened by any timer and may request a new quest.", "<281hp 696sp 457st>")
    o.lua('sbo.onSend(nil, "quest req")')
    o.feed("You ask Lord Agrippa for a quest.", *reply, "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("(sbo.cfg.questPins or {})['1547']"), True, "the request's quest is pinned")
    # and a quest Oven had no record of, brought up some other way, is pinned too; quest info isn't
    o.lua("sbo.cfg.questPins = {}; sbo.quests = {}")
    o.lua('sbo.onSend(nil, "quest info 1547")')
    o.feed(*reply, "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    eq(o.ev("(sbo.cfg.questPins or {})['1547']"), None, "looking a quest up doesn't pin it")


@test
def quest_step_done_inside_a_reply():
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; sbo.log = function() end
      SENT = {}; send = function(c) SENT[#SENT+1] = c end
      sbo.quests = { ["3213"] = { name = "Warpstones Tutorial", active = true, total = 4, done = 0, phases = {} } }
      sbo.cfg.questPins = { ["3213"] = true }""")
    o.lua('sbo.onSend(nil, "quest identify 2")')
    o.feed("You ask Lord Agrippa for a description of one of his wares.", "Lord Agrippa tells you:",
           "Item 'a garnet gemstone' is type warp-stone, alignment 0, made of stone (in (new) condition),[EQDB]",
           "Lord Agrippa tells you, 'I can sell you this item for 300 questpoints.'",
           "You have completed a part of quest #3213!", "<281hp 696sp 457st>")
    o.L.execute("runTimers()")
    assert "quest info 3213" in list(o.ev("SENT").values()), list(o.ev("SENT").values())


@test
def quest_steps_update():
    reply = open(fixture("quest_request.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    o = Oven()
    o.lua('sbo.cfg.promptPattern = "<%d+hp"; sbo.onSend(nil, "quest request")')
    o.feed(*reply, "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    eq((o.ev("sbo.quests['1547'].done"), o.ev("sbo.quests['1547'].total")), (0, 5), "from the request")
    # the game's GMCP after step 1 (goal_string as it sends it: * for done, a newline after)
    o.lua('''gmcp.char = { quests = { q1547 = { quest_info = { vnum = 1547, name = "War and Peace", completed = false, abandoned = false },
      goals = { { phase_number = 1, phase_complete = true, goal_string = "*Phase 1: *Journey to The Edible Loaf [Towne of Rune].\\r\\n" },
                { phase_number = 2, phase_complete = false, goal_string = "Phase 2: Locate and deliver a waybread [Towne of Rune] to a stray dog [Towne of Rune].\\r\\n" },
                { phase_number = 5, phase_complete = false, goal_string = "Phase 5: Visit Lord Agrippa [Towne of Rune].\\r\\n" } } } } }
      sbo.onGmcpQuests()''')
    eq(o.ev("sbo.quests['1547'].done"), 1, "step 1 done from GMCP")
    eq(o.ev("sbo.quests['1547'].phases[1].done"), True, "")
    eq(o.ev("sbo.quests['1547'].phases[5].text"), "Visit Lord Agrippa", "a hidden step's text once revealed")
    # the HUD keeps the done step, greyed
    o.lua('sbo.cfg.questPins = { ["1547"] = true }; H = sbo.questCardHtml("1547", sbo.quests["1547"])')
    html = o.ev("type(H) == 'table' and table.concat(H, '\\n') or H")
    assert "Journey to The Edible Loaf" in html and "waybread" in html, f"done and open steps both on the HUD: {html}"
    done_line = [l for l in html.split("\n") if "Edible Loaf" in l][0]
    assert "▶" not in done_line, "the next-step marker moves past the done step"
    # a completion line without GMCP: a quiet re-check of that quest
    o.lua('SENT = {}; send = function(c) SENT[#SENT + 1] = c end; sbo.questGmcpAt = {}')
    o.feed("You have completed a part of quest #1547, 'War and Peace'!")
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ["quest info 1547"], "re-checks the quest")
    o.lua('SENT = {}')
    o.feed("Moss says, 'I completed my quest 'Other Thing' yesterday'")
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), [], "not for quests you don't have pinned")


@test
def quest_step_done_real():
    # finishing step 1 of Jail Time, as recorded: GMCP with the new state, and the game's line
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.questPins = { ["52"] = true }
      sbo.quests = { ["52"] = { name = "Jail Time", done = 0, total = 4, active = true, phases = {
        { n = 1, text = "Journey to The Entrance to Rune Prison", area = "Towne of Rune" }, { n = 2, text = "Journey to Prison Entrance", area = "Lowangen" },
        { n = 3, text = "Visit the prison captain" }, { n = 4, text = "Defeat a sickly prisoner", area = "Lowangen" } } } }
      SENT = {}; send = function(c) SENT[#SENT + 1] = c end''')
    b = read_recording(fixture("quest_step_done.txt"))[0]
    for n, v in b["gmcp"]:
        o.set_gmcp(n, v)
    o.lua("sbo.onGmcpQuests()")
    o.feed(*b["lines"])
    o.L.execute("runTimers()")
    eq((o.ev("sbo.quests['52'].done"), o.ev("sbo.quests['52'].phases[1].done"), o.ev("sbo.quests['52'].phases[2].done == true")), (1, True, False), "step 1 done")
    eq(list(o.ev("SENT").values()), [], "GMCP brought it: no extra quest info")
    eq(o.ev("(sbo.noteQuestProgress(\"You have completed a part of quest #52, 'Jail Time'!\"))"), "52", "the game's line is recognised")
    o.lua('sbo.questGmcpAt = {}')
    o.feed("You have completed a part of quest #52, 'Jail Time'!", "Your next task is Phase 4: Defeat a sickly prisoner [Lowangen].")
    o.L.execute("runTimers()")
    # the last step
    o.feed("All parts of your quest 'Jail Time' are complete.", "Return to Lord Agrippa in time to receive your reward!")
    eq((o.ev("sbo.quests['52'].complete"), o.ev("sbo.quests['52'].turnIn")), (True, "Lord Agrippa"), "complete, and who to return to")
    card = o.ev('sbo.questCardHtml("52", sbo.quests["52"])')
    card = "\n".join(card[0].values())   # (lines, width)
    assert "return to Lord Agrippa" in card, card
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ["quest info 52"], "no GMCP with it: quest info 52, quietly")


@test
def quest_stays_until_turned_in():
    for log, want in (("other quest", None), ("still there", True), ("empty", None)):
        o = Oven()
        o.lua(f'''sbo.cfg.promptPattern = "<%d+hp"; SENT = {{}}
          sbo.quests = {{ ["52"] = {{ name = "Jail Time", done = 4, total = 4, complete = true, active = true }},
                         ["7"] = {{ name = "Other", done = 0, total = 2, active = true }} }}
          sbo.cfg.questPins = {{ ["52"] = true }}
          local replies = {{
            ["quest complete"] = {{ "Lord Agrippa takes your report and rewards you." }},
            ["quest info"] = ({{ ["other quest"] = {{ "Quest #7: Other (0/2 complete)", "Quest #9: Third (1/3 complete)" }},
                               ["still there"] = {{ "Quest #52: Jail Time (4/4 complete)", "Quest #7: Other (0/2 complete)" }},
                               ["empty"] = {{ "You are not on any quests." }} }})["{log}"],
          }}
          send = function(c)
            SENT[#SENT + 1] = c
            sbo.onSend(nil, c)
            for _, l in ipairs(replies[c] or {{}}) do line = l; sbo.onLine() end
            line = "<270hp>"; sbo.onLine()
          end''')
        o.lua('sbo.drawQuestTracker()')
        eq(o.ev("sbo.cfg.questPins['52']"), True, "a finished quest stays pinned")
        o.lua('send("quest complete"); runTimers()')
        eq(list(o.ev("SENT").values()), ["quest complete", "quest info"], "checks the log after quest complete")
        eq(o.ev("sbo.cfg.questPins['52']"), want, f"log: {log}")


@test
def quest_turn_in_real():
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; SENT = {}
      sbo.quests = { ["52"] = { name = "Jail Time", done = 4, total = 4, complete = true, active = true } }
      sbo.cfg.questPins = { ["52"] = true }
      send = function(c) SENT[#SENT + 1] = c end
      sbo.onSend(nil, "quest com")''')
    o.feed("You inform Lord Agrippa you have completed your quest 'Jail Time'.",
           "Lord Agrippa tells you, 'Congratulations on the completion of thy quest, Hero!'",
           "Lord Agrippa tells you, 'As a reward for thy valor, I am awarding you 27 quest points, 18,000 experience points, 1 alignment, 3 practices, and 5,000 gold pieces.'",
           "<270hp>")
    o.L.execute("runTimers()")
    eq(o.ev("sbo.cfg.questPins['52']"), None, "unpinned straight away")
    eq(list(o.ev("SENT").values()), [], "no quest info needed")
    eq([e for e in (dict(x.items()) for x in o.ev("sbo.chat.lines").values())], [], "the quest master's tells aren't chat")


@test
def quest_givers_any_npc():
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; SENT = {}; send = function(c) SENT[#SENT + 1] = c end
      sbo.quests = { ["3098"] = { name = "Training in the Forest", done = 6, total = 6, master = "The head park keeper", active = true },
                     ["90"] = { name = "Bridge Trial", done = 2, total = 2, active = true } }
      sbo.cfg.questPins = { ["3098"] = true, ["90"] = true }''')
    o.feed("All parts of your quest 'Bridge Trial' are complete.", "Return to Samara in time to receive your reward!", "<270hp>")
    eq(o.ev("sbo.quests['90'].turnIn"), "Samara", "any quest giver")
    o.feed("You inform the head park keeper you have completed your quest 'Training in the Forest'.", "<270hp>")
    eq(o.ev("sbo.cfg.questPins['3098']"), None, "turned in to the head park keeper")
    o.feed("You inform Samara you have completed your quest 'Bridge Trial'.",
           "Samara tells you, 'Congratulations on the completion of thy quest, Hero!'", "<270hp>")
    eq(o.ev("sbo.cfg.questPins['90']"), None, "turned in to Samara")
    eq(o.ev("sbo.quests['90']"), None, "turned in: its record is gone too")
    eq(o.ev("#sbo.chat.lines"), 0, "a one-word quest giver's tell isn't chat")
    o.feed("Wren tells you 'nice one'", "<270hp>")
    eq(o.ev("#sbo.chat.lines"), 1, "a player's tell still is")


@test
def game_aliases():
    o = Oven()
    o.lua('''sbo.cfg.promptPattern = "<%d+hp"; SENT = {}; sbo.aliasesAsked = nil
      REPLY = {
        ["alias"] = { "Currently defined aliases:", " 1. 'pp' performs action 'cast 'pressure points''",
                      " 2. 'cl' performs action 'cast 'cure light''", " 3. 'feed' performs action 'cast feeding'", "A total of 3/100 aliases." },
        ["alias qr quest request"] = { "You have aliased 'qr' to perform action 'quest request'." },
        ["alias cl cast 'cure serious'"] = { "Alias 'cl' has been realiased to 'cast 'cure serious'' from 'cast 'cure light''." },
        ["unalias feed"] = { "Alias removed." },
      }
      send = function(c)
        SENT[#SENT + 1] = c
        sbo.onSend(nil, c)
        for _, l in ipairs(REPLY[c] or {}) do line = l; sbo.onLine() end
        line = "<270hp>"; sbo.onLine()
        if c == "unalias feed" then REPLY["alias"] = { "Currently defined aliases:", " 1. 'pp' performs action 'cast 'pressure points''",
          " 2. 'cl' performs action 'cast 'cure serious''", " 3. 'qr' performs action 'quest request'", "A total of 3/100 aliases." } end
      end''')
    # logging in: nothing may be sent at the password question, even though it looks like a prompt
    o.lua('isPrompt = function() return line == "Password:" or line:find("<") ~= nil end')
    o.feed("By what name do you wish to be known?")
    o.feed("Password:")
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), [], "nothing sent at the login screen")
    o.lua('gmcp.char = gmcp.char or {}; gmcp.char.status = { state = "playing" }')
    o.feed("Welcome back!", "<270hp>")      # the first prompt in the game
    o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ["alias"], "reads the list once, quietly, at the first prompt in the game")
    eq(o.ev("sbo.cfg.gameAliases.pp"), "cast 'pressure points'", "an alias with quotes in it")
    o.lua('send("alias qr quest request"); send("alias cl cast \'cure serious\'"); runTimers()')
    eq((o.ev("sbo.cfg.gameAliases.qr"), o.ev("sbo.cfg.gameAliases.cl")), ("quest request", "cast 'cure serious'"), "added and changed")
    eq(o.ev('sbo.expandAlias("qr")'), "quest request", "qr is a quest request to Oven")
    eq(o.ev('(sbo.classify(sbo.expandAlias("qr")))'), "quest", "")
    # an alias for help: the block is a help page, so nothing in it is read as kills, loot or chat
    o.lua("sbo.cfg.gameAliases.h = 'help'")
    o.lua('sbo.onSend(nil, "h slay")')
    eq(o.ev("sbo.recCur.cmds[#sbo.recCur.cmds]"), "help slay", "the chunk knows the command as help")
    o.feed("The dragon has been slain!", "<270hp>")
    eq(o.ev("sbo.dbRow('SELECT COUNT(*) AS c FROM kills').c"), 0, "no kill read from that help page")
    o.lua('SENT = {}; send("unalias feed"); runTimers()')
    eq(list(o.ev("SENT").values()), ["unalias feed", "alias"], "after unalias: the list again")
    eq(o.ev("sbo.cfg.gameAliases.feed"), None, "removed")
    o.lua('SENT = {}'); o.feed("<270hp>"); o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), [], "not again in the same session")
    o.lua('REPLY.score = {"Player Information for: Tester", "  Class Level: 50 Total Level: 170"}')
    o.lua('handlers["sysConnectionEvent"]()'); o.feed("<270hp>"); o.L.execute("runTimers()")
    eq(list(o.ev("SENT").values()), ["score", "alias"], "identity before aliases after reconnecting")
    eq(o.ev("sbo.characterName"), "tester", "the quiet score identified the character")


@test
def in_game_rule():
    o = Oven()
    ig = lambda p: o.ev(f'sbo.inGame("{p}")')
    o.lua("gmcp.char = nil; gmcp.room = nil")
    eq(ig("Password:"), False, "the login screen")
    eq(ig("[Mail]<281hp 696sp 457st> "), False, "a prompt, but no sign from GMCP yet")
    o.lua('gmcp.room = { info = { num = "10614" } }')
    eq(ig("[Mail]<281hp 696sp 457st> "), True, "no char.status this login (the game sends it rarely): the room will do")
    eq(ig("Password:"), False, "a room left over from before, at a password prompt: still no")
    o.lua('gmcp.char = { status = { state = "login" } }')
    eq(ig("[Mail]<281hp 696sp 457st> "), False, "char.status says not playing: it wins")
    o.lua('gmcp.char = { status = { state = "playing" } }')
    eq(ig("[Mail]<281hp 696sp 457st> "), True, "playing")


@test
def messages_survive_the_bar():
    # Mudlet deletes the line the cursor is on: a message printed while the prompt is handled was
    # deleted along with the prompt (the bar takes it). Messages wait until the line is done.
    sushi = open(fixture("shop_list.txt"), encoding="utf-8").read().split("\n---\n")[0].split("\n")
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "<%d+hp"; sbo.cfg.bar = true
      sbo.bar = setmetatable({}, { __index = function() return function() end end })
      SHOWN = {}
      cecho = function(w, t) if t == nil then t = w end SHOWN[#SHOWN + 1] = t end
      deleteLine = function() table.remove(SHOWN) end
      sbo.mapRoom = 10515""")
    o.lua('sbo.onSend(nil, "sh li")')
    o.feed(*sushi, "<270hp 550sp 401st>")
    o.L.execute("runTimers()")
    shown = "".join(o.ev("SHOWN").values())
    assert "new shop: the Sushi Bar" in shown, f"the message was deleted with the prompt: {shown[-300:]}"


@test
def prompt_with_text_after_it():
    # the game went on right after a prompt, on the same line: the prompt to the bar, the rest stays
    o = Oven()
    o.lua("""sbo.cfg.promptPattern = "^<%d+hp"; sbo.cfg.bar = true
      sbo.bar = setmetatable({}, { __index = function() return function() end end })
      BARS = {}; local bu = sbo.barUpdate; sbo.barUpdate = function(d) BARS[#BARS + 1] = d end
      SEL = nil; selectSection = function(a, n) SEL = { a, n } return true end
      REPLACED = nil; replace = function(t) REPLACED = { SEL[1], SEL[2], t } end; deselect = function() end
      copy2decho = function() return string.sub(line, SEL[1] + 1, SEL[1] + SEL[2]) end""")
    eq(o.ev('sbo.promptHead("<281hp 696sp 444st> You receive an index card containing a recipe.")'), "<281hp 696sp 444st>", "the head")
    eq(o.ev('sbo.promptHead("[Mail]<281hp 696sp 444st> You receive a card.")'), "[Mail]<281hp 696sp 444st>", "with tags")
    eq(o.ev('sbo.promptHead("A sign reads <beware> of the dog.")'), None, "not a prompt")
    o.feed("<281hp 696sp 444st> You receive an index card containing a recipe.")
    eq(list(o.ev("REPLACED").values()), [0, 20, ""], "the prompt and its space taken off the line")
    eq(list(o.ev("BARS").values()), ["<281hp 696sp 444st> "], "and onto the bar")
    # aboard a ship
    eq(o.ev('sbo.promptHead("[Mail](120hull --dir ANCHOR --wind 452, 1210) ship info")'), "[Mail](120hull --dir ANCHOR --wind 452, 1210)", "a ship's prompt")
    eq(o.ev('sbo.promptHead("Roarke (the bold) waves.")'), None, "brackets in game text")
    o.lua("BARS = {}; GAG = 0; deleteLine = function() GAG = GAG + 1 end; isPrompt = function() return true end")
    o.feed("[Mail](120hull --dir ANCHOR --wind 452, 1210) ")
    eq(len(list(o.ev("BARS").values())), 1, "the ship prompt goes to the bar")
    eq(o.ev("GAG"), 1, "and off the game text")


@test
def quest_target_colours():
    o = Oven(before='''gmcp = { char = { quests = { q52 = { goals = { { phase_number = 1, room_target = 10733 } } } } } }
      roomExists = function() return true end; getRoomName = function(id) return ({ [10733] = "The Entrance to Rune Prison", [77] = "The Edible Loaf" })[id] end
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne of Rune" end
      searchRoom = function(n) if n:lower():find("edible loaf") then return { ["77"] = "The Edible Loaf" } end return {} end''')
    o.lua('''sbo.quests = { ["52"] = { name = "Jail Time", total = 1, done = 0, phases = { { n = 1, text = "Journey to The Entrance to Rune Prison", area = "Towne of Rune" } } },
                            ["1547"] = { name = "War and Peace", total = 1, done = 0, phases = { { n = 1, text = "Journey to The Edible Loaf", area = "Towne of Rune" } } } }
      color_table.pale_green = { 152, 251, 152 }; color_table.orange = { 255, 165, 0 }''')
    exact = "\n".join(o.ev('sbo.questCardHtml("52", sbo.quests["52"])')[0].values())
    guess = "\n".join(o.ev('sbo.questCardHtml("1547", sbo.quests["1547"])')[0].values())
    # (the palette's gain colour for the game's own room, its warning colour for a guess)
    assert "rgb(40,255,80)\">The Entrance to Rune Prison" in exact, exact
    assert "rgb(255,145,0)\">The Edible Loaf" in guess, guess


@test
def mob_formation():
    lines = open(fixture("mob_formation.txt"), encoding="utf-8").read().rstrip("\n").split("\n")
    o = Oven()
    r = o.sbo.format("item", "jan", o.L.table_from(lines), 100)
    text = ["".join(seg[j][2] for j in range(1, len(seg) + 1)) for seg in (r[i] for i in range(1, len(r) + 1))]
    para = [t for t in text if "janitors who work" in t or "workload" in t]
    assert not any("[" in t or "Formation" in t for t in para), f"formation run into the description: {para}"
    grid = [t for t in text if t.startswith("[")]
    eq(len(grid), 5, "the grid, row by row")
    assert grid[0].split() [:3] == ["[------------]", "[vagabond", "]"], grid[0]
    assert any("formation of 2" in t and "Box Formation" in t for t in text), text


@test
def bar_from_gmcp():
    o = Oven()
    o.lua('''sbo.cfg.bar = true; sbo.cfg.maxes = { hp = 300, sp = 700, st = 460 }
      sbo.bar = { rawEcho = function(self, h) BAR = h end }
      sbo.lastPromptText = "[Mail]<291hp 696sp 457st>"
      gmcp.char = { vitals = { hp = 120, sp = 650, st = 400 } }
      sbo.drawBar()''')
    plain = __import__("re").sub("<[^>]+>", "", o.ev("BAR") or "")
    assert "120/300" in plain and "291/300" not in plain, f"HP from GMCP, not the prompt: {plain}"
    assert "Mail" in o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()") and "Mail" not in plain, "the prompt's Mail flag: up on the top bar"
    o.lua('gmcp.char.vitals.hp = 80; handlers["gmcp.char.vitals"]()')
    plain = __import__("re").sub("<[^>]+>", "", o.ev("BAR") or "")
    assert " 80" in plain, f"redrawn when vitals change, no prompt needed: {plain}"


@test
def quest_shop_captures_links_and_filters_affordable_upgrades():
    o = Oven()
    o.lua("""
      local function item(name, itemType)
        sbo.remember({name=name, type=itemType, level=20, affects={{"ar-torso","10"}}, worn="on the body"})
      end
      item("a breastplate with its full name", "armor")
      item("an expensive cuirass", "armor")
      item("a utility box", "container")
      SAYS, SENT = {}, {}
      send = function(cmd) SENT[#SENT + 1] = cmd; sbo.onSend(nil, cmd) end
      sbo.lastStatusPrompt = "<100hp 100sp 100st>"
      gmcp = {room={info={num="200"}}, char={worth={qp=500}}}
      sbo.cfg.window = false
      sbo.cfg.promptPattern = "<%d+hp"
      sbo.learnStart = function(entries) QUEUE = entries end
      sbo.cfg.helpWindow = true
      sbo.command("quest shop sync")
      assert(SENT[1] == "help 2428" and sbo.cap.kind == "help")
      assert(not sbo.cap.gag, "keep the original clickable help in the main console")
    """)
    o.feed("[2428 ] LIST OF QUEST ITEMS", "NAME", "Available from First Seller",
           "a breastplate with its 300 qp", "an expensive cuirass 501 qp", "a utility box 200 qp",
           "Available from Second Seller", "a breastplate with its 250 qp", "SEE ALSO:",
           "<100hp 100sp 100st>")
    o.lua("""
      assert(sbo.cap == nil, "the prompt has finished the text capture")
      for _, hash in ipairs({"aa11", "bb22", "cc33", "aa11"}) do
        mxp = {send = {href = "check eqlookup " .. hash}}
        handlers["mxp.send"]()
      end
      for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end
      for id, timer in pairs(timers) do if timer[1] == 0.4 then timers[id] = nil; timer[2]() end end
      assert(#QUEUE == 3 and QUEUE[1].cmd == "check eqlookup aa11")
      local catalog = sbo.questShopCatalog()
      assert(#catalog.rows == 4 and catalog.rows[4].hash == "aa11")
      sbo.questShopRememberLink("aa11", "a breastplate with its full name")
      local plate = sbo.items["a breastplate with its full name"]
      assert(sbo.questCostText(plate) == "300 QP from First Seller · 250 QP from Second Seller")
      assert(sbo.questCostText({name = "a directly identified item", questPrice = "1,200"}) == "1,200 QP")
      sbo.viewOut = function(rows) OUT = rows end
      sbo.showUpgradeDetails(plate.name)
      local details = table.concat(sbo.segsToDecho(OUT), "\\n")
      assert(details:find("250 QP from Second Seller", 1, true))
      sbo.upgradeStock = function() return {wearing={{name="equipped"}}} end
      sbo.rawUpgradeRows = function(metric)
        local function upgrade(name)
          return {item=sbo.items[name], old={value=5, location="torso"}, value=15, delta=10, wearable=true, unknown={}}
        end
        return metric == "ar" and {upgrade("a breastplate with its full name"), upgrade("an expensive cuirass")} or {}
      end
      sbo.viewOut = function(rows) OUT = rows end
      sbo.command('quest shop affordable upgrades type armor seller "second seller" attr ar-*')
      assert(#OUT == 4 and OUT[3][3][2] == "a breastplate with its full name")
      assert(OUT[3][1][2]:match("250") and OUT[4][1][2]:find("(+10)",1,true))
      sbo.command("quest shop affordable upgrades")
      assert(#OUT == 6, "both sellers are shown, the 501-QP cuirass is omitted")
      sbo.command("quest shop find utility box")
      assert(OUT[3][3][2] == "a utility box")
    """)


@test
def quest_times_uses_active_deadlines_and_request_reply():
    o = Oven()
    o.lua("""
      sbo.cfg.window = false
      sbo.viewOut = function(rows) OUT = rows end
      sbo.quests = {["2"] = {name="later", deadline=os.time()+120},
        ["1"] = {name="soon", deadline=os.time()+60}, ["3"] = {name="old", active=false}}
    """)
    o.block(["You are unburdened by any timer and may request a new quest."])
    o.lua("""
      sbo.command("quest times")
      assert(OUT[2][2][2] == "ready")
      assert(OUT[3][1][2]:find("#1 soon",1,true) and OUT[4][1][2]:find("#2 later",1,true))
      assert(#OUT == 4)
    """)


@test
def shop_and_quest_id_like_look():
    o = Oven()
    for cmd, kind in [("sh id 9", "item"), ("shop identify 3", "item"), ("quest id 2", "item"), ("q id 2", "item"), ("que ident 12", "item"),
                      ("sh li", "shop"), ("shop list", "shop"), ("quest info", "quest"), ("quest request", "quest")]:
        eq(o.ev("function(c) return (sbo.classify(c)) end")(cmd), kind, cmd)
    # the reply: the shopkeeper's two lines, then the item - laid out like a look, its name the title
    lines = ["You ask the trainer of neophytes for a description of one of her wares.", "The trainer of neophytes tells you:",
      "Item 'a pair of cleric's leggings' is type armor, alignment 0, made of bronze (in (new) condition),[EQDB]",
      "has keywords 'pair clerics leggings', equipped on the legs.",
      "This item weighs 0 stones and 25 pebbles, and is valued at 29,800 gold. {Cat. 5}",
      "Armor resistance is 23.", "Affects sp-regen by 10."]
    o.L.globals().IL = o.L.table_from(lines)
    text = o.ev("""(function() local raw = {} for _, l in ipairs(IL) do raw[#raw+1] = l end local l = sbo.format('item', '9', raw, 100)
      local s = {} for _, r in ipairs(l) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end)()""")
    assert "a pair of cleric's leggings" in text.split("\n")[0] and "Armor" in text and "sp-regen" in text, text
    assert "You ask the trainer" not in text and "tells you:" not in text, "the shop's boilerplate goes: " + text
    lines[-1] = "Lord Agrippa tells you, 'I can sell you this item for 1,200 questpoints.'"
    o.L.globals().IL = o.L.table_from(lines)
    price = o.ev("sbo.parseItem(IL).questPrice")
    eq(price, "1,200", "questpoint price is parsed from the questmaster's quote")
    o.lua('sbo.onSend(nil, "q id 2"); assert(sbo.cap.kind == "item")')
    assert o.ev("sbo.belongs(sbo.cap, IL[#IL])"), "the price quote belongs to the item reply"
    # an artifact replica the shop doesn't stock now: "Level 241 item '…'", chatter before, a line after
    lines = ["'Keep in mind, thessse artifactsss are no more than replicasss.' a cobra blacksmith says to you.",
      "You ask a cobra blacksmith for a description of one of his wares.", "A cobra blacksmith tells you:",
      "Level 241 item 'an oval energy belt' is type jewelry, with keywords '_21517_2000000101795037597",
      "  oval pure energy belt shimmering translucent piece'", "and is equipped around the waist.",
      "*This item may be repaired 4 times.", "The air around this unique belt seems to actually be writhing in pain.", "",
      "+++ an oval energy belt will, each time a nexus is opened, detect that", "fact and alert its wearer to that fact.",
      "This item is beyond your power to identify further.", "A cobra blacksmith tells you 'An oval energy belt is currently unavailable.'"]
    o.L.globals().IL = o.L.table_from(lines)
    text = o.ev("""(function() local raw = {} for _, l in ipairs(IL) do raw[#raw+1] = l end local l = sbo.format('item', '17', raw, 100)
      local s = {} for _, r in ipairs(l) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end)()""")
    head = text.split("\n")[0]
    assert "an oval energy belt" in head and "241" in text and "around the waist" in text, text
    bonus = text[text.index("+++"):]
    assert "beyond your power" not in bonus and "unavailable" not in bonus, "the bonus ends where it ends: " + bonus


@test
def a_move_is_not_a_containers_contents():
    o = Oven()
    def run(move):
        o.lua("""sbo.cfg.window = true; ADDED = 0; sbo.viewAdd = function() ADDED = ADDED + 1 end
          CARRIED = 0; sbo.updateCarried = function() CARRIED = CARRIED + 1 end
          gmcp.room = { info = { num = '206864' } }
          sbo.start('contents', 'safe', 'look in safe')
          sbo.cap.plain = { '  Large bay windows afford a view into the hallway to the north, where',
            '     A tiny imp stands inside a glass bottle, silently pounding on the walls.' }
          sbo.cap.decho = { '', '' }""")
        if move: o.lua("gmcp.room.info.num = '206886'")
        o.lua("sbo.finish('prompt'); runTimers()")
        return o.ev("ADDED"), o.ev("CARRIED")
    eq(run(True), (0, 0), "sw, then look in safe: the room's description isn't the safe's contents")
    eq(run(False), (1, 1), "without a move: laid out as before")


@test
def marks_on_quest_panel():
    o = Oven()
    eq(o.ev("function(c) return (sbo.classify(c)) end")("mark info bravery"), "markinfo", "mark info")
    eq(o.ev("function(c) return (sbo.classify(c)) end")("mark list"), None, "mark list: not")
    lines = ["[Bravery                   ] - Levels  60 - 100", "Visit the statued guard of the Proving Grounds. ",
      "  Grants 35-50 practices. Grants 250,000 experience. ", "  * Located in 'Ogre Village', Alyria",
      "  * Located in 'Irda Isle', Alyria", "", "  Restrictions:", "  Bravery must be attempted while alive."]
    # the reply's lines belong to it - the header too (it looks like a channel line: "[Judgment   ] ...")
    o.lua("sbo.start('markinfo', 'bravery', 'mark info bravery')")
    eq([bool(o.ev("function(l) return sbo.belongs(sbo.cap, l) end")(l)) for l in lines[:4]], [True] * 4, "the reply is the mark's")
    eq(bool(o.ev("function(l) return sbo.belongs(sbo.cap, l) end")("[CLAN] Cobb: 'welcome back'")), False, "a channel line isn't")
    o.lua("sbo.cap = nil")
    o.L.globals().ML = o.L.table_from(lines)
    o.lua("""SENTQ = nil; sbo.inGame = function() return true end
      sbo.quietly = function(cmd, kind, fn) SENTQ = cmd .. '|' .. kind; local t = {} for _, l in ipairs(ML) do t[#t+1] = l end fn(t) end
      RAN = nil; sbo.mapRun = function(w) RAN = w end""")
    o.lua("sbo.command('quest mark bravery')")
    eq(o.ev("SENTQ"), "mark info bravery|markinfo", "asked quietly")
    Mk = "sbo.cfg.markPins.bravery"
    eq((o.ev(Mk + ".lo"), o.ev(Mk + ".hi"), o.ev("#" + Mk + ".located"), o.ev(Mk + ".restrict[1]")),
       (60, 100, 2, "Bravery must be attempted while alive."), "read")
    eq(o.ev(Mk + ".hint[1]"), "Visit the statued guard of the Proving Grounds.", "the hint")
    # on the panel: its card, title count
    text = o.ev("(function() local t = {} for j = 1, 20 do local w = WIDGETS['ovenQuestLine1_' .. j] if w then t[#t+1] = tostring(w.html) end end return table.concat(t, '\\n') end)()")
    for want in ["Mark", "Bravery", "60-100", "Proving Grounds", "Ogre Village", "Irda Isle", "35-50", "practices", "250,000", "while alive", "take it off"]:
        assert want in text, (want, text)
    assert "Marks" in (o.ev("WIDGETS['ovenQuestTitle'].html") or ""), o.ev("WIDGETS['ovenQuestTitle'].html")
    o.lua("""
      function CHECKBOX(step)
        local _, _, actions = sbo.markCardHtml("mark:bravery", sbo.cfg.markPins.bravery)
        for i, action in pairs(actions) do
          if action.markStep == step then return WIDGETS["ovenQuestCheck1_" .. i].html end
        end
      end
    """)
    ogre, irda = "location:ogre village, alyria", "location:irda isle, alyria"
    check = o.ev("CHECKBOX")
    assert "☐" in check(ogre) and "☐" in check(irda)
    o.lua("sbo.characterName = 'softbuns'")
    toggle = o.ev("function(step) sbo.questAct({mark = 'bravery', toggle = step}) end")
    toggle(irda)
    assert "☐" in check(ogre) and "☑" in check(irda)
    o.lua("sbo.markPinData(sbo.markParse(ML))")
    assert "☑" in check(irda), "refreshing the mark preserves the check"
    o.lua("sbo.characterName = 'another'; sbo.drawQuestTracker()")
    assert "☐" in check(irda), "progress is per character"
    o.lua("sbo.characterName = 'softbuns'")
    toggle(irda)
    assert "☐" in check(irda)
    o.lua("""
      local mark = {name="Example", quest=123, hint={"Walkthrough"}, located={{area="Rune"}}}
      sbo.quests["123"] = {phases={
        {n=1, text="A rather long first phase that wraps across multiple lines onto the same checkbox."},
        {n=2, text="A second phase"}
      }}
      local _, _, actions = sbo.markCardHtml("mark:example", mark, 30)
      local checks = {}
      for _, action in pairs(actions) do
        if action.markStep then checks[#checks+1] = action.markStep end
      end
      table.sort(checks)
      assert(table.concat(checks, ",") == "phase:1,phase:2")
    """)
    # go ▸ on a place walks there; ✕ takes it off
    o.lua("sbo.questAct({ mark = 'bravery', go = 'Irda Isle' })")
    eq(o.ev("RAN"), "Irda Isle", "go ▸")
    o.lua("sbo.questAct({ mark = 'bravery', fold = true })")
    assert "Proving Grounds" not in str(o.ev("WIDGETS['ovenQuestLine1_2'].html") or "") or not o.ev("WIDGETS['ovenQuestLine1_2'].shown")
    # a tutorial mark: the quest that grants it
    tut = o.ev("""(function() local m = sbo.markParse({ "[Minimalism                ] - Levels  61 - 120", "  * Granted by quest #3276",
      "  To begin this tutorial, QUEST UNDERTAKE 3276" }) return m.quest .. '|' .. m.hint[1] end)()""")
    eq(tut, "3276|To begin this tutorial, QUEST UNDERTAKE 3276", "tutorial mark")
    o.lua("sbo.command('quest unmark brav')")
    eq(o.ev("next(sbo.cfg.markPins)"), None, "unmarked")


@test
def cirrhosis_mark_tracks_collected_and_given_per_character():
    o = Oven()
    o.lua("""
      sbo.characterName = 'softbuns'
      sbo.markPinData({name = 'Cirrhosis', lo = 241, hi = 241,
        located = {{area = 'Gilvery', plane = 'Alyria'}}})
      local drinks = {}
      for _, stop in ipairs(sbo.cirrhosisStops) do
        for _, drink in ipairs(stop[3]) do
          assert(not drinks[drink[1]], drink[1])
          drinks[drink[1]] = true
        end
      end
      local expected = 'beer white-wine local-specialty whisky vodka champagne red-wine brandy ale benedictine-wine firebreather aquavit mead elvish-wine dark-ale blood-alcohol icewine rum schnapps absinthe frambiose rose-wine cordial chardonnay unusual-liquid bordeaux sherry'
      for liquid in expected:gmatch('%S+') do assert(drinks[liquid], liquid); drinks[liquid] = nil end
      assert(not next(drinks))

      local function card()
        return sbo.markCardHtml('mark:cirrhosis', sbo.cfg.markPins.cirrhosis)
      end
      local lines, _, actions = card()
      local toggleRow, nextPage, stopLink
      for i, action in pairs(actions) do
        if action.gotStep == 'got:beer' and action.markStep == 'given:beer' then toggleRow = i end
        if action.cirrhosisPage == 2 then nextPage = action end
        if action.go == '348850' then stopLink = action end
      end
      assert(toggleRow and nextPage and stopLink)
      assert(WIDGETS['ovenQuestGot1_' .. toggleRow].shown)
      assert(WIDGETS['ovenQuestCheck1_' .. toggleRow].shown)
      sbo.mapRun = function(destination) assert(destination == '348850') end
      sbo.questAct(stopLink)
      sbo.questAct({mark = 'cirrhosis', toggle = 'got:beer'})
      assert(table.concat((card()), ' '):find('0/27 given · 1 ready', 1, true))
      sbo.questAct({mark = 'cirrhosis', toggle = 'given:beer'})
      assert(table.concat((card()), ' '):find('1/27 given · 0 ready', 1, true))
      sbo.questAct(nextPage)
      assert(table.concat((card()), ' '):find('stop 2/16', 1, true))
      sbo.characterName = 'another'
      assert(not sbo.markChecked('cirrhosis', 'got:beer'))
      sbo.characterName = 'softbuns'
      sbo.questAct({mark = 'cirrhosis', toggle = 'got:beer'})
      assert(not sbo.markChecked('cirrhosis', 'given:beer'))
    """)


@test
def levelling_log():
    o = Oven()
    o.lua("""sbo.cfg.char = { class = 'monk' }
      gmcp.char = { status = { level = 18, totallevel = 78 } }""")
    o.feed("You gain 10 hit points, 5 spell points, 9 stamina, and 12 practices!",
           "Due to your experiences, you have earned a 1 point increase in courage.",
           "You have become more learned at 'cure poison' (9%).",
           "You have gained 1 new proficiency: second attack",
           "Your maximum 'strength' has been adjusted from 20 to 22.",
           "A gnome barbarian has been slain!")
    o.lua("runTimers()")
    r = o.ev("sbo.dbRow('SELECT * FROM levels ORDER BY id DESC LIMIT 1')")
    eq((r.kind, r["class"], r.level, r.total, r.hp, r.sp, r.st, r.pracs), ("level", "monk", 18, 78, 10, 5, 9, 12), "the level and what it gave")
    eq((r.attrs, r.skills, r.learned, r.maxes), ("courage +1", "cure poison 9%", "second attack", "strength 20→22"), "and what came with it")
    # a class change
    o.feed("'Softbuns, you are now a Barbarian!' Lord Vashir exclaims.")
    o.lua("runTimers()")
    r = o.ev("sbo.dbRow('SELECT * FROM levels ORDER BY id DESC LIMIT 1')")
    eq((r.kind, r["class"]), ("class", "barbarian"), "now a barbarian")
    text = o.ev("(function() local s = {} for _, row in ipairs(sbo.levelLines(100)) do for _, g in ipairs(row) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end)()")
    assert "+10 hp +5 sp +9 st +12 pr" in text and "better at cure poison 9%" in text and "now a barbarian" in text, text
    assert "★ attribute gains: 1" in text and "(courage)" in text, text
    assert any(l.startswith("★ ") and "monk 18" in l for l in text.split("\n")), "the level with it starred"


@test
def scc_multiclass():
    o = Oven()
    # a monk 60, now a barbarian 45 (knowledge 22, vitality 18): score says SCC 79 - the parts added, capped
    o.lua("""sbo.cfg.char = { class = 'barbarian', level = 45, path = { 'monk', 'barbarian' },
      stats = { knowledge = { cur = 22, max = 22 }, vitality = { cur = 18, max = 19 } } }""")
    scc, cap, raw = o.ev("function() local a, b, c = sbo.sccFor() return a, b, c end")()
    eq((round(raw, 1), cap, scc), (96.7, 79, 79), "78.2 + 18.5, capped at 65 + 7 × 2")


@test
def one_palette():
    # no colour outside the palette: hex codes and "<r,g,b>" only in the helpers and the panels' frames
    import re as _re
    src = open(os.path.join(ROOT, "src", "Oven.lua"), encoding="utf-8").read()
    frame = {"#333", "#333333", "#555", "#555555", "#2a2a2a", "#8a7430"}
    # (a colour code sits in a string or a style: after a quote, a space or a colon - not Lua's #list)
    hexes = [h for h in _re.findall(r"(?<=[\"':])\s*#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b", src) if h.strip().lower() not in frame and h.strip().lower() != "#c0c0c0"]
    rgbs = _re.findall(r'"<\d{1,3},\d{1,3},\d{1,3}>', src)
    eq((hexes, rgbs), ([], []), "every colour from the palette")
    o = Oven()
    eq((o.ev("sbo.hex('title')"), o.ev("sbo.drgb('title')")), ("#ffc800", "<255,200,0>"), "a role's RGB")


@test
def levelling_import():
    o = Oven()
    rec = """===== 2026-11-15 20:58:10 | cmd= | room=1
@gmcp char.status = {["level"]=9,["totallevel"]=69}
You gain 10 hit points, 5 spell points, 9 stamina, and 12 practices!
You have become more learned at 'parry' (2%).
===== 2026-11-15 20:58:11 | cmd= | room=1
@gmcp char.status = {["level"]=10,["totallevel"]=70}
===== 2026-11-15 21:08:00 | cmd= | room=1
You gain 10 hit points, 5 spell points, 9 stamina, and 12 practices!
You have gained 1 new proficiency: second attack
===== 2026-11-15 21:08:01 | cmd= | room=1
@gmcp char.status = {["level"]=11,["totallevel"]=71}
"""
    open(o.home + "/oven_record.txt", "w").write(rec)
    o.lua("SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end; sbo.cfg.char = { class = 'barbarian' }; sbo.command('log levels import')")
    assert "2 level-ups found in your recordings, 2 added" in o.ev("SAYS[#SAYS]"), o.ev("SAYS[#SAYS]")
    rows = o.ev("sbo.dbRows('SELECT level, total, skills, learned FROM levels ORDER BY t')")
    got = [(r.level, r.total, r.skills, r.learned) for r in rows.values()]
    eq(got, [(10, 70, "parry 2%", ""), (11, 71, "", "second attack")], "the level GMCP said next, and what came with it")
    o.lua("sbo.command('log levels import')")
    assert "0 added" in o.ev("SAYS[#SAYS]"), "not twice"


@test
def tabs_stay_put():
    o = Oven()
    o.lua("""sbo.cfg.window = true; sbo.cfg.tabs = true; sbo.createWindow(); sbo.tabShow('chat')
      sbo.lastUserCmdAt = -1000""")
    # something Oven shows by itself: the Inspector gets it, the Chat tab stays in front, the Inspector marked
    o.lua("sbo.viewOut({ { { 'white', 'a looked-at item' } } }, {})")
    eq(o.ev("sbo.tabOn"), "chat", "not taken away from Chat")
    assert o.ev("sbo.tabNew.view"), "the Inspector marked as new"
    # something you just asked for: it comes to the front
    o.lua("sbo.lastUserCmdAt = os.clock and (getEpoch and getEpoch() or os.clock()) or 0; sbo.viewOut({ { { 'white', 'your eq' } } }, {})")
    eq(o.ev("sbo.tabOn"), "view", "what you asked for comes forward")


@test
def formation_chat():
    o = Oven()
    for line, want in [("Roarke tells the formation 'like... wtf lol'", ("Formation", "Roarke", "like... wtf lol")),
                       ("You tell the formation 'yoy yoy'", ("Formation", "you", "yoy yoy"))]:
        got = o.ev("function(l) return sbo.chatFind(l) end")(line)
        eq(tuple(got) if isinstance(got, tuple) else got, want, line)


@test
def class_plan():
    o = Oven()
    # the redundancy rule, against the game's own analyses
    for counts, units in [("{ monk = 1, priest = 1 }", 1), ("{ monk = 2 }", 2), ("{ monk = 3 }", 5), ("{ monk = 4 }", 9),
                          ("{ monk = 2, priest = 1 }", 3), ("{ monk = 1, priest = 1, druid = 1 }", 2)]:
        eq(o.ev("sbo.classUnits(%s)" % counts), units, counts)
    sk = o.ev("sbo.classPathSkills({ 'monk', 'monk', 'priest' })")
    eq((sk["cure light"].skp, sk["mace"].skp, sk["kick"].skp, sk["hand to hand"].skp), (45, 36, 24, 0), "spells 15 a unit, proficiencies 12, hand to hand none")
    assert "sahuagin" not in list(o.ev("sbo.classPathRaces({ 'monk', 'priest' })").values()), "a sahuagin can't be monk then priest"
    o.lua("""sbo.cfg.char = { class = 'monk', race = 'sahuagin', path = { 'monk' } }
      sbo.viewOut = function(out, links) OUT, LINKS = out, links end
      sbo.classPlan('')""")
    text = o.ev("(function() local s = {} for _, r in ipairs(OUT) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end)()")
    lines = [l for l in text.split("\n") if l.startswith("  ") and not l.strip().startswith("class")]
    assert lines[0].split()[0] == "monk" and "+1410" in lines[0], lines[0]
    assert "not sahuagin" in next(l for l in lines if l.split()[0] == "priest"), "priest last, marked"
    o.lua("sbo.classPlan('mo pri')")
    text = o.ev("(function() local s = {} for _, r in ipairs(OUT) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end)()")
    assert "Class path: monk → priest" in text and "not sahuagin" in text and "Only from priest" in text, text
    # SCC (help 1613), at level 60 in each: a monk with knowledge 22 and vitality 17 is 77.7, capped at 72 (what score said)
    o.lua("sbo.cfg.char.stats = { knowledge = { cur = 22 }, vitality = { cur = 17 }, wisdom = { cur = 14 }, courage = { cur = 14 }, personality = { cur = 9 } }")
    scc, cap, raw = o.ev("function() return sbo.classPathScc({ 'monk' }) end")()
    eq((round(raw, 1), cap, scc), (77.7, 72, 72), "monk alone")
    scc, cap, raw = o.ev("function() return sbo.classPathScc({ 'monk', 'priest' }) end")()
    eq((round(raw, 2), cap, scc), (138.7, 79, 79), "monk, priest: the two added (what the game does), capped")
    eq((o.ev("sbo.classPathToken({ 'monk', 'priest' })"), o.ev("sbo.classPathToken({ 'monk', 'wizard' })"), o.ev("sbo.classPathToken({ 'monk', 'monk' })")),
       (False, True, True), "two mages, or monk again: a token")
    o.lua("sbo.classPlan('monk wizard')")
    text = o.ev("(function() local s = {} for _, r in ipairs(OUT) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = '\\n' end return table.concat(s) end)()")
    assert "needs a greater token" in text and "250 black tourmalines" in text and "SCC:" in text, text
    # what a level gives (help experience): a monk with max vitality 19, knowledge 21, wisdom 16, as a first class:
    # hp 4*19/13 = 5.8 - 1, sp 4*21/12*2 = 14 - 1, st 4*19/11 = 6.9 - 1, practices 4*16/5 + 2.5 + 1 = 16.3 - 1
    o.lua("sbo.cfg.char.stats = { knowledge = { cur = 22, max = 21 }, vitality = { cur = 17, max = 19 }, wisdom = { cur = 14, max = 16 }, courage = { cur = 14, max = 16 }, personality = { cur = 9, max = 14 } }")
    hp, sp, st, pr = o.ev("function() return sbo.classLevelGains('monk', 1, true) end")()
    eq((round(hp, 2), round(sp, 2), round(st, 2), round(pr, 2)), (5.0, 13.0, 5.91, 15.3), "monk, a first class (hp at its minimum 5)")
    hp, sp, st, pr = o.ev("function() return sbo.classLevelGains('paladin', 2, false) end")()
    eq((round(hp, 2), round(sp, 2)), (9.69, 5.0), "paladin second: fighter hp ×2, sp ×0.8 (at the minimum)")


@test
def class_plan_exact_analysis():
    o = Oven()
    with open(o.home + "/oven_samples.txt", "w") as f:
        f.write("""===== 2026-12-07 18:48:15 | kind=skills | cmd=skill analyze psi psi psi psi
  8 float 135skp When casting float, grants 27 air-res
  35 telekinetic shield 135skp When casting telekinetic shield, increases ar by 16
  40 word of recall 135skp (no bonuses from class redundancy)
A total of 3 skills and spells.
----- with colour codes
===== end
""")
    o.lua(r"""
      sbo.viewOut = function(out)
        local text = {}
        for _, row in ipairs(out) do
          for _, cell in ipairs(row) do text[#text+1] = cell[2] end
          text[#text+1] = '\n'
        end
        OUT = table.concat(text)
      end
      sbo.inGame = function() return true end
      sbo.quietly = function(cmd, kind, cb)
        SENT, CALLS, REPLY = cmd, (CALLS or 0) + 1, cb
      end
      sbo.classPlan('psi psi psi psionic')
    """)
    out = o.ev("OUT")
    assert "increases ar by 16" in out and "grants 27 air-res" in out
    assert "+135" in next(line for line in out.splitlines() if "increases ar by 16" in line)
    assert o.ev("CALLS") is None
    o.lua("sbo.classPlan('psi psi'); sbo.classPlan('psionic psi')")
    out = o.ev("OUT")
    assert "Effect unverified" in out and "increases ar by" not in out
    eq(o.ev("CALLS"), 1, "exact path requested only once")
    eq(o.ev("SENT"), "skill analyze psionic psionic", "asks for the requested path")
    o.lua("REPLY({ '1 telekinetic shield 30skp When casting telekinetic shield, increases ar by 3', 'A total of 2 skills and spells.' })")
    assert "Effect unverified" in o.ev("OUT")
    o.lua("""sbo.start('skills', '', 'skill analyze psi psi')
      sbo.cap.plain = { '1 telekinetic shield 30skp When casting telekinetic shield, increases ar by 3', 'A total of 1 skills and spells.' }
      sbo.cap.decho = sbo.cap.plain
      sbo.finish('prompt')
      sbo.classPlan('psi psi')
    """)
    assert "increases ar by 3" in o.ev("OUT") and "increases ar by 16" not in o.ev("OUT")
    with open(o.home + "/oven_classes.txt") as f:
        assert "===== analyze psionic psionic |" in f.read()


@test
def class_learn():
    o = Oven()
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c; sbo.onSend(nil, c) end
      SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      gmcp.char = { status = { state = 'playing' } }; sbo.lastStatusPrompt = '<281hp 696sp 457st>'
      sbo.userIdle = function() return true end
      sbo.cfg.char = { class = 'monk' }
      sbo.cfg.classGroups = { monk = 'mage', mage = 'mage', priest = 'cleric', cleric = 'cleric' }
      local q = sbo.quietly; sbo.quietly = function(c, k, fn) QFN = fn; return q(c, k, fn) end""")
    q, total = o.ev("function() return sbo.classLearnQueue() end")()
    eq(list(q.values()), ["monk monk", "priest priest", "monk monk monk", "monk priest", "monk monk monk monk",
        "monk monk priest", "monk priest druid", "priest monk", "monk monk skillsummary"], "each class doubled, and the checks")
    o.lua("sbo.command('class learn')")
    eq(o.ev("SENT[#SENT]"), "skills analyze monk monk", "asked quietly")
    o.lua("QFN({ 'Skills analyzed for: monk/monk', '  kick  ...' }); sbo.quietNext = nil; sbo.cap = nil; runTimers()")
    text = open(o.home + "/oven_classes.txt").read()
    assert "===== analyze monk monk |" in text and "Skills analyzed for" in text, text
    # typing stops it; running it again skips what's saved
    o.lua("sbo.onSend(nil, 'look')")
    eq(o.ev("sbo.classFetch"), None, "stopped when you typed")
    q, total = o.ev("function() return sbo.classLearnQueue() end")()
    eq(list(q.values())[0], "priest priest", "carries on where it stopped")


@test
def score_tail_tidy():
    o = Oven()
    o.lua("sbo.quests['3390'] = { name = 'Cooking Adventurers' }")
    lines = ["Player Information for: Softbuns", "  Hours Played:      107        Age:            15 years (Born 9/17/1504) [Created: In Antiquity]",
      "  Class Level:        60        Total Level:    60", "  Class:           monk         Alignment:      42 (+neutral)",
      "  Hit Points:        426/426    Practices:      122", "  Strength:           13/20     Vitality:       17/19",
      "  Race:               sahuagin  Gender:         non-sexual",
      "* If CPKed, your hoard would be valued at 67,668 gp.", "* You are carrying 13 items weighing 11 stones and 50 pebbles.",
      "* The next phase of quest #3390 is: Phase 10: Keep cooking for players until you obtain the mark of spaghetti-and-pesto.",
      "* The next phase of quest #3519 is: Phase 1: Locate and deliver a brick of cream cheese to the janitor."]
    o.L.globals().SL = o.L.table_from(lines)
    out = o.lua("""local raw = {} for _, l in ipairs(SL) do raw[#raw+1] = l end local l = sbo.format('score', '', raw, 100)
      local s = {} for _, r in ipairs(l) do for _, g in ipairs(r) do s[#s+1] = tostring(g[2]) end s[#s+1] = "\\n" end return table.concat(s)""")
    # (the quests aren't shown - the quest panel has them - nor the game's lines about them)
    assert "Quests" not in out and "#3390" not in out and "The next phase" not in out, out
    assert "13 items · 11 st 50 pb" in out and "67,668 gp" in out, out
    # what's left, as its own section
    assert "▸ Character" in out and "Played   107 hours" in out and "Born     9/17/1504" in out, out


@test
def run_cost_by_length():
    # a long run (Rune → Sigil, ~535 rooms) isn't as cheap as a short one: the 2-second worm ride beats it
    o = Oven()
    o.lua("""POS = { [1] = { map = 'Alyria', x = 684, y = 760 }, [2] = { map = 'Alyria', x = 435, y = 1226 }, [3] = { map = 'Alyria', x = 700, y = 770 } }
      sbo.worldPos = function(r) return POS[r] end""")
    eq(o.ev("sbo.runCost(1, 3)"), 25, "a short run: as before")
    long = o.ev("sbo.runCost(1, 2)")
    assert long > o.ev("sbo.TRAVEL_COST + sbo.TRIP_FREE_EXTRA") + 100, long
    eq(o.ev("sbo.tripGoldMargin()"), 0, "no gold margin by default")
    o.lua('sbo.command("config go.goldmargin 60")')
    eq(o.ev("sbo.tripGoldMargin()"), 60, "set")
    eq(o.ev("sbo.runCost(1, 99)"), 25, "unknown place: as before")


@test
def run_ends_worked_out():
    # a run not made yet: where it ends worked out from what the signposts say they stand by
    o = Oven()
    o.lua("""getAreaTable = function() return {} end; roomExists = function() return true end; getRoomArea = function() return 1 end
      for room, sign in pairs({ [1001] = 'a weatherbeaten signpost outside the Tower of Art', [1002] = 'a weatherbeaten signpost near the Tower of Art',
          [1003] = 'a weatherbeaten signpost outside the Inn of the Twin Moons', [1004] = "a weatherbeaten signpost outside Sigil's north gate",
          [1005] = "a weatherbeaten signpost outside Sigil's south gate" }) do
        sbo.dbx("INSERT INTO signposts (room, sign, dests, exact, last) VALUES (%s, %s, '', 1, 0)", room, sign)
      end""")
    eq(o.ev("sbo.runEndGuess('towerofart')"), 1001, "the one outside it, not the one near it")
    eq(o.ev("sbo.runEndGuess('twinmoons')"), 1003, "the name later in what it says")
    eq(o.ev("sbo.runEndGuess('sigil')"), None, "two gates, no town to go by: not guessed")
    eq(o.ev("sbo.runEndGuess('gilvery')"), None, "no signpost says it")
    # The verified walk to the intermediate signpost stays a distinct leg.
    o.lua("""LEG = nil; sbo.legStart = function(leg) LEG = leg end; sbo.recallToAsk = function() return false end
      sbo.planTrip = function() return { legs = { { kind = 'wild', from = 1, to = 2, cost = 1 }, { kind = 'wild', from = 2, to = 3, cost = 1 }, { kind = 'run', from = 3, to = 4 } }, cost = 3 } end
      sbo.mapRoom = 1; sbo.trip = { targets = { 9 }, used = {}, legs = 0 }; sbo.tripContinue()""")
    eq((o.ev("LEG.kind"), o.ev("LEG.to")), ("wild", 2), "follow the verified leg to the intermediate signpost")


@test
def trips_dont_loop():
    # what went round in circles in Atlantis (recorded 2026-11-25): a step the game refused, clan gohall refused
    # cross-zone, an old wait starting the trip again, the same room planned from over and over
    o = Oven()
    o.lua("""MAPSTUB({ [18745] = { w = 18744, s = 18744 }, [18744] = { n = 18745, e = 18746 }, [18746] = {} })
      getRoomArea = function() return 1 end; getRoomAreaName = function() return 'Atlantis' end; getRoomName = function(id) return 'room ' .. id end
      LOCKED = {}; lockExit = function(r, d, on) LOCKED[r .. d] = on end
      SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; centerview = function() end
      sbo.mapRoom = 18745; gmcp.room = { info = { num = '18745', wilds = 'false', zone = 'Atlantis' } }""")
    # a step the game refuses in a place: locked on the map, the trip planned again
    o.lua("CONT = 0; sbo.trip = { targets = { 18746 }, used = {}, legs = 0 }; TC = sbo.tripContinue; sbo.tripContinue = function() CONT = CONT + 1 end; sbo.walk = { dirs = { 'w' }, path = { 18744 }, step = 1 }; sbo.wrongDir('w'); runTimers()")
    eq((o.ev("LOCKED['18745w']"), o.ev("CONT")), (True, 1), "locked, and planned again")
    o.lua("sbo.tripContinue = TC")
    # clan gohall refused cross-zone: not planned from that zone again, and the trip goes on without it
    o.lua("""sbo.cfg.clanHall = 999; sbo.trip = { targets = { 18746 }, used = {}, legs = 0 }; sbo.recallPending = { from = 18745 }
      CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.gohallRefused(); runTimers()""")
    eq((o.ev("sbo.trip.used.clan"), o.ev("sbo.cfg.clanCrossZone['Atlantis']"), o.ev("CONT")), (True, True, 1), "remembered, on without it")
    o.lua("sbo.tripContinue = TC; P = sbo.planTrip(18745, { 18746 }, {})")
    assert "clan" not in [l.kind for l in o.ev("P.legs").values()], "not from this zone"
    # an old wait (a leg that's over) doesn't start the trip again
    o.lua("""sbo.trip = { targets = { 18746 }, used = {}, legs = 0 }; CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.legStart({ kind = 'clan', from = 18745, to = 999 }, sbo.trip); OLD = sbo.recallPending.done
      sbo.legStart({ kind = 'step', cmd = 'n', from = 18744, to = 18745 }, sbo.trip); OLD()""")
    eq(o.ev("CONT"), 0, "an old leg's wait goes nowhere")
    o.lua("sbo.tripContinue = TC; sbo.dirWalk = nil")
    # planned from the same room again and again: stopped, said why
    o.lua("""LOGS = {}; sbo.log = function(m) LOGS[#LOGS+1] = m end; sbo.legStart = function() end
      sbo.trip = { targets = { 18746 }, used = {}, legs = 0 }
      for i = 1, 4 do if sbo.trip then sbo.tripContinue() end end""")
    eq(o.ev("sbo.trip"), None, "stopped")
    assert any("keeps coming back" in l for l in o.ev("LOGS").values()), list(o.ev("LOGS").values())


@test
def clan_gohall_no_hall_clears_cached_landing_and_replans():
    o = Oven()
    o.lua("""
      sbo.cfg.clanHall, sbo.mapRoom = 999, 10
      local f = assert(io.open(getMudletHomeDir() .. "/oven_record.txt", "w"))
      f:write("===== saved | cmd=clan gohall | room=999")
      f:close()
      sbo.trip = { targets = {500}, used = {}, legs = 0, rest = {at = 999} }
      CONT = 0
      sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.sendOwn = function(cmd) assert(cmd == 'clan gohall') end
      sbo.legStart({kind='clan', from=10, to=999}, sbo.trip)
    """)
    o.feed("Your clan doesn't have a clan hall.")
    o.lua("""
      assert(sbo.cfg.clanHall == false and not sbo.recallPending and not sbo.trip.rest)
      sbo.clanHallImport()
      assert(sbo.cfg.clanHall == false and not sbo.clanHallLink())
      runTimers()
      assert(CONT == 1 and sbo.trip.used.clan)
      gmcp.room = {info={home={type='clanhall'}}}
      sbo.clanHallNoteSend('clan gohall')
      sbo.clanHallNoteRoom(1001)
      assert(sbo.cfg.clanHall == 1001)
    """)


@test
def aardwolf_prompt():
    # Aardwolf's prompt, "[*Daily Blessing*] [889/889hp 1037/1328mn 982/990mv 0qt 6tnl] >": recognised as a prompt
    # there (not Materia Magica's <...>), its pools and their maximums on the bar, quest time and tnl at the end
    o = Oven()
    o.lua("""getConnectionInfo = function() return 'aardmud.org', 4000, true end
      sbo.cfg.bar = true; sbo.showBar(true)
      gmcp.char = { vitals = { hp = 889, mana = 1037, moves = 982 } }""")
    P = "[*Daily Blessing*] [889/889hp 1037/1328mn 982/990mv 0qt 6tnl] > "
    o.L.globals().P = P
    eq(o.ev("P:match(sbo.promptPattern()) ~= nil"), True, "a prompt, on Aardwolf")
    eq(o.ev("('<1245hp 1313sp 600st>'):match(sbo.promptPattern()) ~= nil"), False, "Materia Magica's isn't, there")
    pp = o.ev("sbo.parsePrompt(P)")
    eq([(v[1], v[2]) for v in pp.vals.values()], [("hp", 889), ("mn", 1037), ("mv", 982), ("tnl", 6)], "the pools")
    eq((pp.questTime, list(pp.tags.values()), pp.rest), (0, ["*Daily Blessing*"], ""), "quest time, the tag, no '>'")
    o.lua("sbo.lastPromptText = P; sbo.lastPromptDecho = P; sbo.drawBar()")
    import re
    bar = re.sub(r"<[^>]+>", "", o.ev("WIDGETS['ovenPromptBarLabel'].html"))
    assert "HP" in bar and "889/889" in bar and "MN" in bar and "1037/1328" in bar and "982/990" in bar, bar
    # Materia Magica: as before
    o.lua("getConnectionInfo = function() return 'materiamagica.com', 4000, true end")
    eq(o.ev("sbo.promptPattern()"), o.ev("sbo.MM_PROMPT"), "Materia Magica's own")


@test
def spots_named_for_the_bar():
    # a spot of a leg, named: in a place, the place; at a signpost, what it says; else near the nearest town; else the
    # road's own name (recorded 2026-11-27: "The South Road → The North Road" meant nothing)
    o = Oven()
    o.lua("""sbo.worldPos = function(id) return ({ [2000001] = { map = 'Alyria', x = 10, y = 10 }, [2000002] = { map = 'Alyria', x = 30, y = 12 },
        [2000003] = { map = 'Alyria', x = 300, y = 300 } })[id] end
      sbo.worldTowns = function() return { { map = 'Alyria', x = 33, y = 14, name = 'Sigil' } } end
      roomExists = function(id) return true end; getRoomName = function(id) return id == 2000003 and 'The North Road' or 'The South Road' end
      sbo.signAt = function(id) if id == 2000001 then return { sign = "a weatherbeaten signpost outside Sigil's south gate", looked = true } end end""")
    eq(o.ev("sbo.spotName(2000001)"), "Sigil's south gate (sign)", "a signpost: what it says")
    eq(o.ev("sbo.spotName(2000002)"), "near Sigil", "near a town")
    eq(o.ev("sbo.spotName(2000003)"), "The North Road", "nothing near: the road")
    o.lua("LG = { kind = 'run', from = 2000001, to = 2000002 }")
    eq(o.ev("sbo.legShort(LG)"), "Sigil's south gate (sign) → near Sigil", "the leg")


@test
def realty_where_is_exit_first():
    # a realty inside its town, the town onto the wilds: in the realty, the way out leading into the town - where is
    # exit FIRST, the game's path walked; in the town, out to the wilds by the gate planned (not where is exit)
    o = Oven()
    o.lua("""-- realty 1-2 (area 5), town 3-5 (area 2), the wilds 100-104 (area 1)
      local E = { [1] = { e = 2 }, [2] = { w = 1, s = 3 }, [3] = { n = 2, e = 4 }, [4] = { w = 3, e = 5 }, [5] = { w = 4, e = 100 },
        [100] = { w = 5, e = 101 }, [101] = { w = 100, e = 102 }, [102] = { w = 101, e = 103 }, [103] = { w = 102, e = 104 }, [104] = { w = 103 } }
      MAPSTUB(E)
      local AREA = {}
      for id in pairs(E) do AREA[id] = id <= 2 and 5 or (id <= 5 and 2 or 1) end
      getRoomArea = function(id) return AREA[tonumber(id)] end
      getRoomAreaName = function(a) return ({ [5] = 'Sigil Realty', [2] = 'Sigil', [1] = 'Alyria' })[a] end
      getRoomName = function(id) return 'room ' .. id end
      sbo.wildAreas = { [1] = true }; centerview = function() end
      SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end
      QCMD = nil; sbo.quietly = function(cmd, kind, fn) QCMD = cmd; QFN = fn end
      sbo.recallToAsk = function() return false end
      sbo.mapRoom = 1; gmcp.room = { info = { num = '1', wilds = 'false' } }
      sbo.trip = { targets = { 104 }, used = {}, legs = 0 }; sbo.tripContinue()""")
    eq(o.ev("QCMD"), "where is exit", "in the realty: where is exit first")
    o.lua("QCMD = nil; QFN({ 'You sense that exit may be located e, s.' })")
    eq(list(o.ev("SENT").values()), ["e"], "the game's path, walked")
    o.lua("""sbo.mapRoom = 2; gmcp.room.info = { num = '2', wilds = 'false' }; sbo.mapRoomId = function() return sbo.mapRoom end; sbo.onRoom()
      sbo.mapRoom = 3; gmcp.room.info = { num = '3', wilds = 'false' }; sbo.onRoom(); runTimers()""")
    eq(o.ev("QCMD"), None, "in the town: no where is exit - out by the gate planned")
    assert "e" in list(o.ev("SENT").values())[2:], list(o.ev("SENT").values())

    o.lua("""QCMD, SENT, sbo.walk, sbo.dirWalk = nil, {}, nil, nil
      roomLocked = function() return false end
      hasExitLock = function() return false end
      sbo.mapRoom = 1; gmcp.room.info = {num="1", wilds="false"}
      local plan = sbo.routeSnapshotDecode("route 0.8 0 0|Walk 1 3 2 0 0.8 0 0 - 2:65 3:73", {}, 1, {3})
      assert(plan and plan.mapped)
      sbo.tripStart({3}, nil, nil, nil, nil, plan)
      assert(QCMD == nil and SENT[1] == "e")
    """)


@test
def in_a_town_a_trip_asks_where_is_first():
    # Rune 1-4 (area 2): the plan walks to 4, the Ebongate's shop - a feature of the town's where is list
    o = Oven()
    o.lua("""
      local E = { [1] = { e = 2 }, [2] = { w = 1, e = 3 }, [3] = { w = 2, e = 4 }, [4] = { w = 3 } }
      MAPSTUB(E)
      getRoomArea = function() return 2 end
      getRoomAreaName = function() return 'Towne of Rune' end
      getRoomName = function(id) return 'room ' .. id end
      centerview = function() end
      sbo.dbx("INSERT INTO where_rooms (area, feature, room, start, dirs, t) VALUES ('Towne of Rune', 'sigil-underground', 4, 1, 'e, e, e', 1)")
      SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end
      QCMD = nil; sbo.quietly = function(cmd, kind, fn) QCMD = cmd; QFN = fn end
      sbo.recallToAsk = function() return false end
      sbo.mapRoom = 1; gmcp.room = { info = { num = '1', wilds = 'false', zone = 'Towne of Rune' } }
      sbo.trip = { targets = { 4 }, used = {}, legs = 0 }; sbo.tripContinue()""")
    eq(o.ev("QCMD"), "where is sigil-underground", "where is first, in town")
    o.lua("QFN({ 'You sense that sigil-underground may be located e, e, e.' })")
    eq(o.ev("SENT[1]"), "e", "the game's path, walked")


@test
def the_ebongate_is_learned_and_taken():
    o = Oven()
    o.lua("""
      MAPSTUB({ [111125] = {}, [81227] = {} })
      getRoomArea = function(id) return id == 81227 and 18 or 2 end
      getRoomAreaName = function(a) return a == 18 and 'Cogworks City' or 'Towne of Rune' end
      sbo.dbx("INSERT OR REPLACE INTO shops (room, name) VALUES (111125, 'Passage Through the Ebongate')")
      sbo.dbx("INSERT INTO shop_items (room, no, item, cost) VALUES (111125, 1, 'Passage between the Sigil Underground and t', 45000)")
      -- bought by you: where it put you is learned, for that shop
      sbo.mapRoom = 111125
      sbo.onSend(nil, "sh bu 1")
      sbo.mapRoom = 81227
      sbo.ebongateLine("A Gnomish Travel attendant takes your payment and hands you passage between the Sigil Underground and the Surface.")
      LINKS = {}
      for _, L in ipairs(sbo.travelLinks()) do if L.instant then LINKS[#LINKS + 1] = L end end
      local edges = sbo.tripEdges(1, 81227, {})
      RIDE = nil
      for _, e in ipairs(edges) do if e.link and e.link.instant then RIDE = e end end
    """)
    eq(o.ev("#LINKS"), 1)
    eq(o.ev("LINKS[1].dest"), "Cogworks City")
    eq(o.ev("RIDE and RIDE.to"), 81227, "a ride the planner can take")


@test
def boat_water_is_learned_from_the_mini_map():
    o = Oven()
    o.lua("""
      sbo.cfg.world = { offsets = { ["Sigil Underground"] = 0 } }
      sbo.worldFileFor = function() return { file = "sigilug.bmp" } end
      -- a road (x = 5) through a lake: the mini-map around you at 5,5 - deep water (blue) west of the road, the
      -- shallows (cyan, the same "~") east of it, joined to the deep water at the top row
      local DEEP, SHALLOW = { 0, 0, 255 }, { 0, 255, 255 }
      local rows = {}
      for y = 0, 8 do
        local t, cols = "", {}
        for x = 1, 9 do
          t = t .. ((x == 5 and y > 0) and (y == 4 and "@" or "#") or "~")
          cols[x] = (x < 5) and DEEP or SHALLOW
        end
        rows[#rows + 1] = { text = t, cols = cols }
      end
      sbo.mmLookNote("Sigil Underground", 5, 5, rows, 0, 2300)
      ROAD = sbo.roadSet[3 * 2300 + 5] == true
      -- refused: west into the lake from 5,5
      sbo.isWildRoom = function() return true end
      sbo.worldPos = function(id) return { map = "Sigil Underground", x = id % 2300, y = math.floor(id / 2300) } end
      sbo.vesselNote(5 * 2300 + 5, "w")
      WEST, FAR_WEST, EAST = sbo.vesselSet[5 * 2300 + 4] == true, sbo.vesselSet[2 * 2300 + 1] == true, sbo.vesselSet[5 * 2300 + 7] == true
      ON_ROAD = sbo.vesselSet[5 * 2300 + 5] == true
    """)
    assert o.ev("ROAD"), "the road is kept"
    assert o.ev("WEST") and o.ev("FAR_WEST"), "the lake the game refused, all of it joined to the step"
    assert not o.ev("EAST"), "the shallows across the road: another colour of '~', not filled though they touch"
    assert not o.ev("ON_ROAD")
    assert o.ev("sbo.mmRowLike('      //~~~::~~   ~')"), "a mini-map row with gaps: its colours are read too"
    assert not o.ev("sbo.mmRowLike('You need a sailing vessel to go there.')")
    assert not o.ev("sbo.mmRowLike('<3016hp 2257sp 1250st>')")


@test
def a_water_colour_the_game_refused_is_left_out_everywhere_until_you_stand_in_it():
    o = Oven()
    o.lua("""
      sbo.cfg.world = { offsets = { ["Sigil Underground"] = 0 } }
      sbo.worldFileFor = function() return { file = "sigilug.bmp" } end
      sbo.isWildRoom = function() return true end
      sbo.worldPos = function(id) return { map = "Sigil Underground", x = id % 2300, y = math.floor(id / 2300) } end
      local function cell(x, y) return y * 2300 + x end
      -- the lazy river: cyan shallows you wade (stood in), grey-white water between them; another grey-white
      -- stretch far down the river, not joined to the first
      sbo.mmLooks[cell(10, 10)] = "~ 0,255,255"
      sbo.mmLooks[cell(11, 10)] = "~ 218,218,218"
      sbo.mmLooks[cell(60, 40)] = "~ 218,218,218"
      sbo.mmLooks[cell(61, 40)] = "~ 218,218,218"
      sbo.mmLooks[cell(70, 40)] = "~"
      sbo.mmLooks[cell(80, 40)] = "~ 0,255,255"
      sbo.mmLoaded = true
      sbo.dbx("CREATE TABLE IF NOT EXISTS wild_open (room INTEGER PRIMARY KEY, t INTEGER, stood INTEGER)")
      sbo.dbx("INSERT INTO wild_open (room, t, stood) VALUES (%s, 1, 1)", cell(10, 10))
      sbo.rockOpenCells = function() return {}, 0, { [cell(10, 10)] = true } end
      -- refused: east from the shallows into the grey-white
      sbo.vesselNote(cell(10, 10), "e")
      REFUSED, FAR, FAR2 = sbo.vesselSet[cell(11, 10)] == true, sbo.vesselSet[cell(60, 40)] == true, sbo.vesselSet[cell(61, 40)] == true
      SHALLOW, OTHER_SHALLOW, NO_COLOUR = sbo.vesselSet[cell(10, 10)] == true, sbo.vesselSet[cell(80, 40)] == true, sbo.vesselSet[cell(70, 40)] == true
      -- newly seen on the mini-map: grey-white west of you at 100,100
      sbo.mmLookNote("Sigil Underground", 100, 100, { { text = "~@~", cols = { { 218, 218, 218 }, { 0, 255, 255 }, { 0, 255, 255 } } },
        { text = "   ", cols = {} }, { text = "   ", cols = {} } }, 0, 2300)
      SEEN = sbo.vesselSet[cell(99, 100)] == true
    """)
    assert o.ev("REFUSED"), "the cell the game refused"
    assert o.ev("FAR") and o.ev("FAR2"), "every cell of the refused colour, though not joined to it"
    assert not o.ev("SHALLOW") and not o.ev("OTHER_SHALLOW"), "the colour you've stood in stays open"
    assert not o.ev("NO_COLOUR"), "a '~' drawn without a colour could be either: not judged"
    assert o.ev("SEEN"), "one seen later on the mini-map, of that colour, is left out too"
    eq(o.ev("sbo.vesselLooks({ [10 * 2300 + 10] = true, [40 * 2300 + 60] = true }, 0)['~ 218,218,218']"), None,
       "once you've stood in a cell of the colour it isn't sailing water")


@test
def at_a_signpost_a_run_your_way_beats_walking_on():
    o = Oven()
    o.lua("""
      sbo.isWildRoom = function(id) return id >= 1000000 end
      sbo.worldPos = function(id) return { map = "Sigil Underground", x = (id - 1000000) % 2300, y = math.floor((id - 1000000) / 2300) } end
      local function cell(x, y) return 1000000 + y * 2300 + x end
      SIGN, TUNNEL, BACK = cell(100, 100), cell(150, 125), cell(60, 100)
      sbo.signposts = function() return { { room = SIGN, dests = { tunnel = true, home = true } } } end
      sbo.runData = function() return { ends = { home = BACK }, endsFrom = {} } end
      sbo.runEndGuess = function(name) return name == "tunnel" and TUNNEL or nil end
      local plan = { legs = { { kind = "wild", from = SIGN, to = TUNNEL }, { kind = "step", from = TUNNEL, to = 5, cmd = "e" } } }
      LEG = sbo.tripSignpostRun(SIGN, plan, { used = {} })
      local away = { legs = { { kind = "wild", from = SIGN, to = cell(100, 160) } } }
      AWAY = sbo.tripSignpostRun(SIGN, away, { used = {} })
      -- a short walk, then a step through a portal far across the map: judged by the short walk's end
      local portal = { legs = { { kind = "wild", from = SIGN, to = cell(108, 100) },
        { kind = "step", from = cell(108, 100), to = cell(150, 126), cmd = "enter portal" },
        { kind = "step", from = cell(150, 126), to = 5, cmd = "n" } } }
      PORTAL = sbo.tripSignpostRun(SIGN, portal, { used = {} })
    """)
    eq(o.ev("LEG and LEG.name"), "tunnel", "the run toward the tunnel, its end guessed")
    eq(o.ev("LEG.to"), o.ev("TUNNEL"))
    assert not o.ev("AWAY"), "no run that heads your way: walked on"
    assert not o.ev("PORTAL"), "the walk is 8 cells to a portal: no run off toward where the portal goes"


@test
def a_tunnel_through_a_place_is_a_way_between_two_parts_of_the_wilds():
    o = Oven()
    o.lua("""
      -- An Unreinforced Tunnel: in by its east door, down, west, up and out by its west door
      MAPSTUB({ [700] = { d = 701 }, [701] = { u = 700, w = 702 }, [702] = { e = 701, u = 703 }, [703] = { d = 702 } })
      getRoomArea = function(id) return (id >= 700 and id <= 703) and 226 or 1 end
      sbo.worldPos = function(id) if id > 17000000 then return { map = "Sigil Underground", x = (id - 17000000) % 2300, y = 5 } end end
      sbo.roamDbReady()
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, out, map, x, y, t) VALUES (17000020, 700, 'w', 'e', 'Sigil Underground', 20, 5, 1)")
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, out, map, x, y, t) VALUES (17000010, 703, 'w', 'e', 'Sigil Underground', 10, 5, 2)")
      PASSES = sbo.placePassages("Sigil Underground", {})
      WEST = nil
      for _, p in ipairs(PASSES) do if p.from == 17000020 then WEST = table.concat(p.dirs, " ") end end
      AVOIDED = #sbo.placePassages("Sigil Underground", { ["wild:17000020:17000010"] = true })
      -- walked: its rooms too, not stopped at the first door as a walk of the wilds is
      sbo.walkDirs = function(dirs, done) sbo.dirWalk = { dirs = dirs } end
      sbo.legStart({ kind = "wild", from = 17000020, to = 17000010, dirs = { "w", "d", "w", "u", "e" }, long = true, pass = true }, { used = {} })
      INSIDE = sbo.dirWalk.wildOnly
    """)
    eq(o.ev("#PASSES"), 2, "both ways through")
    eq(o.ev("WEST"), "w d w u e", "in by the east door, across, out by the west one")
    eq(o.ev("AVOIDED"), 1, "a way through that failed isn't offered again")
    assert not o.ev("INSIDE"), "a walk through a place goes on inside it"


@test
def in_the_sigil_underground_stamina_is_planned_at_the_herbs_rate():
    o = Oven()
    o.lua("""
      sbo.stNow = function() return 200 end
      sbo.stMax = function() return 3000 end
      sbo.mounted = function() return false end
      sbo.stLevitating = function() return false end
      sbo.stWalkInPerRoom = function() return 4 end
      sbo.stPassive = { [sbo.characterName or "x"] = 5 }
      sbo.stNoRegenHere = function() return false end
      INFO = { num = "80534", coord = { name = "Sigil Underground" } }
      sbo.gmcpGet = function(k) if k == "room.info" then return INFO end end
      INSIDE = sbo.routeRecovery()
      INFO = { num = "10", coord = { name = "Alyria" } }
      ELSEWHERE = sbo.routeRecovery()
    """)
    eq(o.ev("INSIDE.herbRate"), o.ev("sbo.ST_HERB_RATE"), "in a place of the Underground too: its herbs' rate")
    eq(o.ev("INSIDE.restRate"), o.ev("sbo.ST_HERB_RATE"))
    assert not o.ev("ELSEWHERE.herbRate"), "elsewhere: resting, as before"


@test
def short_of_stamina_by_a_door_in_the_underground_it_sleeps_inside_not_herbs():
    o = Oven()
    o.lua("""
      MAPSTUB({ [80534] = {} })
      getRoomName = function(id) return id == 80534 and "A Palace Of Piles" or nil end
      getRoomArea = function(id) return id == 80534 and 300 or nil end
      sbo.roamDbReady()
      sbo.inGame = function() return true end
      -- (every timer due: run, until none are left - or 200 rounds)
      function ADVANCE()
        for _ = 1, 200 do
          local id, timer = next(timers)
          if not id then return end
          timers[id] = nil
          timer[2]()
        end
      end
      HERE = 15005834 + 1248 * 2300 + 1409
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, out, map, x, y, t) VALUES (%s, 80534, 'ne', 'sw', 'Sigil Underground', 1409, 1248, 1)", HERE)
      sbo.cfg.world = { offsets = { ["Sigil Underground"] = 15005834 } }
      sbo.isWildRoom = function(id) return id > 15000000 end
      sbo.worldPos = function(id) local c = id - 15005834; return { map = "Sigil Underground", x = c % 2300, y = math.floor(c / 2300) } end
      ROOM, ST = HERE, 200
      sbo.currentRoom = function() return ROOM end
      sbo.stNow = function() return ST end
      sbo.stMax = function() return 3000 end
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd
        if cmd == "ne" then ROOM = 80534 elseif cmd == "sw" then ROOM = HERE end end
      sbo.herbalEat = function() SENT[#SENT + 1] = "HERBS" end
      DONE = false
      sbo.stRest(1000, function() DONE = true end, "before the walk")
      local realNow = sbo.stNow
      sbo.stNow = function() if SENT[#SENT] == "sleep" then ST = 1200 end return ST end
      ADVANCE()
    """)
    eq(o.ev("table.concat(SENT, ',')"), "ne,sleep,wake,sw", "in by the door, sleep, wake, back out - no refresh")
    assert o.ev("DONE"), "and on with the walk from where it was"
    assert o.ev("ROOM == HERE")


@test
def a_room_that_kills_you_seconds_after_you_walk_in_is_locked_as_a_death_trap():
    o = Oven()
    o.lua("""
      MAPSTUB({[23006] = {n = 23143}, [23143] = {}, [2000021003] = {}, [500] = {e = 501}, [501] = {}})
      getRoomName = function(id) return ({[23006] = "Mighty Spire", [23143] = "Tumbling Down The Mighty Spire"})[id] end
      LOCKED = {}
      lockRoom = function(id, on) LOCKED[id] = on end
      roomLocked = function(id) return LOCKED[id] == true end
      function AT(id, exits)
        sbo.mapRoom = id
        gmcp.room = { info = {num = tostring(id), wilds = "false", exits = exits or {}} }
        sbo.wayRoom()
      end
      AT(23006, {n = 23143}); AT(23143, {})
    """)
    # (the death void comes with no exit from the spire)
    o.feed("                      SPLAT", "Your disembodied soul rises from your ravaged corpse.")
    o.lua("AT(2000021003, {})")
    assert o.ev("LOCKED[23143] == true"), "the room you fell into is locked on the map"
    assert not o.ev("LOCKED[23006]"), "not the room you walked in from"
    eq([r["room"] for r in o.rows("SELECT room FROM death_traps")], [23143])
    # dying in a fight, or long after walking in, isn't a trap
    o.lua("""
      AT(500, {e = 501}); AT(501, {})
      sbo.fighting = function() return true end
    """)
    o.feed("Your disembodied soul rises from your ravaged corpse.")
    assert not o.ev("LOCKED[501]"), "a fight killed you there, not the room"
    o.lua("sbo.fighting = function() return false end; sbo.roomTrail[#sbo.roomTrail].at = sbo.roomTrail[#sbo.roomTrail].at - 60")
    o.feed("Your disembodied soul rises from your ravaged corpse.")
    assert not o.ev("LOCKED[501]"), "a minute in the room: something else killed you"


@test
def a_refused_guessed_way_out_of_a_place_makes_its_gate_a_way_in_only():
    o = Oven()
    o.lua("""
      MAPSTUB({[18745] = {n = 18746}, [18746] = {s = 18745}})
      getRoomName = function(id) return id == 18745 and "The Temple of Nadazar" or nil end
      sbo.isWildRoom = function(id) return id > 1000000 end
      sbo.entrancesOut()
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (12351179, 18745, 'e', 'Alyrian Underworld', 1645, 1019, 1)")
      sbo.mapRoom = 18745
      sbo.trip = { used = {}, targets = {12426873} }
      SAID = {}
      sbo.notifyWalk = function() end
      sbo.tripContinue = function() end
    """)
    eq(o.ev("sbo.allGates()[1].out"), "w", "the way back from the step in, guessed")
    o.lua("sbo.wrongDir('w')")
    eq(o.rows("SELECT out FROM entrances")[0]["out"], "none")
    assert o.ev("sbo.trip.used[sbo.exitUseKey(18745, 'w')]"), "this trip plans without it"
    assert o.ev("sbo.allGates()[1].out == nil"), "the gate is a way in only now"
    eq(o.ev("sbo.allGates()[1].cmd"), "e", "still a way in")


@test
def the_underground_is_priced_by_annwns_colours_as_walked():
    o = Oven()
    o.lua("""
      sbo.annwnHex = function(x, y) return x < 10 and "808080" or "00ffff" end
      sbo.terrainCosts = function()
        return { ["gravel road"] = { avg = 1, n = 9 }, ["slippery floor"] = { avg = 3, n = 9 }, underwater = { avg = 10, n = 9 } }, {}
      end
      for _ = 1, 3 do sbo.annwnTerrainNote(1, 1, "gravel road", true) end
      sbo.annwnTerrainNote(2, 1, "slippery floor", true)
      sbo.annwnTerrainNote(20, 1, "underwater", true)
    """)
    eq(o.ev("sbo.annwnCost('808080', sbo.terrainCosts())"), 1.5, "grey: 3 rooms of road, 1 of slippery floor")
    eq(o.ev("sbo.annwnCost('00ffff', sbo.terrainCosts())"), 10)
    assert o.ev("sbo.annwnRoad('808080')") and not o.ev("sbo.annwnRoad('00ffff')")
    assert o.ev("sbo.annwnCost('ffffff', sbo.terrainCosts()) == nil"), "a colour not walked yet: not known"


@test
def an_items_game_links_stay_clickable_in_ovens_layout():
    o = Oven()
    o.lua("""
      local raw = {
        "You focus your powers of observation on a tightly-rolled scroll:",
        "Item 'a tightly-rolled scroll' is type parchment, alignment 0, made of paper (in (new) condition),[Study][LTB]",
        "has keywords 'magic map scroll tadamir'.",
        "This item weighs 0 stones and 1 pebbles, and is valued at 50 gold. {Cat. 1}",
        "This level 6 item has the attributes: no-save",
      }
      local cap = {}
      sbo.capMxpNote(cap, { text = "Study", actions = { "send([[study scroll]])" }, hints = { "study it" } })
      sbo.capMxpNote(cap, { text = "LTB", actions = { "send([[ltb scroll]])" } })
      sbo.capMxpNote(cap, { text = "Appraise", actions = { "send([[appraise scroll]])" } })
      sbo.capMxpNote(cap, { text = "Bad", actions = { "os.execute([[rm]])" } })
      SENT = {}
      send = function(c) SENT[#SENT + 1] = c end
      sbo.renderMxp = cap.mxp
      LINES = sbo.format("item", "scroll", raw, 80)
      sbo.renderMxp = nil
      FOUND = {}
      for _, segs in ipairs(LINES) do
        for _, seg in ipairs(segs) do
          if seg.action then FOUND[#FOUND + 1] = seg[2]; seg.action() end
        end
      end
    """)
    eq(list(o.ev("FOUND").values()), ["Study", "LTB", "[Appraise]"], "the flags in place, the other link on a line of its own; an unsafe one dropped")
    eq(list(o.ev("SENT").values()), ["study scroll", "ltb scroll", "appraise scroll"])


@test
def an_archons_points_to_advance_are_its_to_level_in_the_bar():
    o = Oven()
    o.lua("""
      sbo.cfg.char = {}
      sbo.live = {}
      gmcp.char = { status = { tnl = 0, level = 241 } }
      sbo.onGmcpStatus()
    """)
    raw = ["Player Information for: Tester the Archon",
           "  Class Level:        241       Total Level:    241",
           "* You have 29,407 archon points and need 1,642 to advance."]
    o.L.globals().RAW = o.L.table_from(raw)
    o.lua("sbo.updateMaxes(RAW)")
    eq(o.ev("sbo.cfg.char.tnl"), 1642, "score's archon points to advance")
    o.lua("gmcp.char.status.tnl = 0; sbo.onGmcpStatus()")
    eq(o.ev("sbo.cfg.char.tnl"), 1642, "the status's 0 doesn't wipe it")
    o.feed("You receive 42 archon points.")
    eq(o.ev("sbo.cfg.char.tnl"), 1600, "archon points count it down")
    o.feed("You receive 2,704 experience points.")
    eq(o.ev("sbo.cfg.char.tnl"), 1600, "experience isn't archon points")
    o.lua("OUT = sbo.formatters.score(RAW, 100)")
    rows = ["".join(str(seg[2]) for seg in row.values()) for row in o.ev("OUT").values()]
    assert any("1,642 archon points to level 242" in r for r in rows), rows


@test
def cooking_tracks_which_listed_npcs_have_had_the_index_cards_meal():
    o = Oven()
    page = ["[2688 ] CUISINE", "DESCRIPTION",
            "There are certain NPCs in the world that can possibly grant you a culinary",
            "mark if you give them a cooked meal.  They are as follows: ", " ",
            "a busy bartender - Genauras", "Urkfet, the bartender - Tellerium", "Flam - Towne of Rune",
            "Hungry Harmook -Towne of Decara", "", "SEE ALSO:", " [2605] food - gain unique benefits from your meals"]
    o.L.globals().PAGE = o.L.table_from(page)
    o.lua("sbo.noteCookHelp(PAGE)")
    eq(o.ev("#sbo.cfg.cookNpcs"), 4, "the help page's NPCs")
    eq(o.ev("sbo.cfg.cookNpcs[4].area"), "Towne of Decara", "a dash without a space")
    o.lua("""sbo.cfg.carried = { inv = { "an index card containing a recipe for spaghetti and pesto (new)", "a loaf of bread" }, bags = {} }
             sbo.mapRoom = 10722""")
    o.feed("You give a token for Sigil passage to Ganuk.")
    eq(o.ev("sbo.dbRow('SELECT COUNT(*) AS n FROM cook_fed') and tonumber(sbo.dbRow('SELECT COUNT(*) AS n FROM cook_fed').n) or 0"), 0, "not a meal")
    o.feed("<3575hp 2174sp 2125st> You give a plate of spaghetti and pesto to Flam.")
    o.feed("You give a plate of spaghetti and pesto to Urkfet, the bartender.")
    o.feed("You give a plate of spaghetti and pesto to A busy bartender.")
    o.feed("You give a plate of spaghetti and pesto to Somebody.")
    eq(o.ev("tonumber(sbo.dbRow('SELECT COUNT(*) AS n FROM cook_fed WHERE npc = 1').n)"), 3, "three of the list")
    eq(o.ev("tonumber(sbo.dbRow('SELECT COUNT(*) AS n FROM cook_fed WHERE npc = 0').n)"), 1, "one other")
    o.lua("""SHOWN = {}
             sbo.viewOut = function(out) for _, row in ipairs(out) do local t = {} for _, seg in ipairs(row) do t[#t+1] = tostring(seg[2]) end SHOWN[#SHOWN+1] = table.concat(t) end end
             sbo.cookStatus("")""")
    shown = list(o.ev("SHOWN").values())
    text = "\n".join(shown)
    assert "spaghetti and pesto   3 of 4 fed" in text, text
    flam = [l for l in shown if l.strip().startswith("Flam")][0]
    assert "fed" in flam and "to feed" not in flam and "go" in flam, flam
    harmook = [l for l in shown if "Harmook" in l][0]
    assert "to feed" in harmook, harmook
    assert not any("you're here" in l for l in shown), "not on the map: no area is here"
    o.lua("""getAreaTable = function() return { ["Towne of Rune"] = 11, ["Tellerium"] = 50 } end
             getRoomArea = function(r) return r == 10722 and 11 or nil end
             roomExists = function(r) return r == 10722 end
             SHOWN = {}; sbo.cookStatus("")""")
    shown = list(o.ev("SHOWN").values())
    here = [l for l in shown if "you're here" in l]
    assert here == ["▸ Towne of Rune  ◂ you're here"], here
    first = next(i for i, l in enumerate(shown) if l.startswith("▸ "))
    last = max(i for i, l in enumerate(shown) if "go ▸" in l)
    assert all(l.strip() for l in shown[first:last + 1]), "no blank lines between areas"


@test
def cooking_puts_the_npcs_whose_race_likes_the_meal_first():
    # the record: a look at the soup says who favours it; a look at Flam says he's a dracon
    o = Oven()
    page = ["There are certain NPCs in the world that can possibly grant you a culinary",
            "mark if you give them a cooked meal.  They are as follows: ", " ",
            "Flam - Towne of Rune", "Urkfet, the bartender - Tellerium", "Grundel - Templeton", "Shady - Templeton",
            "Shroom - Towne of Decara", "Finn - A Hill Giant Refuge", "", "SEE ALSO:"]
    o.L.globals().PAGE = o.L.table_from(page)
    o.lua("""sbo.noteCookHelp(PAGE)
             sbo.cfg.carried = { inv = { "an index card containing a recipe for Winterroot soup (new)" }, bags = {} }""")
    o.feed("You focus your powers of observation on a tender turnip:",
           "Item 'a tender turnip' is type food, alignment 0, made of organic (in (fresh) condition),[Study][LTB]",
           "This food has the traits tuber.", "   Favored by: Dwarves, Minotaurs", "   Disliked by: Elves")
    eq(o.ev("sbo.cfg.cookLikes"), None, "an ingredient isn't the meal")
    o.feed("You focus your powers of observation on a pot of winterroot soup:",
           "Item 'a pot of winterroot soup' is type food, alignment 0, made of food (in (fresh) condition),[Study][LTB]",
           "This food has the traits vegetable prepared tuber.",
           "   Favored by: Humans, Dwarves, Minotaurs", "   Disliked by: Elves, Ogres, Fey, Sahuagins",
           "This large pot of soup has just come off the stove and is very hot.  It is a")
    eq(o.ev("table.concat(sbo.cfg.cookLikes['winterroot soup'].favored, ',')"), "humans,dwarves,minotaurs", "favoured")
    eq(o.ev("table.concat(sbo.cfg.cookLikes['winterroot soup'].disliked, ',')"), "elves,ogres,fey,sahuagins", "disliked")
    o.feed("Flam stands behind the bar of Flam's Steak House waiting patiently for your ",
           "He is a dracon approximately 5'1\" tall.", "You are 2 distance away from Flam and your attack range is 2.",
           "Flam is in good health.")
    eq(o.ev("sbo.npcRace('Flam')"), "dracon", "a look tells the race")
    o.feed("<3152hp 2357sp 2427st> She is a dwarf approximately 4'2\" tall.",
           "You are 1 distance away from Urkfet, the bartender and your attack range is 2.")
    o.feed("He is a minotaur approximately 6'9\" tall.", "You are 1 distance away from Grundel and your attack range is 2.")
    o.feed("He is an ogre approximately 9'1\" tall.", "You are 1 distance away from Shady and your attack range is 2.")
    o.feed("He is a human approximately 5'9\" tall.", "You are 1 distance away from Finn and your attack range is 2.")
    o.feed("He is a gnome approximately 4'2\" tall.", "Something else entirely.", "You are 1 distance away from Shroom and your attack range is 2.")
    eq(o.ev("sbo.npcRace('Shroom')"), None, "only the line straight after")
    eq(o.ev("sbo.raceInList('dwarf', {'dwarves'})"), True, "dwarf, dwarves")
    eq(o.ev("sbo.raceInList('fey', {'fey'})"), True, "fey")
    eq(o.ev("sbo.raceInList('dracon', {'humans', 'dwarves'})"), False, "not named")
    o.lua("""sbo.cookDbReady(); sbo.mapRoom = 10722
             sbo.dbx("INSERT INTO cook_fed (who, recipe, item, room, npc, t) VALUES ('finn', 'winterroot soup', 'a pot of winterroot soup', 0, 1, 1)")
             SHOWN = {}
             sbo.viewOut = function(out) for _, row in ipairs(out) do local t = {} for _, seg in ipairs(row) do t[#t+1] = tostring(seg[2]) end SHOWN[#SHOWN+1] = table.concat(t) end end
             sbo.cookStatus("")""")
    shown = list(o.ev("SHOWN").values())
    def at(text): return next(i for i, l in enumerate(shown) if text in l)
    assert at("likes it - humans, dwarves, minotaurs") < at("Urkfet") < at("no preference") < at("Flam ") \
        < at("race not known") < at("Shroom") < at("dislikes it") < at("Shady") < at("already fed") < at("Finn"), "\n".join(shown)
    assert at("Grundel") < at("no preference"), "Grundel likes it"
    assert "dracon" in shown[at("Flam ")], shown[at("Flam ")]
    assert "race ?" in shown[at("Shroom")], shown[at("Shroom")]
    assert shown[at("already fed")].startswith("── already fed ──"), "a section is a rule, not a row"


@test
def area_lists_are_by_map_then_nearest_first():
    o = Oven()
    o.lua("""
      local areas = { ["Towne of Rune"] = 1, ["Templeton"] = 2, ["Renn"] = 3, ["Vir"] = 4, ["Faceblight Forest"] = 5, ["Seelie Castle"] = 6, ["A Hill Giant Refuge"] = 7 }
      -- (Faceblight Forest: two rooms linked to nothing placed; Hill Giant Refuge: never been in, its door to Rune's street)
      local roomArea = { [10] = 1, [20] = 2, [30] = 3, [40] = 4, [50] = 5, [51] = 5, [60] = 6, [70] = 7, [71] = 7 }
      local exits = { [50] = { n = 51 }, [51] = { s = 50 }, [70] = { n = 71 }, [71] = { s = 70, out = 10 } }
      getAreaTable = function() return areas end
      getRoomArea = function(r) return roomArea[r] end
      roomExists = function(r) return roomArea[r] ~= nil end
      getRoomExits = function(r) return exits[r] or {} end
      getAreaRooms = function(id) local t = {} for r, a in pairs(roomArea) do if a == id then t[#t+1] = r end end table.sort(t) return t end
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y) VALUES (10, 'Alyria', 100, 100)")
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y) VALUES (20, 'Alyria', 900, 100)")
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y) VALUES (30, 'Sigil Underground', 130, 140)")
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y) VALUES (40, 'Alyrian Underworld', 400, 100)")
      sbo.dbx("INSERT OR REPLACE INTO room_xy (room, map, x, y) VALUES (60, 'Faerie Plane', 40, 50)")
      sbo.mapRoom = 20
    """)
    got = o.ev("""(function()
      local items = { { area = "Towne of Rune" }, { area = "Faceblight Forest", plane = "Sigil Underground" }, { area = "Seelie Castle" },
        { area = "Renn" }, { area = "Discord" }, { area = "Vir" }, { area = "Templeton" }, { area = "A Hill Giant Refuge" } }
      local r = {}
      for _, g in ipairs(sbo.areasByWorld(items)) do
        local names = {}
        for _, it in ipairs(g.items) do names[#names + 1] = it.area .. "=" .. tostring(it.distance) end
        r[#r + 1] = g.title .. ": " .. table.concat(names, ", ")
      end
      return table.concat(r, " | ")
    end)()""")
    eq(got, "Alyria: Templeton=0, Towne of Rune=800, A Hill Giant Refuge=800 | Alyria Underground: Vir=500"
       " | Sigil Underground: Renn=771, Faceblight Forest=nil | Faerie Plane: Seelie Castle=nil | where Oven can't place: Discord=nil",
       "the three maps in order, nearest first (the three share coordinates); another map's distance not told from Alyria")
    # sbo cook: headed by map, nearest first, with how far
    o.lua("""sbo.cfg.cookNpcs = { { name = "Flam", area = "Towne of Rune" }, { name = "Grundy", area = "Renn" }, { name = "Faltel", area = "Templeton" } }
      sbo.columns = function() return 120 end; OUT = {}; sbo.viewOut = function(out) OUT = out end
      sbo.cookStatus("")""")
    text = o.ev("""(function() local r={} for _,row in ipairs(OUT) do local s='' for _,seg in ipairs(row) do if type(seg)=='table' then s=s..tostring(seg[2]) end end r[#r+1]=s end return table.concat(r, string.char(10)) end)()""")
    lines = [l for l in text.split("\n") if l.startswith("═") or l.startswith("▸")]
    eq(lines[0].startswith("═ Alyria "), True, text)
    eq(lines[1].startswith("▸ Templeton"), True, text)
    eq("~800 rooms away" in lines[2] and lines[2].startswith("▸ Towne of Rune"), True, text)
    eq(lines[3].startswith("═ Sigil Underground"), True, text)
    eq(lines[4].startswith("▸ Renn") and "~771 rooms away" in lines[4], True, text)


@test
def cooks_go_link_finds_the_npc_by_name_in_its_own_area():
    o = Oven()
    o.lua("""
      local areas = { ["Towne of Rune"] = 1, ["Templeton"] = 2, ["A Hill Giant Refuge"] = 3 }
      local roomArea = { [10722] = 1, [73087] = 1, [47034] = 2, [99999] = 2, [345845] = 3 }
      local names = { [10722] = "Flam's Steak House", [73087] = "A Street", [47034] = "Fool's Gold Tavern", [99999] = "Back Alley", [345845] = "Finn's Tavern" }
      getAreaTable = function() return areas end
      getRoomArea = function(r) return roomArea[r] end
      roomExists = function(r) return roomArea[r] ~= nil end
      getRoomName = function(r) return names[r] end
      getAreaRooms = function(id) local t = {} for r, a in pairs(roomArea) do if a == id then t[#t+1] = r end end return t end
      sbo.dbx("CREATE TABLE IF NOT EXISTS room_npcs (room INTEGER, key TEXT, text TEXT, tags TEXT, seen INTEGER, last INTEGER, src TEXT)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, seen) VALUES (73087, 'a flamboyantly-dressed merchant is here.', 'A flamboyantly-dressed merchant is here.', 50)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, seen) VALUES (10722, 'flam the dracon bartender is here.', 'Flam the dracon bartender is here.', 3)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, seen) VALUES (99999, 'shady stands here.', 'Shady stands here.', 9)")
      sbo.dbx("INSERT INTO room_npcs (room, key, text, seen) VALUES (47034, 'shady stands behind the bar.', 'Shady stands behind the bar.', 1)")
    """)
    eq(o.ev("sbo.cookNpcRoom({ name = 'Flam', area = 'Towne of Rune' })"), 10722, "whole word, not flamboyantly")
    eq(o.ev("sbo.cookNpcRoom({ name = 'Shady', area = 'Templeton' })"), 99999, "most seen in its area")
    eq(o.ev("sbo.cookNpcRoom({ name = 'Shady', area = 'Towne of Rune' })"), None, "not outside its area")
    eq(o.ev("sbo.cookNpcRoom({ name = 'Finn', area = 'A Hill Giant Refuge' })"), 345845, "a room named for them")
    eq(o.ev("sbo.cookNpcRoom({ name = 'a busy bartender', area = 'Nowhere' })"), None, "an area not on the map")


@test
def hangman_guesses_the_letter_in_the_most_words_that_still_fit():
    # the record's game (lost: "empty", 5 failed guesses), played by Oven with a word list in the profile
    o = Oven()
    words = ["empty", "ended", "eerie", "elbow", "enemy", "entry", "cat", "dog", "tree", "apple", "zebra", "Empty", "don't"]
    open(os.path.join(o.home, "oven_words.txt"), "w").write("\n".join(words) + "\n")
    o.lua("""sent = {}; said = {}; sbo.sendOwn = function(c) sent[#sent+1] = c end; sbo.mayAutoSend = function() return true end
      sbo.log = function(m) said[#said+1] = m end""")
    def inventory(cards):
        o.lua("local q = sbo.quietNext; sbo.quietNext = nil; q.fn(%s)" % ("{ 'You are carrying:', '( %d) a game of hangman', '     a blackjack voucher' }" % cards if cards else "{ 'You are carrying:', '     a blackjack voucher' }"))
    o.lua("sbo.dbOpen(); sbo.hangStart()")
    eq(o.ev("sent[1]"), "inventory", "your games of hangman counted first")
    inventory(2)
    eq(o.ev("sent[2]"), "hold hangman", "a new one held first (each game uses up the one you hold)")
    o.block(["You stop using Yourban's horn.", "You hold a game of hangman in your left hand."], cmds=["hold hangman"])
    eq(o.ev("sent[3]"), "hangman start", "then the game")
    o.lua("table.remove(sent, 1); table.remove(sent, 1)")
    o.block(["The hangman orders you to guess a letter!", "Letters remaining:abcdefghijklmnopqrstuvwxyz"], cmds=["hangman start"])
    eq(o.ev("sent[2]"), "hangman e", "no length yet: the letter in the most words of all")
    figure = ["  ___", "  | |", "  | o", "  | | ", "  | ^ ", "__|__"]
    o.block(["There are 1 occurences of 'e' in the word."] + figure +
            ["Progress thus far: e____", "Failed letters: ", "Letters remaining:abcdfghijklmnopqrstuvwxyz"], cmds=["hangman e"])
    # e____ with one e: empty, elbow, entry (not ended, eerie, enemy - another e in a blank)
    last = o.ev("said[#said]")
    assert "e____" in last and "3 words fit" in last, last
    eq(o.ev("sent[3]"), "hangman t", "t is in empty and entry - 2 of 3 (y too; the first of a tie)")
    o.block(["There are 1 occurences of 't' in the word."] + figure +
            ["Progress thus far: e__t_", "Failed letters: ", "Letters remaining:abcdfghijklmnopqrsuvwxyz"], cmds=["hangman t"])
    eq(o.ev("sent[4]"), "hangman m", "empty or entry: m/p or n/r - m first")
    o.block(["There are 1 occurences of 'm' in the word."] + figure +
            ["Progress thus far: em_t_", "Failed letters: ", "Letters remaining:abcdfghijklnopqrsuvwxyz"], cmds=["hangman m"])
    eq(o.ev("sent[5]"), "hangman p", "only empty fits")
    # a chat line between guesses isn't the game's answer
    o.block(["[ALLIED 110] Someone: 'sup'"], cmds=[])
    eq(o.ev("#sent"), 5, "nothing sent on chatter")
    o.block(["There are 1 occurences of 'p' in the word."] + figure +
            ["Progress thus far: empty", "Failed letters: ", "Letters remaining:abcdfghijklnoqrsuvwxyz",
             "You have won hangman 1 times and lost hangman 1 times."], cmds=["hangman p"])
    assert any("won - empty" in m for m in o.ev("said").values()), list(o.ev("said").values())
    # the next game, on the last one's end: the inventory again, a new one held (a line of something else first), start
    eq(o.ev("sent[6]"), "inventory", "the next game")
    inventory(1)
    eq(o.ev("sent[7]"), "hold hangman", "a new one held")
    o.block(["", "A feeling of nausea and degeneration washes over you."], cmds=["hold hangman"])
    eq(o.ev("#sent"), 7, "waits for the hold")
    o.block(["You hold a game of hangman in your left hand."], cmds=[])
    eq(o.ev("sent[8]"), "hangman start", "and started")
    o.lua("table.insert(sent, 8, 'x')")
    o.block(["The hangman orders you to guess a letter!", "Letters remaining:abcdefghijklmnopqrstuvwxyz"], cmds=["hangman start"])
    eq(o.ev("sent[10]"), "hangman e", "")
    # the record: a line of something else took the guess's block, the answer came in the next one
    o.block(["", "A feeling of nausea and degeneration washes over you."], cmds=["hangman e"])
    eq(o.ev("sbo.hang ~= nil"), True, "not taken for a refusal")
    eq(o.ev("#sent"), 10, "nothing sent yet")
    o.block(["There are 2 occurences of 'e' in the word."] + figure +
            ["Progress thus far: _e___e_", "Failed letters: ", "Letters remaining:abcdfghijklmnopqrstuvwxyz"], cmds=[])
    eq(o.ev("#sent"), 11, "the answer in a block of its own: the next guess")
    o.lua("table.remove(sent, 11)")
    o.block(["Sorry, no 'a'. That's 5 failed guesses."] + figure +
            ["Progress thus far: _____", "Failed letters: r s i o a ", "Letters remaining:bcdfghjklmnpqtuvwxyz",
             "Sorry, you failed! The word was qwzxv.", "You have won hangman 1 times and lost hangman 2 times."], cmds=["hangman a"])
    assert any("lost - the word was qwzxv" in m for m in o.ev("said").values()), list(o.ev("said").values())
    # the third game: none left in your inventory - done, nothing sent
    n = o.ev("#sent")
    inventory(0)
    eq(o.ev("sbo.hang"), None, "stopped")
    eq(o.ev("#sent"), n, "no start with none left")
    assert "no game of hangman left" in o.ev("said[#said]") and "2 games · 1 won, 1 lost" in o.ev("said[#said]"), o.ev("said[#said]")
    # none in the inventory at the start: the one in your hand is tried; the game's "don't understand" (it varies) ends it
    o.lua("sbo.hangStart()"); inventory(0)
    eq(o.ev("sent[#sent]"), "hangman start", "the one in your hand")
    o.block(["You need to reword your request - type 'commands' for a full list."], cmds=["hangman start"])
    eq(o.ev("sbo.hang"), None, "stopped")
    assert "no game of hangman in your hand or your inventory" in o.ev("said[#said]"), o.ev("said[#said]")
    eq(o.ev("sbo.dbRow(\"SELECT seen FROM hangman_words WHERE word = 'qwzxv'\").seen"), 1, "the game's word kept")
    letter, fitting = o.lua("local l, n = sbo.hangBest('qw___', 'bcdfghjklmnptuvxyz', 'r s i o a') return l, n")
    eq((letter, fitting), ("v", 1), "a word the game has shown you fits, though the list has none")
    # sbo hangman 1: one game
    o.lua("sbo.hangStart('1')"); inventory(5)
    o.block(["You stop using Yourban's horn.", "You hold a game of hangman in your left hand."], cmds=["hold hangman"])
    o.block(["The hangman orders you to guess a letter!", "Letters remaining:abcdefghijklmnopqrstuvwxyz"], cmds=["hangman start"])
    o.block(["Sorry, you failed! The word was zzz.", "You have won hangman 1 times and lost hangman 3 times."], cmds=["hangman e"])
    eq(o.ev("sbo.hang"), None, "one game")
    assert "done · 1 game" in o.ev("said[#said]"), o.ev("said[#said]")
    # sbo stop ends it
    o.lua("sbo.hangStart(); sbo.stopAll()")
    eq(o.ev("sbo.hang"), None, "sbo stop")
    assert "tempTimer" not in SRC[SRC.index("function M.hangWords"):SRC.index("function M.bjStart")], "no timers"


@test
def blackjack_gives_a_voucher_and_plays_each_hand_by_basic_strategy():
    o = Oven()
    o.lua("""sent = {}; sbo.sendOwn = function(c) sent[#sent+1] = c end; sbo.mayAutoSend = function() return true end""")
    # the strategy table: (cards, dealer's up card, double offered) -> move
    for cards, up, dbl, want in [("{10,9}", 8, True, "stay"), ("{10,6}", 10, True, "hit"), ("{10,6}", 6, True, "stay"),
                                 ("{6,5}", 10, True, "double"), ("{6,5}", 11, True, "hit"), ("{6,5}", 6, False, "hit"),
                                 ("{10,2}", 3, True, "hit"), ("{10,2}", 4, True, "stay"), ("{11,7}", 9, True, "hit"),
                                 ("{11,7}", 5, True, "double"), ("{11,7}", 5, False, "stay"), ("{11,7}", 8, True, "stay"),
                                 ("{11,2}", 5, True, "double"), ("{11,11}", 6, True, "hit"), ("{5,4}", 2, True, "hit"),
                                 ("{4,3,4}", 6, True, "hit"), ("{11,6,4}", 10, True, "stay")]:
        eq(o.ev("sbo.bjDecide(%s, %d, %s)" % (cards, up, "true" if dbl else "false")), want, "%s vs %d" % (cards, up))
    # the recorded hand: 9 + J against the dealer's 8 - stay; won 10,000 on a 5,000 voucher
    o.lua("sbo.bjStart('3')")
    eq(o.ev("sent[1]"), "inventory", "the vouchers counted first")
    o.lua("""local q = sbo.quietNext; sbo.quietNext = nil
      q.fn({ "You are carrying:", "( 10) a blackjack voucher notated with a little '5,000'",
             "     a blackjack voucher notated with a little '10,000'", "     a non-existent payroll stub worth 300k" })""")
    eq(o.ev("sbo.bj.vouchers"), 11, "the stack and the single one")
    sent_first = o.ev("sent[2]")
    o.lua("table.remove(sent, 1)")
    eq(sent_first, "give voucher dealer", "then the voucher")
    for line in ["<3152hp 2246sp 1311st> ", "You give a blackjack voucher notated with a little '5,000' to a blackjack dealer.",
                 "A blackjack dealer says, 'You have bet 5,000 gold pieces, Softbuns.'",
                 "<3575hp 2174sp 2125st> A blackjack dealer deals a Nine of Hearts face down to you.",
                 "<3575hp 2174sp 2127st> A blackjack dealer deals a card face down to himself.",
                 "<3575hp 2174sp 2129st> A blackjack dealer deals a Jack of Diamonds face up to you.",
                 "<3575hp 2174sp 2131st> A blackjack dealer deals an Eight of Hearts face up to himself.",
                 "<3575hp 2174sp 2133st> 'Will you hit, stay, or double down, Softbuns?' a blackjack dealer asks."]:
        o.feed(line)
    eq(o.ev("sent[2]"), "say stay", "19 against 8")
    for line in ["'I will hit.' a blackjack dealer says.",
                 "A blackjack dealer deals a Four of Hearts face up to himself.",
                 "A blackjack dealer reveals his hidden Five of Diamonds.",
                 "a blackjack dealer gives you 10,000 gold coins.",
                 "A blackjack dealer collects the cards from your game and tosses them back into the sack."]:
        o.feed(line)
    eq(o.ev("sbo.bj.won"), 1, "a win")
    eq(o.ev("sbo.bj.net"), 10000, "the dealer's pay")
    eq(o.ev("#sent"), 2, "no voucher until the dealer calls for the next player")
    o.feed("'Who is next?' a blackjack dealer asks.")
    eq(o.ev("sent[3]"), "give voucher dealer", "the next hand")
    # the second paste: the bet the other way round, a hit card, and the question the other way round - played on,
    # however long it takes
    for line in ["You give a blackjack voucher notated with a little '1,000' to a blackjack dealer.",
                 "'You have bet 1,000 gold pieces, Softbuns.' a blackjack dealer says.",
                 "A blackjack dealer gives its sack of cards a good shaking.", "",
                 "A blackjack dealer deals a Five of Spades face down to you.", "Your current total is: 5",
                 "A blackjack dealer thinks, 'Hmmmm.'",
                 "A blackjack dealer deals a card face down to himself.",
                 "A blackjack dealer deals a Queen of Spades face up to you.", "Your current total is: 15", "<3152hp 2246sp 1459st> ",
                 "A blackjack dealer deals a Seven of Hearts face up to himself.",
                 "'Will you hit, stay, or double down, Softbuns?' a blackjack dealer asks."]:
        o.feed(line)
    eq(o.ev("sent[4]"), "say hit", "15 against 7")
    eq(o.ev("sbo.bj.hand.bet"), 1000, "the bet, the other wording")
    for line in ["'Hit' you say.", "A blackjack dealer hits you with an Ace of Spades!", "Your current total is: 16", "",
                 "A blackjack dealer asks, 'Will you hit or stay, Softbuns?'"]:
        o.feed(line)
    eq(o.ev("sent[5]"), "say hit", "16 against 7, the hit card counted")
    eq(o.ev("sbo.bj ~= nil"), True, "still playing")
    # a card Oven didn't read: the game's total disagrees - you answer it
    for line in ["A blackjack dealer hits you with a Two of Clubs!", "Your current total is: 20",
                 "A blackjack dealer asks, 'Will you hit or stay, Softbuns?'"]:
        o.feed(line)
    eq(o.ev("#sent"), 5, "not answered when the count is off")
    o.feed("A blackjack dealer collects the cards from your game and tosses them back into the sack.")
    o.feed("'Who is next?' a blackjack dealer asks.")
    eq(o.ev("sent[6]"), "give voucher dealer", "the third hand")
    # no voucher left: the game's refusal ends it (chatter in between doesn't)
    o.feed("Someone chats 'hello all'")
    eq(o.ev("sbo.bj ~= nil"), True, "chatter ignored")
    o.feed("You do not have that item.")
    eq(o.ev("sbo.bj"), None, "stopped on the refusal")
    # the record's end: the last voucher played - it stops rather than give the dealer the payroll stub
    o.lua("sent = {}; sbo.bjStart('')")
    o.lua("""local q = sbo.quietNext; sbo.quietNext = nil
      q.fn({ "You are carrying:", "     a blackjack voucher notated with a little '5,000'", "     a non-existent payroll stub worth 300k" })""")
    for line in ["You give a blackjack voucher notated with a little '5,000' to a blackjack dealer.",
                 "A blackjack dealer deals an Ace of Clubs face up to you.", "Your current total is: 15 (soft)",
                 "A blackjack dealer collects the cards from your game and tosses them back into the sack."]:
        o.feed(line)
    eq(o.ev("sbo.bj"), None, "out of vouchers")
    o.feed("'Who is next?' a blackjack dealer asks.")
    eq(o.ev("#sent"), 2, "nothing more given")
    o.lua("sent = {}; sbo.bjStart('')")
    o.lua("local q = sbo.quietNext; sbo.quietNext = nil; q.fn({ 'You are carrying:', '     a non-existent payroll stub worth 300k' })")
    eq(o.ev("#sent"), 1, "none at all: nothing given")
    src = open(os.path.join(ROOT, "src", "Oven.lua")).read()
    bj = src[src.index("function M.bjTotalAgrees"):src.index("function M.roamCommand")]
    eq("tempTimer" in bj, False, "no timers in blackjack")

@test
def sitting_at_the_recall_list_stands_you_up_and_asks_again():
    o = Oven()
    o.lua("""sent = {}; sbo.sendOwn = function(c) sent[#sent+1] = c end; sbo.mayAutoSend = function() return true end
             timers = {}; tempTimer = function(d, f) timers[#timers+1] = f end
             DONE = 0; sbo.recallRefresh(function() DONE = DONE + 1 end)""")
    eq(o.ev("sent[1]"), "recall list", "asked")
    o.feed("[Library][SAFE]<3228hp 2118sp 1705st> You had better stand up first.")
    eq(o.ev("sent[2]"), "stand", "stood up")
    eq(o.ev("sent[3]"), "recall list", "asked again")
    o.feed("You had better stand up first.")
    eq(o.ev("#sent"), 3, "only once")
    eq(o.ev("DONE"), 0, "still waiting for the list")


@test
def a_way_into_a_place_that_leads_on_into_the_wilds_is_forgotten_not_tried_again():
    # the record: the Wizarding Faire had moved - "n" from where it stood led on through Connod Jungle, and every
    # plan tried it again
    o = Oven()
    o.lua("""SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; sbo.mayAutoSend = function() return true end
      sbo.busyWhy = function() return nil end
      roomExists = function(id) return false end; getRoomArea = function() return nil end; getRoomName = function() return nil end
      sbo.dbx("CREATE TABLE IF NOT EXISTS entrances (wild INTEGER, room INTEGER, cmd TEXT, map TEXT, x INTEGER, y INTEGER, t INTEGER, out TEXT)")
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t, out) VALUES (3572753, 173885, 'n', 'Alyria', 319, 1092, 1795734194, 's')")
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t, out) VALUES (2034927, 173885, 'n', 'Alyria', 1193, 423, 1797564379, 's')")
      CONT = 0; sbo.tripContinue = function() CONT = CONT + 1 end
      sbo.trip = { used = {}, targets = { 10844375 } }
      sbo.recordRouteFailure = function() end
      sbo.mapRoom = 3572753
      sbo.walkDirs({ 'n' }, function() DONE = true end, 173885)
      TIMERS = 0; for _ in pairs(timers) do TIMERS = TIMERS + 1 end
      sbo.onRoomStub = true; sbo.mapRoomId = function() return 3570453 end; sbo.onRoom()""")
    eq(o.ev("SENT[1]"), "n", "stepped in")
    eq(o.ev("CONT"), 1, "planned again from here, once")
    eq(o.ev("DONE"), None, "not taken as arrived")
    eq(o.ev("sbo.trip.used[sbo.exitUseKey(3572753, 'n')]"), True, "not tried again on this trip")
    eq(o.ev("tonumber(sbo.dbRow('SELECT COUNT(*) AS n FROM entrances WHERE wild = 3572753').n)"), 0, "forgotten")
    eq(o.ev("tonumber(sbo.dbRow('SELECT COUNT(*) AS n FROM entrances WHERE wild = 2034927').n)"), 1, "the other way in kept")
    eq(o.ev("(function() local n = 0 for _ in pairs(timers) do n = n + 1 end return n end)()"), o.ev("TIMERS"), "no timer")


def plain(text):
    # (Oven's colour tags taken out: what's read)
    import re
    return re.sub(r"<(oven_\w+|reset|\d+,\d+,\d+)>", "", text)


@test
def go_gate_routes_to_a_closed_faerie_circle():
    o = Oven()
    o.lua("""
      local here = 6060000
      local northeast, southwest = 6045103, 6150390
      MAPSTUB({[here] = {}, [northeast] = {}, [southwest] = {}})
      centerview = function() end
      getRoomName = function(id) return "Room " .. id end
      gmcp = {room = {info = {num = tostring(here), wilds = "true"}}}
      sbo.mapRoom = here
      sbo.cfg.worldgateSeen = {
        duplicate = {zone = "Faerie Plane Wilderness", x = 76, y = 301},
        other = {zone = "Alyria", x = 625, y = 461},
      }
      sbo.cfg.worldgates = nil
      sbo.worldPos = function() return {map = "Faerie Plane"} end
      sbo.worldgateRefresh = function() error("go gate shouldn't query active gates") end
      sbo.sendOwn = function() error("planning shouldn't send a game command") end
      sbo.recallToAsk = function() return false end
      sbo.callTripPlanner = function(from, targets, used)
        assert(from == here and used.noGates)
        assert(#targets == 2 and targets[1] == northeast and targets[2] == southwest)
        return true, {legs = {{kind = "walk", from = here, to = northeast, n = 1}}}
      end
      sbo.tripContinue = function()
        assert(sbo.trip.used.noGates and sbo.trip.target == northeast)
        assert(sbo.lastRoute.gateSite)
        STARTED = true
      end
      sbo.command("go gate")
      assert(STARTED)
      sbo.trip = nil
      sbo.callTripPlanner = function(_, _, used) assert(used.noGates); return true, nil end
      sbo.command("go gate")
      assert(not sbo.trip)
    """)


@test
def worldgate_circles_by_any_word():
    # 2026-12-02: the circle at Alyria [1279, 1053] went to #2121759 one day ("enter worldgate") and to the Underworld
    # another ("enter portal") - the portal was planned as if it were always there. Every enter from or to a circle is
    # left to the worldgate reading (time); "enter gate" alone isn't a circle (the Faerie Plane's gates use it)
    o = Oven()
    o.lua("""sbo.dbx([[INSERT INTO room_enters (room, cmd, dest, last) VALUES
        (2121759, 'enter worldgate', 3484013, 1), (3484013, 'enter portal', 11154368, 2),
        (2777296, 'enter gate', 6150390, 3), (6150390, 'enter portal', 2777296, 4)]])
      sbo.zoneMap = function(z) return z end
      sbo.cellRoom = function(m, x, y) return ({ ['Alyria 1279,1053'] = 3484013, ['Great Alyrian Underground 834,499'] = 11154368 })[m .. ' ' .. x .. ',' .. y] end""")
    eq(sorted(o.ev("sbo.worldgateCircles()").keys()), [2121759, 3484013, 11154368], "from enter worldgate and its learned portal landing")
    o.lua("sbo.dbx([[DELETE FROM room_enters WHERE cmd = 'enter worldgate']])")
    eq(sorted(o.ev("sbo.worldgateCircles()").keys()), [], "enter gate alone: not a circle")
    o.lua("sbo.worldgateLines({ 'Worldgates in Alyria [1279, 1053], and Great Alyrian Underground [834, 499].' }); sbo.cfg.worldgates = nil")
    eq(sorted(o.ev("sbo.worldgateCircles()").keys()), [3484013, 11154368], "every circle time has named, kept")
    # no way, and no worldgate reading: time read first, then planned again (once)
    o.lua("""sbo.cfg.worldgates = nil; sbo.mapRoom = 1; SENT = {}; sbo.sendOwn = function(c) SENT[#SENT + 1] = c end
      PLANS = 0; sbo.planTrip = function() PLANS = PLANS + 1; return nil end
      sbo.recallToAsk = function() return false end; sbo.recordRouteFailure = function() end
      sbo.goToNow(2)""")
    eq((list(o.ev("SENT").values()), o.ev("PLANS")), (["time"], 1), "time asked")
    o.lua("sbo.worldgateLines({ 'Worldgates in Alyria [1279, 1053], and Great Alyrian Underground [834, 499].' })")
    eq((list(o.ev("SENT").values()), o.ev("PLANS")), (["time"], 2), "planned again once, not asked again")


@test
def go_reads_time_right_before_a_plan_through_a_worldgate():
    # never on an old reading (user, 2026-12-02): a reading a minute old - time read, planned again on it; no answer -
    # planned without worldgates
    o = Oven()
    o.lua("""sbo.mapRoom = 1; SENT = {}; sbo.sendOwn = function(c) SENT[#SENT + 1] = c end
      sbo.recallToAsk = function() return false end; sbo.recordRouteFailure = function() end
      MAPSTUB({ [1] = {}, [2] = {} })
      sbo.cfg.worldgates = { a = { zone = 'Alyria', x = 1, y = 1 }, b = { zone = 'Alyria', x = 9, y = 9 }, at = os.time() - 60 }
      ASKED = {}; sbo.planTrip = function(_, _, used)
        ASKED[#ASKED + 1] = used.noGates and 'without' or 'with'
        if used.noGates then return nil end
        return { legs = { { kind = 'gate', from = 1, to = 2, age = os.time() - sbo.cfg.worldgates.at } }, cost = 0, gold = 0, seconds = 1 }
      end
      sbo.goToNow(2)""")
    eq((list(o.ev("SENT").values()), list(o.ev("ASKED").values())), (["time"], ["with"]), "time read first")
    o.lua("sbo.wgWait.fn(); sbo.wgWait = nil")
    eq((list(o.ev("SENT").values()), list(o.ev("ASKED").values())), (["time"], ["with", "with", "without"]), "no answer: planned without them")


@test
def wild_rooms_placed_by_each_maps_real_size():
    # 2026-12-02: every map was taken as 2300x1500 until its image was loaded, so the IEN Ivory Tower (144x62, from
    # 5245834) took in the Faerie Plane's rooms (480x400, from 6005834) - the same portal room was placed on one map,
    # then another, from one trip plan to the next. Each map's size comes from its image's header now
    import struct
    o = Oven()
    os.makedirs(os.path.join(o.home, "oven_maps"), exist_ok=True)
    def bmp(name, w, h):
        with open(os.path.join(o.home, "oven_maps", name), "wb") as f:
            f.write(b"BM" + bytes(16) + struct.pack("<ii", w, h) + struct.pack("<hh", 1, 24))
    bmp("ien.bmp", 144, 62); bmp("faerieplane.bmp", 480, 400)
    o.lua("""sbo.cfg.world = sbo.cfg.world or { terrain = {} }
      sbo.cfg.world.offsets = { ["IEN Ivory Tower"] = 5245834, ["Faerie Plane"] = 6005834, Alyria = 1060834 }
      sbo.worldImages = {}; sbo.worldSizes = {}; sbo.worldSizeMissing = {}; sbo.worldRoomXY = {}""")
    for room, want in ((6102034, ("Faerie Plane", 200, 200)), (6150390, ("Faerie Plane", 76, 301)), (5245834 + 61 * 144 + 143, ("IEN Ivory Tower", 143, 61))):
        p = o.ev("sbo.worldPos(%d)" % room)
        eq((p.map, p.x, p.y), want, "room %d" % room)
    # read once a session: with the files gone, the sizes are still known
    import shutil; shutil.rmtree(os.path.join(o.home, "oven_maps"))
    o.lua("sbo.worldRoomXY = {}")
    p = o.ev("sbo.worldPos(6102034)")
    eq((p.map, p.x, p.y), ("Faerie Plane", 200, 200), "without the files")
    # a map whose image isn't here: looked for once this session, not on every lookup
    o.lua("OPENS = 0; local op = io.open; io.open = function(f, m) if tostring(f):find('verity', 1, true) then OPENS = OPENS + 1 end return op(f, m) end")
    o.lua("sbo.cfg.world.offsets.Verity = 20000000; roomExists = roomExists or function() return false end")
    for _ in range(3): o.lua("sbo.worldRoomXY = {}; sbo.worldPos(19000000)")
    eq(o.ev("OPENS"), 1, "a missing image looked for once")


@test
def go_compares_bank_funded_ganuk_fare_with_worldgate():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {}, [2] = {}, [9] = {}})
      getRoomArea = function(id) return id end
      getRoomAreaName = function(id) return "Area " .. id end
      sbo.worldPos = function() end
      sbo.worldgateCells = function() return 2, 9, 0 end
      sbo.tripEdges = function()
        return {{from = 1, to = 2, run = "xaventry"},
                {from = 1, to = 9, link = {cost = 3625, kind = "Iron Worm", dest = "Templeton"}, seconds = 10}}
      end
      sbo.stRunRooms = function() return 200, true end
      gmcp.char = {worth = {gold = 0, bank = 3625}}
      local plan = sbo.planTrip(1, {9}, {})
      assert(#plan.legs == 1 and plan.legs[1].kind == "ride" and plan.gold == 3625)
      gmcp.char.worth.bank = 3624
      plan = sbo.planTrip(1, {9}, {})
      assert(#plan.legs == 2 and plan.legs[2].kind == "gate" and plan.gold == 0)
    """)


@test
def deceit_route_waits_for_recorded_teleport_landings():
    o = Oven()
    o.lua(r"""
      MAPSTUB({[17138] = {}, [17144] = {s = 17212}, [17212] = {}, [17218] = {e = 17221},
        [17221] = {}, [17266] = {s = 17263}, [17263] = {}, [17261] = {e = 17254},
        [17254] = {}, [17253] = {w = 17250}, [17250] = {}, [17246] = {}})
      getRoomArea = function() return 1 end
      getRoomAreaName = function() return "Dungeon Deceit" end
      getRoomName = function(id) return "Room " .. id end
      sbo.worldPos = function() end
      sbo.worldgateCells = function() end
      sbo.signposts = function() return {} end
      sbo.mapRoom = 17138
      local plan = assert(sbo.planTrip(17138, {17246}, {}))
      local destinations = {}
      for _, leg in ipairs(plan.legs) do
        if leg.kind == "teleport" then destinations[#destinations + 1] = leg.to end
      end
      assert(table.concat(destinations, ",") == "17144,17218,17266,17261,17253,17246")
      assert(not sbo.planTrip(17144, {17138}, {}))
      sbo.sendOwn = function() error("waiting for a teleport sent a command") end
      local timers = {}
      tempTimer = function(delay, fn) timers[delay] = fn end
      sbo.tripContinue = function() CONTINUED = (CONTINUED or 0) + 1 end
      sbo.recordRouteFailure = function(_, _, reasons) FAILURE = reasons[1] end
      sbo.mapRoomId = function() return ARRIVAL end
      centerview = function() return true end
      sbo.trip = {targets = {17246}, used = {}, rest = {}}
      sbo.legStart(plan.legs[1], sbo.trip)
      ARRIVAL = 17138
      sbo.onRoom()
      assert(sbo.trip.teleport and not CONTINUED)
      ARRIVAL = 17144
      sbo.onRoom()
      assert(not sbo.trip.teleport and sbo.trip.rest)
      timers[0.3]()
      timers[30]()
      assert(CONTINUED == 1 and not FAILURE)
      sbo.legStart(plan.legs[1], sbo.trip)
      ARRIVAL = 17218
      sbo.onRoom()
      assert(not sbo.trip.rest and FAILURE:find("#17218", 1, true))
      timers[0.3]()
      assert(CONTINUED == 2)
      sbo.legStart(plan.legs[1], sbo.trip)
      timers[30]()
      assert(not sbo.trip.teleport and CONTINUED == 3 and FAILURE:find("did not fire", 1, true))
    """)


@test
def nearby_quest_go_skips_world_planning():
    o = Oven()
    o.lua(r"""
      MAPSTUB({[1] = {e = 2}, [2] = {}})
      getRoomArea = function() return 1 end
      getRoomAreaName = function() return "Rune" end
      getRoomName = function(id) return "Room " .. id end
      sbo.mapRoom = 1
      sbo.quests["42"] = {phases = {{n = 1, text = "Journey to Room 2."}}}
      sbo.gmcpQuestRoom = function() return 2 end
      sbo.planTrip = function() error("nearby quest walk reached the world planner") end
      sbo.tripStart = function(_, _, _, _, _, plan)
        assert(plan.legs[1].to == 2 and plan.legs[1].n == 1)
        LOCAL_WALK = true
      end
      sbo.questGoStep("42", 1)
      runTimers()
      assert(LOCAL_WALK)
    """)


@test
def go_verifies_a_bounded_connector_to_a_disconnected_destination():
    o = Oven()
    o.lua("""
      local start, gate, goal = 1000000, 1000150, 167020
      MAPSTUB({[goal] = {}})
      getRoomArea = function() return 1 end
      getRoomName = function() return "Test room" end
      getRoomAreaName = function() return "Test place" end
      sbo.worldPos = function(id)
        if id == start or id == gate then return {map = "Alyria", x = id - start, y = 0} end
        if id == goal then return {map = "Alyria", x = gate - start, y = 0} end
      end
      sbo.isWildRoom = function(id) return id == start or id == gate end
      sbo.allGates = function() return {{wild = gate, room = goal, cmd = "s"}} end
      sbo.signposts = function() return {} end
      sbo.tripEdges = function() return {} end
      sbo.worldgateCells = function() end
      sbo.gridCosts = function(_, dry)
        return {w = 160, h = 1, img = {}, cost = function(i)
          if i == 75 and (dry or OCEAN) then return nil end
          return 1
        end}
      end
      local memo = {}
      local search = sbo.mapSteps
      local count = 0
      sbo.mapSteps = function(...) count = count + 1; return search(...) end
      local plan = sbo.planTrip(start, {goal}, {}, {}, nil, memo)
      assert(plan and #plan.legs == 2)
      assert(plan.legs[1].n == 150 and plan.legs[1].vessel and plan.legs[2].cmd == "s")
      local lines = sbo.planLines(plan)
      assert(lines[1]:find("short water crossing", 1, true))
      local first = count
      assert(first > 0 and sbo.planTrip(start, {goal}, {noGates = true}, {}, nil, memo))
      assert(count == first)
      assert(not sbo.planTrip(start, {goal}, {noSailing = true}))
      OCEAN = true
      assert(not sbo.planTrip(start, {goal}, {}))
    """)


@test
def go_does_not_search_long_wilderness_shortcuts():
    o = Oven()
    o.lua("""
      local start, goal = 1000100, 1000800
      roomExists = function() return false end
      sbo.worldPos = function(id) return {map = "Alyria", x = id - 1000000, y = 0} end
      sbo.allGates = function() return {} end
      sbo.signposts = function() return {} end
      sbo.tripEdges = function() return {} end
      sbo.worldgateCells = function() end
      sbo.astar = function() error("a 700-room shortcut should never reach A*") end
      assert(not sbo.planTrip(start, {goal}, {}))
    """)


@test
def go_rejects_unwalkable_wild_shortcut_before_offering_route():
    o = Oven()
    o.lua(r"""
      local start, vospire, tower, templeton = 3729129, 3768246, 1547405, 2309054
      roomExists = function() return false end
      local x = {[start] = 0, [vospire] = 21, [tower] = 4, [templeton] = 22}
      sbo.worldPos = function(id)
        return x[id] and {map = "Alyria", x = x[id], y = 0}
      end
      sbo.allGates = function() return {} end
      sbo.signposts = function() return {} end
      sbo.stRunRooms = function() return 300, true end
      sbo.tripEdges = function()
        return {{from = start, to = vospire, run = "vospire"},
                {from = tower, to = templeton, run = "templeton"}}
      end
      sbo.gridCosts = function()
        return {img = {}, w = 24, h = 1, minCost = 1, typical = 1, moves = {},
          cost = function(i) if i ~= 2 and i ~= 8 then return 1 end end}
      end
      local trace = {}
      local plan = sbo.planTrip(start, {templeton}, {}, trace)
      assert(plan and #plan.legs == 2 and plan.legs[1].name == "vospire")
      assert(plan.legs[2].dirs[1] == "e" and plan.legs[2].n == 1)
      assert(table.concat(trace, "\n"):find("no traversable path found", 1, true))
    """)


@test
def go_compares_connecting_runs_with_direct_runs_and_rides():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {}, [2] = {}, [9] = {}})
      getRoomArea = function(id) return id end
      getRoomAreaName = function(id) return "Area " .. id end
      sbo.worldPos = function() end
      sbo.tripEdges = function()
        return {{from = 1, to = 9, run = "templeton"}, {from = 1, to = 2, run = "vospire"},
          {from = 2, to = 9, run = "templeton"}, {from = 1, to = 9, link = {cost = 0}, seconds = 100}}
      end
      sbo.stRunRooms = function(from, to)
        return from == 1 and to == 9 and 600 or 12, true
      end
      local connected = sbo.planTrip(1, {9}, {})
      assert(#connected.legs == 2 and connected.legs[1].name == "vospire" and connected.legs[2].name == "templeton")
      local ride = sbo.planTrip(1, {9}, {["interrupted run:templeton"] = true})
      assert(#ride.legs == 1 and ride.legs[1].kind == "ride")
    """)


@test
def go_keeps_the_first_approved_leg_when_the_estimate_changes():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {}, [2] = {}, [3] = {}, [9] = {}})
      getRoomArea = function() return 1 end
      getRoomAreaName = function(id) return "Area " .. id end
      getRoomName = function(id) return "Room " .. id end
      sbo.mapRoom = 1
      sbo.recallToAsk = function() return false end
      sbo.planTrip = function()
        return {cost = 2, gold = 0, legs = {{kind = "step", from = 1, to = 2, cmd = "e"},
          {kind = "step", from = 2, to = 9, cmd = "n"}}}
      end
      sbo.legStart = function(leg) STARTED = leg.cmd end
      sbo.goToNow(9)
      sbo.planTrip = function() error("the approved path was already planned") end
      assert(sbo.goAnswer("y"))
      local last = 0
      for id in pairs(timers) do last = math.max(id, last) end
      timers[last][2]()
      assert(STARTED == "e")
    """)


@test
def worldgate_adjacent_stale_portals_are_excluded_from_map_walks():
    o = Oven()
    o.lua("""
      local stale = 2774997
      MAPSTUB({[stale] = {["enter portal"] = 6102034, ["enter mirror"] = 10}, [10] = {}, [6102034] = {}})
      sbo.zoneMap = function(z) return z end
      sbo.cellRoom = function(m, x, y) return 1060834 + y * 2300 + x end
      sbo.worldgateLines({"Worldgates in Alyria [662, 746], and Alyria [1363, 667]."})
      sbo.dbx("INSERT INTO room_enters (room, cmd, dest) VALUES (2774997, 'enter portal', 6102034)")
      local circles = sbo.worldgateCircles()
      assert(circles[stale] and circles[6102034])
      assert(sbo.worldgateWay(3933989, 6102034, "enter port", circles))
      local graph = sbo.roomGraph()
      assert(#graph.fwd[stale] == 1 and graph.fwd[stale][1][2] == "enter mirror")
    """)


@test
def go_keeps_the_approved_plan_while_on_it():
    # rides and runs always end in the same place unless you're stopped on the way: a leg that ends where it was
    # meant to goes on with the approved plan - planned again only somewhere else, or after an end not known yet
    def run(case):
        o = Oven()
        o.lua("""
          MAPSTUB({[1]={}, [2]={}, [3]={}, [4]={}, [5]={}})
          getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne" end
          getRoomName = function(id) return "room " .. id end
          sbo.mapRoom = 1
          RECALLS = 0; sbo.recallToAsk = function() RECALLS = RECALLS + 1; return false end
          PLANS = 0
          sbo.planTrip = function(from)
            PLANS = PLANS + 1
            if from == 1 then return {cost=3, gold=0, legs={
              {kind="step", from=1, to=2, cmd="e"},
              {kind="run", name="rune", from=2, to=3, unknownEnd=(CASE == "unlearned") or nil},
              {kind="step", from=3, to=4, cmd="n"}}} end
            return {cost=1, gold=0, legs={{kind="step", from=from, to=4, cmd="w"}}}
          end
          started = {}
          sbo.legStart = function(leg) started[#started+1] = leg.cmd or leg.name end
          sbo.goToNow(4)
          assert(sbo.goAnswer("y"))
          local last = 0
          for id in pairs(timers) do last = math.max(id, last) end
          timers[last][2]()
        """.replace("CASE", repr(case)))
        o.lua("PLANS = 0; sbo.mapRoom = 2; sbo.tripContinue()")   # the step ended as planned (plans counted from here)
        o.lua("sbo.mapRoom = %d; sbo.tripContinue()" % (5 if case == "stopped" else 3))
        return o.ev("PLANS"), list(o.ev("started").values())
    eq(run("on plan"), (0, ["e", "rune", "n"]), "not planned again: the approved plan followed")
    eq(run("stopped"), (1, ["e", "rune", "w"]), "stopped partway (5, not 3): planned again from there")
    eq(run("unlearned"), (1, ["e", "rune", "w"]), "a run whose end wasn't known yet: planned again where it ended")


@test
def new_rigel_exit_keeps_the_route_to_tellerium():
    o = Oven()
    o.lua("""
      MAPSTUB({[62036] = {n = 61834}, [61834] = {s = 62036}, [47000] = {}})
      getRoomArea = function(id) return ({[62036] = 10, [61834] = 20, [47000] = 30})[id] end
      getRoomAreaName = function(id) return ({[10] = "New Rigel Town Square", [20] = "New Rigel North Gate",
        [30] = "Tellerium"})[id] end
      sbo.dbx([[INSERT INTO room_xy (room, zone) VALUES
        (62036, 'The Towne of New Rigel'), (61834, 'The Towne of New Rigel')]])
      sbo.dbx([[INSERT INTO entrances (wild, room, cmd, out) VALUES (2315135, 61834, 's', 'n')]])
      SENT = {}; sbo.sendOwn = function(command) SENT[#SENT + 1] = command end
      sbo.quietly = function(cmd, _, fn) QUERY, REPLY = cmd, fn end
      sbo.recallToAsk = function() return false end
      sbo.stShort = function() return false end
      sbo.mapRoom = 62036
      sbo.planTrip = function()
        return {cost = 3, gold = 0, legs = {
          {kind = "walk", from = 62036, to = 61834, n = 1},
          {kind = "step", from = 61834, to = 2315135, cmd = "n"},
        }}
      end
      sbo.tripStart({47000})
      assert(not QUERY and SENT[1] == "n")
      sbo.walk = nil
      sbo.mapRoom = 61834
      gmcp.room = {info = {num = "61834", wilds = "false", exits = {n = "2315135", s = "62036"}}}
      sbo.trip.rest = nil   -- (a plan made from here, as after a leg whose end wasn't certain)
      sbo.planTrip = function()
        return {cost = 3, gold = 0, legs = {{kind = "whereout", from = 61834, to = 2315135}}}
      end
      sbo.tripContinue()
      assert(QUERY == "where is exit")
      REPLY({"It is right in front of you."})
      assert(SENT[2] == "n" and sbo.trip.target == 47000)
      -- A stale entrance that disagrees with the current room exits must leave the trip resumable.
      gmcp.room.info.exits.n = nil
      sbo.dirWalk = nil
      sbo.tripContinue()
      REPLY({"It is right in front of you."})
      assert(#SENT == 2 and not sbo.trip)
      assert(sbo.lastRoute.status == "Stopped" and sbo.lastRoute.target == 47000)
      sbo.busyWhy = function() end
      sbo.goTo = function(id) RESUMED = id end
      sbo.goResume()
      assert(RESUMED == 47000)
    """)


@test
def sigil_south_gate_exit_reply_reaches_route_handler():
    o = Oven()
    o.lua("""
      MAPSTUB({[27964] = {n = 27945}, [27945] = {s = 27964}, [47000] = {}})
      getRoomArea = function() return 2 end
      getRoomAreaName = function() return "Sigil" end
      sbo.dbx([[INSERT INTO entrances (wild, room, cmd, out) VALUES (3908670, 27964, 'n', 's')]])
      SENT = {}
      send = function(cmd)
        SENT[#SENT + 1] = cmd
        sbo.onSend("sysDataSendRequest", cmd)
      end
      sbo.cfg.promptPattern = "<%d+hp"
      sbo.mapRoom = 27964
      gmcp.room = {info = {num = "27964", zone = "Sigil", wilds = "false", exits = {s = "3908670", n = "27945"}}}
      sbo.recallToAsk = function() return false end
      sbo.planTrip = function()
        return {cost = 3, gold = 0, legs = {{kind = "whereout", from = 27964, to = 3908670}}}
      end
      sbo.tripStart({47000})
      assert(SENT[1] == "where is exit" and sbo.cap.kind == "where")
    """)
    o.feed("It is right in front of you.", "<1722hp 1917sp 1546st>")
    o.lua("runTimers()")
    assert list(o.ev("SENT").values())[:2] == ["where is exit", "s"]


@test
def runic_castle_exit_crosses_into_the_enclosing_town():
    o = Oven()
    o.lua("""
      MAPSTUB({[31134] = {s = 10435, n = 31135}, [10435] = {}, [31135] = {s = 31134}, [47000] = {}})
      getRoomArea = function(id) return id == 10435 and 1 or 2 end
      getRoomAreaName = function(id) return id == 1 and "Towne of Rune" or "Runic Castle" end
      sbo.dbx([[INSERT INTO room_xy (room, zone) VALUES
        (31134, 'Runic Castle'), (31135, 'Runic Castle'), (10435, 'Towne of Rune')]])
      SENT = {}
      send = function(cmd)
        SENT[#SENT + 1] = cmd
        sbo.onSend("sysDataSendRequest", cmd)
      end
      sbo.cfg.promptPattern = "<%d+hp"
      sbo.mapRoom = 31134
      gmcp.room = {info = {num = "31134", zone = "Runic Castle", wilds = "false",
        exits = {n = "31135", s = "10435", e = "31135", s_realnum = 25300, door = {}}}}
      sbo.recallToAsk = function() return false end
      sbo.planTrip = function()
        return {cost = 3, gold = 0, legs = {{kind = "whereout", from = 31134, to = 47000}}}
      end
      sbo.tripStart({47000})
      assert(SENT[1] == "where is exit" and sbo.cap.kind == "where")
    """)
    o.feed("It is right in front of you.", "<1722hp 1917sp 1600st>")
    # Run the queued capture completion before the movement timeout.
    o.lua("""
      for id, timer in pairs(timers) do
        if timer[1] == 0.3 then timers[id] = nil; timer[2]() end
      end
      assert(sbo.trip and sbo.trip.target == 47000)
    """)
    assert list(o.ev("SENT").values()) == ["where is exit", "s"]


@test
def walk_rest_by_terrain():
    # a walk in a place: roads and floors (learned there, or the terrain table's), not the wilds' average - swimming
    # and mountains made that 10.5 a room; a walk through the wilds: the planner's stamina for its path
    o = Oven()
    o.lua("""sbo.mounted = function() return false end; sbo.stLevitating = function() return false end
      sbo.cfg.stCost = { walk = { avg = 10.5, n = 6380 } }
      sbo.cfg.stTerrain = { foot = { ['paved road'] = { avg = 1.4, n = 22 }, indoors = { avg = 1.8, n = 9 },
        ['gravel road'] = { avg = 1.4, n = 12 }, ['salt water'] = { avg = 19.8, n = 171 } } }""")
    eq(o.ev("sbo.stNeed('walk', 30)"), 383, "the old way: 30 x 10.5, with the margin")
    eq(o.ev("sbo.stNeed('walkin', 30)"), 69, "in a place: 30 x 1.4 (roads and floors), with the margin")
    o.lua("sbo.cfg.stCost.walkin = { avg = 2, n = 9 }")
    eq(o.ev("sbo.stNeed('walkin', 30)"), 89, "learned there: 30 x 2")
    eq(o.ev("sbo.stNeedFor(200)"), 250, "through the wilds: the path's own 200, with the margin")
    o.lua("sbo.stNow = function() return nil end")
    eq(o.ev("sbo.stShort(500)"), False, "stamina not known: no rest")


@test
def signposts_read_on_the_way():
    # a signpost passed (its line seen, not read): read the next time a walk comes through - "look signpost", then
    # the next step; one read already: straight through
    o = Oven()
    o.lua("""MAPSTUB({ [1] = { e = 2 }, [2] = { e = 3 }, [3] = {} }); getRoomName = function(id) return 'room ' .. id end
      SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end
      QCMD = nil; sbo.quietly = function(cmd, kind, fn) QCMD = cmd; QFN = fn end
      sbo.cfg.signLook = true; sbo.mapRoom = 1; centerview = function() end""")
    o.lua("sbo.signSeen(2)")
    eq(o.ev("sbo.signToRead(2)"), True, "seen, not read")
    o.lua("sbo.walk = { dirs = { 'e', 'e' }, path = { 2, 3 }, step = 1 }; sbo.walkStep()")
    eq(list(o.ev("SENT").values()), ["e"], "the first step")
    o.lua("gmcp.room = { info = { num = '2' } }; sbo.mapRoomId = function() return 2 end; sbo.onRoom()")
    eq((o.ev("QCMD"), list(o.ev("SENT").values())), ("look signpost", ["e"]), "at it: read first, the next step waits")
    o.lua("sbo.signSave(2, 'a weatherbeaten signpost', { rune = 'east' }); QFN()")
    eq(list(o.ev("SENT").values()), ["e", "e"], "read: on")
    eq(o.ev("sbo.signToRead(2)"), False, "and not again")
    # read already: no stop
    o.lua("sbo.signSeen(2)")
    eq(o.ev("sbo.signToRead(2)"), False, "a read one isn't kept as unread")


@test
def other_game_watch_only():
    # connected to another game (Aardwolf): Oven sends nothing by itself - its commands are Materia Magica's - and says
    # so once; Materia Magica, or not known (not connected), as ever
    o = Oven()
    o.lua("""SENT = {}; send = function(c) SENT[#SENT+1] = c end; SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      HOST = 'aardmud.org'; getConnectionInfo = function() return HOST, 4000, true end""")
    eq(o.ev("sbo.game()"), "aardwolf", "aardmud.org: Aardwolf")
    o.lua("sbo.sendOwn('recall list'); sbo.sendOwn('aff'); QGOT = 'no'; sbo.quietly('eq', 'eq', function(l) QGOT = tostring(l) end)")
    eq(len(o.ev("SENT") or {}), 0, "nothing sent")
    eq(o.ev("QGOT"), "nil", "a quiet read gets nothing back, at once")
    eq(sum(1 for m in o.ev("SAYS").values() if "only watches" in m), 1, "said once")
    o.lua("HOST = 'materiamagica.com'; sbo.sendOwn('aff')")
    eq(list(o.ev("SENT").values()), ["aff"], "Materia Magica: sent")
    o.lua("HOST = ''; SENT = {}; sbo.sendOwn('aff')")
    eq(list(o.ev("SENT").values()), ["aff"], "can't tell (not connected): as before")


@test
def dummy_backstab():
    # backstab on the practice dummy: the round's damage less your melee in it, by the hit (the round says how many
    # landed); one before any plain swing was seen is kept, and sorted out once there's one
    o = Oven()
    o.lua("""sbo.cfg.dummy = nil
      gmcp.char = { lasttargeted = { short_descr = 'a practice dummy' } }
      ROUND = function(hits) sbo.lastMxp = { you_hit = hits, at = os.time() } end""")
    def stab(dmg, hits, missed=False):
        o.ev("sbo.dummyNoteSend")("backstab dummy")
        o.ev("ROUND")(hits)
        o.ev("sbo.dummyNoteLine")("You attempt to stab a practice dummy in the back with a hook, but miss." if missed
                                  else "You stab a practice dummy in the back with a hook.")
        o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [%d/10000hp 10000/10000sp 10000/10000st and -250 align]'" % (10000 - dmg))
    def plain(dmg, hits):
        o.ev("ROUND")(hits)
        o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [%d/10000hp 10000/10000sp 10000/10000st and -250 align]'" % (10000 - dmg))
    stab(3698, 4)                 # (no plain swing seen yet: kept)
    eq(o.ev("sbo.dummyLog(false).backstab.n"), 0, "kept for now")
    stab(1975, 2, missed=True)    # a missed backstab's round isn't plain melee (2026-11-28: 1975 on two swings)
    eq(o.ev("sbo.dummyLog(false).melee"), None, "a missed round isn't melee")
    plain(527, 3)
    plain(204, 1)
    per = 731 / 4
    eq(round(o.ev("sbo.dummyLog(false).melee.sum / sbo.dummyLog(false).melee.hits")), round(per), "melee by the hit")
    eq(o.ev("sbo.dummyLog(false).backstab.n"), 1, "the kept one, sorted out")
    # (sorted out at the first plain round: 527 for 3 hits)
    eq(round(o.ev("sbo.dummyLog(false).backstab.sum")), round(3698 - 4 * 527 / 3), "less its 4 hits")
    stab(3544, 3)
    eq((o.ev("sbo.dummyLog(false).backstab.n"), round(o.ev("sbo.dummyLog(false).backstab.sum"))),
       (2, round(3698 - 4 * 527 / 3 + 3544 - 3 * per)), "the next, less its 3 (by all the plain rounds)")


@test
def dummy_backstab_old_rounds():
    # recorded 2026-11-27: melee kept by 1.99.63 had backstab rounds in it as plain swings (12 rounds, 38,214) - by the
    # hit that made a swing ~9,500, and every backstab ~0. Those are started afresh; a practice keeps backstab% current
    o = Oven()
    o.lua("""gmcp.char = { lasttargeted = { short_descr = 'a practice dummy' } }
      sbo.cfg.dummy = { v = 4, builds = {} }
      local key = sbo.dummyBuild()
      sbo.cfg.dummy.builds[key] = { label = key, first = 1, melee = { n = 12, sum = 38214, hits = 4 },
        backstab = { n = 7, sum = 2380, tries = 7, fails = 0, costN = 0, costSum = 0 } }
      ROUND = function(hits) sbo.lastMxp = { you_hit = hits, at = os.time() } end""")
    def stab(dmg, hits, missed=False):
        o.ev("sbo.dummyNoteSend")("backstab dummy")
        o.ev("ROUND")(hits)
        o.ev("sbo.dummyNoteLine")("You attempt to stab a practice dummy in the back with a hook, but miss." if missed
                                  else "You stab a practice dummy in the back with a hook.")
        o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [%d/10000hp 10000/10000sp 10000/10000st and -250 align]'" % (10000 - dmg))
    def plain(dmg, hits):
        o.ev("ROUND")(hits)
        o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [%d/10000hp 10000/10000sp 10000/10000st and -250 align]'" % (10000 - dmg))
    stab(4412, 4)
    plain(1259, 4)
    stab(3640, 2)
    eq(o.ev("sbo.dummyLog(false).backstab.n"), 2, "both counted")
    eq(round(o.ev("sbo.dummyLog(false).backstab.sum")), round(4412 - 4 * 1259 / 4 + 3640 - 2 * 1259 / 4), "less their melee, by the hit")
    # practice: backstab% current
    o.lua("sbo.cfg.skills = { backstab = { lrnd = 77 } }")
    o.feed("Using 15 practices, you have increased your knowledge of 'backstab' to 86%.", "<1245hp 1300sp 1200st>")
    eq(o.ev("sbo.cfg.skills.backstab.lrnd"), 86, "from the practice line")


@test
def dummy_backstab_later_melee():
    # a backstab the game refused mid-fight stays queued: a kick's line after it is the kick's, not the backstab's;
    # and a backstab seen before much melee is measured again as more plain rounds come in
    o = Oven()
    o.lua("""sbo.cfg.dummy = nil
      gmcp.char = { lasttargeted = { short_descr = 'a practice dummy' } }
      ROUND = function(hits) sbo.lastMxp = { you_hit = hits, at = os.time() } end""")
    def say(cmd, hits, line, dmg):
        if cmd: o.ev("sbo.dummyNoteSend")(cmd)
        o.ev("ROUND")(hits)
        if line: o.ev("sbo.dummyNoteLine")(line)
        o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [%d/10000hp 10000/10000sp 10000/10000st and -250 align]'" % (10000 - dmg))
    say("backstab dummy", 4, "You stab a practice dummy in the back with a hook.", 4339)
    say(None, 4, None, 1292)                       # a plain round: 323 a hit
    say("backstab dummy", 3, None, 750)            # refused mid-fight: nothing landed
    say("kick dummy", 3, "You deliver a roundhouse kick to a practice dummy, connecting solidly.", 1100)
    eq(o.ev("sbo.dummyLog(false).backstab.n"), 1, "the kick isn't a backstab")
    for _ in range(10): say(None, 4, None, 1000)   # more plain rounds: 250 a hit
    avg = o.ev("function() local a = sbo.dummyAverage('backstab'); return a end")()
    per = (1292 + 750 + 10000) / (4 + 3 + 40)
    eq(round(avg), round(4339 - 4 * per), "measured again by all the plain rounds")


@test
def dummy_backstab_2026_11_28():
    # recorded 2026-11-28 (level 222, hide 100%, a man-sized fish hook): the hook wielded after the last eq, 28 casts
    # from earlier in the session still waiting when the first backstab landed, three missed rounds as melee
    o = Oven()
    o.lua("""sbo.cfg.dummy = nil
      sbo.cfg.char = { class = 'knave', level = 42, combat = { weapon = 'fists', damage = 178, accuracy = 95 },
        byWeapon = { fists = { damage = 178, accuracy = 95, type = 'water' }, hook = { damage = 168, accuracy = 76, crit = 31, type = 'pierce' } },
        stats = { personality = { cur = 19, max = 16 } } }
      sbo.cfg.skills = { backstab = { lrnd = 86 } }
      sbo.items['a man-sized fish hook'] = { name = 'a man-sized fish hook', weapon = { name = 'hook', dmgType = 'pierce', stats = { { 'Damage', '168', {} } } } }
      sbo.items['a feathered staff'] = { name = 'a feathered staff', weapon = { name = 'staff', dmgType = 'bash', stats = { { 'Damage', '65', {} }, { 'Accuracy', '68', {} } } } }
      gmcp.char = { lasttargeted = { short_descr = 'a practice dummy' } }
      ROUND = function(hits) sbo.lastMxp = { you_hit = hits, at = os.time() } end""")
    # wielding it: the weapon you fight with now (from the last eq with it), and the build the tests go to
    o.feed("You wield a man-sized fish hook in your right hand.")
    eq((o.ev("sbo.cfg.char.combat.weapon"), o.ev("sbo.cfg.char.combat.damage")), ("hook", 168), "wielded")
    assert o.ev("sbo.dummyBuild()").endswith("· hook"), o.ev("sbo.dummyBuild()")
    # hiding: hide's damage-backstab, from GMCP, in the formula
    o.set_gmcp("char.affect_application_msg", '{ duration = 56, modifies = "damage-backstab", target = "you", level = 222, skill = "hide", modifier = 172 }')
    o.lua("sbo.onGmcpAffect()")
    b = o.ev("sbo.backstabDamage()")
    eq((b.hide, round(b.healthy)), (172, round((168 * 14 * 105 / 100 + 172) * 1.5)), "hide counted")
    o.ev("ROUND")(4)   # a plain melee round seen first
    o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [9144/10000hp 10000/10000sp 10000/10000st and -250 align]'")
    # a cast long before (another fight) isn't part of the backstab's round
    o.lua("sbo.dummyRound = {}; for i = 1, 28 do table.insert(sbo.dummyRound, { name = 'spark', at = getEpoch() - 600 }) end")
    o.ev("sbo.dummyNoteSend")("backstab dummy")
    o.ev("ROUND")(4)
    o.ev("sbo.dummyNoteLine")("You stab a practice dummy in the back with a man-sized fish hook.")
    o.ev("sbo.dummyNoteLine")("You enter into combat with a practice dummy.")
    o.ev("sbo.dummyNoteLine")("A practice dummy says 'I have [5165/10000hp 10000/10000sp 10000/10000st and -250 align]'")
    eq(o.ev("sbo.dummyLog(false).backstab.raw[1].k"), 1, "one landing in the round")
    # taking another weapon off leaves the hook; taking the hook off leaves your fists; one not seen with eq: its page
    o.feed("You stop using a feathered staff.")
    eq(o.ev("sbo.cfg.char.combat.weapon"), "hook", "not the one you fight with")
    o.feed("You stop using a man-sized fish hook.")
    eq((o.ev("sbo.cfg.char.combat.weapon"), o.ev("sbo.cfg.char.combat.damage")), ("fists", 178), "unwielded")
    o.feed("You wield a feathered staff in your right hand.")
    eq((o.ev("sbo.cfg.char.combat.weapon"), o.ev("sbo.cfg.char.combat.damage"), o.ev("sbo.cfg.char.combat.accuracy")), ("staff", 65, 68), "from its page")


@test
def dummy_fists_backstabs_refiled():
    # the session above as 1.99.97 kept it: under fists, the first round shared by 28, the missed rounds in melee
    o = Oven()
    o.lua("""sbo.cfg.char = { class = 'knave', level = 42, combat = { weapon = 'fists', damage = 178 },
        byWeapon = { fists = { damage = 178, type = 'water', at = 3 }, hook = { damage = 168, type = 'pierce', at = 2 }, dagger = { damage = 90, type = 'pierce', at = 1 } } }
      local raw = { { dmg = 4835, hits = 4, k = 28 }, { dmg = 4017, hits = 1, k = 1 }, { dmg = 4767, hits = 3, k = 1 }, { dmg = 5570, hits = 5, k = 1 },
        { dmg = 4342, hits = 1, k = 1 }, { dmg = 5091, hits = 4, k = 1 }, { dmg = 5082, hits = 4, k = 1 } }
      sbo.cfg.dummy = { v = 4, rawRounds = true, meleeByHit = true, builds = {
        ['knave 41-50 · fists'] = { label = 'knave 41-50 · fists', first = 1, melee = { n = 14, sum = 13041, hits = 52, hitDmg = 13041 },
          backstab = { n = 7, sum = 100, tries = 10, misses = 3, fails = 0, costN = 0, costSum = 0, raw = raw } },
        ['knave 31-40 · fists'] = { label = 'knave 31-40 · fists', first = 1, melee = { n = 2, sum = 400, hits = 4, hitDmg = 400 } } } }""")
    o.lua("sbo.dummyLog(false)")
    builds = o.ev("sbo.cfg.dummy.builds")
    keys = sorted(builds.keys())
    eq(keys, ["knave 31-40 · fists", "knave 41-50 · hook"], "refiled under the hook (melee-only fists kept)")
    o.lua("sbo.cfg.char.combat.weapon = 'hook'")
    avg, lo, hi, n = o.ev("function() return sbo.dummyAverage('backstab') end")()
    eq((round(avg), round(lo), round(hi), n), (4141, 3803, 4498, 7), "measured by the plain rounds alone")
    eq(round(o.ev("sbo.dummyLog(false).backstab.sum / sbo.dummyLog(false).backstab.n")), 4141, "the stored average too")


@test
def backstab_calculator():
    # help 1345: ((weapon damage x 14) x (personality + backstab%)) / 100 + damage-backstab; +50% on a healthy target.
    # The build page shows it, and what would raise it most, best first
    o = Oven()
    o.lua("""sbo.cfg.char = { class = 'rogue', combat = { damage = 158, accuracy = 73, dmgParts = { weapon = 123 } },
        stats = { personality = { cur = 12, max = 14 } } }
      sbo.cfg.skills = { backstab = { lrnd = 75 } }
      sbo.wornTotals = function() return { ['damage-backstab'] = 6 }, false end""")
    eq(round(o.ev("sbo.backstabDamage().hit")), 1930, "158 x 14 x (12 + 75) / 100 + 6")
    eq(round(o.ev("sbo.backstabDamage().healthy")), 2896, "x 1.5 on a healthy target")
    eq(o.ev("sbo.backstabLevers()[1].what"), "backstab 75% → 100%", "the most it'd gain: practice")
    eq(round(o.ev("sbo.backstabLevers()[1].gain")), 553, "25% more backstab: 158 x 14 x 25 / 100")
    assert o.ev("(function() for _, l in ipairs(sbo.backstabLevers()) do if l.what == 'personality back to 14' then return true end end end)()")
    # not a backstabber: nothing
    o.lua("sbo.cfg.skills = {}")
    eq(o.ev("sbo.backstabDamage()"), None, "no backstab: no figure")


@test
def character_tab():
    # score, eq, the build page...: the Character tab, each kept at its latest (not one at a time, as the Inspector's
    # are) - the links along the top pick which; looks and items stay in the Inspector. Tabs off: all in the Inspector
    o = Oven()
    o.lua('sbo.cfg.window = true; sbo.cfg.promptPattern = "<%d+hp"; decho = function() end; cecho = function() end; echo = function() end')
    def capture(cmd, lines):
        o.L.globals().CAPLINES = o.L.table_from(lines)
        o.lua('sbo.onSend(nil, "%s"); sbo.cap.plain = CAPLINES; sbo.cap.decho = CAPLINES; sbo.finish("prompt"); runTimers()' % cmd)
    page = lambda: o.ev("WIDGETS[sbo.charPg.prefix .. sbo.charPg.flip .. 'Label'].html")
    hist = lambda: len(o.ev("sbo.viewHist") or {})
    before = hist()
    capture("score", ["Player Information for: Tester", "  Class Level:        50        Total Level:    170",
                      "  Hit Points:       1249/1287   Practices:      79"])
    capture("eq", ["You are using:", "<worn on head>       a cap (new)", "<worn on neck>       nothing"])
    eq(hist(), before, "not in the Inspector")
    eq((o.ev("sbo.charEntries.score ~= nil"), o.ev("sbo.charEntries.eq ~= nil"), o.ev("sbo.charOn")), (True, True, "eq"), "both kept, eq on show")
    assert "cap" in page(), page()
    o.lua("sbo.charOn = 'score'; sbo.charShow()")
    assert "1249/1287" in page() and "cap" not in page(), "the score's page, picked"
    eq(o.ev("sbo.tabOn"), "char", "the Character tab in front")
    # tabs off: the Inspector, as before
    o.lua("sbo.cfg.tabs = false")
    capture("score", ["Player Information for: Tester", "  Class Level:        51        Total Level:    171",
                      "  Hit Points:       1250/1287   Practices:      79"])
    eq(hist(), before + 1, "tabs off: in the Inspector")


@test
def score_display():
    # the score: HP/SP/ST bars reach the attributes' right edge; an attribute over its maximum shows the part above in
    # green; the record as k/d, the bar's way: "k/d  4,441/68"
    o = Oven()
    o.L.globals().RAW = o.L.table_from([
        "Player Information for: Tester the Brave",
        "  Class Level:        50        Total Level:    170",
        "  Race:               human     Gender:         female",
        "  Hit Points:       1249/1287   Practices:      79",
        "  Spell Points:       35/1440   Quest Points:   5,915 (142 quests)",
        "  Stamina:           785/1370   Reputation:     100 (Saint)",
        "  Strength:           25/22     Vitality:       14/19",
        "  Knowledge:          21/21     Luck:           12/17",
        "  Sanity:             17/18",
        "* You have killed 4,441 and been killed by 68 creatures.",
        "* You have killed 0 and been killed by 0 players.",
        "* You have attained 71 marks and 0 relationships.",
        "  Hours Played:      221        Age:            15 years (Born 9/17/1504) [Created: In Antiquity]",
        "* You have 500 building points and 0 reward units.",
        "* The next phase of quest #3390 is: Phase 10: Keep cooking for players.",
        "* Review your equipment, affects, faction relationships, gold",
        "* Crystal Guild quests completed: 27",
        "* Death insurance policies remaining: 13",
    ])
    o.lua("OUT = sbo.formatters.score(RAW, 100)")
    rows = ["".join(str(seg[2]) for seg in row.values()) for row in o.ev("OUT").values()]
    hp = next(r for r in rows if r.startswith("HP "))
    strength = next(r for r in rows if r.startswith("Strength"))
    assert len(hp) == max(len(r) for r in rows if r.startswith(("Strength", "Knowledge"))), (hp, strength)
    left = strength.split("Vitality")[0]
    assert left.count("█") == 9 and "░" not in left, strength   # (8 + 1 over the max)
    sanity = next(r for r in rows if r.startswith("Sanity"))
    assert sanity.count("░") == 1, sanity   # (17/18: not drawn full)
    assert any(r.startswith("Creatures") and r.endswith("k/d  4,441/68") for r in rows), rows
    assert any(r.startswith("Relationships  0") for r in rows), rows
    # no quests (the quest panel has them); the rest as its own section, the game's pointer to other commands left out
    assert not any("Quests" in r or "#3390" in r for r in rows), rows
    assert "▸ Character" in rows and any(r.startswith("Played           221 hours") for r in rows), rows
    assert any("Building points  500" in r for r in rows) and not any("Review your" in r for r in rows), rows
    # the game's other lines: each its own line, not one paragraph with dots
    assert "Crystal Guild quests completed: 27" in rows and "Death insurance policies remaining: 13" in rows, rows


@test
def map_header_shows_the_find():
    # a search shows a room elsewhere: the map's header names that room and its area (the world map: the map it's on),
    # not the room you're in; back on you, yours again
    o = Oven()
    o.lua("""MAPSTUB({ [1] = {}, [2] = {} }); getRoomArea = function(id) return id end
      getRoomAreaName = function(a) return a == 1 and 'Rune' or 'New Rigel' end; getRoomName = function(id) return id == 1 and 'Square' or 'Slake Pen' end
      centerview = function() return true end; sbo.mapRoom = 1; gmcp.room = { info = { num = '1', name = 'Square', zone = 'Rune' } }
      HEAD = ''; sbo.mapRoomLabel = { echo = function(_, t) HEAD = t:gsub('<[^>]*>', '') end }""")
    o.lua("sbo.mapMode = 'local'; sbo.centerOn(2)")
    eq(o.ev("HEAD"), "Slake Pen  ·  New Rigel  ·  #2", "the find, in its area")
    o.lua("sbo.centerOn(1)")
    eq(o.ev("HEAD"), "Square  ·  Rune  ·  #1", "back on you")
    o.lua("""sbo.mapMode = 'world'; sbo.worldHere = { map = 'Alyria', x = 1, y = 1 }
      sbo.worldPos = function(id) return id == 2 and { map = 'Alyrian Underworld', x = 5, y = 5 } or { map = 'Alyria', x = 1, y = 1 } end
      sbo.worldV = { follow = false, map = 'Alyrian Underworld' }; sbo.worldFound = { 2 }; sbo.drawMapHeader()""")
    eq(o.ev("HEAD"), "Slake Pen  ·  New Rigel  ·  Alyrian Underworld  ·  #2", "on the world map: the map it's on")
    o.lua("sbo.worldFound = nil; sbo.drawMapHeader()")
    eq(o.ev("HEAD"), "Alyrian Underworld", "another map on show: its name")
    o.lua("sbo.worldV = { follow = true, map = 'Alyria' }; sbo.drawMapHeader()")
    eq(o.ev("HEAD"), "Square  ·  Rune  ·  #1", "following you: yours")
    # ⇅: Alyria, the underworld, Sigil's underground - each in turn
    o.lua("""sbo.cfg.world = sbo.cfg.world or {}; sbo.cfg.world.offsets = { Alyria = 1060834, ['Alyrian Underworld'] = 10005834, ['Sigil Underground'] = 15005834 }
      sbo.worldOffsetsFromMap = function() return 0 end; sbo.worldDraw = function() end; sbo.worldV = { map = 'Alyria' }
      LAY = {}; for i = 1, 3 do sbo.worldLayer(); LAY[i] = sbo.worldV.map end""")
    eq(list(o.ev("LAY").values()), ["Alyrian Underworld", "Sigil Underground", "Alyria"], "each layer in turn")
    # the room map on the find, switched to the world map: it opens there, marked
    o.lua("sbo.mapMode = 'local'; sbo.centerOn(2); sbo.worldDraw = function() end; sbo.mapSetMode('world')")
    eq((o.ev("sbo.worldV.map"), o.ev("sbo.worldV.cx"), o.ev("sbo.worldV.follow"), o.ev("sbo.worldFound[1]")), ("Alyrian Underworld", 5, False, 2), "the world map, on the find")


@test
def trip_leg_on_the_bar():
    # sbo go: the leg you're on shows at the right of the prompt bar, numbered, and goes when the trip's over
    o = Oven()
    o.lua("""MAPSTUB({ [1] = { e = 2 }, [2] = { e = 3 }, [3] = {} })
      getRoomArea = function() return 1 end; getRoomAreaName = function() return 'Towne' end; getRoomName = function(id) return 'room ' .. id end
      sbo.mapRoom = 1; gmcp.room = { info = { num = '1', wilds = 'false', zone = 'Towne' } }
      sbo.planTrip = function(here) if here == 1 then return { cost = 2, gold = 0, legs = {
          { kind = 'step', cmd = 'e', from = 1, to = 2 }, { kind = 'walk', from = 2, to = 3, n = 1 } } }
        else return { cost = 1, gold = 0, legs = { { kind = 'walk', from = 2, to = 3, n = 1 } } } end end
      STARTED = {}; sbo.legStart = function(leg) STARTED[#STARTED+1] = leg.kind end
      sbo.recallToAsk = function() return false end
      SEG = function() local t = {}; for _, s in ipairs(sbo.actionSegs(sbo.actionStatus()) or {}) do t[#t+1] = s[2] end; return table.concat(t) end
      sbo.trip = { targets = { 3 }, used = {}, legs = 0 }; sbo.tripContinue()""")
    eq(o.ev("SEG()"), "GO: room 1 → room 2   ", "the first leg of two")
    o.lua("sbo.mapRoom = 2; sbo.tripContinue()")
    eq(o.ev("SEG()"), "GO: room 2 → room 3   ", "the second")
    o.lua("sbo.stResting = { need = 900 }; sbo.stNow = function() return 615 end")
    eq(o.ev("SEG()"), "GO: room 2 → room 3 · resting 615/900 st   ", "resting for it: waiting, not stopped")
    o.lua("sbo.stResting = nil")
    # the game's way (a run) in another colour from Oven's own (a walk)
    o.lua("OWN = sbo.actionSegs(sbo.actionStatus())[2][1]; sbo.trip.curGame = true; GAME = sbo.actionSegs(sbo.actionStatus())[2][1]")
    eq(o.ev("OWN ~= GAME and GAME ~= nil"), True, "a run (the game's way) in another colour from a walk (Oven's)")
    o.lua("sbo.mapRoom = 3; sbo.tripContinue()")
    eq(o.ev("sbo.actionSegs(sbo.actionStatus())"), None, "gone on arrival")


@test
def go_resume_keeps_an_unmapped_feature_name():
    o = Oven()
    o.lua("""
      sbo.mapRoom = 1
      sbo.busyWhy = function() end
      sbo.followDirs = function() end
      sbo.sendOwn = function(cmd) SENT = cmd end
      sbo.goDirections("questmaster", "e, n")
      assert(SENT == "e" and sbo.dirWalk)
      local current = sbo.dirWalk
      for _, timer in pairs(timers) do
        if timer[1] == 6 then timer[2]() end
        if sbo.dirWalk ~= current then break end
      end
      assert(not sbo.dirWalk and sbo.lastRoute.status == "Stopped")
      sbo.mapRoom = 2
      sbo.mapRun = function(q) QUERY, FROM = q, sbo.mapRoom end
      sbo.command("go resume")
      assert(QUERY == "questmaster" and FROM == 2)
    """)


@test
def route_tab_highlights_the_active_leg():
    o = Oven()
    o.lua(r"""
      MAPSTUB({[1] = {e = 2}, [2] = {}, [3] = {}, [4] = {}})
      getRoomArea = function() return 1 end
      getRoomAreaName = function() return "Towne" end
      getRoomName = function(id) return "room " .. id end
      sbo.cfg.tabs = true
      sbo.mapRoom = 1
      sbo.recallToAsk = function() return false end
      sbo.planTrip = function(from, targets)
        local legs = {}
        if from == 1 then legs[#legs + 1] = {kind="step", cmd="e", from=1, to=2} end
        legs[#legs + 1] = {kind="run", name=from == 1 and "original" or "replanned", from=2, to=targets[1]}
        return {cost=2, gold=0, legs=legs}
      end
      sbo.legStart = function() end
      sbo.busyWhy = function() end
      sbo.pageShow = function(pg, lines, fmt, links)
        if pg == sbo.tripPg then panelText, panelLinks = table.concat(lines, "\n"):gsub("<%d+,%d+,%d+>", ""), links end
      end
      sbo.goToNow(4)
      assert(sbo.goAsk and not sbo.tripPg)
      assert(sbo.goAnswer("y"))
      function acceptTimer()
        local last = 0
        for id in pairs(timers) do last = math.max(id, last) end
        local callback = timers[last][2]
        timers[last] = nil
        callback()
      end
      acceptTimer()
      assert(sbo.tabOn == "route" and sbo.tripPg.container == sbo.tabPages.route and not sbo.tripPanel)
      assert(panelText:find("▶ e: ", 1, true) and panelText:find("run original", 1, true))
      sbo.traceRouteStep("e", 2)
      sbo.mapRoomId = function() return 2 end
      centerview = function() end
      sbo.onRoom()
      assert(sbo.lastRoute.trace.reported == 2)
      sbo.tabShow("view", true)
      sbo.mapRoom = 2
      sbo.tripContinue()
      -- (the step ended where planned: the approved run goes on, not planned again)
      assert(panelText:find("▶ run original", 1, true) and panelText:find("✓ e: ", 1, true))
      assert(not panelText:find("replanned", 1, true) and sbo.tabOn == "view")
      assert(panelText:find("Last command", 1, true) and panelText:find("Expected", 1, true)
        and panelText:find("Reported", 1, true) and panelText:find("#2", 1, true))
      sbo.mapRoom = 4
      sbo.tripContinue()
      assert(panelText:find("Arrived", 1, true) and panelText:find("✓ run original", 1, true))
      assert(not panelText:find("▶", 1, true))
      local lastRoute = panelText
      sbo.cfg.tabAuto = false
      sbo.mapRoom = 1
      sbo.goToNow(3)
      assert(panelText == lastRoute and sbo.goAnswer("n"))
      assert(panelText == lastRoute)
      sbo.goToNow(3)
      assert(panelText == lastRoute and sbo.goAnswer("y"))
      acceptTimer()
      assert(sbo.tabOn == "view" and sbo.tabNew.route)
      assert(panelText:find("room 3", 1, true) and not panelText:find("Arrived", 1, true))
      sbo.stopAll()
      assert(panelText:find("Stopped", 1, true) and panelText:find("room 3", 1, true) and not sbo.tabNew.route)
      assert(panelText:find("Stopped by the player.", 1, true))
      assert(not panelLinks)
      sbo.mapRoom = 2
      sbo.command("go resume")
      assert(not sbo.trip and sbo.goAsk.id[1] == 3)
      assert(sbo.goAsk.lines[1]:find("replanned", 1, true))
      assert(sbo.goAnswer("n") and sbo.lastRoute.status == "Stopped")
      sbo.command("go resume")
      assert(sbo.goAnswer("y"))
      acceptTimer()
      assert(sbo.trip.target == 3 and not sbo.lastRoute.status and not panelLinks)
      sbo.mapRoom = 3
      sbo.tripContinue()
      sbo.command("go resume")
      assert(sbo.lastRoute.status == "Arrived" and not sbo.goAsk and not panelLinks)
      sbo.cfg.tabs = false
      sbo.tripStart(4)
      assert(sbo.tripPanel.shown and sbo.tripPg.container == sbo.tripPanel)
      sbo.stopAll()
      assert(sbo.tripPanel.shown and panelText:find("Stopped", 1, true))
    """)


@test
def go_asks_where_is_first():
    # sbo go questmaster in Decara, with questmasters Oven knows of in other towns (recorded 2026-11-26: it planned a
    # trip to Maldra Keep): where is FIRST, its path walked; elsewhere only when the game knows none here
    o = Oven()
    o.lua("""MAPSTUB({ [1] = { w = 2 }, [2] = {}, [900] = {} }); getRoomArea = function(id) return id == 900 and 2 or 1 end
      getRoomAreaName = function(a) return a == 1 and 'Towne of Decara' or 'Maldra Keep' end; getRoomName = function(id) return 'room ' .. id end
      sbo.cfg.map = true; sbo.mapRoom = 1; gmcp.room = { info = { num = '1', wilds = 'false', zone = 'Towne of Decara' } }
      sbo.runTargets = function() return { { id = 900, why = '[Questmaster] Lord Maldra', rank = 1 } }, true end
      SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; sbo.busyWhy = function() return nil end
      sbo.quietly = function(cmd, kind, fn) SENT[#SENT+1] = cmd; QFN = fn end
      GONE = nil; sbo.goTo = function(t) GONE = t end""")
    # the town's list not known yet: where is (the list) first
    o.lua("sbo.command('go questmaster')")
    eq(o.ev("SENT[1]"), "where is", "the town's list first")
    # questmaster on the list: where is questmaster, its path walked
    o.lua("""for _, f in ipairs({ 'bank', 'questmaster' }) do sbo.dbx("INSERT INTO where_features (area, feature) VALUES ('Towne of Decara', %s)", f) end
      SENT = {}; QFN()""")
    eq(o.ev("SENT[1]"), "where is questmaster", "the game's path to the one here")
    o.lua("QFN({ 'You sense that questmaster may be located w, d, s.' })")
    eq((o.ev("SENT[2]"), o.ev("GONE")), ("w", None), "its path walked - not a trip to Maldra Keep")
    # "quest" is on the list too (the start of the word)
    o.lua("sbo.dirWalk = nil; SENT = {}; sbo.command('go quest')")
    eq(o.ev("SENT[1]"), "where is questmaster", "the start of a feature's name")
    # not on the town's list: not asked - the one Oven knows of elsewhere
    o.lua("sbo.dbx(\"DELETE FROM where_features WHERE feature = 'questmaster'\"); SENT = {}; GONE = nil; sbo.command('go questmaster')")
    eq((o.ev("#SENT"), o.ev("GONE and GONE[1]")), (0, 900), "not here: straight to the one elsewhere")
    # a town with nothing to find ("None around here"): remembered, not asked
    o.lua("""sbo.dbx("DELETE FROM where_features"); sbo.readWhere = sbo.readWhere
      local _, f, _, none = sbo.readWhere({ 'Where is what? Features that Towne of Decara might contain that you may be interested in:', '   None around here.', 'When you do find' }, 'x')
      sbo.cfg.whereNone = { ['Towne of Decara'] = none }
      SENT = {}; GONE = nil; sbo.command('go questmaster')""")
    eq((o.ev("#SENT"), o.ev("GONE and GONE[1]")), (0, 900), "a town with nothing: straight to the plan")
    o.lua("sbo.cfg.whereNone = nil")
    # in the wilds: not asked (they have no features)
    o.lua("SENT = {}; GONE = nil; gmcp.room.info.wilds = 'true'; sbo.command('go questmaster')")
    eq((o.ev("#SENT"), o.ev("GONE and GONE[1]")), (0, 900), "the wilds: straight to the plan")


@test
def go_uses_mapped_area_if_signpost_route_fails():
    o = Oven()
    o.lua("""
      MAPSTUB({[101] = {}, [102] = {}, [44168] = {}})
      getAreaTable = function() return { ["New Kolvir"] = 8 } end
      getAreaExits = function() return {44168} end
      searchRoom = function() return {} end
      sbo.cfg.map, sbo.mapRoom = true, 101
      sbo.signSave(102, "a signpost", {newkolvir = "west"})
      sbo.recallToAsk = function() return false end
      sbo.worldgateCells = function() return 1, 2, 0 end   -- (a worldgate reading: not what this is about)
      TRIED, SAYS = {}, {}
      sbo.planTrip = function(_, ids)
        TRIED[#TRIED + 1] = ids[1]
        if ROUTE and ids[1] == 44168 then return {legs = {}} end
      end
      sbo.log = function(text) SAYS[#SAYS + 1] = text end
      ROUTE = true
      sbo.command("go new kolvir")
      assert(#TRIED == 1 and TRIED[1] == 44168)
      sbo.runData().ends.newkolvir = 102
      TRIED = {}
      sbo.command("go new kolvir")
      assert(#TRIED == 2 and TRIED[1] == 102 and TRIED[2] == 44168)
      ROUTE = false
      sbo.command("go new kolvir")
      assert(SAYS[#SAYS]:find("Oven knows where new kolvir is, but found no route from here", 1, true))
      sbo.runData().ends.newkolvir = nil
      getAreaTable = function() return {} end
      sbo.command("go new kolvir")
      assert(SAYS[#SAYS]:find("no route from here to a signpost that lists 'newkolvir'", 1, true))
      sbo.mapRoom = 102
      sbo.runVia = function(plan) RUN = plan.name end
      sbo.command("go new kolvir")
      assert(RUN == "newkolvir")
    """)


@test
def named_town_accepts_an_alternate_gate_but_exact_room_continues():
    o = Oven()
    o.lua("""
      local origin, north, south = 1010000, 1010001, 1010002
      MAPSTUB({[101] = {}, [102] = {}, [103] = {}, [900] = {}})
      getRoomName = function(id) return "Room " .. id end
      getRoomArea = function(id) return id == 103 and 2 or 1 end
      getRoomAreaName = function(id) return id == 1 and "The Towne of New Rigel" or "Sigil" end
      sbo.cfg.map, sbo.cfg.signLook, sbo.mapRoom = true, false, origin
      sbo.runNames = function() return {newrigel = true, sigil = true} end
      sbo.runData().ends.newrigel = south
      sbo.allGates = function()
        return {{wild = north, room = 101}, {wild = south, room = 102}, {wild = 1010003, room = 103}}
      end
      sbo.recallToAsk = function() return false end
      getPath = function() speedWalkDir = {}; for i = 1, 50 do speedWalkDir[i] = "n" end; return true end
      PLANS, LEGS = {}, {}
      sbo.planTrip = function(here, ids)
        PLANS[#PLANS + 1] = ids
        if here == north then
          return {cost = 5, gold = 0, legs = {{kind = "step", from = north, to = 900, cmd = "s"}}}
        end
        local legs = {{kind = "run", from = origin, to = south, name = "newrigel"}}
        if ids[1] == 900 then legs[2] = {kind = "step", from = south, to = 900, cmd = "n"} end
        return {cost = 5, gold = 0, legs = legs}
      end
      sbo.legStart = function(leg, trip)
        LEGS[#LEGS + 1] = leg
        if leg.kind == "run" then
          sbo.running = {name = leg.name, from = origin, target = leg.to, trip = trip, started = true}
        end
      end
      sbo.runStart = function() error("a verified gate must not restart the run") end

      sbo.command("go new rigel")
      assert(sbo.goAsk.goalName == "new rigel" and #sbo.goAsk.id == 2)
      assert(sbo.goAsk.id[1] == south and sbo.goAsk.id[2] == north)
      assert(sbo.goAnswer("y")); runTimers()
      assert(#LEGS == 1 and sbo.trip.goalName == "new rigel")
      sbo.mapRoom = north
      sbo.runStopped(true); runTimers()
      assert(#LEGS == 1 and not sbo.trip)
      assert(sbo.lastRoute.status == "Arrived" and sbo.lastRoute.target == north)

      sbo.mapRoom = origin
      sbo.command("go 900")
      assert(#sbo.goAsk.id == 1 and sbo.goAsk.id[1] == 900 and not sbo.goAsk.goalName)
      assert(sbo.goAnswer("y")); runTimers()
      sbo.mapRoom = north
      sbo.runStopped(true); runTimers()
      assert(#LEGS == 3 and LEGS[3].from == north and LEGS[3].to == 900)
      assert(sbo.trip.target == 900)
    """)


@test
def go_resolves_verified_destinations():
    o = Oven()
    o.lua("""
      MAPSTUB({[10452] = {w = 10584}, [10584] = {}, [15572481] = {}})
      getRoomArea = function(id) return id == 15572481 and 2 or 1 end
      getRoomAreaName = function(id) return id == 2 and "Sigil Underground" or "Towne of Rune" end
      sbo.cfg.map = true; sbo.mapRoom = 10452
      gmcp.room = {info = {num = "10452", wilds = "false", zone = "Towne of Rune"}}
      sbo.busyWhy = function() end
      sbo.quietly = function(cmd, kind, fn) ASKED, QFN = cmd, fn end
      sbo.walkDirs = function(dirs) WALKED = dirs end
      sbo.runFrom = function(name) RUN = name end
      sbo.runNames = function() return {sigil = true, towerofart = true} end
      sbo.goTo = function(ids) GONE = type(ids) == "table" and ids[1] or ids end
      sbo.command("go Temple Crypts")
    """)
    eq(o.ev("ASKED"), "where is crypts", "verified Rune shorthand works without learned features")
    o.lua('QFN({"You sense that crypts may be located w."})')
    eq(o.ev("WALKED"), "w", "landmark only when there is no mapped entrance")
    o.lua("""
      ASKED = nil
      gmcp.room.info.zone = "Sigil"
      sbo.command("go Temple Crypts")
    """)
    assert not o.ev("ASKED") and not o.ev("GONE")
    o.lua("""
      local known = roomExists
      roomExists = function(id) return id == 23834 or known(id) end
      sbo.command("go Temple Crypts")
    """)
    eq((o.ev("GONE"), o.ev("ASKED")), (23834, None), "mapped entrance is the destination")
    o.lua('GONE = nil; sbo.command("go Sigil Underground")')
    assert not o.ev("GONE") and not o.ev("RUN")
    o.lua("""
      sbo.runTargets = function(q)
        assert(q:lower() == "sigil underground")
        return {{id = 15572481, why = "Sigil Underground (a way in)", rank = 0.6}}, true
      end
      sbo.command("go Sigil Underground")
    """)
    eq((o.ev("GONE"), o.ev("RUN")), (15572481, None), "use the separate underground map area")
    o.lua('sbo.command("go Sigil")')
    eq(o.ev("RUN"), "sigil", "exact signpost name still works")
    o.lua('sbo.command("go Tower of Art")')
    eq(o.ev("RUN"), "towerofart", "verified signpost alias")
    o.lua('RUN = nil; sbo.runTargets = function() return {} end; sbo.command("go Sigil Crypts")')
    assert not o.ev("RUN") and not o.ev("ASKED")


@test
def recall_from_recall_list():
    # where recall goes is what recall list says where you stand: planned only from there
    o = Oven()
    o.lua("""T0 = os.time(); os.time = function() return T0 end; sbo.cfg.recallReadyAt = nil
      MAPSTUB({ [10] = {}, [500] = { n = 501 }, [501] = {}, [600] = {} })
      getRoomArea = function(id) id = tonumber(id) if id == 10 then return 3 end return id < 600 and 1 or 2 end
      getRoomAreaName = function(a) return a == 1 and 'Maldra Keep' or (a == 3 and 'Far Away' or 'Elsewhere') end
      getRoomName = function(id) return id == 500 and 'Sanctuary' or ('room ' .. id) end
      searchRoom = function(q) if q == 'Sanctuary' then return { [500] = 'Sanctuary' } end return {} end
      sbo.travelLinks = function() return {} end; sbo.signposts = function() return {} end; sbo.cfg.clanHall = nil
      sbo.mapRoom = 10; gmcp.room = { info = { num = '10', wilds = 'false' } }""")
    o.feed("Available recall points:", "[1 ] Nearest recall point (Sanctuary in Maldra Keep)",
           "[2 ] Inn      (  , The Crazy Hermit's Shack, 1 room [1300, 688]) [Available until Wed Nov 25 22:39:25 2026]",
           '* Your default recall point is: #1: "Nearest recall point".', "<1hp 1sp 1st>")
    o.lua("sbo.recallListLines({ 'Available recall points:', '[1 ] Nearest recall point (Sanctuary in Maldra Keep)', '* Your default recall point is: #1: \"Nearest recall point\".' })")
    eq((o.ev("sbo.recallReading.name"), o.ev("sbo.recallReading.room")), ("Sanctuary in Maldra Keep", 10), "read, where you are")
    eq(o.ev("sbo.recallPointRoom(sbo.recallReading)"), 500, "found on the map by its name")
    kinds = lambda: [l.kind for l in o.ev("P.legs").values()]
    o.lua("P = sbo.planTrip(10, { 501 }, {})")
    eq(kinds(), ["recall", "walk"], "recall to the sanctuary, then on")
    # a recall point in the place you're already in: not used (only a walk saved, and recall gone for 10 minutes)
    o.lua("sbo.mapRoom = 499; MAP_EXITS[499] = { n = 500 }; sbo.roomGraphCache = nil; sbo.recallReading.room = 499; P = sbo.planTrip(499, { 501 }, {})")
    eq([l.kind for l in o.ev("P.legs").values()], ["walk"], "walked, not recalled")
    o.lua("sbo.mapRoom = 10; sbo.recallReading.room = 10")
    # read somewhere else: not used here
    o.lua("sbo.recallReading.room = 11; P = sbo.planTrip(10, { 501 }, {})")
    eq(o.ev("P"), None, "no reading here: no recall")
    o.lua("sbo.recallReading.room = 10")
    # cooling down: none
    o.feed("'Word of recall' cannot be used again for another 2min 5s.")
    eq(o.ev("sbo.cfg.recallReadyAt - T0"), 125, "the time left read")
    eq(o.ev("sbo.planTrip(10, { 501 }, {}).legs[1].kind"), "defaultrecall", "spell cooldown leaves the plain recall option")
    o.lua("T0 = T0 + 126; sbo.recallReading.at = T0")
    # sbo go: recall list asked first (the plan's more than a walk here), then the plan
    o.lua("""SENT = {}; sbo.sendOwn = function(c) SENT[#SENT+1] = c end; LOGS = {}; sbo.log = function(m) LOGS[#LOGS+1] = m end
      sbo.recallReading = nil; sbo.goTo(501)""")
    eq(o.ev("SENT[1]"), "recall list", "asked where recall goes from here")
    o.lua("sbo.recallListLines({ '[1 ] Nearest recall point (Sanctuary in Maldra Keep)', '* Your default recall point is: #1: \"x\".' })")
    assert any("→ Sanctuary in Maldra Keep (recall list" in plain(l) for l in o.ev("LOGS").values()), list(o.ev("LOGS").values())
    # going: cast, landed - the point's room learned, on from there
    o.lua("""CONT = 0; sbo.trip = { targets = { 501 }, used = {}, legs = 0 }; TC = sbo.tripContinue; sbo.tripContinue = function() CONT = CONT + 1 end
      P = sbo.planTrip(10, { 501 }, {}); sbo.legStart(P.legs[1], sbo.trip)""")
    eq(o.ev("SENT[#SENT]"), "cast 'word of recall'", "recall")
    o.lua("""centerview = function() end; sbo.mapRoomId = function() return 500 end; sbo.onRoom(); runTimers()""")
    eq((o.ev("sbo.cfg.recallPoints['Sanctuary in Maldra Keep']"), o.ev("CONT")), (500, 1), "learned, and on")
    o.lua("sbo.tripContinue = TC")
    o.set_gmcp("char.cast_finished", '{ casting_completed = "\'word of recall\' cast successful" }')
    o.lua("sbo.onGmcpCastFinished()")
    eq(o.ev("sbo.cfg.recallReadyAt - T0"), 600, "a recall that worked: 10 minutes")


@test
def default_and_nearest_recalls_use_separate_commands_and_landings():
    o = Oven()
    o.lua("""MAPSTUB({ [10] = {}, [500] = { n = 501 }, [501] = {}, [600] = { n = 601 }, [601] = {} })
      getRoomArea = function(id) return math.floor(id / 10) end
      getRoomAreaName = function(id) return 'Area ' .. id end
      getRoomName = function(id) return id == 500 and 'Sanctuary' or 'room ' .. id end
      searchRoom = function(q) return q == 'Sanctuary' and { [500] = 'Sanctuary' } or {} end
      sbo.travelLinks = function() return {} end
      sbo.signposts = function() return {} end
      sbo.mapRoom = 10
      gmcp.room = { info = { num = '10', wilds = 'false' } }
      sbo.characterName = 'visage'
      sbo.cfg.recallReadyAt = nil
      function RECALL_LIST()
        sbo.recallListLines({
          '[1 ] Nearest recall point (Sanctuary)',
          "[2 ] Player-home ( 4 Pratt Street , Visage's Player Homes - New Rigel Home, 4 rooms [801, 545])",
          [[* Your default recall point is: #2: "Visage's Player Homes - New Rigel Home".]]
        })
      end
      RECALL_LIST()
      sbo.rememberRecallPoint('defaultrecall', sbo.recallReading.default, 600)
      assert(sbo.recallPointRoom(sbo.recallReading.default, 'recall') == nil)
      sbo.rememberRecallPoint('recall', sbo.recallReading, 500)
      assert(sbo.planTrip(10, {501}, {}).legs[1].kind == 'recall')
      sbo.noteHomeExit({num=600, home={type='player-home'}, exits={n=601}}, {num=601}, {room=600, dir='north'})
      local plan = sbo.planTrip(10, {601}, {})
      assert(plan.legs[2].cmd == 'oven-home:n')
      assert(plan.legs[1].kind == 'defaultrecall')
      local rustPlan = sbo.routeSnapshotDecode('route 3 0 0|Recall 10 600 0 0 3 0 0 default',
        {}, 10, {600})
      assert(rustPlan.legs[1].kind == 'defaultrecall')
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
      sbo.trip = { targets = {600}, used = {}, legs = 0 }
      sbo.legStart(plan.legs[1], sbo.trip)
      assert(SENT[1] == 'recall' and sbo.trip.used.defaultrecall and not sbo.trip.used.recall)
      sbo.characterName = 'another'
      assert(not sbo.recallPointFor('defaultrecall', 10))
      RECALL_LIST()
      assert(not sbo.recallPointRoom(sbo.recallReading.default, 'defaultrecall'))
      sbo.trip, sbo.recallPending, sbo.recallReading = nil, nil, nil
      sbo.onSend(nil, 'recall')
      centerview = function() end
      sbo.mapRoomId = function() return 600 end
      gmcp.room.info = {num='600', home={type='player-home', address='4 Pratt Street'}, coord={x=801, y=545}}
      sbo.onRoom()
      for id, timer in pairs(timers) do if timer[1] == 0 then timers[id] = nil; timer[2]() end end
      assert(SENT[#SENT] == 'recall list')
      RECALL_LIST()
      assert(sbo.recallPointRoom(sbo.recallReading.default, 'defaultrecall') == 600)
    """)


@test
def switching_characters_restores_home_recall_before_planning():
    o = Oven()
    o.lua("""
      MAPSTUB({[10]={}, [20]={}, [30]={}, [600]={}, [601]={}})
      getRoomArea = function(id) return id end
      gmcp.char = {status={state='playing'}}
      local function home(landing, address, x, y)
        return {num=tostring(landing), home={type='player-condo', address=address},
          coord={x=x, y=y}}
      end
      local function recallList(address, x, y)
        sbo.recallListLines({
          '[1 ] Nearest recall point (Local Temple)',
          ('[2 ] Player-condo (%s, Home, 1 room [%d, %d])'):format(address, x, y),
          '* Your default recall point is: #2: "Home".'
        })
      end
      local function remember(name, address, x, y, landing)
        sbo.setCharacterName(name)
        recallList(address, x, y)
        local point = sbo.recallReading.default
        gmcp.room = {info=home(landing, address, x, y)}
        sbo.rememberRecallLanding('defaultrecall', point, landing)
        sbo.noteHomeExit({num=landing, home={type='player-condo'}, exits={s=601}},
          {num=601}, {room=landing, dir='south'})
      end
      sbo.mapRoom = 10
      remember('Softbuns', '70265 Condominium Tower', 695, 770, 600)
      remember('Other', 'Elsewhere Condo', 801, 545, 20)

      local finish, requested
      sbo.quietly = function(command, kind, callback)
        assert(command == 'score' and kind == 'score')
        requested, finish = true, callback
      end
      sbo.runRouteJob = function()
        assert(sbo.characterName)
        ROUTED = sbo.characterName
      end
      sbo.resetLogin(false)
      sbo.resetLogin(true)
      assert(not sbo.identifyLogin('Password:') and not requested)
      sbo.lastStatusPrompt = '<100hp>'
      -- (at login: the game's answer to a score sent during its MXP handshake - no name, and nothing asked again
      -- until sbo go)
      assert(sbo.identifyLogin('<100hp>') and requested)
      requested = false
      local before = 0; for _ in pairs(timers) do before = before + 1 end
      finish({'MXP 1.0 ENABLED', 'For a list of acceptable commands, type ?.'})
      assert(not sbo.characterName and sbo.loginIdentity and not requested, 'not given up, not asked again yet')
      local after = 0; for _ in pairs(timers) do after = after + 1 end
      assert(after == before, 'no retry timer')
      sbo.goToNow(601)
      assert(requested and not ROUTED, 'sbo go asks again')
      -- (failing again: that trip isn't planned without the name - it says so, and asks nothing more)
      requested = false
      local said = {}; local oldLog = sbo.log; sbo.log = function(m) said[#said+1] = m end
      finish({'For a list of acceptable commands, type ?.'})
      sbo.log = oldLog
      assert(not ROUTED and not requested, 'not planned nameless, no loop')
      assert(table.concat(said, ' '):find('type score', 1, true), 'tells you to type score')
      -- (score typed: its name line sets the character - planned)
      sbo.bossLine('Player Information for: Softbuns the Adventurer')
      sbo.runRouteJob = function() assert(sbo.characterName); ROUTED = sbo.characterName end
      sbo.goToNow(601)
      assert(ROUTED == 'softbuns' and not requested, 'planned with the name, no score sent')
      ROUTED = nil
      sbo.setCharacterName = sbo.setCharacterName
      sbo.characterName = nil
      sbo.goToNow(601)
      assert(requested and not ROUTED, 'the next sbo go asks again')
      finish({'Player Information for: Softbuns the Adventurer'})
      assert(ROUTED == 'softbuns')
      gmcp.room.info = {num='10', flags='indoors'}
      recallList('70265 Condominium Tower', 695, 770)
      assert(sbo.recallOptions(10, {})[1].to == 600)
      sbo.rememberRecallLanding('defaultrecall', sbo.recallReading.default, 10)
      assert(sbo.recallOptions(10, {})[1].to == 600, 'temple cannot overwrite the condo')

      sbo.resetLogin(true)
      gmcp.char.status.name = 'Other'
      sbo.onGmcpStatus()
      assert(sbo.characterName == 'other')
      recallList('70265 Condominium Tower', 695, 770)
      assert(#sbo.recallOptions(10, {}) == 0, "other character cannot use Softbuns' landing")
      recallList('Elsewhere Condo', 801, 545)
      assert(sbo.recallOptions(10, {})[1].to == 20)
    """)


@test
def npk_default_recall_routes_via_main_street():
    o = Oven()
    o.lua("""
      MAPSTUB({ [29940] = { n = 29930 }, [29930] = { s = 29940, e = 29931 },
        [29931] = {}, [600] = { n = 601 }, [601] = {} })
      getRoomArea = function(id) return id >= 29930 and 29 or 60 end
      sbo.mapRoom, sbo.characterName = 29940, 'visage'
      gmcp.room = { info = { num = '29940', flags = 'indoors, NPK' } }
      sbo.recallListLines({
        '[1 ] Nearest recall point (Swashbuckler’s Infirmary)',
        '[2 ] Player-home (New Rigel Home)',
        '* Your default recall point is: #2: "New Rigel Home".'
      })
      sbo.rememberRecallPoint('defaultrecall', sbo.recallReading.default, 600)
      sbo.noteHomeExit({num=600, home={type='player-home'}, exits={n=601}}, {num=601}, {room=600, dir='north'})
      local options = sbo.recallOptions(29940, {})
      assert(#options == 1 and options[1].from == 29930 and options[1].to == 600)
      local plan = sbo.planTrip(29940, {601}, {})
      assert(plan.legs[1].kind == 'walk' and plan.legs[1].to == 29930)
      assert(plan.legs[2].kind == 'defaultrecall' and plan.legs[2].to == 600)
      assert(plan.legs[3].cmd == 'oven-home:n')
      local decoded = sbo.routeSnapshotDecode(
        'route 4 2 0|Step 29940 29930 1 2 1 0 0 6e|Recall 29930 600 0 0 3 0 0 default',
        {}, 29940, {600})
      assert(decoded.legs[2].recallPoint.name == 'New Rigel Home')
      local trip = { targets = {328845}, used = {defaultrecall=true}, rest = plan }
      sbo.trip = trip
      sbo.recallPending = {kind='defaultrecall', from=29940}
      local resumed = false
      sbo.tripContinue = function() resumed = true end
      sbo.defaultRecallRefused()
      assert(not sbo.recallPending and not trip.rest and not trip.used.defaultrecall)
      assert(trip.used['defaultrecall:29940'] and trip.targets[1] == 328845)
      for _, timer in pairs(timers) do if timer[1] == 0 then timer[2]() end end
      assert(resumed)
      assert(sbo.recallOptions(29940, trip.used)[1].from == 29930)
      assert(#sbo.recallOptions(29940, {defaultrecall=true}) == 0)
    """)


@test
def recall_can_leave_an_npk_area_before_teleporting():
    o = Oven()
    o.lua("""
      local rooms = {[500] = {s=501}, [501] = {}}
      for room = 101, 116 do rooms[room] = {s=room+1} end
      rooms[117] = {s=3573738}
      MAPSTUB(rooms)
      getRoomArea = function(id) return id >= 101 and id <= 117 and 7 or 8 end
      sbo.allGates = function() return {{room=117, wild=3573738, out="s"}} end
      sbo.roomFlagsOf = function(id) return {tags={id <= 117 and "NPK" or "safe"}} end
      sbo.mapRoom, sbo.characterName = 101, "softbuns"
      gmcp.room = {info={num="101", flags="NPK"}}
      sbo.recallListLines({"[1 ] Nearest recall point (Maldra Keep)",
        "[2 ] Player-home (Rune Home)", '* Your default recall point is: #2: "Rune Home".'})
      sbo.rememberRecallPoint("defaultrecall", sbo.recallReading.default, 500)
      sbo.noteHomeExit({num=500, home={type="player-home"}, exits={s=501}}, {num=501}, {room=500, dir="south"})
      local options = sbo.recallOptions(101, {})
      assert(#options == 1 and options[1].from == 3573738 and options[1].to == 500)
      assert(#sbo.recallOptions(101, {["defaultrecall:3573738"]=true}) == 0)
    """)


@test
def a_refused_conditional_crossing_is_excluded_for_the_trip():
    o = Oven()
    o.lua("""
      sbo.mapRoom, sbo.trip = 62191, {used={}, targets={62036}, rest={}}
      gmcp.room = {info={num="62191", exits={w="62406"}}}
      sbo.sendOwn = function(command) SENT = command end
      sbo.tripContinue = function() REPLANNED = true end
      sbo.legStart({kind="step", cmd="oven-cross:w", from=62191, to=62406}, sbo.trip)
      assert(SENT == "w" and sbo.dirWalk.expected == 62406)
      line = "You try to grapple across, but lack of skill with the tool hampers your progress."
      sbo.onLine()
      assert(sbo.trip.used["exit:62191:oven-cross:w"] and not sbo.trip.rest and not sbo.dirWalk)
      runTimers()
      assert(REPLANNED)
    """)


@test
def rune_condo_recall_and_open_exit_are_plannable():
    o = Oven()
    o.lua("""
      MAPSTUB({[500] = {}, [81735] = {s=81734}, [81734] = {e=10480}, [10480] = {}})
      getRoomArea = function(id) return id == 500 and 5 or 10 end
      getRoomAreaName = function() return "Towne of Rune" end
      sbo.mapRoom, sbo.characterName = 500, "softbuns"
      sbo.recallListLines({
        "[1 ] Nearest recall point (Swashbuckler's Infirmary in Pirate's Cove)",
        "[2 ] Player-home ( 4 Pratt Street , Visage's Player Homes - New Rigel Home, 4 rooms [801, 545])",
        "[3 ] Player-condo ( 70265 Condominium Tower, Visage's Player Homes - Rune Home, 1 room [695, 770])",
        "[4 ] Player-condo ( 70271 Condominium Tower, Visage's Player Homes - Decara Home, 1 room [1576, 483])",
        [[* Your default recall point is: #3: "Visage's Player Homes - Rune Home".]]
      })
      local point = sbo.recallPointFor("defaultrecall", 500)
      assert(point.home and point.name == "70265 Condominium Tower")
      sbo.rememberRecallPoint("defaultrecall", point, 22180834)
      assert(#sbo.recallOptions(500, {}) == 0)
      local generation = sbo.routeSnapshotGeneration or 0
      sbo.noteHomeExit({num=22180834, home={type="player-condo"}, exits={s="81735", door={}}},
        {num=81735}, {room=22180834, dir="south"})
      local out = sbo.homeExitRows()[22180834]
      assert(out.cmd == "oven-home:open:s" and out.dest == 81735 and sbo.routeSnapshotGeneration > generation)
      local plan = sbo.planTrip(500, {10480}, {})
      assert(plan.legs[1].kind == "defaultrecall" and plan.legs[1].to == 22180834)
      assert(plan.legs[2].cmd == "oven-home:open:s" and plan.legs[3].to == 10480)
      sbo.trip, sbo.mapRoom = {used = {}}, 22180834
      sbo.walkDirs = function(dirs) assert(#dirs == 1 and dirs[1] == "s"); WALKED = true end
      sbo.legStart(plan.legs[2], sbo.trip)
      assert(WALKED and not sbo.homeExitPending)
      line = "Your default recall point has been set to 'Visage’s Player Homes - Decara Home'."
      sbo.onLine()
      assert(not sbo.recallReading)
    """)


@test
def secure_home_exit_waits_for_close_and_lock_before_continuing():
    o = Oven()
    o.lua("""
      SENT, CONT = {}, 0
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
      sbo.tripContinue = function() CONT = CONT + 1 end
      function START()
        sbo.mapRoom = 20014234
        sbo.trip = { used = {} }
        sbo.legStart({kind="step", cmd="oven-home:n", from=20014234, to=63916}, sbo.trip)
      end
      function NEXT()
        for id, timer in pairs(timers) do
          if timer[1] == 0 then timers[id] = nil; timer[2](); return end
        end
      end
      START()
      assert(table.concat(SENT,",") == "n")
      sbo.homeExitRoom(20014234)
      assert(#SENT == 1)
      sbo.mapRoom = 63916
      sbo.homeExitRoom(63916)
      NEXT()
      assert(table.concat(SENT,",") == "n,close south")
      assert(CONT == 0)
      sbo.homeExitLine("You close the door.")
      NEXT()
      assert(table.concat(SENT,",") == "n,close south,lock south")
      assert(CONT == 0)
      sbo.homeExitLine("You lock the door with a key for Visage's Player Homes - New Rigel Home.")
      NEXT()
      assert(CONT == 1)
      START()
      sbo.mapRoom = 63916
      sbo.homeExitRoom(63916)
      NEXT()
      local pending = sbo.homeExitPending
      timers[pending.timer][2]()
      assert(not sbo.trip and not sbo.homeExitPending and CONT == 1)
      assert(SENT[#SENT] == 'close south')
    """)


@test
def world_file_for_underworld():
    # GMCP's name for the underworld has "alyria" in it: its own map, not Alyria's
    o = Oven()
    eq(o.ev("sbo.worldFileFor('Alyrian Underworld').file"), "underworld.bmp", "the underworld")
    eq(o.ev("sbo.worldFileFor('Alyria').file"), "alyria.bmp", "Alyria")
    eq(o.ev("sbo.worldStacked('Alyria', 'Alyrian Underworld')"), True, "one above the other")


@test
def world_water_feature():
    # Irda's reef path (brown on the map, ~ water to the game): water, with its own colour showing through
    o = Oven()
    eq(o.ev("table.concat(sbo.worldWaterFeature('725d1d', { 30, 64, 145 }), ',')"), "67,77,92", "the brown path shows")
    eq(o.ev("table.concat(sbo.worldWaterFeature('20d558', { 30, 64, 145 }), ',')"), "30,64,145", "the sea as it was")
    eq(o.ev("table.concat(sbo.worldWaterFeature('845074', { 30, 64, 145 }), ',')"), "30,64,145", "the reef speckles as they were")


@test
def ride_landing_learned():
    # the worm to Sigil lands at its south gate signpost (the wilds), not in the town: learned, and used to plan
    o = Oven()
    home = o.L.globals().OVEN_TEST_HOME
    open(home + "/oven_record.txt", "w").write(
        "===== 2026-11-18 20:40:00 | cmd=buy token | room=10636\n"
        "Ganuk takes your payment and hands you a token for Sigil passage.\n"
        "===== 2026-11-18 20:40:09 | cmd=give token ganuk | room=10637\n"
        "Without hesitation, Ganuk crams you into the Iron Worm and closes the hatch.\n"
        "===== 2026-11-18 20:40:11 | cmd= | room=3908670\n"
        '@gmcp room.info = {["num"]="3908670",["zone"]="Alyria"}\n'
        "Before you can finish inhaling, the Iron Worm slams into the ground at break-neck speed, nearly giving you whiplash.\n"
        "===== 2026-11-18 20:40:12 | cmd=n | room=3906370\n"
        '@gmcp room.info = {["num"]="3906370",["zone"]="Alyria"}\n')
    eq(o.ev("sbo.rideLandImport()"), 1, "one ride read")
    o.lua("roomExists = function() return true end")
    eq(o.ev("sbo.rideLand('Iron Worm', 'Sigil')"), 3908670, "Sigil's worm lands at the south gate")
    eq(o.ev("sbo.rideLandImport()"), 0, "once")
    # live: a token bought, the worm comes down, the next room is where
    o.lua("sbo.currentRoom = function() return 40835 end; sbo.rideTicketNote('a token for Tellerium passage'); sbo.rideLine('Before you can finish inhaling, the Iron Worm slams into the ground at break-neck speed.')")
    eq(o.ev("sbo.rideLand('Iron Worm', 'Tellerium')"), 40835, "learned as it happens")


@test
def balloon_travel_uses_ground_platforms_and_waits_through_airborne_rooms():
    o = Oven()
    o.lua("""
      MAPSTUB({[62439]={}, [15897]={}, [15898]={}, [16091]={}, [41504]={}})
      getRoomName = function(id) return id == 16091 and 'Lowangen Hot Air Balloon Platform' or 'room ' .. id end
      getRoomArea = function(id) return id == 62439 and 21 or 44 end
      sbo.cfg.rideLands = {['balloon|lowangen']=15897}
      assert(sbo.rideLand('balloon', 'Lowangen') == 16091)
      assert(sbo.rideLand('balloon', 'New Rigel') == 62439)
      assert(sbo.rideLand('balloon', 'Tellerium') == 41504)
      sbo.travelLinks = function()
        return {{kind='balloon', shop=62439, shopName="Gellad's Balloonery", no=1, dest='Lowangen',
          area='Lowangen', areaId=44, cost=2500, board={}}}
      end
      local edge = assert(sbo.tripEdges(62439, 16091, {})[1])
      assert(edge.to == 16091 and edge.link.land == 16091)
      sbo.mapRoom = 62439
      sent, continued = {}, 0
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.tripContinue = function() continued = continued + 1 end
      sbo.trip = {}
      sbo.travelStart({legs={{link=edge.link}}}, 16091)
      assert(sent[1] == 'shop buy 1')
      sbo.travelLine('Gellad takes your payment and hands you a ticket to Lowangen.')
      sbo.travelOnRoom(15897)
      sbo.travelOnRoom(15898)
      assert(sbo.travel.stage == 'riding' and #sent == 1 and continued == 0)
      sbo.travelOnRoom(16091)
      assert(not sbo.travel and sbo.cfg.rideLands['balloon|lowangen'] == 16091)
      runTimers()
      assert(continued == 1 and #sent == 1)
      sbo.mapRoom = 62439
      sbo.travelStart({legs={{link=edge.link}}}, 16091)
      sbo.mapRoom = 16091
      sbo.travelOnRoom(16091)
      sbo.travelLine('Gellad takes your payment and hands you a ticket to Lowangen.')
      runTimers()
      assert(not sbo.travel and continued == 2)
    """)


@test
def bar_room_flags():
    o = Oven()
    o.lua("""sbo.cfg.bar = true; sbo.cfg.maxes = { hp = 300 }; sbo.lastPromptText = "[Library][SAFE]<291hp>"
      sbo.showBar(true)""")
    o.set_gmcp("room.info", '{ num = "28035", flags = "safe, high-regen, no-npcs, reinforced, library, indoors" }')
    o.lua("sbo.drawBar()")
    top = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "high-regen · no-npcs · reinforced" in top, top
    o.set_gmcp("room.info", '{ num = "917741", flags = "indoors, NPK", terraininfo = "diggable hard slippery salt-mineable freezing", minlevel = 1, maxlevel = 180 }')
    o.lua("sbo.drawBar()")
    top2 = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "lvl 1-180 · NPK · diggable · hard · slippery · salt-mineable · freezing" in top2, top2
    # kept with the flags, so it can be searched: sbo map highlight diggable
    o.lua("roomExists = function() return true end; sbo.noteRoomFlags(917741, '<291hp>')")
    eq(o.ev("sbo.dbRow('SELECT tags FROM room_flags WHERE room = 917741').tags"), "indoors,NPK,diggable,hard,slippery,salt-mineable,freezing", "stored")
    o.lua("getRoomName = function() return 'A Windswept Ice Tunnel' end; searchRoom = function() return {} end")
    eq(o.ev("sbo.runTargets('diggable')[1].id"), 917741, "found by it")
    assert "indoors" not in top and "library" not in top and "safe" not in top, f"left out, or the prompt shows it: {top}"
    o.lua('sbo.command("config bar.roomflags off")')
    top = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "high-regen" not in top, top


@test
def top_bar_practice_points():
    o = Oven()
    o.lua("""sbo.cfg.bar = true; sbo.lastPromptText = "<291hp>"; sbo.showBar(true)
      sbo.live.level, sbo.live.total = 80, 241
      function TOP()
        local text = {}
        for _, segment in ipairs(sbo.topBarSegs or {}) do text[#text+1] = segment[2] end
        return table.concat(text)
      end
      gmcp.char = gmcp.char or {}
      gmcp.char.worth = { pracs = "1205" }
      handlers["gmcp.char.worth"]()""")
    assert "L80 (241) · 1,205 pp" in o.ev("TOP()")
    o.lua('gmcp.char.worth.pracs = 0; handlers["gmcp.char.worth"]()')
    assert "0 pp" in o.ev("TOP()") and "1,205 pp" not in o.ev("TOP()")
    o.lua('sbo.cfg.barMode = "raw"; sbo.drawBar()')
    eq(o.ev("TOP()"), "0 pp", "raw prompt mode")
    o.lua("sbo.resetLogin(true)")
    eq(o.ev("TOP()"), "", "clear the old character's count")


@test
def next_quest_countdown():
    o = Oven()
    o.lua("""sbo.cfg.bar = true; sbo.cfg.barSession = true; sbo.cfg.maxes = { hp = 300 }; sbo.lastPromptText = "<291hp>"
      sbo.showBar(true); SAYS = {}; sbo.say = function(m) SAYS[#SAYS+1] = m end
      T0 = os.time(); os.time = function() return T0 end""")
    top = lambda: o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    o.block(["You have 19 Alyrian minutes remaining until you can request another quest.", "<291hp>"], ["quest request rewarding"])
    eq(o.ev("sbo.cfg.questNextAt - T0"), 19 * 15, "an Alyrian minute is 15 real seconds")
    assert "next quest 4:45" in top(), top()
    o.lua("T0 = T0 + 46; sbo.questNextTick()")
    assert "next quest 3:59" in top(), "counts itself down: " + top()
    o.block(["You have less than an Alyrian minute remaining until you can request another quest.", "<291hp>"], ["quest req"])
    eq(o.ev("sbo.cfg.questNextAt - T0"), 15, "less than a minute: 15 seconds at most")
    o.lua("T0 = T0 + 20; sbo.questNextTick()")
    assert "next quest ready" in top(), top()
    eq(list(o.ev("SAYS").values()), ["you can request another quest now"], "said once")
    o.lua("sbo.questNextTick()")
    eq(len(o.ev("SAYS")), 1, "only once")
    # quest info shows a quest the same way: not a quest taken
    o.block(["This quest [146] is called 'Prodigal Psionics',", "for Adventurers levels 90 to 120.", "<291hp>"], ["quest info 146"])
    assert "next quest ready" in top(), "quest info isn't taking one: " + top()
    o.block(["You ask Lord Vendredi for a quest.", "This quest [146] is called 'Prodigal Psionics',", "for Adventurers levels 90 to 120.",
             "You have 160 Alyrian minute remaining to complete this quest.", "<291hp>"], ["quest request rewarding"])
    eq(o.ev("sbo.cfg.questNextAt"), None, "a quest taken: gone")
    assert "next quest" not in top(), top()
    o.lua("sbo.cfg.questNextAt = T0 - 5"); o.block(["You undertake the quest 'Daily Quest - Feeding Hungry Mouths', #3519.", "<291hp>"], [])
    eq(o.ev("sbo.cfg.questNextAt"), None, "a quest handed to you: gone too")
    # 'ready' isn't kept forever
    o.lua("sbo.cfg.questNextAt = T0 + 30; T0 = T0 + 30 + 601; sbo.questNextTick()")
    eq(o.ev("sbo.cfg.questNextAt"), None, "ready shown ten minutes, then gone")


@test
def top_bar():
    o = Oven()
    o.lua("""sbo.cfg.bar = true; sbo.cfg.barSession = true; sbo.cfg.maxes = { hp = 300, sp = 700, st = 460 }
      sbo.lastPromptText = "[SAFE][Mail]<291hp 696sp 457st>"
      sbo.cfg.char = { level = 57, tnl = 12000 }
      sbo.showBar(true)""")
    top = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    bottom = o.ev("WIDGETS.ovenPromptBarLabel.html") or ""
    import re as _re
    bottom = _re.sub("<[^>]+>", "", bottom)
    assert "Mail" in top and "L57" in top and "xp/min" in top, top
    # where you are: the room's number; outside, its coordinates too
    o.set_gmcp("room.info", '{ num = 23335, coord = { id = -1, x = -1, y = -1 } }')
    eq(o.ev("(function() local t = {} for _, x in ipairs(sbo.roomSegs()) do t[#t+1] = x[2] end return table.concat(t) end)()"), "#23335", "a room")
    o.set_gmcp("room.info", '{ num = 2105636, coord = { id = 0, x = 812, y = 433 }, wilds = "true" }')
    eq(o.ev("(function() local t = {} for _, x in ipairs(sbo.roomSegs()) do t[#t+1] = x[2] end return table.concat(t) end)()"), "#2105636 · 812,433", "outside")
    o.lua("sbo.drawBar()")
    top = o.ev("(function() local t = {} for _, x in ipairs(sbo.topBarSegs or {}) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "#2105636 · 812,433" in top, top
    o.lua("sbo.expRate = function() return 376436.6 end")
    segs = o.ev("(function() local t = {} for _, x in ipairs(sbo.sessionSegs()) do t[#t+1] = x[2] end return table.concat(t) end)()")
    assert "6,273 xp/min" in segs and "xp/hr" not in segs, segs
    assert "SAFE" in bottom and "HP" in bottom and "Mail" not in bottom and "L57" not in bottom, bottom
    assert o.ev("WIDGETS.ovenSessionBarLabel.shown") and o.ev("getBorderTop()") > 0, "the top line takes room at the top"
    # rows left over (updates, Mudlet keeping the border): exactly one row at the very top, however many there were
    h = o.ev("getBorderTop()")
    for left in (h, 3 * h):
        o2 = Oven(prev="setBorderTop(%d)" % left)
        o2.lua("""sbo.cfg.bar = true; sbo.cfg.maxes = { hp = 300, sp = 700, st = 460 }; sbo.lastPromptText = "<291hp 696sp 457st>"; sbo.showBar(true)""")
        eq((o2.ev("getBorderTop()"), o2.ev("WIDGETS.ovenSessionBarLabel.y")), (h, 0), f"one row at the top (border was {left})")
    # the same background as the prompt bar, also after a colour change
    eq(o.ev("WIDGETS.ovenSessionBarLabel.css"), o.ev("WIDGETS.ovenPromptBarLabel.css"), "same colour")
    o.lua("sbo.command('bar bg 40 10 10')")
    eq(o.ev("WIDGETS.ovenSessionBarLabel.css"), o.ev("WIDGETS.ovenPromptBarLabel.css"), "same colour after a change")
    # top bar off, a row left over from before: given back
    o4 = Oven(prev="setBorderTop(40)")
    o4.lua("""sbo.cfg.bar = true; sbo.cfg.barTop = false; sbo.cfg.maxes = { hp = 300 }; sbo.lastPromptText = "<291hp>"; sbo.showBar(true)""")
    eq(o4.ev("getBorderTop()"), 0, "no leftover row")
    # off: all on the prompt bar again
    o.lua("sbo.command('config bar.top off')")
    bottom = _re.sub("<[^>]+>", "", o.ev("WIDGETS.ovenPromptBarLabel.html") or "")
    assert "Mail" in bottom and "L57" in bottom, bottom


@test
def prompt_stop_appears_for_cancelable_activity():
    o = Oven()
    o.lua("""
      sbo.cfg.bar = true
      sbo.lastPromptText = "<291hp 696sp 457st>"
      sbo.showBar(true)
      assert(not WIDGETS.ovenBarStop)
      local timer = tempTimer(10, function() error("watch should have stopped") end)
      sbo.mobWait = {timer=timer, mob="wise old hermit"}
      timers[sbo.barStopTimer][2]()
      assert(sbo.bar.html:find("WAIT: ", 1, true) and sbo.bar.html:find("wise old hermit", 1, true))
      sbo.mobWait.mob = "orca"
      timers[sbo.barStopTimer][2]()
      assert(sbo.bar.html:find("orca", 1, true) and not sbo.bar.html:find("wise old hermit", 1, true))
      local button = WIDGETS.ovenBarStop
      assert(button.shown and button.text == "Stop")
      getBorderSizes = function() return {left=30, right=50} end
      button.move = function(_, x, y) stopX, stopY = x, y end
      button.resize = function(_, w) stopW = w end
      sbo.bar.move = function(_, x, y) barX, barY = x, y end
      sbo.layoutBar()
      assert(stopX == 30 and stopY == barY and barX == stopX + stopW)
      button.click()
      assert(not sbo.mobWait and not timers[timer] and not button.shown and barX == stopX)
      assert(not sbo.bar.html:find("WAIT: ", 1, true))
      sbo.walk = {}
      timers[sbo.barStopTimer][2]()
      assert(button.shown)
      sbo.walk = nil
      timers[sbo.barStopTimer][2]()
      assert(not button.shown)
      sbo.cfg.barMode = "raw"
      sbo.goAsk = {}
      timers[sbo.barStopTimer][2]()
      assert(button.shown and sbo.bar.html:find("GO: ", 1, true) and sbo.bar.html:find("awaiting confirmation", 1, true))
      local buttonX, buttonY = stopX, stopY
      sbo.goAsk = nil
      sbo.lastRoute = { target = 73313 }
      sbo.finishRoute("Stopped", "stopped to heal")
      timers[sbo.barStopTimer][2]()
      assert(button.shown and button.text == "Resume" and stopX == buttonX and stopY == buttonY)
      sbo.goResume = function() RESUME_TARGET = sbo.lastRoute.target; sbo.goAsk = {} end
      button.click()
      assert(RESUME_TARGET == 73313)
      timers[sbo.barStopTimer][2]()
      assert(button.text == "Stop")
      sbo.goAsk = nil
      sbo.lastRoute.status = "Arrived"
      timers[sbo.barStopTimer][2]()
      assert(not button.shown)
      sbo.walk = {}
      timers[sbo.barStopTimer][2]()
      assert(button.shown and button.text == "Stop")
      sbo.walk = nil
      sbo.trip = {target = 73313}
      sbo.lastRoute = {target = 73313}
      button.click()
      assert(not sbo.trip and not button.shown and sbo.lastRoute.resumeDismissed)
      sbo.lastRoute = {target = 73313}
      sbo.finishRoute("Stopped", "stopped to heal")
      timers[sbo.barStopTimer][2]()
      assert(button.shown and button.text == "Resume")
      sbo.command("stop")
      assert(not button.shown and sbo.lastRoute.resumeDismissed)
      local refresh = sbo.barStopTimer
      sbo.showBar(false)
      assert(not button.shown and not timers[refresh])
    """)

@test
def bar_leaves_questions():
    o = Oven()
    o.lua('''sbo.cfg.bar = true; sbo.cfg.promptPattern = "[<?]"; GONE = {}
      local nop = function() end
      sbo.bar = { rawEcho = function(self, h) BAR = h end, move = nop, resize = nop, show = nop, hide = nop, setStyleSheet = nop }
      sbo.barRight = getBorderRight()
      deleteLine = function() GONE[#GONE + 1] = line end''')
    o.feed("[Mail]<291hp 696sp 457st>")
    eq(list(o.ev("GONE").values()), ["[Mail]<291hp 696sp 457st>"], "your prompt goes to the bar")
    o.lua("GONE = {}")
    o.feed("Do you really want to quit (y/N)?")
    eq(list(o.ev("GONE").values()), [], "a question stays in the game text")
    eq(o.ev("sbo.lastPromptText"), "[Mail]<291hp 696sp 457st>", "the bar keeps your last prompt")


@test
def notes_off_the_bar():
    o = Oven()
    o.lua('''sbo.cfg.bar = true; LOG = {}; sbo.log = function(m) LOG[#LOG + 1] = m end
      local nop = function() end
      sbo.bar = { rawEcho = function(self, h) BAR = h end, move = nop, resize = nop, show = nop, hide = nop, setStyleSheet = nop }
      sbo.lastPromptText = "[Mail]<291hp 696sp 457st>"
      sbo.quests = { ["52"] = { name = "Jail Time", total = 4, done = 1, phases = {} } }
      sbo.cfg.questPins = { ["52"] = true }
      CARDS = {}
      local old = Geyser.Label.new
      Geyser.Label.new = function(self, c, p) local t = old(self, c, p); t.rawEcho = function(x, m) CARDS[c.name] = m end; return t end
      sbo.notifyQuest("Jail Time: step 1 done (1/4)")
      sbo.notifyWalk("arrived")
      sbo.drawBar()''')
    bar = o.ev("BAR") or ""
    assert "step 1 done" not in bar and "arrived" not in bar, "nothing on the bar but the prompt"
    assert "step 1 done" in (o.ev("CARDS.ovenQuestLine1_1") or ""), "the quest note is on the quest HUD"
    assert any("walk arrived" in m for m in o.ev("LOG").values()), "the walk note is a line in the game text"


@test
def panel_layout_kept():
    o = Oven(before='''
      Adjustable.Container.new = function(self, o)
        local t = { name = o.name, gx = 100, gy = 50, gw = 400, gh = 300, saves = 0 }
        function t:show() end function t:hide() end
        function t:get_x() return t.gx end function t:get_y() return t.gy end
        function t:get_width() return t.gw end function t:get_height() return t.gh end
        local function px(v, total) if type(v) == "string" then return tonumber(v:match("[%d%.]+")) / 100 * total end return v end
        function t:move(x, y) t.gx, t.gy = px(x, 1600), px(y, 900) end
        function t:resize(w, h) t.gw, t.gh = px(w, 1600), px(h, 900) end
        function t:save() t.saves = t.saves + 1 end
        return t
      end''')
    o.lua('sbo.cfg.window = true; sbo.createWindow(); C = sbo.container')
    # you drag and resize the Inspector
    o.lua('C.gx, C.gy, C.gw, C.gh = 800, 90, 640, 450; sbo.panelsSave()')
    f = dict(o.ev("sbo.cfg.panels.ovenViewer").items())
    eq((round(f["x"], 3), round(f["w"], 3)), (0.5, 0.4), "saved as parts of the window")
    eq(o.ev("C.saves") >= 1, True, "Mudlet's own copy saved too")
    # something else moves it on connect; Oven puts it back
    o.lua('C.gx, C.gy = 0, 0; handlers["sysConnectionEvent"](); runTimers()')
    eq((round(o.ev("C.gx")), round(o.ev("C.gy"))), (800, 90), "put back after connecting")
    # a new session: the window is made in its saved place
    o.lua('sbo.container = nil; sbo.createWindow()')
    eq(round(o.ev("sbo.container.gx")), 800, "made where you left it")
    o.lua('sbo.command("layout reset")')
    eq(o.ev("sbo.cfg.panels"), None, "reset forgets it")


@test
def combat_aligned_is_opt_in_and_aligns_the_full_text():
    o = Oven()
    o.lua(r"""
      assert(not sbo.cfg.combatAligned)
      sbo.cfg.maxes = {hp = 1000}
      OUT, GAGGED = {}, {}
      sbo.combatEcho = function(segs) OUT[#OUT + 1] = segs end
      deleteLine = function() GAGGED[#GAGGED + 1] = line end
    """)
    attack = "You are jabbed on the torso by Ithilwen's pierce causing middling damage."
    o.feed(attack, "<1000hp 500sp 200st>")
    assert o.ev("#OUT == 0 and #GAGGED == 0")
    o.lua('sbo.command("config combat.aligned on")')
    assert o.ev("sbo.cfg.combatAligned")
    o.feed("You pay a wandering druidess 1,305 gold from your gold on hand.",
           "A wandering druidess begins casting a spell...",
           "<1000hp 500sp 200st>",
           "A wandering druidess has completed her casting.",
           "Your muscles surge with increased strength.",
           "<1000hp 500sp 200st>")
    o.lua("runTimers()")
    assert o.ev("#OUT == 0 and #GAGGED == 0")
    o.feed("<1000hp 500sp 200st>", attack, "|||||||||||||||| 76%", "<950hp 500sp 200st>")
    o.feed(attack, attack, "You fail to hit Ithilwen with your first attack.",
           "Ithilwen is cut on the arm with your telekinetic explosion causing 14% damage.",
           "Ithilwen begins casting a spell...", "Your shield shatters!", "|||||||||||| 62%", "<890hp 500sp 200st>")
    o.lua(r"""
      runTimers()
      local rendered = {}
      for _, seg in ipairs(OUT[2]) do rendered[#rendered + 1] = seg[2] end
      ROUND = table.concat(rendered)
      assert(OUT[2][1][2] == "Round 2:")
      local colors = {}
      for _, seg in ipairs(OUT[2]) do colors[seg[2]] = seg[1] end
      assert(colors["\n               Ithilwen begins casting a spell..."] == "magenta")
      assert(colors["  -6%"] == colors[" -14%"] and colors[" MISS"] ~= colors[" -14%"])
      for _, names in pairs(sbo.CLASS_SKILLS) do
        for name in names:gmatch("[^,]+") do
          local cell = sbo.combatCellName(name, 2)
          assert(#cell:gsub("[\128-\191]", "") <= 20 and cell:match(" x2$"), cell)
          local critical = sbo.combatCellName(name, 99, 20, 42)
          assert(#critical:gsub("[\128-\191]", "") <= 20 and critical:match(" x99/42$"), critical)
        end
      end
      for name in pairs(sbo.SKILL_REDUNDANCY) do
        assert(#sbo.combatCellName(name, 2):gsub("[\128-\191]", "") <= 20, name)
      end
    """)
    lines = o.ev("ROUND").splitlines()
    enemy, you = lines[1], lines[3]
    assert "-6%" in enemy and "~39% : pierce x2" in enemy and "-14%" in you
    assert "MISS : attack" in o.ev("ROUND") and "telekinetic explosi…" in o.ev("ROUND")
    assert enemy.index("|") == you.index("|") and enemy.index(": ", 8) == you.index(": ", 8)
    assert "62% -14%" in lines[-1] and "Ithilwen" in lines[-1]
    assert "Your shield shatters!" not in list(o.ev("GAGGED").values())


@test
def combat_aligned_recognizes_recorded_yeti_defenses_and_criticals():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      assert(sbo.alignedCombatLine("You skillfully sidestep out of the way of a savage yeti's first attack."))
      assert(sbo.alignedCombatLine("A savage yeti attempts to bash you over the head with their clenched fist, but misses."))
      assert(sbo.alignedCombatLine("A savage yeti fails to hit you with their attack."))
      assert(sbo.alignedCombatLine("You catch a savage yeti's frost on a shield of storms."))
      assert(sbo.alignedCombatLine("You are frozen on the head by a savage yeti's frost causing modest damage. [CRIT]"))
      assert(sbo.alignedCombatLine("A savage yeti is jabbed on the arm with your pierce causing extensive damage. [CRIT]"))
      local R = sbo.alignedCombat.pending
      assert(R.enemy[1].result == "DODGE")
      assert(R.enemy[2].result == "MISS" and R.enemy[2].name == "bash")
      assert(R.enemy[3].result == "MISS" and R.enemy[3].name == "attack")
      assert(R.enemy[4].result == "BLOCK" and R.enemy[4].name == "frost")
      assert(R.enemy[5].result == "CRIT" and R.enemy[5].name == "frost")
      assert(R.you[1].result == "CRIT" and R.you[1].name == "pierce")
      assert(R.enemyCrits == 1 and R.yourCrits == 1)
      assert(sbo.alignedCombatLine("A savage yeti is jabbed on the head with your pierce causing extensive damage. [CRIT]"))
      assert(R.you[1].count == 2 and R.yourCrits == 2)
      sbo.alignedCombatLine("<1000hp 500sp 200st>", true)
      assert(sbo.alignedCombat.enemyCrits == 1 and sbo.alignedCombat.yourCrits == 2)
      assert(not sbo.alignedCombatLine("You turn blue and shiver from the intense cold."))
      assert(not sbo.alignedCombatLine("A savage yeti has been slain!"))
      assert(sbo.alignedCombatLine("A savage yeti fails to hit you with their attack."))
      sbo.alignedCombatLine("<1000hp 500sp 200st>", true)
      assert(sbo.alignedCombat.enemyCrits == 0 and sbo.alignedCombat.yourCrits == 0)
    """)


@test
def combat_aligned_confirms_zero_hp_on_a_kill():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      OUT = {}
      sbo.combatEcho = function(parts) OUT[#OUT + 1] = parts end
    """)
    o.feed("A fluffy chicken is jabbed on the head with your pierce causing moderate damage.",
           "|||||||| 19%", "<1000hp 500sp 200st>",
           "A fluffy chicken is jabbed on the head with your pierce causing lethal damage.",
           "A fluffy chicken has been slain!",
           "<1000hp 500sp 200st>",
           "Your backstab annihilates a stone golem and it falls to the ground, dead.",
           "<1000hp 500sp 200st>",
           "A feral flower is jabbed on the head with your pierce causing lethal damage.",
           "|||||||| 15%", "<1000hp 500sp 200st>",
           "A feral flower has been slain!")
    o.lua("""
      runTimers()
      local function hpLine(round)
        for _, seg in ipairs(OUT[round]) do
          if seg[2]:find("▱", 1, true) then return seg[1], seg[2] end
        end
      end
      local red, zero = hpLine(2)
      assert(zero == sbo.enemyBar(0, 8) .. " 0%")
      assert(red == hpLine(1))
      assert(hpLine(3) == red and select(2, hpLine(3)) == zero)
      assert(hpLine(5) == red and select(2, hpLine(5)) == zero)
      assert(OUT[5][1][2] == "⚔ ")
      local measured, invented
      for _, seg in ipairs(OUT[2]) do if seg[2] == " -19%" then measured = true end end
      for _, seg in ipairs(OUT[3]) do if seg[2]:find("-100%", 1, true) then invented = true end end
      assert(measured and not invented)
    """)


@test
def combat_aligned_does_not_count_the_backstab_death_message_as_another_hit():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      assert(sbo.alignedCombatLine("A satisfied patron is jabbed on the torso with your pierce causing lethal damage."))
      assert(not sbo.alignedCombatLine("A satisfied patron has been slain!"))
      assert(sbo.alignedCombatLine("Your backstab annihilates a satisfied patron and it falls to the ground, dead."))
      local hits = sbo.alignedCombat.pending.you
      assert(#hits == 1 and hits[1].name == "backstab" and hits[1].count == 1)
    """)


@test
def combat_aligned_condenses_priestess_skill_messages_and_preserves_death():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      sbo.cfg.maxes = {hp = 2000}
      OUT, GAGGED = {}, {}
      sbo.combatEcho = function(segs)
        local text = {}
        for _, seg in ipairs(segs) do text[#text + 1] = seg[2] end
        OUT[#OUT + 1] = table.concat(text)
      end
      deleteLine = function() GAGGED[#GAGGED + 1] = line end
    """)
    who = "The High Priestess of Vandyne"
    status = who + " is in terrible condition."
    o.feed("<1695hp 1836sp 1133st>")
    o.lua('sbo.live.target = {name = "the High Priestess of Vandyne", pct = 25}')
    o.feed("You deliver a roundhouse kick to the High Priestess of Vandyne, connecting solidly.",
           who + " is smashed on the head with your bash causing moderate damage.",
           who + "'s fireshield erupts at your strike! You are burned on the dorsal-fin by the High Priestess of Vandyne's flames causing trivial damage.",
           "You fail to hit the High Priestess of Vandyne with your second attack.",
           status, who + " begins casting a spell...", "<363hp 1841sp 1151st>")
    o.feed("You are smashed on the head by the High Priestess of Vandyne's bash causing extensive damage.",
           "You panic, and attempt to flee.", "You have been slain!",
           "Your disembodied soul rises from your ravaged corpse.", "<2000hp 2000sp 1600st>")
    o.feed("Abandoning all strategy, you run headlong into Baron Rothchild, tackling him and punching him until your knuckles bleed.",
           "Your bash didn't seem to have any effect on Baron Rothchild.",
           "Baron Rothchild is blasted on the torso with your sonic wave causing lethal damage.",
           "Baron Rothchild has been slain!", "Baron Rothchild collapses lifeless to the ground.",
           "You take 886 gold coins.", "<2000hp 2000sp 1600st>")
    o.lua("runTimers()")
    first, second, third = list(o.ev("OUT").values())
    assert first.count("~43% : kick") == 1 and "USED" not in first and "~9% : fireshield" in first
    assert "begins casting a spell" in first and "25%" in first
    assert "Enemy:  -18%" in second and "+" not in second
    assert "IMMUN : lay out (bash)" in third and "~100% : lay out (soundwave)" in third and "0%" in third
    gagged = list(o.ev("GAGGED").values())
    assert status in gagged and "Baron Rothchild collapses lifeless to the ground." in gagged
    assert all(line not in gagged for line in (
        "You panic, and attempt to flee.", "You have been slain!",
        "Your disembodied soul rises from your ravaged corpse.", "You take 886 gold coins.",
        "Baron Rothchild has been slain!"))


@test
def combat_aligned_attributes_delayed_hp_without_splitting_mixed_damage():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      OUT, CRIT_GOLD = {}, false
      sbo.combatEcho = function(segs)
        local text = {}
        for i, seg in ipairs(segs) do
          text[#text + 1] = seg[2]
          if seg[2] == "1" and i > 1 and segs[i - 1][2]:match("pierce x3/$") then
            CRIT_GOLD = CRIT_GOLD or (seg[1] == segs[1][1] and seg[1] ~= segs[i - 1][1])
          end
        end
        OUT[#OUT + 1] = table.concat(text)
      end
    """)
    def sample(pct):
        o.lua('sbo.live.target = {name = "Baron Rothchild", pct = %d}' % pct)

    sample(100)
    o.feed("You fail to hit Baron Rothchild with your first attack.", "<1000hp 500sp 200st>")
    o.feed("Abandoning all strategy, you run headlong into Baron Rothchild, tackling him and punching him until your knuckles bleed.",
           "Your bash didn't seem to have any effect on Baron Rothchild.",
           "Baron Rothchild is blasted on the torso with your sonic wave causing huge damage.",
           "<1000hp 500sp 200st>")
    sample(73)
    o.feed("You fail to hit Baron Rothchild with your first attack.", "<1000hp 500sp 200st>")
    o.feed("Baron Rothchild is jabbed on the head with your pierce causing moderate damage.",
           "You fail to hit Baron Rothchild with your second attack.",
           "Baron Rothchild is jabbed on the arm with your pierce causing moderate damage. [CRIT]",
           "You deliver a roundhouse kick to Baron Rothchild, connecting solidly.",
           "Baron Rothchild is smashed on the head with your bash causing moderate damage.",
           "Baron Rothchild is jabbed on the torso with your pierce causing heavy damage.",
           "<1000hp 500sp 200st>")
    sample(48)
    o.feed("<1000hp 500sp 200st>")
    o.lua("runTimers()")
    opening, delayed, mixed = list(o.ev("OUT").values())
    assert "100%" in opening
    assert "lay out" in delayed and "73% -27%" in delayed and "-27% |" in delayed
    assert delayed.count("You:") == 1 and delayed.count("⚔") == 1
    assert "~45% : pierce x3/1" in mixed and "~43% : kick" in mixed
    assert o.ev("CRIT_GOLD")
    assert "HIT :" not in mixed and "⚔" not in mixed



@test
def combat_aligned_councilman_action_prompt_does_not_end_round():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      OUT, GAGGED = {}, {}
      sbo.combatEcho = function(segs)
        local text = {}
        for _, seg in ipairs(segs) do text[#text + 1] = seg[2] end
        OUT[#OUT + 1] = table.concat(text)
      end
      deleteLine = function() GAGGED[#GAGGED + 1] = line end
    """)
    target = "The Head Councilman"
    prompt = "<2304hp 1349sp 1048st>"
    condition = target + " looks pretty beaten up."
    o.lua('sbo.live.target = {name = "the Head Councilman", pct = 50}')
    o.feed(target + " is jabbed on the torso with your pierce causing great damage.",
           target + " has some very significant wounds and scratches.", prompt)
    o.feed("Abandoning all strategy, you run headlong into the Head Councilman, tackling him and punching him until your knuckles bleed.",
           target + " is smashed on the torso with your bash causing middling damage.",
           target + " is blasted on the torso with your sonic wave causing moderate damage.", condition, prompt)
    o.lua("for id, t in pairs(timers) do if t[1] == 0 then timers[id] = nil; t[2]() end end")
    eq(o.ev("#OUT"), 1, "lay out and its prompt do not produce another round")
    o.lua('sbo.live.target = {name = "the Head Councilman", pct = 37}')
    o.feed(target + " is jabbed on the torso with your pierce causing modest damage. [CRIT]",
           "You fail to hit the Head Councilman with your fourth attack.",
           "You are smashed on the head by the Head Councilman's bash causing middling damage.",
           "Your fireshield erupts as the Head Councilman strikes you! the Head Councilman is burned on the torso with your flames causing infinitesimal damage.",
           condition, "<1958hp 1349sp 1035st>")
    o.feed(target + " is jabbed on the head with your pierce causing modest damage.", condition, prompt)
    o.lua("runTimers()")
    first, second, third = list(o.ev("OUT").values())
    assert "50%" in first, first
    assert "Round 2:" in second and "lay out (soundwave)" in second and "37% -13%" in second, second
    assert "fireshield" in second, second
    assert second.count("⚔") == 1 and condition not in second, second
    assert "Round 3:" in third and "⚔" not in third and condition not in third, third
    assert list(o.ev("GAGGED").values()).count(condition) == 3, list(o.ev("GAGGED").values())


@test
def combat_aligned_condenses_confirmed_formation_activity():
    o = Oven()
    o.lua("""
      sbo.cfg.combatAligned = true
      OUT, GAGGED = {}, {}
      sbo.combatEcho = function(segs)
        local text = {}
        for _, seg in ipairs(segs) do text[#text + 1] = seg[2] end
        OUT[#OUT + 1] = table.concat(text)
      end
      deleteLine = function() GAGGED[#GAGGED + 1] = line end
    """)
    boss = "The Head Councilman"
    prompt = "([49%]Visage)<2397hp 1949sp 762st>"
    o.feed(prompt)
    o.lua('sbo.live.target = {name = "the Head Councilman", pct = 10}')
    o.feed("You fail to hit the Head Councilman with your first attack.", prompt)
    o.lua('sbo.live.target = {name = "the Head Councilman", pct = 2}')
    ally = boss + " is cut on the torso with Visage's slash causing heavy damage."
    struck = "Visage is cut on the head by the Head Councilman's slash causing modest damage."
    unrelated = boss + " is cut on the torso with a guard's slash causing heavy damage."
    o.feed(ally, ally, struck, "Visage carefully sidesteps out of the way of the Head Councilman's first attack.",
           unrelated, boss + " is jabbed on the arm with your pierce causing great damage.",
           boss + " is barely clinging to life.", prompt)
    o.feed(boss + " is jabbed on the arm with your pierce causing great damage.",
           boss + " is barely clinging to life.", prompt)
    o.lua('runTimers()')
    _, two, three = list(o.ev("OUT").values())
    assert "Visage dealt:" in two and "~48% : slash x2" in two, two
    assert "Visage took:" in two and "~35% : slash" in two and "DODGE : attack" in two, two
    rows = [line for line in two.splitlines() if line.startswith(("You:", "Visage dealt:", "Visage took:"))]
    assert len(rows) == 3 and len({(line.index("|"), line.index(" : ", line.index("|"))) for line in rows}) == 1, two
    assert all(line.index(" : ", line.index("|")) - line.index("|") == 7 for line in rows), two
    assert "~52% : pierce" in two and "-8% : pierce" not in two, two
    assert "2% -8%" in two and "last seen" not in two, two
    assert "⚔" not in three and "barely clinging" not in three, three
    gagged = list(o.ev("GAGGED").values())
    assert ally in gagged and struck in gagged and unrelated not in gagged


@test
def combat_aligned_saved_fight_replays():
    scenes = re.split(r"(?m)^=== (\w+) ===\n", Path(fixture("combat_verbose.txt")).read_text())
    expected = {
        "councilman": ("Ally dealt:", "Ally took:", "pierce x2/1", "0%"),
        "senator": ("pierce x2/1", "kick", "0%"),
        "ash_dragon_formation": ("Ally dealt:", "fireshield", "BLOCK : flames", "DODGE : attack", "MISS : attack", "0%"),
        "ash_dragon_first_fight": ("Ally dealt:", "fireshield", "0%"),
        "vandyne": ("casting", "corruption", "energy"),
        "thug": ("scalding water x2/1", "34%", "0%"),
        "backstab": ("~100% : backstab", "0%"),
        "baron": ("lay out (soundwave)", "73% -27%", "IMMUN"),
        "yeti": ("DODGE : attack", "PARRY : attack", "45% -9%", "Crits this fight · Enemy 1 · You 1"),
    }
    assert set(scenes[1::2]) == set(expected)
    for name, raw in zip(scenes[1::2], scenes[2::2]):
        o = Oven()
        o.lua("""
          sbo.cfg.combatAligned = true
          sbo.cfg.maxes = {hp = 2433}
          sbo.characterName = "Player"
          OUT, GAGGED = {}, {}
          sbo.combatEcho = function(parts)
            local text = {}
            for _, part in ipairs(parts) do text[#text + 1] = part[2] end
            OUT[#OUT + 1] = table.concat(text)
          end
          deleteLine = function() GAGGED[#GAGGED + 1] = line end
        """)
        for line in raw.splitlines():
            if line.startswith("@target "):
                _, pct, target = line.split(" ", 2)
                o.ev("function(pct, name) sbo.live.target = {pct = pct, name = name} end")(int(pct), target)
            elif line:
                o.feed(line)
        o.lua("runTimers()")
        text = "\n".join(o.ev("OUT").values())
        for result in expected[name]:
            assert result in text, f"{name}: missing {result!r}\n{text}"
        assert "Since last HP reading" not in text and "(last seen)" not in text, name
        gagged = list(o.ev("GAGGED").values())
        for line in raw.splitlines():
            if any(marker in line for marker in ("[WARDED]", "has been slain!", "boss loot",
                                                  "completed a part of quest", "panic", "disembodied soul")):
                assert line not in gagged, (name, line)
        if name == "ash_dragon_formation":
            retaliation = [line for line in raw.splitlines() if "fireshield erupts as" in line]
            assert retaliation and all(line in gagged for line in retaliation), retaliation


@test
def debug_combat_replays_a_local_save_in_isolation():
    o = Oven()
    o.lua("""
      sbo.cfg.window = true
      sbo.cfg.combatAligned = false
      sbo.viewCols = function() return 100 end
      sbo.viewAdd = function(entry) REPLAY = entry.lines end
      sbo.live.target = {name = "current live opponent", pct = 91}
      sbo.alignedCombat = {marker = true}
      sbo.combatEcho = function() error("replay sent output to the main window") end
      sbo.sendOwn = function() error("replay tried to send a game command") end
    """)
    path = Path(o.home, "oven_record.txt")
    path.write_text("""##### saved 2026-12-08 22:54:01 | Oven 1.99.287
===== 2026-12-08 22:53:50 | cmd=kick | room=40291
@gmcp char.lasttargeted = {["hp_percent"]=7,["short_descr"]="the Ash Dragon"}
@gmcp char.maxstats = {["maxhp"]=2397}
You join the melee opposing the Ash Dragon.
You deliver a roundhouse kick to the Ash Dragon, connecting solidly.
The Ash Dragon is smashed on the head with your bash causing moderate damage.
You fail to hit the Ash Dragon with your second attack.
([40%]Visage)<1593hp 1581sp 383st>
===== 2026-12-08 22:53:52 | cmd= | room=40291
The Ash Dragon is burned on the torso with Visage's acid causing lethal damage.
The Ash Dragon has been slain!
You take boss loot from the corpse of the Ash Dragon.
([41%]Visage)<1617hp 1584sp 420st>
===== 2026-12-08 22:54:00 | cmd=kick | room=40292
The Senator is smashed on the head with your bash causing heavy damage.
<1617hp 1584sp 420st>
##### end
""")
    o.lua(r"""
      sbo.command("debug combat ash dragon")
      assert(sbo.live.target.name == "current live opponent" and sbo.live.target.pct == 91)
      assert(sbo.alignedCombat.marker and not sbo.cfg.combatAligned)
      function replayText()
        local text = {}
        for _, row in ipairs(REPLAY) do
          local line = {}
          for _, chunk in ipairs(row) do line[#line+1] = chunk[2] end
          text[#text+1] = table.concat(line)
        end
        return table.concat(text, "\n")
      end
    """)
    replay = o.ev("replayText()")
    assert "Combat replay · the Ash Dragon" in replay and "Visage dealt:" in replay, replay
    assert "~43% : kick" in replay and "0% -7%" in replay, replay
    assert "You take boss loot" in replay and "connecting solidly" not in replay, replay
    assert "Senator" not in replay and "no confirmed ending" not in replay and "opening not confirmed" not in replay, replay
    o.lua('sbo.command("debug combat")')
    latest = o.ev("replayText()")
    assert "Combat replay · The Senator" in latest and "no confirmed ending in the save" in latest, latest


@test
def combat_mxp_lines():
    o = Oven()
    o.lua('''OUT = {}
      decho = function(w, t) if t == nil then t = w end OUT[#OUT + 1] = (t:gsub("<[^>]+>", "")) end
      local function round(t) gmcp.char = gmcp.char or {}; gmcp.char.combat_mxp = t; handlers["gmcp.char.combat_mxp"]() end
      -- as recorded: "a mental patient", a round where you hit and it missed
      round({ opponent_hp_percent = 27, opponent_hits = 0, your_hp_percent = 100, your_weapon_range = 2, you_defend = 0,
              opponent_misses = 1, opponent_name = "a mental patient", opponent_defends = 0, you_hit = 1, you_miss = 0, distance_to_opponent = 2 })
      round({ opponent_hp_percent = 5, opponent_hits = 1, your_hp_percent = 92, your_weapon_range = 2, you_defend = 1,
              opponent_misses = 0, opponent_name = "a mental patient", opponent_defends = 1, you_hit = 2, you_miss = 1, distance_to_opponent = 3 })''')
    o.feed("A mental patient has been slain!")
    o.L.execute("runTimers()")
    out = list(o.ev("OUT").values())
    eq(len(out), 3, f"two rounds and a summary: {out}")
    assert "a mental patient" in out[0] and "27%" in out[0] and "You:   1 hit" in out[0] and "Enemy: 0 hit · 1 missed" in out[0], out[0]
    assert 0 <= out[1].find("5% -22%") < out[1].find("a mental patient"), out[1]
    assert "92%" not in out[1] and "out of reach" in out[1], out[1]
    assert "slain" in out[2] and "2 rounds" in out[2] and "you hit 3/5" in out[2] and "it hit 1/3" in out[2], out[2]
    # the dummy fight, as recorded: you hit, you miss... then flee east - no char.status at all
    o.lua('''OUT = {}; gmcp.room = { info = { num = "10422", name = "Combat Training" } }
      local function round(hit) gmcp.char.combat_mxp = { opponent_hp_percent = 100, opponent_hits = 0, your_hp_percent = 100, your_weapon_range = 2,
        you_defend = 0, opponent_misses = 0, opponent_name = "a practice dummy", opponent_defends = 0, you_hit = hit, you_miss = 1 - hit, distance_to_opponent = 2 }
        handlers["gmcp.char.combat_mxp"]() end
      round(1); round(0); round(1)
      gmcp.room.info = { num = "10542", name = "Antechamber" }; handlers["gmcp.room.info"]()''')
    out = list(o.ev("OUT").values())
    eq(len(out), 4, f"three rounds and a summary: {out}")
    assert "you left" in out[3] and "3 rounds" in out[3] and "you hit 2/3" in out[3], out[3]
    # no rounds for a while (combat mode normal mid-fight): summary from the timer
    o.lua('OUT = {}; round = nil; gmcp.char.combat_mxp.opponent_name = "a rat"; handlers["gmcp.char.combat_mxp"](); runTimers()')
    out = list(o.ev("OUT").values())
    assert len(out) == 2 and "a rat" in out[1] and "1 round" in out[1], out
    # two at once, rounds alternating: no summary until each one is done
    o.lua('''OUT = {}
      local function round(name, hit) gmcp.char.combat_mxp = { opponent_hp_percent = 50, opponent_hits = 1, your_hp_percent = 90, your_weapon_range = 2,
        you_defend = 0, opponent_misses = 0, opponent_name = name, opponent_defends = 0, you_hit = hit, you_miss = 1 - hit, distance_to_opponent = 1 }
        handlers["gmcp.char.combat_mxp"]() end
      round("a goblin", 1); round("a wolf", 0); round("a goblin", 1); round("a wolf", 1)''')
    eq(len(list(o.ev("OUT").values())), 4, "four round lines, no summaries in between")
    o.feed("A goblin has been slain!")
    o.lua("runTimers()")
    out = list(o.ev("OUT").values())
    summ = [x for x in out if "rounds" in x or "round " in x and "·" in x]
    assert any("a goblin" in x and "slain" in x and "2 rounds" in x and "you hit 2/2" in x for x in out), out
    assert any("a wolf" in x and "2 rounds" in x and "you hit 1/2" in x for x in out), "the wolf's own summary (its rounds stopped)"
    o.lua('OUT = {}; sbo.command("combat off"); gmcp.char.combat_mxp.opponent_name = "a rat"; handlers["gmcp.char.combat_mxp"]()')
    eq(list(o.ev("OUT").values()), [], "sbo combat off")


@test
def combat_warnings_follow_the_named_opponent():
    o = Oven()
    o.lua('''OUT = {}
      decho = function(_, text) OUT[#OUT + 1] = text:gsub("<[^>]+>", "") end
      gmcp.char = {}
      selectSection = function() return false end
      function round(name)
        gmcp.char.combat_mxp = { opponent_name = name, opponent_hp_percent = 50 }
        handlers["gmcp.char.combat_mxp"]()
      end
      round("Sir Tristan")
      round("the cloaker")
      gmcp.char.opponent_casting = {opponent_casting = "Opponent Sir Tristan casts"}
      handlers["gmcp.char.opponent_casting"]()
      assert(OUT[#OUT]:find("begins casting a spell", 1, true))
      assert(OUT[#OUT]:find("Sir Tristan", 1, true))
      local n = #OUT
      sbo.combatWarningLine("Sir Tristan begins casting a spell...")
      assert(#OUT == n, "GMCP and text describe the same cast")
      sbo.combatWarningLine("Hidden in the shadows, the cloaker prepares to strike you.")
      assert(OUT[#OUT]:find("prepares to strike", 1, true))
      assert(OUT[#OUT]:find("the cloaker", 1, true))
      round("Sir Tristan")
      assert(not OUT[#OUT]:find("begins casting", 1, true))
      assert(OUT[#OUT]:find("Round 2:", 1, true) < OUT[#OUT]:find("Enemy:", 1, true))
      assert(OUT[#OUT]:find("Enemy:", 1, true) < OUT[#OUT]:find("You:", 1, true))
      assert(OUT[#OUT]:find("You:", 1, true) < OUT[#OUT]:find("⚔", 1, true))''')


@test
def combat_line_in_place():
    o = Oven()
    # a fake main window: decho appends to BUF, the last entry is the line being written
    o.lua('''BUF = { "" }
      decho = function(w, t) if t == nil then t = w end t = t:gsub("<[^>]+>", "")
        local parts = {} for seg in (t .. "\\n"):gmatch("([^\\n]*)\\n") do parts[#parts + 1] = seg end
        BUF[#BUF] = BUF[#BUF] .. parts[1]
        for i = 2, #parts do BUF[#BUF + 1] = parts[i] end end
      getCurrentLine = function() return BUF[#BUF] end
      function GAME(t) BUF[#BUF] = BUF[#BUF] .. t; BUF[#BUF + 1] = "" end
      function ROUND(pct, dist) gmcp.char = gmcp.char or {}; gmcp.char.combat_mxp = { opponent_hp_percent = pct, opponent_hits = 0,
        your_hp_percent = 100, your_weapon_range = 2, you_defend = 0, opponent_misses = 1, opponent_name = "a mental patient",
        opponent_defends = 0, you_hit = 1, you_miss = 0, distance_to_opponent = dist or 2 }; handlers["gmcp.char.combat_mxp"]() end
      sbo.lastPromptText = "<281hp 696sp 457st>"''')
    o.lua('ROUND(90); GAME(""); GAME("<281hp 696sp 457st>"); ROUND(70); GAME(""); ROUND(50)')
    buf = [x for x in o.ev("BUF").values() if x.strip()]
    fights = [x for x in buf if x.startswith("⚔")]
    eq(len(fights), 1, f"one line for the fight: {buf}")
    assert "50%" in fights[0] and "-20%" in fights[0] and "Round 3:" in buf and "~3 to go" in fights[0], fights[0]
    assert "<281hp" in buf[0], f"the prompt stays: {buf}"
    # other game text in between: a new line from then on
    o.lua('GAME("A mental patient screams in pain."); ROUND(40, 3)')
    fights = [x for x in o.ev("BUF").values() if x.startswith("⚔")]
    eq(len(fights), 2, "a new line after other text")
    assert "out of reach (3 › 2)" in fights[1], fights[1]
    # killed: the exp and gold go in the summary, which takes the fight line's place
    o.feed("A mental patient has been slain!")
    o.feed("You receive 1,444 experience points.")
    o.feed("You take 146 gold coins.")
    o.lua("runTimers()")
    fights = [x for x in o.ev("BUF").values() if x.startswith("⚔")]
    eq(len(fights), 2, f"the summary replaced the live line: {fights}")
    s = fights[1]
    assert "slain" in s and "4 rounds" in s and "+1,444 xp" in s and "+146 gold" in s, s


@test
def combat_bar():
    o = Oven()
    o.lua('''sbo.cfg.bar = true; BARS = {}
      local nop = function() end
      sbo.bar = { rawEcho = function(self, h) end, move = nop, resize = nop, show = nop, hide = nop, setStyleSheet = nop }
      local old = Geyser.Label.new
      Geyser.Label.new = function(self, c, p) local t = old(self, c, p)
        t.rawEcho = function(x, m) BARS[c.name] = (m:gsub("<[^>]+>", "")) end
        t.move = function(x, a, b) t.y = b end; t.resize = nop; t.show = function() t.shown = true end; t.hide = function() t.shown = false end
        return t end
      decho = nop
      function ROUND(name, pct, hit) gmcp.char = gmcp.char or {}; gmcp.char.combat_mxp = { opponent_hp_percent = pct, opponent_hits = 0, your_hp_percent = 100,
        your_weapon_range = 2, you_defend = 0, opponent_misses = 1, opponent_name = name, opponent_defends = 0, you_hit = hit, you_miss = 1 - hit,
        distance_to_opponent = 1 }; handlers["gmcp.char.combat_mxp"]() end
      ROUND("a mental patient", 62, 1)''')
    bar = o.ev("BARS.ovenCombatBarLabel") or ""
    assert "62%" in bar and "a mental patient" in bar and bar.index("62%") < bar.index("a mental patient"), f"health bar, then the name: {bar}"
    assert "you hit 1/1" in bar, bar
    eq(o.ev("sbo.cbar.shown"), True, "shown while fighting")
    eq(o.ev("sbo.cbar.y < 900 - 20"), True, "above the prompt bar")
    o.lua('gmcp.char.combat_mxp.opponent_hp_percent = 50; gmcp.char.combat_mxp.distance_to_opponent = 3; handlers["gmcp.char.combat_mxp"]()')
    bar = o.ev("BARS.ovenCombatBarLabel")
    assert "-12%" in bar and "OUT OF REACH (3 › 2)" in bar and "~5 to go" in bar, bar
    o.lua('ROUND("a wolf", 30, 0)')
    bar = o.ev("BARS.ovenCombatBarLabel")
    assert bar.index("a wolf") < bar.index("others:") < bar.index("a mental patient 50%"), f"the latest in full, the other compressed: {bar}"
    # twenty of them: as many as fit, lowest health first, then "+N more"
    o.lua('for i = 1, 20 do ROUND("a goblin " .. i, 100 - i * 4, 1) end; ROUND("a wolf", 30, 1)')
    bar = o.ev("BARS.ovenCombatBarLabel")
    assert "more" in bar and len(bar) < 200, f"fits on one line: {bar}"
    others = bar.split("others: ")[1]
    assert others.startswith("a goblin 20 20%"), f"lowest health first: {others}"
    o.feed("A mental patient has been slain!"); o.feed("A wolf has been slain!")
    o.lua("for i = 1, 20 do line = 'A goblin ' .. i .. ' has been slain!'; sbo.onLine() end")
    eq(o.ev("sbo.cbarShown"), False, "gone the moment the last one dies (no timers run)")
    o.lua("runTimers()")
    eq(o.ev("sbo.cbar.shown"), False, "gone once the fights are over")
    o.lua('sbo.command("combat bar off"); ROUND("a rat", 90, 1)')
    eq(o.ev("sbo.cbar.shown"), False, "sbo combat bar off")


@test
def background_capture_cancel_keeps_next_reply():
    for kind, fetch in (("help", "helpFetch"), ("skills", "classFetch")):
        o = Oven()
        o.lua(f"""
          sbo.quietNext = {{kind = "{kind}", fn = function() end}}
          sbo.start("{kind}", "", "{kind}")
          sbo.cap.idleTimer = tempTimer(0.4, function() sbo.finish("idle") end)
          idle, hard = sbo.cap.idleTimer, sbo.cap.maxTimer
          sbo.{fetch} = {{saved = 0}}
          sbo.onSend("sysDataSendRequest", "score")
        """)
        eq(o.ev("sbo.cap.kind"), "score", "your reply is active")
        assert o.ev("timers[idle] == nil and timers[hard] == nil")


@test
def route_eta_learns_stationary_stamina_recovery():
    o = Oven()
    o.lua("""
      local t, st = 100, 1
      getEpoch = function() return t end
      sbo.characterName, sbo.mapRoom = "softbuns", 22180834
      sbo.stNow = function() return st end
      sbo.fighting = function() return false end
      sbo.stWalkInPerRoom = function() return 2 end
      sbo.cfg.maxes = {st = 1400}
      sbo.stObserveRecovery()
      t, st = 104, 73
      sbo.stObserveRecovery()
      local model = sbo.routeRecovery()
      assert(model.passive == 18 and model.walkCost == 2)
      local left, rest = sbo.routeLegRecovery(model, 1, {kind="walk", n=6, cost=30, seconds=4})
      assert(left == 94 and math.abs(rest - 33/18) < 0.001)
      sbo.runNeed = function() return 86 end
      left, rest = sbo.routeLegRecovery(model, left, {kind="run", cost=65, seconds=9})
      assert(left == 29 and rest == 0)
    """)


@test
def go_ranks_elapsed_time_and_adds_rest():
    o = Oven()
    o.lua("""
      MAPSTUB({[1] = {e = 2, n = 20}, [2] = {e = 3}, [3] = {e = 4}, [4] = {e = 5},
        [5] = {e = 6}, [6] = {e = 7}, [7] = {e = 8}, [8] = {e = 9}, [9] = {}, [20] = {}})
      getRoomArea = function() return 1 end
      getRoomName = function(id) return tostring(id) end
      getRoomAreaName = function() return "A test area" end
      sbo.allGates = function() return {} end
      sbo.isWildRoom = function() return false end
      sbo.worldPos = function() end
      sbo.terrainCosts = function() return {["@run"] = {avg = 0.2, n = 2}}, {} end
      sbo.terrainTypical = function() return 10 end
      sbo.stRunRooms = function() return 60, true end
      sbo.tripEdges = function() return {{from = 20, to = 9, run = "rune"}} end
      sbo.stNow = function() return ST end
      sbo.stWalkInPerRoom = function() return 10 end
      sbo.runNeed = function() return 34 end
      ST = 120
      FAST = sbo.planTrip(1, {9})
      ST = 1
      REST = sbo.planTrip(1, {9})
    """)
    eq(o.ev("FAST.legs[1].kind"), "walk")
    eq((o.ev("FAST.cost"), o.ev("FAST.seconds")), (80, 3.2))
    eq(o.ev("REST.legs[2].kind"), "run")
    eq(o.ev("REST.cost"), 22)
    eq(round(o.ev("REST.seconds"), 1), 15.6, "rest time is included at the guarded legs")
    assert "about 16s · about 22 stamina" in o.ev("select(2, sbo.planLines(REST))")
    o.lua("sbo.cfg.tripRest = false; N = sbo.planTrip(1, {9})")
    eq(o.ev("N.legs[1].kind"), "walk")
    o.lua("""sbo.TRIP_WALK_SECONDS = 1; sbo.TRIP_RUN_SECONDS = 1
      sbo.stRunRooms = function() return 5, true end
      TIE = sbo.planTrip(1, {9})""")
    eq(o.ev("TIE.legs[2].kind"), "run", "equal times favor lower stamina")
    eq(o.ev("TIE.seconds"), 8)


@test
def go_checks_unmeasured_runs_before_routing_through_avarice():
    o = Oven()
    o.lua("""
      roomExists = function() return false end
      sbo.isWildRoom = function() return false end
      sbo.cellRoom = function() end
      sbo.allGates = function() return {} end
      sbo.worldgateCells = function() end
      sbo.worldPos = function(id)
        return ({[1900988] = {map = "Alyria", x = 654, y = 365},
          [2377105] = {map = "Alyria", x = 671, y = 572},
          [2809518] = {map = "Alyria", x = 684, y = 760}})[id]
      end
      sbo.runData = function()
        return {ends = {rune = 2809518, avarice = 2377105},
          endsFrom = {rune = {["1900988"] = 2809518, ["2377105"] = 2809518}},
          routes = {rune = {["1900988"] = {["paved road"] = DIRECT}, ["2377105"] = {["paved road"] = 206}}}}
      end
      sbo.tripEdges = function()
        return {{from = 1900988, to = 2809518, run = "rune"}, {from = 1900988, to = 2377105, run = "avarice"},
          {from = 2377105, to = 2809518, run = "rune"}}
      end
      ROAD_CALLS = 0
      sbo.roadRooms = function(map, x0, y0, x1, y1, margin, knownOnly)
        assert(map == "Alyria" and y0 == 365 and y1 == 572 and knownOnly)
        ROAD_CALLS = ROAD_CALLS + 1
        return 640
      end
      DIRECT = 495
      P = sbo.planTrip(1900988, {2809518})
      assert(#P.legs == 1 and P.legs[1].name == "rune" and P.legs[1].rooms == 495)
      assert(ROAD_CALLS == 0, "no road search needed for a detour that already loses")
      DIRECT = 700
      P = sbo.planTrip(1900988, {2809518})
      assert(#P.legs == 1 and P.legs[1].name == "rune" and ROAD_CALLS == 1)
      DIRECT = 1300
      P = sbo.planTrip(1900988, {2809518})
      assert(#P.legs == 2 and P.legs[1].name == "avarice" and P.legs[1].rooms == 640)
    """)


@test
def go_prefers_routes_within_total_fare():
    o = Oven()
    o.lua("""
      roomExists = function() return false end
      sbo.worldPos = function() end
      sbo.isWildRoom = function() return false end
      sbo.allGates = function() return {} end
      sbo.goldOnHand = function() return PURSE end
      sbo.tripEdges = function()
        return {
          {from=1, to=2, seconds=1, link={cost=7}},
          {from=1, to=2, seconds=2, link={cost=3}},
          {from=2, to=3, seconds=1, link={cost=6}},
          {from=1, to=3, seconds=5, link={cost=0}},
        }
      end
      function PLAN(gold)
        PURSE = gold
        local p = sbo.planTrip(1, {3}, {})
        return p.gold, #p.legs
      end
    """)
    eq(o.ev("PLAN(nil)"), (13, 2), "unknown purse: quickest route")
    eq(o.ev("PLAN(10)"), (9, 2), "a slower leg leaves enough for the next ticket")
    eq(o.ev("PLAN(8)"), (0, 1), "the whole route has to fit")
    eq(o.ev("PLAN(0)"), (0, 1), "zero cash")


@test
def go_checks_matches_beyond_the_shortlist():
    o = Oven()
    o.lua("""
      MAPSTUB({[1]={}, [10]={}, [20]={}})
      getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne" end
      getRoomName = function(id) return "room " .. id end
      sbo.mapRoom = 1
      sbo.recallToAsk = function() return false end
      sbo.goldOnHand = function() return 5 end
      function OFFER(tooDear)
        sbo.planTrip = function(_, ids)
          if ids[1] == 2 and tooDear then
            return {gold=10, cost=1, legs={{kind="step", from=1, to=10, cmd="e"}}}
          end
          if ids[1] == 10 then
            return {gold=0, cost=2, legs={{kind="step", from=1, to=20, cmd="e"}}}
          end
        end
        sbo.goToNow({2,3,4,5,6,7,8,9,10,20})
        return sbo.goAsk.id[1]
      end
    """)
    eq(o.ev("OFFER(false)"), 20, "first shortlist disconnected")
    eq(o.ev("OFFER(true)"), 20, "first shortlist unaffordable")


@test
def go_asks_again_when_the_approved_route_changes():
    for changed in ("ride", "fare", "recall", "clan"):
        o = Oven()
        o.lua("""
          MAPSTUB({[1]={}, [2]={}, [3]={}, [4]={}})
          getRoomArea = function() return 1 end; getRoomAreaName = function() return "Towne" end
          getRoomName = function(id) return "room " .. id end
          sbo.mapRoom = 1
          sbo.recallToAsk = function() return false end
          local step = {kind="step", from=1, to=2, cmd="e"}
          local ride = {kind="ride", from=2, to=3, link={key="ticket", cost=5}}
          initial = {cost=2, gold=5, legs={step, ride}}
          replans = {
            ride = {kind="ride", from=4, to=3, link={key="other", cost=5}},
            fare = {kind="ride", from=4, to=3, link={key="ticket", cost=7}},
            recall = {kind="recall", from=4, to=3, name="home"},
            clan = {kind="clan", from=4, to=3},
          }
          sbo.planTrip = function() return initial end
          started = {}
          sbo.legStart = function(leg) started[#started+1] = leg end
          sbo.goToNow(3)
          function ANSWER(cmd)
            assert(sbo.goAnswer(cmd))
            local last = 0
            for id in pairs(timers) do last = math.max(id, last) end
            timers[last][2]()
          end
          ANSWER("y")
          sbo.mapRoom = 4   -- not where the step was meant to end (2): planned again
        """)
        o.lua(f"""
          local leg = replans.{changed}
          sbo.planTrip = function() return {{cost=1, gold=sbo.legFare(leg), legs={{leg}}}} end
          sbo.tripContinue()
        """)
        assert o.ev("sbo.trip == nil and sbo.goAsk.resume ~= nil and #started == 1"), changed
        o.lua('ANSWER("y")')
        eq(o.ev("#started"), 2, f"resumed after approving {changed}")
        eq(o.ev("sbo.trip.legs"), 2, "kept the trip's progress")


@test
def roam_tracks_each_place_and_stops_when_found():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.roamDbReady()
      for _, e in ipairs({ {1001, 500, 'Goblam'}, {1002, 501, 'Goblam'}, {1003, 600, 'Renn'}, {1004, 700, 'Vaatt'} }) do
        sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (%s, %s, 'n', 'Sigil Underground', 1, 1, 1)", e[1] + 17000000, e[2])
        sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (%s, 'Sigil Underground', 1, 1, %s)", e[2], e[3])
      end
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (650, 'Sigil Underground', 1, 1, 'Renn')")
      gmcp.room = {info={num="17999999", name="A tunnel"}}
      sbo.mapRoom = 17999999
      sbo.fighting = function() return false end
      sent, trips = {}, {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.goTo = function(targets, arrived) trips[#trips + 1] = { targets = targets, arrived = arrived } end
      function ARRIVE(room)
        gmcp.room.info.num = tostring(room); sbo.mapRoom = room
        trips[#trips].arrived(room)
      end
      function FIRE_ROAM()
        local id = sbo.roam and sbo.roam.timer
        if id and timers[id] then local f = timers[id][2]; timers[id] = nil; f() end
      end
      sbo.cfg.roamTries = 2
      sbo.cfg.roamKeep = "none"
      sbo.command("roam dinger in sigil underground")
    """)
    assert o.ev("sbo.roam ~= nil"), "started"
    eq(o.ev("#trips[1].targets"), 4, "every place's rooms are targets")
    o.lua("ARRIVE(600); FIRE_ROAM()")
    eq(o.ev("sent[#sent]"), "track dinger", "tracks once there")
    fail = ["You can't seem to find a trail.", "<10hp 10sp 10st>"]
    o.block(fail, cmds=["track dinger"])
    o.lua("FIRE_ROAM()")
    eq(o.ev("#sent"), 2, "tried again")
    o.block(fail, cmds=["score"])
    eq(o.ev("#sent"), 2, "a reply to another command isn't track's")
    o.block(fail, cmds=["track dinger"])
    o.lua("FIRE_ROAM()")
    rows = o.rows("SELECT label, tries, found FROM roam_checks")
    eq(rows, [{"label": "Renn", "tries": 2, "found": 0}], "Renn checked")
    eq(o.ev("#trips"), 2, "walking on")
    eq(sorted(o.ev("trips[2].targets").values()), [500, 501, 700], "Renn isn't visited again")
    o.lua("ARRIVE(501); FIRE_ROAM()")
    o.lua('sbo.mapRoom = 650; gmcp.room.info.num = "650"')
    o.block(fail, cmds=["track dinger"])
    o.lua("FIRE_ROAM()")
    assert o.ev("sbo.roam == nil"), "left the place: stopped"
    o.lua('gmcp.room.info.num = "600"; sbo.mapRoom = 600; sbo.command("roam dinger in Sigil Underground all")')
    eq(o.ev("sent[#sent]"), "track dinger", "already in a place: tracks there first")
    o.lua('sbo.roamStop()')

    o.lua('gmcp.room.info.num = "17999999"; sbo.mapRoom = 17999999; sbo.command("roam dinger in Sigil Underground all")')
    o.lua("ARRIVE(600); FIRE_ROAM()")
    eq(o.ev("sbo.busyWhy()"), "tracking (sbo roam)", "Oven's own errands (where is) wait while it tracks")
    o.block(["You are not able to discern where that may be, from here.", "<10hp 10sp 10st>"], cmds=["where is healer"])
    assert o.ev("sbo.roam ~= nil and sbo.roam.phase == 'track'"), "where is's reply isn't track's"
    o.block(["You can't seem to find a trail.", "You are not able to discern where that may be, from here.", "<10hp>"],
            cmds=["track dinger", "where is lockers"])
    o.lua("FIRE_ROAM()")
    assert o.ev("sbo.roam ~= nil"), "a block shared with another command: one more try, not a stop"
    o.lua("sbo.roamStop(); trips[#trips].arrived = nil")
    o.lua('gmcp.room.info.num = "17999999"; sbo.mapRoom = 17999999; sbo.command("roam dinger in Sigil Underground all")')
    o.lua("ARRIVE(700); FIRE_ROAM()")
    o.block(["You sense a trail to the east.", "<10hp 10sp 10st>"], cmds=["track dinger"])
    assert o.ev("sbo.roam == nil"), "an unknown reply stops the run"
    eq(o.rows("SELECT label, found FROM roam_checks WHERE found = 1"), [{"label": "Vaatt", "found": 1}])

    o.lua('sbo.command("roam dinger in Sigil Underground all")')
    view = ["A dim cave", "(--------------------)", "", "  Water drips here.  "]
    o.lua('gmcp.room.info.num = "500"; gmcp.room.info.name = "A dim cave"; sbo.mapRoom = 500')
    kinds = o.block(view + ["[Shop] Dingereal the Sage hums to himself.", "<10hp 10sp 10st>"], cmds=["look"])
    eq(kinds, "room", "a room view")
    assert o.ev("sbo.roam == nil"), "seen: stopped"
    seen = o.rows("SELECT name, room, label, map FROM roam_sightings")
    eq(seen, [{"name": "dinger", "room": 500, "label": "Goblam", "map": "Sigil Underground"}], "sighting kept")
    o.lua('gmcp.room.info.num = "17999999"; sbo.mapRoom = 17999999; sbo.command("roam dinger in Sigil Underground all")')
    eq(list(o.ev("trips[#trips].targets").values()), [500], "seen since the last reset: straight to that room")
    o.lua("sbo.roamStop(); sbo.dbx('UPDATE roam_sightings SET t = t - 7 * 3600')")
    o.lua('sbo.command("roam dinger in Sigil Underground all")')
    eq(o.ev("#trips[#trips].targets"), 2, "seen before the last reset: its place goes first")
    o.lua('sbo.command("stop")')
    assert o.ev("sbo.roam == nil"), "sbo stop ends it"

    # the walks: the first trip is yours to accept; the run takes its next ones itself; a stopped walk ends it
    o.lua("""
      answers = {}
      sbo.goAnswer = function(c) answers[#answers + 1] = c; return true end
      NEXT_PLAN = { legs = { { kind = "wild", from = 500, to = 700 } } }
      sbo.goTo = function(targets, arrived, _, _, _, memo)
        trips[#trips + 1] = { targets = targets, arrived = arrived, stayOn = memo and memo.stayOn }
        sbo.goAsk = { arrived = arrived, at = os.time(), plan = NEXT_PLAN }
      end
      function WATCH() local id = sbo.roam.watch; local f = timers[id][2]; timers[id] = nil; f() end
      gmcp.room.info.num = "17999999"; sbo.mapRoom = 17999999
      sbo.command("roam dinger in Sigil Underground all")
      WATCH()
    """)
    eq(o.ev("#answers"), 0, "the first trip waits for your y")
    o.lua("sbo.goAsk = nil; sbo.trip = { arrived = trips[#trips].arrived }; WATCH(); sbo.trip = nil; ARRIVE(500); FIRE_ROAM()")
    o.block(fail, cmds=["track dinger"]); o.lua("FIRE_ROAM()")
    o.block(fail, cmds=["track dinger"]); o.lua("FIRE_ROAM()")
    o.lua("WATCH()")
    eq(list(o.ev("answers").values()), ["y"], "the run's next trip is taken for you")
    eq(o.ev("trips[#trips].stayOn"), "Sigil Underground", "and planned to stay on the map")
    eq(o.ev("trips[1].stayOn"), None, "the first trip, from off the map, may go any way")
    o.lua("""sbo.goAsk.plan = { legs = { { kind = "walk", from = 500, to = 501 }, { kind = "recall", from = 501, to = 10 } } }
      answers = {}; WATCH()""")
    eq(o.ev("#answers"), 0, "a way that recalls off the map is never taken for you")
    o.lua("sbo.goAsk = nil; WATCH(); WATCH(); WATCH(); WATCH()")
    eq(o.ev("sbo.roam.phase"), "paused", "a walk that stopped pauses the run")
    o.lua("sbo.roam.pausedAt = sbo.roam.pausedAt - 5; n = #trips; WATCH()")
    eq(o.ev("#trips - n"), 1, "a walk that never got going is planned again")
    o.lua("sbo.goAsk = nil; WATCH(); WATCH(); WATCH(); WATCH(); sbo.roam.pausedAt = sbo.roam.pausedAt - 5; WATCH()")
    o.lua("sbo.goAsk = nil; WATCH(); WATCH(); WATCH(); WATCH(); sbo.roam.pausedAt = sbo.roam.pausedAt - 5; n = #trips; WATCH()")
    eq(o.ev("#trips - n"), 0, "twice at most")
    eq(o.ev("sbo.roam.phase"), "paused", "then it waits for you")
    eq(o.ev("sbo.busyWhy()"), "not in the game (status or prompt)", "paused: not busy (sbo go resume works)")
    o.lua('gmcp.room.info.num = "700"; sbo.mapRoom = 700; sent = {}; WATCH(); FIRE_ROAM()')
    eq(o.ev("sent[1]"), "track dinger", "there by sbo go resume or on foot: the run carries on")
    o.lua("sbo.roamStop()")

    # the last reset: places checked since are skipped; all checks them again; the game's boot is a reset
    o.lua("""
      sbo.dbx("DELETE FROM roam_checks"); sbo.dbx("DELETE FROM roam_sightings")
      gmcp.room.info.num = "17999999"; sbo.mapRoom = 17999999
      for _, place in ipairs({ "zone:Goblam", "zone:Renn", "zone:Vaatt" }) do
        sbo.dbx("INSERT INTO roam_checks (name, place, label, room, tries, found, t) VALUES ('dinger', %s, 'x', 1, 2, 0, %s)", place, os.time() - 3600)
      end
      sbo.command("roam dinger in Sigil Underground")
    """)
    assert o.ev("sbo.roam == nil"), "every place checked since the reset: nothing to do"
    o.lua('sbo.command("roam dinger in Sigil Underground all")')
    eq(o.ev("#trips[#trips].targets"), 4, "all: every place")
    o.lua("sbo.roamStop()")
    o.block(["Adventurers Online: 46", "System Time: Thu Dec 24 17:12:46 2026", "Boot Time: Thu Dec 24 16:42:46 2026", "<1hp>"],
            cmds=["help sysinfo"])
    eq(o.ev("math.floor((os.time() - sbo.cfg.gameBootAt) / 60 + 0.5)"), 30, "booted half an hour ago (the game's clock)")
    o.lua('sbo.command("roam dinger in Sigil Underground")')
    eq(o.ev("#trips[#trips].targets"), 4, "a reboot since the checks: every place again")
    o.lua("sbo.roamStop()")
    o.lua('sbo.command("roam")')


@test
def roam_counts_every_try_since_the_reset():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.roamDbReady()
      for _, e in ipairs({ {1001, 500, 'Goblam'}, {1003, 600, 'Renn'}, {1004, 700, 'Vaatt'} }) do
        sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (%s, %s, 'n', 'Sigil Underground', 1, 1, 1)", e[1] + 17000000, e[2])
        sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (%s, 'Sigil Underground', 1, 1, %s)", e[2], e[3])
      end
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (17999999, 'Sigil Underground', 1, 1, NULL)")
      sbo.cfg.roamKeep, sbo.cfg.roamTries, sbo.cfg.roamNames = "none", 3, { dinger = true }
      FIGHT = false
      sbo.fighting = function() return FIGHT end
      sent, trips = {}, {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.goTo = function(targets, arrived) trips[#trips + 1] = { targets = targets, arrived = arrived } end
      function AT(room) gmcp.room = {info={num=tostring(room)}}; sbo.mapRoom = room end
      function FIRE_ROAM() local id = sbo.roam and sbo.roam.timer; if id and timers[id] then local f = timers[id][2]; timers[id] = nil; f() end end
      function WATCH() local id = sbo.roam.watch; local f = timers[id][2]; timers[id] = nil; f() end
      AT(600)
    """)
    fail = ["You can't seem to find a trail.", "<1hp>"]
    for _ in range(3):
        o.block(fail, cmds=["track dinger"])
    eq(o.ev("sbo.roamTriedSince('dinger', 'zone:Renn')"), 3, "your own tracks count")
    o.lua('AT(17999999); sbo.command("roam dinger in Sigil Underground")')
    eq(sorted(o.ev("trips[#trips].targets").values()), [500, 700], "Renn tracked 3 times by you: skipped")

    # a place cut short: its tries count, and the next visit goes on from them
    o.lua("AT(500); trips[#trips].arrived(500); FIRE_ROAM()")
    o.block(fail, cmds=["track dinger"]); o.lua("FIRE_ROAM()")
    o.lua('sbo.command("stop")')
    eq(o.ev("sbo.roamTriedSince('dinger', 'zone:Goblam')"), 1, "the cut-short place's try kept")
    o.lua('sent = {}; sbo.command("roam dinger in Sigil Underground")')
    o.block(fail, cmds=["track dinger"]); o.lua("FIRE_ROAM()")
    o.block(fail, cmds=["track dinger"]); o.lua("FIRE_ROAM()")
    eq(o.ev("#sent"), 2, "two more make three")
    eq(o.ev("sbo.roamTriedSince('dinger', 'zone:Goblam')"), 3)
    eq(list(o.ev("trips[#trips].targets").values()), [700], "on to Vaatt")

    # attacked on the way: nothing pauses during the fight; after it, planned again by itself
    o.lua("AT(17999999); FIGHT = true; for i = 1, 6 do WATCH() end")
    eq(o.ev("sbo.roam.phase"), "walk", "a fight: the run waits")
    o.lua("FIGHT = false; for i = 1, 4 do WATCH() end")
    eq(o.ev("sbo.roam.phase"), "paused")
    o.lua("sbo.roam.pausedAt = sbo.roam.pausedAt - 5; n = #trips; WATCH()")
    eq(o.ev("#trips - n"), 1, "after the fight: planned again from here")
    # got there another way (sbo go resume): tracking starts
    o.lua("AT(700); sent = {}; WATCH(); FIRE_ROAM()")
    eq(o.ev("sent[1]"), "track dinger", "arrived by resume: tracks")


@test
def roam_with_no_way_known_pauses_and_plans_again_as_you_walk():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.roamDbReady()
      for _, e in ipairs({ {1001, 500, 'Goblam'}, {1003, 600, 'Renn'} }) do
        sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (%s, %s, 'n', 'Sigil Underground', 1, 1, 1)", e[1] + 17000000, e[2])
        sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (%s, 'Sigil Underground', 1, 1, %s)", e[2], e[3])
      end
      for _, r in ipairs({17999999, 17999998}) do sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (%s, 'Sigil Underground', 1, 1, NULL)", r) end
      sbo.cfg.roamKeep = "none"
      sbo.fighting = function() return false end
      sbo.userIdle = function() return true end
      SAID, sent, trips = {}, {}, {}
      sbo.log = function(m) SAID[#SAID+1] = m end
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.goTo = function(targets, arrived, noRoute) trips[#trips + 1] = { targets = targets, arrived = arrived }; if NOWAY then noRoute() end end
      function AT(room) gmcp.room = {info={num=tostring(room)}}; sbo.mapRoom = room end
      function FIRE_ROAM() local id = sbo.roam and sbo.roam.timer; if id and timers[id] then local f = timers[id][2]; timers[id] = nil; f() end end
      function WATCH() local id = assert(sbo.roam, "no run").watch; local t = assert(timers[id], "no watch timer"); timers[id] = nil; t[2]() end
      AT(17999999); NOWAY = true
      sbo.command("roam dinger in Sigil Underground")
    """)
    eq(o.ev("sbo.roam and sbo.roam.phase"), "paused", "no way known: paused, not stopped")
    assert o.ev("SAID[#SAID]:find('Goblam') ~= nil and SAID[#SAID]:find('Renn') ~= nil"), "names the places it can't reach"
    o.lua("WATCH(); WATCH()")
    eq(o.ev("#trips"), 1, "standing still: no planning again")
    o.lua("AT(17999998); CLOCK_OFFSET = CLOCK_OFFSET + 11; n = #SAID; WATCH()")
    eq(o.ev("#trips"), 2, "walked on: planned again")
    eq(o.ev("#SAID - n"), 0, "and the pause isn't said again")
    o.lua("AT(600); WATCH(); FIRE_ROAM()")
    eq(o.ev("sent[#sent]"), "track dinger", "walked into Renn: tracks")


@test
def dinger_list_shows_this_resets_checks_and_the_places_left():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.roamDbReady()
      for _, e in ipairs({ {1001, 500, 'Goblam'}, {1003, 600, 'Renn'}, {1005, 700, 'Vaatt'}, {1007, 800, 'Gath'} }) do
        sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (%s, %s, 'n', 'Sigil Underground', 1, 1, 1)", e[1] + 17000000, e[2])
        sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (%s, 'Sigil Underground', 1, 1, %s)", e[2], e[3])
      end
      sbo.cfg.roamResetHours = 6; sbo.cfg.roamTries = 10; sbo.cfg.gameBootAt = nil
      local key = function(room) return (sbo.placeKey(room)) end
      sbo.dbx("INSERT INTO roam_checks (name, place, label, room, tries, found, t) VALUES ('dinger', %s, 'Gath', 800, 10, 0, %s)", key(800), os.time() - 3600)
      sbo.dbx("INSERT INTO roam_checks (name, place, label, room, tries, found, t) VALUES ('dinger', %s, 'Renn', 600, 4, 0, %s)", key(600), os.time() - 600)
      sbo.dbx("INSERT INTO roam_checks (name, place, label, room, tries, found, t) VALUES ('dinger', %s, 'Vaatt', 700, 10, 0, %s)", key(700), os.time() - 8 * 3600)
      sbo.viewOut = function(rows) TEXT = table.concat(sbo.segsToDecho(rows), "\\n"):gsub("<[^>]*>", "") end
      sbo.command("dinger list")
    """)
    text = o.ev("TEXT")
    done = text.index("checked this reset")
    partly = text.index("partly checked")
    left = text.index("still to check")
    assert done < text.index("Gath") < partly, text
    assert partly < text.index("Renn") < left and "4 of 10 tracks" in text, text
    assert text.index("Vaatt") > left and text.index("Goblam") > left, "checked before this reset: to check again\n" + text


@test
def roam_keeps_levitation_up():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.roamDbReady()
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (17001001, 600, 'n', 'Sigil Underground', 1, 1, 1)")
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (600, 'Sigil Underground', 1, 1, 'Renn')")
      gmcp.room = {info={num="17999999"}}; sbo.mapRoom = 17999999
      sbo.fighting = function() return false end
      sent, trips = {}, {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.goTo = function(targets, arrived) trips[#trips + 1] = { targets = targets, arrived = arrived } end
      function FIRE_ROAM() local id = sbo.roam and sbo.roam.timer; if id and timers[id] then local f = timers[id][2]; timers[id] = nil; f() end end
      sbo.affectPanelState = { synced = true, effects = { levitation = { name = "levitation", source = "spell", deadline = os.time() + 30 } } }
      sbo.command("roam dinger in Sigil Underground")
    """)
    eq(list(o.ev("sent").values()), ["cast 'levitation'"], "30 s left: cast before the walk")
    eq(o.ev("#trips"), 0, "the walk waits for it")
    o.lua("sbo.affectPanelState.effects.levitation.deadline = os.time() + 600; FIRE_ROAM()")
    eq(o.ev("#trips"), 1, "then walks")
    o.lua("gmcp.room.info.num = '600'; sbo.mapRoom = 600; trips[1].arrived(600); FIRE_ROAM()")
    eq(o.ev("sent[#sent]"), "track dinger", "still up: tracks straight away")
    o.lua("sbo.roamStop(); sent = {}; sbo.affectPanelState.effects.levitation = nil; sbo.command('roam dinger in Sigil Underground all')")
    eq(list(o.ev("sent").values()), ["cast 'levitation'"], "worn off: cast")
    o.lua("sbo.roamStop(); sent = {}; sbo.cfg.roamKeep = 'none'; sbo.command('roam dinger in Sigil Underground all')")
    eq(o.ev("sent[1]"), "track dinger", "roam.keep none: nothing cast")


@test
def a_place_entered_from_the_map_stays_on_it():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.roamDbReady()
      sbo.dbx("INSERT INTO entrances (wild, room, cmd, map, x, y, t) VALUES (17001001, 600, 's', 'Sigil Underground', 1, 1, 1)")
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (600, 'Alyria', 1, 2, 'A Labyrinthine Molehill')")
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (601, 'Alyria', 1, 3, 'A Labyrinthine Molehill')")
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (10, 'Alyria', 1, 1, 'Sigil')")
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (17001001, 'Sigil Underground', 1, 1, NULL)")
    """)
    assert not o.ev("sbo.legLeavesMap({ kind = 'step', from = 17001001, to = 600 }, 'Sigil Underground')"), "into the Molehill: on the map"
    assert not o.ev("sbo.legLeavesMap({ kind = 'walk', from = 600, to = 601 }, 'Sigil Underground')"), "inside it too"
    assert o.ev("sbo.legLeavesMap({ kind = 'walk', from = 17001001, to = 10 }, 'Sigil Underground')"), "Sigil itself: off the map"


@test
def stay_on_map_trips_never_recall():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (500, 'Sigil Underground', 1, 1, 'Goblam')")
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (10, 'Alyria', 1, 1, 'Sigil')")
      sbo.mapRoom = 17999999
      seen, noRoute = {}, false
      TRIPSTART = sbo.tripStart
      PLAN = { cost = 1, gold = 0, legs = { { kind = "walk", from = 17999999, to = 17999998, n = 1 }, { kind = "recall", from = 17999998, to = 10 } } }
      sbo.callTripPlanner = function(here, targets, used) seen[#seen + 1] = used; return true, PLAN end
      sbo.goTo(500, function() end, function() noRoute = true end, nil, nil, { stayOn = "Sigil Underground" })
    """)
    assert o.ev("noRoute"), "a plan that recalls off the map is no way for a stay-on-map trip"
    assert o.ev("seen[1].clan and seen[1].noGates and seen[1].defaultrecall and not seen[1].recall"), "word of recall is allowed at first, recall never"
    assert o.ev("seen[2].recall and seen[2].defaultrecall"), "recalling off the map: planned again without recall"
    o.lua("""
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (235882, 'Sigil Underground', 1, 1, 'Genauras')")
      sbo.worldRoomXY = nil
      PLAN = { cost = 1, gold = 0, legs = { { kind = "recall", from = 17999999, to = 235882 } } }
      seen, noRoute = {}, false
      sbo.tripStart = function(...) STARTED = true end
      sbo.askTrip = function(...) STARTED = true end
      sbo.goTo(500, function() end, function() noRoute = true end, nil, nil, { stayOn = "Sigil Underground" })
    """)
    assert o.ev("not noRoute and STARTED and #seen == 1"), "word of recall that lands in the Underground is fine"
    o.lua("""
      PLAN = { cost = 1, gold = 0, legs = { { kind = "defaultrecall", from = 17999999, to = 235882 } } }
      seen, noRoute, STARTED = {}, false, false
      sbo.goTo(500, function() end, function() noRoute = true end, nil, nil, { stayOn = "Sigil Underground" })
    """)
    assert o.ev("noRoute and not STARTED"), "recall (the default point) never, wherever it lands"
    o.lua("sbo.tripStart = TRIPSTART")
    o.lua("""
      PLAN = { cost = 1, gold = 0, legs = { { kind = "walk", from = 17999999, to = 17999998, n = 1 } } }
      sbo.tripContinue = function() end
      sbo.tripStart({ 500 }, nil, nil, nil, nil, { legs = PLAN.legs, stayOn = "Sigil Underground" })
    """)
    assert o.ev("sbo.trip.stayOn == 'Sigil Underground' and sbo.trip.used.clan and sbo.trip.used.noGates"), "the trip keeps it"


@test
def no_stamina_back_from_resting_mixes_refresh():
    o = Oven()
    o.lua("""
      MAPSTUB({})
      -- (another map's wilds with no regen: learned from a rest that gives nothing back - the Underground's is the user's rule)
      sbo.dbx("INSERT INTO room_xy (room, map, x, y, zone) VALUES (17999999, 'Dry Caves', 1, 1, NULL)")
      gmcp.room = {info={num="17999999"}}; sbo.mapRoom = 17999999
      gmcp.char = {vitals={st="600"}}
      sbo.cfg.maxes = {st = 1500}
      sbo.inGame = function() return true end
      sent, went = {}, false
      sbo.sendOwn = function(cmd)
        sent[#sent + 1] = cmd
        if cmd:match("^mix") then
          tempTimer(0.5, function()
            sbo.herbalEatLine("You have successfully created 1 of a warm brown herbal mixture, at a cost of 1,000 gold.", false)
            sbo.herbalEatLine("<1hp>", true)
          end)
        elseif cmd:match("^eat") then
          tempTimer(0.5, function() gmcp.char.vitals.st = tostring(tonumber(gmcp.char.vitals.st) + 268) end)
        end
      end
      function STEP()
        local best, bid
        for id, t in pairs(timers) do if not best or t[1] < best[1] or (t[1] == best[1] and id < bid) then best, bid = t, id end end
        if not best then return false end
        timers[bid] = nil; CLOCK_OFFSET = CLOCK_OFFSET + best[1]; best[2](); return true
      end
      sbo.stRest(1100, function() went = true end, "to Goblam")
      for i = 1, 200 do if went or not STEP() then break end end
    """)
    assert o.ev("went"), "went on once there was enough"
    cmds = list(o.ev("sent").values())
    eq(cmds[:2], ["rest", "stand"], "rested first, then stood up when nothing came back")
    eq(cmds.count("mix 'refresh'"), 2, "two mixtures: 600 -> 1136")
    eq(cmds.count('eat "a warm brown herbal mixture"'), 2, "each eaten")
    assert o.ev("sbo.cfg.stNoRegen['wilds:Dry Caves']"), "kept for that map's tunnels"
    o.lua("""sent, went = {}, false; gmcp.char.vitals.st = "500"
      sbo.stRest(700, function() went = true end)
      for i = 1, 200 do if went or not STEP() then break end end""")
    eq(list(o.ev("sent").values()), ["mix 'refresh'", 'eat "a warm brown herbal mixture"'], "next time: no resting first")
    o.lua("""sent, went, STOPPED = {}, false, nil; gmcp.char.vitals.st = "500"
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.trip = {}; sbo.notifyWalk = function(m) STOPPED = m end
      sbo.stRest(700, function() went = true end)
      for i = 1, 200 do if went or not STEP() then break end end""")
    assert not o.ev("went") and "stopped" in o.ev("STOPPED"), "a mix that fails stops the walk"


@test
def wait_for_mob_runs_the_full_command_once():
    o = Oven()
    o.lua("""
      gmcp.room = {info={num="99", name="The Watchtower"}}
      sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      function WATCH_TICK()
        local id = sbo.mobWait.timer
        local callback = timers[id][2]
        timers[id] = nil
        callback()
      end
      sbo.command("wait 'wise old hermit' sayto hermit I like you! Let me tell you why.")
    """)
    eq(list(o.ev("sent").values()), ["look"], "immediate look")
    view = ["The Watchtower", "(--------------------)", "", "  The wise old hermit once lived here.  "]
    o.block(view + ["An adventurer tells you 'The wise old hermit is here.'", "<10hp 10sp 10st>"], cmds=["look"])
    eq(list(o.ev("sent").values()), ["look"], "prose and tells do not match")
    eq(o.ev("sbo.mobWait.checks"), 1, "counted the first observed room view")
    o.lua("WATCH_TICK()")
    occupants = view + ["[Shop] A wise old hermit sits by the fire.", "<10hp 10sp 10st>"]
    o.block(occupants, cmds=["look"])
    o.block(occupants, cmds=["look"])
    o.lua("WATCH_TICK()")
    eq(list(o.ev("sent").values()), ["look", "look", "sayto hermit I like you! Let me tell you why."])
    assert not o.ev("sbo.mobWait")

    o.lua('sbo.command("wait orc backstab orc")')
    o.block(view + ["A prowling orca circles here.", "<10hp 10sp 10st>"], cmds=["look"])
    assert o.ev("sbo.mobWait and not sbo.mobWait.found")
    o.block(view + ["A hungry orc circles here.", "<10hp 10sp 10st>"], cmds=["score"])
    assert o.ev("sbo.mobWait and not sbo.mobWait.found")
    o.block(view + ["A hungry orc circles here.", "<10hp 10sp 10st>"], cmds=["look"])
    o.lua('gmcp.room.info.num = "100"; sbo.checkMobWaitRoom()')
    assert not o.ev("sbo.mobWait")
    eq(o.ev("sent[#sent]"), "look", "leaving cancels the queued command")

    o.lua('sbo.command("wait orc backstab orc"); id = sbo.mobWait.timer; sbo.command("stop")')
    assert o.ev("not sbo.mobWait and not timers[id]")


@test
def corpse_loot_waits_for_each_pickup():
    o = Oven()
    o.lua("""
      gmcp.room = {info = {num = "13833"}}
      gmcp.char = {status = {state = "playing"}}
      sbo.lastStatusPrompt = "<1094hp 1340sp 1445st>"
      sbo.cfg.pickupLook = false
      sent, messages = {}, {}
      sbo.log = function(msg) messages[#messages + 1] = msg end
      send = function(cmd)
        sent[#sent + 1] = cmd
        sbo.onSend("sysDataSendRequest", cmd)
      end
      function reply()
        local last
        for id, timer in pairs(timers) do
          if timer[1] == 0.3 and (not last or id > last) then last = id end
        end
        local callback = timers[last][2]
        timers[last] = nil
        callback()
      end
    """)
    def reply(command, *lines):
        eq(o.ev("sent[#sent]"), command)
        o.feed(*lines)
        eq(o.ev("sent[#sent]"), command, "wait for the reply to finish before sending another get")
        o.lua('promptFlag = true; line = "<1094hp 1340sp 1445st>"; sbo.onLine(); promptFlag = false; reply()')

    o.lua('sbo.command("loot corpse")')
    reply("look in corpse", "The corpse of Softbuns contains:",
          "     a CPKed gold hoard worth 181,703 from Softbuns",
          "(  2) a bag embroidered with silver runes (new)",
          "     (Invisible) a holy symbol of Dira (used)",
          "     50,876 gold coins")
    reply("get hoard corpse", "You take a CPKed gold hoard worth 181,703 from Softbuns from the corpse of Softbuns.")
    reply("get bag corpse", "You take a bag embroidered with silver runes from the corpse of Softbuns.")
    reply("get bag corpse", "You take a bag embroidered with silver runes from the corpse of Softbuns.")
    reply("get symbol corpse", "You take a holy symbol of Dira from the corpse of Softbuns.")
    reply("get gold corpse", "You take 50,876 gold coins from the corpse of Softbuns.")
    assert not o.ev("sbo.corpseLoot")
    assert "5 taken" in o.ev("messages[#messages]")
    assert all("get all" not in command for command in o.ev("sent").values())

    o.lua('sbo.command("loot corpse")')
    reply("look in corpse", "The corpse of Softbuns contains:", "     a sword (new)", "     a shield (used)")
    reply("get sword corpse", "You cannot carry any more items.")
    assert not o.ev("sbo.corpseLoot")
    assert "cannot carry any more items" in o.ev("messages[#messages]")
    assert "0 taken · 2 left" in o.ev("messages[#messages]")

    o.lua('sbo.command("loot corpse")')
    reply("look in corpse", "The corpse of Softbuns contains:", "     a sword (new)", "     a shield (used)")
    o.lua('sbo.command("stop")')
    assert not o.ev("sbo.corpseLoot") and not o.ev("sbo.cap")
    assert "last pickup unconfirmed" in o.ev("messages[#messages]")

    o.lua('sbo.command("loot corpse")')
    reply("look in corpse", "The corpse of Softbuns contains:", "     a sword (new)", "     a shield (used)")
    o.lua('gmcp.room.info.num = "13834"')
    reply("get sword corpse", "You take a sword from the corpse of Softbuns.")
    assert not o.ev("sbo.corpseLoot")
    assert "left the room" in o.ev("messages[#messages]")


@test
def native_shop_reagents_passes_through():
    o = Oven()
    o.lua("""
      local sent = {}
      send = function(cmd) sent[#sent + 1] = cmd end
      sbo.command("reagent")
      sbo.command("reagents")
      assert(#sent == 0)
      assert(not sbo.classify("SHOP REAGENTS"))
      sbo.onSend("sysDataSendRequest", "SHOP REAGENTS")
      assert(not sbo.cap and #sent == 0)
    """)


@test
def limbo_finds_down_and_answers_the_hermit():
    o = Oven()
    o.lua("""
      sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      function ROOM(exits, zone)
        gmcp.room = {info = {num = -99, name = "A Maze of Twisty Passages", zone = zone or "Limbo Maze", exits = exits}}
        sbo.limboRoom()
      end
      function STEP()
        local timer = sbo.limbo.timer
        local tick = timers[timer][2]
        timers[timer] = nil
        tick()
      end

      ROOM({d = -99}, "Focault's Residence")
      sbo.command("limbo")
      assert(not sbo.limbo and #sent == 0)
      ROOM({n_realnum = 21, e_realnum = 23})
      sbo.command("limbo")
      STEP()
      sbo.limboRoom()  -- repeated data is still the old room
      assert(#sent == 1 and sbo.limbo.room == 22)
      ROOM({s_realnum = 22})
      STEP()
      ROOM({n_realnum = 21, e_realnum = 23})
      STEP()
      ROOM({d = -99, d_realnum = 90})
      STEP()
      assert(sent[1] == "n" and sent[2] == "s" and sent[3] == "e" and sent[4] == "down")
      assert(#sent == 4)
      ROOM({}, "Limbo Maze")
      sbo.limboLine("Can you hear me?")
      assert(#sent == 4)
      local offer = "A wise old hermit asks you, 'Would you like me to restore you to the world of the living?'"
      sbo.limboLine(offer)
      assert(sent[5] == "say yes" and #sent == 5 and sbo.limbo)
      sbo.limboLine(offer)
      assert(#sent == 5)
      sbo.limboLine("The Powers take pity on you and restore your soul to your body.")
      assert(not sbo.limbo and not sbo.limboMap)
    """)


@test
def limbo_does_not_backtrack_down_at_the_upper_passage():
    o = Oven()
    o.lua("""
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
      function ROOM(exits, name)
        gmcp.room = {info = {num = -99, name = name or "A Maze of Twisty Passages",
          zone = "Limbo Maze", plane = "ethereal", exits = exits}}
        sbo.limboRoom()
      end
      function STEP()
        local id = sbo.limbo.timer
        local tick = timers[id][2]
        timers[id] = nil
        tick()
      end
      LOWER = {w = -99, w_realnum = 10623, e = -99, e_realnum = 10625, u = -99, u_realnum = 149900}
      UPPER = {e = -99, e_realnum = 149901, d = -99, d_realnum = 10624}
      ROOM(LOWER)
      sbo.command("limbo")
      STEP()
      ROOM({w_realnum = 10624})
      STEP()
      ROOM(LOWER)
      STEP()
      ROOM({e_realnum = 10624})
      STEP()
      ROOM(LOWER)
      STEP()
      ROOM(UPPER)
      STEP()
      assert(table.concat(SENT, ",") == "e,w,w,e,u,e", table.concat(SENT, ","))
      assert(not sbo.limbo.hermit)
      sbo.stopLimbo()
      sbo.limboMap, SENT = nil, {}

      ROOM(UPPER)
      sbo.command("limbo")
      STEP()
      assert(SENT[1] == "down" and sbo.limbo.hermit)
      ROOM(LOWER)
      assert(not sbo.limbo.hermit and sbo.limbo.room == 10624)
      STEP()
      assert(SENT[2] ~= "down")
      sbo.stopLimbo()
      sbo.limboMap, SENT = nil, {}

      ROOM({d_realnum = 10500})
      sbo.command("limbo")
      STEP()
      ROOM({u_realnum = 10756}, "A Small, Nondescript Cave")
      assert(sbo.limbo.hermit and sbo.limbo.arrived)
      sbo.limboLine("A wise old hermit asks you, 'Would you like me to restore you to the world of the living?'")
      assert(table.concat(SENT, ",") == "down,say yes")
    """)


@test
def limbo_recovers_from_a_stall_without_repeating_the_route():
    o = Oven()
    o.lua("""
      sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      function ROOM(exits, zone)
        gmcp.room = {info={num=-99, name="A Maze of Twisty Passages", zone=zone or "Limbo Maze", exits=exits}}
        sbo.limboRoom()
      end
      function TICK()
        local id = sbo.limbo.timer
        local callback = timers[id][2]
        timers[id] = nil
        callback()
      end
      ROOM({n_realnum=21, e_realnum=23, w_realnum=30})
      sbo.command("limbo")
      TICK()
      local pending = sbo.limbo.timer
      ROOM({n_realnum=21, e_realnum=23, w_realnum=30})
      assert(sbo.limbo.timer == pending)
      ROOM({s_realnum=22})
      TICK()
      ROOM({n_realnum=21, e_realnum=23, w_realnum=30})
      TICK()
      assert(table.concat(sent, ",") == "n,s,e")
      TICK()
      assert(sbo.limbo.phase == "verify")
      assert(table.concat(sent, ",") == "n,s,e,look")
      sbo.limboLine(" A Maze of Twisty Passages          N")
      TICK()
      assert(table.concat(sent, ",") == "n,s,e,look,e")
      TICK()
      ROOM({n_realnum=21, e_realnum=23, w_realnum=30})
      assert(not sbo.limboMap.rooms[22][2].blocked and sbo.limbo.lastDeferred:find("e from room #22"))
      TICK()
      assert(table.concat(sent, ",") == "n,s,e,look,e,look,w")
      ROOM({}, "Ethereal Void")
      assert(not sbo.limbo and not sbo.limboMap)
    """)


@test
def limbo_walks_past_180_moves_and_stops_at_a_closed_cycle():
    o = Oven()
    o.lua("""
      sent, messages = {}, {}
      sbo.log = function(text) messages[#messages + 1] = text end
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      function ROOM(id, exits)
        gmcp.room = {info={num=id, name="A Maze of Twisty Passages", zone="Limbo Maze", exits=exits}}
        sbo.limboRoom()
      end
      function TICK()
        local id = sbo.limbo.timer
        local callback = timers[id][2]
        timers[id] = nil
        callback()
      end
      ROOM(1, {e_realnum=2})
      sbo.command("limbo")
      for i = 2, 220 do
        TICK()
        assert(sent[#sent] == "e")
        ROOM(i, {e_realnum=i + 1})
      end
      TICK()
      ROOM(221, {w_realnum=1})
      TICK()
      assert(sent[221] == "w")
      ROOM(1, {e_realnum=2})
      assert(sbo.limbo.phase == "refresh" and sbo.limbo.roomsSeen == 221)
      assert(sent[222] == "look")
      ROOM(1, {e_realnum=2})
      assert(not sbo.limbo and #sent == 222)
      assert(messages[#messages]:find("no reachable unexplored exits at room #1", 1, true))
    """)


@test
def limbo_backtracks_through_confirmed_passages_to_reach_a_frontier():
    o = Oven()
    o.lua("""
      SENT = {}
      sbo.sendOwn = function(cmd) SENT[#SENT + 1] = cmd end
      function ROOM(id, exits)
        gmcp.room = {info = {num = id, name = "A Maze of Twisty Passages",
          zone = "Limbo Maze", plane = "ethereal", exits = exits}}
        sbo.limboRoom()
      end
      function STEP()
        local id = sbo.limbo.timer
        local tick = timers[id][2]
        timers[id] = nil
        tick()
      end
      local function edge(dir, to, confirmed)
        return {dir = dir, to = to, advertised = to, confirmed = confirmed}
      end
      local stall = {n_realnum = 10579, s_realnum = 10997, w_realnum = 10988, sw_realnum = 10573, se_realnum = 10844}
      local junction = {e_realnum = 10601, nw_realnum = 10501, s_realnum = 10726}
      sbo.limboMap = {byExits = {}, blocked = {}, unknown = 0, rooms = {
        [10601] = {edge("n", 10579, true), edge("s", 10997, true), edge("w", 10988, true),
          edge("sw", 10573, true), edge("se", 10844, true)},
        [10579] = {}, [10997] = {}, [10573] = {}, [10844] = {},
        [10988] = {edge("e", 10601, true), edge("s", 10726, true), edge("nw", 10501)},
        [10726] = {},
      }}
      ROOM(10601, stall)
      sbo.command("limbo")
      STEP()
      ROOM(10988, junction)
      STEP()
      assert(table.concat(SENT, ",") == "w,nw", table.concat(SENT, ","))
      ROOM(10501, {})
      assert(sbo.limboMap.rooms[10988][3].confirmed)
      sbo.stopLimbo()

      SENT = {}
      sbo.limboMap = {byExits = {}, blocked = {}, unknown = 0, rooms = {
        [1] = {edge("e", 2, true)}, [2] = {edge("w", 1, true), edge("e", 3, true)},
        [3] = {edge("w", 2, true), edge("s", 4)}, [4] = {},
      }}
      ROOM(1, {e_realnum = 2})
      sbo.command("limbo")
      STEP()
      ROOM(2, {w_realnum = 1, e_realnum = 3})
      STEP()
      ROOM(3, {w_realnum = 2, s_realnum = 4})
      STEP()
      assert(table.concat(SENT, ",") == "e,e,s", table.concat(SENT, ","))
      ROOM(4, {})
      assert(sbo.limbo.phase == "refresh")
    """)


@test
def limbo_distinguishes_identical_rooms_with_known_destinations():
    o = Oven()
    o.lua("""
      sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      local function report()
        gmcp.room = {info={num=-99, name="A Maze of Twisty Passages", zone="Limbo Maze",
          exits={n_realnum=21, e_realnum=23}}}
        sbo.limboRoom()
      end
      report()
      sbo.startLimbo()
      timers[sbo.limbo.timer][2]()
      report()
      assert(sbo.limbo.room == 22 and not sbo.limbo.move.confirmed)
      sbo.limboLine(" A Maze of Twisty Passages          N")
      assert(sbo.limbo.room == 21 and sbo.limbo.roomsSeen == 2)
      assert(sbo.limboMap.rooms[22][1].confirmed and sbo.limboMap.rooms[22][1].to == 21)
      assert(not sbo.limboMap.rooms[21][1].confirmed)
    """)


@test
def limbo_explores_visible_exits_with_hidden_destinations():
    o = Oven()
    o.lua("""
      sent, messages = {}, {}
      sbo.log = function(text) messages[#messages + 1] = text end
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      gmcp.room = {info={num=-99, zone="Limbo Maze", name="A Maze of Twisty Passages", exits={n=-99}}}
      sbo.startLimbo()
      local first = sbo.limbo.room
      timers[sbo.limbo.timer][2]()
      assert(sent[1] == "n")
      gmcp.room.info = {num=-99, zone="Limbo Maze", name="A Maze of Twisty Passages", exits={e=-99}}
      sbo.limboRoom()
      assert(sbo.limbo.room ~= first and sbo.limbo.room < 0)
      assert(sbo.limboMap.rooms[first][1].confirmed)
      timers[sbo.limbo.timer][2]()
      assert(sent[2] == "e")
      timers[sbo.limbo.timer][2]()
      assert(sent[3] == "look")
      timers[sbo.limbo.timer][2]()
      assert(not sbo.limbo and #sent == 3)
      assert(messages[#messages]:find("couldn't verify e after look", 1, true))
    """)


@test
def limbo_accepts_a_late_arrival_without_retrying_from_the_new_room():
    o = Oven()
    o.lua("""
      sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      gmcp.room = {info={num=10, zone="Limbo Maze", exits={n_realnum=11}}}
      sbo.startLimbo()
      timers[sbo.limbo.timer][2]()
      timers[sbo.limbo.timer][2]()
      assert(table.concat(sent, ",") == "n,look")
      gmcp.room.info = {num=11, zone="Limbo Maze", exits={d=-99}}
      sbo.limboRoom()
      assert(sbo.limbo.room == 11 and sbo.limboMap.rooms[10][1].confirmed)
      timers[sbo.limbo.timer][2]()
      assert(table.concat(sent, ",") == "n,look,down")
    """)


@test
def limbo_tries_another_exit_after_a_refusal():
    o = Oven()
    o.lua("""
      gmcp.room = {info={num=-99, zone="Limbo Maze", exits={n_realnum=21, e_realnum=23}}}
      sent = {}
      sbo.sendOwn = function(cmd) sent[#sent + 1] = cmd end
      sbo.command("limbo")
      timers[sbo.limbo.timer][2]()
      sbo.limboLine("You cannot move in that direction.")
      timers[sbo.limbo.timer][2]()
      assert(table.concat(sent, ",") == "n,e")
    """)


@test
def limbo_stop_cancels_a_scheduled_move():
    o = Oven()
    o.lua("""
      gmcp.room = {info = {num = -99, zone = "Limbo Maze", exits = {d = -99}}}
      sbo.sendOwn = function() error("unexpected move") end
      sbo.command("limbo")
      timer = sbo.limbo.timer
      sbo.command("stop")
      assert(not sbo.limbo and not timers[timer])
      sbo.command("limbo")
      timer = sbo.limbo.timer
      sbo.onSend("sysDataSendRequest", "look")
      assert(sbo.limbo and timers[timer])
      sbo.command("stop")
      assert(not sbo.limbo and not timers[timer])
    """)


@test
def stop_reports_elapsed_time_and_verified_progress():
    o = Oven()
    o.lua("""
      messages = {}
      sbo.log = function(msg) messages[#messages + 1] = msg end
      getEpoch = function() return 134 end
      gmcp.room = {info={num="10"}}
      roomExists = function(id) return id == 10 end
      getRoomName = function() return "Western Gate of Rune" end
      sbo.trip = {started=0, routeDone={"first leg", "second leg"}, routeTo=10}
      sbo.dirWalk = {started=128, dirs={"w"}, i=1}
      sbo.mobWait = {started=89, checks=9, mob="orca"}
      sbo.limbo = {started=66, roomsSeen=42}
      sbo.learnStats, sbo.learnQueue = {started=130, ok=2, fail=1}, {"an item"}
      sbo.pickupPending = {started=133, "another item"}
      sbo.command("stop")
      assert(not sbo.trip and not sbo.dirWalk and not sbo.mobWait and not sbo.limbo
        and not sbo.learnQueue and not sbo.pickupPending)
    """)
    msgs = list(o.ev("messages").values())
    expected = (
        "WAIT stopped · 45s · 9 room checks · orca",
        "LIMBO stopped · 1m 08s · 42 rooms explored",
        "GO stopped · 2m 14s · 3 legs completed · at Western Gate of Rune",
        "LEARN stopped · 4s · 2 learned · 1 failed · 1 queued",
        "LOOK stopped · 1s · 1 item queued",
    )
    eq(len(msgs), len(expected), "one message per action")
    for got, want in zip(msgs, expected):
        assert want in got, got


@test
def stop_clears_trip_confirmation():
    o = Oven()
    o.lua('sbo.goAsk = {id = {42}, at = os.time(), trip = true}; sbo.command("stop")')
    assert o.ev("sbo.goAsk == nil and not sbo.goAnswer('y')")


@test
def update_restores_oven_on_install_failure():
    o = Oven()
    home = Path(o.home)
    (home / "Oven").mkdir()
    (home / "oven_rollback").mkdir()
    (home / "Oven" / "Oven.xml").write_text("working package")
    o.lua("""
      lfs = {mkdir = function() end}
      installed = true
      getPackages = function() return installed and {"Oven"} or {} end
      uninstallPackage = function(pkg)
        assert(pkg == "Oven")
        installed = false
        os.remove(getMudletHomeDir() .. "/Oven/Oven.xml")
        return true
      end
      installPackage = function(path)
        if path == "broken.mpackage" then return nil, "bad archive" end
        assert(path == getMudletHomeDir() .. "/oven_rollback/Oven.xml")
        local f = assert(io.open(path, "rb"))
        assert(f:read("*a") == "working package")
        f:close()
        installed = true
        sbo.updating = nil
        return true
      end
      sbo.notify = function(msg) notice = msg end
      sbo.installFrom("broken.mpackage")
      local last = 0
      for id in pairs(timers) do last = math.max(id, last) end
      timers[last][2]()
    """)
    assert o.ev("installed")
    assert "update failed: bad archive (restored v" in o.ev("notice")


@test
def upgrade_in_session():
    prev = previous_release()
    if not prev:
        return "skipped (no previous release in git)"
    o = Oven(prev=prev.replace("@@REPO@@", "x/y"), src="""
      sbo.cfg.tabs = true
      sbo.createWindow()
      OLD_CHAT = sbo.tabPages.chat
      OLD_NOTES = sbo.tabPages.notes
      CREATED = {}
    """ + SRC)
    o.lua('sbo.showHelp("item", {" [1087] general"}) sbo.viewAdd({lines={{{"white","eq"}}}, links={}}) sbo.command("") sbo.command("")')
    assert o.ev("sbo.tabPages.route and sbo.tabPages.chat == OLD_CHAT and sbo.tabPages.notes == OLD_NOTES")
    made = list(o.ev("CREATED").values())
    bad = [m for m in made if "MAIN SCREEN" in m]
    assert not bad, f"panels on the main screen after upgrading: {bad}"
    return f"from v{re.search(r'M.version = \"([^\"]+)\"', prev).group(1)}"


@test
def boss_farm_selects_upgrades_and_advances():
    o = Oven()
    o.lua("""
      sbo.characterName = "tester"
      sbo.cfg.window = false
      local function loot(t, item, src, room, who)
        sbo.dbx("INSERT INTO loot (t, who, item, src, room) VALUES (%s,%s,%s,%s,%s)", t,
          who or "you", item, src, room)
      end
      loot(7, "a stale item", "boss loot", 10)
      loot(10, "a better breastplate", "boss loot", 10)
      loot(10, "a separate item", "boss loot", 10, "Friend")
      loot(11, "a better hat", "boss loot", 10)
      loot(11, "2 of a trophy that looks like the boss, the gorgon animator [2026 Edition]", "boss loot", 10)
      loot(14, "a wandering drop", "boss loot", 10)
      loot(15, "an ornate shoe", "the corpse of Yourban", 20)
      sbo.dbx("INSERT INTO kills (t, key, name, room) VALUES (11, 'the gorgon animator', 'the gorgon animator', 10)")
      sbo.dbSet("annwn:item:an archivist's robe", {sources = {"Somewhere · drops from Yourban"}})
      sbo.goTo = function(id) GO = id end
      sbo.upgradeStock = function() return {wearing = {{name = "current"}}} end
      local function ar(name)
        return {item = {name=name}, old = {value=5, location="torso"}, value=7, delta=2, wearable=true, unknown={}, group="body"}
      end
      sbo.rawUpgradeRows = function(metric)
        if metric == "damage" then return {} end
        return {ar("a better breastplate"), ar("a better hat"), ar("an ornate shoe"), ar("an archivist's robe"),
          ar("a stale item"), ar("a separate item"), ar("a wandering drop")}
      end
      sbo.viewOut = function(rows) ROWS = rows end
      sbo.command("boss farm solo the gorgon animator")
      sbo.command("boss farm")
      assert(ROWS[2][1][2]:find("gorgon animator · T1 · solo confirmed · 2 upgrades", 1, true))
      assert(ROWS[4][1][2] == "a better breastplate" and ROWS[5][1][2] == "a better hat")
      ROWS[2][2].action()
      assert(GO == 10)
      sbo.command("boss farm owned a better breastplate")
      sbo.carriedItems = function() return {["a better hat"] = ""} end
      sbo.command("boss farm")
      assert(ROWS[2][1][2]:find("Yourban", 1, true))
      assert(ROWS[3][3][2]:find("Annwn", 1, true))
      sbo.command("boss farm loot the gorgon animator")
      assert(#ROWS == 3 and ROWS[2][1][2] == "a better breastplate")
    """)


@test
def boss_tracker():
    o = Oven()
    o.lua('''
      sbo.lastStatusPrompt = "<1496hp 1412sp 1570st>"
      gmcp.char = {status = {state = "playing"}}
      messages, sent, saves = {}, {}, 0
      sbo.log = function(text) messages[#messages+1] = text end
      sbo.saveSettings = function() saves = saves + 1 end
      send = function(cmd)
        sent[#sent+1] = cmd
        sbo.onSend(nil, cmd)
      end
    ''')
    o.lua('sbo.command("boss find 5 vanishing entirely")')
    assert "Sicsem the Bronze" in o.ev("messages[#messages]")
    assert "Tier 5: Standard archon boss" in o.ev("messages[#messages]")
    o.lua('sbo.command("boss tiers")')
    assert "Tier 1 - Low level, almost no CPK risk" in o.ev("messages[#messages]")
    assert "Tier 7 - Metaboss, rarely encountered" in o.ev("messages[#messages]")
    assert not o.ev("sent[1]")
    o.lua('local n = #messages; sbo.command("boss find 3 archmage of fire"); assert(#messages == n + 1)')

    o.lua('sbo.command("boss sync")')
    assert "type score" in o.ev("messages[#messages]")
    o.feed("Player Information for: Adventurer the Brave")
    o.lua('sbo.command("boss sync")')
    assert o.ev("sent[#sent]") == "boss killed"
    o.feed("Bosses you have killed:",
           "  Glamdrung, father of all trolls - 3 - Thu Nov 12 16:11:03 2026",
           "[C]ontinue [R]edraw [B]ack [E]xit: ")
    o.lua('send("c")')
    o.feed("  a red dragon - 1 - Mon Nov  9 02:57:33 2026",
           "A total of 2 bosses.")
    assert o.ev("saves") == 1
    assert "2 credited boss kills" in o.ev("messages[#messages]")
    o.lua('sbo.command("boss find 1 a red dragon")')
    assert "killed Mon Nov  9 02:57:33 2026" in o.ev("messages[#messages]")

    o.lua('sbo.command("boss sync")')
    o.feed("Bosses you have killed:", "A total of 1 boss.")
    assert o.ev("saves") == 1
    assert "count did not match" in o.ev("messages[#messages]")
    o.lua('sbo.command("boss sync"); send("look")')
    assert not o.ev("sbo.bossReply")
    assert o.ev("saves") == 1
    o.feed("Player Information for: Another the Brave")
    o.lua('sbo.command("boss status")')
    assert "no saved kills for this character" in o.ev("messages[#messages]")

    o.lua('sbo.command("boss next 1 squish")')
    assert o.ev("sent[#sent]") == "boss todo 1"
    o.feed("Bosses you have not yet killed:",
           "  the gorgon animator - 1 - Adventurers have seen the garden.",
           "  the bilious toad of ruin - 1 - The toad is easy to squish.",
           "A total of 2 bosses.")
    assert "the bilious toad of ruin" in o.ev("messages[#messages]")
    assert "Tier 1: Low level, almost no CPK risk" in o.ev("messages[#messages]")
    assert o.ev("saves") == 1
    o.lua('sbo.command("boss where")')
    assert o.ev("sent[#sent]") == "boss where"
    assert not o.ev("sbo.bossReply")

@test
def buff_groups_from_mudlet_script():
    o = Oven()
    o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      SENT = {}; send = function(c) SENT[#SENT+1] = c; if handlers and handlers.sysDataSendRequest then handlers.sysDataSendRequest("sysDataSendRequest", c) end end
      gmcp.char = { status = { state = "playing" } }; gmcp.room = { info = { flags = "indoors" } }
      -- the timers due within a second (the game's answers come before the 8-10 s fallbacks)
      SCRIPTS = {}
      function getScript(name) if SCRIPTS[name] then return SCRIPTS[name], 1 end return -1 end
      function permScript(name, parent, code) SCRIPTS[name] = code; return 1 end
      function runSoon()
        while true do
          local best, bid
          for id, t in pairs(timers) do if t[1] <= 1 and (not best or t[1] < best[1] or (t[1] == best[1] and id < bid)) then best, bid = t, id end end
          if not best then return end
          timers[bid] = nil; best[2]()
        end
      end""")
    def said(): return " | ".join(o.ev("SAYS").values())
    def sent(): return list(o.ev("SENT").values())
    def set_script(text): o.L.globals().SCRIPTS["Oven buffs"] = text
    # no script: the template is made in Mudlet's Scripts, and it loads (no sections yet)
    o.lua('sbo.command("buff")')
    assert "made the Oven buffs script" in said() and "return {" in o.ev('SCRIPTS["Oven buffs"]'), said()
    o.lua('SAYS = {}; sbo.command("buff")')
    assert "type score" in said(), said()
    o.feed("Player Information for: Softbuns was born on a napkin")
    o.lua('SAYS = {}; sbo.command("buff")')
    assert "no section for softbuns in the Oven buffs script" in said(), said()
    eq(sent(), [], "nothing sent without settings")
    # short forms: b stays boss, bu is buff
    eq(o.ev('sbo.cmdPick(sbo.CMDS, "b").name'), "boss", "b")
    eq(o.ev('sbo.cmdPick(sbo.CMDS, "bu").name'), "buff", "bu")
    set_script("""return {
      Softbuns = {
        default = "everyday",
        groups = {
          { name = "everyday", buffs = { "armor", "bless", { "goliath", needs = "outdoors" } } },
          { name = "boss", includes = "everyday", buffs = { { "raise dukes", command = "raise dukes" }, { "phalanx", needs = "shield" } } },
          { name = "optional", pickOnly = true, buffs = { "goliath", "spell shield" } },
          { name = "cooldown", buffs = { "keen insight", "bless" } },
        },
      },
      other = { groups = { { name = "x", buffs = { "y", { "z", needs = "nonsense" } } } } },
    }""")
    o.lua('SAYS = {}; sbo.command("bu list")')
    assert "sbo buff: armor, bless, goliath" in said() and "sbo buff boss: everyday + raise dukes, phalanx" in said() \
        and "also takes: goliath, spell shield" in said(), said()
    o.lua('SAYS = {}; sbo.command("buff optional")')
    assert "no buff or group 'optional'" in said(), said()
    # boss: equipment (a shield), affects (armor on), then each buff once; goliath skipped indoors
    o.lua('SAYS = {}; sbo.command("buff boss")')
    eq(sent(), ["equipment"], "reads equipment first for phalanx")
    o.feed("You are using:", "<worn as shield>      a tower shield")
    o.lua("promptFlag = true"); o.feed("<2000hp 2000sp 1000st>"); o.lua("promptFlag = false; runSoon()")
    eq(sent()[-1], "affects", "then affects")
    o.feed("You are affected by the following:", "Spell: armor - Level 40, 3 hours", "Total of 1 magical affect.")
    o.lua("runSoon()")
    eq(sent()[-1], "cast 'bless'", "first buff not on")
    for _ in range(4):
        if o.ev("sbo.buffRun") is None: break
        o.feed("You are already affected by that."); o.lua("runSoon()")
    eq(sent(), ["equipment", "affects", "cast 'bless'", "raise dukes", "cast 'phalanx'"], "each buff once, own commands")
    assert "Done. Applied 0, already active 4" in said() and "goliath (requires outdoors)" in said(), said()
    # a typed command stops a run; so does sbo stop
    o.lua('SAYS = {}; SENT = {}; sbo.command("buff spell shield")')
    o.feed("You are not affected by anything."); o.lua("runSoon()")
    eq(sent()[-1], "cast 'spell shield'", "one buff by name")
    o.lua('send("look")')
    assert o.ev("sbo.buffRun") is None and "another command was sent" in said(), said()
    o.lua('SAYS = {}; sbo.command("buff bless")'); o.lua('sbo.command("stop")')
    assert o.ev("sbo.buffRun") is None and "buff: Stopped" in said(), said()
    # a GMCP affect message for you counts as applied
    o.lua('SAYS = {}; SENT = {}; sbo.command("buff bless")')
    o.feed("You are not affected by anything."); o.lua("runSoon()")
    o.lua('gmcp.char.affect_application_msg = { skill = "bless", target = "you" }; handlers["gmcp.char.affect_application_msg"]("gmcp.char.affect_application_msg"); runSoon()')
    assert "Applied 1, already active 0" in said(), said()
    # A named cooldown reply skips that buff without waiting to re-read affects.
    o.lua('SAYS = {}; SENT = {}; sbo.command("buff cooldown")')
    o.feed("You are not affected by anything."); o.lua("runSoon()")
    eq(sent(), ["affects", "cast 'keen insight'"], "starts with Keen Insight")
    o.feed("'Word of recall' cannot be used again for another 4min 2s."); o.lua("runSoon()")
    eq(sent()[-1], "cast 'keen insight'", "unrelated cooldown leaves this attempt in progress")
    o.feed("'Keen insight' cannot be used again for another 9min 44s."); o.lua("runSoon()")
    eq(sent(), ["affects", "cast 'keen insight'", "cast 'bless'"], "moves on without another affects scan")
    o.feed("You are already affected by that."); o.lua("runSoon()")
    assert "keen insight (cooldown 9min 44s)" in said(), said()
    # Known durations at the cutoff refresh while healthy buffs stay active.
    o.lua('SAYS = {}; SENT = {}; sbo.command("buff everyday")')
    o.feed("You are affected by the following:",
           "Spell: armor - Level 240, modifies ar by 2, for 9 minutes.",
           "Spell: bless - Level 240, modifies saving-spell by 2, for 8 minutes.",
           "Total of 2 magical affects.")
    o.lua("runSoon()")
    eq(sent(), ["affects", "cast 'bless'"], "8 Alyrian minutes refreshes, 9 does not")
    o.feed("You are already affected by that."); o.lua("runSoon()")
    assert "Applied 0, already active 1" in said() and "bless (refresh refused: still active)" in said(), said()

    o.lua('SAYS = {}; SENT = {}; sbo.command("buff bless")')
    o.feed("You are affected by the following:",
           "Spell: bless - Level 240, modifies saving-spell by 2, for 30 seconds.",
           "Total of 1 magical affect.")
    o.lua('runSoon(); handlers["gmcp.char.affect_application_msg"]("gmcp.char.affect_application_msg"); runSoon()')
    eq(sent(), ["affects", "cast 'bless'"], "a near-expiry duration in seconds refreshes")
    assert "Applied 1, already active 0" in said(), said()
    # another character's bad requirement is reported for that character only
    o.feed("Player Information for: Other the tester")
    o.lua('SAYS = {}; sbo.command("buff x")')
    assert "z needs 'nonsense'" in said(), said()
    # a mistake in the script is reported, not run
    set_script("return { softbuns = ")
    o.lua('SAYS = {}; sbo.command("buff")')
    assert "the Oven buffs script has a mistake" in said(), said()


@test
def buff_tops_up_only_the_missing_mixtures_and_verifies():
    o = Oven()
    o.lua("""
      SAYS, SENT = {}, {}
      sbo.log = function(m) SAYS[#SAYS + 1] = m end
      sbo.sendOwn = function(c) SENT[#SENT + 1] = c end
      sbo.characterName = "softbuns"
      getScript = function() return [[return {softbuns = {
        default = "everyday", groups = {{name = "everyday", buffs = {
          {"calm herbs", stock = {mix = "calm", item = "a faint yellow herbal mixture", minimum = 3}},
          "armor"
        }}}
      }}]] end
      function scanDone()
        for id, t in pairs(timers) do
          if t[1] == 0.35 then timers[id] = nil; t[2](); return end
        end
        error("no scan completion queued")
      end
      function INVENTORY(n)
        sbo.buffLine(" You are carrying:")
        sbo.buffLine(("(  %d) a faint yellow herbal mixture (new)"):format(n))
        sbo.buffLine("    a warm brown herbal mixture")
        sbo.buffLine("A total of " .. (n + 1) .. " items weighing 1 stone.")
        scanDone()
      end
      sbo.buff("")
      sbo.buffLine("You are not affected by anything."); scanDone()
      assert(SENT[2] == "inventory")
      INVENTORY(1)
      assert(SENT[3] == "mix 'calm' 2")
      sbo.buffLine("You have successfully created 2 of a faint yellow herbal mixture, at a cost of 2,000 gold.")
      scanDone()
      assert(SENT[4] == "inventory")
      INVENTORY(3)
      assert(SENT[5] == "cast 'armor'" and table.concat(SAYS):find("calm herbs 3/3 in inventory"))
      sbo.buffStop()
      SENT = {}
      sbo.buff(""); sbo.buffLine("You are not affected by anything."); scanDone()
      INVENTORY(4)
      assert(#SENT == 3 and SENT[3] == "cast 'armor'")
      sbo.buffStop()
      SENT = {}
      sbo.buff(""); sbo.buffLine("You are not affected by anything."); scanDone()
      INVENTORY(2)
      sbo.buffLine("You lack the gold."); scanDone()
      assert(SENT[4] == "inventory")
      INVENTORY(2)
      assert(SENT[5] == "cast 'armor'" and sbo.buffRun.skipped[1]:find("2/3 in inventory", 1, true))
    """)


@test
def buff_file_from_1_99_282_moves_into_the_script():
    o = Oven()
    o.lua("""SAYS = {}; sbo.log = function(m) SAYS[#SAYS+1] = m end
      SCRIPTS = {}
      function getScript(name) if SCRIPTS[name] then return SCRIPTS[name], 1 end return -1 end
      function permScript(name, parent, code) SCRIPTS[name] = code; return 1 end""")
    text = 'return { softbuns = { default = "e", groups = { { name = "e", buffs = { "armor" } } } } }'
    open(os.path.join(o.home, "oven_buffs.lua"), "w").write(text)
    o.lua('sbo.command("buff list")')
    eq(o.ev('SCRIPTS["Oven buffs"]'), text, "the file's lists, as they were")
    assert os.path.exists(os.path.join(o.home, "oven_buffs.lua.migrated")) and not os.path.exists(os.path.join(o.home, "oven_buffs.lua"))
    o.feed("Player Information for: Softbuns x")
    o.lua('SAYS = {}; sbo.command("buff list")')
    assert "sbo buff: armor" in " | ".join(o.ev("SAYS").values())


def previous_release():
    """The last committed Oven.lua that differs from the working copy."""
    for ref in ("HEAD", "HEAD~1"):
        try:
            s = subprocess.run(["git", "show", f"{ref}:src/Oven.lua"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        except Exception:
            return None
        if s.replace("@@REPO@@", "x/y") != SRC:
            return s
    return None


def main():
    words = sys.argv[1:]
    failed = 0
    for t in TESTS:
        if words and not any(w in t.__name__ for w in words):
            continue
        try:
            note = t()
            print(f"  ok    {t.__name__}" + (f"  ({note})" if note else ""))
        except Exception as e:
            failed += 1
            print(f"  FAIL  {t.__name__}: {e!r}")
            if not isinstance(e, AssertionError):
                traceback.print_exc()
    print(f"{failed} failed" if failed else "all passed")
    return 1 if failed else 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.exit(main())
