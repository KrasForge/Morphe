"""Builds one part and measures it. Runs in its own process: `python worker.py JOB.json`.

Everything it finds goes to the result file, with coordinates in the part's own frame.
A finding never becomes a pass: whatever cannot be decided is reported as a finding too.
"""

import importlib.util
import json
import math
import sys
from pathlib import Path

from nanocct import TopoDS
from nanocct.Bnd import Bnd_Box
from nanocct.BOPAlgo import BOPAlgo_ArgumentAnalyzer, BOPAlgo_CheckStatus
from nanocct.BRep import BRep_Tool
from nanocct.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from nanocct.BRepBndLib import BRepBndLib
from nanocct.BRepCheck import BRepCheck_Analyzer, BRepCheck_Status
from nanocct.BRepClass import BRepClass_FaceClassifier
from nanocct.BRepClass3d import BRepClass3d_SolidClassifier
from nanocct.BRepExtrema import BRepExtrema_DistShapeShape
from nanocct.BRepGProp import BRepGProp
from nanocct.BRepTools import BRepTools
from nanocct.GeomAbs import GeomAbs_SurfaceType
from nanocct.gp import gp_Dir, gp_Lin, gp_Pnt, gp_Pnt2d, gp_Vec
from nanocct.GProp import GProp_GProps
from nanocct.IntCurvesFace import IntCurvesFace_ShapeIntersector
from nanocct.ShapeAnalysis import ShapeAnalysis_Surface
from nanocct.TopAbs import TopAbs_Orientation, TopAbs_ShapeEnum, TopAbs_State
from nanocct.TopExp import TopExp_Explorer

SMALL = 1e-6  # mm
# Two faces form a wall if they face away from each other to within this angle.
OPPOSED = -math.cos(math.radians(45))
SAMPLES = 9  # per direction on a curved face

FACE, EDGE, VERTEX = (
    TopAbs_ShapeEnum.TopAbs_FACE,
    TopAbs_ShapeEnum.TopAbs_EDGE,
    TopAbs_ShapeEnum.TopAbs_VERTEX,
)
SHELL, SOLID, SHAPE = (
    TopAbs_ShapeEnum.TopAbs_SHELL,
    TopAbs_ShapeEnum.TopAbs_SOLID,
    TopAbs_ShapeEnum.TopAbs_SHAPE,
)


def explore(shape, kind, avoid=SHAPE):
    found = []
    explorer = TopExp_Explorer(shape, kind, avoid)
    while explorer.More():
        found.append(explorer.Current())
        explorer.Next()
    return found


def distinct(shapes):
    kept = []
    buckets = {}
    for shape in shapes:
        bucket = buckets.setdefault(hash(shape), [])
        if not any(shape.IsSame(other) for other in bucket):
            bucket.append(shape)
            kept.append(shape)
    return kept


def middle(shape):
    """A point on the shape, for the reader who has to find it."""
    kind = shape.ShapeType()
    if kind == VERTEX:
        point = BRep_Tool.Pnt_s(TopoDS.Vertex(shape))
    elif kind == EDGE and not BRep_Tool.Degenerated_s(TopoDS.Edge(shape)):
        curve = BRepAdaptor_Curve(TopoDS.Edge(shape))
        point = curve.Value((curve.FirstParameter() + curve.LastParameter()) / 2)
    elif kind == FACE:
        properties = GProp_GProps()
        BRepGProp.SurfaceProperties_s(shape, properties)
        point = properties.CentreOfMass()
    else:
        box = Bnd_Box()
        BRepBndLib.Add_s(shape, box)
        if box.IsVoid():
            return [0.0, 0.0, 0.0]
        low, high = box.CornerMin(), box.CornerMax()
        return [round((a + b) / 2, 6) for a, b in zip(xyz(low), xyz(high), strict=True)]
    return [round(v, 6) for v in xyz(point)]


def xyz(point):
    return point.X(), point.Y(), point.Z()


def finding(kind, message, *points):
    return {"kind": kind, "message": message, "points": [list(p) for p in points]}


def build(job):
    from build123d import Shape

    module = Path(job["module"])
    sys.path.insert(0, str(module.parent))
    spec = importlib.util.spec_from_file_location("morphe_part", module)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    result = getattr(loaded, job["function"])(**job["parameters"])
    # A builder context (`with BuildPart() as p`) carries its result in `.part`.
    result = getattr(result, "part", result)
    if not isinstance(result, Shape) or result.wrapped is None:
        raise ValueError(f"{job['function']} returned no build123d shape")
    return result


def invalid(shape):
    """BRepCheck finds broken topology, open and wrongly oriented shells."""
    analyzer = BRepCheck_Analyzer(shape)
    if analyzer.IsValid():
        return []
    found = []
    for kind in (VERTEX, EDGE, FACE, SHELL, SOLID):
        for sub in distinct(explore(shape, kind)):
            if analyzer.IsValid(sub):
                continue
            result = analyzer.Result(sub)
            names = {
                str(s).rpartition(".")[2].removeprefix("BRepCheck_")
                for s in (result.Status() if result else [])
            } - {BRepCheck_Status.BRepCheck_NoError.name.removeprefix("BRepCheck_")}
            label = kind.name.removeprefix("TopAbs_").lower()
            found.append(
                finding(
                    "invalid",
                    f"Invalid {label}: {', '.join(sorted(names)) or 'see sub-shapes'}",
                    middle(sub),
                )
            )
    return found or [finding("invalid", "Invalid solid", middle(shape))]


def open_or_shared(shape):
    """In a watertight solid every edge belongs to exactly two faces."""
    uses = {}
    for face in explore(shape, FACE):
        for edge in explore(face, EDGE):
            bucket = uses.setdefault(hash(edge), [])
            for entry in bucket:
                if entry[0].IsSame(edge):
                    entry[1] += 1
                    break
            else:
                bucket.append([edge, 1])
    found = []
    for edge, count in (entry for bucket in uses.values() for entry in bucket):
        if BRep_Tool.Degenerated_s(TopoDS.Edge(edge)):
            continue
        if count < 2:
            found.append(finding("open", "Open edge: the shell is not watertight", middle(edge)))
        elif count > 2:
            message = f"Edge shared by {count} faces: the material has no thickness here"
            found.append(finding("non_manifold", message, middle(edge)))
    return found


def loose(shape):
    faces = explore(shape, FACE, SOLID)
    if not faces:
        return []
    return [finding("loose", "Face outside of any solid", *(middle(f) for f in faces[:20]))]


def self_intersections(shape):
    analyzer = BOPAlgo_ArgumentAnalyzer()
    analyzer.SetShape1(shape)
    analyzer.SetSelfInterMode(True)
    analyzer.SetSmallEdgeMode(True)
    analyzer.Perform()
    labels = {
        BOPAlgo_CheckStatus.BOPAlgo_SelfIntersect: ("self_intersection", "The surface cuts itself"),
        BOPAlgo_CheckStatus.BOPAlgo_TooSmallEdge: ("small_edge", "Edge without length"),
    }
    found = []
    for result in analyzer.GetCheckResult():
        kind, message = labels.get(
            result.GetCheckStatus(), ("self_intersection", str(result.GetCheckStatus()))
        )
        shapes = list(result.GetFaultyShapes1()) or [shape]
        found.append(finding(kind, message, *(middle(s) for s in shapes[:20])))
    return found


class Walls:
    """Thinnest material between surfaces that face away from each other.

    Faces that do not touch are measured exactly, pair by pair. Faces that share an edge form a
    wall only at a sharp edge, which its angle tells. A curved face can be its own opposite (a
    pin), so curved faces are also probed with rays.
    """

    def __init__(self, solid, limit):
        self.solid, self.limit = solid, limit
        self.faces = [TopoDS.Face(f) for f in explore(solid, FACE)]
        self.surfaces = [ShapeAnalysis_Surface(BRep_Tool.Surface_s(f)) for f in self.faces]
        self.thinnest = math.inf
        self.found = []

    def normal(self, index, point):
        """Outward normal of a face at the point, or None at a singular place."""
        face, surface = self.faces[index], self.surfaces[index]
        uv = surface.ValueOfUV(point, SMALL)
        position, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
        BRepAdaptor_Surface(face).D1(uv.X(), uv.Y(), position, du, dv)
        normal = du.Crossed(dv)
        if normal.Magnitude() < 1e-12:
            return None
        normal.Normalize()
        if face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED:
            normal.Reverse()
        return normal

    def through_material(self, a, b, normal):
        """Whether the straight way from a to b runs inside the solid or along its rim."""
        way = gp_Vec(a, b)
        if normal.Dot(way) >= 0:
            return False  # The faces look at each other: a gap, not a wall.
        center = [(p + q) / 2 for p, q in zip(xyz(a), xyz(b), strict=True)]
        sides = [way.Crossed(gp_Vec(*axis)) for axis in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
        first = max(sides, key=lambda v: v.Magnitude())
        second = way.Crossed(first)
        offsets = [(0.0, 0.0)] + [(i, j) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]
        for i, j in offsets:
            step = first.Normalized().Multiplied(i).Added(second.Normalized().Multiplied(j))
            point = gp_Pnt(*(c + 1000 * SMALL * d for c, d in zip(center, xyz(step), strict=True)))
            state = BRepClass3d_SolidClassifier(self.solid, point, SMALL).State()
            if state == TopAbs_State.TopAbs_IN:
                return True
            if state == TopAbs_State.TopAbs_OUT and not (i or j):
                return False
        return False

    def record(self, distance, a, b):
        self.thinnest = min(self.thinnest, distance)
        if distance < self.limit - SMALL:
            points = [[round(v, 6) for v in xyz(p)] for p in (a, b)]
            message = f"Wall of {distance:.4f} mm, at least {self.limit:g} mm required"
            self.found.append((distance, finding("thin_wall", message, *points)))

    def pairs(self):
        boxes, corners = [], []
        for face in self.faces:
            box = Bnd_Box()
            BRepBndLib.Add_s(face, box)
            box.Enlarge(self.limit)
            boxes.append(box)
            corners.append(explore(face, VERTEX))
        for i, first in enumerate(self.faces):
            for j in range(i + 1, len(self.faces)):
                if boxes[i].IsOut(boxes[j]) or any(
                    a.IsSame(b) for a in corners[i] for b in corners[j]
                ):
                    continue
                extrema = BRepExtrema_DistShapeShape(first, self.faces[j])
                if not extrema.IsDone():
                    raise ValueError("Distance between two faces could not be measured")
                if not SMALL < extrema.Value() < self.limit * 2:
                    continue
                for n in range(1, extrema.NbSolution() + 1):
                    a, b = extrema.PointOnShape1(n), extrema.PointOnShape2(n)
                    one, two = self.normal(i, a), self.normal(j, b)
                    if one and two and one.Dot(two) < OPPOSED and self.through_material(a, b, one):
                        self.record(extrema.Value(), a, b)
                        break

    def sharp_edges(self):
        owners = {}
        for index, face in enumerate(self.faces):
            for edge in explore(face, EDGE):
                bucket = owners.setdefault(hash(edge), [])
                for entry in bucket:
                    if entry[0].IsSame(edge):
                        entry[1].append(index)
                        break
                else:
                    bucket.append((edge, [index]))
        for edge, faces in (entry for bucket in owners.values() for entry in bucket):
            if len(faces) != 2 or BRep_Tool.Degenerated_s(TopoDS.Edge(edge)):
                continue
            curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
            point = curve.Value((curve.FirstParameter() + curve.LastParameter()) / 2)
            one, two = (self.normal(i, point) for i in faces)
            if not one or not two or one.Dot(two) >= OPPOSED:
                continue
            # Sharp material or a sharp groove? A step straight in from one face leaves thin
            # material through the other face, but stays inside next to a groove.
            step = one.Multiplied(-10 * SMALL)
            probe = gp_Pnt(*(p + d for p, d in zip(xyz(point), xyz(step), strict=True)))
            state = BRepClass3d_SolidClassifier(self.solid, probe, SMALL / 10).State()
            if state != TopAbs_State.TopAbs_IN:
                angle = math.degrees(math.pi - one.Angle(two))
                self.thinnest = 0.0
                message = f"Knife edge of {angle:.1f} degrees: the wall runs out to nothing"
                self.found.append((0.0, finding("knife_edge", message, middle(edge))))

    def rays(self):
        intersector = IntCurvesFace_ShapeIntersector()
        intersector.Load(self.solid, SMALL)
        for index, face in enumerate(self.faces):
            adaptor = BRepAdaptor_Surface(face)
            if adaptor.GetType() == GeomAbs_SurfaceType.GeomAbs_Plane:
                continue
            u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
            for u in range(SAMPLES):
                for v in range(SAMPLES):
                    at = (
                        u0 + (u1 - u0) * (u + 0.5) / SAMPLES,
                        v0 + (v1 - v0) * (v + 0.5) / SAMPLES,
                    )
                    if not self.on_face(face, at):
                        continue
                    start = adaptor.Value(*at)
                    normal = self.normal(index, start)
                    if normal:
                        self.shoot(intersector, start, normal)

    @staticmethod
    def on_face(face, uv):
        state = BRepClass_FaceClassifier(face, gp_Pnt2d(*uv), SMALL).State()
        return state == TopAbs_State.TopAbs_IN

    def shoot(self, intersector, start, normal):
        line = gp_Lin(start, gp_Dir(-normal.X(), -normal.Y(), -normal.Z()))
        intersector.Perform(line, 10 * SMALL, self.limit * 2)
        hits = sorted((intersector.WParameter(n), n) for n in range(1, intersector.NbPnt() + 1))
        if not hits:
            return
        distance, n = hits[0]
        end = intersector.Pnt(n)
        hit = intersector.Face(n)
        index = next(i for i, f in enumerate(self.faces) if f.IsSame(hit))
        opposite = self.normal(index, end)
        if opposite and opposite.Dot(normal) < OPPOSED:
            self.record(distance, start, end)

    def measure(self):
        self.pairs()
        self.sharp_edges()
        self.rays()
        self.found.sort(key=lambda entry: entry[0])
        return [entry[1] for entry in self.found[:20]]


def volume_of(shape):
    properties = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, properties)
    return properties.Mass(), properties.CentreOfMass()


def measure(job, part):
    shape = part.wrapped
    findings = [*invalid(shape), *open_or_shared(shape), *loose(shape)]
    solids = explore(shape, SOLID)
    if len(solids) != job["solids"]:
        message = f"{len(solids)} solids instead of {job['solids']}"
        findings.append(finding("solids", message, *(middle(s) for s in solids[:20])))
    volume, center = volume_of(shape)
    for solid in solids:
        if volume_of(solid)[0] <= 0:
            findings.append(finding("volume", "Solid without positive volume", middle(solid)))
    if solids and not findings:
        findings = self_intersections(shape)
    thinnest = None
    # Distances mean nothing in a broken solid, and a bought part has no process to suit.
    if solids and not findings and job["min_wall_mm"] is not None:
        for solid in solids:
            walls = Walls(solid, job["min_wall_mm"])
            findings += walls.measure()
            if math.isfinite(walls.thinnest):
                thinnest = min(walls.thinnest, math.inf if thinnest is None else thinnest)
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    if box.IsVoid():
        raise ValueError("The part is empty")
    low, high = xyz(box.CornerMin()), xyz(box.CornerMax())
    size = [b - a for a, b in zip(low, high, strict=True)]
    limits = job["envelope_mm"]
    if limits and any(s > limit + SMALL for s, limit in zip(size, limits, strict=True)):
        text = " x ".join(f"{s:.3f}" for s in size)
        findings.append(finding("envelope", f"Size {text} mm exceeds the envelope", low, high))
    return {
        "volume_mm3": volume,
        "center_of_mass_mm": xyz(center),
        "bounding_box_mm": [low, high],
        "thinnest_wall_mm": thinnest,
        "faces": len(explore(shape, FACE)),
        "solids": len(solids),
        "findings": findings,
    }


def main():
    import datetime

    from build123d import Unit, export_step, import_step

    job = json.loads(Path(sys.argv[1]).read_text())
    part = build(job)
    result = measure(job, part)
    if not result["findings"]:
        # A fixed time in the header, so that the same model gives the same file.
        stamp = datetime.datetime(2000, 1, 1)
        if not export_step(part, job["step"], unit=Unit.MM, timestamp=stamp):
            raise ValueError("STEP export failed")
        written = volume_of(import_step(job["step"]).wrapped)[0]
        if abs(written - result["volume_mm3"]) > 1e-6 * result["volume_mm3"]:
            raise ValueError("The STEP file differs from the model")
    Path(job["result"]).write_text(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
