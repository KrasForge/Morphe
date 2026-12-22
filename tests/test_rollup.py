import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.bom.ratings import Cited, Ratings
from morphe.bom.rollup import audit, check_pins, derate
from morphe.kicad.netlist import Component, Netlist
from morphe.project import Project

NODE = Path(__file__).parents[1] / "examples/reference-node"
RAILS = {"VCC": 5.0, "GND": 0.0}


def cited(value, **more):
    return {
        "value": value,
        "document": "d",
        "section": "1",
        "quote": f"up to {value} units",
        **more,
    }


def ratings(use, **component):
    text = "up to 10 units, up to 85 units, up to 1 units, up to 100 units"
    document = {
        "id": "d",
        "components": ["X"],
        "manufacturer": "M",
        "title": "T",
        "revision": "1",
        "local_path": "d.md",
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    entry = {"mpn": "X", "voltage_v": cited(10), "temperature_c": cited(85), **component}
    derating = {"voltage": 0.5, "power": 0.5, "temperature_margin_c": 10, "ambient_c": 40}
    return Ratings.model_validate(
        {
            "derating": derating,
            "document": [document],
            "component": [entry],
            "use": {"C1": {"basis": "test", **use}},
        }
    )


def netlist(*nets, marks=()):
    return Netlist(
        components={
            "C1": Component(
                value="v",
                fields={"MPN": "X"},
                pins={str(i): n for i, n in enumerate(nets)},
                marks=marks,
            ),
            "J1": Component(
                value="v", pins={str(i): n for i, n in enumerate(nets)}, marks={"exclude_from_bom"}
            ),
        }
    )


@pytest.mark.parametrize(
    "nets, use, component, message",
    [
        (("VCC", "GND"), {"power_w": 0}, {}, None),
        (("VCC", "SIG"), {"power_w": 0}, {}, "nets without a known voltage"),
        (("VCC", "SIG"), {"power_w": 0, "voltage_v": 5}, {}, None),
        (("VCC", "GND"), {"power_w": 0, "voltage_v": 5.1}, {}, "sees 5.1 V, 5 V allowed"),
        (("VCC", "GND"), {"power_w": 1}, {}, "no cited power or theta_ja"),
        (("VCC", "GND"), {"power_w": 0.6}, {"power_w": cited(1)}, "0.6 W, 0.5 W allowed"),
        (("VCC", "GND"), {"power_w": 0.3}, {"theta_ja_c_per_w": cited(100)}, None),
        (("VCC", "GND"), {"power_w": 0.4}, {"theta_ja_c_per_w": cited(100)}, "sees 80 degrees"),
        (("VCC", "GND"), {"power_w": 0}, {"mpn": "Y"}, "no cited rating"),
    ],
)
def test_derating(nets, use, component, message):
    result, limits = derate(netlist(*nets), ratings(use, **component), RAILS)
    if message is None:
        assert result.status == "PASS", result.message
        assert limits["C1"][0].allowed == 5
    else:
        assert result.status == "FAIL" and message in result.message, result.message


def test_a_claim_cannot_hide_what_the_rails_show():
    result, _ = derate(
        netlist("VCC", "GND", "SIG"), ratings({"power_w": 0, "voltage_v": 1}), {"VCC": 9, "GND": 0}
    )
    assert result.status == "FAIL" and "sees 9 V" in result.message


def test_what_is_not_fitted_needs_no_rating():
    result, _ = derate(netlist("VCC", "GND", marks={"dnp"}), ratings({"power_w": 0}), RAILS)
    assert result.status == "PASS"


@pytest.mark.parametrize(
    "change",
    [
        {"quote": "up to 100 units"},
        {"quote": "up to 1010 units"},
        {"quote": "ten units"},
        {"section": None},
        {"document": ""},
    ],
)
def test_a_citation_has_to_state_the_value(change):
    Cited.model_validate(cited(10))
    with pytest.raises(ValidationError):
        Cited.model_validate(cited(10, **change))


def test_ratings_need_a_document(tmp_path):
    (tmp_path / "r.toml").write_text(
        '[[material]]\nname = "x"\n'
        'yield_mpa = { value = 4, document = "no", section = "1", quote = "4 MPa" }\n'
    )
    with pytest.raises(ValueError, match="unknown document"):
        Ratings.load(tmp_path, "r.toml")


def test_a_material_without_ratings_file_fails():
    project = Project.load(NODE)
    project = project.model_copy(update={"ratings": None, "board": None})
    results, bom = audit(project, NODE, None)
    assert [r.check_id for r in results if r.status == "FAIL"] == ["bom.materials"]
    assert [line.quantity for line in bom.lines] == [1, 1, 4]


def test_pads_without_a_pin_have_to_be_named():
    board = '(kicad_pcb (footprint "F" (property "Reference" "J1") (pad "1") (pad "MP") (pad "")))'
    pins = Netlist(components={"J1": Component(value="v", pins={"1": "GND"})})
    assert "pads without a partner: MP" in check_pins(pins, board, {}).message
    assert check_pins(pins, board, {"J1": ("MP",)}).status == "PASS"
