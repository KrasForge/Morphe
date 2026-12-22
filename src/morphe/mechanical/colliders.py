"""The parts of an assembly as glTF 2.0 colliders. Runs inside `interference_worker.py`.

glTF knows only metres and Y up, a design is in millimetres and Z up. So a point (x, y, z) becomes
(x, z, -y) / 1000, in the vertices themselves: there is no scale and no rotation that a reader
could miss. The exact size of the solids stands beside the meshes, so a reader can compare.
"""

import json
import struct

from nanocct import TopoDS
from nanocct.BRep import BRep_Tool
from nanocct.BRepAdaptor import BRepAdaptor_Surface
from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
from nanocct.BRepExtrema import BRepExtrema_DistShapeShape
from nanocct.BRepMesh import BRepMesh_IncrementalMesh
from nanocct.GeomAbs import GeomAbs_SurfaceType
from nanocct.gp import gp_Pnt
from nanocct.TopAbs import TopAbs_Orientation, TopAbs_ShapeEnum
from nanocct.TopExp import TopExp_Explorer
from nanocct.TopLoc import TopLoc_Location

TOLERANCE = 0.05  # mm between a surface and its triangles
ANGLE = 0.35
ON_SURFACE = 0.01  # mm


def convert(point):
    """From the frame of the board in mm to glTF in m."""
    x, y, z = point
    return (x / 1000, z / 1000, -y / 1000 + 0.0)


def single(point):
    return struct.unpack("<3f", struct.pack("<3f", *point))


def faces_of(shape):
    explorer = TopExp_Explorer(shape, TopAbs_ShapeEnum.TopAbs_FACE)
    while explorer.More():
        yield TopoDS.Face(explorer.Current())
        explorer.Next()


def triangles(shape):
    """Triangles of a solid, each seen from outside anticlockwise."""
    BRepMesh_IncrementalMesh(shape, TOLERANCE, False, ANGLE, False)
    for face in faces_of(shape):
        place = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, place)
        if mesh is None:
            raise ValueError("A face could not be meshed")
        move = place.Transformation()
        nodes = [mesh.Node(i).Transformed(move) for i in range(1, mesh.NbNodes() + 1)]
        points = [convert((p.X(), p.Y(), p.Z())) for p in nodes]
        turned = face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED
        for number in range(1, mesh.NbTriangles() + 1):
            triangle = mesh.Triangle(number)
            a, b, c = (points[triangle.Value(i) - 1] for i in (1, 2, 3))
            yield (a, c, b) if turned else (a, b, c)


def check_anchor(anchor, shapes):
    """What is wrong with a mounting anchor, or None: it lies on a flat face that looks its way."""
    x, y, z = anchor["at"]
    vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(x, y, z)).Vertex()
    length = sum(v * v for v in anchor["normal"]) ** 0.5
    wanted = [v / length for v in anchor["normal"]]
    nearest = None
    for shape in shapes:
        for face in faces_of(shape):
            distance = BRepExtrema_DistShapeShape(face, vertex).Value()
            nearest = distance if nearest is None else min(nearest, distance)
            if distance > ON_SURFACE:
                continue
            surface = BRepAdaptor_Surface(face)
            if surface.GetType() != GeomAbs_SurfaceType.GeomAbs_Plane:
                continue
            axis = surface.Plane().Axis().Direction()
            # A left-handed plane has its normal the other way round.
            sign = 1 if surface.Plane().Direct() else -1
            sign *= -1 if face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED else 1
            normal = [sign * v for v in (axis.X(), axis.Y(), axis.Z())]
            if sum(a * b for a, b in zip(normal, wanted, strict=True)) > 0.9999:
                return None
    if nearest is None or nearest > ON_SURFACE:
        return f"{anchor['name']} is not on the surface of {anchor['part']}"
    return f"{anchor['name']} is on {anchor['part']}, but no flat face there has this normal"


def glb(title, bodies, anchors, envelope):
    """`bodies` maps a name to its solids, `envelope` is the exact box around all of them in mm."""
    binary = bytearray()
    views, accessors, meshes, nodes = [], [], [], []

    def store(data, target, **accessor):
        views.append(
            {"buffer": 0, "byteOffset": len(binary), "byteLength": len(data), "target": target}
        )
        accessors.append({"bufferView": len(views) - 1, "byteOffset": 0, **accessor})
        binary.extend(data)
        return len(accessors) - 1

    for name, shapes in sorted(bodies.items()):
        index, corners = {}, []
        for shape in shapes:
            for triangle in triangles(shape):
                keys = [index.setdefault(single(p), len(index)) for p in triangle]
                if len(set(keys)) == 3:
                    corners += keys
        points = list(index)
        positions = store(
            b"".join(struct.pack("<3f", *p) for p in points),
            34962,
            componentType=5126,
            count=len(points),
            type="VEC3",
            min=[min(p[i] for p in points) for i in range(3)],
            max=[max(p[i] for p in points) for i in range(3)],
        )
        indices = store(
            struct.pack(f"<{len(corners)}I", *corners),
            34963,
            componentType=5125,
            count=len(corners),
            type="SCALAR",
        )
        meshes.append(
            {
                "name": name,
                "primitives": [{"attributes": {"POSITION": positions}, "indices": indices}],
            }
        )
        nodes.append({"name": name, "mesh": len(meshes) - 1, "extras": {"kind": "collider"}})
    for anchor in anchors:
        x, y, z = anchor["normal"]
        length = (x * x + y * y + z * z) ** 0.5
        normal = convert([1000 * v / length for v in (x, y, z)])
        nodes.append(
            {
                "name": anchor["name"],
                "translation": list(convert(anchor["at"])),
                "extras": {"kind": "anchor", "part": anchor["part"], "normal": list(normal)},
            }
        )
    low, high = envelope
    exact = [convert((low[0], high[1], low[2])), convert((high[0], low[1], high[2]))]
    document = {
        "asset": {
            "version": "2.0",
            "generator": "morphe",
            "extras": {
                "schema": "morphe.colliders-v1",
                "title": title,
                "unit": "m",
                "frame": "(x, z, -y) / 1000 of the board's frame in mm",
                "tolerance_m": TOLERANCE / 1000,
                "envelope_m": {"min": list(exact[0]), "max": list(exact[1])},
            },
        },
        "scene": 0,
        "scenes": [{"name": title, "nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "meshes": meshes,
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    text += b" " * (-len(text) % 4)  # positions and indices are multiples of 4 already
    return b"".join(
        [
            struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(text) + 8 + len(binary)),
            struct.pack("<I4s", len(text), b"JSON"),
            text,
            struct.pack("<I4s", len(binary), b"BIN\0"),
            bytes(binary),
        ]
    )
