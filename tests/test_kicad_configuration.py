from pathlib import Path

import morphe.kicad
from morphe.kicad import configuration

EXAMPLES = Path(__file__).parents[1] / "examples"


def test_personal_settings_are_not_used(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_CONFIG_HOME", "/home/somebody/.config/kicad")
    environment = configuration(tmp_path / "own", EXAMPLES / "reference-node")
    assert environment["KICAD_CONFIG_HOME"] == str(tmp_path / "own")
    assert not list((tmp_path / "own").iterdir())  # the project brings all its libraries


def test_a_project_can_use_the_libraries_of_kicad(tmp_path, monkeypatch):
    (tmp_path / "template").mkdir()
    for name in ("fp-lib-table", "sym-lib-table"):
        (tmp_path / "template" / name).write_text(name)
    monkeypatch.setattr(morphe.kicad, "TEMPLATES", tmp_path / "template")
    project = tmp_path / "project"
    project.mkdir()
    (project / "a.kicad_sch").write_text('(kicad_sch (symbol (lib_id "Device:R")))')
    configuration(tmp_path / "own", project)
    assert (tmp_path / "own/10.0/sym-lib-table").read_text() == "sym-lib-table"
    (project / "sym-lib-table").write_text('(sym_lib_table (lib (name "Device")(type "KiCad")))')
    configuration(tmp_path / "other", project)
    assert not list((tmp_path / "other").iterdir())
