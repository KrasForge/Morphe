"""Boards for comparing routers. Needs KiCad's own Python (`pcbnew`), not the project's.

    /usr/bin/python3 research/routing/boards.py build DIRECTORY
    /usr/bin/python3 research/routing/boards.py routes BOARD ROUTES.json OUTPUT
    /usr/bin/python3 research/routing/boards.py dsn BOARD OUTPUT.dsn
    /usr/bin/python3 research/routing/boards.py ses BOARD SESSION.ses OUTPUT

Synthetic parts: pads only, no real product. Placement and rules are the same for every router.
"""

import json
import sys
from pathlib import Path

import pcbnew

MM = pcbnew.FromMM
GND = "GND"

# Width of tracks by class, and the nets in it. Everything else is 0.2 mm wide.
WIDTHS = {"Power": 0.8, "Switch": 0.8}
CLASSES = {"VIN": "Power", "VOUT": "Power", "VCC": "Power", "SW": "Switch"}

SMALL = (0.9, 0.6)
CHIP = (1.0, 1.2)


def ic(*pins):
    """Pins as (number, side, row, net): two columns, 1.27 mm apart."""
    return [(n, 2.2 if side == "r" else -2.2, row * 1.27, SMALL, net) for n, side, row, net in pins]


def chip(one, two):
    return [("1", -1, 0, CHIP, one), ("2", 1, 0, CHIP, two)]


def fine(*nets, pitch=0.65, x=0.0):
    first = -(len(nets) - 1) / 2
    return [(str(n + 1), x, (first + n) * pitch, (1.0, 0.35), net) for n, net in enumerate(nets)]


# name: size, parts (reference: x, y, angle, pads), holes (x, y, diameter)
# fmt: off
BOARDS = {
    "clock": (
        (40, 30),
        {
            "U1": (8, 15, 0, ic(("1", "r", 0, "CLK"), ("2", "l", 1, GND), ("3", "l", -1, "VCC"), ("4", "r", 1, "D0"), ("5", "r", 2, "D1"))),  # noqa: E501
            "U2": (33, 6, 0, ic(("1", "l", 0, "CLK"), ("2", "r", 0, GND), ("3", "r", 1, "VCC"))),
            "U3": (33, 15, 0, ic(("1", "l", 0, "CLK"), ("2", "r", 0, GND), ("3", "r", 1, "VCC"), ("4", "l", 1, "D0"), ("5", "l", 2, "D1"))),  # noqa: E501
            "U4": (33, 25, 0, ic(("1", "l", 0, "CLK"), ("2", "r", 0, GND), ("3", "r", 1, "VCC"))),
            "J1": (4, 25, 0, chip("VCC", GND)),
        },
        [(20, 15, 4.0)],
    ),
    "analog": (
        (40, 30),
        {
            "J1": (5, 8, 0, fine("AIN", GND, pitch=1.27)),
            "U1": (33, 12, 0, ic(("1", "l", 0, "AIN"), ("2", "l", 1, GND), ("3", "r", 0, "AOUT"), ("4", "r", 1, "VCC"))),  # noqa: E501
            "J2": (5, 20, 0, fine("PWM1", "PWM2", "PWM3", pitch=1.27)),
            "U2": (33, 5, 0, ic(("1", "l", -1, "PWM1"), ("2", "l", 0, "PWM2"), ("3", "l", 1, "PWM3"), ("4", "r", 0, GND))),  # noqa: E501
            "J3": (34, 24, 0, fine("AOUT", "VCC", GND, pitch=1.27)),
        },
        [(19, 14, 3.2)],
    ),
    "buck": (
        (32, 26),
        {
            "U1": (13, 12, 0, ic(("1", "l", -1, "VIN"), ("2", "l", 0, GND), ("3", "l", 1, "VIN"), ("4", "r", -1, "SW"), ("5", "r", 1, "FB"))),  # noqa: E501
            "C1": (7, 9, 90, chip(GND, "VIN")),
            "L1": (21, 9, 0, [("1", -2, 0, (1.6, 2.4), "SW"), ("2", 2, 0, (1.6, 2.4), "VOUT")]),
            "C2": (26, 13, 90, chip(GND, "VOUT")),
            "R1": (20, 17, 0, chip("FB", "VOUT")),
            "R2": (15, 18, 0, chip(GND, "FB")),
            "J1": (4, 19, 0, fine("VIN", GND, pitch=2.0)),
            "J2": (28, 21, 0, fine("VOUT", GND, pitch=2.0)),
        },
        [],
    ),
    "pair": (
        (42, 24),
        {
            "J1": (4, 12, 0, fine(GND, "DP", "DN", GND)),
            "U1": (37, 12, 0, fine(GND, "DP", "DN", GND)),
            "J2": (14, 4, 0, fine("S1", "S2", pitch=1.27)),
            "U2": (28, 20, 0, fine("S1", "S2", pitch=1.27)),
        },
        [(20, 12, 3.2)],
    ),
}
# fmt: on


def point(x, y):
    return pcbnew.VECTOR2I(MM(x), MM(y))


def build(name: str, path: Path) -> None:
    (width, depth), parts, holes = BOARDS[name]
    board = pcbnew.NewBoard(str(path))
    settings = board.GetDesignSettings()
    settings.m_TrackMinWidth = MM(0.2)
    classes = settings.m_NetSettings
    default = classes.GetDefaultNetclass()
    default.SetClearance(MM(0.2))
    default.SetTrackWidth(MM(0.2))
    default.SetViaDiameter(MM(0.6))
    default.SetViaDrill(MM(0.3))
    for title, value in WIDTHS.items():
        made = pcbnew.NETCLASS(title)
        made.SetClearance(MM(0.2))
        made.SetTrackWidth(MM(value))
        made.SetViaDiameter(MM(0.6))
        made.SetViaDrill(MM(0.3))
        classes.SetNetclass(title, made)
    for net, title in CLASSES.items():
        classes.SetNetclassPatternAssignment(net, title)
    nets = {}
    for net in sorted({p[4] for part in parts.values() for p in part[3]}):
        nets[net] = pcbnew.NETINFO_ITEM(board, net)
        board.Add(nets[net])
    edge = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_RECT)
    edge.SetStart(point(0, 0))
    edge.SetEnd(point(width, depth))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(MM(0.1))
    board.Add(edge)
    for reference, (x, y, angle, pads) in parts.items():
        footprint = pcbnew.FOOTPRINT(board)
        footprint.SetReference(reference)
        footprint.Reference().SetVisible(False)
        footprint.SetFPID(pcbnew.LIB_ID("Bench", f"{name}_{reference}"))
        board.Add(footprint)
        for number, dx, dy, (w, h), net in pads:
            pad = pcbnew.PAD(footprint)
            pad.SetNumber(number)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pcbnew.PAD.SMDMask())
            pad.SetSize(pcbnew.VECTOR2I(MM(w), MM(h)))
            pad.SetPosition(point(dx, dy))
            pad.SetNet(nets[net])
            footprint.Add(pad)
        footprint.SetPosition(point(x, y))
        footprint.SetOrientationDegrees(angle)
    for number, (x, y, diameter) in enumerate(holes, start=1):
        footprint = pcbnew.FOOTPRINT(board)
        footprint.SetReference(f"H{number}")
        footprint.Reference().SetVisible(False)
        footprint.SetFPID(pcbnew.LIB_ID("Bench", "Hole"))
        board.Add(footprint)
        pad = pcbnew.PAD(footprint)
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
        pad.SetLayerSet(pcbnew.PAD.UnplatedHoleMask())
        pad.SetSize(pcbnew.VECTOR2I(MM(diameter), MM(diameter)))
        pad.SetDrillSize(pcbnew.VECTOR2I(MM(diameter), MM(diameter)))
        footprint.Add(pad)
        footprint.SetPosition(point(x, y))
    zone = pcbnew.ZONE(board)
    zone.SetLayer(pcbnew.B_Cu)
    zone.SetNet(nets[GND])
    zone.SetLocalClearance(MM(0.25))
    zone.SetMinThickness(MM(0.25))
    corners = pcbnew.SHAPE_POLY_SET()
    corners.NewOutline()
    for x, y in ((0.5, 0.5), (width - 0.5, 0.5), (width - 0.5, depth - 0.5), (0.5, depth - 0.5)):
        corners.Append(MM(x), MM(y))
    zone.SetOutline(corners)
    board.Add(zone)
    save(board, path)


def save(board, path: Path) -> None:
    board.BuildConnectivity()
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(str(path), board)


def add_routes(source: Path, routes: Path, output: Path) -> None:
    """Routes: list of {net, layer, width?, points} and {net, via: [x, y]}. They are locked."""
    board = pcbnew.LoadBoard(str(source))
    layers = {"F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu}
    for route in json.loads(routes.read_text()):
        net = board.FindNet(route["net"])
        if net is None:
            raise SystemExit(f"No net {route['net']}")
        if "via" in route:
            via = pcbnew.PCB_VIA(board)
            via.SetPosition(point(*route["via"]))
            via.SetWidth(MM(0.6))
            via.SetDrill(MM(0.3))
            via.SetNet(net)
            via.SetLocked(True)
            board.Add(via)
            continue
        width = route.get("width", WIDTHS.get(CLASSES.get(route["net"], ""), 0.2))
        for a, b in zip(route["points"], route["points"][1:], strict=False):
            track = pcbnew.PCB_TRACK(board)
            track.SetStart(point(*a))
            track.SetEnd(point(*b))
            track.SetWidth(MM(width))
            track.SetLayer(layers[route["layer"]])
            track.SetNet(net)
            track.SetLocked(True)
            board.Add(track)
    save(board, output)


def main() -> None:
    command, *paths = sys.argv[1:]
    paths = [Path(p) for p in paths]
    if command == "build":
        for name in BOARDS:
            (paths[0] / name).mkdir(parents=True, exist_ok=True)
            build(name, paths[0] / name / f"{name}.kicad_pcb")
    elif command == "routes":
        add_routes(*paths)
    elif command == "dsn":
        if not pcbnew.ExportSpecctraDSN(pcbnew.LoadBoard(str(paths[0])), str(paths[1])):
            raise SystemExit("No DSN written")
    elif command == "ses":
        board = pcbnew.LoadBoard(str(paths[0]))
        if not pcbnew.ImportSpecctraSES(board, str(paths[1])):
            raise SystemExit("Session not read")
        save(board, paths[2])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
