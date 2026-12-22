"""Builds the parametric parts of a project and lets only sound geometry through."""

import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from morphe.models import CheckResult, CheckStatus, Location, StrictModel
from morphe.models.provenance import file_digest
from morphe.project import Part, Project, Shape
from morphe.verification.process import ProcessResult, run

WORKER = Path(__file__).with_name("worker.py")


class BuiltPart(StrictModel):
    name: str
    volume_mm3: float
    center_of_mass_mm: tuple[float, float, float]
    bounding_box_mm: tuple[tuple[float, float, float], tuple[float, float, float]]
    thinnest_wall_mm: float | None
    faces: int
    solids: int
    step: str
    step_sha256: str


def available(python: str = sys.executable) -> bool:
    result = run([python, "-c", "import build123d"], timeout=120)
    return not result.error and result.exit_code == 0


def _run(part: Shape, root: Path, directory: Path, python: str, timeout: float) -> ProcessResult:
    """One run in a fresh process that inherits nothing from the caller's environment."""
    module = (root / part.module).resolve()
    if not module.is_relative_to(root.resolve()) or not module.is_file():
        raise ValueError(f"CAD module is missing or outside of the project: {part.module}")
    directory.mkdir()
    job = {
        "module": str(module),
        "function": part.function,
        "parameters": part.parameters,
        "min_wall_mm": part.process.min_wall_mm if isinstance(part, Part) else None,
        "envelope_mm": part.envelope_mm,
        "solids": part.solids,
        "step": str(directory / "part.step"),
        "result": str(directory / "result.json"),
    }
    (directory / "job.json").write_text(json.dumps(job))
    environment = {
        "PATH": os.defpath,
        "HOME": str(directory),
        "TMPDIR": str(directory),
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONHASHSEED": "0",
    }
    command = [python, "-s", "-P", "-B", str(WORKER), str(directory / "job.json")]
    return run(command, cwd=directory, timeout=timeout, env=environment)


def build_part(
    part: Shape, root: Path, output: Path, *, python: str = sys.executable, timeout: float = 300
) -> tuple[CheckResult, BuiltPart | None]:
    check_id = f"cad.geometry.{part.name}"

    def check(status: CheckStatus, message: str, **details) -> CheckResult:
        return CheckResult(
            check_id=check_id,
            name=f"Geometry of {part.name}",
            status=status,
            message=message,
            affected_objects=(part.name,),
            source="build123d and OpenCASCADE",
            **details,
        )

    try:
        with tempfile.TemporaryDirectory(prefix="morphe-cad-") as temporary:
            # Twice, because a model that depends on time, chance or order is not reproducible.
            directories = [Path(temporary) / name for name in ("first", "second")]
            with ThreadPoolExecutor(2) as pool:
                runs = list(pool.map(lambda d: _run(part, root, d, python, timeout), directories))
            for directory, process in zip(directories, runs, strict=True):
                if process.error or process.exit_code or not (directory / "result.json").is_file():
                    lines = (process.stderr or process.stdout).strip().splitlines()
                    reason = process.error or (lines[-1] if lines else "no result")
                    return check(
                        CheckStatus.ERROR,
                        f"The part could not be built: {reason}",
                        evidence=(process.model_dump_json(),),
                    ), None
            results = [(d / "result.json").read_text() for d in directories]
            data = json.loads(results[0])
            findings = data.pop("findings")
            evidence = (json.dumps(data, sort_keys=True),)
            if findings:
                locations = tuple(
                    Location(x_mm=x, y_mm=y, z_mm=z, note=f["message"])
                    for f in findings
                    for x, y, z in f["points"]
                )
                kinds = tuple(dict.fromkeys(f["message"] for f in findings))
                text = "; ".join(kinds[:5]) + ("; ..." if len(kinds) > 5 else "")
                return check(CheckStatus.FAIL, text, evidence=evidence, locations=locations), None
            digests = [file_digest(d / "part.step") for d in directories]
            if results[0] != results[1] or digests[0] != digests[1]:
                return check(
                    CheckStatus.FAIL, "Two builds of the same source differ", evidence=evidence
                ), None
            target = output / f"{part.name}.step"
            with target.open("xb") as stream:
                stream.write((directories[0] / "part.step").read_bytes())
    except (OSError, ValueError) as exc:
        return check(CheckStatus.ERROR, str(exc)), None
    built = BuiltPart(name=part.name, step=target.name, step_sha256=digests[0], **data)
    wall = (
        "" if built.thinnest_wall_mm is None else f", thinnest wall {built.thinnest_wall_mm:.3f} mm"
    )
    return check(
        CheckStatus.PASS,
        f"Closed solid of {built.volume_mm3:.3f} mm3{wall}",
        evidence=(built.model_dump_json(),),
    ), built


def build_parts(
    project: Project, root: Path, output: Path, *, python: str = sys.executable
) -> tuple[tuple[CheckResult, ...], tuple[BuiltPart, ...]]:
    """Builds every part into `output`. Parts with a finding are reported and not written."""
    shapes = (*project.parts, *project.hardware)
    if not shapes:
        return (), ()
    if not available(python):
        missing = CheckResult(
            check_id="cad.geometry",
            name="Parametric CAD",
            status=CheckStatus.ERROR,
            message="build123d is not installed: uv sync --extra geometry",
        )
        return (missing,), ()
    output.mkdir(parents=True, exist_ok=True)
    pairs = [build_part(part, root, output, python=python) for part in shapes]
    return tuple(c for c, _ in pairs), tuple(b for _, b in pairs if b)
