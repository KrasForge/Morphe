"""Draws the KiCad project of the reference node. Needs KiCad's own Python (`pcbnew`).

    python3 tools/make_board.py

The files it writes are committed. Run it again only to change the design.
"""

import json
import re
import uuid
from pathlib import Path

import pcbnew

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT.parent / "populated-fixture"
NAMES = uuid.UUID("6a5d2c1e-5f0f-4f0e-9d53-2d8a4d1f7c11")
WIDTH, DEPTH = 50.0, 35.0
SCRATCH = pcbnew.BOARD()  # Parent of the library footprints; has to outlive them.
P3V3, GND, SDA, SCL, TX, RX = "+3V3", "GND", "SDA", "SCL", "TX", "RX"


def uid(*parts):
    return str(uuid.uuid5(NAMES, "/".join(map(str, parts))))


# Pins of the symbols: number, name, type, net per placed part.
FPGA = [
    ("1", "VCCIO0", "power_in"), ("2", "GND", "power_in"), ("3", "IO0_1", "bidirectional"),
    ("4", "IO0_2", "bidirectional"), ("5", "IO0_3", "bidirectional"),
    ("6", "IO0_4", "bidirectional"), ("7", "GND", "power_in"), ("8", "IO0_5", "bidirectional"),
    ("9", "IO1_1", "bidirectional"), ("10", "IO1_2", "bidirectional"),
    ("11", "IO1_3", "bidirectional"), ("12", "IO1_4", "bidirectional"),
    ("13", "IO1_5", "bidirectional"), ("14", "IO1_6", "bidirectional"),
    ("15", "GND", "power_in"), ("16", "VCCIO1", "power_in"),
]  # fmt: skip
SENSOR = [
    ("1", "SDA", "bidirectional"), ("2", "SCL", "input"),
    ("3", "GND", "power_in"), ("4", "VDD", "power_in"),
]  # fmt: skip
TWO = [("1", "1", "passive"), ("2", "2", "passive")]
FOUR = [(str(n), str(n), "passive") for n in range(1, 5)]
SYMBOLS = {"FPGA16": FPGA, "SENSOR": SENSOR, "C": TWO, "R": TWO, "CONN4": FOUR}

# Reference: symbol, footprint, value, part number, position on the board, nets by pin.
PARTS = {
    "U1": ("FPGA16", "FPGA_SO16", "FPGA16", "SYNTHETIC-FPGA16", (25, 17.5),
           {"1": P3V3, "2": GND, "3": TX, "4": RX, "7": GND, "12": SCL, "13": SDA, "15": GND,
            "16": P3V3}),
    "U2": ("SENSOR", "Sensor_4", "TEMP", "SYNTHETIC-TEMP", (40, 17.5),
           {"1": SDA, "2": SCL, "3": GND, "4": P3V3}),
    "J1": ("CONN4", "Conn_1x04_RA", "HOST", "SYNTHETIC-CONN4", (7, 17.5),
           {"1": P3V3, "2": GND, "3": TX, "4": RX}),
    "C1": ("C", "Passive_0805", "100n", "SYNTHETIC-100N", (25, 9), {"1": P3V3, "2": GND}),
    "C2": ("C", "Passive_0805", "100n", "SYNTHETIC-100N", (34, 9), {"1": P3V3, "2": GND}),
    "C14": ("C", "CP_D6.3", "47u", "SYNTHETIC-47U", (16, 5), {"1": P3V3, "2": GND}),
    "R1": ("R", "Passive_0805", "4k7", "SYNTHETIC-4K7", (36, 9), {"1": P3V3, "2": SDA}),
    "R2": ("R", "Passive_0805", "4k7", "SYNTHETIC-4K7", (33, 21), {"1": SCL, "2": P3V3}),
}  # fmt: skip

# Pads: number, x, y, width, height, drill (None: surface mount).
FOOTPRINTS = {
    "FPGA_SO16": ([(str(n + 1), -3.5, -4.445 + 1.27 * n, 1.6, 0.6, None) for n in range(8)]
                  + [(str(n + 9), 3.5, 4.445 - 1.27 * n, 1.6, 0.6, None) for n in range(8)],
                  (-4.6, -5.5, 4.6, 5.5)),
    "Sensor_4": ([("1", -2, -0.635, 1.2, 0.6, None), ("2", -2, 0.635, 1.2, 0.6, None),
                  ("3", 2, 0.635, 1.2, 0.6, None), ("4", 2, -0.635, 1.2, 0.6, None)],
                 (-2.85, -1.75, 2.85, 1.75)),
    "Passive_0805": ([("1", 0, -1, 1.25, 1.0, None), ("2", 0, 1, 1.25, 1.0, None)],
                     (-0.85, -1.75, 0.85, 1.75)),
    "CP_D6.3": ([("1", -1.25, 0, 1.6, 1.6, 0.8), ("2", 1.25, 0, 1.6, 1.6, 0.8)],
                (-3.4, -3.4, 3.4, 3.4)),
    "Conn_1x04_RA": ([(str(n + 1), 0, -3.81 + 2.54 * n, 1.7, 1.7, 1.0) for n in range(4)],
                     (-9.1, -6.5, 1.1, 6.5)),
}  # fmt: skip
HOLES = [(3.5, 3.5), (46.5, 3.5), (3.5, 31.5), (46.5, 31.5)]

TRACKS = [
    (P3V3, 0.4, [(7, 13.69), (7.635, 13.055), (21.5, 13.055)]),
    (P3V3, 0.4, [(14.75, 13.055), (14.75, 5)]),
    (P3V3, 0.4, [(14.75, 8), (44, 8), (44, 24), (33, 24), (33, 22)]),
    (P3V3, 0.4, [(28.5, 13.055), (31.5, 13.055), (31.5, 8)]),
    (P3V3, 0.4, [(42, 16.865), (44, 16.865)]),
    (TX, 0.25, [(7, 18.77), (14, 18.77), (17.175, 15.595), (21.5, 15.595)]),
    (RX, 0.25, [(7, 21.31), (14.5, 21.31), (18.945, 16.865), (21.5, 16.865)]),
    (SDA, 0.25, [(28.5, 16.865), (38, 16.865)]),
    (SDA, 0.25, [(36, 10), (36, 16.865)]),
    (SCL, 0.25, [(28.5, 18.135), (38, 18.135)]),
    (SCL, 0.25, [(33, 20), (33, 18.135)]),
]
VIAS = [  # ground vias and the pad each one serves
    ((19.6, 14.325), (21.5, 14.325)), ((19.6, 20.675), (21.5, 20.675)),
    ((30.2, 14.325), (28.5, 14.325)), ((25, 11.3), (25, 10)), ((34, 11.3), (34, 10)),
    ((42, 19.6), (42, 18.135)),
]  # fmt: skip


def mm(x, y):
    return pcbnew.VECTOR2I_MM(float(x), float(y))


def footprint(name):
    pads, (x0, y0, x1, y1) = FOOTPRINTS[name]
    item = pcbnew.FOOTPRINT(SCRATCH)
    item.SetFPID(pcbnew.LIB_ID("Node", name))
    through = any(p[5] for p in pads)
    item.SetAttributes(pcbnew.FP_THROUGH_HOLE if through else pcbnew.FP_SMD)
    for number, x, y, w, h, drill in pads:
        pad = pcbnew.PAD(item)
        pad.SetNumber(number)
        pad.SetSize(mm(w, h))
        if drill:
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT if number == "1" else pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetDrillSize(mm(drill, drill))
            pad.SetLayerSet(pad.PTHMask())
        else:
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetLayerSet(pad.SMDMask())
        item.Add(pad)
        pad.SetFPRelativePosition(mm(x, y))
    outline(item, x0, y0, x1, y1)
    model = pcbnew.FP_3DMODEL()
    model.m_Filename = "${KIPRJMOD}/models/" + name + ".step"
    item.Models().push_back(model)
    return item


def outline(item, x0, y0, x1, y1):
    for layer, width in ((pcbnew.F_CrtYd, 0.05), (pcbnew.F_Fab, 0.1)):
        shape = pcbnew.PCB_SHAPE(item)
        shape.SetShape(pcbnew.SHAPE_T_RECT)
        shape.SetLayer(layer)
        shape.SetWidth(pcbnew.FromMM(width))
        item.Add(shape)
        shape.SetStart(mm(x0, y0))
        shape.SetEnd(mm(x1, y1))


def hole():
    item = pcbnew.FOOTPRINT(SCRATCH)
    item.SetFPID(pcbnew.LIB_ID("Node", "Hole_M3"))
    item.SetAttributes(
        pcbnew.FP_BOARD_ONLY | pcbnew.FP_EXCLUDE_FROM_BOM | pcbnew.FP_EXCLUDE_FROM_POS_FILES
    )
    pad = pcbnew.PAD(item)
    pad.SetAttribute(pcbnew.PAD_ATTRIB_NPTH)
    pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    pad.SetSize(mm(3.2, 3.2))
    pad.SetDrillSize(mm(3.2, 3.2))
    pad.SetLayerSet(pad.UnplatedHoleMask())
    item.Add(pad)
    outline(item, -3.2, -3.2, 3.2, 3.2)
    return item


def hide(item, value):
    item.SetValue(value)
    for field in item.GetFields():
        field.SetVisible(False)


def draw_board():
    path = str(ROOT / "node.kicad_pcb")
    board = pcbnew.NewBoard(path)
    board.SetCopperLayerCount(2)
    nets = {}
    connections = {net for part in PARTS.values() for net in part[5].values()}
    for reference, part in PARTS.items():
        for number, name, _ in SYMBOLS[part[0]]:
            if number not in part[5]:
                connections.add(f"unconnected-({reference}-{name}-Pad{number})")
    for name in sorted(connections):
        nets[name] = pcbnew.NETINFO_ITEM(board, name)
        board.Add(nets[name])
    library = str(ROOT / "Node.pretty")
    files = pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.KICAD_SEXP)
    for name in FOOTPRINTS:
        item = footprint(name)
        item.SetReference("REF**")
        hide(item, name)
        files.FootprintSave(library, item)
    item = hole()
    item.SetReference("REF**")
    hide(item, "Hole_M3")
    files.FootprintSave(library, item)

    def place(name, reference, value, position):
        placed = files.FootprintLoad(library, name)
        placed.SetFPID(pcbnew.LIB_ID("Node", name))
        board.Add(placed)
        placed.SetReference(reference)
        hide(placed, value)
        placed.SetPosition(mm(*position))
        return placed

    for reference, (symbol, name, value, mpn, position, wired) in PARTS.items():
        placed = place(name, reference, value, position)
        placed.SetPath(pcbnew.KIID_PATH("/" + uid("symbol", reference)))
        placed.SetField("MPN", mpn)
        placed.GetField("MPN").SetVisible(False)
        names = {number: pin for number, pin, _ in SYMBOLS[symbol]}
        for pad in placed.Pads():
            number = pad.GetNumber()
            free = f"unconnected-({reference}-{names[number]}-Pad{number})"
            pad.SetNet(nets[wired.get(number, free)])
    for index, position in enumerate(HOLES, 1):
        place("Hole_M3", f"H{index}", "Hole_M3", position)

    edge = pcbnew.PCB_SHAPE(board)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(pcbnew.FromMM(0.05))
    edge.SetStart(mm(0, 0))
    edge.SetEnd(mm(WIDTH, DEPTH))
    board.Add(edge)

    def track(net, width, start, end):
        item = pcbnew.PCB_TRACK(board)
        item.SetStart(mm(*start))
        item.SetEnd(mm(*end))
        item.SetWidth(pcbnew.FromMM(width))
        item.SetLayer(pcbnew.F_Cu)
        item.SetNet(nets[net])
        board.Add(item)

    for net, width, points in TRACKS:
        for start, end in zip(points, points[1:], strict=False):
            track(net, width, start, end)
    for position, pad in VIAS:
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(mm(*position))
        via.SetDrill(pcbnew.FromMM(0.3))
        via.SetWidth(pcbnew.FromMM(0.6))
        via.SetNet(nets[GND])
        board.Add(via)
        track(GND, 0.4, position, pad)
    zone = pcbnew.ZONE(board)
    zone.SetLayer(pcbnew.B_Cu)
    zone.SetNet(nets[GND])
    zone.SetLocalClearance(pcbnew.FromMM(0.3))
    zone.SetMinThickness(pcbnew.FromMM(0.25))
    corners = pcbnew.VECTOR_VECTOR2I()
    for x, y in ((0.6, 0.6), (WIDTH - 0.6, 0.6), (WIDTH - 0.6, DEPTH - 0.6), (0.6, DEPTH - 0.6)):
        corners.append(mm(x, y))
    zone.AddPolygon(corners)
    board.Add(zone)
    pcbnew.SaveBoard(path, board)


def fill_zones():
    """In a board read from the file: KiCad 10 crashes when it fills one that was never saved."""
    path = str(ROOT / "node.kicad_pcb")
    board = pcbnew.LoadBoard(path)
    board.BuildConnectivity()
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(path, board)


FONT = "(effects (font (size 1.27 1.27))"


def pin_places(pins):
    """Pins of the first half on the left, the others on the right, 2.54 mm apart."""
    half = (len(pins) + 1) // 2
    top = 2.54 * (half // 2)
    for index, pin in enumerate(pins):
        left = index < half
        yield pin, (-10.16 if left else 10.16), top - 2.54 * (index % half), 0 if left else 180


def symbol_text(name, prefix=""):
    if name == "FLAG":
        return (
            f'(symbol "{prefix}FLAG" (power) (pin_names (offset 0)) (in_bom no) (on_board no)\n'
            f'(property "Reference" "#FLG" (at 0 0 0) {FONT} (hide yes)))\n'
            f'(property "Value" "FLAG" (at 0 2.54 0) {FONT}))\n'
            f'(symbol "FLAG_1_1" (pin power_out line (at 0 0 90) (length 1.27) '
            f'(name "~" {FONT})) (number "1" {FONT})))))'
        )
    pins = SYMBOLS[name]
    height = 2.54 * ((len(pins) + 1) // 2 // 2 + 1)
    prefix_letter = {"FPGA16": "U", "SENSOR": "U", "CONN4": "J"}.get(name, name)
    lines = [
        f'(symbol "{prefix}{name}" (in_bom yes) (on_board yes)',
        f'(property "Reference" "{prefix_letter}" (at 0 {height + 1.27} 0) {FONT}))',
        f'(property "Value" "{name}" (at 0 {-height - 1.27} 0) {FONT}))',
        f'(symbol "{name}_0_1" (rectangle (start -7.62 {height}) (end 7.62 {-height}) '
        "(stroke (width 0.25) (type default)) (fill (type none))))",
        f'(symbol "{name}_1_1"',
    ]
    for (number, pin, kind), x, y, angle in pin_places(pins):
        lines.append(
            f"(pin {kind} line (at {x:g} {y:g} {angle}) (length 2.54) "
            f'(name "{pin}" {FONT})) (number "{number}" {FONT})))'
        )
    return "\n".join(lines) + "))"


def draw_schematic():
    root = uid("sheet")
    used = [*SYMBOLS, "FLAG"]
    text = [
        f'(kicad_sch (version 20250114) (generator "eeschema") (uuid "{root}") (paper "A3")',
        "(lib_symbols " + "\n".join(symbol_text(n, "Node:") for n in used) + ")",
    ]

    def label(net, x, y, angle, *key):
        side = "right" if angle == 180 else "left"
        text.append(
            f'(global_label "{net}" (shape bidirectional) (at {x:g} {y:g} {angle}) '
            f'{FONT} (justify {side})) (uuid "{uid("label", *key)}"))'
        )

    def instance(reference):
        return f'(instances (project "node" (path "/{root}" (reference "{reference}") (unit 1))))'

    for index, (reference, part) in enumerate(PARTS.items()):
        symbol, name, value, mpn, _, wired = part
        x, y = 63.5 + 76.2 * (index % 4), 63.5 + 76.2 * (index // 4)
        fields = [
            f'(property "Reference" "{reference}" (at {x:g} {y - 15.24:g} 0) {FONT}))',
            f'(property "Value" "{value}" (at {x:g} {y + 15.24:g} 0) {FONT}))',
            f'(property "Footprint" "Node:{name}" (at {x:g} {y:g} 0) {FONT} (hide yes)))',
            f'(property "MPN" "{mpn}" (at {x:g} {y:g} 0) {FONT} (hide yes)))',
        ]
        pins = []
        for (number, _, _), px, py, _ in pin_places(SYMBOLS[symbol]):
            pins.append(f'(pin "{number}" (uuid "{uid("pin", reference, number)}"))')
            at = (x + px, y - py)
            if number in wired:
                label(wired[number], *at, 180 if px < 0 else 0, reference, number)
            else:
                text.append(
                    f'(no_connect (at {at[0]:g} {at[1]:g}) (uuid "{uid("nc", reference, number)}"))'
                )
        text.append(
            f'(symbol (lib_id "Node:{symbol}") (at {x:g} {y:g} 0) (unit 1) (in_bom yes) '
            f'(on_board yes) (dnp no) (uuid "{uid("symbol", reference)}")\n'
            + "\n".join([*fields, *pins, instance(reference)])
            + ")"
        )
    for index, net in enumerate((P3V3, GND)):
        x, y, reference = 63.5 + 25.4 * index, 215.9, f"#FLG0{index + 1}"
        text.append(
            f'(symbol (lib_id "Node:FLAG") (at {x:g} {y:g} 0) (unit 1) (in_bom no) (on_board no) '
            f'(dnp no) (uuid "{uid("symbol", reference)}")\n'
            f'(property "Reference" "{reference}" (at {x:g} {y:g} 0) {FONT} (hide yes)))\n'
            f'(property "Value" "FLAG" (at {x:g} {y - 2.54:g} 0) {FONT}))\n'
            f'(pin "1" (uuid "{uid("pin", reference)}")) {instance(reference)})'
        )
        label(net, x, y, 0, reference)
    text.append('(sheet_instances (path "/" (page "1"))))')
    (ROOT / "node.kicad_sch").write_text("\n".join(text) + "\n")
    (ROOT / "Node.kicad_sym").write_text(
        '(kicad_symbol_lib (version 20241209) (generator "kicad_symbol_editor")\n'
        + "\n".join(symbol_text(n) for n in used)
        + ")\n"
    )


def write_project():
    settings = json.loads((FIXTURE / "board.kicad_pro").read_text())
    settings["meta"]["filename"] = "node.kicad_pro"
    settings["sheets"] = [[uid("sheet"), "Root"]]
    (ROOT / "node.kicad_pro").write_text(json.dumps(settings, indent=2) + "\n")
    for kind, uri in (("fp", "Node.pretty"), ("sym", "Node.kicad_sym")):
        table = (FIXTURE / f"{kind}-lib-table").read_text().replace("Fixture", "Node")
        assert uri in re.sub(r"\s", "", table)
        (ROOT / f"{kind}-lib-table").write_text(table)


if __name__ == "__main__":
    draw_schematic()
    draw_board()
    write_project()
    fill_zones()
    write_project()  # Again, because saving the board writes a project file of its own.
