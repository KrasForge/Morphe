"""The geometry gate against sound and broken parts, with the real OpenCASCADE kernel."""

from pathlib import Path

import pytest

from morphe.cad import build_part, build_parts
from morphe.cli import main
from morphe.models import CheckStatus
from morphe.project import Part, Project

SHAPES = Path(__file__).parent / "fixtures/cad"
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def geometry():
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")


def check(tmp_path, function, parameters=None, **settings):
    part = Part(
        name="part",
        entrypoint=f"shapes.py:{function}",
        parameters=parameters or {},
        process={"kind": "FDM", "min_wall_mm": 1.2},
        **settings,
    )
    return build_part(part, SHAPES, tmp_path)


@pytest.mark.parametrize(
    ("function", "parameters", "wall"),
    [
        ("tray", {}, 2.0),
        ("pin", {"diameter": 3.0}, 2.0),
        ("hole_near_wall", {"web": 1.5}, 1.5),
        ("filleted", {}, None),
        ("groove", {}, None),
        ("slot", {}, None),
    ],
)
def test_sound_parts(tmp_path, function, parameters, wall):
    result, built = check(tmp_path, function, parameters)
    assert result.status == CheckStatus.PASS, result.message
    assert built.thinnest_wall_mm == (wall and pytest.approx(wall, abs=1e-4))
    assert (tmp_path / built.step).is_file()


@pytest.mark.parametrize(
    ("function", "parameters", "message", "point"),
    [
        ("crossing_loft", {}, "cuts itself", None),
        ("touching", {}, "Edge shared by 4 faces", (5, 5, 0)),
        ("wedge", {}, "Knife edge of 8.5 degrees", (20, -5, 0)),
        ("tray", {"wall": 0.8}, "Wall of 0.8000 mm", None),
        ("tray", {"floor": 0.5}, "Wall of 0.5000 mm", None),
        ("pin", {}, "Wall of 1.0000 mm", None),
        ("hole_near_wall", {}, "Wall of 0.5000 mm", (10, 0, 2.5)),
        ("slot", {"width": 18.5}, "Wall of 0.7500 mm", None),
        ("open_shell", {}, "not watertight", None),
        ("reversed_box", {}, "without positive volume", (0, 0, 0)),
        ("two_boxes", {}, "2 solids instead of 1", (20, 0, 0)),
        ("with_loose_face", {}, "outside of any solid", (20, 0, 0)),
    ],
)
def test_broken_parts_fail_with_coordinates(tmp_path, function, parameters, message, point):
    result, built = check(tmp_path, function, parameters)
    assert result.status == CheckStatus.FAIL
    assert message in result.message
    assert built is None and not list(tmp_path.iterdir())
    points = [(p.x_mm, p.y_mm, p.z_mm) for p in result.locations]
    assert points
    if point:
        assert any(p == pytest.approx(point, abs=1e-6) for p in points), points


def test_envelope(tmp_path):
    result, _ = check(tmp_path, "tray", envelope_mm=(30, 30, 30))
    assert result.status == CheckStatus.FAIL and "envelope" in result.message
    assert check(tmp_path, "tray", envelope_mm=(40, 30, 15))[0].status == CheckStatus.PASS


@pytest.mark.parametrize("function", ["nothing", "center", "absent"])
def test_a_module_that_gives_no_shape_is_an_error(tmp_path, function):
    assert check(tmp_path, function)[0].status == CheckStatus.ERROR


def test_a_model_that_changes_between_builds_fails(tmp_path):
    result, _ = check(tmp_path, "unstable")
    assert result.status == CheckStatus.FAIL and "differ" in result.message


def test_measurements_and_identical_files(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _, one = check(tmp_path / "a", "tray")
    _, two = check(tmp_path / "b", "tray")
    assert one == two
    assert one.volume_mm3 == pytest.approx(40 * 30 * 15 - 36 * 26 * 13)
    low, high = one.bounding_box_mm
    assert (*low, *high) == pytest.approx((-20, -15, 0, 20, 15, 15), abs=1e-6)
    assert one.center_of_mass_mm[:2] == pytest.approx((0, 0), abs=1e-9)


def test_missing_kernel_blocks(tmp_path):
    project = Project.model_validate(
        {
            "schema": "morphe.project-v1",
            "name": "x",
            "revision": "A",
            "part": [
                {
                    "name": "p",
                    "entrypoint": "shapes.py:tray",
                    "process": {"kind": "FDM", "min_wall_mm": 1.2},
                }
            ],
        }
    )
    results, built = build_parts(project, SHAPES, tmp_path, python="/bin/false")
    assert [r.status for r in results] == [CheckStatus.ERROR] and not built


def test_a_new_project_verifies(tmp_path):
    root = tmp_path / "demo"
    assert main(["init", str(root)]) == 0
    assert main(["verify", str(root)]) == 0
    assert (root / "build/verify/cad/plate.step").is_file()
    assert (root / "build/verify/verification.json").is_file()
