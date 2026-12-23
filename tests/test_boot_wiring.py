import copy

import pytest
from pydantic import ValidationError

from morphe.engineering.boot import BootWiringInput, ohms
from morphe.verifier.catalog import execute

EVIDENCE = {
    "document": "Synthetic boot rules",
    "manufacturer": "Test only",
    "revision": "1",
    "page": "1",
    "extracted_constraint": "Test fixture, no real device specification",
    "source_location": "test",
}
LINKS = {"CS": ("1", "1"), "SCK": ("2", "6"), "MOSI": ("3", "5"), "MISO": ("4", "2")}
JTAG = {"TCK": "10", "TMS": "11"}


def part(value, mpn=None, **pins):
    return {
        "value": value,
        "fields": {"MPN": mpn} if mpn else {},
        "pins": {k.lstrip("p"): v for k, v in pins.items()},
    }


def design():
    """An FPGA with SPI flash, a mode strap, a pull-up at chip select and a header."""
    named = {pin: name for name, (pin, _) in LINKS.items()} | {"5": "MODE"}
    return {
        "plan": {
            "part": "TEST-FPGA",
            "package": "QFN",
            "interface": "SPI",
            "boot_mpn": "TEST-FLASH",
            "compatible_boot_mpns": ["TEST-FLASH"],
            "flash_supply_v": 3.3,
            "bank_supply_v": 3.3,
            "programming_header": "J1",
            "required_straps": {"MODE": "high"},
            "actual_straps": {"MODE": "high"},
            "pull_resistors": {"MODE": 10000},
            "evidence": EVIDENCE,
        },
        "device": {
            "banks": {"part": "TEST-FPGA", "package": "QFN", "standards": {}, "pin_banks": {}},
            "pins": {"5": {"role": "configuration", "function": "MODE", "evidence": EVIDENCE}},
            "boot_interfaces": ["SPI"],
            "required_configuration_pins": {"5": "MODE"},
            "required_boot_straps": {"SPI": {"MODE": "high"}},
            "qualified_boot_mpns": ["TEST-FLASH"],
            "evidence": EVIDENCE,
        },
        "rules": {
            "interface": "SPI",
            "flash": {
                "mpn": "TEST-FLASH",
                "supply_pins": ["8"],
                "ground_pins": ["4"],
                "minimum_supply_v": 2.7,
                "maximum_supply_v": 3.6,
                "evidence": EVIDENCE,
            },
            "configuration_supply_pins": ["20"],
            "links": [
                {
                    "function": name,
                    "fpga_pin": fpga,
                    "flash_pin": flash,
                    "maximum_series_ohm": 33 if name == "SCK" else 0,
                    "evidence": EVIDENCE,
                }
                for name, (fpga, flash) in LINKS.items()
            ],
            "levels": [
                {
                    "function": name,
                    "fpga_pin": pin,
                    "level": "high",
                    "strap": strap,
                    "minimum_ohm": 1000,
                    "maximum_ohm": 10000,
                    "evidence": EVIDENCE,
                }
                for name, pin, strap in (("MODE", "5", "MODE"), ("CS", "1", None))
            ],
            "header": JTAG,
        },
        "pin_plan": {
            "fpga": {
                "part": "TEST-FPGA",
                "package": "QFN",
                "banks": {},
                "dedicated_pins": named | {pin: name for name, pin in JTAG.items()},
            }
        },
        "netlist": {
            "components": {
                "U1": part(
                    "FPGA",
                    "TEST-FPGA",
                    **{"p1": "CS", "p2": "SCK_F", "p3": "MOSI", "p4": "MISO", "p5": "MODE"},
                    **{"p10": "TCK", "p11": "TMS", "p20": "3V3", "p21": "GND"},
                ),
                "U2": part(
                    "FLASH",
                    "TEST-FLASH",
                    **{"p1": "CS", "p2": "MISO", "p4": "GND", "p5": "MOSI", "p6": "SCK"},
                    **{"p8": "3V3"},
                ),
                "R1": part("10k", p1="3V3", p2="MODE"),
                "R2": part("4k7", p1="CS", p2="3V3"),
                "R3": part("33R", p1="SCK_F", p2="SCK"),
                "J1": part("JTAG", p1="TCK", p2="TMS", p3="GND"),
            }
        },
        "rails": {"3V3": 3.3, "5V": 5, "GND": 0},
        "fpga": "U1",
        "flash": "U2",
        "header": "J1",
        "header_pins": {"TCK": "1", "TMS": "2"},
    }


def audit(change=None):
    data = copy.deepcopy(design())
    if change:
        change(data, data["netlist"]["components"])
    report = execute("check_fpga_boot_wiring", data)
    return {r.check_id.removeprefix("fpga.boot-wiring."): r for r in report.results}


def test_correct_wiring_passes_with_its_evidence():
    found = audit()
    assert {r.status for r in found.values()} == {"PASS"}, found
    assert set(found) == {
        "parts",
        *(f"link.{n}" for n in LINKS),
        "level.MODE",
        "level.CS",
        "straps",
        "supplies",
        "header",
    }
    assert "Synthetic boot rules" in found["link.CS"].evidence[0]
    assert found["link.CS"].affected_objects == ("U1.1", "U2.1")


def swap_data(d, c):
    c["U2"]["pins"].update({"2": "MOSI", "5": "MISO"})


def wrong_flash(d, c):
    c["U2"]["fields"]["MPN"] = "OTHER"


def strap_to_ground(d, c):
    c["R1"]["pins"]["1"] = "GND"


def strap_to_five_volts(d, c):
    c["R1"]["pins"]["1"] = "5V"


def strap_both_ways(d, c):
    c["R9"] = part("10k", p1="MODE", p2="GND")


def strap_not_fitted(d, c):
    c["R1"]["marks"] = ["dnp"]


def strap_shorted(d, c):
    c["U1"]["pins"]["5"] = "3V3"


def flash_at_five_volts(d, c):
    c["U2"]["pins"]["8"] = "5V"
    c["J1"]["pins"]["4"] = "5V"


def header_without_clock(d, c):
    c["J1"]["pins"]["1"] = "unconnected"


def no_header(d, c):
    del c["J1"]


def plan_uses_the_pin_otherwise(d, c):
    d["pin_plan"]["fpga"]["dedicated_pins"]["3"] = "LED"


def rules_disagree(d, c):
    d["device"]["required_boot_straps"]["SPI"]["MODE"] = "low"


@pytest.mark.parametrize(
    ("change", "failing", "message"),
    [
        (swap_data, {"link.MOSI", "link.MISO"}, "different nets"),
        (wrong_flash, {"parts"}, "U2 is OTHER"),
        (strap_to_ground, {"level.MODE"}, "R1 (low)"),
        (strap_to_five_volts, {"level.MODE"}, "R1 (5 V)"),
        (strap_both_ways, {"level.MODE"}, "R9 (low)"),
        (strap_not_fitted, {"level.MODE"}, "no resistor"),
        (strap_shorted, {"level.MODE"}, "tied directly"),
        (flash_at_five_volts, {"supplies"}, "allowed 2.7 to 3.6 V"),
        (header_without_clock, {"header"}, "TCK from U1.10 to J1.1"),
        (no_header, {"header"}, "No programming header"),
        (plan_uses_the_pin_otherwise, {"link.MOSI"}, "as LED, not MOSI"),
        (rules_disagree, {"straps"}, "needs low"),
    ],
)
def test_each_wiring_fault_is_found_where_it_is(change, failing, message):
    found = audit(change)
    assert {k for k, r in found.items() if r.status == "FAIL"} == failing
    assert any(message in found[k].message for k in failing), [found[k].message for k in failing]


@pytest.mark.parametrize(
    ("reference", "value", "result", "status"),
    [
        ("R1", "10k", "level.MODE", "PASS"),
        ("R1", "10.1k", "level.MODE", "FAIL"),
        ("R1", "1k", "level.MODE", "PASS"),
        ("R1", "999", "level.MODE", "FAIL"),
        ("R1", "as needed", "level.MODE", "SKIP"),
        ("R3", "33.1R", "link.SCK", "FAIL"),
        ("R3", "?", "link.SCK", "SKIP"),
    ],
)
def test_resistors_at_their_limits_and_of_unknown_value(reference, value, result, status):
    found = audit(lambda d, c: c[reference].update(value=value))
    assert found.pop(result).status == status
    assert {r.status for r in found.values()} == {"PASS"}


def test_missing_inputs_are_unknown():
    assert audit(lambda d, c: d["rails"].pop("3V3"))["supplies"].status == "SKIP"
    assert audit(lambda d, c: c["U2"]["fields"].clear())["parts"].status == "SKIP"
    assert audit(lambda d, c: d["rules"].update(header={}))["header"].status == "SKIP"
    assert (
        audit(lambda d, c: d["device"].update(required_boot_straps={}))["straps"].status == "SKIP"
    )
    uncovered = audit(lambda d, c: d["rules"]["levels"][0].update(strap=None))["straps"]
    assert uncovered.status == "SKIP" and "MODE" in uncovered.message


def test_a_schematic_without_the_flash_is_an_error():
    found = audit(lambda d, c: c.pop("U2"))
    assert list(found) == ["parts"] and found["parts"].status == "ERROR"


def test_contradictory_rules_are_refused():
    data = design()
    data["rules"]["levels"][1]["function"] = "OTHER"
    with pytest.raises(ValidationError, match="two functions"):
        BootWiringInput.model_validate(data)
    data = design()
    data["rules"]["levels"][0]["minimum_ohm"] = 1e6
    with pytest.raises(ValidationError, match="Inverted"):
        BootWiringInput.model_validate(data)


@pytest.mark.parametrize(
    ("text", "value"),
    [("4k7", 4700), ("4.7k", 4700), ("330", 330), ("0R1", 0.1), ("0", 0), ("1M", 1e6)]
    + [(t, None) for t in ("10m", "4.7k7", "47 5", "", "R", "10k/0603", "NaN")],
)
def test_resistor_values(text, value):
    assert ohms(text) == (None if value is None else pytest.approx(value))
