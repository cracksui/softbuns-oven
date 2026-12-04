"""Compare the snapshot-based Rust planner with Oven using an offline map export."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import tempfile
import time

from bench import ROOT, export_grid, tests, time_ms

DIRECTIONS = {"north", "south", "east", "west", "northeast", "northwest", "southeast", "southwest", "up", "down",
              "n", "s", "e", "w", "ne", "nw", "se", "sw", "u", "d"}


def load_profile(profile):
    oven = tests.Oven()
    home = Path(oven.home)
    maps = home / "oven_maps"
    maps.mkdir(exist_ok=True)
    for image in (profile / "oven_maps").glob("*.bmp"):
        if not image.name.startswith("oven_world_"):
            (maps / image.name).symlink_to(image)
    oven.lua("sbo.dbClose()")
    with sqlite3.connect((profile / "oven.db").as_uri() + "?mode=ro", uri=True) as db:
        with sqlite3.connect(home / "oven.db") as copied:
            db.backup(copied)
    data = json.loads((profile / "oven_map.json").read_text())
    rooms, areas, names, locks, area_names, exits, exit_locks, special = {}, {}, {}, {}, {}, {}, {}, {}
    for area in data["areas"]:
        area_names[area["id"]] = area["name"]
        for room in area["rooms"]:
            room_id = room["id"]
            areas[room_id] = area["id"]
            names[room_id] = room.get("name", "")
            locks[room_id] = room.get("locked", False)
            entries = room.get("exits", [])
            rooms[room_id] = oven.L.table_from({e["name"]: e["exitId"] for e in entries if e["name"] in DIRECTIONS})
            special[room_id] = oven.L.table_from({e["name"]: e["exitId"] for e in entries if e["name"] not in DIRECTIONS})
            exit_locks[room_id] = oven.L.table_from({e["name"]: True for e in room.get("exits", []) if e.get("locked")})
            exits[room_id] = room.get("exits", [])
    for key, value in (("EX", rooms), ("AREA", areas), ("NAMES", names), ("LOCKS", locks), ("AREANAMES", area_names), ("EXITLOCK", exit_locks), ("EX_SPECIAL", special)):
        oven.L.globals()[key] = oven.L.table_from(value)
    oven.L.globals().SETTINGS = oven.L.execute((profile / "oven_settings.lua").read_text())
    oven.lua("""
      for _, row in ipairs(SETTINGS) do
        for k, v in pairs(row) do if type(v) == "table" and v[1] then row[k] = SETTINGS[v[1]] end end
      end
      for k, v in pairs(SETTINGS[1]) do sbo.cfg[k] = v end
      sbo.cfg.recallReadyAt = os.time() + 1000
      sbo.cfg.worldgates = nil
      sbo.cfg.clanHall = nil
      getRooms = function() return NAMES end
      getRoomExits = function(id) return EX[id] or {} end
      getRoomName = function(id) return NAMES[id] end
      roomExists = function(id) return NAMES[id] ~= nil end
      getRoomArea = function(id) return AREA[id] end
      getRoomAreaName = function(id) return AREANAMES[id] end
      getAreaTable = function()
        local out = {}
        for id, name in pairs(AREANAMES) do out[name] = id end
        return out
      end
      roomLocked = function(id) return LOCKS[id] end
      getSpecialExitsSwap = function(id) return EX_SPECIAL[id] or {} end
      hasExitLock = function(id, direction) return (EXITLOCK[id] or {})[direction] end
      hasSpecialExitLock = function(id, _, command) return (EXITLOCK[id] or {})[command] end
      local circles = sbo.worldgateCircles()
      function SPECIAL_EXIT(from, to, command)
        return not sbo.deathArrival(to) and not sbo.worldgateWay(from, to, command, circles)
          and (sbo.wayCommand(command) or sbo.WAY_DIRS[command:lower()])
      end
      sbo.mounted = function() return false end
      sbo.stNow = function() return 1474 end
      sbo.travelFunds = function() return 100000 end
      sbo.cfg.tripRest = true
      function SOURCE_FACTS()
        local stats = {}
        local a, b = sbo.terrainCosts()
        local typical = sbo.terrainTypical(a, b)
        local entry = a["@run:paved road"] or b["@run:paved road"] or a["@run"] or b["@run"]
        local runSt = math.max(sbo.RUN_ST_FLOOR, (entry and (entry.n or 0) >= 2) and entry.avg or typical * 0.15)
        local signposts, runs = sbo.signposts(), sbo.runData()
        for _, sign in ipairs(signposts) do
          for name in pairs(sign.dests) do
            local dest = ((runs.endsFrom or {})[name] or {})[tostring(sign.room)] or runs.ends[name]
            local count, measured
            if dest then count, measured = sbo.stRunRooms(sign.room, dest, name) end
            stats[#stats + 1] = {sign.room, name, dest, count, measured}
          end
        end
        return typical, runSt, stats, runs.ends, runs.endsFrom, sbo.allGates()
      end
      function SERVICES()
        local out = {}
        for _, entry in ipairs(sbo.tripEdges(28450, 167020, {})) do
          if not entry.run then
            out[#out + 1] = {entry.from, entry.to, 0, entry.seconds, sbo.legFare({kind="ride",link=entry.link}), entry.fareDelay or 0}
          end
        end
        local rows = sbo.dbRows("SELECT room, cmd, dest FROM room_enters")
        local circles = sbo.worldgateCircles(rows)
        for _, row in ipairs(rows) do
          local command = tostring(row.cmd or ""):lower()
          local from, to = tonumber(row.room), tonumber(row.dest)
          if sbo.wayCommand(command) and to and not sbo.deathArrival(to)
            and command:match("^enter%s+(%S+)") ~= "gate" and not sbo.worldgateWay(from, to, command, circles) then
            out[#out + 1] = {from, to, sbo.terrainTypical(), sbo.TRIP_WALK_SECONDS}
          end
        end
        return out
      end
    """)
    return oven, areas, locks, exits


def snapshot(oven, areas, locks, exits, profile, directory, cases):
    terrain = directory / "alyria.grid"
    roads = directory / "alyria.roads"
    oven.lua('G = sbo.gridCosts("Alyria", false); assert(G.img)')
    export_grid(oven, profile / "oven_maps" / "alyria.bmp", terrain, road_file=roads)
    typical, run_stamina, signs, arrivals, local_arrivals, gates = oven.ev("SOURCE_FACTS")()
    wild = oven.ev("sbo.isWildRoom")
    world = oven.ev("sbo.worldPos")
    special_exit = oven.ev("SPECIAL_EXIT")
    coordinates = set(areas)
    for origin, target in cases:
        coordinates.update((origin, target))
    file = directory / "profile.tsv"
    with file.open("w") as f:
        def row(*values):
            f.write("\t".join(map(str, values)) + "\n")
        row("grid", 1, terrain)
        row("roads", 1, roads)
        for room, area in areas.items():
            row("room", room, area, int(locks[room]), int(bool(wild(room))))
            for edge in exits[room]:
                if not edge.get("locked") and (edge["name"] in DIRECTIONS or special_exit(room, edge["exitId"], edge["name"])):
                    row("exit", room, edge["exitId"])
                    coordinates.add(edge["exitId"])
        for g in gates.values():
            row("entrance", g.wild, g.room, int(bool(g.out)))
            coordinates.add(g.wild)
        for name, dest in arrivals.items():
            row("arrival", name, dest)
            coordinates.add(dest)
        for name, places in (local_arrivals.items() if local_arrivals else []):
            for origin, dest in places.items():
                row("local_arrival", origin, name, dest)
                coordinates.update((int(origin), dest))
        for sign in signs.values():
            origin, name = sign[1], sign[2]
            row("sign", origin, name)
            coordinates.add(origin)
            if sign[4] is not None:
                row("run_length", origin, name, sign[4], int(bool(sign[5])))
        for service in oven.ev("SERVICES")().values():
            values = [service[i] for i in range(1, 7)]
            row("portal" if values[4] is None else "ride", *[value or 0 for value in values])
            coordinates.update(values[:2])
        map_ids = {"Alyria": 1}
        for room in coordinates:
            if not wild(room):
                continue
            pos = world(room)
            if pos and pos.x >= 0 and pos.y >= 0:
                row("position", room, map_ids.setdefault(pos.map, len(map_ids) + 1), pos.x, pos.y)
    return file, typical, run_stamina


def unpack_native(reply):
    if reply == "no-route":
        return None, None
    summary, *legs = reply.split("|")
    status, seconds, stamina, fare = summary.split()
    assert status == "route"
    path = [(kind.lower(), int(start), int(stop)) for kind, start, stop, _ in (leg.split() for leg in legs)]
    return path, (float(seconds), float(stamina), float(fare))


def unpack_lua(plan):
    if plan is None:
        return None, None
    path = [(leg.kind, leg["from"], leg.to) for leg in plan.legs.values()]
    return path, (plan.seconds, plan.cost, plan.gold)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    profile = args.profile.resolve(strict=True)
    cases = [(28450, 28453), (28450, 167020)]
    with tempfile.TemporaryDirectory(prefix="oven-snapshot-bench-") as temporary:
        directory = Path(temporary)
        binary = directory / "planner"
        subprocess.run(["rustc", "--edition=2021", "-O", str(Path(__file__).with_name("astar.rs").resolve()), "-o", str(binary)], check=True)
        os.chdir(ROOT)
        oven, areas, locks, exits = load_profile(profile)
        cell = oven.ev("sbo.cellRoom")
        gate = (cell("Alyria", 625, 461), cell("Alyria", 1363, 667))
        cases.append(gate)
        (file, typical, run_stamina), exported = time_ms(lambda: snapshot(oven, areas, locks, exits, profile, directory, cases))
        print(f"Exported {len(areas):,} rooms and Alyria terrain in {exported:.1f} ms", flush=True)
        finish = time.perf_counter
        started = finish()
        with subprocess.Popen([str(binary), "--snapshot-plan", str(file)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as worker:
            assert worker.stdout.readline().strip() == "snapshot-ready"
            print(f"Rust snapshot load {(finish() - started) * 1000:.1f} ms")
            lua = oven.ev("function(a,b) return sbo.planTrip(a,{b},{}) end")
            oven.lua("sbo.roomGraph()")
            for here, target in cases:
                live = ""
                if (here, target) == gate:
                    oven.lua(f"sbo.worldgateCells = function() return {here}, {target}, 0 end")
                    cost = 2 * typical
                    live = f"|gate {here} {target} {cost:.17g} 3 0 0|gate {target} {here} {cost:.17g} 3 0 0"

                def native():
                    worker.stdin.write(f"{here} 1474 100000 {typical:.17g} {run_stamina:.17g} {target}{live}\n")
                    worker.stdin.flush()
                    return unpack_native(worker.stdout.readline().strip())
                rust_times, lua_times = [], []
                for _ in range(5):
                    r, elapsed = time_ms(native)
                    rust_times.append(elapsed)
                    l, elapsed = time_ms(lambda: unpack_lua(lua(here, target)))
                    lua_times.append(elapsed)
                print(f"{here} → {target} | Lua {statistics.median(lua_times):.2f} ms | Rust + IPC {statistics.median(rust_times):.2f} ms")
                print(f"  Lua  {l}\n  Rust {r}\n  Same leg endpoints: {l[0] == r[0]}")
                assert l[0] is not None and r[0] is not None
                assert l[0] == r[0], f"Route parity failed for {here} → {target}"
                assert all(abs(a-b) <= 1e-6 for a,b in zip(l[1],r[1])), f"Cost parity failed for {here} → {target}"
            worker.stdin.close()
            assert worker.wait() == 0


if __name__ == "__main__":
    main()
