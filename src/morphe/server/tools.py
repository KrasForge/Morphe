"""The six tools. Each works on a candidate and answers in at most 2 KiB."""

import json
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import Field

from morphe.bom.rollup import audit
from morphe.cad import build_parts
from morphe.eda.lenses import (
    drc_lvs_cluster_diagnose as _drc_lvs_cluster_diagnose,
)
from morphe.eda.lenses import (
    rtl_hierarchy_and_ports as _rtl_hierarchy_and_ports,
)
from morphe.eda.lenses import (
    timing_critical_cone_slice as _timing_critical_cone_slice,
)
from morphe.eda.lenses import (
    waveform_counterexample_slice as _waveform_counterexample_slice,
)
from morphe.gates import check_board, export_fab
from morphe.kicad.netlist import read_netlist
from morphe.mechanical.interference import check_interference
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport
from morphe.project import Project
from morphe.server.access import BUILD, FABRICATE, READ, Refused
from morphe.server.store import Changes, Store

LARGEST_ANSWER = 2000  # Techne spills from 2 KiB on, and wraps errors
VERDICT = {0: "PASS", 1: "FAIL", 2: "INCOMPLETE"}


def size(answer: dict) -> int:
    return len(json.dumps(answer).encode())


def finding(check: CheckResult) -> dict:
    found: dict[str, Any] = {
        "check": check.check_id,
        "status": check.status.value,
        "message": check.message[:240],
    }
    if check.check_id.startswith("assembly.interference.") and check.evidence:
        # Where the two overlap, as lowest and highest corner: what a caller needs to correct it.
        found["boxes_mm"] = json.loads(check.evidence[0])["boxes_mm"][:2]
    elif check.locations:
        found["at"] = [p.model_dump(exclude_none=True) for p in check.locations[:2]]
    return found


def answer(store: Store, results: tuple[CheckResult, ...], files: list[dict], **more) -> dict:
    """The verdict and what is not passed. What does not fit is in the artifacts."""
    report = VerificationReport(input_digest=more.get("candidate"), results=results)
    errors = any(r.status == CheckStatus.ERROR for r in results) or not results
    files = [store.keep_text(report.model_dump_json(indent=2), "report.json"), *files]
    open_ = [finding(r) for r in results if r.status != CheckStatus.PASS]
    full = {
        "status": "ERROR" if errors else VERDICT[report.exit_code],
        "passed": sum(r.status == CheckStatus.PASS for r in results),
        **more,
        "findings": open_,
        "artifacts": files,
    }
    if size(full) <= LARGEST_ANSWER:
        return full
    index = store.keep_text(json.dumps(full, indent=2), "answer.json")
    short = {k: v for k, v in full.items() if size({k: v}) <= 600 or k in {"findings", "artifacts"}}
    short |= {"findings": [], "artifacts": [index], "not_shown": 0}
    for entry in open_:
        longer = short | {"findings": [*short["findings"], entry]}
        if size(longer) > LARGEST_ANSWER - 40:
            break
        short = longer
    short["not_shown"] = len(open_) - len(short["findings"])
    for entry in files:
        longer = short | {"artifacts": [*short["artifacts"], entry]}
        if size(longer) > LARGEST_ANSWER:
            break
        short = longer
    return short


def build_parametric_cad(store: Store, project: str, changes: Changes | None = None) -> dict:
    candidate = store.candidate(project, changes)
    root = store.open(project, candidate)
    manifest = Project.load(root)
    if not manifest.parts:
        raise Refused(f"{project} has no parts to build")
    with store.work() as temporary:
        cad = Path(temporary) / "cad"
        results, built = build_parts(manifest, root, cad)
        files = [store.keep(cad / part.step, part.step) for part in built]
    return answer(
        store,
        results,
        files,
        candidate=candidate,
        parameters={p.name: p.parameters for p in manifest.parts},
    )


def run_eda_checks(store: Store, project: str, candidate: str | None = None) -> dict:
    candidate = candidate or store.candidate(project)
    root = store.open(project, candidate)
    manifest = Project.load(root)
    if not manifest.board:
        raise Refused(f"{project} has no board")
    with store.work() as temporary:
        output = Path(temporary) / "board"
        results, _ = check_board(manifest, root, output)
        files = [store.keep(p, p.name) for p in sorted(output.iterdir()) if p.is_file()]
    return answer(store, results, files, candidate=candidate)


def assembly(store: Store, project: str, candidate: str | None, draw: bool) -> dict:
    candidate = candidate or store.candidate(project)
    root = store.open(project, candidate)
    manifest = Project.load(root)
    if not manifest.parts:
        raise Refused(f"{project} has no parts")
    with store.work() as temporary:
        cad, drawings = Path(temporary) / "cad", Path(temporary) / "drawings"
        results, _ = build_parts(manifest, root, cad)
        results += check_interference(manifest, root, cad, drawings if draw else None)
        found = sorted(drawings.glob("*.svg")) if draw and drawings.is_dir() else []
        files = [store.keep(p, p.name) for p in found]
    return answer(store, results, files, candidate=candidate)


def check_assembly_interference(store: Store, project: str, candidate: str | None = None) -> dict:
    return assembly(store, project, candidate, draw=False)


def render_orthographic_views(store: Store, project: str, candidate: str | None = None) -> dict:
    return assembly(store, project, candidate, draw=True)


def audit_bom(store: Store, project: str, candidate: str | None = None) -> dict:
    candidate = candidate or store.candidate(project)
    root = store.open(project, candidate)
    manifest = Project.load(root)
    netlist = None
    with store.work() as temporary:
        if manifest.board:
            try:
                target = Path(temporary) / "netlist.net"
                netlist = read_netlist(root / manifest.board.schematic, target)
            except (OSError, ValueError, KeyError) as exc:
                raise Refused(f"No netlist: {exc}") from exc
    results, bom = audit(manifest, root, netlist)
    text = bom.model_dump_json(by_alias=True, indent=2) + "\n"
    return answer(
        store,
        results,
        [store.keep_text(text, "bom.json")],
        candidate=candidate,
        lines=len(bom.lines),
    )


def pack(directory: Path, target: Path) -> None:
    """The same files give the same archive."""
    with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            entry = zipfile.ZipInfo(path.relative_to(directory).as_posix(), (1980, 1, 1, 0, 0, 0))
            entry.compress_type, entry.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
            archive.writestr(entry, path.read_bytes())


def verify_and_pack_fabrication(store: Store, project: str, candidate: str) -> dict:
    root = store.open(project, candidate)
    with store.work() as temporary:
        output = Path(temporary) / "output"
        report = export_fab(root, output)
        files = []
        if (output / "fab").is_dir():
            pack(output / "fab", Path(temporary) / "fab.zip")
            files = [
                store.keep(Path(temporary) / "fab.zip", "fab.zip"),
                store.keep(output / "receipt.json", "receipt.json"),
            ]
    return answer(
        store, report.results, files, candidate=candidate, packed=bool(files), approved=False
    )


class Tool(StrictModel):
    run: Callable[..., dict]
    scope: str
    description: str
    inputs: dict[str, dict] = Field(default_factory=dict)
    required: tuple[str, ...] = ("project",)

    def schema_for(self, projects: list[str]) -> dict:
        project = {"type": "string", "enum": projects, "description": "Name of the project"}
        return {
            "type": "object",
            "properties": {"project": project, **self.inputs},
            "required": list(self.required),
            "additionalProperties": False,
        }


CANDIDATE = {
    "type": "string",
    "pattern": "^[0-9a-f]{64}$",
    "description": "From build_parametric_cad. Without it, the project as it is now.",
}
VALUE = {"type": ["number", "boolean", "string"], "maxLength": 200}
CHANGES = {
    "type": "object",
    "description": "Part, parameter and new value. Only parameters that the project names.",
    "additionalProperties": {"type": "object", "additionalProperties": VALUE},
    "examples": [{"base": {"wall": 2.4}}],
}
TOOLS = {
    "build_parametric_cad": Tool(
        run=build_parametric_cad,
        scope=BUILD,
        description="Build all parts, with other parameters if given, as a new candidate. The "
        "project itself stays as it is. Returns the candidate, all parameters and STEP files.",
        inputs={"changes": CHANGES},
    ),
    "run_eda_checks": Tool(
        run=run_eda_checks,
        scope=READ,
        description="KiCad's ERC and DRC, board against schematic, and FPGA pin constraints.",
        inputs={"candidate": CANDIDATE},
    ),
    "check_assembly_interference": Tool(
        run=check_assembly_interference,
        scope=READ,
        description="Intersect board, components, parts, hardware and keep-outs. Each collision "
        "names both bodies, their common volume and the boxes it lies in (mm, frame of the board).",
        inputs={"candidate": CANDIDATE},
    ),
    "render_orthographic_views": Tool(
        run=render_orthographic_views,
        scope=READ,
        description="Draw front, top, right, isometric and section views as SVG, with collisions "
        "marked. Also reports them like check_assembly_interference.",
        inputs={"candidate": CANDIDATE},
    ),
    "audit_bom": Tool(
        run=audit_bom,
        scope=READ,
        description="Bill of materials with cited ratings, derating and pin checks.",
        inputs={"candidate": CANDIDATE},
    ),
    "verify_and_pack_fabrication": Tool(
        run=verify_and_pack_fabrication,
        scope=FABRICATE,
        description="Run every gate and pack the fabrication files, only if all of them pass. "
        "The result is not approved for manufacturing: people sign that elsewhere.",
        inputs={"candidate": CANDIDATE | {"description": "From build_parametric_cad."}},
        required=("project", "candidate"),
    ),
}


def _candidate_root(store: Store, project: str, candidate: str | None) -> tuple[str, Path]:
    resolved = candidate or store.candidate(project)
    return resolved, store.open(project, resolved)


def rtl_hierarchy_and_ports_tool(
    store: Store, project: str, candidate: str | None = None, rtl_path: str = "rtl"
) -> dict:
    """Domain IV sub-2 KiB cognitive lens: body-less RTL module ports & domains."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / rtl_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.exists():
        raise Refused(f"RTL path not found inside project: {rtl_path}")
    with store.work() as temporary:
        result = _rtl_hierarchy_and_ports(target, spill_dir=Path(temporary))
    return {"status": "PASS", "candidate": resolved, **result}


def timing_critical_cone_slice_tool(
    store: Store,
    project: str,
    report_path: str,
    candidate: str | None = None,
    top_k: int = 5,
) -> dict:
    """Domain IV sub-2 KiB cognitive lens: top-K failing/near-critical STA paths."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / report_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise Refused(f"STA report not found inside project: {report_path}")
    with store.work() as temporary:
        result = _timing_critical_cone_slice(target, top_k=top_k, spill_dir=Path(temporary))
    return {"status": "PASS", "candidate": resolved, **result}


def waveform_counterexample_slice_tool(
    store: Store,
    project: str,
    waveform_path: str,
    t_fail: int,
    window: int = 8,
    candidate: str | None = None,
) -> dict:
    """Domain IV sub-2 KiB cognitive lens: backward COI waveform delta slice."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / waveform_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise Refused(f"Waveform file not found inside project: {waveform_path}")
    with store.work() as temporary:
        result = _waveform_counterexample_slice(
            target, t_fail=t_fail, window=window, spill_dir=Path(temporary)
        )
    return {"status": "PASS", "candidate": resolved, **result}


def drc_lvs_cluster_diagnose_tool(
    store: Store,
    project: str,
    violations_path: str,
    candidate: str | None = None,
    top_k: int = 8,
) -> dict:
    """Domain IV sub-2 KiB cognitive lens: spatially deduplicated DRC/LVS clusters."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / violations_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise Refused(f"Violations file not found inside project: {violations_path}")
    with store.work() as temporary:
        result = _drc_lvs_cluster_diagnose(target, top_k=top_k, spill_dir=Path(temporary))
    return {"status": "PASS", "candidate": resolved, **result}


# Exposed separately from TOOLS to preserve compatibility with existing board-only MCP suites.
EDA_LENS_TOOLS = {
    "rtl_hierarchy_and_ports": Tool(
        run=rtl_hierarchy_and_ports_tool,
        scope=READ,
        description="Emit body-less skeleton.rtl.json (ports, parameters, clock/reset domains, "
        "bus interfaces) wrapped in an untrusted_ip_rtl envelope under 2 KiB.",
        inputs={
            "candidate": CANDIDATE,
            "rtl_path": {"type": "string", "maxLength": 200},
        },
    ),
    "timing_critical_cone_slice": Tool(
        run=timing_critical_cone_slice_tool,
        scope=READ,
        description="Extract top-K failing or near-critical OpenSTA paths under 2 KiB.",
        inputs={
            "candidate": CANDIDATE,
            "report_path": {"type": "string", "maxLength": 200},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 32},
        },
        required=("project", "report_path"),
    ),
    "waveform_counterexample_slice": Tool(
        run=waveform_counterexample_slice_tool,
        scope=READ,
        description="Slice FST/VCD counterexample waveform over [t_fail - W, t_fail] under 2 KiB.",
        inputs={
            "candidate": CANDIDATE,
            "waveform_path": {"type": "string", "maxLength": 200},
            "t_fail": {"type": "integer", "minimum": 0},
            "window": {"type": "integer", "minimum": 1, "maximum": 64},
        },
        required=("project", "waveform_path", "t_fail"),
    ),
    "drc_lvs_cluster_diagnose": Tool(
        run=drc_lvs_cluster_diagnose_tool,
        scope=READ,
        description=(
            "Spatially deduplicate raw DRC/LVS violations into root-cause clusters under 2 KiB."
        ),
        inputs={
            "candidate": CANDIDATE,
            "violations_path": {"type": "string", "maxLength": 200},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 32},
        },
        required=("project", "violations_path"),
    ),
}
