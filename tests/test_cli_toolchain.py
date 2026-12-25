"""Tests for root .mise.toml and the build, interference, and serve CLI subcommands (#140)."""

import json
import tomllib
from pathlib import Path

import pytest

from morphe.cli import main
from morphe.gates import init_project
from morphe.models import CheckResult, CheckStatus, VerificationReport

ROOT = Path(__file__).resolve().parents[1]


def test_mise_toml_pins_toolchain():
    mise = ROOT / ".mise.toml"
    assert mise.is_file(), "Root .mise.toml must exist"
    text = mise.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    tools = data["tools"]
    major, minor = (int(part) for part in str(tools["python"]).split(".")[:2])
    assert (major, minor) >= (3, 12)
    assert "uv" in tools and tools["uv"]
    for binary in ("kicad-cli", "gmsh", "calculix"):
        assert binary in text.lower()


def test_help_lists_spec_subcommands(capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["--help"])
    assert stopped.value.code == 0
    help_text = capsys.readouterr().out
    for subcommand in ("init", "doctor", "build", "verify", "interference", "export-fab", "serve"):
        assert subcommand in help_text


def test_build_subcommand_invokes_build_project(tmp_path, monkeypatch, capsys):
    seen = {}

    def fake_build(project: Path, output: Path) -> VerificationReport:
        seen["project"] = project
        seen["output"] = output
        return VerificationReport(
            input_digest="a" * 64,
            results=(
                CheckResult(
                    check_id="cad.geometry.plate",
                    name="Geometry of plate",
                    status=CheckStatus.PASS,
                    message="Closed solid",
                ),
            ),
        )

    monkeypatch.setattr("morphe.cli.build_project", fake_build)
    code = main(["build", str(tmp_path)])
    assert code == 0
    assert seen["project"] == tmp_path
    assert seen["output"] == tmp_path / "build" / "cad"
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["check_id"] == "cad.geometry.plate"

    custom = tmp_path / "build" / "custom-cad"
    assert main(["build", str(tmp_path), "--output", str(custom)]) == 0
    assert seen["output"] == custom
    capsys.readouterr()


def test_interference_subcommand_invokes_interference_project(tmp_path, monkeypatch, capsys):
    seen = {}

    def fake_interference(
        project: Path, output: Path, *, cad: Path | None = None, drawings: bool = False
    ) -> VerificationReport:
        seen.update(project=project, output=output, cad=cad, drawings=drawings)
        return VerificationReport(
            input_digest="b" * 64,
            results=(
                CheckResult(
                    check_id="assembly.interference",
                    name="Interference",
                    status=CheckStatus.PASS,
                    message="No collision",
                ),
            ),
        )

    monkeypatch.setattr("morphe.cli.interference_project", fake_interference)
    cad_dir = tmp_path / "build" / "cad"
    code = main(
        [
            "interference",
            str(tmp_path),
            "--cad",
            str(cad_dir),
            "--drawings",
        ]
    )
    assert code == 0
    assert seen == {
        "project": tmp_path,
        "output": tmp_path / "build" / "interference",
        "cad": cad_dir,
        "drawings": True,
    }
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["check_id"] == "assembly.interference"


def test_serve_subcommand_delegates_to_server_main(monkeypatch):
    captured = {}

    def fake_server_main(argv=None):
        captured["argv"] = argv
        return 0

    monkeypatch.setattr("morphe.server.main", fake_server_main)
    code = main(["serve", "--stdio", "--projects", "/p", "--state", "/s", "--port", "8250"])
    assert code == 0
    assert captured["argv"] == ["--stdio", "--projects", "/p", "--state", "/s", "--port", "8250"]


def test_serve_subcommand_passes_help_to_server_main(capsys):
    pytest.importorskip("mcp", reason="Optional server extra unavailable")
    with pytest.raises(SystemExit) as stopped:
        main(["serve", "--help"])
    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert "morphe-mcp" in out and "--projects" in out and "--state" in out


@pytest.mark.integration
def test_build_and_interference_end_to_end(tmp_path, capsys):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    root = tmp_path / "demo"
    init_project(root, "demo")
    assert main(["build", str(root)]) == 0
    built_report = json.loads(capsys.readouterr().out)
    assert [r["check_id"] for r in built_report["results"]] == ["cad.geometry.plate"]
    assert (root / "build/cad/plate.step").is_file()

    assert main(["interference", str(root), "--cad", str(root / "build/cad"), "--drawings"]) == 0
    inter_report = json.loads(capsys.readouterr().out)
    checks = {r["check_id"]: r["status"] for r in inter_report["results"]}
    assert checks["assembly.interference"] == "PASS"
    assert checks["assembly.drawings"] == "PASS"
    assert (root / "build/interference/colliders.glb").is_file()
