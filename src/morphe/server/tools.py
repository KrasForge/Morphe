"""The six tools. Each works on a candidate and answers in at most 2 KiB."""

import json
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import Field

from morphe.bom.rollup import audit
from morphe.cad import build_parts
from morphe.eda.chora_surrogate import (
    CHORA_MODEL_SCHEMA,
    DEFAULT_CORNER_COUNT,
    DEFAULT_MASTER_SEED,
    lower_bom_tolerance_to_chora_model,
    lower_colliders_control_loop_to_chora_model,
    lower_lumped_thermal_to_chora_model,
    screen_physics_corners_for_fem_drc,
)
from morphe.eda.laplace_cosim_v2 import (
    DEFAULT_LAPLACE_SEED,
)
from morphe.eda.laplace_cosim_v2 import (
    generate_verilator_dpi_fault_bus_cpp as _generate_verilator_dpi_fault_bus_cpp,
)
from morphe.eda.laplace_cosim_v2 import (
    run_dual_seed_x_scramble_cosim as _run_dual_seed_x_scramble_cosim,
)
from morphe.eda.laplace_cosim_v2 import (
    run_hw_glitch_and_fault_campaign as _run_hw_glitch_and_fault_campaign,
)
from morphe.eda.lenses import (
    drc_lvs_cluster_diagnose as _drc_lvs_cluster_diagnose,
)
from morphe.eda.lenses import (
    enforce_lens_budget as _enforce_lens_budget,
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
from morphe.eda.logos_bridge import (
    emit_rdl_via_logos_glossa as _emit_rdl_via_logos_glossa,
)
from morphe.eda.logos_bridge import (
    run_logos_hw_security_check as _run_logos_hw_security_check,
)
from morphe.eda.logos_bridge import (
    run_logos_sva_and_lec as _run_logos_sva_and_lec,
)
from morphe.eda.logos_bridge import (
    verify_pcb_power_tree_via_logos as _verify_pcb_power_tree_via_logos,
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


def screen_physics_corners_tool(
    store: Store,
    project: str,
    spec_path: str,
    candidate: str | None = None,
    corners: int = DEFAULT_CORNER_COUNT,
    master_seed: int = DEFAULT_MASTER_SEED,
) -> dict:
    """ADR-0017 fast 10,000-corner physics screening & top-3 CalculiX/KiCad handoff."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / spec_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise Refused(f"Physics spec not found inside project: {spec_path}")

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"Invalid physics spec JSON: {exc}") from exc

    models: list[dict[str, Any]] = []
    if isinstance(raw, list):
        models = raw
    elif isinstance(raw, dict) and raw.get("schema") == CHORA_MODEL_SCHEMA:
        models = [raw]
    elif isinstance(raw, dict):
        if "models" in raw and isinstance(raw["models"], list):
            models.extend(raw["models"])
        if "bom" in raw:
            models.append(
                lower_bom_tolerance_to_chora_model(
                    raw["bom"],
                    power_rails=raw.get("power_rails"),
                    design_id=raw.get("design_id") or project,
                    master_seed=master_seed,
                    trajectories=corners,
                )
            )
        if "thermal" in raw:
            models.append(
                lower_lumped_thermal_to_chora_model(
                    raw["thermal"],
                    design_id=raw.get("design_id") or project,
                    master_seed=master_seed,
                    trajectories=corners,
                )
            )
        if "colliders" in raw or "colliders_path" in raw:
            colliders_src: Path | dict[str, Any]
            if "colliders_path" in raw:
                cpath = (root / str(raw["colliders_path"])).resolve()
                if not cpath.is_relative_to(root.resolve()) or not cpath.is_file():
                    raise Refused(
                        f"Colliders artifact not found inside project: {raw['colliders_path']}"
                    )
                colliders_src = cpath
            else:
                colliders_src = raw["colliders"]
            models.append(
                lower_colliders_control_loop_to_chora_model(
                    colliders_src,
                    control_spec=raw.get("control_loop"),
                    design_id=raw.get("design_id") or project,
                    master_seed=master_seed,
                    trajectories=corners,
                )
            )

    if not models:
        raise Refused("Physics spec produced zero chora.model-v1 models")

    try:
        screened = screen_physics_corners_for_fem_drc(
            models,
            corners=corners,
            master_seed=master_seed,
            design_id=project,
        )
    except ValueError as exc:
        raise Refused(str(exc)) from exc

    compact_corners = [
        {
            "rank": c["rank"],
            "corner_id": c["corner_id"],
            "severity_score": c["severity_score"],
            "worst_droop_mv": c["worst_droop_mv"],
            "thermal_peak_c": c["thermal_peak_c"],
            "control_overshoot_pct": c["control_overshoot_pct"],
        }
        for c in screened["top_3_corners"]
    ]
    receipt = screened["receipt"]
    status_map = {
        "verified_envelope": "PASS",
        "invariant_violated": "PASS",
        "needs_parameters": "NEEDS_PARAMETERS",
        "provenance_rejected": "REJECTED",
    }
    payload: dict[str, Any] = {
        "lens": "screen_physics_corners",
        "status": status_map.get(screened["status"], "ERROR"),
        "chora_status": screened["status"],
        "candidate": resolved,
        "corners_screened": screened["corners_screened"],
        "elapsed_ms": screened["elapsed_ms"],
        "top_3_corners": compact_corners,
        "handoff_schema": screened["handoff"]["schema"] if screened["handoff"] else None,
        "receipt_schema": receipt["schema"],
        "output_sha256": receipt["output_sha256"],
        "model_sha256": receipt["model_sha256"],
        "signature": receipt["signature"],
    }
    if screened.get("missing_parameters"):
        payload["missing_parameters"] = screened["missing_parameters"]

    with store.work() as temporary:
        return _enforce_lens_budget(
            payload,
            list_key="top_3_corners",
            spill_dir=Path(temporary),
            spill_filename="screen_physics_corners.json",
        )


def logos_hw_verify_tool(
    store: Store,
    project: str,
    mode: str,
    target_path: str,
    candidate: str | None = None,
    gate_netlist_path: str | None = None,
    proof_receipt_path: str | None = None,
    depth: int = 20,
) -> dict:
    """ADR-0021 Morphe <-> Logos (:8300) formal hardware verification & Glossa RDL bridge."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / target_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.exists():
        raise Refused(f"Target path not found inside project: {target_path}")

    with store.work() as temporary:
        tmp_dir = Path(temporary)
        if mode == "hw_security":
            verdict = _run_logos_hw_security_check(target)
            payload: dict[str, Any] = {
                "lens": "logos_hw_verify",
                "mode": mode,
                "status": "PASS" if verdict["passed"] else "FAIL",
                "verdict": verdict["status"],
                "schema": verdict["schema"],
                "pack_id": verdict["pack_id"],
                "facts_merkle_root": verdict["facts_merkle_root"],
                "summary": verdict["summary"],
                "candidate": resolved,
                "items": [
                    {
                        "rule_id": v["rule_id"],
                        "severity": v["severity"],
                        "primary": v["primary"],
                        "secondary": v["secondary"],
                    }
                    for v in verdict["violations"]
                ],
            }
        elif mode == "sva_lec":
            gate_target: Path | None = None
            if gate_netlist_path is not None:
                gate_target = (root / gate_netlist_path).resolve()
                if not gate_target.is_relative_to(root.resolve()) or not gate_target.is_file():
                    raise Refused(
                        f"Gate netlist not found inside project: {gate_netlist_path}"
                    )
            res = _run_logos_sva_and_lec(
                target,
                gate_netlist=gate_target,
                depth=depth,
                spill_dir=tmp_dir,
            )
            payload = {
                "lens": "logos_hw_verify",
                "mode": mode,
                "status": "PASS" if res["passed"] else "FAIL",
                "verdict": res["verdict"],
                "error_code": res["error_code"],
                "eqy_lec_status": res["eqy_lec_status"],
                "receipt_schema": res["receipt"]["schema"],
                "receipt_id": res["receipt"]["receipt_id"],
                "cover_obligations_satisfied": res["receipt"]["cover_obligations_satisfied"],
                "envelope_schema": res["envelope"]["schema"] if res["envelope"] else None,
                "witness_kind": res["witness"]["witness_kind"] if res["witness"] else None,
                "candidate": resolved,
                "items": res["messages"][:6],
            }
        elif mode == "pcb_power_tree":
            res = _verify_pcb_power_tree_via_logos(target)
            payload = {
                "lens": "logos_hw_verify",
                "mode": mode,
                "status": "PASS" if res["passed"] else "FAIL",
                "verdict": res["status"],
                "error_code": res["error_code"],
                "receipt_schema": res["receipt"]["schema"],
                "receipt_id": res["receipt"]["receipt_id"],
                "witness_kind": res["witness"]["witness_kind"] if res["witness"] else None,
                "power_up_sequence": res["power_up_sequence"],
                "candidate": resolved,
                "items": (
                    res["witness"]["unsat_core_atoms"] if res["witness"] else []
                ),
            }
        elif mode == "emit_rdl":
            proof_receipt: dict[str, Any] | None = None
            if proof_receipt_path is not None:
                pr_target = (root / proof_receipt_path).resolve()
                if not pr_target.is_relative_to(root.resolve()) or not pr_target.is_file():
                    raise Refused(
                        f"Proof receipt not found inside project: {proof_receipt_path}"
                    )
                try:
                    proof_receipt = json.loads(pr_target.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise Refused(f"Invalid proof receipt JSON: {exc}") from exc
            res = _emit_rdl_via_logos_glossa(
                target,
                out_dir=tmp_dir / "glossa_out",
                proof_receipt=proof_receipt,
            )
            payload = {
                "lens": "logos_hw_verify",
                "mode": mode,
                "status": "PASS" if res["passed"] else "FAIL",
                "verdict": res["receipt"]["verdict"],
                "error_code": res["error_code"],
                "addrmap": res["addrmap"],
                "systemrdl_sha256": res["systemrdl_sha256"],
                "receipt_schema": res["receipt"]["schema"],
                "receipt_id": res["receipt"]["receipt_id"],
                "candidate": resolved,
                "items": sorted(res["written_files"].keys()),
            }
        else:
            raise Refused(
                f"Unsupported logos_hw_verify mode: {mode!r} "
                "(expected hw_security, sva_lec, pcb_power_tree, or emit_rdl)"
            )

        return _enforce_lens_budget(
            payload,
            list_key="items",
            spill_dir=tmp_dir,
            spill_filename=f"logos_hw_verify_{mode}.json",
        )


def laplace_hw_cosim_v2_tool(
    store: Store,
    project: str,
    mode: str,
    spec_path: str,
    candidate: str | None = None,
    seed: int | None = None,
) -> dict:
    """ADR-0022 Verilator 5.052 dual-seed 'X-scrambling, DPI fault bus & glitch campaign."""
    resolved, root = _candidate_root(store, project, candidate)
    target = (root / spec_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise Refused(f"Co-sim spec not found inside project: {spec_path}")

    spec_data: dict[str, Any] = {}
    rtl_source: Path | None = None
    if target.suffix.lower() == ".json":
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Refused(f"Invalid co-sim spec JSON: {exc}") from exc
        if not isinstance(loaded, dict):
            raise Refused("Co-sim spec JSON must be an object")
        spec_data = loaded
    else:
        rtl_source = target

    with store.work() as temporary:
        tmp_dir = Path(temporary)
        if mode == "dpi_bus":
            try:
                res = _generate_verilator_dpi_fault_bus_cpp(
                    design_id=str(spec_data.get("design_id") or project),
                    top_module=str(spec_data.get("top_module", "Vtop")),
                    sram_words=int(spec_data.get("sram_words", 256)),
                    fifo_depth=int(spec_data.get("fifo_depth", 16)),
                    power_gated_regs=spec_data.get(
                        "power_gated_regs",
                        ("DMA_CTRL", "DMA_SRC", "DMA_DST", "DMA_LEN", "AES_TAG", "STATUS"),
                    ),
                    bus_protocol=spec_data.get("bus_protocol", "axi4_lite"),
                    out_dir=tmp_dir / "dpi_bus",
                )
            except ValueError as exc:
                raise Refused(str(exc)) from exc
            payload: dict[str, Any] = {
                "lens": "laplace_hw_cosim_v2",
                "mode": mode,
                "status": "PASS" if res["force_release_free"] else "FAIL",
                "schema": res["schema"],
                "design_id": res["design_id"],
                "verilator_version": res["verilator_version"],
                "cpp_standard": res["cpp_standard"],
                "bus_protocol": res["bus_protocol"],
                "force_release_free": res["force_release_free"],
                "header_sha256": res["header_sha256"],
                "harness_sha256": res["harness_sha256"],
                "candidate": resolved,
                "items": res["supported_faults"],
            }
        elif mode == "x_scramble":
            eff_seed = int(
                seed if seed is not None else spec_data.get("seed", DEFAULT_LAPLACE_SEED)
            )
            try:
                res = _run_dual_seed_x_scramble_cosim(
                    design_id=str(spec_data.get("design_id") or project),
                    seed=eff_seed,
                    total_cycles=int(spec_data.get("total_cycles", 32)),
                    reset_cycles=int(spec_data.get("reset_cycles", 4)),
                    epoch_stride_cycles=int(spec_data.get("epoch_stride_cycles", 4)),
                    sram_base_addr=int(spec_data.get("sram_base_addr", 0x20000000)),
                    sram_words=int(spec_data.get("sram_words", 64)),
                    fifo_depth=int(spec_data.get("fifo_depth", 16)),
                    reset_initializes_sram=bool(spec_data.get("reset_initializes_sram", True)),
                    reset_initializes_fifo=bool(spec_data.get("reset_initializes_fifo", True)),
                    reset_initializes_power_gated_regs=bool(
                        spec_data.get("reset_initializes_power_gated_regs", True)
                    ),
                    dma_read_cycle=spec_data.get("dma_read_cycle"),
                    dma_ctrl_sram_addr=int(spec_data.get("dma_ctrl_sram_addr", 0x20000010)),
                    dma_reads_before_reset=bool(spec_data.get("dma_reads_before_reset", False)),
                    mmio_ops=spec_data.get("mmio_ops"),
                    rtl_source=rtl_source,
                    spill_dir=tmp_dir,
                )
            except ValueError as exc:
                raise Refused(str(exc)) from exc
            first_leak = res["first_leak"]
            payload = {
                "lens": "laplace_hw_cosim_v2",
                "mode": mode,
                "status": res["status"],
                "error_code": res["error_code"],
                "sabotage_gate": res["sabotage_gate"],
                "verilator_version": res["verilator_version"],
                "epochs_diverged": res["epochs_diverged"],
                "canary_epochs_diverged": res["receipt"]["canary_double_run"]["epochs_diverged"],
                "receipt_schema": res["receipt"]["schema"],
                "schedule_schema": res["schedule"]["schema"],
                "slice_schema": res["slice"]["schema"] if res["slice"] else None,
                "first_leak": (
                    {
                        "cycle": first_leak["cycle"],
                        "sram_addr_hex": first_leak["sram_addr_hex"],
                        "domain": first_leak["domain"],
                        "target_register": first_leak["target_register"],
                    }
                    if first_leak
                    else None
                ),
                "candidate": resolved,
                "items": [
                    {
                        "cycle": d["cycle"],
                        "sram_addr_hex": d["sram_addr_hex"],
                        "domain": d["domain"],
                    }
                    for d in res["x_scramble_divergences"]
                ],
            }
        elif mode == "fault_campaign":
            if not spec_data:
                raise Refused("fault_campaign mode requires a JSON campaign spec")
            campaign_cfg = dict(spec_data)
            campaign_cfg.setdefault("design_id", project)
            if seed is not None:
                campaign_cfg["seed"] = int(seed)
            try:
                res = _run_hw_glitch_and_fault_campaign(
                    campaign_cfg,
                    spill_dir=tmp_dir,
                )
            except ValueError as exc:
                raise Refused(str(exc)) from exc
            slice_obj = res["slice"]
            payload = {
                "lens": "laplace_hw_cosim_v2",
                "mode": mode,
                "status": res["status"],
                "outcome": res["outcome"],
                "error_code": res["error_code"],
                "verilator_version": res["verilator_version"],
                "epochs_diverged": res["epochs_diverged"],
                "canary_epochs_diverged": res["receipt"]["canary_double_run"]["epochs_diverged"],
                "faults_injected": res["faults_injected"],
                "faults_recovered": res["faults_recovered"],
                "fault_exploited": res["fault_exploited"],
                "minimized_events_count": res["minimized_events_count"],
                "receipt_schema": res["receipt"]["schema"],
                "schedule_schema": res["schedule"]["schema"],
                "slice_schema": slice_obj["schema"] if slice_obj else None,
                "candidate": resolved,
                "items": (
                    slice_obj["causal_chain"]
                    if slice_obj
                    else res["glitch_trapped_events"]
                ),
            }
        else:
            raise Refused(
                f"Unsupported laplace_hw_cosim_v2 mode: {mode!r} "
                "(expected dpi_bus, x_scramble, or fault_campaign)"
            )

        return _enforce_lens_budget(
            payload,
            list_key="items",
            spill_dir=tmp_dir,
            spill_filename=f"laplace_hw_cosim_v2_{mode}.json",
        )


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
    "screen_physics_corners": Tool(
        run=screen_physics_corners_tool,
        scope=READ,
        description=(
            "Screen 10,000 lumped BOM/thermal/control-loop corners via Chora surrogate in "
            "< 300 ms and emit top-3 CalculiX/KiCad handoff + signed chora.receipt-v1."
        ),
        inputs={
            "candidate": CANDIDATE,
            "spec_path": {"type": "string", "maxLength": 200},
            "corners": {"type": "integer", "minimum": 1, "maximum": 100000},
            "master_seed": {"type": "integer", "minimum": 0},
        },
        required=("project", "spec_path"),
    ),
    "logos_hw_verify": Tool(
        run=logos_hw_verify_tool,
        scope=READ,
        description=(
            "ADR-0021 Morphe <-> Logos (:8300) formal hardware verification bridge: "
            "pack-hw-security-v1 CDC/taint/trojan check, SymbiYosys+Bitwuzla SVA/eqy LEC "
            "with cover vacuity gate & logos.envelope-v1, Clingo PCB power-tree check, "
            "and folded Glossa emit-rdl under 2 KiB."
        ),
        inputs={
            "candidate": CANDIDATE,
            "mode": {
                "type": "string",
                "enum": ["hw_security", "sva_lec", "pcb_power_tree", "emit_rdl"],
            },
            "target_path": {"type": "string", "maxLength": 200},
            "gate_netlist_path": {"type": "string", "maxLength": 200},
            "proof_receipt_path": {"type": "string", "maxLength": 200},
            "depth": {"type": "integer", "minimum": 1, "maximum": 128},
        },
        required=("project", "mode", "target_path"),
    ),
    "laplace_hw_cosim_v2": Tool(
        run=laplace_hw_cosim_v2_tool,
        scope=READ,
        description=(
            "ADR-0022 Verilator 5.052 HW/SW co-simulation v2: isolated C++17 DPI fault bus "
            "generation, dual-seed 2-state 'X-scrambling (SAB-LAPLACE-03), and IRQ/DMA/SEU/"
            "voltage+clock glitch-skip campaigns with Canary Double-Run parity & sub-2 KiB "
            "laplace.slice-v1 counterexamples."
        ),
        inputs={
            "candidate": CANDIDATE,
            "mode": {
                "type": "string",
                "enum": ["dpi_bus", "x_scramble", "fault_campaign"],
            },
            "spec_path": {"type": "string", "maxLength": 200},
            "seed": {"type": "integer", "minimum": 0},
        },
        required=("project", "mode", "spec_path"),
    ),
}
