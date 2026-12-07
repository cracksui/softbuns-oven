// Prototype worker. Grid file: width and height (u32 LE), then one f64 LE
// entry cost per cell (0 = impassable), then one blocked-direction byte per cell.
// Stdin: start end minimum_cost expansion_limit quick(0|1).
// Stdout: expanded cost [cells...], or "expanded none".
use std::{
    env, fs,
    io::{self, BufRead, Write},
};

mod planner;

const DIRECTIONS: [(isize, isize); 8] = [
    (0, -1), (0, 1), (1, 0), (-1, 0), (1, -1), (-1, -1), (1, 1), (-1, 1),
];

struct Grid {
    width: usize,
    height: usize,
    costs: Vec<f64>,
    blocked: Vec<u8>,
    palette: Option<Palette>,
}

struct Palette {
    indices: Vec<usize>,
    samples: Vec<usize>,
    costs: Vec<f64>,
    blocked_cells: Vec<usize>,
}

impl Grid {
    fn read(bytes: &[u8]) -> io::Result<Self> {
        let invalid = || io::Error::new(io::ErrorKind::InvalidData, "invalid grid snapshot");
        let header = bytes.get(..8).ok_or_else(invalid)?;
        let width = u32::from_le_bytes(header[..4].try_into().unwrap()) as usize;
        let height = u32::from_le_bytes(header[4..].try_into().unwrap()) as usize;
        let count = width.checked_mul(height).filter(|&n| n > 0).ok_or_else(invalid)?;
        if count.checked_mul(9).and_then(|n| n.checked_add(8)) != Some(bytes.len()) {
            return Err(invalid());
        }
        let costs = bytes[8..8 + count * 8]
            .chunks_exact(8)
            .map(|b| f64::from_le_bytes(b.try_into().unwrap()))
            .collect::<Vec<_>>();
        if costs.iter().any(|&cost| !cost.is_finite() || cost < 0.0) {
            return Err(invalid());
        }
        let blocked = bytes[8 + count * 8..].to_vec();
        Ok(Self { width, height, costs, blocked, palette: None })
    }
    fn bitmap(bytes: &[u8]) -> Result<Self, Box<dyn std::error::Error>> {
        if bytes.len() < 54 || &bytes[..2] != b"BM" || bytes[28..30] != [24, 0]
            || bytes[30..34] != [0; 4]
        {
            return Err("unsupported terrain bitmap".into());
        }
        let word = |i| u32::from_le_bytes(bytes[i..i + 4].try_into().unwrap()) as usize;
        let (offset, width, height) = (word(10), word(18), word(22));
        if width == 0 || height == 0 || offset < 54 || height > i32::MAX as usize {
            return Err("invalid terrain dimensions".into());
        }
        let stride = width.checked_mul(3).ok_or("terrain row overflow")?.div_ceil(4) * 4;
        let size = stride.checked_mul(height).and_then(|n| n.checked_add(offset));
        if size.is_none_or(|n| n > bytes.len()) {
            return Err("truncated terrain bitmap".into());
        }
        let mut by_color = std::collections::HashMap::new();
        let mut indices = Vec::with_capacity(width * height);
        let mut samples = Vec::new();
        for y in 0..height {
            let row = offset + stride * (height - y - 1);
            for x in 0..width {
                let pixel = row + x * 3;
                let rgb = [bytes[pixel], bytes[pixel + 1], bytes[pixel + 2]];
                let index = *by_color.entry(rgb).or_insert_with(|| {
                    samples.push(y * width + x);
                    samples.len() - 1
                });
                indices.push(index);
            }
        }
        let count = width * height;
        let palette = Palette { indices, samples, costs: Vec::new(), blocked_cells: Vec::new() };
        Ok(Self { width, height, costs: Vec::new(), blocked: vec![0; count], palette: Some(palette) })
    }

    fn configure(&mut self, settings: &str) -> Result<(), Box<dyn std::error::Error>> {
        let (costs, blocked) = settings.split_once('|').ok_or("missing terrain configuration")?;
        let palette = self.palette.as_mut().ok_or("missing terrain map")?;
        let costs = costs.split_whitespace().map(str::parse::<f64>).collect::<Result<Vec<_>, _>>()?;
        if costs.len() != palette.samples.len() || costs.iter().any(|c| !c.is_finite() || *c < 0.0) {
            return Err("invalid palette costs".into());
        }
        palette.costs = costs;
        for cell in palette.blocked_cells.drain(..) {
            self.blocked[cell] = 0;
        }
        for key in blocked.split_whitespace() {
            let key: usize = key.parse()?;
            let cell = key / 8;
            let bits = self.blocked.get_mut(cell).ok_or("blocked exit outside map")?;
            if *bits == 0 {
                palette.blocked_cells.push(cell);
            }
            *bits |= 1 << (key % 8);
        }
        Ok(())
    }

    fn cost(&self, cell: usize) -> f64 {
        match &self.palette {
            Some(p) => p.costs.get(p.indices[cell]).copied().unwrap_or(0.0),
            None => self.costs[cell],
        }
    }

}

struct Search {
    g: Vec<f64>,
    f: Vec<f64>,
    parent: Vec<usize>,
    closed: Vec<bool>,
    touched: Vec<usize>,
    heap: Vec<usize>,
}

impl Search {
    fn new(count: usize) -> Self {
        Self {
            g: vec![f64::INFINITY; count],
            f: vec![0.0; count],
            parent: vec![usize::MAX; count],
            closed: vec![false; count],
            touched: Vec::new(),
            heap: Vec::new(),
        }
    }

    fn push(&mut self, cell: usize) {
        let mut i = self.heap.len();
        self.heap.push(cell);
        while i > 0 {
            let parent = (i - 1) / 2;
            if self.f[self.heap[parent]] <= self.f[self.heap[i]] {
                break;
            }
            self.heap.swap(parent, i);
            i = parent;
        }
    }

    fn pop(&mut self) -> Option<usize> {
        let cell = *self.heap.first()?;
        self.heap.swap_remove(0);
        let mut i = 0;
        loop {
            let left = i * 2 + 1;
            let mut child = i;
            for j in left..=left + 1 {
                if j < self.heap.len() && self.f[self.heap[j]] < self.f[self.heap[child]] {
                    child = j;
                }
            }
            if child == i {
                return Some(cell);
            }
            self.heap.swap(i, child);
            i = child;
        }
    }

    fn run(
        &mut self, grid: &Grid, start: usize, goal: usize, minimum: f64, limit: usize, quick: bool, step_limit: Option<usize>, land_only: Option<(&[usize], &[u8])>,
    ) -> (usize, Option<(f64, Vec<usize>)>) {
        for cell in self.touched.drain(..) {
            self.g[cell] = f64::INFINITY;
            self.closed[cell] = false;
        }
        self.heap.clear();
        self.g[start] = 0.0;
        self.parent[start] = usize::MAX;
        self.touched.push(start);
        let (tx, ty) = (goal % grid.width, goal / grid.width);
        let (sx, sy) = (start % grid.width, start / grid.width);
        let heuristic = |x: usize, y: usize| x.abs_diff(tx).max(y.abs_diff(ty)) as f64 * minimum;
        self.f[start] = heuristic(start % grid.width, start / grid.width);
        self.push(start);
        let mut expanded = 0;
        while let Some(cell) = self.pop() {
            if cell == goal {
                let mut path = vec![cell];
                let mut previous = self.parent[cell];
                while previous != usize::MAX {
                    path.push(previous);
                    previous = self.parent[previous];
                }
                path.reverse();
                return (expanded, Some((self.g[cell], path)));
            }
            if self.closed[cell] {
                continue;
            }
            self.closed[cell] = true;
            expanded += 1;
            if expanded > limit {
                break;
            }
            let (x, y) = (cell % grid.width, cell / grid.width);
            for (direction, (dx, dy)) in DIRECTIONS.iter().enumerate() {
                if grid.blocked[cell] & (1 << direction) != 0 {
                    continue;
                }
                let (nx, ny) = (x.wrapping_add_signed(*dx), y.wrapping_add_signed(*dy));
                if nx >= grid.width || ny >= grid.height {
                    continue;
                }
                let next = ny * grid.width + nx;
                if step_limit.is_some_and(|max| {
                    nx.abs_diff(sx).max(ny.abs_diff(sy)) + nx.abs_diff(tx).max(ny.abs_diff(ty)) > max
                }) {
                    continue;
                }
                let cost = grid.cost(next);
                if cost == 0.0 || self.closed[next]
                    || land_only.is_some_and(|(indices, land)| land[indices[next]] == 0) {
                    continue;
                }
                let distance = self.g[cell] + if quick { 1.0 + cost * 0.000001 } else { cost };
                if distance < self.g[next] {
                    if self.g[next].is_infinite() {
                        self.touched.push(next);
                    }
                    self.g[next] = distance;
                    self.f[next] = distance + heuristic(nx, ny);
                    self.parent[next] = cell;
                    // Match Oven's duplicate entries and tie order for a comparable expansion count.
                    self.push(next);
                }
            }
        }
        (expanded, None)
    }
}

fn query(grid: &Grid, search: &mut Search, line: &str, output: &mut impl Write)
    -> Result<(), Box<dyn std::error::Error>>
{
    let mut fields = line.split_whitespace();
    let start: usize = fields.next().ok_or("missing start")?.parse()?;
    let goal: usize = fields.next().ok_or("missing goal")?.parse()?;
    let minimum: f64 = fields.next().ok_or("missing minimum")?.parse()?;
    let limit = fields.next().ok_or("missing expansion limit")?.parse()?;
    let quick = fields.next().ok_or("missing cost mode")?;
    let step_limit = fields.next().map(str::parse).transpose()?;
    let cells = grid.width * grid.height;
    if start >= cells || goal >= cells || !minimum.is_finite() || minimum < 0.0
        || !matches!(quick, "0" | "1") || fields.next().is_some()
    {
        return Err("invalid search parameters".into());
    }
    let (expanded, route) = search.run(grid, start, goal, minimum, limit, quick == "1", step_limit, None);
    if let Some((cost, cells)) = route {
        write!(output, "{expanded} {cost}")?;
        for cell in cells {
            write!(output, " {cell}")?;
        }
        writeln!(output)?;
    } else {
        writeln!(output, "{expanded} none")?;
    }
    output.flush()?;
    Ok(())
}

fn live_worker() -> Result<(), Box<dyn std::error::Error>> {
    let mut maps = std::collections::HashMap::new();
    let mut output = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let line = line?;
        let (path, command) = line.split_once('|').ok_or("missing map path")?;
        let (grid, search) = match maps.entry(path.to_owned()) {
            std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
            std::collections::hash_map::Entry::Vacant(entry) => {
                let grid = Grid::bitmap(&fs::read(path)?)?;
                let search = Search::new(grid.width * grid.height);
                entry.insert((grid, search))
            }
        };
        if command == "palette" {
            write!(output, "palette {} {}", grid.width, grid.height)?;
            for cell in &grid.palette.as_ref().unwrap().samples {
                write!(output, " {cell}")?;
            }
            writeln!(output)?;
            output.flush()?;
        } else {
            let (request, settings) = command.split_once('|').ok_or("missing search settings")?;
            grid.configure(settings)?;
            query(grid, search, request, &mut output)?;
        }
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let file = env::args_os().nth(1).ok_or("usage: astar GRID, --worker, or --snapshot-plan FILE")?;
    if file == "--version" {
        println!("Oven route worker {} {}", option_env!("OVEN_RELEASE_VERSION").unwrap_or("development"),
            option_env!("OVEN_RELEASE_COMMIT").unwrap_or("unknown"));
        return Ok(());
    }
    if file == "--snapshot-plan" || file == "--snapshot-live" {
        let path = env::args_os().nth(2).ok_or("missing map and travel snapshot")?;
        return planner::run(std::path::Path::new(&path), file == "--snapshot-live");
    }
    if file == "--worker" {
        return live_worker();
    }
    let grid = Grid::read(&fs::read(file)?)?;
    let mut search = Search::new(grid.costs.len());
    let mut output = io::BufWriter::new(io::stdout().lock());
    writeln!(output, "ready")?;
    output.flush()?;
    for line in io::stdin().lock().lines() {
        query(&grid, &mut search, &line?, &mut output)?;
    }
    Ok(())
}
