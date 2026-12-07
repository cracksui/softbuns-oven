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

## Installing the worker through Oven

Run `sbo update` on x86-64 Windows or Linux. A published package update also
installs the worker published alongside the package at the same Git commit. Running the command again
retries a missing worker when the package is already current. Explicitly turning
`go.worker` off keeps Rust disabled. If no worker is installed, Oven can use its
built-in planner.

## Publishing worker builds

When the worker source changes, rebuild both x86-64 binaries under `workers/`
with `OVEN_RELEASE_VERSION` set to the Oven version and `OVEN_RELEASE_COMMIT`
set to the 40-character source commit ID. Build with Rust optimization and
strip symbols. Use the Linux GNU target and a native or cross-compiled Windows
target with a static compiler runtime. For each binary, regenerate the adjacent
`.manifest` file containing one line with the version, source commit ID, SHA-256
digest, and exact byte count, separated by spaces. Commit the binaries and
manifests with the package. Lua-only releases can retain the previous worker
build when its protocol is compatible.

## Building the worker locally on Linux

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

With Oven 1.99.210 and a worker built from the matching source, the same switch
also enables the live snapshot planner for Alyria. Oven exports room and travel
facts in short background slices. Rust loads that snapshot once and returns
executable directions and transport legs. Terrain costs and blocked wilderness
moves are refreshed at request time. Known map edits and learned travel changes
invalidate the snapshot. While the snapshot is rebuilding, for routes outside
its coverage, or if the worker fails, Oven plans in Lua. The worker is off by
default in older releases. Oven downloads the native executable separately.

## Snapshot planner prototype

```sh
python3 tools/route-bench/snapshot_bench.py "/path/to/Materia Magica"
rustc --edition=2021 --test tools/route-bench/astar.rs -o /tmp/oven-route-tests
/tmp/oven-route-tests
```

The benchmark expects the Oven database, settings, an exported Mudlet map
(`oven_map.json`), and the Alyria bitmap in that profile. It reads an offline
copy of the database and builds a temporary snapshot from room and exit
records, known entrances, signpost listings and arrivals, and travel services.
Oven's Lua code supplies learned terrain costs and decodes recorded services.
The snapshot contains no candidate walking routes or rank order.

Rust builds and retains the room graph, builds the travel candidates from
those facts, verifies selected wilderness legs, and ranks by time, fare, and
stamina. Each request can supply current stamina, budget, and live travel
options. The benchmark checks the selected legs and costs against Lua, and
reports snapshot creation and loading separately from request time.

The offline comparison uses an exported map and returns route summaries. It
does not use the live worker protocol or send any commands to the game.
