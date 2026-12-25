"""Tests for CAD overhang/draft checks, density mass, clearance rules, and STL/3MF (#141)."""

import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.cad import build_part
from morphe.cli import main
from morphe.gates import export_fab
from morphe.models import CheckStatus
from morphe.project import MANIFEST, Part, Project
from morphe.receipt import check_files

SHAPES = """\"\"\"Parametric shapes for overhang, draft, mass, clearance, and mesh tests.\"\"\"

from build123d import Align, Box, Plane, Polygon, Pos, Rectangle, extrude, loft

LOW = (Align.CENTER, Align.CENTER, Align.MIN)


def block(width=20.0, depth=10.0, height=5.0):
    return Box(width, depth, height, align=LOW)


def ledge():
    \"\"\"T-shaped bracket with an unsupported 90-degree horizontal overhang at z=10.\"\"\"
    return Box(10, 10, 10, align=LOW) + Pos(0, 0, 10) * Box(30, 10, 4, align=LOW)


def slope(angle_deg=30.0):
    \"\"\"Trapezoid widening upwards with a 3 mm vertical rim; overhang equals angle_deg.\"\"\"
    import math

    dx = 10.0 * math.tan(math.radians(angle_deg))
    pts = [
        (-5.0, 0.0),
        (5.0, 0.0),
        (5.0 + dx, 10.0),
        (5.0 + dx, 13.0),
        (-5.0 - dx, 13.0),
        (-5.0 - dx, 10.0),
    ]
    return extrude(Plane.XZ * Polygon(*pts, align=None), 10.0, both=True)


def drafted_frustum(draft_deg=5.0):
    \"\"\"Tapered block narrowing upwards with positive draft_deg on all four side walls.\"\"\"
    import math

    inset = 10.0 * math.tan(math.radians(draft_deg))
    bottom = Rectangle(20.0, 20.0)
    top = Pos(0, 0, 10.0) * Rectangle(20.0 - 2 * inset, 20.0 - 2 * inset)
    return loft([bottom, top], ruled=True)
"""


def write_cad_project(
    root: Path,
    manifest_toml: str,
    *,
    density_quote: str | None = "PLA density 1.24 g/cm3, yield strength 40 MPa",
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "cad").mkdir(exist_ok=True)
    (root / "cad/shapes.py").write_text(SHAPES, encoding="utf-8")
    if density_quote is not None:
        (root / "datasheets").mkdir(exist_ok=True)
        (root / "datasheets/mat.md").write_text(density_quote, encoding="utf-8")
        digest = hashlib.sha256(density_quote.encode("utf-8")).hexdigest()
        (root / "ratings.toml").write_text(
            f"""[[document]]
id = "mat"
title = "Material sheet"
components = ["all"]
manufacturer = "Test"
revision = "1"
local_path = "datasheets/mat.md"
sha256 = "{digest}"

[[material]]
name = "PLA"
yield_mpa = {{ value = 40, document = "mat", section = "1", quote = "yield strength 40 MPa" }}
density_g_cm3 = {{ value = 1.24, document = "mat", section = "1", quote = "density 1.24 g/cm3" }}
""",
            encoding="utf-8",
        )
    (root / MANIFEST).write_text(manifest_toml, encoding="utf-8")


def test_process_and_clearance_manifest_validation():
    base = {
        "schema": "morphe.project-v1",
        "name": "demo",
        "revision": "A",
        "part": [
            {
                "name": "p",
                "entrypoint": "cad/shapes.py:block",
                "process": {"kind": "FDM", "min_wall_mm": 1.2},
            }
        ],
    }
    valid = Project.model_validate(base)
    assert valid.parts[0].process.exports == ("step", "stl", "3mf")

    with pytest.raises(ValidationError, match="build_direction"):
        bad = {**base, "part": [{**base["part"][0], "process": {
            "kind": "FDM", "min_wall_mm": 1.2, "build_direction": [0, 0, 0]
        }}]}
        Project.model_validate(bad)

    with pytest.raises(ValidationError, match="step"):
        bad = {**base, "part": [{**base["part"][0], "process": {
            "kind": "FDM", "min_wall_mm": 1.2, "exports": ["stl"]
        }}]}
        Project.model_validate(bad)

    with pytest.raises(ValidationError, match="unique"):
        bad = {
            **base,
            "clearance": [
                {"name": "grip", "a": "p", "b": "p", "min_mm": 5.0, "kind": "ergonomic_grip"},
                {"name": "grip", "a": "p", "b": "p", "min_mm": 5.0},
            ],
        }
        Project.model_validate(bad)


@pytest.mark.integration
def test_overhang_check_passes_safe_slope_and_blocks_steep_overhang(tmp_path):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    write_cad_project(
        tmp_path / "src",
        'schema = "morphe.project-v1"\nname = "demo"\nrevision = "A"\n',
        density_quote=None,
    )
    safe = Part(
        name="safe",
        entrypoint="cad/shapes.py:slope",
        parameters={"angle_deg": 30.0},
        process={"kind": "FDM", "min_wall_mm": 1.2, "max_overhang_deg": 45.0},
    )
    (tmp_path / "out_ok").mkdir()
    res_ok, built_ok = build_part(safe, tmp_path / "src", tmp_path / "out_ok")
    assert res_ok.status == CheckStatus.PASS, res_ok.message
    assert built_ok is not None
    assert built_ok.max_overhang_deg == pytest.approx(30.0, abs=0.2)

    steep = Part(
        name="steep",
        entrypoint="cad/shapes.py:slope",
        parameters={"angle_deg": 60.0},
        process={"kind": "FDM", "min_wall_mm": 1.2, "max_overhang_deg": 45.0},
    )
    (tmp_path / "out_steep").mkdir()
    res_steep, built_steep = build_part(steep, tmp_path / "src", tmp_path / "out_steep")
    assert res_steep.status == CheckStatus.FAIL
    assert "Overhang of 60.0 degrees" in res_steep.message
    assert built_steep is None and res_steep.locations

    horz = Part(
        name="ledge",
        entrypoint="cad/shapes.py:ledge",
        process={"kind": "FDM", "min_wall_mm": 1.2, "max_overhang_deg": 45.0},
    )
    (tmp_path / "out_ledge").mkdir()
    res_ledge, built_ledge = build_part(horz, tmp_path / "src", tmp_path / "out_ledge")
    assert res_ledge.status == CheckStatus.FAIL
    assert "Overhang of 90.0 degrees" in res_ledge.message
    assert built_ledge is None
    assert any(loc.z_mm == pytest.approx(10.0) for loc in res_ledge.locations)


@pytest.mark.integration
def test_draft_angle_check_blocks_vertical_walls_and_passes_tapered(tmp_path):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    write_cad_project(
        tmp_path / "src",
        'schema = "morphe.project-v1"\nname = "demo"\nrevision = "A"\n',
        density_quote=None,
    )
    vertical = Part(
        name="vertical",
        entrypoint="cad/shapes.py:block",
        process={"kind": "CNC", "min_wall_mm": 1.2, "min_draft_deg": 2.0},
    )
    (tmp_path / "out_v").mkdir()
    res_v, built_v = build_part(vertical, tmp_path / "src", tmp_path / "out_v")
    assert res_v.status == CheckStatus.FAIL
    assert "Draft angle of 0.0 degrees" in res_v.message
    assert built_v is None and res_v.locations

    drafted = Part(
        name="drafted",
        entrypoint="cad/shapes.py:drafted_frustum",
        parameters={"draft_deg": 5.0},
        process={"kind": "CNC", "min_wall_mm": 1.2, "min_draft_deg": 2.0},
    )
    (tmp_path / "out_d").mkdir()
    res_d, built_d = build_part(drafted, tmp_path / "src", tmp_path / "out_d")
    assert res_d.status == CheckStatus.PASS, res_d.message
    assert built_d is not None and built_d.min_draft_deg == pytest.approx(5.0, abs=0.2)


@pytest.mark.integration
def test_density_mass_reporting_budget_and_stl_3mf_fab_export(tmp_path):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    from build123d import Mesher, Unit

    root = tmp_path / "proj"
    manifest = """schema = "morphe.project-v1"
name = "mass-demo"
revision = "A"
ratings = "ratings.toml"

[[part]]
name = "body"
entrypoint = "cad/shapes.py:block"
parameters = { width = 20.0, depth = 10.0, height = 5.0 }
material = "PLA"
max_mass_g = 2.0
process = { kind = "FDM", min_wall_mm = 1.2, max_overhang_deg = 45.0 }
"""
    write_cad_project(root, manifest)
    report = export_fab(root, root / "build/export")
    assert report.exit_code == 0, report.results

    cad_check = next(r for r in report.results if r.check_id == "cad.geometry.body")
    built = json.loads(cad_check.evidence[0])
    # 20 * 10 * 5 = 1000 mm3 = 1.0 cm3 -> 1.24 g
    assert built["density_g_cm3"] == pytest.approx(1.24)
    assert built["mass_g"] == pytest.approx(1.24, abs=1e-4)
    assert "mass 1.240 g" in cad_check.message

    fab = root / "build/export/fab"
    manifest_data = json.loads((fab / "manifest.json").read_text())
    for rel in ("cad/body.step", "cad/body.stl", "cad/body.3mf"):
        assert rel in manifest_data["files"]
        assert (fab / rel).is_file()
    with zipfile.ZipFile(fab / "cad/body.3mf") as zf:
        assert "3D/3dmodel.model" in zf.namelist()
    loaded = Mesher(unit=Unit.MM).read(str(fab / "cad/body.3mf"))
    assert len(loaded) == 1
    assert check_files(root / "build/export").project == "mass-demo"

    # Sabotage: tamper with exported 3MF breaks receipt verification
    (fab / "cad/body.3mf").write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="cad/body.3mf"):
        check_files(root / "build/export")

    # Sabotage: tighten max_mass_g below 1.24 g blocks export-fab
    (root / MANIFEST).write_text(manifest.replace("max_mass_g = 2.0", "max_mass_g = 1.0"))
    blocked = export_fab(root, root / "build/export-heavy")
    assert blocked.exit_code == 1
    assert not (root / "build/export-heavy/fab").exists()
    heavy_check = next(r for r in blocked.results if r.check_id == "cad.geometry.body")
    assert "exceeds maximum 1 g" in heavy_check.message


@pytest.mark.integration
def test_ergonomic_and_fastener_clearance_gate(tmp_path, capsys):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    root = tmp_path / "clearance-demo"
    manifest = """schema = "morphe.project-v1"
name = "clearance-demo"
revision = "A"

[[part]]
name = "base"
entrypoint = "cad/shapes.py:block"
parameters = { width = 20.0, depth = 10.0, height = 5.0 }
process = { kind = "FDM", min_wall_mm = 1.2 }
at = [0, 0, 0]

[[part]]
name = "handle"
entrypoint = "cad/shapes.py:block"
parameters = { width = 20.0, depth = 10.0, height = 5.0 }
process = { kind = "FDM", min_wall_mm = 1.2 }
at = [0, 0, 20]

[[clearance]]
name = "finger-grip"
a = "base"
b = "handle"
min_mm = 12.0
kind = "ergonomic_grip"
"""
    write_cad_project(root, manifest, density_quote=None)
    # Gap between z=5 (top of base) and z=20 (bottom of handle) is 15 mm >= 12 mm -> PASS
    assert main(["export-fab", str(root)]) == 0
    passed = json.loads(capsys.readouterr().out)
    grip = next(r for r in passed["results"] if r["check_id"] == "assembly.clearance.finger-grip")
    assert grip["status"] == "PASS"
    assert json.loads(grip["evidence"][0])["distance_mm"] == pytest.approx(15.0, abs=1e-4)
    assert (root / "build/export/fab/cad/handle.3mf").is_file()

    # Sabotage: move handle closer (gap = 5 mm < 12 mm) -> FAIL and block export-fab
    (root / MANIFEST).write_text(manifest.replace("at = [0, 0, 20]", "at = [0, 0, 10]"))
    assert main(["export-fab", str(root), "--output", str(root / "build/too-close")]) == 1
    failed = json.loads(capsys.readouterr().out)
    grip_fail = next(
        r for r in failed["results"] if r["check_id"] == "assembly.clearance.finger-grip"
    )
    assert grip_fail["status"] == "FAIL"
    assert "5.0000 mm apart, at least 12 mm required" in grip_fail["message"]
    assert not (root / "build/too-close/fab").exists()
