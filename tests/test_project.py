import json
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.cli import main
from morphe.gates import STARTER, init_project, sources, verify_project
from morphe.project import MANIFEST, Project
from scripts.write_schemas import (
    CHECK_INPUTS,
    DIRECTORY,
    PLANNED_INPUTS,
    SCHEMAS,
    input_text,
    text,
)


def manifest(**part):
    data = tomllib.loads(STARTER[MANIFEST].format(name="demo"))
    data["part"][0].update(part)
    return data


def test_schemas_are_current():
    for name, model in SCHEMAS.items():
        assert (DIRECTORY / name).read_text() == text(model), "run scripts/write_schemas.py"
    for name, model in (CHECK_INPUTS | PLANNED_INPUTS).items():
        assert (DIRECTORY / name).read_text() == input_text(model), "run scripts/write_schemas.py"


@pytest.mark.parametrize(
    "part",
    [
        {"process": {"kind": "FDM"}},
        {"process": {"kind": "FDM", "min_wall_mm": 0}},
        {"process": {"kind": "casting", "min_wall_mm": 1}},
        {"entrypoint": "../outside.py:part"},
        {"entrypoint": "/etc/part.py:part"},
        {"entrypoint": "part.py"},
        {"name": "Not a name"},
        {"unknown": 1},
        {"envelope_mm": [1, 2]},
    ],
)
def test_invalid_manifests_are_refused(part):
    Project.model_validate(manifest())
    with pytest.raises(ValidationError):
        Project.model_validate(manifest(**part))


def test_part_names_are_unique():
    data = manifest()
    data["part"] *= 2
    with pytest.raises(ValidationError, match="unique"):
        Project.model_validate(data)


def test_sources_bind_every_file(tmp_path):
    init_project(tmp_path, "demo")
    (tmp_path / "build").mkdir()
    (tmp_path / "build/old.step").write_text("generated")
    assert set(sources(tmp_path)) == {MANIFEST, "cad/plate.py"}
    (tmp_path / "link").symlink_to("/etc/hostname")
    with pytest.raises(ValueError, match="link"):
        sources(tmp_path)


def test_output_never_lands_among_the_sources(tmp_path):
    init_project(tmp_path, "demo")
    with pytest.raises(ValueError, match="build"):
        verify_project(tmp_path, tmp_path / "out")


def test_a_project_without_gates_does_not_pass(tmp_path, capsys):
    (tmp_path / MANIFEST).write_text('schema = "morphe.project-v1"\nname = "x"\nrevision = "A"\n')
    assert main(["verify", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["results"] == []
    assert main(["verify", str(tmp_path / "missing")]) == 1


def test_init_keeps_existing_files(tmp_path):
    assert main(["init", str(tmp_path), "--name", "demo"]) == 0
    before = Path(tmp_path / MANIFEST).read_text()
    assert main(["init", str(tmp_path), "--name", "other"]) == 1
    assert Path(tmp_path / MANIFEST).read_text() == before


def test_engine_boundary_has_only_canonical_reference_node():
    root = Path(__file__).resolve().parents[1]
    assert [p.name for p in sorted((root / "examples").iterdir())] == ["reference-node"]
    assert not (root / "hardware").exists()
    assert not list((root / "config/integrations").glob("freecad*"))
    assert not list((root / "scripts").glob("qualify_freecad*"))
