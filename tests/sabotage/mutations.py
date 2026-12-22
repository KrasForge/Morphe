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
)
