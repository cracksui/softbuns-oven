// Snapshot planner. The snapshot contains map and travel facts, not route candidates.
use super::{Grid, Search};
use std::{
    cmp::Ordering,
    collections::{BinaryHeap, HashMap, HashSet, VecDeque},
    error::Error,
    fs,
    io::{self, BufRead, Write},
    path::Path,
};

type ErrorBox = Box<dyn Error>;
type Room = i64;
const WALK_SECONDS: f64 = 0.4;
const REST_RATE: f64 = 5.0;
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
    Walk, Wild, Step, Run, Ride, Portal, Recall, Clan, Gate,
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
}

impl Leg {
    fn new(from: Room, to: Room, kind: Kind, steps: usize, stamina: f64, seconds: f64) -> Self {
        Self { from, to, kind, steps, stamina, seconds, fare: 0.0, fare_delay: 0.0, verify: false }
    }
}

#[derive(Default)]
struct MapSnapshot {
    rooms: HashMap<Room, RoomInfo>,
    exits: HashMap<Room, Vec<Room>>,
    reverse: HashMap<Room, Vec<Room>>,
    wilds: HashMap<Room, Position>,
    gates: Vec<(Room, Room, bool)>,
    services: Vec<Leg>,
    runs: Vec<(Room, String)>,
    arrivals: HashMap<String, Room>,
    local_arrivals: HashMap<(Room, String), Room>,
    run_statistics: HashMap<(Room, String), (usize, bool)>,
}

struct Request {
    here: Room,
    targets: HashSet<Room>,
    stamina: Option<f64>,
    budget: Option<f64>,
    typical: f64,
    run_stamina: f64,
    dynamic: Vec<Leg>,
}

struct Planner {
    map: MapSnapshot,
    grids: HashMap<usize, (Grid, Search)>,
    roads: HashMap<usize, Vec<u8>>,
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
    Ok(leg)
}

impl Planner {
    fn load(path: &Path) -> Result<Self, ErrorBox> {
        let mut map = MapSnapshot::default();
        let mut grids = HashMap::new();
        let mut roads = HashMap::new();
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
                "exit" => {
                    let from = number(&mut f)?;
                    let to = number(&mut f)?;
                    map.exits.entry(from).or_default().push(to);
                    map.reverse.entry(to).or_default().push(from);
                }
                "position" => {
                    let id = number(&mut f)?;
                    let map_id = number(&mut f)?;
                    let x = number(&mut f)?;
                    let y = number(&mut f)?;
                    map.wilds.insert(id, Position { map: map_id, x, y });
                }
                "entrance" => map.gates.push((number(&mut f)?, number(&mut f)?, number::<u8>(&mut f)? != 0)),
                "ride" => map.services.push(leg_fields(&mut f, Kind::Ride)?),
                "portal" => map.services.push(leg_fields(&mut f, Kind::Portal)?),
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
                    map.run_statistics.insert((from, name), (steps, measured));
                }
                "grid" => {
                    let map_id = number(&mut f)?;
                    let file = f.next().ok_or("missing terrain snapshot")?;
                    let grid = Grid::read(&fs::read(file)?)?;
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
        Ok(Self { map, grids, roads })
    }

    fn map_steps(&self, start: Room, reverse: bool, area: Option<i64>) -> HashMap<Room, usize> {
        let map = &self.map;
        let exits = if reverse { &map.reverse } else { &map.exits };
        let mut dist = HashMap::from([(start, 0)]);
        let mut pending = VecDeque::from([start]);
        while let Some(room) = pending.pop_front() {
            if room != start && map.wilds.contains_key(&room) {
                continue;
            }
            let steps = dist[&room] + 1;
            for &to in exits.get(&room).into_iter().flatten() {
                if dist.contains_key(&to) {
                    continue;
                }
                let dest = map.rooms.get(&to);
                if dest.is_some_and(|r| r.locked)
                    || area.is_some_and(|a| !dest.is_some_and(|r| r.area == a || r.wild) && !map.wilds.contains_key(&to))
                {
                    continue;
                }
                dist.insert(to, steps);
                pending.push_back(to);
            }
        }
        dist
    }

    fn graph(&self, request: &Request) -> Graph {
        let map = &self.map;
        let mut graph = Graph::default();
        let mut hubs = HashSet::new();
        for &(wild, room, outward) in &map.gates {
            graph.add(Leg::new(wild, room, Kind::Step, 1, request.typical, WALK_SECONDS));
            if outward {
                graph.add(Leg::new(room, wild, Kind::Step, 1, request.typical, WALK_SECONDS));
            }
        }
        for leg in map.services.iter().chain(&request.dynamic) {
            if leg.kind == Kind::Ride {
                hubs.extend([leg.from, leg.to]);
            }
            graph.add(leg.clone());
        }
        for (from, name) in &map.runs {
            let key = (*from, name.clone());
            if let Some(&to) = map.local_arrivals.get(&key).or_else(|| map.arrivals.get(name)) {
                if *from == to { continue; }
                let (steps, measured) = map.run_statistics.get(&key).copied().unwrap_or((15, false));
                let mut leg = Leg::new(*from, to, Kind::Run, steps, steps as f64 * request.run_stamina, run_time(steps, measured));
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
        for id in hubs {
            if let Some(info) = map.rooms.get(&id).filter(|r| !r.wild) {
                if id != request.here { trees.push((id, false, Some(info.area))); }
                if !request.targets.contains(&id) { trees.push((id, true, Some(info.area))); }
            }
        }
        for (root, reverse, area) in trees {
            let distances = self.map_steps(root, reverse, area);
            for &other in &local {
                if let Some(&steps) = distances.get(&other).filter(|&&n| n > 0) {
                    let (from, to) = if reverse { (other, root) } else { (root, other) };
                    graph.add(Leg::new(from, to, Kind::Walk, steps, steps as f64 * request.typical, steps as f64 * WALK_SECONDS));
                }
            }
        }
        for &from in &wild {
            for &to in &wild {
                if from == to { continue; }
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
            let (_, path) = search.run(grid, from, to, 1.0, (limit + 1).pow(2), true, Some(limit));
            if let Some((_, cells)) = path.filter(|(_, c)| c.len() > 1 && c.len() - 1 <= limit) {
                leg.steps = cells.len() - 1;
                leg.seconds = leg.steps as f64 * WALK_SECONDS;
                leg.stamina = cells[1..].iter().map(|&cell| grid.cost(cell)).sum();
            }
        }
    }

    fn road_steps(&self, origin: Position, goal: Position) -> Option<usize> {
        let roads = self.roads.get(&origin.map)?;
        let (grid, _) = self.grids.get(&origin.map)?;
        let x_min = origin.x.min(goal.x).saturating_sub(64);
        let y_min = origin.y.min(goal.y).saturating_sub(64);
        let x_max = (origin.x.max(goal.x) + 64).min(grid.width - 1);
        let y_max = (origin.y.max(goal.y) + 64).min(grid.height - 1);
        let mut pending = VecDeque::from([(origin.x, origin.y, 0)]);
        let mut seen = HashSet::from([(origin.x, origin.y)]);
        while let Some((x, y, steps)) = pending.pop_front() {
            if (x, y) == (goal.x, goal.y) { return Some(steps); }
            for (dx, dy) in super::DIRECTIONS {
                let (nx, ny) = (x.wrapping_add_signed(dx), y.wrapping_add_signed(dy));
                if (x_min..=x_max).contains(&nx) && (y_min..=y_max).contains(&ny)
                    && roads[ny * grid.width + nx] != 0 && seen.insert((nx, ny))
                {
                    pending.push_back((nx, ny, steps + 1));
                }
            }
        }
        None
    }

    fn plan(&mut self, request: &Request) -> Option<(Vec<Leg>, Weight)> {
        let mut graph = self.graph(request);
        let mut bridged = false;
        for _ in 0..32 {
            let forward = graph.reachable([request.here], false);
            if !request.targets.iter().any(|id| forward.contains(id)) && !bridged {
                bridged = true;
                let backward = graph.reachable(request.targets.iter().copied(), true);
                let mut pairs = Vec::new();
                for &from in graph.wild.iter().filter(|id| forward.contains(id)) {
                    for &to in graph.wild.iter().filter(|id| backward.contains(id)) {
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
            let (path, weight) = graph.rank(request, request.budget)
                .or_else(|| request.budget.and_then(|_| graph.rank(request, None)))?;
            let mut changed = false;
            for &id in &path {
                if graph.legs[id].verify {
                    let leg = &mut graph.legs[id];
                    if leg.kind == Kind::Run {
                        let a = self.map.wilds[&leg.from];
                        let b = self.map.wilds[&leg.to];
                        if a.map == b.map && leg.steps > 0 {
                            let winding = (leg.steps as f64 * 1.15).ceil() as usize;
                            leg.steps = leg.steps.max(self.road_steps(a, b).unwrap_or(winding));
                            leg.seconds = run_time(leg.steps, false);
                            leg.stamina = leg.steps as f64 * request.run_stamina;
                        }
                        leg.verify = false;
                    } else {
                        self.verify(leg, SHORT);
                    }
                    changed = true;
                }
            }
            if !changed {
                return Some((path.into_iter().map(|id| graph.legs[id].clone()).collect(), weight));
            }
        }
        None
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

#[derive(Clone, Copy, Debug, Default)]
struct Weight {
    stamina: f64,
    seconds: f64,
    fare: f64,
    fare_delay: f64,
}

impl Weight {
    fn compare(self, other: Self) -> Ordering {
        (self.seconds + self.fare_delay).total_cmp(&(other.seconds + other.fare_delay))
            .then(self.stamina.total_cmp(&other.stamina))
            .then(self.fare.total_cmp(&other.fare))
    }

    fn dominates(self, other: Self, budget: Option<f64>, stamina: Option<f64>) -> bool {
        self.compare(other) != Ordering::Greater
            && (budget.is_none() || self.fare <= other.fare)
            && (stamina.is_none() || self.stamina <= other.stamina)
    }

    fn add(self, leg: &Leg, available: Option<f64>) -> Self {
        let stamina = self.stamina + leg.stamina;
        let rest = available.map_or(0.0, |s| ((stamina - s).max(0.0) - (self.stamina - s).max(0.0)) / REST_RATE);
        Self { stamina, seconds: self.seconds + leg.seconds + rest, fare: self.fare + leg.fare, fare_delay: self.fare_delay + leg.fare_delay }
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

    fn rank(&self, request: &Request, budget: Option<f64>) -> Option<(Vec<usize>, Weight)> {
        struct Label {
            room: Room,
            weight: Weight,
            previous: Option<(usize, usize)>,
            removed: bool,
        }
        let zero = Weight::default();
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
                if !leg.stamina.is_finite() { continue; }
                let weight = entry.weight.add(leg, request.stamina);
                if budget.is_some_and(|gold| weight.fare > gold) { continue; }
                let seen = known.entry(leg.to).or_default();
                if seen.iter().any(|&i| labels[i].weight.dominates(weight, budget, request.stamina)) { continue; }
                seen.retain(|&i| {
                    let remove = weight.dominates(labels[i].weight, budget, request.stamina);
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

pub(super) fn run(file: &Path) -> Result<(), ErrorBox> {
    let mut planner = Planner::load(file)?;
    let mut output = io::BufWriter::new(io::stdout().lock());
    writeln!(output, "snapshot-ready")?;
    output.flush()?;
    for line in io::stdin().lock().lines() {
        let line = line?;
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
        for piece in pieces {
            let mut f = piece.split_whitespace();
            let kind = match f.next() {
                Some("recall") => Kind::Recall,
                Some("clan") => Kind::Clan,
                Some("gate") => Kind::Gate,
                _ => return Err("unknown live travel option".into()),
            };
            dynamic.push(leg_fields(&mut f, kind)?);
        }
        let request = Request { here, targets, stamina: (stamina >= 0.0).then_some(stamina),
            budget: (budget >= 0.0).then_some(budget), typical, run_stamina, dynamic };
        if let Some((legs, cost)) = planner.plan(&request) {
            write!(output, "route {:.8} {:.8} {:.8}", cost.seconds, cost.stamina, cost.fare)?;
            for leg in legs { write!(output, "|{:?} {} {} {}", leg.kind, leg.from, leg.to, leg.steps)?; }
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
            here: 1, targets: HashSet::from([3]), stamina: None, budget: None,
            typical: 1.0, run_stamina: 1.0, dynamic: Vec::new(),
        }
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
        assert_eq!(graph.rank(&req, Some(24.0)).unwrap().0, [0, 1]);
        assert_eq!(graph.rank(&req, Some(25.0)).unwrap().0, [2]);
    }

    #[test]
    fn rank_accounts_for_stamina_rest() {
        let mut graph = Graph::default();
        graph.add(Leg::new(1, 3, Kind::Walk, 10, 70.0, 4.0));
        graph.add(Leg::new(1, 3, Kind::Ride, 0, 0.0, 8.0));
        let mut req = request();
        req.stamina = Some(20.0);
        assert_eq!(graph.rank(&req, None).unwrap().0, [1]);
        req.stamina = Some(71.0);
        assert_eq!(graph.rank(&req, None).unwrap().0, [0]);
    }

    #[test]
    fn builds_and_verifies_a_long_connector_from_snapshot_facts() {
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
        };
        planner.map.wilds.insert(100, Position { map: 1, x: 0, y: 0 });
        planner.map.wilds.insert(250, Position { map: 1, x: 150, y: 0 });
        planner.map.gates.push((250, 3, false));
        let (legs, _) = planner.plan(&req).unwrap();
        assert_eq!(legs[0].kind, Kind::Wild);
        assert_eq!(legs[0].steps, 150);
        assert_eq!(legs[1].kind, Kind::Step);

        planner.grids.get_mut(&1).unwrap().0.costs[75] = 0.0;
        assert!(planner.plan(&req).is_none());
    }
}
