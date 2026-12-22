"""Timing of alternate parts. All numbers are synthetic, none describes a real part."""

from typing import get_args

import pytest

from morphe.bom.alternates import Alternate, Compatibility, Criterion, TimeRange, TimingParameter
from morphe.datasheets import DatasheetEvidence
from morphe.verifier.catalog import execute

CITED = DatasheetEvidence(
    document="Synthetic part",
    manufacturer="Test only",
    revision="1",
    page="1",
    extracted_constraint="Test fixture",
    source_location="test",
)


def delay(**changes) -> TimingParameter:
    values = {
        "name": "propagation delay",
        "role": "delivers",
        "original": TimeRange(maximum_s=5e-9),
        "candidate": TimeRange(maximum_s=8e-9),
        "design": TimeRange(maximum_s=10e-9),
        "conditions": "3.3 V, 15 pF",
        "original_evidence": CITED,
        "candidate_evidence": CITED,
        "design_evidence": "Bus timing budget, revision 2",
    }
    return TimingParameter(**(values | changes))


def alternate(*timing: TimingParameter, **changes) -> Alternate:
    values = {
        "original_mpn": "A",
        "original_manufacturer": "M1",
        "candidate_mpn": "B",
        "candidate_manufacturer": "M2",
        "design_context": "Test fixture",
        "timing": timing,
        "assessments": tuple(
            Compatibility(criterion=c, compatible=True, explanation="Fixture", evidence=(CITED,))
            for c in get_args(Criterion)
        ),
    }
    return Alternate(**(values | changes))


def test_slower_part_passes_only_inside_the_budget_of_the_design():
    result = alternate(delay()).check()
    assert result.status == "PASS"
    assert "[?, 5e-09] s becomes [?, 8e-09] s" in result.message
    assert "does not authorize" in result.message
    # The end of the budget itself still fits, the next value does not.
    assert alternate(delay(candidate=TimeRange(maximum_s=10e-9))).check().status == "PASS"
    late = alternate(delay(candidate=TimeRange(maximum_s=10.1e-9))).check()
    assert late.status == "FAIL" and "timing of propagation delay" in late.message


def test_required_times_are_compared_the_other_way_round():
    setup = delay(
        name="setup time",
        role="requires",
        original=TimeRange(minimum_s=2e-9),
        candidate=TimeRange(minimum_s=4e-9),
        design=TimeRange(minimum_s=5e-9),
    )
    assert alternate(setup).check().status == "PASS"
    short = setup.model_copy(update={"design": TimeRange(minimum_s=3e-9)})
    assert alternate(short).check().status == "FAIL"


@pytest.mark.parametrize(
    "missing",
    [
        {"candidate": None},
        {"design": None},
        {"candidate_evidence": None},
        {"design_evidence": None},
        {"candidate": TimeRange(minimum_s=1e-9)},  # the maximum counts and is not specified
    ],
)
def test_missing_timing_is_never_a_pass(missing):
    assert alternate(delay(**missing)).check().status == "SKIP"


def test_a_missing_source_does_not_hide_a_violation():
    late = delay(candidate=TimeRange(maximum_s=20e-9), candidate_evidence=None)
    assert alternate(late).check().status == "FAIL"


def test_timing_has_to_be_assessed_or_declared_irrelevant():
    assert "timing parameters" in alternate().check().message
    assert alternate().check().status == "SKIP"
    assert alternate(no_timing_reason="Pull-up resistor").check().status == "PASS"
    others = tuple(a for a in alternate().assessments if a.criterion != "timing")
    result = alternate(delay(), assessments=others).check()
    assert result.status == "SKIP" and "'timing'" in result.message


def test_invalid_timing_is_refused():
    with pytest.raises(ValueError, match="at least one end"):
        TimeRange()
    with pytest.raises(ValueError, match="Inverted"):
        TimeRange(minimum_s=2, maximum_s=1)
    with pytest.raises(ValueError):
        TimeRange(maximum_s=float("inf"))
    with pytest.raises(ValueError, match="Duplicate timing"):
        alternate(delay(), delay())
    with pytest.raises(ValueError, match="contradict"):
        alternate(delay(), no_timing_reason="None")


def test_the_verifier_tool_takes_timing():
    late = alternate(delay(candidate=TimeRange(maximum_s=20e-9)))
    report = execute("check_alternate", late.model_dump(mode="json"))
    assert report.results[0].status == "FAIL"
