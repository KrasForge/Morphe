"""Runs the gates that a project's manifest asks for. Everything has to pass."""

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from morphe.bom.rollup import audit
from morphe.cad import build_parts
from morphe.datasheets import check_document
from morphe.engineering.constraints import read_constraints
from morphe.engineering.fpga import FamilyRules
from morphe.engineering.pinout import compare_pins
from morphe.fea import MISSING, check_cases
from morphe.kicad import KiCadCLI
from morphe.kicad.netlist import Netlist, read_netlist
from morphe.kicad.reports import interpret
from morphe.mechanical.interference import check_interference
from morphe.models import CheckResult, CheckStatus, VerificationReport
from morphe.models.provenance import canonical_digest, file_digest
from morphe.project import MANIFEST, Fpga, Project
from morphe.receipt import make_receipt

IGNORED = {".git", ".venv", "__pycache__", "build"}
SCRATCH = {".kicad_prl", ".lck"}  # KiCad's window state, not part of the design.


def sources(root: Path) -> dict[str, str]:
    """Digest of every file of the project, apart from what it generates."""
    found = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root)
        if IGNORED & set(name.parts) or path.suffix in SCRATCH or name.name == "fp-info-cache":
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


def check_fpga(fpga: Fpga, root: Path, netlist: Netlist, rails: dict[str, float]) -> CheckResult:
    try:
        rules = FamilyRules.model_validate_json((root / fpga.device).read_text())
        for standard in rules.standards.values():
            check_document(root, standard.evidence)
        return compare_pins(
            refdes=fpga.refdes,
            constraints=read_constraints(root / fpga.constraints),
            rules=rules,
            netlist=netlist,
            rails=rails,
            nets=fpga.nets,
            unused=fpga.unused,
            io_standard=fpga.io_standard,
        )
    except (OSError, ValueError) as exc:
        return CheckResult(
            check_id=f"fpga.pins.{fpga.refdes}",
            name=f"Pins of {fpga.refdes}",
            status=CheckStatus.ERROR,
            message=str(exc),
        )


def check_board(
    project: Project, root: Path, output: Path
) -> tuple[tuple[CheckResult, ...], Netlist | None]:
    """KiCad's own rules, that the board follows the schematic, and the pins of the FPGAs."""
    board = project.board

    def one(kind, name):
        report = output / f"{kind}.json"
        execution = KiCadCLI().check(kind, root / name, report, parity=kind == "drc")
        return interpret(kind, execution, report, root / name).results

    output.mkdir()
    with ThreadPoolExecutor(2) as pool:
        erc = pool.submit(one, "erc", board.schematic)
        drc = pool.submit(one, "drc", board.pcb)
        results = (*erc.result(), *drc.result())
    try:
        netlist = read_netlist(root / board.schematic, output / "netlist.net")
    except (OSError, ValueError, KeyError) as exc:
        failed = CheckResult(
            check_id="schematic.netlist",
            name="Netlist",
            status=CheckStatus.ERROR,
            message=str(exc),
        )
        return (*results, failed), None
    results += tuple(check_fpga(f, root, netlist, board.rails) for f in project.fpgas)
    return results, netlist


def build_project(root: Path, output: Path) -> VerificationReport:
    """Builds the parametric CAD parts and hardware of a project."""
    root = root.resolve()
    before = sources(root)
    project = Project.load(root)
    output = fresh(root, output)
    results: tuple[CheckResult, ...] = ()
    if project.parts or project.hardware:
        results += build_parts(project, root, output)[0]
    if sources(root) != before:
        results += (
            CheckResult(
                check_id="project.sources",
                name="Project sources",
                status=CheckStatus.ERROR,
                message="The project changed while it was built",
            ),
        )
    report = VerificationReport(input_digest=canonical_digest(before), results=results)
    (output / "verification.json").write_text(report.model_dump_json(indent=2))
    return report


def interference_project(
    root: Path, output: Path, *, cad: Path | None = None, drawings: bool = False
) -> VerificationReport:
    """Runs 3D mechanical-PCB interference checks (building CAD parts unless `--cad` is given)."""
    root = root.resolve()
    before = sources(root)
    project = Project.load(root)
    output = fresh(root, output)
    results: tuple[CheckResult, ...] = ()
    if cad is None:
        cad_dir = output / "cad"
        if project.parts or project.hardware:
            results += build_parts(project, root, cad_dir)[0]
    else:
        cad_dir = cad.resolve()
    if project.parts:
        results += check_interference(
            project, root, cad_dir, output / "drawings" if drawings else None
        )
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


def verify_project(root: Path, output: Path) -> VerificationReport:
    root = root.resolve()
    before = sources(root)
    project = Project.load(root)
    output = fresh(root, output)
    results: tuple[CheckResult, ...] = ()
    netlist = None
    if project.board:
        checked, netlist = check_board(project, root, output / "board")
        results += checked
    checked, bom = audit(project, root, netlist)
    results += checked
    (output / "bom.json").write_text(bom.model_dump_json(by_alias=True, indent=2) + "\n")
    if project.parts or project.hardware:
        results += build_parts(project, root, output / "cad")[0]
    if project.parts:
        results += check_interference(project, root, output / "cad", output / "drawings")
        results += check_cases(project, root, output / "cad")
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


NOTICE = (
    "Every automatic gate passed for exactly these sources. Nobody has approved them for "
    "manufacturing: that takes the signed release in docs/workflows/manufacturing-release.md."
)


def skipped(project: Project, report: VerificationReport) -> list[str] | None:
    """Skipped checks that the manifest makes optional, or None if anything else is not passed."""
    optional = {f"fea.{case.name}" for case in project.fea if not case.required}
    found = []
    for check in report.results:
        if check.status == CheckStatus.PASS:
            continue
        missing = check.status == CheckStatus.SKIP and check.message.startswith(MISSING)
        if not missing or check.check_id not in optional:
            return None
        found.append(f"{check.check_id}: {check.message}")
    return found if report.results else None


def export_fab(root: Path, output: Path) -> VerificationReport:
    """Checks the project and writes the fabrication files, but only if every gate passed.

    An FEA case with `required = false` may be missing its solver; the files then say so.
    There is no way to pass in an older report or to leave a gate out.
    """
    root, output = root.resolve(), output.resolve()
    report = verify_project(root, output)
    try:
        project = Project.load(root)
    except (OSError, ValueError):
        project = None  # Changed since: the digest below would not fit either.
    left_out = skipped(project, report) if project else None
    if left_out is None:
        return report
    unfinished = output / "fab.unfinished"
    unfinished.mkdir()
    failed = []
    if project.board:
        for kind, name in (
            ("gerbers", "gerbers"),
            ("drill", "drill"),
            ("pos", "positions.csv"),
            ("bom", "kicad-bom.csv"),
            ("step", "board.step"),
        ):
            design = project.board.schematic if kind == "bom" else project.board.pcb
            result = KiCadCLI().export(kind, root / design, unfinished / name)
            if result.exit_code != 0 or result.error:
                failed.append(f"{name}: {result.error or result.stderr.strip()}")
    shutil.copy(output / "bom.json", unfinished)
    if project.parts:
        shutil.copytree(output / "drawings", unfinished / "drawings")
        shutil.copy(output / "colliders.glb", unfinished)
        (unfinished / "cad").mkdir()
        for part in project.parts:
            for fmt in part.process.exports:
                shutil.copy(output / "cad" / f"{part.name}.{fmt}", unfinished / "cad")
    if canonical_digest(sources(root)) != report.input_digest:
        failed.append("The project changed during the export")
    export = CheckResult(
        check_id="fab.export",
        name="Fabrication files",
        status=CheckStatus.ERROR if failed else CheckStatus.PASS,
        message="; ".join(failed) or "Written to fab/",
    )
    report = report.model_copy(update={"results": (*report.results, export)})
    (output / "verification.json").write_text(report.model_dump_json(indent=2))
    if not failed:
        files = {
            p.relative_to(unfinished).as_posix(): file_digest(p)
            for p in sorted(unfinished.rglob("*"))
            if p.is_file()
        }
        manifest = {
            "schema": "morphe.fab-v1",
            "project": project.name,
            "revision": project.revision,
            "input_digest": report.input_digest,
            "verification": file_digest(output / "verification.json"),
            "notice": NOTICE,
            "skipped": left_out,
            "files": files,
        }
        (unfinished / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        unfinished.rename(output / "fab")
        make_receipt(project, report, output, left_out).write(output)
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
