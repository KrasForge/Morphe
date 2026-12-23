"""The contracts are data. These tests show what they accept, not that a check exists."""

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.verifier.catalog import CHECKS, execute
from morphe.verifier.planned import PLANNED

ROOT = Path(__file__).parents[1]
EXAMPLES = json.loads((ROOT / "tests/fixtures/planned-checks.json").read_text())
# The tools named in issue #67, and the names under which they are offered.
PROPOSED = {
    "check_power_tree": None,
    "check_decoupling": None,
    "check_pin_electrical_types": None,
    "check_fpga_banks": None,
    "check_connector_protection": None,
    "check_clock_topology": None,
    "check_testpoint_coverage": None,
    "check_bom_lifecycle": "check_bom_sourcing",
    "check_bom_stock": "check_bom_sourcing",
    "check_footprint_datasheet_match": None,
    "check_mounting_clearance": None,
    "check_high_current_paths": None,
    "check_audio_signal_chain": None,
    "check_manufacturability": None,
}


def changed(name, path, value):
    data = copy.deepcopy(EXAMPLES[name])
    place = data
    for step in path[:-1]:
        place = place[step]
    place[path[-1]] = value
    return data


def test_every_proposed_tool_is_implemented_or_specified():
    for name, offered in PROPOSED.items():
        assert ((offered or name) in CHECKS) != (name in PLANNED), name


@pytest.mark.parametrize("name", PLANNED)
def test_a_planned_check_is_never_offered_and_never_succeeds(name):
    assert name not in CHECKS
    with pytest.raises(ValueError, match="Unimplemented"):
        execute(name, EXAMPLES[name])


@pytest.mark.parametrize("name", PLANNED)
def test_the_contract_is_complete_and_its_example_is_valid(name):
    model, contract = PLANNED[name]
    assert model.model_validate(EXAMPLES[name])
    assert all(contract.model_dump().values())
    schema = json.loads((ROOT / f"schemas/planned/{name}.schema.json").read_text())
    assert schema["additionalProperties"] is False
    text = (ROOT / "docs/pcb-verifier.md").read_text()
    assert f"`{name}`" in text


@pytest.mark.parametrize("name", PLANNED)
@pytest.mark.parametrize(
    ("path", "value"), [(("source", "sha256"), "unknown"), (("source",), None), (("path",), "x")]
)
def test_input_without_provenance_or_with_more_is_refused(name, path, value):
    with pytest.raises(ValidationError):
        PLANNED[name][0].model_validate(changed(name, path, value))


@pytest.mark.parametrize(
    ("name", "path", "value"),
    [
        ("check_pin_electrical_types", ("pins", 0, "evidence"), None),
        ("check_pin_electrical_types", ("pins", 0, "symbol_type"), "digital"),
        ("check_pin_electrical_types", ("driven_externally",), {"NOWHERE": "Battery"}),
        ("check_footprint_datasheet_match", ("package",), "OTHER"),
        ("check_footprint_datasheet_match", ("pads", 0, "width_mm"), 0),
        ("check_mounting_clearance", ("points", 0, "keepout_top_mm"), 3.1),
        ("check_mounting_clearance", ("kinds_extracted",), ["body"]),
        ("check_high_current_paths", ("paths", 0, "sink"), "ELSEWHERE"),
        ("check_high_current_paths", ("rule", "valid_width_mm"), [2, 1]),
        ("check_high_current_paths", ("rule", "evidence"), None),
    ],
)
def test_contradictory_input_is_refused(name, path, value):
    with pytest.raises(ValidationError):
        PLANNED[name][0].model_validate(changed(name, path, value))


@pytest.mark.parametrize(
    ("name", "path", "value"),
    [
        # Limits that are just allowed.
        ("check_mounting_clearance", ("points", 0, "keepout_top_mm"), 3.2),
        ("check_mounting_clearance", ("clearance_mm",), 0),
        # Unknown values stay expressible, so that a check can answer SKIP.
        ("check_footprint_datasheet_match", ("pattern",), None),
        ("check_high_current_paths", ("paths", 0, "maximum_drop_v"), None),
        ("check_pin_electrical_types", ("pins", 1, "net"), None),
    ],
)
def test_boundaries_and_unknown_values_are_accepted(name, path, value):
    assert PLANNED[name][0].model_validate(changed(name, path, value))
