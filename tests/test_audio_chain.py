import math

import pytest
from pydantic import ValidationError

from morphe.datasheets import DatasheetEvidence
from morphe.engineering.audio import AudioChain
from morphe.verifier.catalog import execute

EVIDENCE = DatasheetEvidence(
    document="Synthetic audio limits",
    manufacturer="Test only",
    revision="1",
    page="1",
    extracted_constraint="Test fixture, no real device specification",
    source_location="test",
).model_dump()


def stage(name, **changes):
    return {
        "id": name,
        "gain_db": 0,
        "gain_tolerance_db": 0.5,
        "input_maximum_vrms": 2,
        "output_maximum_vrms": 2,
        "input_impedance_ohm": 10000,
        "output_impedance_ohm": 10,
        "input_mode": "unbalanced",
        "output_mode": "unbalanced",
        "coupling": "dc",
        "input_limits_v": {"minimum_v": 0.5, "maximum_v": 4.5},
        "output_bias_v": {"minimum_v": 2.4, "maximum_v": 2.6},
        "filtering": "None",
        "evidence": EVIDENCE,
        **changes,
    }


def chain(*stages, **changes):
    return {
        "nominal_input_vrms": 0.5,
        "maximum_input_vrms": 1,
        "source_bias_v": {"minimum_v": 2.4, "maximum_v": 2.6},
        "required_headroom_db": 3,
        "stages": stages,
        "level_convention": "Sine-equivalent RMS, loaded gain",
        **changes,
    }


def audit(*stages, **changes):
    report = execute("check_audio_signal_chain", chain(*stages, **changes))
    return {r.check_id.removeprefix("audio."): r for r in report.results}


def test_a_chain_inside_every_limit_passes_with_its_evidence():
    found = audit(stage("in"), stage("out"))
    assert {r.status for r in found.values()} == {"PASS"}
    assert len(found) == 6
    assert "Synthetic audio limits" in found["headroom.out"].evidence[0]
    assert found["headroom.out"].affected_objects == ("out",)


def test_tolerances_add_up_until_a_later_stage_clips():
    # 5.5 dB of gain leaves 0.52 dB. The tolerances of both stages together use 1 dB.
    found = audit(stage("in"), stage("out", gain_db=5.5), required_headroom_db=0)
    assert found["headroom.in"].status == "PASS"
    late = found["headroom.out"]
    assert late.status == "FAIL"
    assert "Clips at the output with highest gain" in late.message
    assert "with nominal gain" not in late.message


def test_the_corner_with_too_little_headroom_is_named():
    found = audit(stage("in", gain_db=3), required_headroom_db=3)
    assert found["headroom.in"].status == "FAIL"
    assert "dB headroom at the output with highest gain" in found["headroom.in"].message
    assert "with nominal gain" not in found["headroom.in"].message


@pytest.mark.parametrize(("extra", "status"), [(0, "PASS"), (0.001, "FAIL")])
def test_headroom_exactly_at_the_limit(extra, status):
    left = 20 * math.log10(2) - 0.5
    found = audit(stage("in"), required_headroom_db=left - 1e-9 + extra)
    assert found["headroom.in"].status == status


@pytest.mark.parametrize("converter", ["adc", "dac"])
def test_a_converter_clips_before_its_analog_limits(converter):
    found = audit(stage("codec", **{f"{converter}_full_scale_vrms": 0.9}))
    assert found["headroom.codec"].status == "FAIL"
    assert f"Clips at the {converter.upper()} full scale" in found["headroom.codec"].message


def test_an_unknown_tolerance_makes_the_later_corners_unknown():
    found = audit(stage("in", gain_tolerance_db=None), stage("out"))
    assert found["headroom.in"].status == found["headroom.out"].status == "SKIP"
    assert "An earlier stage has no gain tolerance" in found["headroom.out"].message
    # Its terminal follows the signal, whose peak is no longer known.
    assert found["common-mode.out"].status == "SKIP"


def test_a_certain_fault_is_not_hidden_by_an_unknown():
    found = audit(stage("in", gain_db=20, gain_tolerance_db=None))
    assert found["headroom.in"].status == "FAIL"
    assert "Clips at the output with nominal gain" in found["headroom.in"].message


def test_dc_coupling_takes_the_voltage_of_the_stage_before():
    high = {"minimum_v": 3.4, "maximum_v": 3.6}
    found = audit(stage("in", output_bias_v=high), stage("out"))
    assert found["common-mode.in"].status == "PASS"
    assert found["common-mode.out"].status == "FAIL"
    assert "above the upper limit" in found["common-mode.out"].message
    assert "from in;" in found["common-mode.out"].message


def test_ac_coupling_takes_the_bias_of_the_input():
    high = {"minimum_v": 3.4, "maximum_v": 3.6}
    middle = {"minimum_v": 2.5, "maximum_v": 2.5}
    found = audit(stage("in", output_bias_v=high), stage("out", coupling="ac", input_bias_v=middle))
    assert found["common-mode.out"].status == "PASS"
    found = audit(stage("in"), stage("out", coupling="ac"))
    assert found["common-mode.out"].status == "SKIP"


def test_only_an_unbalanced_input_moves_with_the_signal():
    narrow = {"minimum_v": 2.0, "maximum_v": 3.0}
    assert audit(stage("in", input_limits_v=narrow))["common-mode.in"].status == "FAIL"
    found = audit(stage("in", input_limits_v=narrow, input_mode="balanced"))
    assert found["common-mode.in"].status == "PASS"


@pytest.mark.parametrize(("extra", "status"), [(1e-9, "PASS"), (-0.001, "FAIL")])
def test_input_voltage_exactly_at_the_limit(extra, status):
    limits = {"minimum_v": 0, "maximum_v": 2.6 + math.sqrt(2) + extra}
    assert audit(stage("in", input_limits_v=limits))["common-mode.in"].status == status


def test_missing_limits_or_source_voltage_are_unknown():
    assert audit(stage("in", input_limits_v=None))["common-mode.in"].status == "SKIP"
    assert audit(stage("in"), source_bias_v=None)["common-mode.in"].status == "SKIP"


def test_an_interface_mismatch_is_its_own_result():
    found = audit(stage("in"), stage("out", input_mode="balanced"))
    assert found["interface.in"].status == "PASS"
    assert found["interface.out"].status == "FAIL"
    assert found["headroom.out"].status == "PASS"


@pytest.mark.parametrize(
    "change",
    [
        {"gain_tolerance_db": -1},
        {"gain_tolerance_db": 201},
        {"input_limits_v": {"minimum_v": 3, "maximum_v": 2}},
        {"input_limits_v": {"minimum_v": float("nan"), "maximum_v": 2}},
    ],
)
def test_impossible_declarations_are_refused(change):
    with pytest.raises(ValidationError):
        AudioChain.model_validate(chain(stage("in", **change)))
