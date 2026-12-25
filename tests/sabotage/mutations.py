"""Ways to break the reference node. Each one names the check that has to notice it."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Mutation:
    name: str
    file: str
    old: str
    new: str
    check: str  # check_id of a result that has to fail
    finding: str  # part of the name or the message of a failed result

    def apply(self, root) -> None:
        path = root / self.file
        text = path.read_text()
        if self.old not in text:
            raise AssertionError(f"{self.name}: the reference node no longer contains {self.old!r}")
        path.write_text(text.replace(self.old, self.new, 1))


CAD, BOARD, SHEET, MANIFEST = (
    "cad/enclosure.py",
    "node.kicad_pcb",
    "node.kicad_sch",
    "morphe.toml",
)
PINS = "fpga/node.lpf"
RATINGS = "engineering/ratings.toml"
LID_END = "HEADROOM + wall, align=LOW)\n    return body"

MUTATIONS = (
    Mutation(
        "non_manifold_lid",
        CAD,
        LID_END,
        LID_END.replace(
            "return body",
            "size = outside(wall, gap)\n"
            "    corner = Pos(CENTER[0] + size[0] / 2 + 2, CENTER[1] + size[1] / 2 + 2, top)\n"
            "    return body + corner * Box(4, 4, wall, align=LOW)",
        ),
        "cad.geometry.lid",
        "Edge shared by 4 faces",
    ),
    Mutation(
        "open_shell_lid",
        CAD,
        LID_END,
        LID_END.replace(
            "return body",
            "from build123d import Compound\n\n    return Compound(body.faces()[1:])",
        ),
        "cad.geometry.lid",
        "not watertight",
    ),
    Mutation(
        "thin_wall", MANIFEST, "wall = 2.0", "wall = 0.8", "cad.geometry.base", "at least 1.2 mm"
    ),
    Mutation(
        "floating_boss",
        CAD,
        LID_END,
        LID_END.replace("return body", "return body + Pos(0, 0, 40) * Box(5, 5, 5)"),
        "cad.geometry.lid",
        "2 solids instead of 1",
    ),
    Mutation(
        "broken_cad_code", CAD, "def lid(", "def cover(", "cad.geometry.lid", "could not be built"
    ),
    Mutation(
        "trace_too_close",
        BOARD,
        "(end 21.5 15.595)",
        "(end 21.5 16.4)",
        "pcb.drc",
        "clearance",
    ),
    Mutation(
        "cut_trace",
        BOARD,
        "(end 21.5 15.595)",
        "(end 19 15.595)",
        "pcb.drc",
        "unconnected_items",
    ),
    Mutation(
        "sheet_and_board_disagree",
        SHEET,
        '(global_label "TX"',
        '(global_label "RESET"',
        "pcb.drc",
        "net_conflict",
    ),
    Mutation(
        "open_pin",
        SHEET,
        "(no_connect ",
        "(junction ",
        "schematic.erc",
        "pin_not_connected",
    ),
    Mutation(
        "swapped_pinout",
        PINS,
        '"uart_tx" SITE "3";\nLOCATE COMP "uart_rx" SITE "4"',
        '"uart_tx" SITE "4";\nLOCATE COMP "uart_rx" SITE "3"',
        "fpga.pins.U1",
        "uart_tx is on pin 4, which the schematic connects to RX",
    ),
    Mutation(
        "wrong_pin_bank",
        PINS,
        '"uart_tx" SITE "3"',
        '"uart_tx" SITE "9"',
        "fpga.pins.U1",
        "uart_tx is on pin 9, which the schematic leaves open",
    ),
    Mutation(
        "wrong_bank_voltage",
        PINS,
        'PORT "sda" IO_TYPE=LVCMOS33',
        'PORT "sda" IO_TYPE=LVCMOS18',
        "fpga.pins.U1",
        "sda is LVCMOS18, but bank 1 is fed with 3.3 V",
    ),
    Mutation(
        "changed_data_sheet",
        "datasheets/synthetic-fpga16.md",
        "| LVCMOS18 | 1.8 V |",
        "| LVCMOS18 | 3.3 V |",
        "fpga.pins.U1",
        "Cited document has changed",
    ),
    Mutation(
        # The lid leaves 0.3 mm above C14, so 0.4 mm push it 0.095 mm
        # into the lid: KiCad seats bodies 0.005 mm low.
        "capacitor_hits_lid",
        BOARD,
        'CP_D6.3.step"\n\t\t\t(offset\n\t\t\t\t(xyz 0 0 0)',
        'CP_D6.3.step"\n\t\t\t(offset\n\t\t\t\t(xyz 0 0 0.4)',
        "assembly.interference.0",
        "C14 and lid overlap: collision_volume_mm3 = 2.96",
    ),
    Mutation(
        "support_too_high",
        CAD,
        "Cylinder(3.2, STANDOFF, align=LOW)\n",
        "Cylinder(3.2, STANDOFF, align=LOW)\n"
        "    body += Pos(33, -27, -STANDOFF) * Cylinder(3, STANDOFF + 0.2, align=LOW)\n",
        "assembly.interference.0",
        "board and base overlap",
    ),
    Mutation(
        "screw_too_long",
        MANIFEST,
        "length = 16.0",
        "length = 17.0",
        "assembly.interference.0",
        "base and screw#1 overlap",
    ),
    Mutation(
        "no_room_for_the_plug",
        MANIFEST,
        "high_mm = [-2, -11.2, 8.6]",
        "high_mm = [-2, -10.2, 8.6]",
        "assembly.interference.0",
        "base and cable overlap",
    ),
    Mutation(
        "component_without_model",
        BOARD,
        "models/FPGA_SO16.step",
        "models/missing.step",
        "assembly.interference",
        "No STEP file for the 3D model",
    ),
    Mutation(
        "bare_yield_strength",
        RATINGS,
        "yield_mpa = {",
        "yield_mpa = 40 # {",
        "bom.ratings",
        "40 is a bare value: cite the document",
    ),
    Mutation(
        "bare_voltage_rating",
        RATINGS,
        "voltage_v = { value = 10,",
        "voltage_v = 10 # {",
        "bom.ratings",
        "10 is a bare value: cite the document",
    ),
    Mutation(
        "bare_derating_ratio",
        RATINGS,
        "voltage = { value = 0.95,",
        "voltage = 0.95 # {",
        "bom.ratings",
        "0.95 is a bare value: cite the document",
    ),
    Mutation(
        "rating_the_quote_does_not_state",
        RATINGS,
        "voltage_v = { value = 3.6,",
        "voltage_v = { value = 6.3,",
        "bom.ratings",
        "does not state 6.3",
    ),
    Mutation(
        "quote_the_document_does_not_have",
        RATINGS,
        'quote = "SYNTHETIC-47U: rated 10 V"',
        'quote = "SYNTHETIC-47U: up to 10 V"',
        "bom.ratings",
        "does not say",
    ),
    Mutation(
        "overvoltage",
        MANIFEST,
        '"+3V3" = 3.3',
        '"+3V3" = 9.7',
        "bom.derating",
        "C14 sees 9.7 V, 9.5 V allowed of 10 V",
    ),
    Mutation(
        "too_hot",
        RATINGS,
        "U1 = { power_w = 0.1",
        "U1 = { power_w = 0.7",
        "bom.derating",
        "U1 sees 82 degrees C, 75 degrees C allowed of 85",
    ),
    Mutation(
        "pads_do_not_match_the_symbol",
        BOARD,
        '(pad "3" smd rect\n\t\t\t(at 2 0.635)',
        '(pad "5" smd rect\n\t\t\t(at 2 0.635)',
        "bom.pins",
        "U2 has 4 pins and 4 pads, pins without a partner: 3, pads without a partner: 5",
    ),
    Mutation(
        "no_part_number",
        SHEET,
        '(property "MPN" "SYNTHETIC-47U"',
        '(property "MPN" ""',
        "bom.integrity",
        "Missing/ambiguous MPN: C14",
    ),
)
