"""Tests for MORPHE-103: bridging `morphe.toml` into `morphe release` / `ReleaseProject`."""

import base64
import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from morphe.cli import main
from morphe.config import load_yaml
from morphe.models import CheckResult, VerificationReport
from morphe.models.engineering import Review
from morphe.models.provenance import canonical_digest, file_digest
from morphe.release import GateConfig
from morphe.release.artifacts import Manifest
from morphe.release.attestations import Attestation, TrustedSigner
from morphe.release.coordinator import ReleaseProject, finalize_release, identify, release
from morphe.verification.process import ProcessResult

ROOT = Path(__file__).resolve().parents[1]


def _sign(private, gate, digest, evidence=("fixture",)):
    now = datetime.now(UTC)
    value = Attestation(
        issuer="independent",
        purpose="approval",
        check_id=gate,
        input_digest=digest,
        reason="Synthetic contract-test approval",
        evidence=evidence,
        issued_at=now,
        expires_at=now + timedelta(hours=1),
        signature_base64="",
    )
    return value.model_copy(
        update={"signature_base64": base64.b64encode(private.sign(value.payload())).decode()}
    )


class _FakeExporter:
    def check(self, kind, source, output, **kwargs):
        return ProcessResult(command=("fake",), exit_code=0, input_digest="a" * 64)

    def export(self, kind, source, output, **kwargs):
        if kind in {"gerbers", "drill"}:
            output.mkdir()
            if kind == "gerbers":
                for layer in kwargs["layers"]:
                    (output / ("board-" + layer.replace(".", "_") + ".gbr")).write_text(
                        "%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,"
                        + {
                            "F.Cu": "Copper,L1,Top",
                            "B.Cu": "Copper,L2,Bot",
                            "Edge.Cuts": "Profile,NP",
                        }[layer]
                        + "*%\nM02*\n"
                    )
            else:
                (output / "board.drl").write_text("M48\nMETRIC\n%\nM30\n")
            files = tuple(output.iterdir())
        else:
            output.write_text(
                "ISO-10303-21;\nDATA;\n#1=SI_UNIT(.MILLI.,.METRE.);\nENDSEC;\nEND-ISO-10303-21;\n"
                if kind == "step"
                else "Ref,PosX,PosY,Rot,Side\nR1,1,1,0,top\n"
            )
            files = (output,)
        return ProcessResult(
            command=("fake", "--user-origin", "0x0mm"),
            exit_code=0,
            input_digest="a" * 64,
            artifacts=tuple(str(f.resolve()) for f in files),
            artifact_hashes={str(f.resolve()): file_digest(f) for f in files},
        )


def _build_unified_repo(tmp_path: Path, *, include_release_section: bool = True) -> Path:
    """Creates a minimal Git-tracked hardware repo with morphe.toml, ratings, fpga, and 3D model."""
    (tmp_path / "spec.yaml").write_text(
        (ROOT / "tests/fixtures/minimal-board/design-spec.yaml").read_text()
    )
    (tmp_path / "models").mkdir()
    (tmp_path / "models/r1.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n")
    (tmp_path / "cad").mkdir()
    (tmp_path / "cad/case.py").write_text("def body(): return None\n")
    (tmp_path / "fpga").mkdir()
    (tmp_path / "fpga/board.lpf").write_text('LOCATE COMP "clk" SITE "A1";\n')
    (tmp_path / "fpga/device.json").write_text("{}\n")
    (tmp_path / "datasheets").mkdir()
    ds_text = "TEST-PART: rated 50 V, temperature up to 125 C\n"
    (tmp_path / "datasheets/parts.md").write_text(ds_text)
    ds_hash = hashlib.sha256(ds_text.encode()).hexdigest()
    (tmp_path / "ratings.toml").write_text(
        f"""[[document]]
id = "parts"
title = "Synthetic Parts"
components = ["TEST-PART"]
manufacturer = "Test"
revision = "1"
local_path = "datasheets/parts.md"
sha256 = "{ds_hash}"

[[component]]
mpn = "TEST-PART"
voltage_v = {{ value = 50, document = "parts", section = "1", quote = "rated 50 V" }}
temperature_c = {{ value = 125, document = "parts", section = "1", quote = "up to 125 C" }}
"""
    )
    (tmp_path / "board.kicad_pcb").write_text(
        '(kicad_pcb (net 1 "CTRL") (general (thickness 1.6)) '
        '(layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (footprint "TEST:0603" '
        '(property "Reference" "R1") (property "Value" "1k") '
        '(model "${KIPRJMOD}/models/r1.step")) '
        '(footprint "TEST:FID" (property "Reference" "FID1") (property "Value" "FID")))'
    )
    (tmp_path / "board.kicad_sch").write_text("(kicad_sch)")
    (tmp_path / "bom.json").write_text(
        json.dumps(
            [
                {
                    "reference": "R1",
                    "quantity": 1,
                    "value": "1k",
                    "package": "TEST:0603",
                    "mpn": "TEST-PART",
                },
                {
                    "reference": "FID1",
                    "quantity": 1,
                    "value": "FID",
                    "package": "TEST:FID",
                    "mpn": "TEST-FID",
                },
            ]
        )
    )
    profile = load_yaml(ROOT / "config/manufacturing/jlcpcb-4layer.yaml")
    profile.update(
        status="QUALIFIED",
        capabilities_checked_at=datetime.now(UTC).isoformat(),
        qualification_evidence=["Synthetic profile"],
        layer_count=2,
    )
    (tmp_path / "profile.yaml").write_text(yaml.safe_dump(profile))
    (tmp_path / "nets.yaml").write_text(
        yaml.safe_dump(
            {
                "nets": [
                    {
                        "name": "CTRL",
                        "classes": ["ordinary-digital"],
                        "rationale": "Synthetic net",
                    }
                ]
            }
        )
    )
    gates = GateConfig.model_validate(load_yaml(ROOT / "config/release-gates.yaml"))
    (tmp_path / "gates.yaml").write_text(yaml.safe_dump(gates.model_dump(mode="json")))

    release_block = (
        """
[release]
design_author = "designer"
spec = "spec.yaml"
bom = "bom.json"
manufacturing_profile = "profile.yaml"
critical_net_plan = "nets.yaml"
gerber_layers = ["F.Cu", "B.Cu", "Edge.Cuts"]
"""
        if include_release_section
        else ""
    )
    (tmp_path / "morphe.toml").write_text(
        f"""schema = "morphe.project-v1"
name = "unified-node"
revision = "A"
ratings = "ratings.toml"

[board]
pcb = "board.kicad_pcb"
schematic = "board.kicad_sch"
flat = ["FID1"]
models = ["models/r1.step"]

[[fpga]]
refdes = "U1"
constraints = "fpga/board.lpf"
device = "fpga/device.json"

[[part]]
name = "case"
entrypoint = "cad/case.py:body"
process = {{ kind = "FDM", min_wall_mm = 1.2 }}
{release_block}"""
    )
    for args in [
        ("init", "-q"),
        ("add", "."),
        (
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "Unified fixture",
        ),
    ]:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def test_release_project_loads_directly_from_morphe_toml_and_runs_transaction(
    tmp_path, monkeypatch, capsys
):
    repo = _build_unified_repo(tmp_path, include_release_section=True)
    project = ReleaseProject.load(repo / "morphe.toml", root=repo)

    assert project.project == "morphe.toml"
    assert project.pcb == "board.kicad_pcb"
    assert project.schematic == "board.kicad_sch"
    assert project.ratings == "ratings.toml"
    assert [f.refdes for f in project.fpgas] == ["U1"]
    assert project.fpgas[0].constraints == "fpga/board.lpf"
    assert "models/r1.step" in project.model_paths
    assert "cad/case.py" in project.model_paths
    assert "FID1" in project.model_exemptions

    # CLI `--identity-only` accepts `--project morphe.toml` directly.
    code = main(
        [
            "release",
            "--project",
            str(repo / "morphe.toml"),
            "--root",
            str(repo),
            "--gates",
            str(repo / "gates.yaml"),
            "--identity-only",
        ]
    )
    assert code == 0
    cli_identity = json.loads(capsys.readouterr().out)
    for expected in (
        "morphe.toml",
        "board.kicad_pcb",
        "board.kicad_sch",
        "ratings.toml",
        "datasheets/parts.md",
        "fpga/board.lpf",
        "fpga/device.json",
        "models/r1.step",
        "cad/case.py",
    ):
        assert expected in cli_identity["files"]

    # Full two-phase release runs cleanly from morphe.toml without any release.yaml.
    gates = GateConfig.model_validate(load_yaml(repo / "gates.yaml"))
    identity = identify(repo, project, repo / "morphe.toml", repo / "gates.yaml")
    private = Ed25519PrivateKey.generate()
    trusted = {
        "independent": TrustedSigner(
            public_key_base64=base64.b64encode(private.public_key().public_bytes_raw()).decode(),
            roles=("reviewer",),
        )
    }
    review = Review(
        reviewer="independent",
        design_revision=identity.revision,
        snapshot_sha256=identity.digest,
        scope=("unified morphe.toml release",),
        findings=(),
        limitations=(),
    )
    approvals = tuple(
        _sign(private, g.check_id, identity.digest) for g in gates.gates if g.mode == "MANUAL"
    )
    monkeypatch.setattr(
        "morphe.release.coordinator.interpret",
        lambda kind, *args: VerificationReport(
            results=(
                CheckResult(
                    check_id="schematic.erc" if kind == "erc" else "pcb.drc",
                    name=kind,
                    status="PASS",
                    message="Fake tool contract",
                ),
            )
        ),
    )
    out = repo / "release-out"
    report = release(
        repo,
        project,
        identity,
        gates,
        (review,),
        approvals,
        trusted,
        out,
        adapter=_FakeExporter(),
        spec_schema=ROOT / "schemas/design-spec.schema.json",
    )
    assert report.exit_code == 2, report.model_dump_json(indent=2)
    assert any(r.check_id == "bom.ratings" and r.status == "PASS" for r in report.results)
    candidate = Manifest.model_validate_json((out / "candidate-manifest.json").read_text())
    digest = canonical_digest(candidate.model_dump(mode="json"))
    final_approvals = tuple(
        _sign(private, name, digest) for name in ("gerber.review", "review.final-artifacts")
    )
    assert finalize_release(repo, out, final_approvals, trusted).exit_code == 0


def test_release_yaml_inherits_fields_from_morphe_toml_without_duplication(tmp_path):
    repo = _build_unified_repo(tmp_path, include_release_section=False)
    slim_yaml = repo / "release.yaml"
    slim_yaml.write_text(
        yaml.safe_dump(
            {
                "project": "morphe.toml",
                "design_author": "designer",
                "spec": "spec.yaml",
                "bom": "bom.json",
                "manufacturing_profile": "profile.yaml",
                "critical_net_plan": "nets.yaml",
                "gerber_layers": ["F.Cu", "B.Cu", "Edge.Cuts"],
            }
        )
    )
    project = ReleaseProject.load(slim_yaml, root=repo)
    assert project.project == "morphe.toml"
    assert project.pcb == "board.kicad_pcb"
    assert project.schematic == "board.kicad_sch"
    assert project.ratings == "ratings.toml"
    assert project.fpgas[0].device == "fpga/device.json"
    assert set(project.model_paths) == {"models/r1.step", "cad/case.py"}
    assert "FID1" in project.model_exemptions


def test_subdirectory_morphe_toml_prefixes_inherited_paths(tmp_path):
    hw = tmp_path / "hw"
    hw.mkdir()
    _build_unified_repo(hw, include_release_section=False)
    slim_yaml = tmp_path / "release.yaml"
    slim_yaml.write_text(
        yaml.safe_dump(
            {
                "project": "hw/morphe.toml",
                "design_author": "designer",
                "spec": "hw/spec.yaml",
                "bom": "hw/bom.json",
                "manufacturing_profile": "hw/profile.yaml",
                "critical_net_plan": "hw/nets.yaml",
                "gerber_layers": ["F.Cu", "B.Cu", "Edge.Cuts"],
            }
        )
    )
    project = ReleaseProject.load(slim_yaml, root=tmp_path)
    assert project.project == "hw/morphe.toml"
    assert project.pcb == "hw/board.kicad_pcb"
    assert project.schematic == "hw/board.kicad_sch"
    assert project.ratings == "hw/ratings.toml"
    assert project.fpgas[0].constraints == "hw/fpga/board.lpf"
    assert project.fpgas[0].device == "hw/fpga/device.json"
    assert set(project.model_paths) == {"hw/models/r1.step", "hw/cad/case.py"}


def test_release_bridge_fails_closed_on_conflicts_and_tampering(tmp_path, monkeypatch):
    repo = _build_unified_repo(tmp_path, include_release_section=False)

    # Direct load of morphe.toml without [release] fails closed.
    with pytest.raises(ValueError, match="no \\[release\\] section"):
        ReleaseProject.load(repo / "morphe.toml", root=repo)

    # Conflicting pcb in release.yaml vs morphe.toml fails closed.
    conflict_yaml = repo / "conflict.yaml"
    conflict_yaml.write_text(
        yaml.safe_dump(
            {
                "project": "morphe.toml",
                "design_author": "designer",
                "spec": "spec.yaml",
                "pcb": "other.kicad_pcb",
                "bom": "bom.json",
                "manufacturing_profile": "profile.yaml",
                "gerber_layers": ["F.Cu", "B.Cu", "Edge.Cuts"],
            }
        )
    )
    with pytest.raises(ValueError, match="conflicts with morphe.toml"):
        ReleaseProject.load(conflict_yaml, root=repo)

    # Path traversal in release.yaml `project` fails closed.
    escape_yaml = repo / "escape.yaml"
    escape_yaml.write_text(
        yaml.safe_dump(
            {
                "project": "../outside/morphe.toml",
                "design_author": "designer",
                "spec": "spec.yaml",
                "bom": "bom.json",
                "manufacturing_profile": "profile.yaml",
                "gerber_layers": ["F.Cu", "B.Cu", "Edge.Cuts"],
            }
        )
    )
    with pytest.raises(ValueError, match="stay inside the project"):
        ReleaseProject.load(escape_yaml, root=repo)

    # Tampering with inherited datasheet invalidates release even if board is unchanged.
    slim_yaml = repo / "release.yaml"
    slim_yaml.write_text(
        yaml.safe_dump(
            {
                "project": "morphe.toml",
                "design_author": "designer",
                "spec": "spec.yaml",
                "bom": "bom.json",
                "manufacturing_profile": "profile.yaml",
                "critical_net_plan": "nets.yaml",
                "gerber_layers": ["F.Cu", "B.Cu", "Edge.Cuts"],
            }
        )
    )
    project = ReleaseProject.load(slim_yaml, root=repo)
    identity = identify(repo, project, slim_yaml, repo / "gates.yaml")
    (repo / "datasheets/parts.md").write_text("TAMPERED DATASHEET\n")
    gates = GateConfig.model_validate(load_yaml(repo / "gates.yaml"))
    private = Ed25519PrivateKey.generate()
    trusted = {
        "independent": TrustedSigner(
            public_key_base64=base64.b64encode(private.public_key().public_bytes_raw()).decode(),
            roles=("reviewer",),
        )
    }
    review = Review(
        reviewer="independent",
        design_revision=identity.revision,
        snapshot_sha256=identity.digest,
        scope=("tamper check",),
        findings=(),
        limitations=(),
    )
    approvals = tuple(
        _sign(private, g.check_id, identity.digest) for g in gates.gates if g.mode == "MANUAL"
    )
    blocked = release(
        repo,
        project,
        identity,
        gates,
        (review,),
        approvals,
        trusted,
        repo / "blocked-out",
        adapter=_FakeExporter(),
        spec_schema=ROOT / "schemas/design-spec.schema.json",
    )
    assert blocked.exit_code == 1
    assert not (repo / "blocked-out/candidate-manifest.json").exists()
