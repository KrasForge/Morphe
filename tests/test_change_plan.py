"""Planned against actual changes, on real KiCad files."""

import re
import shutil
from pathlib import Path

import pytest

from morphe.agents.change_plan import ChangePlan, changes, compare
from morphe.kicad.snapshot import capture
from morphe.kicad.workflow import mutate_verify

NODE = Path(__file__).resolve().parents[1] / "examples/reference-node"
BOARD = Path("node.kicad_pcb")
SHEET = Path("node.kicad_sch")


@pytest.fixture
def design(tmp_path):
    for name in (BOARD, SHEET):
        shutil.copy(NODE / name, tmp_path)
    return tmp_path


def snap(root):
    return capture(root, (BOARD, SHEET), "test")


def plan(root, *objects, **more) -> ChangePlan:
    values = {
        "id": "C1",
        "input_digest": snap(root).identity.digest,
        "rationale": "Test",
        "affected_objects": objects,
        "operations": ("edit",),
        "expected_effects": ("changed",),
        "risks": (),
        "verification_checks": ("pcb.drc",),
        "rollback_strategy": "Restore the snapshot",
        "rollback_artifacts": ("snapshot.json",),
    }
    return ChangePlan(**(values | more))


def edit(path: Path, pattern: str, new: str) -> None:
    text, count = re.subn(pattern, new, path.read_text(), count=1, flags=re.S)
    assert count == 1, pattern
    path.write_text(text)


def move(root, reference: str) -> None:
    text = (root / BOARD).read_text()
    parts = text.split("\n\t(footprint ")
    index = next(i for i, p in enumerate(parts) if f'"Reference" "{reference}"' in p)
    parts[index] = re.sub(r"\(at ([\d.]+) ", r"(at 9\1 ", parts[index], count=1)
    (root / BOARD).write_text("\n\t(footprint ".join(parts))


def outcome(report) -> dict[str, str]:
    return {r.check_id: r.status.value for r in report.results}


def test_a_planned_move_passes_and_a_second_one_is_named(design):
    before, intent = snap(design), plan(design, "R1")
    move(design, "R1")
    report = compare(intent, before, snap(design))
    assert outcome(report) == {
        "change.scope": "PASS",
        "change.completeness": "PASS",
        "change.sensitive": "PASS",
    }
    move(design, "C1")
    report = compare(intent, before, snap(design))
    assert outcome(report)["change.scope"] == "FAIL"
    assert report.results[0].message == "Outside the plan: changed C1"
    assert report.results[0].affected_objects == ("C1",)
    assert report.results[0].remediation == "Restore the snapshot"


def test_a_planned_object_that_did_not_change_is_a_warning(design):
    before, intent = snap(design), plan(design, "R1", "R2")
    move(design, "R1")
    report = compare(intent, before, snap(design))
    assert outcome(report)["change.completeness"] == "WARN" and report.exit_code == 2
    assert compare(intent, before, before).results[1].affected_objects == ("R1", "R2")


def test_tracks_are_found_by_net_when_added_removed_or_rewired(design):
    before, intent = snap(design), plan(design, "net:SDA")
    original = (design / BOARD).read_text()
    segment = r'\n\t\(segment(?:(?!\n\t\)).)*?\(net "SDA"\).*?\n\t\)'
    edit(design / BOARD, segment, "")
    after = snap(design)
    assert [c.action for c in changes(before, after)] == ["removed"]
    assert compare(intent, before, after).exit_code == 0
    assert [c.action for c in changes(after, before)] == ["added"]
    # Rewiring a track touches both nets, so both have to be planned.
    (design / BOARD).write_text(original)
    edit(design / BOARD, r'(\n\t\(segment(?:(?!\n\t\)).)*?\(net ")SDA"', r'\g<1>GND"')
    after = snap(design)
    (change,) = changes(before, after)
    assert change.action == "changed" and {"net:SDA", "net:GND"} <= set(change.names)
    assert outcome(compare(intent, before, after))["change.scope"] == "FAIL"
    both = intent.model_copy(update={"affected_objects": ("net:SDA", "net:GND")})
    assert compare(both, before, after).exit_code == 0


def test_order_version_text_and_zone_fills_are_no_changes(design):
    before = snap(design)
    text = (design / BOARD).read_text()
    first, second, *rest = text.split("\n\t(segment")
    text = "\n\t(segment".join([first, *reversed([second, rest[0]]), *rest[1:]])
    text = text.replace('(generator_version "', '(generator_version "9', 1)
    text = re.sub(r"\n\t\t\(filled_polygon.*?\n\t\t\)", "", text, flags=re.S)
    (design / BOARD).write_text(text)
    assert snap(design).identity != before.identity
    assert changes(before, snap(design)) == ()


def test_another_value_needs_a_declared_substitution(design):
    before = snap(design)
    values = r'("Reference" "R1".*?"Value" ")[^"]*'
    intent = plan(design, "R1")
    sure = plan(design, "R1", substitutions=("R1: 4k7 to 10k",), explicit_user_intent="Yes")
    wrong = plan(design, "R1", substitutions=("R10: 4k7 to 10k",), explicit_user_intent="Yes")
    edit(design / BOARD, values, r"\g<1>10k-new")
    after = snap(design)
    assert outcome(compare(intent, before, after)) == {
        "change.scope": "PASS",
        "change.completeness": "PASS",
        "change.sensitive": "FAIL",
    }
    assert compare(sure, before, after).exit_code == 0
    assert outcome(compare(wrong, before, after))["change.sensitive"] == "FAIL"


def test_a_thinner_board_needs_a_declared_stackup_change(design):
    before, intent = snap(design), plan(design, "general")
    sure = plan(design, "general", stackup_changes=("1.6 to 0.8",), explicit_user_intent="Yes")
    edit(design / BOARD, r"\(thickness [\d.]+\)", "(thickness 0.8)")
    after = snap(design)
    assert outcome(compare(intent, before, after))["change.sensitive"] == "FAIL"
    assert compare(sure, before, after).exit_code == 0


def test_stale_plans_and_unreadable_results_are_errors(design):
    before, intent = snap(design), plan(design, "R1")
    assert outcome(compare(intent, before, None)) == {"change.scope": "ERROR"}
    move(design, "R1")
    assert outcome(compare(intent, snap(design), snap(design))) == {"change.scope": "ERROR"}


def test_the_workflow_stops_a_stale_plan_before_the_change(design, tmp_path):
    intent = plan(design, "R1")
    move(design, "C1")
    touched = []
    with pytest.raises(ValueError, match="stale"):
        mutate_verify(
            design, (BOARD,), "test", lambda: touched.append(1), tmp_path / "out", plan=intent
        )
    assert not touched and not (tmp_path / "out").exists()


def test_the_workflow_reports_the_deviation_next_to_the_native_checks(design, tmp_path):
    class NoKiCad:
        def check(self, kind, source, report):
            from morphe.kicad import ProcessResult

            return ProcessResult(command=("none",), exit_code=None, error="not run in this test")

    values = plan(design, "R1").model_dump() | {
        "input_digest": capture(design, (BOARD,), "test").identity.digest
    }
    result = mutate_verify(
        design,
        (BOARD,),
        "test",
        lambda: move(design, "C1"),
        tmp_path / "out",
        adapter=NoKiCad(),
        plan=ChangePlan(**values),
    )
    found = outcome(result.verification)
    assert found["change.scope"] == "FAIL" and found["change.completeness"] == "WARN"
    assert any(key.startswith("0.pcb.drc") for key in found)
