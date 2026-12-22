"""Linear static and thermal stress of a part: Gmsh makes the mesh, CalculiX solves.

Both run as programs. Lengths are in mm, forces in N, so stresses are in MPa.
"""

import json
import math
import shutil
import tempfile
from pathlib import Path

from morphe.bom.ratings import Material, Ratings
from morphe.fea.mesh import Mesh, read_msh
from morphe.models import CheckResult, CheckStatus, Location
from morphe.project import Case, Project
from morphe.verification.process import run

MISSING = "SKIPPED_MISSING_BINARY"


def geometry_script(step: Path, case: Case) -> str:
    """A Gmsh script: one volume, second-order tetrahedra, and the selected faces by name."""
    lines = [
        'SetFactory("OpenCASCADE");',
        'Geometry.OCCTargetUnit = "MM";',
        f'Merge "{step}";',
        f"Mesh.MeshSizeMax = {case.mesh_mm!r};",
        f"Mesh.MeshSizeMin = {case.mesh_mm / 5!r};",
        "Mesh.MeshSizeFromCurvature = 12;",
        "Mesh.ElementOrder = 2;",
        "Mesh.HighOrderOptimize = 1;",
        "Mesh.MshFileVersion = 2.2;",
        "Mesh.RandomSeed = 1;",
        "General.NumThreads = 1;",
        'Physical Volume("part") = Volume{:};',
    ]
    faces = {"fixed": case.fixed, **{f"load{i}": load.face for i, load in enumerate(case.loads)}}
    for name, (low, high) in faces.items():
        box = ", ".join(repr(v) for v in (*(a - 1e-3 for a in low), *(b + 1e-3 for b in high)))
        lines.append(f"{name}() = Surface In BoundingBox{{{box}}};")
        lines.append(f'Physical Surface("{name}") = {name}();')
    return "\n".join(lines) + "\n"


def real(value: float) -> str:
    """CalculiX reads at most 20 characters of a number."""
    return f"{value:.10e}"


def deck(mesh: Mesh, case: Case, material: Material) -> str:
    """The CalculiX input file."""
    thermal = case.temperature_c is not None
    lines = ["*NODE, NSET=ALL"]
    lines += [f"{n},{real(x)},{real(y)},{real(z)}" for n, (x, y, z) in sorted(mesh.nodes.items())]
    lines.append("*ELEMENT, TYPE=C3D10, ELSET=PART")
    for number, nodes in enumerate(mesh.tetrahedra, 1):
        # Gmsh numbers the last two middle nodes the other way round.
        a, b, c, d, ab, bc, ca, ad, cd, bd = nodes
        lines.append(f"{number},{a},{b},{c},{d},{ab},{bc},{ca},{ad},{bd},{cd}")
    lines += ["*NSET, NSET=FIXED", *(f"{n}," for n in sorted(mesh.on("fixed")))]
    lines += [
        "*MATERIAL, NAME=M",
        "*ELASTIC",
        f"{real(material.youngs_modulus_mpa.value)},{real(material.poisson_ratio.value)}",
    ]
    if thermal:
        lines += [f"*EXPANSION, ZERO={real(case.reference_c)}"]
        lines += [f"{real(material.thermal_expansion_per_k.value)}"]
    lines += ["*SOLID SECTION, ELSET=PART, MATERIAL=M", "*BOUNDARY", "FIXED,1,3"]
    if thermal:
        lines += ["*INITIAL CONDITIONS, TYPE=TEMPERATURE", f"ALL,{real(case.reference_c)}"]
    lines += ["*STEP", "*STATIC"]
    if thermal:
        lines += ["*TEMPERATURE", f"ALL,{real(case.temperature_c)}"]
    forces: dict[tuple[int, int], float] = {}
    for index, load in enumerate(case.loads):
        for node, share in mesh.shares(f"load{index}").items():
            for axis, force in enumerate(load.force_n, 1):
                forces[node, axis] = forces.get((node, axis), 0.0) + force * share
    if any(forces.values()):
        lines.append("*CLOAD")
        lines += [f"{n},{axis},{real(f)}" for (n, axis), f in sorted(forces.items()) if f]
    lines += ["*NODE FILE", "U", "*EL FILE", "S"]
    lines += ["*NODE PRINT, NSET=FIXED, TOTALS=ONLY", "RF", "*END STEP"]
    return "\n".join(lines) + "\n"


def read_frd(text: str) -> dict[str, dict[int, tuple[float, ...]]]:
    """Displacements and stresses per node. The columns are 12 characters wide without spaces."""
    fields: dict[str, dict[int, tuple[float, ...]]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith(" -4"):
            current = fields.setdefault(line[5:13].strip(), {})
        elif line.startswith(" -3"):
            current = None
        elif line.startswith(" -1") and current is not None:
            values = line[13:].rstrip()
            current[int(line[3:13])] = tuple(
                float(values[i : i + 12]) for i in range(0, len(values), 12)
            )
    return fields


def reactions(text: str) -> tuple[float, float, float]:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "total force" in line:
            row = next(entry for entry in lines[index + 1 :] if entry.strip())
            x, y, z = (float(v) for v in row.split())
            return x, y, z
    raise ValueError("CalculiX printed no reaction force")


def von_mises(stress: tuple[float, ...]) -> float:
    xx, yy, zz, xy, yz, zx = stress[:6]
    direct = (xx - yy) ** 2 + (yy - zz) ** 2 + (zz - xx) ** 2
    return math.sqrt(direct / 2 + 3 * (xy**2 + yz**2 + zx**2))


def solve(case: Case, material: Material, step: Path, work: Path) -> dict:
    (work / "part.geo").write_text(geometry_script(step, case))
    meshed = run(
        ["gmsh", "-3", "-format", "msh2", "-o", "part.msh", "part.geo"], cwd=work, timeout=600
    )
    if meshed.error or meshed.exit_code or not (work / "part.msh").is_file():
        raise ValueError(f"Gmsh failed: {meshed.error or meshed.stderr.strip()[-300:]}")
    mesh = read_msh((work / "part.msh").read_text())
    for name in ["fixed", *(f"load{i}" for i in range(len(case.loads)))]:
        if not mesh.on(name):
            raise ValueError(f"No face of the part lies in the box of {name}")
    (work / "case.inp").write_text(deck(mesh, case, material))
    solved = run(["ccx", "case"], cwd=work, timeout=1800)
    # CalculiX reports errors in its output and does not always set an exit code.
    if solved.error or solved.exit_code or "*ERROR" in solved.stdout:
        text = solved.error or solved.stdout[solved.stdout.find("*ERROR") :][:300]
        raise ValueError(f"CalculiX failed: {' '.join(text.split())}")
    fields = read_frd((work / "case.frd").read_text())
    stresses = {n: von_mises(s) for n, s in fields.get("STRESS", {}).items()}
    displacements = {n: math.hypot(*u[:3]) for n, u in fields.get("DISP", {}).items()}
    if stresses.keys() != mesh.nodes.keys() or not displacements:
        raise ValueError("CalculiX wrote no complete result")
    if not all(math.isfinite(v) for v in (*stresses.values(), *displacements.values())):
        raise ValueError("The result is not finite")
    applied = [sum(load.force_n[i] for load in case.loads) for i in range(3)]
    reaction = reactions((work / "case.dat").read_text())
    scale = max((math.hypot(*load.force_n) for load in case.loads), default=0.0)
    if any(abs(a + r) > max(0.01 * scale, 1e-3) for a, r in zip(applied, reaction, strict=True)):
        raise ValueError(f"The support carries {reaction} N, but {applied} N were applied")
    worst = max(stresses, key=lambda n: (stresses[n], -n))
    return {
        "von_mises_max_mpa": stresses[worst],
        "at_mm": mesh.nodes[worst],
        "displacement_max_mm": max(displacements.values()),
        "nodes": len(mesh.nodes),
        "elements": len(mesh.tetrahedra),
        "mesh_mm": case.mesh_mm,
    }


def check_case(case: Case, project: Project, ratings: Ratings | None, cad: Path) -> CheckResult:
    def result(status: CheckStatus, message: str, **details) -> CheckResult:
        return CheckResult(
            check_id=f"fea.{case.name}",
            name=f"Stress of {case.part}, case {case.name}",
            status=status,
            message=message,
            affected_objects=(case.part,),
            source="Gmsh and CalculiX",
            **details,
        )

    missing = [name for name in ("gmsh", "ccx") if not shutil.which(name)]
    if missing:
        text = f"{MISSING}: {', '.join(missing)}"
        if case.required:
            return result(CheckStatus.FAIL, f"{text}, and the case is required")
        return result(CheckStatus.SKIP, text)
    part = next(p for p in project.parts if p.name == case.part)
    step = cad / f"{part.name}.step"
    if not step.is_file():
        return result(CheckStatus.ERROR, f"{part.name} was not built")
    known = {m.name: m for m in ratings.materials} if ratings else {}
    material = known.get(part.material or "")
    if material is None:
        return result(CheckStatus.FAIL, f"No cited material for {part.name}")
    needed = ["youngs_modulus_mpa", "poisson_ratio"]
    needed += ["thermal_expansion_per_k"] if case.temperature_c is not None else []
    if absent := [name for name in needed if getattr(material, name) is None]:
        return result(CheckStatus.FAIL, f"{material.name} has no cited {', '.join(absent)}")
    hottest = material.temperature_c
    if hottest and case.temperature_c is not None and case.temperature_c > hottest.value:
        text = f"{case.temperature_c:g} degrees C, {material.name} is rated to {hottest.value:g}"
        return result(CheckStatus.FAIL, text)
    try:
        with tempfile.TemporaryDirectory(prefix="morphe-fea-") as temporary:
            shutil.copyfile(step, Path(temporary) / "part.step")
            data = solve(case, material, Path("part.step"), Path(temporary))
    except (OSError, ValueError, StopIteration) as exc:
        return result(CheckStatus.ERROR, str(exc))
    stress, limit = data["von_mises_max_mpa"], material.yield_mpa.value
    factor = limit / stress if stress > 0 else math.inf
    data |= {"yield_mpa": limit, "target_sf": case.target_sf}
    data |= {"safety_factor": factor if math.isfinite(factor) else None}
    passed = factor >= case.target_sf
    x, y, z = data["at_mm"]
    return result(
        CheckStatus.PASS if passed else CheckStatus.FAIL,
        f"Safety factor {factor:.2f}, at least {case.target_sf:g} required "
        f"({stress:.3g} MPa of {limit:g} MPa)",
        evidence=(json.dumps(data, sort_keys=True), material.yield_mpa.model_dump_json()),
        locations=() if passed else (Location(x_mm=x, y_mm=y, z_mm=z, note="Highest stress"),),
    )


def check_cases(project: Project, root: Path, cad: Path) -> tuple[CheckResult, ...]:
    ratings = None
    if project.ratings:
        try:
            ratings = Ratings.load(root, project.ratings)
        except (OSError, ValueError):
            pass  # bom.ratings reports it; without cited values every case fails.
    return tuple(check_case(case, project, ratings, cad) for case in project.fea)
