"""Builds one part and measures it. Runs in its own process: `python worker.py JOB.json`.

Everything it finds goes to the result file, with coordinates in the part's own frame.
A finding never becomes a pass: whatever cannot be decided is reported as a finding too.
"""

import importlib.util
import json
import math
import struct
import sys
import zipfile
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
from nanocct.BRepMesh import BRepMesh_IncrementalMesh
from nanocct.BRepTools import BRepTools
from nanocct.GeomAbs import GeomAbs_SurfaceType
from nanocct.gp import gp_Dir, gp_Lin, gp_Pnt, gp_Pnt2d, gp_Vec
from nanocct.GProp import GProp_GProps
from nanocct.IntCurvesFace import IntCurvesFace_ShapeIntersector
from nanocct.ShapeAnalysis import ShapeAnalysis_Surface
from nanocct.TopAbs import TopAbs_Orientation, TopAbs_ShapeEnum, TopAbs_State
from nanocct.TopExp import TopExp_Explorer
from nanocct.TopLoc import TopLoc_Location

SMALL = 1e-6  # mm
BED_TOL = 1e-3  # mm above build plate
ANGLE_TOL = 0.01  # degrees
MESH_TOL = 0.05  # mm between surface and exported triangles
MESH_ANGLE = 0.35  # radians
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


def face_normal(face, surface, point):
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


def check_angles(shape, build_direction, max_overhang_deg, min_draft_deg):
    """Measures overhang and draft angles relative to `build_direction`."""
    bx, by, bz = build_direction
    length = math.sqrt(bx * bx + by * by + bz * bz)
    bx, by, bz = bx / length, by / length, bz / length

    def proj(point):
        return point[0] * bx + point[1] * by + point[2] * bz

    vertices = [xyz(BRep_Tool.Pnt_s(TopoDS.Vertex(v))) for v in explore(shape, VERTEX)]
    bed = min((proj(p) for p in vertices), default=0.0)
    worst_overhang = 0.0
    worst_draft = None
    overhang_findings = []
    draft_findings = []

    for raw in explore(shape, FACE):
        face = TopoDS.Face(raw)
        adaptor = BRepAdaptor_Surface(face)
        surface = ShapeAnalysis_Surface(BRep_Tool.Surface_s(face))
        samples = []
        if adaptor.GetType() == GeomAbs_SurfaceType.GeomAbs_Plane:
            center = middle(face)
            fverts = [xyz(BRep_Tool.Pnt_s(TopoDS.Vertex(v))) for v in explore(face, VERTEX)]
            on_bed = bool(fverts) and all(proj(p) <= bed + BED_TOL for p in fverts)
            normal = face_normal(face, surface, gp_Pnt(*center))
            if normal:
                samples.append((center, normal, on_bed))
        else:
            u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
            for u in range(SAMPLES):
                for v in range(SAMPLES):
                    at = (
                        u0 + (u1 - u0) * (u + 0.5) / SAMPLES,
                        v0 + (v1 - v0) * (v + 0.5) / SAMPLES,
                    )
                    if BRepClass_FaceClassifier(face, gp_Pnt2d(*at), SMALL).State() != (
                        TopAbs_State.TopAbs_IN
                    ):
                        continue
                    pt = adaptor.Value(*at)
                    normal = face_normal(face, surface, pt)
                    if normal:
                        coords = [round(c, 6) for c in xyz(pt)]
                        samples.append((coords, normal, proj(coords) <= bed + BED_TOL))

        face_overhang = None
        face_draft = None
        for coords, normal, on_bed in samples:
            dot = max(-1.0, min(1.0, normal.X() * bx + normal.Y() * by + normal.Z() * bz))
            if not on_bed and dot < -SMALL:
                angle = math.degrees(math.asin(min(1.0, -dot)))
                if angle > worst_overhang:
                    worst_overhang = angle
                if max_overhang_deg is not None and angle > max_overhang_deg + ANGLE_TOL:
                    if face_overhang is None or angle > face_overhang[0]:
                        face_overhang = (angle, coords)
            # Side walls (non-horizontal faces above the build plate): check draft angle.
            if not on_bed and abs(dot) < 0.999:
                draft = math.degrees(math.asin(dot))
                if worst_draft is None or draft < worst_draft:
                    worst_draft = draft
                if min_draft_deg is not None and draft < min_draft_deg - ANGLE_TOL:
                    if face_draft is None or draft < face_draft[0]:
                        face_draft = (draft, coords)

        if face_overhang is not None:
            angle, coords = face_overhang
            msg = f"Overhang of {angle:.1f} degrees, at most {max_overhang_deg:g} degrees allowed"
            overhang_findings.append((angle, finding("overhang", msg, coords)))
        if face_draft is not None:
            draft, coords = face_draft
            msg = f"Draft angle of {draft:.1f} degrees, at least {min_draft_deg:g} degrees required"
            draft_findings.append((draft, finding("insufficient_draft", msg, coords)))

    overhang_findings.sort(key=lambda entry: -entry[0])
    draft_findings.sort(key=lambda entry: entry[0])
    findings = [e[1] for e in overhang_findings[:20]] + [e[1] for e in draft_findings[:20]]
    return (
        round(worst_overhang, 4),
        None if worst_draft is None else round(worst_draft, 4),
        findings,
    )


def _fmt_coord(value):
    text = f"{round(value, 6) + 0.0:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def triangulate(shape):
    """Single-threaded deterministic triangulation in millimetres (outward CCW triangles)."""
    BRepMesh_IncrementalMesh(shape, MESH_TOL, False, MESH_ANGLE, False)
    vertices, index, tris = [], {}, []
    for raw in explore(shape, FACE):
        face = TopoDS.Face(raw)
        place = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, place)
        if mesh is None:
            raise ValueError("A face could not be meshed for export")
        move = place.Transformation()
        nodes = [mesh.Node(i).Transformed(move) for i in range(1, mesh.NbNodes() + 1)]
        pts = [(round(p.X(), 6) + 0.0, round(p.Y(), 6) + 0.0, round(p.Z(), 6) + 0.0) for p in nodes]
        turned = face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED
        for number in range(1, mesh.NbTriangles() + 1):
            tri = mesh.Triangle(number)
            a, b, c = (pts[tri.Value(i) - 1] for i in (1, 2, 3))
            ordered = (a, c, b) if turned else (a, b, c)
            ids = []
            for pt in ordered:
                if pt not in index:
                    index[pt] = len(vertices)
                    vertices.append(pt)
                ids.append(index[pt])
            if len(set(ids)) == 3:
                tris.append(tuple(ids))
    if not tris:
        raise ValueError("Mesh export produced no triangles")
    return vertices, tris


def write_stl(vertices, tris, target):
    """Writes a deterministic binary STL file in millimetres."""
    header = b"morphe binary stl".ljust(80, b"\0")
    chunks = [header, struct.pack("<I", len(tris))]
    for a_i, b_i, c_i in tris:
        a, b, c = vertices[a_i], vertices[b_i], vertices[c_i]
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        mag = math.sqrt(nx * nx + ny * ny + nz * nz)
        normal = (nx / mag, ny / mag, nz / mag) if mag > 1e-12 else (0.0, 0.0, 0.0)
        chunks.append(struct.pack("<12fH", *normal, *a, *b, *c, 0))
    Path(target).write_bytes(b"".join(chunks))


def write_3mf(vertices, tris, target):
    """Writes a deterministic 3MF Core Specification archive in millimetres."""
    v_xml = "\n".join(
        f'          <vertex x="{_fmt_coord(x)}" y="{_fmt_coord(y)}" z="{_fmt_coord(z)}"/>'
        for x, y, z in vertices
    )
    t_xml = "\n".join(
        f'          <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris
    )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        "  <resources>\n"
        '    <object id="1" type="model">\n'
        "      <mesh>\n"
        "        <vertices>\n"
        f"{v_xml}\n"
        "        </vertices>\n"
        "        <triangles>\n"
        f"{t_xml}\n"
        "        </triangles>\n"
        "      </mesh>\n"
        "    </object>\n"
        "  </resources>\n"
        "  <build>\n"
        '    <item objectid="1"/>\n'
        "  </build>\n"
        "</model>\n"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="model" '
        'ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
        "</Types>\n"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Target="/3D/3dmodel.model" Id="rel0" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        "</Relationships>\n"
    )
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in (
            ("[Content_Types].xml", content_types),
            ("_rels/.rels", rels),
            ("3D/3dmodel.model", model),
        ):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, body.encode("utf-8"))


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
    sound = bool(solids and not findings)
    thinnest = None
    # Distances mean nothing in a broken solid, and a bought part has no process to suit.
    if sound and job["min_wall_mm"] is not None:
        for solid in solids:
            walls = Walls(solid, job["min_wall_mm"])
            findings += walls.measure()
            if math.isfinite(walls.thinnest):
                thinnest = min(walls.thinnest, math.inf if thinnest is None else thinnest)
    max_overhang, min_draft = None, None
    if sound and job.get("build_direction"):
        max_overhang, min_draft, angle_findings = check_angles(
            shape,
            job["build_direction"],
            job.get("max_overhang_deg"),
            job.get("min_draft_deg"),
        )
        findings += angle_findings
    density = job.get("density_g_cm3")
    mass_g = None if density is None else round(volume * density / 1000.0, 6)
    max_mass = job.get("max_mass_g")
    if max_mass is not None:
        if mass_g is None:
            findings.append(
                finding(
                    "mass",
                    "max_mass_g requires a cited density_g_cm3 in material ratings",
                    middle(shape),
                )
            )
        elif mass_g > max_mass + SMALL:
            findings.append(
                finding(
                    "mass",
                    f"Mass of {mass_g:.4f} g exceeds maximum {max_mass:g} g",
                    middle(shape),
                )
            )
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
        "mass_g": mass_g,
        "density_g_cm3": density,
        "max_overhang_deg": max_overhang,
        "min_draft_deg": min_draft,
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
        if job.get("stl") or job.get("threemf"):
            vertices, tris = triangulate(part.wrapped)
            if job.get("stl"):
                write_stl(vertices, tris, job["stl"])
            if job.get("threemf"):
                write_3mf(vertices, tris, job["threemf"])
    Path(job["result"]).write_text(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
