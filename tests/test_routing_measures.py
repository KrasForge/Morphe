"""Measures of the routing comparison on tiny boards with known answers. No KiCad needed."""

import json
from pathlib import Path

import pytest

from research.routing.measure import SHEET_OHM, Routed, crosses, distance

ROOT = Path(__file__).parents[1]


def track(net, start, end, layer="F.Cu", width=0.2):
    return (
        f"(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (width {width}) "
        f'(layer "{layer}") (net "{net}"))'
    )


def via(net, x, y):
    return f'(via (at {x} {y}) (size 0.6) (net "{net}"))'


def part(name, x, y, *pads, angle=0):
    inner = " ".join(
        f'(pad "{n}" smd rect (at {dx} {dy}) (net "{net}"))' for n, dx, dy, net in pads
    )
    return f'(footprint "T" (at {x} {y} {angle}) (property "Reference" "{name}") {inner})'


@pytest.fixture
def board(tmp_path):
    def make(*items):
        path = tmp_path / "board.kicad_pcb"
        path.write_text(f"(kicad_pcb {' '.join(items)})")
        return Routed(path)

    return make


ENDS = (part("A", 0, 0, ("1", 0, 0, "N")), part("B", 10, 0, ("1", 0, 0, "N")))


def test_way_takes_the_shorter_branch_and_joins_in_the_middle(board):
    found = board(
        *ENDS,
        track("N", (0, 0), (10, 0)),
        track("N", (5, 0), (5, 3)),  # ends in the middle of the straight track
        track("N", (5, 3), (10, 3)),
        track("N", (10, 3), (10, 0)),
    ).way("A.1", "B.1")
    assert found == {"length_mm": 10, "milliohm": round(10 / 0.2 * SHEET_OHM * 1e3, 2)}


def test_way_changes_layers_only_at_a_via(board):
    tracks = (track("N", (0, 0), (4, 0)), track("N", (4, 0), (10, 0), "B.Cu"))
    assert board(*ENDS, *tracks).way("A.1", "B.1") is None
    back = (*tracks, via("N", 4, 0), via("N", 10, 0), track("N", (10, 0), (10, 0.1)))
    assert board(*ENDS, *back).way("A.1", "B.1")["length_mm"] == 10


def test_pads_turn_with_their_part(board):
    found = board(part("C", 5, 5, ("1", 1, 0, "N"), angle=90))
    assert found.pads["C.1"][0] == pytest.approx((5, 4))


def test_beside_counts_only_the_same_layer_and_the_near_part(board):
    found = board(
        track("P", (0, 0), (10, 0)),
        track("N", (0, 0.4), (5, 0.4)),
        track("N", (5, 0.4), (10, 0.4), "B.Cu"),
    )
    assert found.beside("P", ("N",), 0.4) == pytest.approx(5, abs=0.11)
    assert found.beside("P", ("N",), 0.39) == 0
    assert found.plane_cut() == 5


def test_crossings_are_on_different_layers(board):
    found = board(track("P", (0, 0), (10, 0)), track("N", (5, -1), (5, 1), "B.Cu"))
    assert found.crossings("P", ("N",)) == 1
    assert found.crossings("P", ("other",)) == 0


def test_distance_and_crossing():
    assert crosses((0, 0), (2, 2), (0, 2), (2, 0))
    assert not crosses((0, 0), (1, 0), (0, 1), (1, 1))
    assert distance((0, 0), (2, 2), (0, 2), (2, 0)) == 0
    assert distance((0, 0), (1, 0), (4, 4), (4, 4)) == 5


def test_curved_tracks_are_refused(board):
    with pytest.raises(ValueError, match="Curved"):
        board('(arc (start 0 0) (mid 1 1) (end 2 0) (net "N"))')


def test_the_published_comparison_is_complete_and_clean():
    report = json.loads((ROOT / "research/results/routing-comparison.json").read_text())
    for name, ways in report["boards"].items():
        assert (ROOT / f"research/routing/directed/{name}.json").is_file()
        for way in ("general", "directed"):
            assert ways[way]["drc"] == {} and ways[way]["unconnected"] == 0
