from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.mechanical.interference import allowed_mm3, label_bodies, model_file
from morphe.project import Project

NODE = Path(__file__).parents[1] / "examples/reference-node"
BOARD = NODE / "node.kicad_pcb"


def test_every_component_gets_its_own_body(tmp_path):
    bodies = label_bodies(BOARD, tmp_path, ())
    assert sorted(bodies.values()) == ["C1", "C14", "C2", "J1", "R1", "R2", "U1", "U2"]
    for label in bodies:
        assert (tmp_path / f"{label}.step").is_file()
    changed = (tmp_path / BOARD.name).read_text()
    assert changed.count("/body-") == 8 and "/models/" not in changed


@pytest.mark.parametrize(
    "old, new, message",
    [
        ("${KIPRJMOD}/models/CP_D6.3", "${KIPRJMOD}/models/none", "No STEP file"),
        ("${KIPRJMOD}/models/CP_D6.3", "${OTHER}/CP_D6.3", "Unknown variable"),
        ('CP_D6.3.step"', 'CP_D6.3.step"\n(hide yes)', "hidden 3D model"),
        ("(attr board_only exclude_from_pos_files exclude_from_bom)", "", "No 3D model for H"),
        ("(kicad_pcb", "((kicad_pcb", "Unbalanced"),
        ("(kicad_pcb", ")(kicad_pcb", "Unbalanced"),
    ],
)
def test_a_body_that_kicad_would_leave_out_is_an_error(tmp_path, old, new, message):
    text = BOARD.read_text()
    assert old in text
    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "in/models").symlink_to(NODE / "models")
    board = tmp_path / "in/node.kicad_pcb"
    board.write_text(text.replace(old, new, 1))
    with pytest.raises(ValueError, match=message):
        label_bodies(board, tmp_path / "out", ())


def test_flat_components_are_named(tmp_path):
    with pytest.raises(ValueError, match="does not have: FID1"):
        label_bodies(BOARD, tmp_path, ("FID1",))


def test_library_models_prefer_step_files(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(tmp_path))
    (tmp_path / "R.step").write_text("")
    assert model_file("${KICAD10_3DMODEL_DIR}/R.wrl", BOARD) == tmp_path / "R.step"


def test_only_declared_overlaps_are_allowed():
    project = Project.load(NODE)
    assert allowed_mm3(project, "base", "screw#3") == 9
    assert allowed_mm3(project, "lid", "screw#3") == 0
    assert allowed_mm3(project, "J1", "cable") == float("inf")
    assert allowed_mm3(project, "base", "cable") == 0
    assert allowed_mm3(project, "C14", "lid") == 0


@pytest.mark.parametrize(
    "change",
    [
        {"keepout": [{"name": "x", "low_mm": [0, 0, 0], "high_mm": [1, 0, 1]}]},
        {"keepout": [{"name": "board", "low_mm": [0, 0, 0], "high_mm": [1, 1, 1]}]},
        {"hardware": [{"name": "s", "entrypoint": "a.py:s", "at": []}]},
        {
            "hardware": [
                {"name": "s", "entrypoint": "a.py:s", "at": [[0, 0, 0]], "cuts_into": {"no": 1}}
            ]
        },
    ],
)
def test_wrong_assemblies_are_refused(change):
    with pytest.raises(ValidationError):
        Project.model_validate(
            {"schema": "morphe.project-v1", "name": "x", "revision": "A", **change}
        )
