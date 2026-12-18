// Snapshot planner. The snapshot contains map and travel facts, not route candidates.
use super::{Grid, Search};
use std::{
    cmp::Ordering,
    collections::{BTreeMap, BinaryHeap, HashMap, HashSet, VecDeque},
    error::Error,
    fs,
    io::{self, BufRead, Write},
    path::Path,
    rc::Rc,
};

type ErrorBox = Box<dyn Error>;
type Room = i64;
const WALK_SECONDS: f64 = 0.4;
const REST_RATE: f64 = 5.0;

// A crossing ends on dry land. It may start in the water (afloat where a walk stopped: the way back to shore).
// Water isn't limited in length: it's walked and rested in like land; the game says which water needs a vessel.
fn water_tiles(cells: &[usize], indices: &[usize], land: &[u8]) -> Option<usize> {
    let dry = |cell: usize| land[indices[cell]] != 0;
    let count = cells[1..].iter().filter(|&&cell| !dry(cell)).count();
    (count == 0 || dry(*cells.last()?)).then_some(count)
}

const RUN_WINDING: f64 = 1.65;
const SHORT: usize = 120;
const LONG: usize = 280;
const BRIDGES: usize = 6;

#[derive(Clone, Copy)]
struct Position {
    map: usize,
    x: usize,
    y: usize,
}

impl Position {
    fn distance(self, other: Self) -> Option<usize> {
        (self.map == other.map).then(|| self.x.abs_diff(other.x).max(self.y.abs_diff(other.y)))
    }
}

#[derive(Clone, Copy)]
struct RoomInfo {
    area: i64,
    locked: bool,
    wild: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Walk, Wild, Step, Run, Ride, Portal, Recall, Clan, Gate, Teleport, Barrier,
}

#[derive(Clone)]
struct Leg {
    from: Room,
    to: Room,
    kind: Kind,
    steps: usize,
    stamina: f64,
    seconds: f64,
    fare: f64,
    fare_delay: f64,
    verify: bool,
    command: String,
    cells: Vec<usize>,
    vessel: bool,
    rest_need: Option<f64>,
    walk: Option<(Rc<WalkTree>, bool)>,
}

impl Leg {
    fn new(from: Room, to: Room, kind: Kind, steps: usize, stamina: f64, seconds: f64) -> Self {
        Self { from, to, kind, steps, stamina, seconds, fare: 0.0, fare_delay: 0.0, verify: false, command: String::new(), cells: Vec::new(), vessel: false, rest_need: None, walk: None }
    }
}

#[derive(Default)]
struct WalkTree {
    steps: HashMap<Room, usize>,
    parent: HashMap<Room, (Room, Rc<str>)>,
}

type Arcs = HashMap<Room, Vec<(Room, Rc<str>)>>;

#[derive(Default)]
struct MapSnapshot {
    rooms: HashMap<Room, RoomInfo>,
    exits: Arcs,
    reverse: Arcs,
    barriers: Arcs,
    wilds: HashMap<Room, Position>,
    gates: Vec<(Room, Room, String, String)>,
    services: Vec<Leg>,
    runs: Vec<(Room, String)>,
    arrivals: HashMap<String, Room>,
    local_arrivals: HashMap<(Room, String), Room>,
    run_statistics: HashMap<(Room, String), (usize, bool, Option<f64>)>,
}

#[derive(Clone, Default)]
struct Exclusions {
    runs: HashMap<Room, HashSet<String>>,
    steps: HashMap<Room, HashSet<String>>,
    wild: HashSet<(Room, Room)>,
    teleports: HashSet<(Room, Room)>,
    rides: HashSet<String>,
}

impl Exclusions {
    fn step(&self, from: Room, cmd: &str) -> bool {
        self.steps.get(&from).is_some_and(|commands| commands.contains(cmd))
    }

    fn run(&self, from: Room, name: &str) -> bool {
        [from, 0].into_iter().any(|room|
            self.runs.get(&room).is_some_and(|names| names.contains(name)))
    }

    fn leg(&self, leg: &Leg) -> bool {
        match leg.kind {
            Kind::Step | Kind::Portal | Kind::Gate => self.step(leg.from, &leg.command),
            Kind::Teleport => self.teleports.contains(&(leg.from, leg.to)),
            Kind::Ride => self.rides.contains(&leg.command),
            _ => false,
        }
    }
}

struct Request {
    here: Room,
    targets: HashSet<Room>,
    stamina: Option<f64>,
    recovery: Option<StaminaRecovery>,
    budget: Option<f64>,
    typical: f64,
    run_stamina: f64,
    dynamic: Vec<Leg>,
    excluded: Exclusions,
}

struct Planner {
    map: MapSnapshot,
    grids: HashMap<usize, (Grid, Search)>,
    roads: HashMap<usize, Vec<u8>>,
    terrain_flags: HashMap<usize, (Vec<u8>, Vec<u8>)>,
    ranges: Vec<(usize, Room)>,
}

fn number<'a, T: std::str::FromStr>(fields: &mut impl Iterator<Item = &'a str>) -> Result<T, ErrorBox>
where T::Err: Error + 'static {
    Ok(fields.next().ok_or("missing field")?.parse()?)
}

fn leg_fields<'a>(fields: &mut impl Iterator<Item = &'a str>, kind: Kind) -> Result<Leg, ErrorBox> {
    let from = number(fields)?;
    let to = number(fields)?;
    let stamina: f64 = number(fields)?;
    let seconds: f64 = number(fields)?;
    let fare: f64 = number(fields)?;
    let fare_delay: f64 = number(fields)?;
    if [stamina, seconds, fare, fare_delay].into_iter().any(|v| !v.is_finite() || v < 0.0) {
        return Err("invalid leg cost".into());
    }
    let mut leg = Leg::new(from, to, kind, 0, stamina, seconds);
    leg.fare = fare;
    leg.fare_delay = fare_delay;
    leg.command = fields.next().unwrap_or("").into();
    Ok(leg)
}

impl Planner {
    fn load(path: &Path) -> Result<Self, ErrorBox> {
        let mut map = MapSnapshot::default();
        let mut grids = HashMap::new();
        let mut roads = HashMap::new();
        let mut ranges = Vec::new();
        for line in io::BufReader::new(fs::File::open(path)?).lines() {
            let line = line?;
            let mut f = line.split('\t');
            match f.next().unwrap_or("") {
                "room" => {
                    let id = number(&mut f)?;
                    let area = number(&mut f)?;
                    let locked = number::<u8>(&mut f)? != 0;
                    let wild = number::<u8>(&mut f)? != 0;
                    map.rooms.insert(id, RoomInfo { area, locked, wild });
                }
                "barrier" => {
                    let from = number(&mut f)?;
                    let to = number(&mut f)?;
                    let command = f.next().ok_or("missing barrier direction")?.into();
                    map.barriers.entry(to).or_default().push((from, command));
                }
                "exit" => {
                    let from = number(&mut f)?;
                    let to = number(&mut f)?;
                    let command: Rc<str> = f.next().unwrap_or("").into();
                    map.exits.entry(from).or_default().push((to, command.clone()));
                    map.reverse.entry(to).or_default().push((from, command));
                }
                "position" => {
                    let id = number(&mut f)?;
                    let map_id = number(&mut f)?;
                    let x = number(&mut f)?;
                    let y = number(&mut f)?;
                    map.wilds.insert(id, Position { map: map_id, x, y });
                }
                "entrance" => {
                    let from = number(&mut f)?;
                    let to = number(&mut f)?;
                    let outward = number::<u8>(&mut f)? != 0;
                    let enter = f.next().unwrap_or("").into();
                    let exit = if outward { f.next().unwrap_or("00").into() } else { String::new() };
                    map.gates.push((from, to, enter, exit));
                }
                "ride" => map.services.push(leg_fields(&mut f, Kind::Ride)?),
                "portal" => map.services.push(leg_fields(&mut f, Kind::Portal)?),
                "teleport" => map.services.push(leg_fields(&mut f, Kind::Teleport)?),
                "sign" => map.runs.push((number(&mut f)?, f.next().ok_or("missing run name")?.into())),
                "arrival" => {
                    let name = f.next().ok_or("missing run name")?.into();
                    map.arrivals.insert(name, number(&mut f)?);
                }
                "local_arrival" => {
                    let from = number(&mut f)?;
                    let name = f.next().ok_or("missing run name")?.into();
                    map.local_arrivals.insert((from, name), number(&mut f)?);
                }
                "run_length" => {
                    let from = number(&mut f)?;
                    let name = f.next().ok_or("missing run name")?.into();
                    let steps = number(&mut f)?;
                    let measured = number::<u8>(&mut f)? != 0;
                    let need = f.next().map(str::parse::<f64>).transpose()?.filter(|x| x.is_finite() && *x > 0.0);
                    map.run_statistics.insert((from, name), (steps, measured, need));
                }
                "grid" => {
                    let map_id = number(&mut f)?;
                    let file = f.next().ok_or("missing terrain snapshot")?;
                    let grid = Grid::read(&fs::read(file)?)?;
                    let search = Search::new(grid.width * grid.height);
                    grids.insert(map_id, (grid, search));
                }
                "range" => ranges.push((number(&mut f)?, number(&mut f)?)),
                "bitmap" => {
                    let map_id = number(&mut f)?;
                    let file = f.next().ok_or("missing terrain bitmap")?;
                    let grid = Grid::bitmap(&fs::read(file)?)?;
                    let search = Search::new(grid.width * grid.height);
                    grids.insert(map_id, (grid, search));
                }
                "roads" => {
                    let map_id = number(&mut f)?;
                    let file = f.next().ok_or("missing road snapshot")?;
                    roads.insert(map_id, fs::read(file)?);
                }
                "" => {}
                _ => return Err("unknown snapshot record".into()),
            }
        }
        for (id, bytes) in &roads {
            if grids.get(id).is_none_or(|(g, _)| bytes.len() != g.width * g.height) {
                return Err("invalid road snapshot".into());
            }
        }
        let mut planner = Self { map, grids, roads, terrain_flags: HashMap::new(), ranges };
        let anchors: Vec<_> = planner.map.rooms.iter().filter(|(_, room)| room.wild).map(|(&id, _)| id)
            .chain(planner.map.gates.iter().flat_map(|(from, to, _, _)| [*from, *to]))
            .chain(planner.map.services.iter().flat_map(|leg| [leg.from, leg.to]))
            .chain(planner.map.runs.iter().map(|(from, _)| *from))
            .chain(planner.map.arrivals.values().copied())
            .chain(planner.map.local_arrivals.values().copied())
            .collect();
        planner.add_positions(anchors);
        Ok(planner)
    }

    fn add_positions(&mut self, ids: impl IntoIterator<Item = Room>) {
        for id in ids {
            if id < 1_000_000 || self.map.wilds.contains_key(&id) || self.map.rooms.get(&id).is_some_and(|r| !r.wild) {
                continue;
            }
            for &(map, offset) in &self.ranges {
                if let Some((grid, _)) = self.grids.get(&map) {
                    if let Some(cell) = id.checked_sub(offset).and_then(|x| usize::try_from(x).ok()) {
                        if cell < grid.width * grid.height {
                            self.map.wilds.insert(id, Position { map, x: cell % grid.width, y: cell / grid.width });
                            break;
                        }
                    }
                }
            }
        }
    }

    fn map_steps(&self, start: Room, reverse: bool, area: Option<i64>, excluded: &Exclusions) -> WalkTree {
        let map = &self.map;
        let exits = if reverse { &map.reverse } else { &map.exits };
        let mut tree = WalkTree::default();
        tree.steps.insert(start, 0);
        let mut pending = VecDeque::from([start]);
        while let Some(room) = pending.pop_front() {
            if room != start && map.wilds.contains_key(&room) {
                continue;
            }
            let steps = tree.steps[&room] + 1;
            for (to, command) in exits.get(&room).into_iter().flatten() {
                let to = *to;
                if tree.steps.contains_key(&to) || excluded.step(if reverse { to } else { room }, command) {
                    continue;
                }
                let dest = map.rooms.get(&to);
                if dest.is_some_and(|r| r.locked)
                    || area.is_some_and(|a| !dest.is_some_and(|r| r.area == a || r.wild) && !map.wilds.contains_key(&to))
                {
                    continue;
                }
                tree.steps.insert(to, steps);
                tree.parent.insert(to, (room, command.clone()));
                pending.push_back(to);
            }
        }
        tree
    }

    fn graph(&self, request: &Request) -> Graph {
        let map = &self.map;
        let mut graph = Graph::default();
        let mut hubs = HashSet::new();
        let mut recall_hubs: HashSet<_> = request.dynamic.iter()
            .filter(|leg| leg.kind == Kind::Recall).map(|leg| leg.to).collect();
        // Snapshot commands are hex encoded. A secured home exit uses "oven-home:".
        const HOME_EXIT_PREFIX: &str = "6f76656e2d686f6d653a";
        for leg in &map.services {
            if leg.kind == Kind::Portal && leg.command.starts_with(HOME_EXIT_PREFIX)
                && (leg.from == request.here || recall_hubs.contains(&leg.from))
            {
                recall_hubs.insert(leg.to);
            }
        }
        for (wild, room, enter, exit) in &map.gates {
            let mut leg = Leg::new(*wild, *room, Kind::Step, 1, request.typical, WALK_SECONDS);
            leg.command.clone_from(enter);
            if !request.excluded.leg(&leg) { graph.add(leg); }
            if !exit.is_empty() {
                let mut leg = Leg::new(*room, *wild, Kind::Step, 1, request.typical, WALK_SECONDS);
                leg.command.clone_from(exit);
                if !request.excluded.leg(&leg) { graph.add(leg); }
            }
        }
        for leg in map.services.iter().chain(&request.dynamic) {
            if request.excluded.leg(leg) { continue; }
            if matches!(leg.kind, Kind::Ride | Kind::Teleport)
                || (leg.kind == Kind::Portal && !leg.command.starts_with(HOME_EXIT_PREFIX)
                    && (leg.command.starts_with("6f76656e2d63726f73733a") // oven-cross:
                        || map.rooms.get(&leg.from).map(|room| room.area)
                            != map.rooms.get(&leg.to).map(|room| room.area)))
            {
                hubs.extend([leg.from, leg.to]);
            }
            let mut leg = leg.clone();
            if leg.kind == Kind::Portal {
                leg.stamina = request.typical;
            }
            graph.add(leg);
        }
        for (from, name) in &map.runs {
            if request.excluded.run(*from, name) { continue; }
            let key = (*from, name.clone());
            if let Some(&to) = map.local_arrivals.get(&key).or_else(|| map.arrivals.get(name)) {
                if *from == to { continue; }
                let (steps, measured, need) = map.run_statistics.get(&key).copied().unwrap_or((15, false, None));
                let mut leg = Leg::new(*from, to, Kind::Run, steps, steps as f64 * request.run_stamina, run_time(steps, measured));
                leg.command.clone_from(name);
                leg.rest_need = need.or_else(|| measured.then_some((leg.stamina * 1.1).ceil() + 20.0));
                leg.verify = !measured && map.wilds.contains_key(from) && map.wilds.contains_key(&to);
                graph.add(leg);
                hubs.extend([*from, to]);
            }
        }
        let mut anchors = HashSet::from([request.here]);
        anchors.extend(&request.targets);
        for leg in &graph.legs { anchors.extend([leg.from, leg.to]); }
        let local: Vec<_> = anchors.iter().copied().filter(|id| map.rooms.get(id).is_some_and(|r| {
            !r.wild || *id == request.here || request.targets.contains(id)
        })).collect();
        let wild: Vec<_> = anchors.into_iter().filter(|id| map.wilds.contains_key(id)).collect();

        let mut trees = Vec::new();
        if map.rooms.contains_key(&request.here) { trees.push((request.here, false, None)); }
        for &target in &request.targets {
            if map.rooms.contains_key(&target) { trees.push((target, true, None)); }
        }
        for id in recall_hubs {
            if id != request.here && map.rooms.get(&id).is_some_and(|r| !r.wild) {
                trees.push((id, false, None));
            }
        }
        for id in hubs {
            if let Some(info) = map.rooms.get(&id).filter(|r| !r.wild) {
                if id != request.here { trees.push((id, false, Some(info.area))); }
                if !request.targets.contains(&id) { trees.push((id, true, Some(info.area))); }
            }
        }
        for (root, reverse, area) in trees {
            let tree = Rc::new(self.map_steps(root, reverse, area, &request.excluded));
            for &other in &local {
                if let Some(&steps) = tree.steps.get(&other).filter(|&&n| n > 0) {
                    let (from, to) = if reverse { (other, root) } else { (root, other) };
                    let mut leg = Leg::new(from, to, Kind::Walk, steps, steps as f64 * request.typical, steps as f64 * WALK_SECONDS);
                    leg.walk = Some((tree.clone(), reverse));
                    graph.add(leg);
                }
            }
        }
        for &from in &wild {
            for &to in &wild {
                if from == to || request.excluded.wild.contains(&(from, to)) { continue; }
                if let Some(n) = map.wilds[&from].distance(map.wilds[&to]).filter(|n| *n <= SHORT) {
                    let mut leg = Leg::new(from, to, Kind::Wild, n, 0.0, n.max(1) as f64 * WALK_SECONDS);
                    leg.verify = true;
                    graph.add(leg);
                }
            }
        }
        graph.wild = wild;
        graph
    }

    fn verify(&mut self, leg: &mut Leg, limit: usize) {
        leg.verify = false;
        let a = self.map.wilds[&leg.from];
        let b = self.map.wilds[&leg.to];
        leg.stamina = f64::INFINITY;
        if let Some((grid, search)) = self.grids.get_mut(&a.map) {
            if a.x >= grid.width || a.y >= grid.height || b.x >= grid.width || b.y >= grid.height {
                return;
            }
            let from = a.y * grid.width + a.x;
            let to = b.y * grid.width + b.x;
            if grid.cost(to) == 0.0 { return; }
            let land = self.terrain_flags.get(&a.map).zip(grid.palette.as_ref())
                .map(|((_, dry), palette)| (palette.indices.as_slice(), dry.as_slice()));
            let (_, mut path) = search.run(grid, from, to, 1.0, (limit + 1).pow(2), true, Some(limit), None);
            let mut water = 0;
            if let (Some((_, cells)), Some((indices, dry))) = (&path, land) {
                if let Some(count) = water_tiles(cells, indices, dry) {
                    water = count;
                } else if dry[indices[to]] != 0 {
                    (_, path) = search.run(grid, from, to, 1.0, (limit + 1).pow(2), true, Some(limit), land);
                } else {
                    return;
                }
            }
            if let Some((_, cells)) = path.filter(|(_, c)| c.len() > 1 && c.len() - 1 <= limit) {
                leg.steps = cells.len() - 1;
                leg.seconds = leg.steps as f64 * WALK_SECONDS;
                leg.stamina = cells[1..].iter().map(|&cell| grid.cost(cell)).sum();
                leg.vessel = water > 0;
                leg.cells = cells;
            }
        }
    }

    fn road_steps(&self, origin: Position, goal: Position) -> Option<usize> {
        let (grid, _) = self.grids.get(&origin.map)?;
        let roads = self.roads.get(&origin.map);
        let palette = self.terrain_flags.get(&origin.map).zip(grid.palette.as_ref());
        if roads.is_none() && palette.is_none() {
            return None;
        }
        let road = |cell| {
            if let Some(roads) = roads {
                roads[cell] != 0
            } else if let Some(((flags, _), colors)) = palette {
                flags[colors.indices[cell]] != 0
            } else {
                false
            }
        };
        // the whole map: a road can swing far out of the box around its ends (New Rigel to Avarice: 200 rows south)
        let (x_min, y_min, x_max, y_max) = (0, 0, grid.width - 1, grid.height - 1);
        let mut pending = VecDeque::from([(origin.x, origin.y, 0)]);
        let mut seen = HashSet::from([(origin.x, origin.y)]);
        while let Some((x, y, steps)) = pending.pop_front() {
            if (x, y) == (goal.x, goal.y) { return Some(steps); }
            for (dx, dy) in super::DIRECTIONS {
                let (nx, ny) = (x.wrapping_add_signed(dx), y.wrapping_add_signed(dy));
                if (x_min..=x_max).contains(&nx) && (y_min..=y_max).contains(&ny)
                    && road(ny * grid.width + nx) && seen.insert((nx, ny))
                {
                    pending.push_back((nx, ny, steps + 1));
                }
            }
        }
        None
    }

    fn plan_barrier(&mut self, request: &Request) -> Option<(Vec<Leg>, Weight)> {
        let mut goals: Vec<_> = request.targets.iter().copied().collect();
        goals.sort_unstable();
        let mut doors = BTreeMap::<usize, HashMap<Room, Leg>>::new();
        for goal in goals {
            let Some(info) = self.map.rooms.get(&goal).filter(|r| !r.wild) else { continue };
            let remaining = self.map_steps(goal, true, Some(info.area), &request.excluded);
            let mut destinations: Vec<_> = remaining.steps.into_iter().collect();
            destinations.sort_unstable();
            for (to, steps) in destinations {
                for (from, command) in self.map.barriers.get(&to).into_iter().flatten() {
                    if remaining.parent.contains_key(from) || *from == goal
                        || request.excluded.step(*from, command)
                    {
                        continue;
                    }
                    let mut leg = Leg::new(*from, to, Kind::Barrier, 0, 0.0, 0.0);
                    leg.command = format!("{command}:{goal}");
                    doors.entry(steps).or_default().entry(*from).or_insert(leg);
                }
            }
        }

        // Rank the verified suffix first. Within each distance, the regular planner
        // chooses the fastest reachable approach using the available travel options.
        let mut checked = HashSet::new();
        for (_, mut candidates) in doors {
            candidates.retain(|room, _| checked.insert(*room));
            if candidates.is_empty() { continue; }
            let approach = Request {
                targets: candidates.keys().copied().collect(), dynamic: request.dynamic.clone(),
                excluded: request.excluded.clone(), ..*request
            };
            if let Some((mut legs, weight)) = self.plan(&approach) {
                let at = legs.last().map_or(request.here, |leg| leg.to);
                legs.push(candidates.remove(&at)?);
                return Some((legs, weight));
            }
        }
        None
    }

    fn add_final_walks(&self, graph: &mut Graph, request: &Request, limit: f64) {
        if limit <= (SHORT + 1) as f64 * WALK_SECONDS { return; }
        let mut approaches = HashMap::new();
        for &goal in &request.targets {
            if self.map.wilds.contains_key(&goal) {
                approaches.insert(goal, 0.0_f64);
            }
            let local_walks = graph.incoming.get(&goal).into_iter().flatten()
                .map(|&id| &graph.legs[id]).filter(|leg| leg.kind == Kind::Walk)
                .map(|leg| (leg.from, leg.seconds));
            for (room, walk_seconds) in std::iter::once((goal, 0.0)).chain(local_walks) {
                for &id in graph.incoming.get(&room).into_iter().flatten() {
                    let leg = &graph.legs[id];
                    if leg.kind != Kind::Step || !self.map.wilds.contains_key(&leg.from) { continue; }
                    let seconds = walk_seconds + leg.seconds;
                    let best = approaches.entry(leg.from).or_insert(seconds);
                    *best = best.min(seconds);
                }
            }
        }
        if approaches.is_empty() { return; }
        let times = graph.minimum_times(request.here, limit);
        let existing: HashSet<_> = graph.legs.iter().filter(|leg| leg.kind == Kind::Wild)
            .map(|leg| (leg.from, leg.to)).collect();
        let mut walks = Vec::new();
        for (to, suffix) in approaches {
            let goal = self.map.wilds[&to];
            for &from in &graph.wild {
                let Some(&prefix) = times.get(&from) else { continue };
                if existing.contains(&(from, to)) || request.excluded.wild.contains(&(from, to)) { continue; }
                let Some(n) = self.map.wilds[&from].distance(goal)
                    .filter(|n| (SHORT + 1..=LONG).contains(n)) else { continue };
                if prefix + n as f64 * WALK_SECONDS + suffix <= limit {
                    let mut leg = Leg::new(from, to, Kind::Wild, n, 0.0, n as f64 * WALK_SECONDS);
                    leg.verify = true;
                    walks.push(leg);
                }
            }
        }
        walks.sort_unstable_by_key(|leg| (leg.from, leg.to));
        for leg in walks { graph.add(leg); }
    }

    fn plan(&mut self, request: &Request) -> Option<(Vec<Leg>, Weight)> {
        self.add_positions(std::iter::once(request.here).chain(request.targets.iter().copied())
            .chain(request.dynamic.iter().flat_map(|leg| [leg.from, leg.to])));
        let mut graph = self.graph(request);
        let mut bridged = false;
        let mut baseline = None;
        for _ in 0..32 {
            let forward = graph.reachable([request.here], false);
            if !request.targets.iter().any(|id| forward.contains(id)) && !bridged {
                bridged = true;
                let backward = graph.reachable(request.targets.iter().copied(), true);
                let mut pairs = Vec::new();
                for &from in graph.wild.iter().filter(|id| forward.contains(id)) {
                    for &to in graph.wild.iter().filter(|id| backward.contains(id)) {
                        if request.excluded.wild.contains(&(from, to)) { continue; }
                        if let Some(n) = self.map.wilds[&from].distance(self.map.wilds[&to]).filter(|n| *n > 0 && *n <= LONG) {
                            pairs.push((n, from, to));
                        }
                    }
                }
                pairs.sort_unstable();
                for (n, from, to) in pairs.into_iter().take(BRIDGES) {
                    let mut leg = Leg::new(from, to, Kind::Wild, n, 0.0, 0.0);
                    self.verify(&mut leg, LONG);
                    if leg.stamina.is_finite() { graph.add(leg); }
                }
            }
            let mode = if baseline.is_some() { RankMode::Fastest } else { RankMode::FirstRoute };
            let Some((path, weight)) = graph.best_route(request, mode) else { break };
            let mut changed = false;
            // Start with the approach to the destination.
            for &id in path.iter().rev() {
                if graph.legs[id].verify {
                    let leg = &mut graph.legs[id];
                    if leg.kind == Kind::Run {
                        let a = self.map.wilds[&leg.from];
                        let b = self.map.wilds[&leg.to];
                        if a.map == b.map && leg.steps > 0 {
                            // no road on the map: measured runs are a median 1.64 times the straight line
                            let winding = (leg.steps as f64 * RUN_WINDING).ceil() as usize;
                            leg.steps = leg.steps.max(self.road_steps(a, b).unwrap_or(winding));
                            leg.seconds = run_time(leg.steps, false);
                            leg.stamina = leg.steps as f64 * request.run_stamina;
                        }
                        leg.verify = false;
                    } else {
                        let limit = if leg.steps > SHORT { LONG } else { SHORT };
                        self.verify(leg, limit);
                    }
                    changed = true;
                }
            }
            if !changed {
                if baseline.is_none() {
                    // A recall or ride can make the target reachable without finding a
                    // competitive walk to its entrance. Rank both against this first route.
                    self.add_final_walks(&mut graph, request, weight.seconds + weight.fare_delay);
                    baseline = Some((path, weight));
                    continue;
                }
                return Some((path.into_iter().map(|id| graph.legs[id].clone()).collect(), weight));
            }
        }
        graph.best_route(request, RankMode::Verified).or(baseline)
            .map(|(path, weight)| (path.into_iter().map(|id| graph.legs[id].clone()).collect(), weight))
    }
}

fn run_time(steps: usize, measured: bool) -> f64 {
    let seconds = steps as f64 / 12.0;
    2.0 + seconds + if measured { 0.0 } else { (seconds * 0.3).max(6.0) }
}

#[derive(Default)]
struct Graph {
    legs: Vec<Leg>,
    out: HashMap<Room, Vec<usize>>,
    incoming: HashMap<Room, Vec<usize>>,
    wild: Vec<Room>,
}

#[derive(Clone, Copy)]
struct StaminaRecovery {
    passive: f64,
    maximum: f64,
    walk_cost: f64,
}

impl StaminaRecovery {
    fn rest_rate(self) -> f64 { self.passive.max(REST_RATE) }

    fn apply(self, leg: &Leg, available: f64) -> (f64, f64) {
        let need = match leg.kind {
            Kind::Walk if self.walk_cost > 0.0 => (leg.steps as f64 * self.walk_cost * 1.15).ceil() + 20.0,
            Kind::Wild => (leg.stamina * 1.15).ceil() + 20.0,
            Kind::Run => leg.rest_need.unwrap_or(0.0),
            _ => 0.0,
        }.min(self.maximum);
        let shortfall = if available < self.maximum / 2.0 { (need - available).max(0.0) } else { 0.0 };
        // Run and wilderness costs already reflect the stamina regained in motion.
        let gain = if matches!(leg.kind, Kind::Run | Kind::Wild) { 0.0 } else { self.passive * leg.seconds };
        let spent = if leg.kind == Kind::Walk && self.walk_cost > 0.0 {
            leg.steps as f64 * self.walk_cost
        } else {
            leg.stamina
        };
        let left = (available + shortfall + gain - spent).clamp(0.0, self.maximum);
        (left, shortfall / self.rest_rate())
    }
}

#[derive(Clone, Copy, Debug, Default)]
struct Weight {
    stamina: f64,
    seconds: f64,
    fare: f64,
    fare_delay: f64,
    available: f64,
    unchecked_legs: usize,
    after_recall: bool,
}

impl Weight {
    fn compare(self, other: Self) -> Ordering {
        self.unchecked_legs.cmp(&other.unchecked_legs)
            .then_with(|| (self.seconds + self.fare_delay).total_cmp(&(other.seconds + other.fare_delay)))
            .then(self.stamina.total_cmp(&other.stamina))
            .then(self.fare.total_cmp(&other.fare))
    }

    fn dominates(self, other: Self, budget: Option<f64>, request: &Request) -> bool {
        if self.compare(other) == Ordering::Greater || (budget.is_some() && self.fare > other.fare) {
            return false;
        }
        if self.after_recall { return true; }
        if other.after_recall { return false; }
        if let Some(model) = request.recovery {
            // A slower return to this room solely to regenerate cannot beat resting in place.
            let elapsed = (other.seconds - self.seconds).max(0.0);
            self.available + elapsed * model.rest_rate() + 1e-9 >= other.available
        } else {
            request.stamina.is_none() || self.stamina <= other.stamina
        }
    }

    fn add(self, leg: &Leg, request: &Request) -> Self {
        let stamina = self.stamina + leg.stamina;
        let after_recall = self.after_recall
            || (leg.kind == Kind::Recall && matches!(leg.command.as_str(), "default" | "default-home"));
        let (available, rest) = if after_recall {
            (self.available, 0.0)
        } else if let Some(model) = request.recovery {
            model.apply(leg, self.available)
        } else {
            let rest = request.stamina.map_or(0.0, |s| ((stamina - s).max(0.0) - (self.stamina - s).max(0.0)) / REST_RATE);
            (self.available, rest)
        };
        Self { stamina, seconds: self.seconds + leg.seconds + rest, fare: self.fare + leg.fare,
            fare_delay: self.fare_delay + leg.fare_delay, available, unchecked_legs: self.unchecked_legs, after_recall }
    }

}

#[derive(Clone, Copy)]
struct QueueEntry {
    id: usize,
    weight: Weight,
}

impl Ord for QueueEntry {
    fn cmp(&self, other: &Self) -> Ordering {
        other.weight.compare(self.weight).then(other.id.cmp(&self.id))
    }
}
impl PartialOrd for QueueEntry {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> { Some(self.cmp(other)) }
}
impl PartialEq for QueueEntry {
    fn eq(&self, other: &Self) -> bool { self.cmp(other) == Ordering::Equal }
}
impl Eq for QueueEntry {}

#[derive(Clone, Copy, PartialEq)]
enum RankMode {
    FirstRoute,
    Fastest,
    Verified,
}

impl Graph {
    fn add(&mut self, leg: Leg) {
        if leg.from != leg.to {
            let id = self.legs.len();
            self.out.entry(leg.from).or_default().push(id);
            self.incoming.entry(leg.to).or_default().push(id);
            self.legs.push(leg);
        }
    }

    fn reachable(&self, starts: impl IntoIterator<Item = Room>, backwards: bool) -> HashSet<Room> {
        let mut seen: HashSet<_> = starts.into_iter().collect();
        let mut queue: VecDeque<_> = seen.iter().copied().collect();
        let adj = if backwards { &self.incoming } else { &self.out };
        while let Some(room) = queue.pop_front() {
            for &id in adj.get(&room).into_iter().flatten() {
                let leg = &self.legs[id];
                let next = if backwards { leg.from } else { leg.to };
                if leg.stamina.is_finite() && seen.insert(next) {
                    queue.push_back(next);
                }
            }
        }
        seen
    }

    fn minimum_times(&self, start: Room, limit: f64) -> HashMap<Room, f64> {
        let mut times = HashMap::from([(start, 0.0)]);
        let mut pending = BinaryHeap::from([QueueEntry { id: start as usize, weight: Weight::default() }]);
        while let Some(QueueEntry { id, weight }) = pending.pop() {
            let room = id as Room;
            if weight.seconds > times[&room] { continue; }
            for &leg in self.out.get(&room).into_iter().flatten() {
                let leg = &self.legs[leg];
                if !leg.stamina.is_finite() { continue; }
                let seconds = weight.seconds + leg.seconds + leg.fare_delay;
                if seconds >= limit || times.get(&leg.to).is_some_and(|&time| seconds >= time) { continue; }
                times.insert(leg.to, seconds);
                pending.push(QueueEntry { id: leg.to as usize, weight: Weight { seconds, ..Weight::default() } });
            }
        }
        times
    }

    fn best_route(&self, request: &Request, mode: RankMode) -> Option<(Vec<usize>, Weight)> {
        self.rank(request, request.budget, mode)
            .or_else(|| request.budget.and_then(|_| self.rank(request, None, mode)))
    }

    fn rank(&self, request: &Request, budget: Option<f64>, mode: RankMode) -> Option<(Vec<usize>, Weight)> {
        struct Label {
            room: Room,
            weight: Weight,
            previous: Option<(usize, usize)>,
            removed: bool,
        }
        let zero = Weight { available: request.stamina.unwrap_or(0.0), ..Weight::default() };
        let mut labels = vec![Label { room: request.here, weight: zero, previous: None, removed: false }];
        let mut pending = BinaryHeap::from([QueueEntry { id: 0, weight: zero }]);
        let mut known = HashMap::from([(request.here, vec![0])]);
        while let Some(entry) = pending.pop() {
            let at = &labels[entry.id];
            if at.removed { continue; }
            let room = at.room;
            if request.targets.contains(&room) {
                let mut path = Vec::new();
                let mut id = entry.id;
                while let Some((parent, leg)) = labels[id].previous {
                    path.push(leg);
                    id = parent;
                }
                path.reverse();
                return Some((path, entry.weight));
            }
            for &id in self.out.get(&room).into_iter().flatten() {
                let leg = &self.legs[id];
                if !leg.stamina.is_finite() || (mode == RankMode::Verified && leg.verify) { continue; }
                let mut weight = entry.weight.add(leg, request);
                if mode == RankMode::FirstRoute && leg.verify { weight.unchecked_legs += 1; }
                if budget.is_some_and(|gold| weight.fare > gold) { continue; }
                let seen = known.entry(leg.to).or_default();
                if seen.iter().any(|&i| labels[i].weight.dominates(weight, budget, request)) { continue; }
                seen.retain(|&i| {
                    let remove = weight.dominates(labels[i].weight, budget, request);
                    if remove { labels[i].removed = true; }
                    !remove
                });
                let index = labels.len();
                labels.push(Label { room: leg.to, weight, previous: Some((entry.id, id)), removed: false });
                seen.push(index);
                pending.push(QueueEntry { id: index, weight });
            }
        }
        None
    }
}

pub(super) fn run(file: &Path, live: bool) -> Result<(), ErrorBox> {
    let mut planner = Planner::load(file)?;
    let mut output = io::BufWriter::new(io::stdout().lock());
    if live {
        writeln!(output, "snapshot-ready recall-hubs constraints barriers stamina-eta")?;
    } else {
        writeln!(output, "snapshot-ready")?;
    }
    output.flush()?;
    for line in io::stdin().lock().lines() {
        let line = line?;
        if live && line == "palettes" {
            write!(output, "palettes")?;
            for (id, (grid, _)) in &planner.grids {
                if let Some(colors) = &grid.palette {
                    write!(output, "|{id} {} {}", grid.width, grid.height)?;
                    for sample in &colors.samples { write!(output, " {sample}")?; }
                }
            }
            writeln!(output)?;
            output.flush()?;
            continue;
        }
        if live && line.starts_with("terrain ") {
            let mut parts = line.split('|');
            let id: usize = parts.next().unwrap()[8..].parse()?;
            let costs = parts.next().ok_or("missing terrain costs")?;
            let blocked = parts.next().ok_or("missing terrain exits")?;
            let flags = |data: Option<&str>| -> Result<Vec<u8>, ErrorBox> {
                Ok(data.ok_or("missing terrain flags")?.split_whitespace().map(str::parse).collect::<Result<_, _>>()?)
            };
            let roads = flags(parts.next())?;
            let dry = flags(parts.next())?;
            let (grid, _) = planner.grids.get_mut(&id).ok_or("unknown terrain map")?;
            let count = grid.palette.as_ref().ok_or("missing palette")?.samples.len();
            if roads.len() != count || dry.len() != count {
                return Err("invalid terrain flags".into());
            }
            grid.configure(&format!("{costs}|{blocked}"))?;
            planner.terrain_flags.insert(id, (roads, dry));
            writeln!(output, "terrain-ready")?;
            output.flush()?;
            continue;
        }
        let mut pieces = line.split('|');
        let mut fields = pieces.next().unwrap_or("").split_whitespace();
        let here = number(&mut fields)?;
        let stamina: f64 = number(&mut fields)?;
        let budget: f64 = number(&mut fields)?;
        let typical: f64 = number(&mut fields)?;
        let run_stamina: f64 = number(&mut fields)?;
        let targets = fields.map(str::parse).collect::<Result<HashSet<_>, _>>()?;
        if [stamina, budget, typical, run_stamina].iter().any(|n| !n.is_finite())
            || typical <= 0.0 || run_stamina <= 0.0 || targets.is_empty()
        {
            return Err("invalid snapshot request".into());
        }
        let mut dynamic = Vec::new();
        let mut excluded = Exclusions::default();
        let mut barriers = false;
        let mut recovery = None;
        for piece in pieces {
            let mut f = piece.split_whitespace();
            let option = f.next();
            if option == Some("barriers") { barriers = true; continue; }
            if option == Some("recovery") {
                let passive: f64 = number(&mut f)?;
                let maximum: f64 = number(&mut f)?;
                let walk_cost: f64 = number(&mut f)?;
                if ![passive, maximum, walk_cost].into_iter().all(f64::is_finite)
                    || passive < 0.0 || maximum <= 0.0 || walk_cost < 0.0 || stamina < 0.0
                {
                    return Err("invalid stamina recovery model".into());
                }
                recovery = Some(StaminaRecovery { passive, maximum, walk_cost });
                continue;
            }
            if option == Some("avoid") {
                let kind = f.next().ok_or("missing excluded leg type")?;
                let from = number(&mut f)?;
                let key = f.next().ok_or("missing excluded leg key")?;
                match kind {
                    "run" => { excluded.runs.entry(from).or_default().insert(key.into()); }
                    "step" => { excluded.steps.entry(from).or_default().insert(key.into()); }
                    "wild" => { excluded.wild.insert((from, key.parse()?)); }
                    "teleport" => { excluded.teleports.insert((from, key.parse()?)); }
                    "ride" => { excluded.rides.insert(key.into()); }
                    _ => return Err("unknown excluded travel option".into()),
                }
                continue;
            }
            let kind = match option {
                Some("recall") => Kind::Recall,
                Some("clan") => Kind::Clan,
                Some("gate") => Kind::Gate,
                Some("step") => Kind::Step,
                _ => return Err("unknown live travel option".into()),
            };
            dynamic.push(leg_fields(&mut f, kind)?);
        }
        let request = Request { here, targets, stamina: (stamina >= 0.0).then_some(stamina),
            budget: (budget >= 0.0).then_some(budget), recovery, typical, run_stamina, dynamic, excluded };
        if let Some((legs, cost)) = if barriers { planner.plan_barrier(&request) } else { planner.plan(&request) } {
            write!(output, "route {:.8} {:.8} {:.8}", cost.seconds, cost.stamina, cost.fare)?;
            for leg in legs {
                write!(output, "|{:?} {} {} {}", leg.kind, leg.from, leg.to, leg.steps)?;
                if live {
                    let command = if leg.command.is_empty() { "-" } else { &leg.command };
                    write!(output, " {:.17} {:.17} {:.17} {} {command}",
                        leg.stamina, leg.seconds, leg.fare, u8::from(leg.vessel))?;
                    if let Some((tree, reverse)) = &leg.walk {
                        let mut steps = Vec::new();
                        let mut at = if *reverse { leg.from } else { leg.to };
                        let destination = if *reverse { leg.to } else { leg.from };
                        while at != destination {
                            let (next, command) = tree.parent.get(&at).ok_or("missing walk parent")?;
                            steps.push((if *reverse { *next } else { at }, command));
                            at = *next;
                        }
                        if !reverse { steps.reverse(); }
                        for (room, command) in steps { write!(output, " {room}:{command}")?; }
                    } else if !leg.cells.is_empty() {
                        let pos = planner.map.wilds[&leg.from];
                        let (grid, _) = &planner.grids[&pos.map];
                        for pair in leg.cells.windows(2) {
                            let dx = (pair[1] % grid.width) as isize - (pair[0] % grid.width) as isize;
                            let dy = (pair[1] / grid.width) as isize - (pair[0] / grid.width) as isize;
                            let direction = super::DIRECTIONS.iter().position(|&d| d == (dx, dy)).ok_or("invalid walk step")?;
                            write!(output, " {}", direction + 1)?;
                        }
                    }
                }
            }
            writeln!(output)?;
        } else {
            writeln!(output, "no-route")?;
        }
        output.flush()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request() -> Request {
        Request {
            here: 1, targets: HashSet::from([3]), stamina: None, recovery: None, budget: None,
            typical: 1.0, run_stamina: 1.0, dynamic: Vec::new(), excluded: Exclusions::default(),
        }
    }

    #[test]
    fn excludes_a_failed_direction_from_both_searches() {
        let mut planner = Planner {
            map: MapSnapshot::default(), grids: HashMap::new(), roads: HashMap::new(),
            terrain_flags: HashMap::new(), ranges: Vec::new(),
        };
        for id in 1..=3 {
            planner.map.rooms.insert(id, RoomInfo { area: 1, locked: false, wild: false });
        }
        for (from, to) in [(1, 2), (2, 3)] {
            planner.map.exits.entry(from).or_default().push((to, "65".into()));
            planner.map.reverse.entry(to).or_default().push((from, "65".into()));
        }
        let mut req = request();
        assert!(planner.plan(&req).is_some());
        req.excluded.steps.entry(2).or_default().insert("65".into());
        assert!(planner.plan(&req).is_none());
    }

    #[test]
    fn walks_to_the_reachable_side_of_a_known_barrier() {
        let mut planner = Planner {
            map: MapSnapshot::default(), grids: HashMap::new(), roads: HashMap::new(),
            terrain_flags: HashMap::new(), ranges: Vec::new(),
        };
        for id in 1..=4 {
            planner.map.rooms.insert(id, RoomInfo { area: 1, locked: false, wild: false });
        }
        planner.map.exits.insert(1, vec![(2, "65".into())]);
        planner.map.reverse.insert(2, vec![(1, "65".into())]);
        planner.map.barriers.insert(4, vec![(2, "7365".into())]);
        planner.map.reverse.insert(3, vec![(4, "7377".into())]);
        let mut req = request();
        assert!(planner.plan(&req).is_none());
        let (legs, weight) = planner.plan_barrier(&req).unwrap();
        assert_eq!(legs.iter().map(|l| (l.kind, l.from, l.to)).collect::<Vec<_>>(),
            [(Kind::Walk, 1, 2), (Kind::Barrier, 2, 4)]);
        assert_eq!(legs[1].command, "7365:3");
        assert_eq!(weight.seconds, WALK_SECONDS);
        req.here = 2;
        assert_eq!(planner.plan_barrier(&req).unwrap().0.len(), 1);
        req.excluded.steps.insert(2, HashSet::from(["7365".into()]));
        assert!(planner.plan_barrier(&req).is_none());
        req.excluded = Exclusions::default();
        req.dynamic.push(Leg::new(2, 3, Kind::Portal, 1, 1.0, WALK_SECONDS));
        assert!(planner.plan(&req).is_some());
    }

    #[test]
    fn prefers_the_closest_verified_suffix_and_rejects_multiple_barriers() {
        let mut planner = Planner {
            map: MapSnapshot::default(), grids: HashMap::new(), roads: HashMap::new(),
            terrain_flags: HashMap::new(), ranges: Vec::new(),
        };
        for id in 1..=9 {
            planner.map.rooms.insert(id, RoomInfo { area: 1, locked: false, wild: false });
        }
        for (from, to) in [(1, 4), (4, 5), (5, 6), (8, 3)] {
            planner.map.exits.entry(from).or_default().push((to, "6e".into()));
            planner.map.reverse.entry(to).or_default().push((from, "6e".into()));
        }
        planner.map.barriers.insert(9, vec![(1, "77".into())]);
        planner.map.barriers.insert(8, vec![(4, "77".into()), (9, "77".into())]);
        planner.map.barriers.insert(3, vec![(6, "6e".into())]);

        let mut req = request();
        let (legs, _) = planner.plan_barrier(&req).unwrap();
        assert_eq!((legs.last().unwrap().from, legs.last().unwrap().to), (6, 3));
        req.excluded.steps.insert(6, HashSet::from(["6e".into()]));
        let (legs, _) = planner.plan_barrier(&req).unwrap();
        assert_eq!((legs.last().unwrap().from, legs.last().unwrap().to), (4, 8));
        req.excluded.steps.insert(4, HashSet::from(["77".into()]));
        assert!(planner.plan_barrier(&req).is_none());
    }

    #[test]
    fn rank_respects_budget_and_reuses_graph_for_a_different_request() {
        let mut graph = Graph::default();
        graph.add(Leg::new(1, 2, Kind::Walk, 10, 10.0, 4.0));
        graph.add(Leg::new(2, 3, Kind::Walk, 10, 10.0, 4.0));
        let mut ride = Leg::new(1, 3, Kind::Ride, 0, 0.0, 1.0);
        ride.fare = 25.0;
        graph.add(ride);

        let req = request();
        assert_eq!(graph.rank(&req, Some(24.0), RankMode::Fastest).unwrap().0, [0, 1]);
        assert_eq!(graph.rank(&req, Some(25.0), RankMode::Fastest).unwrap().0, [2]);
    }

    #[test]
    fn rank_accounts_for_stamina_rest() {
        let mut graph = Graph::default();
        graph.add(Leg::new(1, 3, Kind::Walk, 10, 70.0, 4.0));
        graph.add(Leg::new(1, 3, Kind::Ride, 0, 0.0, 8.0));
        let mut req = request();
        req.stamina = Some(20.0);
        assert_eq!(graph.rank(&req, None, RankMode::Fastest).unwrap().0, [1]);
        req.stamina = Some(71.0);
        assert_eq!(graph.rank(&req, None, RankMode::Fastest).unwrap().0, [0]);
    }

    #[test]
    fn default_recall_skips_preemptive_rest_for_later_legs() {
        let mut req = request();
        req.recovery = Some(StaminaRecovery { passive: 5.0, maximum: 1400.0, walk_cost: 4.0 });
        let mut recall = Leg::new(1, 2, Kind::Recall, 0, 0.0, 3.0);
        let walk = Leg::new(2, 3, Kind::Walk, 12, 48.0, 7.0);
        let mut run = Leg::new(3, 4, Kind::Run, 84, 70.0, 9.0);
        run.rest_need = Some(90.0);
        let start = Weight { available: 1.0, ..Weight::default() };
        assert!(start.add(&walk, &req).add(&run, &req).seconds > 16.0);
        for command in ["default", "default-home"] {
            recall.command = command.into();
            let landed = start.add(&recall, &req);
            assert!(landed.after_recall);
            assert_eq!(landed.add(&walk, &req).add(&run, &req).seconds, 19.0);
        }
    }

    #[test]
    fn faster_route_does_not_take_a_loop_to_regenerate() {
        let mut graph = Graph::default();
        let mut run = Leg::new(1, 3, Kind::Run, 84, 70.0, 9.0);
        run.rest_need = Some(90.0);
        graph.add(run);
        graph.add(Leg::new(1, 2, Kind::Walk, 4, 4.0, 2.0));
        graph.add(Leg::new(2, 1, Kind::Walk, 4, 4.0, 2.0));
        let mut req = request();
        req.stamina = Some(1.0);
        req.recovery = Some(StaminaRecovery { passive: 18.0, maximum: 1400.0, walk_cost: 0.0 });
        assert_eq!(graph.rank(&req, None, RankMode::Fastest).unwrap().0, [0]);
    }

    #[test]
    fn follows_a_road_far_outside_the_box_around_its_ends() {
        // ends 2 apart; the road goes 150 rows south and back (New Rigel to Avarice swings 200 rows)
        let (width, height) = (3, 160);
        let mut road = vec![0u8; width * height];
        for y in 0..151 { road[y * width] = 1; road[y * width + 2] = 1; }
        road[150 * width + 1] = 1;
        let grid = Grid { width, height, costs: Vec::new(), blocked: vec![0; width * height], palette: None };
        let planner = Planner {
            map: MapSnapshot::default(),
            grids: HashMap::from([(1, (grid, Search::new(width * height)))]),
            roads: HashMap::from([(1, road)]),
            terrain_flags: HashMap::new(),
            ranges: Vec::new(),
        };
        let steps = planner.road_steps(Position { map: 1, x: 0, y: 0 }, Position { map: 1, x: 2, y: 0 });
        assert_eq!(steps, Some(300));
    }

    #[test]
    fn verifies_water_crossings_of_any_length() {
        let width = 22;
        let mut indices = vec![0; width];
        indices[1..14].fill(1);
        let grid = Grid {
            width, height: 1, costs: Vec::new(), blocked: vec![0; width],
            palette: Some(super::super::Palette {
                indices, samples: vec![0, 1], costs: vec![1.0, 1.0], blocked_cells: Vec::new(),
            }),
        };
        let mut planner = Planner {
            map: MapSnapshot::default(),
            grids: HashMap::from([(1, (grid, Search::new(width)))]),
            roads: HashMap::new(),
            terrain_flags: HashMap::from([(1, (vec![0, 0], vec![1, 0]))]),
            ranges: Vec::new(),
        };
        planner.map.wilds.insert(1, Position { map: 1, x: 0, y: 0 });
        planner.map.wilds.insert(3, Position { map: 1, x: 21, y: 0 });
        let mut leg = Leg::new(1, 3, Kind::Wild, 21, 0.0, 0.0);
        planner.verify(&mut leg, SHORT);
        assert!(leg.stamina.is_finite() && leg.vessel);

        let palette = planner.grids.get_mut(&1).unwrap().0.palette.as_mut().unwrap();
        palette.indices[1..18].fill(1);
        planner.verify(&mut leg, SHORT);
        assert!(leg.stamina.is_finite() && leg.vessel, "17 water tiles: no length limit");
    }

    #[test]
    fn verifies_the_way_back_to_shore_from_the_water() {
        // afloat at x 0, the shore at x 6 (water between): a crossing that starts in the water
        let width = 8;
        let mut indices = vec![1; width];
        indices[6..].fill(0);
        let grid = Grid {
            width, height: 1, costs: Vec::new(), blocked: vec![0; width],
            palette: Some(super::super::Palette {
                indices, samples: vec![6, 0], costs: vec![1.0, 1.0], blocked_cells: Vec::new(),
            }),
        };
        let mut planner = Planner {
            map: MapSnapshot::default(),
            grids: HashMap::from([(1, (grid, Search::new(width)))]),
            roads: HashMap::new(),
            terrain_flags: HashMap::from([(1, (vec![0, 0], vec![1, 0]))]),
            ranges: Vec::new(),
        };
        planner.map.wilds.insert(1, Position { map: 1, x: 0, y: 0 });
        planner.map.wilds.insert(2, Position { map: 1, x: 7, y: 0 });
        let mut leg = Leg::new(1, 2, Kind::Wild, 7, 0.0, 0.0);
        planner.verify(&mut leg, SHORT);
        assert!(leg.stamina.is_finite() && leg.vessel && leg.steps == 7);
        // and still not out to sea: a crossing that ends in the water
        let mut leg = Leg::new(2, 1, Kind::Wild, 7, 0.0, 0.0);
        planner.verify(&mut leg, SHORT);
        assert!(!leg.stamina.is_finite());
    }

    #[test]
    fn keeps_a_verified_route_after_checking_many_unusable_shortcuts() {
        let mut costs = vec![1.0; 101];
        costs[50] = 0.0;
        let grid = Grid {
            width: 101, height: 1, costs, blocked: vec![0; 101], palette: None,
        };
        let mut planner = Planner {
            map: MapSnapshot::default(),
            grids: HashMap::from([(1, (grid, Search::new(101)))]),
            roads: HashMap::new(),
            terrain_flags: HashMap::new(),
            ranges: Vec::new(),
        };
        planner.map.wilds.insert(3, Position { map: 1, x: 100, y: 0 });
        planner.map.services.push(Leg::new(1, 3, Kind::Ride, 0, 0.0, 90.0));
        for x in 1..=40 {
            let room = 2000 + x as Room;
            planner.map.wilds.insert(room, Position { map: 1, x, y: 0 });
            planner.map.services.push(Leg::new(1, room, Kind::Ride, 0, 0.0, 1.0));
        }
        let (legs, weight) = planner.plan(&request()).unwrap();
        assert_eq!((legs.len(), legs[0].kind, legs[0].to, weight.seconds), (1, Kind::Ride, 3, 90.0));
        assert!(legs.iter().all(|leg| !leg.verify));
    }

    #[test]
    fn checks_a_faster_long_final_walk_when_a_short_leg_already_reaches_the_goal() {
        let grid = Grid {
            width: 301, height: 1, costs: vec![1.0; 301],
            blocked: vec![0; 301], palette: None,
        };
        let mut planner = Planner {
            map: MapSnapshot::default(),
            grids: HashMap::from([(1, (grid, Search::new(301)))]),
            roads: HashMap::new(),
            terrain_flags: HashMap::new(),
            ranges: Vec::new(),
        };
        for (room, x) in [(3, 300), (4, 130), (5, 280)] {
            planner.map.wilds.insert(room, Position { map: 1, x, y: 0 });
        }
        planner.map.services.push(Leg::new(1, 4, Kind::Ride, 0, 0.0, 12.0));
        planner.map.services.push(Leg::new(1, 5, Kind::Ride, 0, 0.0, 75.0));
        let mut req = request();
        let (legs, weight) = planner.plan(&req).unwrap();
        assert_eq!((legs[0].to, legs[1].steps, weight.seconds), (4, 170, 80.0));

        req.excluded.wild.insert((4, 3));
        let (legs, weight) = planner.plan(&req).unwrap();
        assert_eq!((legs[0].to, legs[1].steps, weight.seconds), (5, 20, 83.0));
    }

    #[test]
    fn compares_a_long_approach_to_an_area_entrance_with_recall() {
        let mut req = request();
        req.here = 100;
        let grid = Grid {
            width: 160, height: 1, costs: vec![1.0; 160],
            blocked: vec![0; 160], palette: None,
        };
        let mut planner = Planner {
            map: MapSnapshot::default(),
            grids: HashMap::from([(1, (grid, Search::new(160)))]),
            roads: HashMap::new(),
            terrain_flags: HashMap::new(),
            ranges: Vec::new(),
        };
        planner.map.wilds.insert(100, Position { map: 1, x: 0, y: 0 });
        planner.map.wilds.insert(250, Position { map: 1, x: 150, y: 0 });
        for id in [3, 4] {
            planner.map.rooms.insert(id, RoomInfo { area: 1, locked: false, wild: false });
        }
        planner.map.reverse.insert(3, vec![(4, "65".into())]);
        planner.map.gates.push((250, 4, "73".into(), String::new()));
        let mut recall = Leg::new(100, 20, Kind::Recall, 0, 0.0, 3.0);
        recall.command = "default-home".into();
        planner.map.services.push(Leg::new(20, 250, Kind::Ride, 0, 0.0, 80.0));
        for options in [vec![], vec![recall.clone()]] {
            req.dynamic = options;
            let (legs, weight) = planner.plan(&req).unwrap();
            assert_eq!(legs.iter().map(|leg| leg.kind).collect::<Vec<_>>(),
                [Kind::Wild, Kind::Step, Kind::Walk]);
            assert_eq!(legs[0].steps, 150);
            assert!((weight.seconds - 60.8).abs() < 1e-9);
        }

        planner.map.services[0].seconds = 30.0;
        assert_eq!(planner.plan(&req).unwrap().0[0].kind, Kind::Recall);

        planner.map.services[0].seconds = 80.0;
        planner.grids.get_mut(&1).unwrap().0.costs[75] = 0.0;
        assert_eq!(planner.plan(&req).unwrap().0[0].kind, Kind::Recall);
        req.dynamic.clear();
        assert!(planner.plan(&req).is_none());
    }
}
