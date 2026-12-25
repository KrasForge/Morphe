"""Builds the parametric parts of a project and lets only sound geometry through."""

import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from morphe.bom.ratings import Ratings
from morphe.models import CheckResult, CheckStatus, Location, StrictModel
from morphe.models.provenance import file_digest
from morphe.project import Part, Project, Shape
from morphe.verification.process import ProcessResult, run

WORKER = Path(__file__).with_name("worker.py")


class BuiltPart(StrictModel):
    name: str
    volume_mm3: float
    mass_g: float | None = None
    density_g_cm3: float | None = None
    max_overhang_deg: float | None = None
    min_draft_deg: float | None = None
    center_of_mass_mm: tuple[float, float, float]
    bounding_box_mm: tuple[tuple[float, float, float], tuple[float, float, float]]
    thinnest_wall_mm: float | None
    faces: int
    solids: int
    step: str
    step_sha256: str
    stl: str | None = None
    stl_sha256: str | None = None
    threemf: str | None = None
    threemf_sha256: str | None = None


def available(python: str = sys.executable) -> bool:
    result = run([python, "-c", "import build123d"], timeout=120)
    return not result.error and result.exit_code == 0


def _run(
    part: Shape,
    root: Path,
    directory: Path,
    python: str,
    timeout: float,
    density_g_cm3: float | None = None,
) -> ProcessResult:
    """One run in a fresh process that inherits nothing from the caller's environment."""
    module = (root / part.module).resolve()
    if not module.is_relative_to(root.resolve()) or not module.is_file():
        raise ValueError(f"CAD module is missing or outside of the project: {part.module}")
    directory.mkdir()
    is_part = isinstance(part, Part)
    exports = part.process.exports if is_part else ("step",)
    job = {
        "module": str(module),
        "function": part.function,
        "parameters": part.parameters,
        "min_wall_mm": part.process.min_wall_mm if is_part else None,
        "max_overhang_deg": part.process.max_overhang_deg if is_part else None,
        "min_draft_deg": part.process.min_draft_deg if is_part else None,
        "build_direction": list(part.process.build_direction) if is_part else None,
        "density_g_cm3": density_g_cm3,
        "max_mass_g": part.max_mass_g if is_part else None,
        "envelope_mm": part.envelope_mm,
        "solids": part.solids,
        "step": str(directory / "part.step"),
        "stl": str(directory / "part.stl") if "stl" in exports else None,
        "threemf": str(directory / "part.3mf") if "3mf" in exports else None,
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
    part: Shape,
    root: Path,
    output: Path,
    *,
    python: str = sys.executable,
    timeout: float = 300,
    density_g_cm3: float | None = None,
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

    exports = part.process.exports if isinstance(part, Part) else ("step",)
    extras: dict[str, str | None] = {}
    try:
        with tempfile.TemporaryDirectory(prefix="morphe-cad-") as temporary:
            # Twice, because a model that depends on time, chance or order is not reproducible.
            directories = [Path(temporary) / name for name in ("first", "second")]
            with ThreadPoolExecutor(2) as pool:
                runs = list(
                    pool.map(
                        lambda d: _run(part, root, d, python, timeout, density_g_cm3), directories
                    )
                )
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
            mesh_outputs = []
            for fmt, key in (("stl", "stl"), ("3mf", "threemf")):
                if fmt in exports:
                    mesh_digests = [file_digest(d / f"part.{fmt}") for d in directories]
                    if mesh_digests[0] != mesh_digests[1]:
                        return check(
                            CheckStatus.FAIL,
                            f"Two {fmt.upper()} exports of the same source differ",
                            evidence=evidence,
                        ), None
                    mesh_outputs.append((fmt, key, mesh_digests[0]))
            target = output / f"{part.name}.step"
            with target.open("xb") as stream:
                stream.write((directories[0] / "part.step").read_bytes())
            for fmt, key, digest in mesh_outputs:
                mesh_target = output / f"{part.name}.{fmt}"
                with mesh_target.open("xb") as stream:
                    stream.write((directories[0] / f"part.{fmt}").read_bytes())
                extras[key] = mesh_target.name
                extras[f"{key}_sha256"] = digest
    except (OSError, ValueError) as exc:
        return check(CheckStatus.ERROR, str(exc)), None
    built = BuiltPart(name=part.name, step=target.name, step_sha256=digests[0], **extras, **data)
    wall = (
        "" if built.thinnest_wall_mm is None else f", thinnest wall {built.thinnest_wall_mm:.3f} mm"
    )
    mass = "" if built.mass_g is None else f", mass {built.mass_g:.3f} g"
    return check(
        CheckStatus.PASS,
        f"Closed solid of {built.volume_mm3:.3f} mm3{mass}{wall}",
        evidence=(built.model_dump_json(),),
    ), built


def _densities(project: Project, root: Path) -> dict[str, float]:
    if not project.ratings:
        return {}
    try:
        ratings = Ratings.load(root, project.ratings)
    except (OSError, ValueError):
        return {}
    return {
        material.name: material.density_g_cm3.value
        for material in ratings.materials
        if material.density_g_cm3 is not None
    }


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
    densities = _densities(project, root)
    pairs = [
        build_part(
            part,
            root,
            output,
            python=python,
            density_g_cm3=densities.get(part.material) if isinstance(part, Part) else None,
        )
        for part in shapes
    ]
    return tuple(c for c, _ in pairs), tuple(b for _, b in pairs if b)
