"""Drawings of the reference node, without its board, so that KiCad is not needed."""

import re
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

from morphe.cad import build_parts
from morphe.mechanical.interference import check_interference
from morphe.project import Project

NODE = Path(__file__).parents[1] / "examples/reference-node"
pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    data = Project.load(NODE).model_dump(by_alias=True) | {"board": None, "fpga": ()}
    data["section"] = [{"name": "screws", "axis": "y", "at": -3.5}]
    project = Project.model_validate(data)
    cad = tmp_path_factory.mktemp("cad")
    results, _ = build_parts(project, NODE, cad)
    assert {r.status for r in results} == {"PASS"}
    return project, cad


def draw(project, cad, target):
    results = {r.check_id: r for r in check_interference(project, NODE, cad, target)}
    assert results["assembly.drawings"].status == "PASS", results["assembly.drawings"].message
    return results, {p.name: p.read_bytes() for p in target.iterdir()}


def test_the_same_model_gives_the_same_bytes(built, tmp_path):
    results, first = draw(*built, tmp_path / "first")
    _, second = draw(*built, tmp_path / "second")
    assert results["assembly.interference"].status == "PASS"
    assert first == second
    views = {"front", "top", "right", "iso", "section-x", "section-y", "section-screws"}
    assert set(first) == {f"{v}.svg" for v in views}
    assert all(len(data) < 40_000 for data in first.values())
    for data in first.values():
        ElementTree.fromstring(data)


def test_a_section_shows_the_measures(built, tmp_path):
    _, files = draw(*built, tmp_path / "drawings")
    text = files["section-screws.svg"].decode()
    assert text.count('class="hardware"') == 2  # two of the four screws are at this place
    (base,) = re.findall(r'd="([^"]*)"><title>base<', text)
    xs = []
    for start, steps in re.findall(r"M(\S+) \S+l([^Mz]*)", base):
        xs.append(float(start))
        for step in re.findall(r"(\S+) \S+", steps):
            xs.append(xs[-1] + float(step))
    assert max(xs) - min(xs) == pytest.approx(56, abs=0.05)  # the width of the enclosure


def test_a_collision_is_red_and_gets_its_own_section(built, tmp_path):
    project, cad = built
    data = project.model_dump(by_alias=True)
    data["keepout"][0]["allows"] = ()
    data["keepout"][0]["high_mm"] = (0, -9.0, 8.6)
    results, files = draw(Project.model_validate(data), cad, tmp_path / "drawings")
    assert results["assembly.interference"].status == "FAIL"
    assert b"<title>base and cable</title>" in files["collision-0.svg"]
    assert b'class="collision"' in files["iso.svg"]
