"""Electrical and geometric measures of the routed benchmark boards, read from the saved files."""

import json
import math
from collections import Counter, defaultdict
from heapq import heappop, heappush
from pathlib import Path

from morphe.kicad import KiCadCLI
from morphe.kicad.snapshot import nodes, parse_sexpr

SHEET_OHM = 1.72e-8 / 35e-6
Point = tuple[float, float]


def _pair(node: list, name: str) -> Point:
    found = next(n for n in node if n[:1] == [name])
    return float(found[1]), float(found[2])


def _value(node: list, name: str) -> str:
    return next(n[1] for n in node if n[:1] == [name])


class Routed:
    def __init__(self, path: Path):
        board = parse_sexpr(path.read_text())
        self.tracks = defaultdict(list)  # net: (start, end, layer, width)
        self.vias = defaultdict(list)  # net: point
        self.pads = {}  # "U1.1": (point, net)
        for s in nodes(board, "segment"):
            self.tracks[_value(s, "net")].append(
                (_pair(s, "start"), _pair(s, "end"), _value(s, "layer"), float(_value(s, "width")))
            )
        if any(True for _ in nodes(board, "arc")):
            raise ValueError("Curved tracks are not measured")
        for v in nodes(board, "via"):
            self.vias[_value(v, "net")].append(_pair(v, "at"))
        for f in nodes(board, "footprint"):
            at = next(n for n in f if n[:1] == ["at"])
            x, y, angle = (float(v) for v in (*at[1:], 0)[:3])
            name = next(p[2] for p in nodes(f, "property") if p[1] == "Reference")
            turn = math.radians(angle)
            for pad in nodes(f, "pad"):
                if any(n[:1] == ["net"] for n in pad):
                    dx, dy = _pair(pad, "at")
                    place = (
                        x + dx * math.cos(turn) + dy * math.sin(turn),
                        y - dx * math.sin(turn) + dy * math.cos(turn),
                    )
                    self.pads[f"{name}.{pad[1]}"] = (place, _value(pad, "net"))

    def length(self, net: str) -> float:
        return sum(math.dist(a, b) for a, b, _, _ in self.tracks[net])

    def way(self, one: str, two: str) -> dict | None:
        """Shortest way along the copper between two pads: length and resistance."""
        net = self.pads[one][1]
        ends = {p for a, b, _, _ in self.tracks[net] for p in (a, b)} | set(self.vias[net])
        graph = defaultdict(list)
        for a, b, layer, width in self.tracks[net]:
            on = sorted(
                (math.dist(a, p), p) for p in ends if distance(p, p, a, b) < 0.01
            )  # tracks may meet in the middle of another one
            for (d, p), (e, q) in zip(on, on[1:], strict=False):
                step = (e - d, (e - d) / width * SHEET_OHM)
                graph[layer, p].append(((layer, q), step))
                graph[layer, q].append(((layer, p), step))
        for v in self.vias[net]:
            graph["F.Cu", v].append((("B.Cu", v), (0.0, 0.0)))
            graph["B.Cu", v].append((("F.Cu", v), (0.0, 0.0)))
        # A track ends somewhere on its pad; the pad itself is taken as a single point.
        for name in (n for n, (_, other) in self.pads.items() if other == net):
            for layer, p in list(graph):
                if layer == "F.Cu" and p != name and math.dist(p, self.pads[name][0]) < 0.65:
                    graph["pad", name].append(((layer, p), (0.0, 0.0)))
                    graph[layer, p].append((("pad", name), (0.0, 0.0)))
        queue, seen = [(0.0, 0.0, "pad", one)], set()
        while queue:
            length, ohm, layer, p = heappop(queue)
            if (layer, p) == ("pad", two):
                return {"length_mm": round(length, 2), "milliohm": round(ohm * 1e3, 2)}
            if (layer, p) in seen:
                continue
            seen.add((layer, p))
            for (to, q), (more, extra) in graph[layer, p]:
                if (to, q) not in seen:
                    heappush(queue, (length + more, ohm + extra, to, q))
        return None

    def beside(self, net: str, others: tuple[str, ...], limit: float) -> float:
        """Length of a net that runs within `limit` (centre lines) of others on its layer."""
        total = 0.0
        for a, b, layer, _ in self.tracks[net]:
            count = max(1, math.ceil(math.dist(a, b) / 0.1))
            for k in range(count):
                t = (k + 0.5) / count
                p = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
                if any(
                    distance(p, p, c, d) <= limit
                    for other in others
                    for c, d, on, _ in self.tracks[other]
                    if on == layer
                ):
                    total += math.dist(a, b) / count
        return total

    def crossings(self, net: str, others: tuple[str, ...]) -> int:
        """Places where tracks cross on different layers."""
        return sum(
            crosses(a, b, c, d)
            for a, b, layer, _ in self.tracks[net]
            for other in others
            for c, d, on, _ in self.tracks[other]
            if on != layer
        )

    def plane_cut(self, nets: tuple[str, ...] | None = None) -> float:
        """Length of tracks on the back: they cut the ground plane."""
        return sum(
            math.dist(a, b)
            for net, tracks in self.tracks.items()
            if net != "GND" and (nets is None or net in nets)
            for a, b, layer, _ in tracks
            if layer == "B.Cu"
        )


def crosses(a: Point, b: Point, c: Point, d: Point) -> bool:
    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def distance(a: Point, b: Point, c: Point, d: Point) -> float:
    """Distance of two straight lines; a line may be a point."""

    def to(p, q, r):
        length = math.dist(q, r) ** 2
        t = 0.0
        if length:
            t = ((p[0] - q[0]) * (r[0] - q[0]) + (p[1] - q[1]) * (r[1] - q[1])) / length
        t = min(1.0, max(0.0, t))
        return math.dist(p, (q[0] + t * (r[0] - q[0]), q[1] + t * (r[1] - q[1])))

    if crosses(a, b, c, d):
        return 0.0
    return min(to(a, c, d), to(b, c, d), to(c, a, b), to(d, a, b))


def measures(name: str, board: Routed) -> dict:
    """What matters for the critical nets of each board. Smaller is better everywhere."""
    if name == "clock":
        ways = {u: board.way("U1.1", f"{u}.1") for u in ("U2", "U3", "U4")}
        lengths = [w["length_mm"] for w in ways.values() if w]
        return {
            "clock_vias": len(board.vias["CLK"]),
            "clock_length_mm": round(board.length("CLK"), 1),
            "clock_skew_mm": round(max(lengths) - min(lengths), 2) if len(lengths) == 3 else None,
            "clock_beside_data_mm": round(board.beside("CLK", ("D0", "D1"), 0.8), 1),
        }
    if name == "analog":
        noisy = ("PWM1", "PWM2", "PWM3")
        return {
            "input_vias": len(board.vias["AIN"]),
            "input_length_mm": round(board.length("AIN"), 1),
            "input_beside_pwm_mm": round(board.beside("AIN", noisy, 1.5), 1),
            "input_crossings_with_pwm": board.crossings("AIN", noisy),
        }
    if name == "buck":
        return {
            "input_capacitor_milliohm": (board.way("C1.2", "U1.1") or {}).get("milliohm"),
            "output_milliohm": (board.way("L1.2", "J2.1") or {}).get("milliohm"),
            "switch_node_mm": round(board.length("SW"), 1),
            "switch_node_vias": len(board.vias["SW"]),
            "feedback_mm": round(board.length("FB"), 1),
            "feedback_beside_switch_mm": round(board.beside("FB", ("SW",), 2.0), 1),
            "feedback_crossings_with_switch": board.crossings("FB", ("SW",)),
        }
    one, two = (board.way("J1.2", "U1.2"), board.way("J1.3", "U1.3"))
    return {
        "pair_vias": len(board.vias["DP"]) + len(board.vias["DN"]),
        "pair_skew_mm": round(abs(one["length_mm"] - two["length_mm"]), 2) if one and two else None,
        "pair_apart_mm": round(board.length("DP") - board.beside("DP", ("DN",), 0.7), 1),
        "pair_length_mm": round(board.length("DP"), 1),
    }


def drc(path: Path) -> dict:
    output = path.with_name("drc.json")
    output.unlink(missing_ok=True)
    result = KiCadCLI(timeout=60).check("drc", path, output)
    if result.error or not output.is_file():
        raise RuntimeError(f"No rule check of {path}: {result.error or result.stderr}")
    report = json.loads(output.read_text())
    # The synthetic footprints have no library, which says nothing about the routing.
    found = Counter(
        f"{v['severity']}:{v['type']}"
        for v in report["violations"]
        if not v["type"].startswith("lib_footprint")
    )
    return {"drc": dict(sorted(found.items())), "unconnected": len(report["unconnected_items"])}


def measure(name: str, path: Path) -> dict:
    board = Routed(path)
    return {
        **drc(path),
        "vias": sum(map(len, board.vias.values())),
        "track_mm": round(sum(board.length(n) for n in list(board.tracks)), 1),
        "signals_in_ground_plane_mm": round(board.plane_cut(), 1),
        **measures(name, board),
    }
