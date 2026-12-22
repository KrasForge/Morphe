"""Line drawings of an assembly as SVG, by OpenCASCADE's hidden-line removal.

Runs inside `interference_worker.py`. It needs no display and no OpenGL. The same shapes give the
same bytes: coordinates are rounded to 0.01 mm and the lines are sorted.
"""

from xml.sax.saxutils import escape

from nanocct import TopoDS
from nanocct.BRepAdaptor import BRepAdaptor_Curve
from nanocct.BRepAlgoAPI import BRepAlgoAPI_Common
from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeFace
from nanocct.BRepLib import BRepLib
from nanocct.BRepTools import BRepTools_WireExplorer
from nanocct.GCPnts import GCPnts_QuasiUniformDeflection
from nanocct.GeomAbs import GeomAbs_CurveType
from nanocct.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt
from nanocct.HLRAlgo import HLRAlgo_Projector
from nanocct.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from nanocct.TopAbs import TopAbs_Orientation, TopAbs_ShapeEnum
from nanocct.TopExp import TopExp_Explorer

DEFLECTION = 0.02  # mm between a curve and its polyline
MARGIN = 6.0
# View: direction to the viewer, direction to the right.
VIEWS = {
    "front": ((0, -1, 0), (1, 0, 0)),
    "top": ((0, 0, 1), (1, 0, 0)),
    "right": ((1, 0, 0), (0, 1, 0)),
    "iso": ((1, -1, 1), (1, 1, 0)),
}
SECTIONS = {"x": VIEWS["right"], "y": VIEWS["front"], "z": VIEWS["top"]}
STYLE = """
.t{font:3px sans-serif;fill:#333}
path{fill:none;stroke-width:.2;stroke-linejoin:round}
.h{stroke-width:.1;stroke-dasharray:.8 .6;opacity:.6}
.part{stroke:#1f4e8c}.board{stroke:#1b7a3d}.component{stroke:#555}.hardware{stroke:#7a4fa3}
.keepout{stroke:#c77700;stroke-dasharray:1.5 1}.collision{stroke:#d00000;stroke-width:.4}
.cut .part{fill:#c9daf0}.cut .board{fill:#bfe3c9}.cut .component{fill:#ddd}
.cut .hardware{fill:#e0d3ec}.cut .collision{fill:#d00000}
""".strip().replace("\n", "")


def edges_of(shape):
    explorer = TopExp_Explorer(shape, TopAbs_ShapeEnum.TopAbs_EDGE)
    while explorer.More():
        yield TopoDS.Edge(explorer.Current())
        explorer.Next()


def number(value):
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in {"-0", ""} else text


def points_of(edge):
    curve = BRepAdaptor_Curve(edge)
    first, last = curve.FirstParameter(), curve.LastParameter()
    if curve.GetType() == GeomAbs_CurveType.GeomAbs_Line:
        return [curve.Value(first), curve.Value(last)]
    sampled = GCPnts_QuasiUniformDeflection(curve, DEFLECTION, first, last)
    if not sampled.IsDone():
        raise ValueError("A curve could not be drawn")
    return [sampled.Value(i) for i in range(1, sampled.NbPoints() + 1)]


def path(points, close=False):
    """Relative coordinates, which are shorter. Steps add up in 0.01 mm without drifting."""
    grid = []
    for x, y in points:
        point = (round(x * 100), round(-y * 100))
        if not grid or point != grid[-1]:
            grid.append(point)
    if len(grid) < 2:
        return ""
    if close and grid[0] == grid[-1]:
        grid.pop()
    x, y = grid[0]
    text = f"M{number(x / 100)} {number(y / 100)}l"
    steps = []
    for u, v in grid[1:]:
        steps.append(f"{number((u - x) / 100)} {number((v - y) / 100)}")
        x, y = u, v
    return text + " ".join(steps) + ("z" if close else "")


class Sheet:
    def __init__(self, title):
        self.title, self.layers, self.low, self.high = title, [], None, None

    def grow(self, points):
        for x, y in points:
            self.low = (x, y) if not self.low else (min(self.low[0], x), min(self.low[1], y))
            self.high = (x, y) if not self.high else (max(self.high[0], x), max(self.high[1], y))

    def add(self, css, name, paths):
        """One path element per body; its title shows in a browser and names it for a reader."""
        data = "".join(sorted({p for p in paths if p}))
        if data:
            label = f"<title>{escape(name)}</title>"
            self.layers.append(f'<path class="{css}" d="{data}">{label}</path>')

    def svg(self, cut):
        if self.low is None:
            raise ValueError("Nothing to draw")
        x, y = self.low[0] - MARGIN, -self.high[1] - MARGIN
        width = max(self.high[0] - self.low[0] + 2 * MARGIN, 1.8 * len(self.title) + 4)
        height = self.high[1] - self.low[1] + 2 * MARGIN + 5
        size = f"{number(width)} {number(height)}"
        group = '<g class="cut">' if cut else "<g>"
        return "\n".join(
            [
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{number(x)} {number(y)} {size}" '
                f'width="{number(width)}mm" height="{number(height)}mm">',
                f"<style>{STYLE}</style>",
                f'<rect x="{number(x)}" y="{number(y)}" width="100%" height="100%" fill="#fff"/>',
                group,
                *self.layers,
                "</g>",
                f'<text class="t" x="{number(x + 2)}" y="{number(y + height - 2)}">'
                f"{escape(self.title)}</text>",
                "</svg>\n",
            ]
        )


def frame(direction, right, at=(0, 0, 0)):
    return gp_Ax2(gp_Pnt(*at), gp_Dir(*direction), gp_Dir(*right))


def outline(shapes, axes, *, hidden):
    """Visible and hidden lines of each shape, where the shapes hide each other."""
    algo = HLRBRep_Algo()
    for shape in shapes:
        algo.Add(shape)
    algo.Projector(HLRAlgo_Projector(axes))
    algo.Update()
    algo.Hide()
    result = HLRBRep_HLRToShape(algo)
    for shape in shapes:
        kinds = [(False, result.VCompound), (False, result.OutLineVCompound)]
        if hidden:
            kinds += [(True, result.HCompound), (True, result.OutLineHCompound)]
        for is_hidden, compound in kinds:
            lines = compound(shape)
            if lines is None or lines.IsNull():
                continue
            BRepLib.BuildCurves3d_s(lines)
            for edge in edges_of(lines):
                yield shape, is_hidden, [(p.X(), p.Y()) for p in points_of(edge)]


def draw_view(title, name, bodies, collisions):
    """`bodies` are (name, group, shape). Keep-outs and collisions lie on top and hide nothing."""
    sheet = Sheet(f"{title}, {name}")
    axes = frame(*VIEWS[name])
    solid = [b for b in bodies if b[1] != "keepout"]
    drawn = {}
    for shape, is_hidden, points in outline([b[2] for b in solid], axes, hidden=True):
        index = next(i for i, b in enumerate(solid) if b[2].IsSame(shape))
        sheet.grow(points)
        drawn.setdefault((not is_hidden, index), []).append(path(points))
    for (visible, index), paths in sorted(drawn.items()):
        body, group, _ = solid[index]
        sheet.add(group if visible else f"{group} h", body, paths)
    extra = [b for b in bodies if b[1] == "keepout"]
    extra += [(f"{a} and {b}", "collision", shape) for a, b, shape in collisions]
    for body, group, shape in extra:
        lines = [points for _, _, points in outline([shape], axes, hidden=False)]
        for points in lines:
            sheet.grow(points)
        sheet.add(group, body, [path(points) for points in lines])
    return sheet.svg(cut=False)


def rings(face, axes):
    """Closed outlines of a flat face in the coordinates of the drawing."""
    origin, right, up = axes.Location(), axes.XDirection(), axes.YDirection()

    def flat(p):
        v = (p.X() - origin.X(), p.Y() - origin.Y(), p.Z() - origin.Z())
        return tuple(
            sum(a * b for a, b in zip(v, (d.X(), d.Y(), d.Z()), strict=True)) for d in (right, up)
        )

    wires = TopExp_Explorer(face, TopAbs_ShapeEnum.TopAbs_WIRE)
    while wires.More():
        ring = []
        explorer = BRepTools_WireExplorer(TopoDS.Wire(wires.Current()))
        while explorer.More():
            edge = explorer.Current()
            points = [flat(p) for p in points_of(edge)]
            if edge.Orientation() == TopAbs_Orientation.TopAbs_REVERSED:
                points.reverse()
            ring += points
            explorer.Next()
        yield ring
        wires.Next()


def draw_section(title, axis, at, bodies, collisions):
    position = tuple(at if a == axis else 0 for a in "xyz")
    sheet = Sheet(f"{title}, section at {axis} = {number(at)} mm")
    axes = frame(*SECTIONS[axis], position)
    plane = BRepBuilderAPI_MakeFace(
        gp_Pln(axes.Location(), axes.Direction()), -1e4, 1e4, -1e4, 1e4
    ).Face()
    order = ["part", "board", "component", "hardware", "keepout"]
    layers = sorted(bodies, key=lambda b: order.index(b[1]))
    layers += [(f"{a} and {b}", "collision", shape) for a, b, shape in collisions]
    for name, group, shape in layers:
        common = BRepAlgoAPI_Common(shape, plane)
        common.Build()
        if not common.IsDone() or common.HasErrors():
            raise ValueError(f"{name} could not be cut")
        explorer = TopExp_Explorer(common.Shape(), TopAbs_ShapeEnum.TopAbs_FACE)
        faces = []
        while explorer.More():
            loops = list(rings(explorer.Current(), axes))
            for loop in loops:
                sheet.grow(loop)
            # The rings of one face stay together, so that its holes stay holes.
            faces.append("".join(sorted(path(loop, close=True) for loop in loops)))
            explorer.Next()
        sheet.add(f'{group}" fill-rule="evenodd', name, faces)
    return sheet.svg(cut=True)
