import json
from pathlib import Path

import pytest

from morphe.kicad.snapshot import nodes, parse_sexpr
from morphe.kicad.visual_review import CATEGORIES
from research.visual_defects import CASES, NODE, build, read, write

EVALUATION = Path(__file__).parents[1] / "research/results/visual-review-evaluation.json"


def test_a_board_survives_reading_and_writing():
    text = (NODE / "node.kicad_pcb").read_text()
    assert parse_sexpr(write(read(text))) == parse_sexpr(text)


def test_the_cases_cover_every_category_and_clean_boards():
    assert {category for _, category, _, _ in CASES.values()} == {*CATEGORIES, None}


@pytest.mark.parametrize("name", CASES)
def test_each_case_changes_the_board_but_not_its_parts(name, tmp_path):
    clean = parse_sexpr(build("clean", tmp_path / "clean").read_text())
    board = parse_sexpr(build(name, tmp_path / "case").read_text())
    assert (board == clean) == (name == "clean")
    assert len(list(nodes(board, "footprint"))) == len(list(nodes(clean, "footprint")))


def test_the_published_evaluation_belongs_to_these_cases():
    cases = {c["defect"]: c for c in json.loads(EVALUATION.read_text())["cases"]}
    assert cases.keys() == CASES.keys()
    assert all(cases[n]["category"] == category for n, (_, category, _, _) in CASES.items())
    missed = {n for n, c in cases.items() if c["seen"]["category"] != c["category"]}
    assert missed == {"pads-swapped"}
