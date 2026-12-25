"""Checks that the populated board, the parts and the fasteners fit into each other."""

import json
import math
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from morphe.kicad import KiCadCLI
from morphe.models import CheckResult, CheckStatus, Location
from morphe.project import Project
from morphe.verification.process import run

WORKER = Path(__file__).with_name("interference_worker.py")
CHECK = "assembly.interference"
# Volume of rounding in the boolean operations. A square of 1 mm would have to go 0.1 um deep.
ROUNDING_MM3 = 1e-4
LIBRARIES = Path("/usr/share/kicad/3dmodels")
TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[()]|[^\s()"]+')


def model_file(name: str, board: Path) -> Path:
    """The STEP file behind a model reference. KiCad drops a missing one with only a warning."""

    def variable(match: re.Match) -> str:
        if match[1] == "KIPRJMOD":
            return str(board.parent.resolve())
        if re.fullmatch(r"KICAD\d*_3DMODEL_DIR", match[1]):
            return os.environ.get(match[1], str(LIBRARIES))
        raise ValueError(f"Unknown variable in the 3D model {name!r}")

    path = Path(re.sub(r"\$\{([^}]*)\}", variable, name))
    path = path if path.is_absolute() else board.parent / path
    for candidate in (path, path.with_suffix(".step"), path.with_suffix(".stp")):
        if candidate.suffix.lower() in {".step", ".stp"} and candidate.is_file():
            return candidate
    raise ValueError(f"No STEP file for the 3D model {name!r}")


def label_bodies(board: Path, target: Path, flat: tuple[str, ...]) -> dict[str, str]:
    """Copies the board with a model file per component, because KiCad names bodies after files.

    Returns the reference of every body. A component without a body is an error, unless it is
    listed as flat: nothing could be said about whether it fits.
    """
    text = board.read_text()
    bodies: dict[str, str] = {}
    changes: list[tuple[int, int, str]] = []
    missing: list[str] = []
    stack: list[str] = []
    models: list[tuple[int, int, str]] = []
    reference, attributes, hidden, words = None, set(), False, []

    def close_footprint() -> None:
        if hidden:
            raise ValueError(f"{reference} has a hidden 3D model, which KiCad does not export")
        if reference is None:
            raise ValueError("Footprint without a reference")
        if not models and "board_only" not in attributes and reference not in flat:
            missing.append(reference)
        for start, end, name in models:
            label = f"body-{len(bodies):04d}"
            source = model_file(name, board)
            shutil.copyfile(source, target / f"{label}.step")
            changes.append((start, end, f'"${{KIPRJMOD}}/{label}.step"'))
            bodies[label] = reference

    previous = ""
    for match in TOKEN.finditer(text):
        token = match[0]
        if previous == "(" and token in "()":
            stack.append("")  # a list without a name
        if token == "(":
            pass
        elif token == ")":
            if not stack:
                raise ValueError("Unbalanced board file")
            if stack.pop() == "footprint" and len(stack) == 1:
                close_footprint()
                reference, attributes, hidden, models = None, set(), False, []
        elif previous == "(":
            stack.append(token)
            words = []
        elif stack[1:2] == ["footprint"]:
            words.append(json.loads(token) if token.startswith('"') else token)
            if stack[2:] == ["property"] and words[:1] == ["Reference"] and len(words) == 2:
                reference = words[1]
            elif stack[2:] == ["attr"]:
                attributes.add(token)
            elif stack[2:] == ["model"] and len(words) == 1:
                models.append((match.start(), match.end(), words[0]))
            elif stack[2:] in (["model", "hide"], ["model"]) and token in {"yes", "hide"}:
                hidden = True
        previous = token
    if stack:
        raise ValueError("Unbalanced board file")
    if missing:
        raise ValueError(
            f"No 3D model for {', '.join(sorted(missing))}: assign one, or list them in board.flat"
        )
    unknown = set(flat) - set(re.findall(r'\(property "Reference" "([^"]+)"', text))
    if unknown:
        raise ValueError(f"board.flat names what the board does not have: {', '.join(unknown)}")
    for start, end, name in reversed(changes):
        text = text[:start] + name + text[end:]
    (target / board.name).write_text(text)
    settings = board.with_suffix(".kicad_pro")
    if settings.is_file():
        shutil.copyfile(settings, target / settings.name)
    return bodies


def _job(project: Project, root: Path, cad: Path, work: Path) -> dict:
    board = None
    if project.board:
        copy = work / "board"
        copy.mkdir()
        source = root / project.board.pcb
        bodies = label_bodies(source, copy, project.board.flat)
        step = work / "board.step"
        export = KiCadCLI().export("step", copy / source.name, step)
        if export.error or export.exit_code != 0:
            raise ValueError(f"No STEP file of the board: {export.error or export.stderr.strip()}")
        board = {"step": str(step), "bodies": bodies}
    items = [
        {
            "name": part.name,
            "group": "part",
            "step": str(cad / f"{part.name}.step"),
            "at": part.at,
            "rotate": part.rotate,
        }
        for part in project.parts
    ]
    for item in project.hardware:
        for number, place in enumerate(item.at, 1):
            items.append(
                {
                    "name": f"{item.name}#{number}",
                    "group": "hardware",
                    "step": str(cad / f"{item.name}.step"),
                    "at": place,
                    "rotate": item.rotate,
                }
            )
    keepouts = [{"name": k.name, "low": k.low_mm, "high": k.high_mm} for k in project.keepouts]
    return {"board": board, "items": items, "keepouts": keepouts}


def allowances(project: Project) -> dict[frozenset[str], float]:
    """Threads displace material and a plug sits in its connector. Both are declared, in mm3."""
    allowed = {
        frozenset((f"{item.name}#{number}", part)): volume
        for item in project.hardware
        for number in range(1, len(item.at) + 1)
        for part, volume in item.cuts_into.items()
    }
    for keepout in project.keepouts:
        allowed |= {frozenset((keepout.name, other)): math.inf for other in keepout.allows}
    return allowed


def check_interference(
    project: Project,
    root: Path,
    cad: Path,
    drawings: Path | None = None,
    *,
    python: str = sys.executable,
    timeout: float = 600,
) -> tuple[CheckResult, ...]:
    def summary(status: CheckStatus, message: str, *evidence: str) -> CheckResult:
        return CheckResult(
            check_id=CHECK,
            name="Interference",
            status=status,
            message=message,
            evidence=evidence,
            source="OpenCASCADE boolean intersection",
        )

    allowed = allowances(project)
    drawn = None
    shapes = (*project.parts, *project.hardware)
    unbuilt = [s.name for s in shapes if not (cad / f"{s.name}.step").is_file()]
    if unbuilt:
        return (summary(CheckStatus.ERROR, f"Not built, so not checked: {', '.join(unbuilt)}"),)
    try:
        with tempfile.TemporaryDirectory(prefix="morphe-assembly-") as temporary:
            work = Path(temporary)
            if drawings:
                (work / "drawings").mkdir()
            job = _job(project, root, cad, work) | {
                "result": str(work / "result.json"),
                "rounding_mm3": ROUNDING_MM3,
                # JSON knows no infinity: null stands for any volume.
                "allowed": [
                    [*sorted(pair), None if volume == math.inf else volume]
                    for pair, volume in allowed.items()
                ],
                "drawings": str(work / "drawings") if drawings else None,
                "title": f"{project.name}, revision {project.revision}",
                "colliders": str(work / "colliders.glb"),
                "anchors": [a.model_dump() for a in project.anchors],
                "sections": [s.model_dump() for s in project.sections],
                "clearances": [c.model_dump() for c in project.clearances],
            }
            (work / "job.json").write_text(json.dumps(job))
            environment = {
                "PATH": os.defpath,
                "HOME": temporary,
                "TMPDIR": temporary,
                "LC_ALL": "C.UTF-8",
            }
            command = [python, "-s", "-P", "-B", str(WORKER), str(work / "job.json")]
            process = run(command, cwd=work, timeout=timeout, env=environment)
            lines = process.stderr.strip().splitlines()
            reason = process.error or (lines[-1] if lines else "no result")
            failed = bool(process.error or process.exit_code)
            if not (work / "result.json").is_file():
                raise ValueError(reason)
            # The intersections are complete before the first line is drawn.
            data = json.loads((work / "result.json").read_text())
            if drawings:
                count = len(list((work / "drawings").iterdir()))
                if not failed:
                    shutil.copytree(work / "drawings", drawings)
                    shutil.copyfile(work / "colliders.glb", drawings.with_name("colliders.glb"))
                drawn = CheckResult(
                    check_id="assembly.drawings",
                    name="Drawings",
                    status=CheckStatus.ERROR if failed else CheckStatus.PASS,
                    message=f"Not drawn: {reason}" if failed else f"{count} views and sections",
                    source="OpenCASCADE hidden-line removal",
                )
            elif failed:
                raise ValueError(reason)
    except (OSError, ValueError) as exc:
        return (summary(CheckStatus.ERROR, str(exc)),)
    results = []
    for overlap in sorted(data["overlaps"], key=lambda o: (-o["volume"], o["a"], o["b"])):
        a, b, volume = overlap["a"], overlap["b"], overlap["volume"]
        limit = allowed.get(frozenset((a, b)), 0.0)
        if volume <= max(ROUNDING_MM3, limit):
            continue
        more = f", {limit:g} mm3 allowed" if limit else ""
        measured = {"a": a, "b": b, "collision_volume_mm3": volume, "boxes_mm": overlap["boxes"]}
        results.append(
            CheckResult(
                check_id=f"{CHECK}.{len(results)}",
                name="Collision",
                status=CheckStatus.FAIL,
                message=f"{a} and {b} overlap: collision_volume_mm3 = {volume:.4f}{more}",
                evidence=(json.dumps(measured, sort_keys=True),),
                affected_objects=(a, b),
                locations=tuple(
                    Location(
                        **{
                            f"{axis}_mm": round((p + q) / 2, 4)
                            for axis, p, q in zip("xyz", low, high, strict=True)
                        },
                        note=f"{a} and {b}",
                    )
                    for low, high in overlap["boxes"]
                ),
                source="OpenCASCADE boolean intersection",
            )
        )
    count = f"{len(data['bodies'])} bodies, {data['compared']} pairs"
    bodies = json.dumps(data["bodies"])
    if results:
        head = summary(CheckStatus.FAIL, f"{len(results)} collisions among {count}", bodies)
    else:
        head = summary(CheckStatus.PASS, f"No collision among {count}", bodies)
    clearance_results = []
    for entry in data.get("clearances", []):
        cid = f"assembly.clearance.{entry['name']}"
        label = entry["kind"].replace("_", " ")
        if entry.get("error"):
            clearance_results.append(
                CheckResult(
                    check_id=cid,
                    name=f"Clearance {entry['name']}",
                    status=CheckStatus.FAIL,
                    message=f"{label}: {entry['error']}",
                    source="OpenCASCADE minimum distance",
                )
            )
            continue
        dist, limit = entry["distance_mm"], entry["min_mm"]
        pair = tuple(entry["pair"])
        passed = dist >= limit - 1e-6
        detail = {
            "rule": entry["name"],
            "kind": entry["kind"],
            "a": pair[0],
            "b": pair[1],
            "distance_mm": dist,
            "min_mm": limit,
        }
        clearance_results.append(
            CheckResult(
                check_id=cid,
                name=f"Clearance {entry['name']}",
                status=CheckStatus.PASS if passed else CheckStatus.FAIL,
                message=(
                    f"{label}: {pair[0]} and {pair[1]} have {dist:.4f} mm clearance "
                    f"(minimum {limit:g} mm)"
                    if passed
                    else f"{label}: {pair[0]} and {pair[1]} are {dist:.4f} mm apart, "
                    f"at least {limit:g} mm required"
                ),
                evidence=(json.dumps(detail, sort_keys=True),),
                affected_objects=pair,
                locations=tuple(
                    Location(x_mm=x, y_mm=y, z_mm=z, note=f"{pair[0]} / {pair[1]}")
                    for x, y, z in entry["points"]
                ),
                source="OpenCASCADE minimum distance",
            )
        )
    if drawn and "anchors" in data:
        wrong = data["anchors"]
        count = len(project.anchors)
        anchored = CheckResult(
            check_id="assembly.colliders",
            name="Colliders and mounting anchors",
            status=CheckStatus.FAIL if wrong else CheckStatus.PASS,
            message="; ".join(wrong) or f"glTF in metres, {count} mounting anchors",
            source="OpenCASCADE tessellation",
        )
        return head, *results, *clearance_results, drawn, anchored
    return head, *results, *clearance_results, *((drawn,) if drawn else ())
