"""Stress of a held beam, whose results can be calculated by hand."""

import json
import os
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.bom.ratings import Ratings
from morphe.cad import build_parts
from morphe.cli import main
from morphe.fea import check_cases, deck, read_frd, real
from morphe.fea.mesh import Mesh
from morphe.project import Project

ROOT = Path(__file__).parent / "fixtures/fea"
END = [[50, -5, -2.5], [50, 5, 2.5]]


def project(**change):
    data = Project.load(ROOT).model_dump(by_alias=True)
    data["fea"][0].update(change)
    return Project.model_validate(data)


@pytest.fixture(scope="module")
def cad(tmp_path_factory):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    directory = tmp_path_factory.mktemp("cad")
    ((result,), _) = build_parts(project(), ROOT, directory)
    assert result.status == "PASS"
    return directory


@pytest.fixture
def solver():
    if not (shutil.which("gmsh") and shutil.which("ccx")):
        # The CI job that installs them must not pass by skipping.
        assert not os.environ.get("MORPHE_REQUIRE_FEA"), "Gmsh and CalculiX are missing"
        pytest.skip("Gmsh or CalculiX unavailable")


def solve(cad, **change):
    (result,) = check_cases(project(**change), ROOT, cad)
    return result, json.loads(result.evidence[0]) if result.evidence else {}


@pytest.mark.integration
def test_an_overloaded_bracket_fails(cad, solver):
    result, data = solve(cad)
    assert result.status == "FAIL"
    assert data["safety_factor"] == pytest.approx(1.1, abs=0.02)
    assert "at least 2 required" in result.message and result.locations
    # 6 F l / (b h^2) and F l^3 / (3 E I)
    assert data["von_mises_max_mpa"] == pytest.approx(6 * 30.8 * 50 / 250, rel=0.05)
    inertia = 10 * 5**3 / 12
    assert data["displacement_max_mm"] == pytest.approx(30.8 * 50**3 / (6000 * inertia), rel=0.03)


@pytest.mark.integration
def test_a_light_load_passes(cad, solver):
    result, data = solve(cad, load=[{"face": END, "force_n": [0, 0, -10]}])
    assert result.status == "PASS" and data["safety_factor"] == pytest.approx(3.39, abs=0.1)


@pytest.mark.integration
def test_tension_and_heat(cad, solver):
    _, pulled = solve(cad, load=[{"face": END, "force_n": [1000, 0, 0]}])
    assert pulled["displacement_max_mm"] == pytest.approx(0.5, rel=0.02)
    _, heated = solve(cad, load=[], temperature_c=60.0)
    # Along the beam it grows by 0.2 mm, and a little towards the sides of its end.
    assert heated["displacement_max_mm"] == pytest.approx(0.2, rel=0.05)


@pytest.mark.integration
def test_a_box_without_a_face_is_an_error(cad, solver):
    result, _ = solve(cad, fixed=[[9, 9, 9], [10, 10, 10]])
    assert result.status == "ERROR" and "No face" in result.message


def test_a_missing_solver_is_recorded_or_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    (required,) = check_cases(project(), ROOT, tmp_path)
    assert required.status == "FAIL" and "SKIPPED_MISSING_BINARY" in required.message
    (optional,) = check_cases(project(required=False), ROOT, tmp_path)
    assert optional.status == "SKIP"
    assert optional.message == "SKIPPED_MISSING_BINARY: gmsh, ccx"


@pytest.mark.integration
@pytest.mark.parametrize("required", [True, False])
def test_export_without_solver(cad, tmp_path, monkeypatch, capsys, required):
    monkeypatch.setenv("PATH", "/nonexistent")
    root = tmp_path / "bracket"
    shutil.copytree(ROOT, root)
    manifest = root / "morphe.toml"
    text = manifest.read_text().replace(
        "target_sf", f"required = {str(required).lower()}\ntarget_sf"
    )
    manifest.write_text(text)
    code = main(["export-fab", str(root)])
    capsys.readouterr()
    fab = root / "build/export/fab"
    if required:
        assert code == 1 and not fab.exists()
    else:
        assert code == 2  # not everything was checked, and the files say so
        skipped = json.loads((fab / "manifest.json").read_text())["skipped"]
        assert skipped == ["fea.tip-load: SKIPPED_MISSING_BINARY: gmsh, ccx"]


@pytest.fixture
def pretend_solver(tmp_path, monkeypatch):
    for name in ("gmsh", "ccx"):
        (tmp_path / name).write_text("#!/bin/sh\nexit 1\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "arm.step").write_text("not read")
    return tmp_path


def test_uncited_material_values_fail(pretend_solver):
    data = Project.load(ROOT).model_dump(by_alias=True)
    data["part"][0]["material"] = "other"
    (result,) = check_cases(Project.model_validate(data), ROOT, pretend_solver)
    assert result.status == "FAIL" and "No cited material" in result.message
    data["part"][0]["material"], data["ratings"] = "plastic", None
    (result,) = check_cases(Project.model_validate(data), ROOT, pretend_solver)
    assert result.status == "FAIL" and "No cited material" in result.message


def test_a_failing_mesher_is_an_error(pretend_solver):
    (result,) = check_cases(project(), ROOT, pretend_solver)
    assert result.status == "ERROR" and "Gmsh failed" in result.message


@pytest.mark.parametrize(
    "change",
    [{"load": []}, {"part": "none"}, {"target_sf": 1}, {"mesh_mm": 0}, {"load": [{"face": END}]}],
)
def test_wrong_cases_are_refused(change):
    with pytest.raises(ValidationError):
        project(**change)


def test_loads_and_numbers():
    nodes = {
        n: (float(x), float(y), 0.0)
        for n, (x, y) in enumerate([(0, 0), (3, 0), (0, 3), (1.5, 0), (1.5, 1.5), (0, 1.5)], 1)
    }
    nodes |= {n: (0.0, 0.0, float(n)) for n in range(7, 11)}
    mesh = Mesh(
        nodes=nodes,
        tetrahedra=(tuple(range(1, 11)),),
        faces={"fixed": ((1, 2, 3, 4, 5, 6),), "load0": ((1, 2, 3, 4, 5, 6),)},
    )
    assert mesh.shares("load0") == pytest.approx({4: 1 / 3, 5: 1 / 3, 6: 1 / 3})
    material = Ratings.load(ROOT, "ratings.toml").materials[0]
    text = deck(mesh, project().fea[0], material)
    assert text.count("-1.0266666667e+01") == 3
    assert len(real(-1.2345678901234567e-123)) <= 20
    # Columns touch when a value is negative.
    frd = " -4  STRESS      6    1\n -1         7" + "-1.00000E+00" * 6 + "\n -3\n"
    assert read_frd(frd) == {"STRESS": {7: (-1.0,) * 6}}
