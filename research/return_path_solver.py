"""Return current of a trace in real planes, against simple geometric rules.

    OPENBLAS_NUM_THREADS=4 python -m research.return_path_solver [--output FILE]

Quasi-static model of partial inductances: planes are square cells with sheet resistance and
inductance, coupled with each other and with the trace. Planes may be joined by vias and by
their capacitance. No waves, no losses in the dielectric, nothing outside of the board.
Needs the extra `science`.
"""

import argparse
import json
import math
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from morphe.kicad.snapshot import nodes, parse_sexpr

MU = 4e-7 * math.pi
EPSILON = 8.854e-12
COPPER_OHM_M = 1.72e-8
COPPER_M = 35e-6
GMD = 0.2235  # geometric mean distance of a thin strip from itself, per width
FREQUENCIES = (1e3, 1e5, 1e6, 1e8)
NODE = Path(__file__).parents[1] / "examples/reference-node/node.kicad_pcb"

Point = tuple[float, float]


@dataclass
class Case:
    """Lengths in millimetres. The trace lies above plane 0; z of plane k is -k * gap."""

    planes: list[np.ndarray]  # masks [x, y] of copper that belongs to the return net
    trace: list[Point]
    cell: float = 1.0
    height: float = 1.5
    width: float = 0.25
    source: Point | None = None  # where the return current leaves the plane; default: trace ends
    sink: Point | None = None
    # The second part of the trace is below the last plane, after a via at this point.
    transition: Point | None = None
    gap: float = 1.0
    stitches: list[Point] = field(default_factory=list)
    permittivity: float = 4.3


def filaments(length, offset, distance):
    """Mutual inductance of two parallel filaments of one length (Grover), in SI units."""

    def part(u):
        return u * np.arcsinh(u / distance) - np.hypot(u, distance)

    return MU / (4 * math.pi) * (part(offset + length) + part(offset - length) - 2 * part(offset))


def branches(case: Case):
    """Cells, and branches as (direction, plane, i, j) between neighbouring cells."""
    index = {
        (k, i, j): n
        for n, (k, i, j) in enumerate(
            (k, int(i), int(j)) for k, mask in enumerate(case.planes) for i, j in np.argwhere(mask)
        )
    }
    along = [
        [
            (a, index[a[0], a[1] + di, a[2] + dj])
            for a in index
            if (a[0], a[1] + di, a[2] + dj) in index
        ]
        for di, dj in ((1, 0), (0, 1))
    ]
    return index, along


def steps(points: list[Point], z: float, size: float):
    """Middle, direction times length, and height of short pieces of a line. In metres."""
    middles, vectors = [], []
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        length = math.hypot(x1 - x0, y1 - y0)
        count = max(1, math.ceil(length / size))
        for k in range(count):
            t = (k + 0.5) / count
            middles.append((x0 + t * (x1 - x0), y0 + t * (y1 - y0), z))
            vectors.append(((x1 - x0) / count, (y1 - y0) / count))
    return np.array(middles) * 1e-3, np.array(vectors) * 1e-3


def split(points: list[Point], at: Point) -> tuple[list[Point], list[Point]]:
    k = points.index(at)
    return points[: k + 1], points[k:]


def solve(case: Case, frequencies=FREQUENCIES) -> list[dict]:
    a = case.cell * 1e-3
    index, along = branches(case)
    count = [len(b) for b in along]
    total = sum(count)
    depth = -np.arange(len(case.planes)) * case.gap * 1e-3
    inductance = np.zeros((total, total))
    incidence = np.zeros((len(index), total))
    centres = []
    start = 0
    for axis, found in enumerate(along):
        cells = np.array([c for c, _ in found])
        z = depth[cells[:, 0]]
        x, y = cells[:, 1] * a, cells[:, 2] * a
        u, v = (x, y) if axis == 0 else (y, x)
        distance = np.sqrt((v[:, None] - v) ** 2 + (z[:, None] - z) ** 2)
        distance = np.maximum(distance, GMD * a)
        block = slice(start, start + len(found))
        inductance[block, block] = filaments(a, u[:, None] - u, distance)
        for n, (cell, other) in enumerate(found):
            incidence[index[cell], start + n] = 1
            incidence[other, start + n] = -1
        shift = np.array([(a / 2, 0), (0, a / 2)][axis])
        centres.append(np.column_stack([x + shift[0], y + shift[1], z]))
        start += len(found)

    # The trace, above the first plane and after a transition below the last one.
    top = case.height
    if case.transition is None:
        pieces = [steps(case.trace, top, case.cell / 4)]
        ends = [(0, case.source or case.trace[0]), (0, case.sink or case.trace[-1])]
    else:
        first, second = split(case.trace, case.transition)
        low = -(len(case.planes) - 1) * case.gap - case.height
        pieces = [steps(first, top, case.cell / 4), steps(second, low, case.cell / 4)]
        ends = [(0, case.source or first[0]), (len(case.planes) - 1, case.sink or second[-1])]
    middle = np.concatenate([p[0] for p in pieces])
    vector = np.concatenate([p[1] for p in pieces])

    # Coupling of trace and cells: the cell is sampled, because it is about as wide as high.
    offsets = (np.arange(4) + 0.5) / 4 * a - a / 2
    coupling = []
    for axis, centre in enumerate(centres):
        mutual = np.zeros(len(centre))
        for du in offsets:
            for dv in offsets:
                moved = centre + np.array([du, dv, 0])
                r = np.sqrt(((moved[:, None, :] - middle) ** 2).sum(axis=2))
                mutual += (vector[:, axis] / r).sum(axis=1) * a
        coupling.append(MU / (4 * math.pi) * mutual / len(offsets) ** 2)
    coupling = np.concatenate(coupling)

    length = np.hypot(*vector.T)
    apart = np.sqrt(((middle[:, None, :] - middle) ** 2).sum(axis=2))
    own = GMD * (case.width * 1e-3 + COPPER_M)
    with np.errstate(divide="ignore"):
        matrix = MU / (4 * math.pi) * (vector @ vector.T) / apart
    np.fill_diagonal(matrix, [filaments(one, 0.0, own) for one in length])
    # Neighbours in one line are too close for the point formula.
    for n in range(len(length) - 1):
        if np.allclose(vector[n], vector[n + 1]):
            matrix[n, n + 1] = matrix[n + 1, n] = filaments(length[n], length[n], own)
    trace_self = matrix.sum()

    # Vias carry current from plane to plane. All vertical currents couple with each other.
    def cell_of(plane: int, p: Point) -> int:
        i, j = round(p[0] / case.cell), round(p[1] / case.cell)
        near = [(abs(k[1] - i) + abs(k[2] - j), n) for k, n in index.items() if k[0] == plane]
        return min(near)[1]

    vias = [
        (p, cell_of(k, p), cell_of(k + 1, p))
        for p in case.stitches
        for k in range(len(case.planes) - 1)
    ]
    size = total + len(vias)
    full = np.zeros((size, size))
    full[:total, :total] = inductance
    joined = np.zeros((len(index), size))
    joined[:, :total] = incidence
    drive = np.zeros(size)
    drive[:total] = coupling
    gap = case.gap * 1e-3
    radius = 0.15e-3
    for m, (p, one, two) in enumerate(vias):
        joined[one, total + m], joined[two, total + m] = 1, -1
        for n, (q, _, _) in enumerate(vias):
            d = max(math.dist(p, q) * 1e-3, radius)
            full[total + m, total + n] = filaments(gap, 0.0, d)
        if case.transition is not None:
            d = max(math.dist(p, case.transition) * 1e-3, radius)
            drive[total + m] = filaments(gap, 0.0, d)

    injected = np.zeros(len(index))
    injected[cell_of(*ends[0])] = -1  # the return current of the trace arrives at its start
    injected[cell_of(*ends[1])] = 1
    capacitance = np.zeros((len(index),) * 2)
    for (k, i, j), n in index.items():
        other = index.get((k + 1, i, j))
        if other is not None:  # displacement current between cells above each other
            value = EPSILON * case.permittivity * a * a / gap
            capacitance[[n, other], [n, other]] += value
            capacitance[[n, other], [other, n]] -= value
    # Every branch has the same resistance, so one decomposition serves all frequencies.
    modes, vectors = np.linalg.eigh(full)
    if modes[0] <= 0:
        raise ValueError("The inductance matrix is not positive: the cells are too coarse")
    paths, driven = joined @ vectors, vectors.T @ drive
    results = []
    for f in frequencies:
        omega = 2 * math.pi * f
        skin = math.sqrt(COPPER_OHM_M / (math.pi * f * MU))
        admittance = 1 / (COPPER_OHM_M / min(COPPER_M, skin) + 1j * omega * modes)
        # The potential is known only up to a constant for each piece of copper.
        system = (paths * admittance) @ paths.T + 1j * omega * capacitance
        system[np.diag_indices_from(system)] += 1e-9
        emf = -1j * omega * driven
        potential = np.linalg.solve(system, injected - paths @ (admittance * emf))
        modal = admittance * (paths.T @ potential + emf)
        current = vectors @ modal
        voltage = 1j * omega * (trace_self + drive @ current) + injected @ potential
        # The same inductance from the energy of the magnetic field, less that between planes.
        energy = trace_self + 2 * (drive @ current).real + (modes * abs(modal) ** 2).sum()
        energy -= (potential.conj() @ capacitance @ potential).real
        results.append(
            {
                "frequency_hz": f,
                "impedance_ohm": float(abs(voltage)),
                "loop_nh": float(voltage.imag / omega * 1e9),
                "energy_nh": float(energy * 1e9),
                "near_trace": near_trace(case, centres, current[:total], count),
            }
        )
    return results


def near_trace(case: Case, centres, current, count) -> float:
    """Share of the return current that crosses the middle of the trace within three heights."""
    line = case.trace
    k = max(range(len(line) - 1), key=lambda n: math.dist(line[n], line[n + 1]))
    (x0, y0), (x1, y1) = line[k], line[k + 1]
    axis = 0 if abs(x1 - x0) >= abs(y1 - y0) else 1
    at = np.array([(x0 + x1) / 2, (y0 + y1) / 2]) * 1e-3
    part = slice(0, count[0]) if axis == 0 else slice(count[0], None)
    places, flow = centres[axis], np.abs(current[part])
    column = np.abs(places[:, axis] - at[axis])
    inside = column <= column.min() + 1e-6
    close = np.abs(places[:, 1 - axis] - at[1 - axis]) <= 3 * case.height * 1e-3
    return float(flow[inside & close].sum() / flow[inside].sum())


# ---- simple rules that need no field calculation ----


def rules(case: Case) -> dict:
    """What the geometric rules measure. `path_ratio` compares the shortest way through the copper
    with the shortest way through a whole plane; None: no way at all."""
    plane, cell = case.planes[0], case.cell

    def copper(p: Point) -> bool:
        i, j = round(p[0] / cell), round(p[1] / cell)
        return 0 <= i < plane.shape[0] and 0 <= j < plane.shape[1] and bool(plane[i, j])

    middle, vector = steps(case.trace, 0, cell / 4)
    weights = np.hypot(*vector.T)
    over = np.array([copper((x * 1e3, y * 1e3)) for x, y, _ in middle])
    start = case.source or case.trace[0]
    end = case.sink or case.trace[-1]
    here, there = (nearest(plane, start, cell), nearest(plane, end, cell))
    path, direct = (shortest(p, here, there) for p in (plane, np.ones_like(plane)))
    return {
        "ground_near_both_ends": all(
            any(copper((p[0] + dx, p[1] + dy)) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
            for p in (case.trace[0], case.trace[-1])
        ),
        "trace_over_copper": round(float(weights @ over / weights.sum()), 4),
        "path_ratio": None if path is None else round(path / direct, 3),
        "layer_changes": 0 if case.transition is None else 1,
        "nearest_stitch_mm": round(min(math.dist(case.transition, s) for s in case.stitches), 2)
        if case.transition and case.stitches
        else None,
    }


def nearest(plane: np.ndarray, point: Point, cell: float) -> tuple[int, int]:
    """The copper cell nearest to a point: a pin sits in a hole of the plane."""
    cells = np.argwhere(plane)
    i, j = cells[np.argmin(((cells * cell - point) ** 2).sum(axis=1))]
    return int(i), int(j)


def shortest(plane: np.ndarray, start, end) -> float | None:
    """Shortest way through copper with straight and diagonal steps (Dijkstra with buckets)."""
    best = {start: 0.0}
    queue = deque([start])
    moves = [(i, j) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]
    while queue:
        here = queue.popleft()
        for i, j in moves:
            there = (here[0] + i, here[1] + j)
            if not (0 <= there[0] < plane.shape[0] and 0 <= there[1] < plane.shape[1]):
                continue
            if not plane[there] or (
                i and j and not (plane[here[0] + i, here[1]] or plane[here[0], here[1] + j])
            ):  # noqa: E501
                continue
            distance = best[here] + math.hypot(i, j)
            if distance < best.get(there, math.inf) - 1e-9:
                best[there] = distance
                queue.append(there)
    return best.get(end)


# ---- cases ----


def solid(width: int = 41, depth: int = 25) -> np.ndarray:
    return np.ones((width, depth), dtype=bool)


def synthetic() -> dict[str, tuple[Case, Case]]:
    """Name: the case and its reference, which is the same trace over whole planes."""
    line = [(5.0, 12.0), (35.0, 12.0)]
    found = {}

    def add(name, plane):
        found[name] = (Case([plane], line), Case([solid()], line))

    add("whole plane", solid())
    crossing = solid()
    crossing[20, 4:21] = False
    add("slot across the trace, open at the ends", crossing)
    short = solid()
    short[20, 10:15] = False
    add("short slot across the trace", short)
    beside = solid()
    beside[20, 15:] = False
    add("slot that ends 3 mm beside the trace", beside)
    parallel = solid()
    parallel[8:33, 14] = False
    add("slot along the trace, 2 mm beside it", parallel)
    neck = solid()
    neck[19:22, :] = False
    neck[19:22, 1:3] = True
    add("neck far from the trace", neck)
    holes = solid()
    holes[8:34:3, 12] = False
    add("row of antipads under the trace", holes)
    edge = solid()
    edge[:, 13:] = False
    add("trace at the edge of the plane", edge)

    way = [(4.0, 8.0), (15.0, 8.0), (26.0, 8.0)]
    planes = [solid(31, 17), solid(31, 17)]
    through = dict(planes=planes, trace=way, transition=(15.0, 8.0), height=0.5)
    ideal = Case(**through, stitches=[(15.0, 7.0), (15.0, 9.0), (14.0, 8.0), (16.0, 8.0)])
    for name, stitches in {
        "layer change, stitching via at 1 mm": [(16.0, 8.0)],
        "layer change, stitching via at 5 mm": [(15.0, 13.0)],
        "layer change, stitching via at 14 mm": [(29.0, 8.0)],
        "layer change without a stitching via": [],
    }.items():
        found[name] = (Case(**through, stitches=stitches), ideal)
    return found


def inside(polygon: np.ndarray, points: np.ndarray) -> np.ndarray:
    """Even-odd rule."""
    result = np.zeros(len(points), dtype=bool)
    x, y = points.T
    for (x0, y0), (x1, y1) in zip(polygon, np.roll(polygon, -1, axis=0), strict=True):
        crosses = (y0 > y) != (y1 > y)
        if y0 != y1:
            result ^= crosses & (x < (x1 - x0) * (y - y0) / (y1 - y0) + x0)
    return result


def filled(board: list, net: str, layer: str, cell: float) -> np.ndarray:
    """Copper of a saved zone. A cell counts if at least half of its area is copper."""
    size = (round(50 / cell) + 1, round(35 / cell) + 1)
    grid = np.stack(np.meshgrid(*(np.arange(n) * cell for n in size), indexing="ij"), axis=-1)
    share = np.zeros(size)
    samples = [((i + 0.5) / 4 - 0.5) * cell for i in range(4)]
    for zone in nodes(board, "zone"):
        if ["net", net] not in zone:
            continue
        for fill in nodes(zone, "filled_polygon"):
            if ["layer", layer] not in fill:
                continue
            outline = np.array([(float(p[1]), float(p[2])) for p in nodes(fill, "xy")])
            for dx in samples:
                for dy in samples:
                    points = (grid + (dx, dy)).reshape(-1, 2)
                    share += inside(outline, points).reshape(size) / 16
    return share >= 0.5


def real(cell: float = 1.0) -> dict[str, tuple[Case, Case]]:
    """Signals of the reference node over its saved ground plane, and over cut copies of it."""
    board = parse_sexpr(NODE.read_text())
    plane = filled(board, "GND", "B.Cu", cell)
    whole = np.ones_like(plane)
    nets = {  # way on F.Cu from the board file; ground pin at each end
        "TX": (
            [(7, 18.77), (14, 18.77), (17.175, 15.595), (21.5, 15.595)],
            (7, 16.23),
            (19.6, 14.325),
        ),  # noqa: E501
        "RX": (
            [(7, 21.31), (14.5, 21.31), (18.945, 16.865), (21.5, 16.865)],
            (7, 16.23),
            (19.6, 20.675),
        ),  # noqa: E501
        "SDA": ([(28.5, 16.865), (38, 16.865)], (30.2, 14.325), (42, 19.6)),
        "SCL": ([(28.5, 18.135), (38, 18.135)], (30.2, 14.325), (42, 19.6)),
    }
    found = {}
    for net, (way, source, sink) in nets.items():
        points = [tuple(map(float, p)) for p in way]
        ends = dict(trace=points, source=source, sink=sink, cell=cell)
        found[f"reference node, {net}"] = (Case([plane], **ends), Case([whole], **ends))
        if net in {"TX", "SDA"}:
            cut = plane.copy()
            x = round((14 if net == "TX" else 33) / cell)
            cut[x, round(6 / cell) : round(29 / cell)] = False
            found[f"reference node, {net}, plane cut under it"] = (
                Case([cut], **ends),
                Case([whole], **ends),
            )
    return found


def validate() -> dict:
    """Against formulas for a long trace over a wide plane."""
    line = [(0.0, 12.0), (60.0, 12.0)]
    long, short = Case([solid(61, 25)], line), Case([solid(61, 25)], [(0.0, 12.0), (40.0, 12.0)])
    values = [solve(c, (1e8,))[0] for c in (long, short)]
    per_mm = (values[0]["loop_nh"] - values[1]["loop_nh"]) / 20
    radius = GMD * (long.width + COPPER_M * 1e3)
    expected = 0.2 * math.log(2 * long.height / radius)
    return {
        "inductance_nh_per_mm": round(per_mm, 4),
        "formula_nh_per_mm": round(expected, 4),
        "current_within_three_heights": round(values[0]["near_trace"], 3),
        "energy_differs_by": float(f"{abs(values[0]['energy_nh'] / values[0]['loop_nh'] - 1):.1e}"),
        "formula_within_three_heights": round(2 / math.pi * math.atan(3), 3),
    }


def experiment(cases: dict[str, tuple[Case, Case]], processes: int = 2) -> list[dict]:
    """The reference has the same trace, so its results are shared between cases."""
    keys, tasks = [], {}
    for name, (case, reference) in cases.items():
        key = repr((reference.trace, reference.source, reference.transition, reference.cell))
        keys.append((name, case, key))
        tasks[key] = reference
        tasks[name] = case
    with ProcessPoolExecutor(processes, mp_context=get_context("spawn")) as pool:
        solved = dict(zip(tasks, pool.map(solve, tasks.values()), strict=True))
    return [
        {
            "case": name,
            "rules": rules(case),
            "frequency_hz": [m["frequency_hz"] for m in solved[name]],
            "loop_nh": [round(m["loop_nh"], 2) for m in solved[name]],
            "times_reference": [
                float(f"{m['impedance_ohm'] / r['impedance_ohm']:.3g}")
                for m, r in zip(solved[name], solved[key], strict=True)
            ],
            "near_trace": [round(m["near_trace"], 3) for m in solved[name]],
        }
        for name, case, key in keys
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    report = {
        "validation": validate(),
        "cases": experiment(synthetic() | real()),
        "real_cases_with_cells_of_1.25_mm": {
            c["case"]: c["times_reference"] for c in experiment(real(1.25))
        },
    }
    text = json.dumps(report, indent=2) + "\n"
    if arguments.output:
        arguments.output.write_text(text)
    else:
        print(text)
