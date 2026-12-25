"""The reference node exports; every broken version of it does not."""

import json
import math
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "sabotage"))

from mutations import MUTATIONS  # noqa: E402

from morphe.cli import main  # noqa: E402
from morphe.models.provenance import file_digest  # noqa: E402

NODE = Path(__file__).parents[1] / "examples/reference-node"
pytestmark = pytest.mark.integration


@pytest.fixture
def node(tmp_path):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    if not shutil.which("kicad-cli"):
        pytest.skip("Actual KiCad runtime unavailable")
    root = tmp_path / "node"
    shutil.copytree(NODE, root, ignore=shutil.ignore_patterns("build", "*.kicad_prl"))
    return root


def export(root, capsys):
    code = main(["export-fab", str(root)])
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads((root / "build/export/verification.json").read_text())
    return code, printed["results"], root / "build/export"


def test_the_reference_node_exports(node, capsys):
    code, results, output = export(node, capsys)
    assert code == 0, results
    assert {r["check_id"]: r["status"] for r in results} == {
        "schematic.erc": "PASS",
        "pcb.drc": "PASS",
        "fpga.pins.U1": "PASS",
        "bom.ratings": "PASS",
        "bom.materials": "PASS",
        "bom.integrity": "PASS",
        "bom.parity": "PASS",
        "bom.pins": "PASS",
        "bom.derating": "PASS",
        "cad.geometry.base": "PASS",
        "cad.geometry.lid": "PASS",
        "cad.geometry.screw": "PASS",
        "assembly.interference": "PASS",
        "assembly.drawings": "PASS",
        "assembly.colliders": "PASS",
        "fab.export": "PASS",
    }
    manifest = json.loads((output / "fab/manifest.json").read_text())
    assert manifest["verification"] == file_digest(output / "verification.json")
    assert {
        "board.step",
        "bom.json",
        "kicad-bom.csv",
        "positions.csv",
        "cad/base.step",
        "cad/base.stl",
        "cad/base.3mf",
        "cad/lid.step",
        "cad/lid.stl",
        "cad/lid.3mf",
    } < set(manifest["files"])
    for name, digest in manifest["files"].items():
        assert file_digest(output / "fab" / name) == digest
    bom = json.loads((output / "fab/bom.json").read_text())
    lines = {line["references"][0]: line for line in bom["lines"]}
    assert lines["screw#1"]["quantity"] == 4 and lines["screw#1"]["kind"] == "hardware"
    assert lines["base"]["material"] == "SYNTHETIC-PLASTIC"
    assert lines["C14"]["limits"][0]["used"] == 3.3


@pytest.mark.parametrize("mutation", MUTATIONS, ids=lambda m: m.name)
def test_sabotage_blocks_the_export(node, capsys, mutation):
    mutation.apply(node)
    code, results, output = export(node, capsys)
    assert code != 0
    # Reports and drawings of the failure, but nothing that could be manufactured.
    assert {p.name for p in output.iterdir()} <= {
        "board",
        "bom.json",
        "cad",
        "colliders.glb",
        "drawings",
        "verification.json",
    }
    blocked = {r["check_id"] for r in results if r["status"] not in ("PASS", "NOT_APPLICABLE")}
    assert mutation.check in blocked, results
    text = [f"{r['name']} {r['message']}" for r in results if r["status"] != "PASS"]
    assert any(mutation.finding in line for line in text), text


def test_a_missing_tool_blocks_the_export(node, capsys, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    code, results, output = export(node, capsys)
    assert code != 0 and not (output / "fab").exists()
    assert {r["status"] for r in results if r["check_id"] in ("schematic.erc", "pcb.drc")} == {
        "ERROR"
    }


def test_violations_say_where(node, capsys):
    by_name = {m.name: m for m in MUTATIONS}
    by_name["open_pin"].apply(node)
    by_name["trace_too_close"].apply(node)
    _, results, _ = export(node, capsys)
    found = {r["name"]: r["locations"] for r in results if r["locations"]}

    def place(location):
        return tuple(location[k] for k in ("x_mm", "y_mm", "layer", "net", "severity"))

    # Drawn at (53.34, 63.5). See erc_scale: versions of KiCad report this differently.
    assert place(found["pin_not_connected"][0]) == (53.34, 63.5, None, None, "error")
    assert [place(x) for x in found["clearance"]] == [
        (21.5, 16.865, "F.Cu,F.Mask,F.Paste", "RX", "error"),
        (17.175, 15.595, "F.Cu", "TX", "error"),
    ]


def test_the_collision_is_measured(node, capsys):
    next(m for m in MUTATIONS if m.name == "capacitor_hits_lid").apply(node)
    _, results, output = export(node, capsys)
    drawn = (output / "drawings/collision-0.svg").read_text()
    assert "<title>C14 and lid</title>" in drawn and 'class="collision"' in drawn
    (collision,) = [r for r in results if r["name"] == "Collision"]
    assert collision["affected_objects"] == ["C14", "lid"]
    measured = json.loads(collision["evidence"][0])
    # KiCad seats bodies 0.01 mm lower than the nominal surface of the board.
    assert measured["collision_volume_mm3"] == pytest.approx(math.pi * 3.15**2 * 0.1, rel=0.15)
    assert collision["locations"][0]["x_mm"] == pytest.approx(16, abs=0.01)
    assert collision["locations"][0]["y_mm"] == pytest.approx(-5, abs=0.01)
