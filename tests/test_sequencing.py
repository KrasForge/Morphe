import pytest
from pydantic import ValidationError

from morphe.engineering.sequencing import SequencingInput, SequencingRules
from morphe.verifier.catalog import execute

EVIDENCE = {
    "document": "Synthetic sequencing limits",
    "manufacturer": "Test only",
    "revision": "1",
    "page": "1",
    "extracted_constraint": "Test fixture, no real device specification",
    "source_location": "test",
}


def order(name, before, after, low=0, high=None, direction="up"):
    return {
        "id": name,
        "direction": direction,
        "before": before,
        "after": after,
        "minimum_delay_ms": low,
        "maximum_delay_ms": high,
        "evidence": EVIDENCE,
    }


def ramp(name, rail, low, high, direction="up"):
    return {
        "id": name,
        "direction": direction,
        "rail": rail,
        "minimum_ms": low,
        "maximum_ms": high,
        "evidence": EVIDENCE,
    }


def partial(name, powered, unpowered, high):
    return {
        "id": name,
        "powered": powered,
        "unpowered": unpowered,
        "maximum_ms": high,
        "evidence": EVIDENCE,
    }


def rules(**changes):
    return {
        "rails": ["core", "aux", "io"],
        "order": [
            order("core-first", "core", "io", 1, 10),
            order("io-off-first", "io", "core", 0, None, "down"),
        ],
        "ramps": [ramp("core-ramp", "core", 0.2, 5)],
        "partial_power": [partial("io-without-core", "io", "core", 0)],
        "discharge": [
            {"id": "core-empty", "rail": "core", "maximum_residual_v": 0.1, "evidence": EVIDENCE}
        ],
        **changes,
    }


def rail(name, up=None, down=None, residual=None):
    def span(pair):
        return None if pair is None else {"start_ms": pair[0], "done_ms": pair[1]}

    return {"rail": name, "up": span(up), "down": span(down), "residual_before_up_v": residual}


GOOD = [rail("core", (0, 1), (6, 9), 0.05), rail("io", (3, 4), (0, 5))]


def audit(observations=GOOD, **changes):
    report = execute(
        "check_power_sequencing",
        {
            "rules": rules(**changes),
            "observations": observations,
            "observation_source": "Synthetic measurement",
        },
    )
    return {r.check_id.removeprefix("fpga.sequencing."): r for r in report.results}


def test_a_measured_sequence_inside_the_rules_passes_with_provenance():
    found = audit()
    assert {r.status for r in found.values()} == {"PASS"}, found
    assert set(found) == {
        "rules.up",
        "rules.down",
        "order.core-first",
        "order.io-off-first",
        "ramp.core-ramp",
        "partial.io-without-core.up",
        "partial.io-without-core.down",
        "discharge.core-empty",
    }
    assert "Synthetic sequencing limits" in found["ramp.core-ramp"].evidence[0]
    assert found["ramp.core-ramp"].source == "Synthetic measurement"


@pytest.mark.parametrize(
    ("core", "io", "failing"),
    [
        (rail("core", (0, 6), (6, 9), 0.05), rail("io", (8, 9), (0, 5)), {"ramp.core-ramp"}),
        (rail("core", (0, 1), (6, 9), 0.05), rail("io", (12, 13), (0, 5)), {"order.core-first"}),
        (
            rail("core", (0, 1), (6, 9), 0.05),
            rail("io", (0.5, 4), (0, 5)),
            {"order.core-first", "partial.io-without-core.up"},
        ),
        (
            rail("core", (0, 1), (4, 9), 0.05),
            rail("io", (3, 4), (0, 5)),
            {"order.io-off-first", "partial.io-without-core.down"},
        ),
        (
            rail("core", (0, 1), (6, 9), 0.2),
            rail("io", (3, 4), (0, 5)),
            {"discharge.core-empty"},
        ),
    ],
)
def test_each_violation_is_its_own_result(core, io, failing):
    found = audit([core, io])
    assert {k for k, r in found.items() if r.status == "FAIL"} == failing


@pytest.mark.parametrize(("start", "status"), [(2, "PASS"), (1.999, "FAIL"), (11, "PASS")])
def test_a_delay_exactly_at_its_limits(start, status):
    found = audit([GOOD[0], rail("io", (start, start + 1), (0, 5))])
    assert found["order.core-first"].status == status


def test_what_was_not_observed_is_unknown():
    found = audit([])
    assert {found.pop("rules.up").status, found.pop("rules.down").status} == {"PASS"}
    assert {r.status for r in found.values()} == {"SKIP"}
    assert audit([rail("core", (0, 1)), GOOD[1]])["discharge.core-empty"].status == "SKIP"


def test_no_rules_is_unknown_and_not_a_pass():
    found = audit(order=[], ramps=[], partial_power=[], discharge=[])
    assert [r.status for r in found.values()] == ["SKIP"]


@pytest.mark.parametrize(
    ("changes", "conflict"),
    [
        (
            {
                "order": [order("a", "core", "io", 1), order("b", "io", "core", 1)],
                "ramps": [],
                "partial_power": [],
            },
            "a, b",
        ),
        (
            {
                "order": [
                    order("a", "core", "aux", 3),
                    order("b", "aux", "io", 3),
                    order("c", "core", "io", 0, 5),
                ]
            },
            "a, b, c",
        ),
        # The order wants io last, the partial-power rule does not let core wait for it.
        (
            {
                "order": [order("a", "core", "io", 1)],
                "ramps": [],
                "partial_power": [partial("p", "core", "io", 0.5)],
            },
            "a, p",
        ),
        # Long ramps alone use up the time that the partial-power rule leaves.
        (
            {
                "order": [],
                "ramps": [ramp("r", "io", 4, 6)],
                "partial_power": [partial("p", "core", "io", 2), partial("q", "io", "core", 1)],
            },
            "p, q, r",
        ),
        (
            {
                "order": [order("a", "core", "io")],
                "ramps": [ramp("r", "io", 4, 6)],
                "partial_power": [partial("p", "core", "io", 2)],
            },
            "a, p, r",
        ),
    ],
)
def test_contradictory_declarations_are_named(changes, conflict):
    found = audit([], **changes)["rules.up"]
    assert found.status == "FAIL"
    assert found.message.endswith(": " + conflict)
    assert len(found.evidence) == len(conflict.split(", "))


def test_a_contradiction_in_one_direction_leaves_the_other_alone():
    found = audit(
        order=[order("a", "core", "io", 1, None, "down"), order("b", "io", "core", 1, None, "down")]
    )
    assert found["rules.up"].status == "PASS"
    assert found["rules.down"].status == "FAIL"


def test_limits_that_just_fit_are_no_contradiction():
    exact = [
        order("a", "core", "aux", 2),
        order("b", "aux", "io", 3),
        order("c", "core", "io", 0, 5),
    ]
    assert SequencingRules.model_validate(rules(order=exact, ramps=[])).contradictions("up") == ()


@pytest.mark.parametrize(
    "change",
    [
        {"order": [order("a", "core", "nowhere")]},
        {"order": [order("a", "core", "core")]},
        {"order": [order("a", "core", "io", 5, 1)]},
        {"order": [order("core-ramp", "core", "io")]},
        {"ramps": [ramp("r", "core", 0, None)]},
        {"rails": ["core", "core", "io"]},
    ],
)
def test_impossible_rules_are_refused(change):
    with pytest.raises(ValidationError):
        SequencingRules.model_validate(rules(**change))


@pytest.mark.parametrize(
    "observations",
    [[rail("core", (2, 1))], [rail("other")], [rail("core"), rail("core")]],
)
def test_impossible_observations_are_refused(observations):
    with pytest.raises(ValidationError):
        SequencingInput.model_validate(
            {"rules": rules(), "observations": observations, "observation_source": "test"}
        )
