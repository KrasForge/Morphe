"""Runs the gates that a project's manifest asks for. Everything has to pass."""

from pathlib import Path

from morphe.cad import build_parts
from morphe.models import CheckResult, CheckStatus, VerificationReport
from morphe.models.provenance import canonical_digest, file_digest
from morphe.project import MANIFEST, Project

IGNORED = {".git", ".venv", "__pycache__", "build"}


def sources(root: Path) -> dict[str, str]:
    """Digest of every file of the project, apart from what it generates."""
    found = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root)
        if IGNORED & set(name.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"Symbolic links are not allowed in a project: {name}")
        if path.is_file():
            found[name.as_posix()] = file_digest(path)
    if MANIFEST not in found:
        raise ValueError(f"No {MANIFEST} in {root}")
    return found


def fresh(root: Path, output: Path) -> Path:
    """The output directory: new, and not among the project's sources."""
    output = output.resolve()
    if output.is_relative_to(root) and not IGNORED & set(output.relative_to(root).parts):
        raise ValueError("Inside the project, output belongs into build/")
    output.mkdir(parents=True)
    return output


def verify_project(root: Path, output: Path) -> VerificationReport:
    root = root.resolve()
    before = sources(root)
    project = Project.load(root)
    output = fresh(root, output)
    results, _ = build_parts(project, root, output / "cad")
    if sources(root) != before:
        results += (
            CheckResult(
                check_id="project.sources",
                name="Project sources",
                status=CheckStatus.ERROR,
                message="The project changed while it was checked",
            ),
        )
    report = VerificationReport(input_digest=canonical_digest(before), results=results)
    (output / "verification.json").write_text(report.model_dump_json(indent=2))
    return report


STARTER = {
    MANIFEST: """schema = "morphe.project-v1"
name = "{name}"
revision = "A"

[[part]]
name = "plate"
entrypoint = "cad/plate.py:plate"
parameters = {{ width = 40.0, depth = 30.0, thickness = 3.0 }}
process = {{ kind = "FDM", min_wall_mm = 1.2 }}
""",
    "cad/plate.py": '''"""A plate in millimetres."""

from build123d import Box


def plate(width: float, depth: float, thickness: float):
    return Box(width, depth, thickness)
''',
}


def init_project(root: Path, name: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for path, text in STARTER.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x") as stream:
            stream.write(text.format(name=name) if path == MANIFEST else text)
    Project.load(root)
