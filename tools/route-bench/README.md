# Wilderness search prototype

Run from the Oven checkout with the Python dependencies for the test suite
and a Rust compiler.

```sh
python3 tools/route-bench/bench.py /path/to/oven_maps/alyria.bmp
```

The harness uses the 2300 × 1500 Alyria bitmap and Oven's terrain cost
function in a fresh Lua 5.1 test profile. It adds a one-way blocked exit near
Rune to exercise blocked movement. It does not read or change the live Mudlet
profile beyond reading the supplied bitmap.

The benchmark compares Lua's wilderness A* with a Rust worker. The worker loads
a temporary grid once and reuses its search workspace. The request timing
includes writing the query and reading and splitting the response. The script
reports grid export and worker startup separately. It checks exact routes,
costs, expansion counts, blocked directions, and the search limit. It also
times the existing Lua planner fixtures and a cold and warm leg estimate on
the Alyria grid.

The headless benchmark excludes Mudlet scheduling and the cost of sending
terrain costs and blocked exits through Mudlet’s process API.

## Trying the worker in Mudlet on Linux

Build the worker and place it in the Mudlet profile folder where
`getMudletHomeDir()` points.

```sh
rustc --edition=2021 -C opt-level=3 tools/route-bench/astar.rs -o /path/to/profile/oven-route-worker
```

In Oven 1.99.206 or later, `sbo config go.trace on` displays planning times
and includes per-search details in saved debug records. Compare the same
`sbo go` request with `sbo config go.worker off` and
`sbo config go.worker on`. Decline each preview to start from the same room.
Repeat once to compare warm searches.

The worker loads each bitmap once. Oven supplies the current terrain costs
and blocked exits for each wilderness search. If the worker is missing or
fails, Oven uses Lua. The worker is off by default and the package contains
no native executable.
