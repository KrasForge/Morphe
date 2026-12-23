import json
import math
from pathlib import Path

import pytest

np = pytest.importorskip("numpy", reason="Optional science extra unavailable")

from morphe.kicad.snapshot import parse_sexpr  # noqa: E402
from research.return_path_solver import (  # noqa: E402
    NODE,
    Case,
    filled,
    inside,
    rules,
    solid,
    solve,
)

REPORT = Path(__file__).parents[1] / "research/results/return-path-solver.json"
LINE = [(2.0, 4.0), (12.0, 4.0)]


def plane(*cut):
    copper = solid(15, 9)
    for place in cut:
        copper[place] = False
    return copper


def test_voltage_and_field_energy_give_one_inductance():
    for found in solve(Case([plane()], LINE)):
        assert found["loop_nh"] == pytest.approx(found["energy_nh"], rel=1e-9)
        assert found["loop_nh"] > 0


def test_a_gap_in_the_way_of_the_current_adds_inductance_and_resistance():
    whole = solve(Case([plane()], LINE))
    cut = solve(Case([plane((7, slice(1, 8)))], LINE))
    assert all(c["impedance_ohm"] > w["impedance_ohm"] for c, w in zip(cut, whole, strict=True))


def test_the_current_gathers_under_the_trace_with_rising_frequency():
    low, high = solve(Case([solid(15, 17)], [(2.0, 8.0), (12.0, 8.0)], height=0.8), (1e3, 1e8))
    assert high["near_trace"] > low["near_trace"] + 0.1


def test_a_nearer_via_gives_the_smaller_loop():
    way = [(2.0, 4.0), (7.0, 4.0), (12.0, 4.0)]
    two = dict(planes=[plane(), plane()], trace=way, transition=(7.0, 4.0), height=0.5)
    near, far = (
        solve(Case(**two, stitches=[at]), (1e8,))[0]["loop_nh"] for at in ((8.0, 4.0), (13.0, 7.0))
    )
    assert near < far
    none = solve(Case(**two), (1e6,))[0]
    assert none["loop_nh"] < 0  # only the capacitance of the planes is left


def test_rules_measure_the_copper():
    found = rules(Case([plane((7, slice(0, 8)))], LINE))
    assert found["ground_near_both_ends"] and found["trace_over_copper"] < 1
    detour = 2 * math.hypot(4, 4) + 2  # diagonally to the open end of the slot and back
    assert 1.1 < found["path_ratio"] <= detour / 10 + 0.01
    assert rules(Case([plane((7, slice(None)))], LINE))["path_ratio"] is None
    assert rules(Case([plane()], LINE))["path_ratio"] == 1


def test_the_saved_plane_of_the_reference_node_has_its_holes():
    copper = filled(parse_sexpr(NODE.read_text()), "GND", "B.Cu", 1.0)
    assert copper.shape == (51, 36)
    assert copper[25, 25] and not copper[3, 3]  # a mounting hole
    assert not filled(parse_sexpr(NODE.read_text()), "GND", "F.Cu", 1.0).any()


def test_even_odd_rule():
    square = np.array([(0, 0), (4, 0), (4, 4), (0, 4)], dtype=float)
    assert inside(square, np.array([(1.0, 1.0), (5.0, 1.0)])).tolist() == [True, False]


def test_the_published_numbers_support_the_report():
    report = json.loads(REPORT.read_text())
    check = report["validation"]
    assert check["inductance_nh_per_mm"] == pytest.approx(check["formula_nh_per_mm"], rel=0.02)
    worst = {c["case"]: min(c["times_reference"][2:]) for c in report["cases"]}
    problems = {c["case"] for c in report["cases"] if worst[c["case"]] >= 1.2}
    found = {c["case"] for c in report["cases"] if c["rules"]["path_ratio"] >= 1.27}
    blind = "layer change without a stitching via"
    assert len(problems) == 4 and problems - found == {blind}
    assert found - problems == {"reference node, TX", "reference node, RX"}
    covered = {c["case"] for c in report["cases"] if c["rules"]["trace_over_copper"] < 1}
    assert len(problems & covered) == 3 and len(covered - problems) == 5
