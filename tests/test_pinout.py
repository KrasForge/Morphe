import json
from pathlib import Path

import pytest

from morphe.engineering.constraints import read_lpf, read_pcf, read_xdc
from morphe.engineering.fpga import FamilyRules
from morphe.engineering.pinout import compare_pins
from morphe.kicad.netlist import parse
from morphe.kicad.reports import Place, Violation, erc_scale

NODE = Path(__file__).parents[1] / "examples/reference-node"
RULES = FamilyRules.model_validate(json.loads((NODE / "fpga/device.json").read_text()))
WIRES = {
    "+3V3": ["U1.1", "U1.16", "J1.1"],
    "GND": ["U1.2", "U1.7", "U1.15", "J1.2"],
    "/TX": ["U1.3", "J1.3"],
    "LED_3": ["U1.9", "J1.4"],
    "unconnected-(U1-IO0_3-Pad5)": ["U1.5"],
}


def netlist(wires=WIRES, part="SYNTHETIC-FPGA16"):
    refs = sorted({end.split(".")[0] for ends in wires.values() for end in ends})
    comps = "".join(f'(comp (ref "{r}") (value "{part}"))' for r in refs)
    nets = "".join(
        f'(net (code "1") (name "{net}")'
        + "".join('(node (ref "{}") (pin "{}"))'.format(*end.split(".")) for end in ends)
        + ")"
        for net, ends in wires.items()
    )
    return parse(f'(export (version "E") (components {comps}) (nets {nets}))')


XDC = """
# comment
set_property -dict { PACKAGE_PIN 3 IOSTANDARD LVCMOS33 } [get_ports { tx }]; # to the host
set_property PACKAGE_PIN 9 [get_ports {led[3]}]
set_property IOSTANDARD LVCMOS33 [get_ports {led[3]}]
create_clock -period 10.0 [get_ports tx]
set_property CFGBVS VCCO [current_design]
"""
LPF = """
LOCATE COMP "tx" SITE "3"; // host
LOCATE COMP "led[3]" SITE "9";
IOBUF ALLPORTS IO_TYPE=LVCMOS33 PULLMODE=UP;
FREQUENCY PORT "tx" 100 MHZ;
BANK 0 VCCIO 3.3 V;
"""
PCF = "set_io -nowarn -pullup yes tx 3  # host\nset_io led[3] 9\nset_frequency tx 100\n"


def compare(constraints, wires=WIRES, **options):
    settings = {"rails": {"+3V3": 3.3}, "nets": {}, **options}
    return compare_pins(
        refdes="U1", constraints=constraints, rules=RULES, netlist=netlist(wires), **settings
    )


@pytest.mark.parametrize("read, text", [(read_xdc, XDC), (read_lpf, LPF), (read_pcf, PCF)])
def test_all_formats_agree_with_the_schematic(read, text):
    constraints = read(text)
    assert {p: c.pin for p, c in constraints.ports.items()} == {"tx": "3", "led[3]": "9"}
    result = compare(constraints, io_standard="LVCMOS33" if read is read_pcf else None)
    assert result.status == "PASS", result.message


def test_a_pcf_without_standard_does_not_pass():
    result = compare(read_pcf(PCF))
    assert result.status == "FAIL" and "tx has no I/O standard" in result.message


@pytest.mark.parametrize(
    "change, options, message",
    [
        (('SITE "9"', 'SITE "10"'), {}, "led[3] is on pin 10, which the schematic leaves open"),
        (('SITE "9"', 'SITE "3"'), {}, "Pin 3 is used by led[3] and tx"),
        (('SITE "9"', 'SITE "7"'), {}, "led[3] is on pin 7, which is no I/O pin"),
        (("VCCIO 3.3", "VCCIO 1.8"), {}, "Bank 0 is declared as 1.8 V and fed with 3.3 V"),
        (("BANK 0", "BANK 9"), {}, "The device has no bank 9"),
        (("LVCMOS33", "LVCMOS18"), {}, "tx is LVCMOS18, but bank 0 is fed with 3.3 V"),
        (("LVCMOS33", "SSTL15"), {}, "tx has an unknown I/O standard SSTL15"),
        (('LOCATE COMP "led[3]" SITE "9";', ""), {}, "Nothing in the constraints uses LED_3"),
        (("", ""), {"rails": {}}, "No single known supply voltage for bank 0"),
        (("", ""), {"nets": {"tx": "RX"}}, "tx is on pin 3, which the schematic connects to /TX"),
        (("", ""), {"nets": {"gone": "TX"}}, "maps port gone, which has no pin"),
    ],
)
def test_disagreement_fails(change, options, message):
    result = compare(read_lpf(LPF.replace(*change) if change[0] else LPF), **options)
    assert result.status == "FAIL" and message in result.message, result.message


def test_unused_nets_can_be_named():
    text = LPF.replace('LOCATE COMP "led[3]" SITE "9";', "")
    assert compare(read_lpf(text), unused=("LED_3",)).status == "PASS"


def test_an_undescribed_pin_and_another_part_fail():
    wires = WIRES | {"CORE": ["U1.17", "J1.5"]}
    assert "does not describe pin 17" in compare(read_lpf(LPF), wires).message
    other = compare_pins(
        refdes="U1",
        constraints=read_lpf(LPF),
        rules=RULES,
        netlist=netlist(part="OTHER"),
        rails={"+3V3": 3.3},
        nets={},
    )
    assert "is not the SYNTHETIC-FPGA16" in other.message


@pytest.mark.parametrize(
    "read, text",
    [
        (read_xdc, "foreach p {a b} { set_property PACKAGE_PIN 3 [get_ports $p] }"),
        (read_xdc, "source other.xdc"),
        (read_xdc, "set_property PACKAGE_PIN 3 [get_ports a*]"),
        (read_xdc, "set_property PACKAGE_PIN $pin [get_ports a]"),
        (read_xdc, "set_property PROHIBIT true [get_ports a]"),
        (read_xdc, XDC + "set_property PACKAGE_PIN 4 [get_ports tx]"),
        (read_xdc, "set_property IOSTANDARD LVCMOS33 [get_ports a]"),
        (read_xdc, ""),
        (read_lpf, 'LOCATE COMP "a" SITE "3"; MOVE "a" "4";'),
        (read_lpf, 'LOCATE COMP a SITE "3";'),
        (read_lpf, LPF + 'LOCATE COMP "tx" SITE "4";'),
        (read_lpf, LPF + "BANK 0 VCCIO 1.8 V;"),
        (read_pcf, "set_io a"),
        (read_pcf, "set_io --unknown a 3"),
        (read_pcf, "place a 3"),
    ],
)
def test_what_is_not_understood_is_refused(read, text):
    with pytest.raises(ValueError):
        read(text)


def test_broken_netlists_are_refused():
    for text in ("(kicad_sch)", '(export (components (comp (ref "A")) (comp (ref "A"))))'):
        with pytest.raises(ValueError):
            parse(text)


@pytest.mark.parametrize("net", ["LED_33", "LED_3_3", "LED+3", "LED"])
def test_similar_names_are_not_the_same(net):
    wires = {(net if k == "LED_3" else k): v for k, v in WIRES.items()}
    assert f"which the schematic connects to {net}" in compare(read_lpf(LPF), wires).message


def test_two_nets_with_one_name_need_the_manifest():
    wires = WIRES | {"/other/TX": ["U1.4", "J1.5"]}
    settings = {"unused": ("/other/TX",)}
    assert "tx could be /TX and /other/TX" in compare(read_lpf(LPF), wires, **settings).message
    assert compare(read_lpf(LPF), wires, nets={"tx": "/TX"}, **settings).status == "PASS"


@pytest.mark.parametrize("reported", [0.01, 1])
def test_erc_positions_follow_the_drawing(reported):
    known = {"pin": Place(None, None, (63.5, 63.5))}
    item = {"uuid": "pin", "description": "", "pos": {"x": 53.34 * reported, "y": 63.5 * reported}}
    violation = Violation(type="t", description="", severity="error", items=[item])
    assert erc_scale([violation], known, 1.0) * reported == pytest.approx(1)
    assert erc_scale([violation], {}, 1.0) is None
