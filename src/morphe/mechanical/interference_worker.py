"""Intersects the solids of an assembly in pairs. `python interference_worker.py JOB.json`."""

import json
import math
import sys
from pathlib import Path

from build123d import Box, Location, Pos, import_step
from nanocct.Bnd import Bnd_Box
from nanocct.BRepAlgoAPI import BRepAlgoAPI_Common
from nanocct.BRepBndLib import BRepBndLib
from nanocct.BRepCheck import BRepCheck_Analyzer
from nanocct.BRepExtrema import BRepExtrema_DistShapeShape
from nanocct.BRepGProp import BRepGProp
from nanocct.GProp import GProp_GProps


def volume(shape):
    properties = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, properties)
    return properties.Mass()


def bounds(shape):
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    return box


def corners(box):
    low, high = box.CornerMin(), box.CornerMax()
    return [[p.X(), p.Y(), p.Z()] for p in (low, high)]


def load(job):
    """(name, group, shape) of everything, in the frame of the board."""
    if board := job["board"]:
        expected = dict(board["bodies"])
        for child in import_step(board["step"]).children:
            label = child.label
            if label in expected:
                yield expected.pop(label), "component", child
            elif label.endswith("_PCB"):
                yield "board", "board", child
            else:
                raise ValueError(f"Unknown body in the board's STEP file: {label!r}")
        if expected:
            raise ValueError(f"KiCad left out the bodies of {', '.join(expected.values())}")
    for item in job["items"]:
        shape = import_step(item["step"])
        # Shape.moved keeps the shape's own location, unlike `Location * shape` on a compound.
        yield item["name"], item["group"], shape.moved(Location(item["at"], item["rotate"]))
    for keepout in job["keepouts"]:
        low, high = keepout["low"], keepout["high"]
        size = [b - a for a, b in zip(low, high, strict=True)]
        center = [(a + b) / 2 for a, b in zip(low, high, strict=True)]
        yield keepout["name"], "keepout", Pos(*center) * Box(*size)


def _matches(solids, selector):
    return [
        entry
        for entry in solids
        if entry[0] == selector
        or entry[1] == selector
        or (entry[1] == "hardware" and entry[0].partition("#")[0] == selector)
    ]


def check_clearances(solids, rules):
    """Exact minimum Euclidean distance between selected bodies via OpenCASCADE."""
    measured = []
    for rule in rules:
        first = _matches(solids, rule["a"])
        second = _matches(solids, rule["b"])
        if not first:
            measured.append(rule | {"error": f"No body matches {rule['a']!r}"})
            continue
        if not second:
            measured.append(rule | {"error": f"No body matches {rule['b']!r}"})
            continue
        best = None
        for name_a, _, shape_a, _ in first:
            for name_b, _, shape_b, _ in second:
                if name_a == name_b:
                    continue
                extrema = BRepExtrema_DistShapeShape(shape_a, shape_b)
                if not extrema.IsDone() or extrema.NbSolution() < 1:
                    raise ValueError(f"Could not measure distance between {name_a} and {name_b}")
                dist = extrema.Value()
                if best is None or dist < best[0]:
                    p1, p2 = extrema.PointOnShape1(1), extrema.PointOnShape2(1)
                    pts = [
                        [round(p1.X(), 6), round(p1.Y(), 6), round(p1.Z(), 6)],
                        [round(p2.X(), 6), round(p2.Y(), 6), round(p2.Z(), 6)],
                    ]
                    best = (dist, name_a, name_b, pts)
        if best is None:
            measured.append(
                rule | {"error": f"No distinct body pair for {rule['a']!r} and {rule['b']!r}"}
            )
        else:
            dist, name_a, name_b, pts = best
            measured.append(
                rule
                | {
                    "distance_mm": round(dist, 6),
                    "pair": [name_a, name_b],
                    "points": pts,
                    "error": None,
                }
            )
    return measured


def main():
    sys.path.insert(0, str(Path(__file__).parent))  # for drawing.py; `python -P` leaves it out
    job = json.loads(Path(sys.argv[1]).read_text())
    solids = []
    for name, group, shape in load(job):
        found = shape.solids()
        if not found:
            raise ValueError(f"{name} has no solid")
        for solid in found:
            if not BRepCheck_Analyzer(solid.wrapped).IsValid() or volume(solid.wrapped) <= 0:
                raise ValueError(f"{name} has an invalid solid, so nothing can be said about it")
            solids.append((name, group, solid.wrapped, bounds(solid.wrapped)))
    if job["board"] and not any(group == "board" for _, group, _, _ in solids):
        raise ValueError("The STEP file has no board body")
    allowed = {frozenset((a, b)): limit or math.inf for a, b, limit in job["allowed"]}
    pairs, collisions = {}, []
    compared = 0
    for i, (one, group, shape, box) in enumerate(solids):
        for two, other, second, second_box in solids[i + 1 :]:
            if one == two or {group, other} in ({"board", "component"}, {"keepout"}):
                continue  # Footprints and keep-outs overlap by nature.
            compared += 1
            if box.IsOut(second_box):
                continue
            common = BRepAlgoAPI_Common(shape, second)
            common.Build()
            if not common.IsDone() or common.HasErrors():
                raise ValueError(f"{one} and {two} could not be intersected")
            overlap = volume(common.Shape())
            if not math.isfinite(overlap) or overlap < -1e-6:
                raise ValueError(f"No usable volume for {one} and {two}")
            if overlap > 0:
                entry = pairs.setdefault((one, two), {"a": one, "b": two, "volume": 0, "boxes": []})
                entry["volume"] += overlap
                entry["boxes"].append(corners(bounds(common.Shape())))
                if overlap > allowed.get(frozenset((one, two)), job["rounding_mm3"]):
                    collisions.append((one, two, common.Shape()))
    # What the check looked at, so that a report shows what it covers.
    names = sorted({(name, group) for name, group, _, _ in solids})
    clearances = check_clearances(solids, job.get("clearances", []))
    result = {
        "overlaps": list(pairs.values()),
        "clearances": clearances,
        "bodies": names,
        "compared": compared,
    }
    Path(job["result"]).write_text(json.dumps(result, sort_keys=True, allow_nan=False))
    if job["drawings"]:
        draw(job, solids, collisions)
        export_colliders(job, solids, result)
        Path(job["result"]).write_text(json.dumps(result, sort_keys=True, allow_nan=False))


def export_colliders(job, solids, result):
    from colliders import check_anchor, glb

    bodies, whole = {}, Bnd_Box()
    for name, group, shape, box in solids:
        if group in ("part", "hardware"):
            bodies.setdefault(name, []).append(shape)
            whole.Add(box)
    wrong = [check_anchor(a, bodies[a["part"]]) for a in job["anchors"]]
    result["anchors"] = [text for text in wrong if text]
    data = glb(job["title"], bodies, job["anchors"], corners(whole))
    Path(job["colliders"]).write_bytes(data)


def draw(job, solids, collisions):
    from drawing import VIEWS, draw_section, draw_view

    target = Path(job["drawings"])
    bodies = [(name, group, shape) for name, group, shape, _ in solids]
    title = job["title"]
    for name in VIEWS:
        (target / f"{name}.svg").write_text(draw_view(title, name, bodies, collisions))
    whole = Bnd_Box()
    for _, group, _, box in solids:
        if group != "keepout":
            whole.Add(box)
    low, high = corners(whole)
    cuts = [(f"section-{axis}", axis, (low[i] + high[i]) / 2) for i, axis in enumerate("xy")]
    cuts += [(f"section-{s['name']}", s["axis"], s["at"]) for s in job["sections"]]
    for number, (_, _, shape) in enumerate(collisions[:5]):
        a, b = corners(bounds(shape))
        cuts.append((f"collision-{number}", "y", (a[1] + b[1]) / 2))
    for name, axis, at in cuts:
        (target / f"{name}.svg").write_text(draw_section(title, axis, at, bodies, collisions))


if __name__ == "__main__":
    main()
