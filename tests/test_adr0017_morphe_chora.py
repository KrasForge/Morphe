"""ADR-0017 (MORPHE-140) Verification Suite: 0D/1D Physics Surrogates & 10,000-Corner Screening.

Proves:
(a) BOM passive tolerance + multi-node lumped thermal R_th/C_th + binary ``colliders.glb`` RK45
    control-loop lowering into canonical ``chora.model-v1`` with ``source_kind: "morphe_lumped"``,
    SHA-256 input provenance digests, and ``Kinesis`` strictly parked at Stage 0.
(b) Missing/null required constants emit ``status: "unbound"`` (``halt_on_unbound: true``) and
    trigger a zero-guess ``needs_parameters`` halt with ``trajectories_executed == 0``.
(c) 10,000-corner screening completes in ``< 300 ms`` and emits the exact top-3 worst-case corner
    tuples formatted for downstream CalculiX FEM & KiCad DRC verification, bound by a signed
    ``chora.receipt-v1``.
(d) Deterministic bit-identical corner ranking, handoff bundle, and signed ``chora.receipt-v1``
    across repeated seeded runs.
(e) ``screen_physics_corners`` exposed in ``EDA_LENS_TOOLS`` without modifying legacy ``TOOLS``.
"""

from __future__ import annotations

import copy
import json
import struct
import time
from pathlib import Path

import pytest

from morphe.eda import (
    CHORA_MODEL_SCHEMA,
    CHORA_RECEIPT_SCHEMA,
    CHORA_WITNESS_SCHEMA,
    HANDOFF_BUNDLE_SCHEMA,
    KINESIS_STAGE_PARKED,
    MAX_LENS_BYTES,
    SOURCE_KIND_MORPHE_LUMPED,
    SOURCE_KIND_UNBOUND,
    canonical_json_bytes,
    lower_bom_tolerance_to_chora_model,
    lower_colliders_control_loop_to_chora_model,
    lower_lumped_thermal_to_chora_model,
    screen_physics_corners_for_fem_drc,
    validate_chora_model_v1,
    verify_chora_receipt_signature,
)

# ---------------------------------------------------------------------------
# Reference fixtures
# ---------------------------------------------------------------------------

REFERENCE_BOM = {
    "design_id": "morphe-ctrl-carrier-v1",
    "ambient_temp_c": 25.0,
    "operating_temp_c": 85.0,
    "components": [
        {
            "ref": "R1",
            "kind": "R",
            "nominal": 10_000.0,
            "tolerance_pct": 1.0,
            "tempco_ppm_c": 100.0,
        },
        {
            "ref": "R2",
            "kind": "R",
            "nominal": 4_700.0,
            "tolerance_pct": 5.0,
            "tempco_ppm_c": 200.0,
        },
        {
            "ref": "C1",
            "kind": "C",
            "nominal": 22e-6,
            "tolerance_pct": 5.0,
            "tempco_ppm_c": -150.0,
        },
        {
            "ref": "L1",
            "kind": "L",
            "nominal": 4.7e-6,
            "tolerance_pct": 5.0,
            "tempco_ppm_c": 120.0,
        },
        # Non-passive IC should be cleanly skipped by passive tolerance extraction
        {"ref": "U1", "kind": "IC", "mpn": "STM32H743"},
    ],
    "power_rails": [
        {
            "name": "VDD_1V8",
            "vdd_nominal_v": 1.80,
            "load_current_a": 1.4,
            "series_resistance_ohm": 0.032,
            "bulk_capacitance_f": 47e-6,
            "package_inductance_nh": 1.4,
            "max_droop_mv": 95.0,
            "load_step_rise_ns": 20.0,
        },
        {
            "name": "VDD_3V3",
            "vdd_nominal_v": 3.30,
            "load_current_a": 0.85,
            "series_resistance_ohm": 0.045,
            "bulk_capacitance_f": 22e-6,
            "package_inductance_nh": 1.8,
            "max_droop_mv": 120.0,
            "load_step_rise_ns": 30.0,
        },
    ],
}

REFERENCE_THERMAL = {
    "design_id": "morphe-ctrl-carrier-v1",
    "ambient_temp_c": 45.0,
    "nodes": [
        {
            "id": "u_soc",
            "c_th_j_per_k": 1.8,
            "power_w": 2.4,
            "max_temp_c": 105.0,
            "power_tolerance_pct": 6.0,
            "power_profile": {"peak_w": 2.9},
        },
        {
            "id": "u_vrm",
            "c_th_j_per_k": 1.1,
            "power_w": 1.2,
            "max_temp_c": 110.0,
            "power_tolerance_pct": 5.0,
        },
        {
            "id": "pcb_plane",
            "c_th_j_per_k": 14.0,
            "power_w": 0.3,
            "max_temp_c": 90.0,
            "power_tolerance_pct": 5.0,
        },
    ],
    "edges": [
        {"id": "soc_to_pcb", "from": "u_soc", "to": "pcb_plane", "r_th_k_per_w": 6.5},
        {"id": "vrm_to_pcb", "from": "u_vrm", "to": "pcb_plane", "r_th_k_per_w": 8.0},
        {"id": "pcb_to_amb", "from": "pcb_plane", "to": "ambient", "r_th_k_per_w": 9.5},
        {"id": "soc_to_amb", "from": "u_soc", "to": "ambient", "r_th_k_per_w": 28.0},
    ],
}

REFERENCE_CONTROL_SPEC = {
    "damping": 0.18,
    "sensor_noise": 0.004,
    "pwm_latency_ms": 2.0,
    "pid": {"kp": 6.5, "ki": 1.2, "kd": 0.55},
    "max_overshoot_pct": 25.0,
    "min_phase_margin_deg": 35.0,
    "disturbance_torque_nm": 0.04,
}


def _make_sample_colliders_glb(
    *,
    mass_kg: float | None = 1.25,
    inertia_diag: list[float | None] | None = None,
    extras_override: dict | None = None,
) -> bytes:
    """Build a valid minimal glTF 2.0 binary (``.glb``) matching ``morphe.mechanical.colliders``."""
    extras: dict = {
        "schema": "morphe.colliders-v1",
        "title": "morphe-ctrl-carrier-v1",
        "unit": "m",
        "envelope_m": {"min": [-0.05, -0.02, -0.04], "max": [0.05, 0.02, 0.04]},
        "mass_kg": mass_kg,
        "inertia_diag": [0.0021, 0.0034, 0.0048] if inertia_diag is None else inertia_diag,
        "kinesis_stage": 0,
        "live_actuator_hooks": [],
    }
    if extras_override:
        extras.update(extras_override)
    doc = {
        "asset": {"version": "2.0", "generator": "morphe", "extras": extras},
        "scene": 0,
        "scenes": [{"name": "carrier", "nodes": [0]}],
        "nodes": [{"name": "chassis", "extras": {"kind": "collider"}}],
    }
    json_bytes = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * (-len(json_bytes) % 4)
    total_len = 12 + 8 + len(json_bytes)
    return b"".join(
        [
            struct.pack("<4sII", b"glTF", 2, total_len),
            struct.pack("<I4s", len(json_bytes), b"JSON"),
            json_bytes,
        ]
    )


# ---------------------------------------------------------------------------
# (a) Lowerers to canonical chora.model-v1 with source_kind="morphe_lumped"
# ---------------------------------------------------------------------------


def test_lower_bom_thermal_and_colliders_to_chora_model_v1(tmp_path: Path):
    # 1. BOM passive-tolerance + power-rail droop lowerer
    bom_model = lower_bom_tolerance_to_chora_model(REFERENCE_BOM)
    assert bom_model["schema"] == CHORA_MODEL_SCHEMA
    assert bom_model["mode"] == "ode_hybrid"
    assert bom_model["provenance_policy"] == {
        "allow_caller_assumed": False,
        "halt_on_unbound": True,
    }
    assert bom_model["metadata"]["bom_sha256"].startswith("sha256:")
    assert len(bom_model["metadata"]["bom_sha256"]) == len("sha256:") + 64
    assert bom_model["metadata"]["unbound_parameters"] == []

    for key in (
        "R1.nominal",
        "R1.tolerance_pct",
        "R1.tempco_ppm_c",
        "C1.nominal",
        "L1.nominal",
        "rail.VDD_1V8.vdd_nominal_v",
        "rail.VDD_1V8.max_droop_mv",
    ):
        slot = bom_model["parameters"][key]
        assert slot["status"] == "bound"
        assert slot["source_kind"] == SOURCE_KIND_MORPHE_LUMPED
        assert slot["source_digest"] == bom_model["metadata"]["bom_sha256"]

    # Non-passive IC U1 must not pollute passive parameters
    assert "U1.nominal" not in bom_model["parameters"]
    assert validate_chora_model_v1(bom_model)["valid"] is True

    # 2. Multi-node lumped thermal R_th/C_th lowerer
    thermal_model = lower_lumped_thermal_to_chora_model(REFERENCE_THERMAL)
    assert thermal_model["schema"] == CHORA_MODEL_SCHEMA
    assert thermal_model["mode"] == "ode_hybrid"
    assert thermal_model["provenance_policy"]["halt_on_unbound"] is True
    assert thermal_model["metadata"]["thermal_sha256"].startswith("sha256:")
    assert len(thermal_model["transitions"]) == 3
    for key in (
        "ambient_temp_c",
        "node.u_soc.c_th_j_per_k",
        "node.u_soc.power_w",
        "edge.soc_to_pcb.r_th_k_per_w",
        "edge.pcb_to_amb.r_th_k_per_w",
    ):
        slot = thermal_model["parameters"][key]
        assert slot["status"] == "bound"
        assert slot["source_kind"] == SOURCE_KIND_MORPHE_LUMPED
    assert validate_chora_model_v1(thermal_model)["valid"] is True

    # 3. Binary colliders.glb rigid-body RK45 control-loop lowerer (Stage 0 Kinesis)
    glb_path = tmp_path / "colliders.glb"
    glb_path.write_bytes(_make_sample_colliders_glb())
    ctrl_model = lower_colliders_control_loop_to_chora_model(glb_path, REFERENCE_CONTROL_SPEC)
    assert ctrl_model["schema"] == CHORA_MODEL_SCHEMA
    assert ctrl_model["mode"] == "hybrid_des_ode"
    assert ctrl_model["determinism"]["integrator"] == "rk45"
    assert ctrl_model["metadata"]["kinesis_stage"] == KINESIS_STAGE_PARKED
    assert ctrl_model["metadata"]["live_actuator_hooks"] == []
    assert ctrl_model["metadata"]["colliders_sha256"].startswith("sha256:")
    for key in (
        "mass_kg",
        "inertia_diag.xx",
        "inertia_diag.yy",
        "inertia_diag.zz",
        "damping",
        "sensor_noise",
        "pwm_latency_ms",
        "pid.kp",
        "pid.ki",
        "pid.kd",
    ):
        slot = ctrl_model["parameters"][key]
        assert slot["status"] == "bound"
        assert slot["source_kind"] == SOURCE_KIND_MORPHE_LUMPED
    assert validate_chora_model_v1(ctrl_model)["valid"] is True

    # Stage 0 Kinesis guard rejects non-zero kinesis_stage or live actuator hooks
    with pytest.raises(ValueError, match="Stage 0"):
        lower_colliders_control_loop_to_chora_model(
            glb_path, {**REFERENCE_CONTROL_SPEC, "kinesis_stage": 1}
        )
    with pytest.raises(ValueError, match="Stage 0"):
        lower_colliders_control_loop_to_chora_model(
            glb_path,
            {**REFERENCE_CONTROL_SPEC, "live_actuator_hooks": ["can0://motor_1"]},
        )

    # Descriptor JSON also lowers cleanly and derives cuboid inertia from envelope_m + density
    cuboid_desc = {
        "design_id": "cuboid-body",
        "envelope_m": {"min": [0.0, 0.0, 0.0], "max": [0.1, 0.05, 0.04]},
        "density_kg_m3": 2700.0,
        **REFERENCE_CONTROL_SPEC,
    }
    cuboid_model = lower_colliders_control_loop_to_chora_model(cuboid_desc)
    assert validate_chora_model_v1(cuboid_model)["valid"] is True
    assert cuboid_model["parameters"]["mass_kg"]["value"] == pytest.approx(0.54, rel=1e-4)
    assert cuboid_model["parameters"]["inertia_diag.zz"]["value"] > 0.0


# ---------------------------------------------------------------------------
# (b) Missing / null constant -> unbound -> needs_parameters zero-guess halt
# ---------------------------------------------------------------------------


def test_missing_constants_emit_unbound_and_halt_needs_parameters():
    # Case 1: BOM missing tempco_ppm_c on R2
    broken_bom = copy.deepcopy(REFERENCE_BOM)
    broken_bom["components"][1]["tempco_ppm_c"] = None
    bom_model = lower_bom_tolerance_to_chora_model(broken_bom)
    assert bom_model["parameters"]["R2.tempco_ppm_c"]["status"] == "unbound"
    assert bom_model["parameters"]["R2.tempco_ppm_c"]["source_kind"] == SOURCE_KIND_UNBOUND
    assert bom_model["provenance_policy"]["halt_on_unbound"] is True

    halted = screen_physics_corners_for_fem_drc(bom_model, corners=10_000)
    assert halted["status"] == "needs_parameters"
    assert halted["error_code"] == "NEEDS_PARAMETERS"
    assert halted["corners_screened"] == 0
    assert "R2.tempco_ppm_c" in halted["missing_parameters"]
    assert halted["top_3_corners"] == []
    assert halted["handoff"] is None
    assert halted["receipt"]["schema"] == CHORA_RECEIPT_SCHEMA
    assert halted["receipt"]["status"] == "needs_parameters"
    assert halted["receipt"]["trajectories_executed"] == 0
    assert verify_chora_receipt_signature(halted["receipt"]) is True

    # Case 2: Thermal network missing r_th_k_per_w on pcb_to_amb edge
    broken_thermal = copy.deepcopy(REFERENCE_THERMAL)
    broken_thermal["edges"][2]["r_th_k_per_w"] = None
    thermal_model = lower_lumped_thermal_to_chora_model(broken_thermal)
    assert thermal_model["parameters"]["edge.pcb_to_amb.r_th_k_per_w"]["status"] == "unbound"
    halted_t = screen_physics_corners_for_fem_drc(thermal_model, corners=10_000)
    assert halted_t["status"] == "needs_parameters"
    assert "edge.pcb_to_amb.r_th_k_per_w" in halted_t["missing_parameters"]
    assert halted_t["receipt"]["trajectories_executed"] == 0

    # Case 3: Colliders missing mass_kg and pwm_latency_ms
    broken_glb = _make_sample_colliders_glb(mass_kg=None)
    broken_ctrl = copy.deepcopy(REFERENCE_CONTROL_SPEC)
    broken_ctrl["pwm_latency_ms"] = None
    ctrl_model = lower_colliders_control_loop_to_chora_model(broken_glb, broken_ctrl)
    assert ctrl_model["parameters"]["mass_kg"]["status"] == "unbound"
    assert ctrl_model["parameters"]["pwm_latency_ms"]["status"] == "unbound"
    halted_c = screen_physics_corners_for_fem_drc(ctrl_model, corners=10_000)
    assert halted_c["status"] == "needs_parameters"
    assert set(halted_c["missing_parameters"]) == {"mass_kg", "pwm_latency_ms"}
    assert halted_c["receipt"]["trajectories_executed"] == 0

    # Case 4: caller_assumed parameter rejected when allow_caller_assumed == False
    assumed_model = lower_lumped_thermal_to_chora_model(REFERENCE_THERMAL)
    assumed_model["parameters"]["ambient_temp_c"]["source_kind"] = "caller_assumed"
    rejected = screen_physics_corners_for_fem_drc(assumed_model, corners=100)
    assert rejected["status"] == "provenance_rejected"
    assert rejected["receipt"]["trajectories_executed"] == 0
    assert "ambient_temp_c" in rejected["rejected_parameters"]


# ---------------------------------------------------------------------------
# (c) 10,000-corner screening < 300 ms + top-3 CalculiX/KiCad handoff & receipt
# ---------------------------------------------------------------------------


def test_10000_corner_screening_under_300ms_and_top3_handoff(tmp_path: Path):
    bom_model = lower_bom_tolerance_to_chora_model(REFERENCE_BOM)
    thermal_model = lower_lumped_thermal_to_chora_model(REFERENCE_THERMAL)
    glb_path = tmp_path / "colliders.glb"
    glb_path.write_bytes(_make_sample_colliders_glb())
    ctrl_model = lower_colliders_control_loop_to_chora_model(glb_path, REFERENCE_CONTROL_SPEC)

    t0 = time.perf_counter()
    res = screen_physics_corners_for_fem_drc(
        [bom_model, thermal_model, ctrl_model],
        corners=10_000,
        master_seed=20261225,
        calculix_part="carrier_enclosure",
        kicad_board="carrier_v1.kicad_pcb",
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0

    # Strict ADR-0017 MORPHE-140 latency gate: < 300 ms for 10,000 corners!
    assert wall_ms < 300.0, f"10,000-corner screening took {wall_ms:.2f} ms (>= 300 ms)"
    assert res["elapsed_ms"] < 300.0
    assert res["corners_screened"] == 10_000
    assert res["status"] in {"verified_envelope", "invariant_violated"}

    # Exact top-3 worst-case corner tuples ordered strictly by descending severity_score
    top3 = res["top_3_corners"]
    assert len(top3) == 3
    assert [c["rank"] for c in top3] == [1, 2, 3]
    assert top3[0]["severity_score"] >= top3[1]["severity_score"] >= top3[2]["severity_score"]
    for c in top3:
        assert c["worst_droop_mv"] > 0.0
        assert c["thermal_peak_c"] > 45.0
        assert c["control_overshoot_pct"] >= 0.0
        assert "R1_eff" in c["parameter_tuple"]
        assert "thermal.u_soc.temp_c" in c["parameter_tuple"]
        assert "control.rk45_overshoot_pct" in c["parameter_tuple"]

    # CalculiX FEM + KiCad DRC verification handoff descriptor
    handoff = res["handoff"]
    assert handoff["schema"] == HANDOFF_BUNDLE_SCHEMA
    assert handoff["corners_screened"] == 10_000
    assert handoff["top_k"] == 3
    assert handoff["kinesis_stage"] == 0
    assert handoff["live_actuator_hooks"] == []
    assert len(handoff["calculix_fem_cases"]) == 3
    assert len(handoff["kicad_drc_corners"]) == 3
    for idx in range(3):
        fem_case = handoff["calculix_fem_cases"][idx]
        drc_corner = handoff["kicad_drc_corners"][idx]
        assert fem_case["part"] == "carrier_enclosure"
        assert fem_case["corner_id"] == top3[idx]["corner_id"]
        assert fem_case["temperature_c"] == top3[idx]["thermal_peak_c"]
        assert drc_corner["board"] == "carrier_v1.kicad_pcb"
        assert drc_corner["corner_id"] == top3[idx]["corner_id"]
        assert drc_corner["worst_droop_mv"] == top3[idx]["worst_droop_mv"]

    # Signed chora.receipt-v1 provenance binding + tamper detection
    receipt = res["receipt"]
    assert receipt["schema"] == CHORA_RECEIPT_SCHEMA
    assert receipt["trajectories_executed"] == 10_000
    assert receipt["master_seed"] == 20261225
    assert receipt["chora_binary_sha256"].startswith("sha256:")
    assert receipt["model_sha256"].startswith("sha256:")
    assert receipt["input_provenance_merkle_root"].startswith("sha256:")
    assert receipt["output_sha256"].startswith("sha256:")
    assert receipt["witness"]["schema"] == CHORA_WITNESS_SCHEMA
    assert receipt["witness"]["trajectory_id"] == top3[0]["corner_id"]
    assert verify_chora_receipt_signature(receipt) is True

    tampered = copy.deepcopy(receipt)
    tampered["master_seed"] = 999
    assert verify_chora_receipt_signature(tampered) is False

    # Tight thermal ceiling triggers invariant_violated cleanly with positive violation_count
    tight_thermal = copy.deepcopy(REFERENCE_THERMAL)
    tight_thermal["nodes"][0]["max_temp_c"] = 60.0
    tight_model = lower_lumped_thermal_to_chora_model(tight_thermal)
    violated_res = screen_physics_corners_for_fem_drc(tight_model, corners=10_000)
    assert violated_res["status"] == "invariant_violated"
    assert violated_res["violation_count"] > 0
    assert violated_res["top_3_corners"][0]["invariant_violated"] is True
    assert violated_res["receipt"]["status"] == "invariant_violated"
    assert verify_chora_receipt_signature(violated_res["receipt"]) is True


# ---------------------------------------------------------------------------
# (d) Bit-identical deterministic corner ranking across repeated seeded runs
# ---------------------------------------------------------------------------


def test_deterministic_bit_identical_corner_ranking_and_receipt():
    bom_model = lower_bom_tolerance_to_chora_model(REFERENCE_BOM)
    thermal_model = lower_lumped_thermal_to_chora_model(REFERENCE_THERMAL)
    ctrl_model = lower_colliders_control_loop_to_chora_model(
        _make_sample_colliders_glb(), REFERENCE_CONTROL_SPEC
    )

    run_a = screen_physics_corners_for_fem_drc(
        [bom_model, thermal_model, ctrl_model],
        corners=10_000,
        master_seed=20261225,
    )
    run_b = screen_physics_corners_for_fem_drc(
        [bom_model, thermal_model, ctrl_model],
        corners=10_000,
        master_seed=20261225,
    )

    assert run_a["top_3_corners"] == run_b["top_3_corners"]
    assert run_a["handoff"] == run_b["handoff"]
    assert run_a["receipt"] == run_b["receipt"]
    assert canonical_json_bytes(run_a["receipt"]) == canonical_json_bytes(run_b["receipt"])
    assert run_a["receipt"]["output_sha256"] == run_b["receipt"]["output_sha256"]

    # Different seed yields distinct corner selection deterministically
    run_c = screen_physics_corners_for_fem_drc(
        [bom_model, thermal_model, ctrl_model],
        corners=10_000,
        master_seed=20261226,
    )
    assert run_c["receipt"]["output_sha256"] != run_a["receipt"]["output_sha256"]
    assert [c["corner_id"] for c in run_c["top_3_corners"]] != [
        c["corner_id"] for c in run_a["top_3_corners"]
    ]


# ---------------------------------------------------------------------------
# (e) MCP EDA_LENS_TOOLS integration without altering legacy TOOLS
# ---------------------------------------------------------------------------


def test_screen_physics_corners_mcp_tool_in_eda_lens_tools(tmp_path: Path):
    pytest.importorskip("tomli_w", reason="Optional server extra unavailable")
    from morphe.gates import init_project
    from morphe.server.store import Store
    from morphe.server.tools import EDA_LENS_TOOLS, TOOLS

    # Legacy 6 MCP tools remain completely untouched
    assert set(TOOLS) == {
        "build_parametric_cad",
        "run_eda_checks",
        "check_assembly_interference",
        "render_orthographic_views",
        "audit_bom",
        "verify_and_pack_fabrication",
    }
    assert "screen_physics_corners" in EDA_LENS_TOOLS

    projects = tmp_path / "projects"
    init_project(projects / "carrier", "carrier")
    proj_dir = projects / "carrier"
    (proj_dir / "colliders.glb").write_bytes(_make_sample_colliders_glb())
    (proj_dir / "physics_spec.json").write_text(
        json.dumps(
            {
                "design_id": "carrier",
                "bom": REFERENCE_BOM,
                "thermal": REFERENCE_THERMAL,
                "colliders_path": "colliders.glb",
                "control_loop": REFERENCE_CONTROL_SPEC,
            }
        ),
        encoding="utf-8",
    )

    store = Store(projects, tmp_path / "state")
    ans = EDA_LENS_TOOLS["screen_physics_corners"].run(
        store, "carrier", "physics_spec.json", corners=10_000, master_seed=20261225
    )
    assert len(canonical_json_bytes(ans)) <= MAX_LENS_BYTES
    assert ans["status"] == "PASS"
    assert ans["corners_screened"] == 10_000
    assert ans["elapsed_ms"] < 300.0
    assert ans["receipt_schema"] == CHORA_RECEIPT_SCHEMA
    assert ans["handoff_schema"] == HANDOFF_BUNDLE_SCHEMA
    assert len(ans["top_3_corners"]) == 3

    # Missing parameter inside spec halts cleanly with NEEDS_PARAMETERS
    bad_thermal = copy.deepcopy(REFERENCE_THERMAL)
    bad_thermal["ambient_temp_c"] = None
    (proj_dir / "missing_spec.json").write_text(
        json.dumps({"design_id": "carrier", "thermal": bad_thermal}),
        encoding="utf-8",
    )
    halted_ans = EDA_LENS_TOOLS["screen_physics_corners"].run(
        store, "carrier", "missing_spec.json", corners=10_000
    )
    assert len(canonical_json_bytes(halted_ans)) <= MAX_LENS_BYTES
    assert halted_ans["status"] == "NEEDS_PARAMETERS"
    assert halted_ans["chora_status"] == "needs_parameters"
    assert halted_ans["corners_screened"] == 0
    assert "ambient_temp_c" in halted_ans["missing_parameters"]
