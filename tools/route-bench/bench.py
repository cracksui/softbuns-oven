"""Headless Linux benchmark. Run with Python, the test suite's Lua dependencies, and rustc."""
import argparse
import array
import math
import os
from pathlib import Path
import statistics
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
import run as tests

COUNTER_SITE = "      n = n + 1\n      if n > maxNodes then return nil, nil, n end"
COUNTER_CODE = "      n = n + 1\n      BENCH_EXPANDED = n\n      if n > maxNodes then return nil, nil, n end"
assert tests.SRC.count(COUNTER_SITE) == 1
INSTRUMENTED = tests.SRC.replace(COUNTER_SITE, COUNTER_CODE)
DIRS = [(0, -1), (0, 1), (1, 0), (-1, 0), (1, -1), (-1, -1), (1, 1), (-1, 1)]


def grid_from_bitmap(oven, bitmap, snapshot):
    maps = Path(oven.home) / "oven_maps"
    maps.mkdir(exist_ok=True)
    (maps / "alyria.bmp").write_bytes(bitmap.read_bytes())
    oven.lua("""
      roomExists = function() return false end
      getPath = function() return false end
      G = sbo.gridCosts("Alyria", true)
      assert(G.img)
    """)
    return export_grid(oven, bitmap, snapshot, block_probe=True)


def export_grid(oven, bitmap, snapshot, block_probe=False, road_file=None):
    w, h, stride, offset = (oven.ev(f"G.img.{key}") for key in ("w", "h", "row", "off"))
    raw = bitmap.read_bytes()
    cost_at = oven.ev("G.cost")
    palette = {}
    costs = array.array("d")
    road_palette = {}
    road_bytes = bytearray()
    is_road = oven.ev("function(color) return sbo.isRoadTerrain((sbo.cfg.world.terrain or {})[color]) end")
    for y in range(h):
        row = offset + (h - 1 - y) * stride
        for x in range(w):
            pixel = raw[row + x * 3:row + x * 3 + 3]
            if pixel not in palette:
                palette[pixel] = cost_at(y * w + x) or 0
            costs.append(palette[pixel])
            if road_file:
                if pixel not in road_palette:
                    road_palette[pixel] = int(is_road(pixel[::-1].hex()))
                road_bytes.append(road_palette[pixel])
    if road_file:
        road_file.write_bytes(road_bytes)
    blocked = bytearray(w * h)
    for key, value in oven.ev("G.moves").items():
        if value:
            cell, direction = divmod(key, 8)
            blocked[cell] |= 1 << direction
    # Exercise a learned, one-way refusal on a traversable cell near Rune.
    probe = 440 * w + 600
    if block_probe and w == 2300 and h == 1500 and costs[probe] and costs[probe + 1]:
        blocked[probe] |= 1 << 2
        oven.lua(f"G.moves[{probe * 8 + 2}] = true")
    with snapshot.open("wb") as f:
        f.write(struct.pack("<II", w, h))
        if sys.byteorder != "little":
            little_endian = costs[:]
            little_endian.byteswap()
            little_endian.tofile(f)
        else:
            costs.tofile(f)
        f.write(blocked)
    return w, h, costs, blocked


def checked_route(path, w, costs, blocked, start, end, quick):
    assert path[0] == start and path[-1] == end
    total = 0.0
    for current, dest in zip(path, path[1:]):
        delta = (dest % w - current % w, dest // w - current // w)
        direction = DIRS.index(delta)
        assert not (blocked[current] & (1 << direction)) and costs[dest] > 0
        total += 1 + costs[dest] * 1e-6 if quick else costs[dest]
    return total


def time_ms(action):
    start = time.perf_counter()
    result = action()
    return result, (time.perf_counter() - start) * 1000


def compare_worker(oven, program, snapshot, grid):
    w, h, costs, blocked = grid
    if (w, h) != (2300, 1500):
        raise ValueError("these benchmark endpoints require the 2300 × 1500 Alyria bitmap")
    cases = [
        ("short near Rune", (600, 440), (606, 443), 400000, True),
        ("blocked east exit", (600, 440), (601, 440), 400000, True),
        ("regional", (625, 461), (555, 340), 400000, True),
        ("long wilderness", (625, 461), (1177, 384), 400000, True),
        ("stamina weighted", (625, 461), (1177, 384), 400000, False),
        ("node limit", (625, 461), (1177, 384), 1000, False),
        ("same cell", (600, 440), (600, 440), 0, True),
    ]
    lua_search = oven.ev("""function(start, goal, minimum, limit, quick)
      BENCH_EXPANDED = 0
      local cost = G.cost
      if quick then cost = function(cell) return sbo.gridTravelWeight(G.cost(cell)) end end
      local distance, path = sbo.astar(G.w, G.h, cost, start, goal, minimum, limit, G.moves)
      return BENCH_EXPANDED, distance, path
    end""")
    started = time.perf_counter()
    with subprocess.Popen(
        [str(program), str(snapshot)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as worker:
        assert worker.stdout.readline().strip() == "ready"
        print(f"Worker startup, grid load, and workspace allocation: {(time.perf_counter() - started) * 1000:.1f} ms")
        for label, (x0, y0), (x1, y1), limit, quick in cases:
            start, goal = y0 * w + x0, y1 * w + x1
            if not costs[start] or not costs[goal]:
                raise ValueError(f"{label}: an endpoint is impassable")
            minimum = 1 if quick else oven.ev("G.minCost")

            def query():
                worker.stdin.write(f"{start} {goal} {minimum} {limit} {int(quick)}\n")
                worker.stdin.flush()
                return worker.stdout.readline().split()

            lua_times, rust_times = [], []
            for _ in range(5):
                (expanded, cost, path), elapsed = time_ms(lambda: lua_search(start, goal, minimum, limit, quick))
                lua_times.append(elapsed)
                result, elapsed = time_ms(query)
                rust_times.append(elapsed)
                assert int(result[0]) == expanded, (label, expanded, result[0])
                if cost is None:
                    assert result[1:] == ["none"], (label, result)
                else:
                    cells = list(map(int, result[2:]))
                    assert cells == list(path.values()), label
                    assert math.isclose(float(result[1]), cost, abs_tol=1e-9)
                    assert math.isclose(checked_route(cells, w, costs, blocked, start, goal, quick), cost)
            if label == "blocked east exit":
                assert cells[1] != goal
            status = "no path" if cost is None else f"{len(cells) - 1:,} steps"
            a, b = statistics.median(lua_times), statistics.median(rust_times)
            print(f"{label:19s} {expanded:>7,} expanded, {status:>11s} | Lua {a:>8.3f} ms | Rust + IPC {b:>8.3f} ms | {a / b:>5.1f}×")
        worker.stdin.close()
        assert worker.wait() == 0


def time_planner_fixture(label, fixture):
    reports = []
    base = tests.Oven

    def instrument(*args, **kwargs):
        oven = base(*args, src=INSTRUMENTED, **kwargs)
        oven.L.globals().bench_report = lambda *values: reports.append(values)
        oven.lua("""
          local plan, search, local_walk = sbo.planTrip, sbo.astar, sbo.nearbyMappedWalk
          sbo.nearbyMappedWalk = function(...)
            local start = os.clock()
            local route = local_walk(...)
            if route then bench_report((os.clock() - start) * 1000, 0, 0, 0) end
            return route
          end
          local calls, expanded, search_time = 0, 0, 0
          sbo.astar = function(...)
            BENCH_EXPANDED = 0
            local start = os.clock()
            local cost, path = search(...)
            search_time = search_time + os.clock() - start
            calls, expanded = calls + 1, expanded + BENCH_EXPANDED
            return cost, path
          end
          sbo.planTrip = function(...)
            calls, expanded, search_time = 0, 0, 0
            local start = os.clock()
            local route = plan(...)
            bench_report((os.clock() - start) * 1000, calls, expanded, search_time * 1000)
            return route
          end
        """)
        return oven

    tests.Oven = instrument
    try:
        fixture()
    finally:
        tests.Oven = base
    for total, calls, expanded, search in reports:
        print(f"{label}: planner {total:.3f} ms, {calls} A* calls, {expanded:,} expanded, {search:.3f} ms in A*")


def time_leg_estimate(oven):
    estimate = oven.ev("""function()
      local search = sbo.astar
      local calls, expanded, search_time = 0, 0, 0
      sbo.astar = function(...)
        BENCH_EXPANDED = 0
        local start = os.clock()
        local cost, path = search(...)
        search_time = search_time + os.clock() - start
        calls, expanded = calls + 1, expanded + BENCH_EXPANDED
        return cost, path
      end
      local stamina = sbo.gridLegCost("Alyria", 625, 461, 1177, 384, G)
      sbo.astar = search
      assert(stamina)
      return calls, expanded, search_time * 1000
    end""")
    for cache in ("cold", "warm"):
        (calls, expanded, search_time), total = time_ms(estimate)
        print(f"{cache} leg estimate: {total:.3f} ms, {calls} A* calls, {expanded:,} expanded, {search_time:.3f} ms in A*")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alyria_bmp", type=Path)
    args = parser.parse_args()
    bitmap = args.alyria_bmp.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="oven-route-bench-") as directory:
        directory = Path(directory)
        program = directory / "astar"
        snapshot = directory / "grid"
        subprocess.run([
            "rustc", "--edition=2021", "-C", "opt-level=3", str(Path(__file__).with_name("astar.rs").resolve()),
            "-o", str(program),
        ], check=True)
        os.chdir(ROOT)
        oven = tests.Oven(src=INSTRUMENTED)
        grid, elapsed = time_ms(lambda: grid_from_bitmap(oven, bitmap, snapshot))
        print(f"Grid snapshot: {snapshot.stat().st_size / (1024 * 1024):.1f} MiB in {elapsed:.1f} ms")
        compare_worker(oven, program, snapshot, grid)
        time_leg_estimate(oven)
        os.chdir(ROOT)
        time_planner_fixture("local quest", tests.nearby_quest_go_skips_world_planning)
        time_planner_fixture("world travel fixture", tests.go_plans_the_world)


if __name__ == "__main__":
    main()
