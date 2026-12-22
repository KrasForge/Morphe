"""The reference node exports; every broken version of it does not."""

import json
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
        "cad.geometry.base": "PASS",
        "cad.geometry.lid": "PASS",
        "fab.export": "PASS",
    }
    manifest = json.loads((output / "fab/manifest.json").read_text())
    assert manifest["verification"] == file_digest(output / "verification.json")
    assert {"board.step", "bom.csv", "positions.csv", "cad/base.step", "cad/lid.step"} < set(
        manifest["files"]
    )
    for name, digest in manifest["files"].items():
        assert file_digest(output / "fab" / name) == digest
    assert "C14" in (output / "fab/bom.csv").read_text()


@pytest.mark.parametrize("mutation", MUTATIONS, ids=lambda m: m.name)
def test_sabotage_blocks_the_export(node, capsys, mutation):
    mutation.apply(node)
    code, results, output = export(node, capsys)
    assert code != 0
    assert sorted(p.name for p in output.iterdir()) == ["board", "cad", "verification.json"]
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
