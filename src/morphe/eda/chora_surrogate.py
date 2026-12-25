"""ADR-0017 (MORPHE-140): 0D/1D Physics Surrogate Lowerers & Fast 10,000-Corner Screening.

Lowers Morphe hardware artifacts into canonical ``chora.model-v1`` envelopes with
``source_kind: "morphe_lumped"`` provenance and zero-guess ``unbound`` pre-flight halting:

1. ``lower_bom_tolerance_to_chora_model``: BOM passive tolerances (R/L/C nominal, +/-1%/+/-5%,
   ``tempco_ppm_c``) & power-rail droop networks -> ``chora.model-v1`` (``mode: "ode_hybrid"``).
2. ``lower_lumped_thermal_to_chora_model``: Multi-node lumped thermal ``R_th``/``C_th`` networks
   and power dissipation profiles -> ``chora.model-v1`` (``mode: "ode_hybrid"``).
3. ``lower_colliders_control_loop_to_chora_model``: ``colliders.glb`` / descriptor JSON rigid-body
   inertial tensors + RK45 PID control-loop parameters -> ``chora.model-v1``
   (``mode: "hybrid_des_ode"``), keeping ``Kinesis`` strictly parked at Stage 0
   (``kinesis_stage: 0``, zero live actuator hooks).
4. ``screen_physics_corners_for_fem_drc``: Deterministic counter-based SplitMix64 10,000-corner
   screening (< 300 ms in pure Python) with Dormand-Prince RK45 top-candidate refinement,
   emitting the exact top-3 worst-case corner tuples formatted for downstream CalculiX FEM and
   KiCad DRC verification, bound by a signed ``chora.receipt-v1``.
"""

from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import math
import struct
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from morphe.eda.lenses import canonical_json_bytes

CHORA_MODEL_SCHEMA = "chora.model-v1"
CHORA_MODEL_JSON_SCHEMA_URI = "https://krasforge.local/schemas/chora.model-v1.json"
CHORA_RECEIPT_SCHEMA = "chora.receipt-v1"
CHORA_WITNESS_SCHEMA = "chora.witness-v1"
HANDOFF_BUNDLE_SCHEMA = "morphe.chora_fem_drc_handoff-v1"

SOURCE_KIND_MORPHE_LUMPED = "morphe_lumped"
SOURCE_KIND_UNBOUND = "unbound"
KINESIS_STAGE_PARKED = 0

DEFAULT_MASTER_SEED = 20261225
DEFAULT_CORNER_COUNT = 10_000

_MASK64 = 0xFFFFFFFFFFFFFFFF
_INV_32767_5 = 1.0 / 32767.5
_DEFAULT_SIGNING_DOMAIN = b"krasforge.morphe.chora.receipt-v1"

# Deterministic kernel digest tied to this surrogate implementation.
CHORA_KERNEL_BINARY_SHA256 = (
    f"sha256:{hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}"
)

_PASSIVE_KIND_UNITS = {
    "R": "ohm",
    "L": "H",
    "C": "F",
}


def _sha256_bytes(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    return _sha256_bytes(raw)


def _merkle_root(digests: Sequence[str]) -> str:
    """Deterministic binary SHA-256 Merkle root over sorted unique leaf digests."""
    leaves = sorted(set(digests))
    if not leaves:
        return _sha256_bytes(b"")
    level = [hashlib.sha256(leaf.encode("utf-8")).digest() for leaf in leaves]
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        nxt: list[bytes] = []
        for idx in range(0, len(level), 2):
            nxt.append(hashlib.sha256(level[idx] + level[idx + 1]).digest())
        level = nxt
    return f"sha256:{level[0].hex()}"


def _is_valid_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _param_entry(
    value: Any,
    *,
    param_type: str = "f64",
    source_digest: str,
    source_ref: str,
    unit: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical provenance-tagged ``chora.model-v1`` parameter slot."""
    if not _is_valid_number(value):
        entry: dict[str, Any] = {
            "type": param_type,
            "status": "unbound",
            "source_kind": SOURCE_KIND_UNBOUND,
            "source_ref": source_ref,
        }
        if unit:
            entry["unit"] = unit
        return entry

    cast_val: int | float = int(value) if param_type in {"u64", "i64"} else float(value)
    entry = {
        "type": param_type,
        "value": cast_val,
        "status": "bound",
        "source_kind": SOURCE_KIND_MORPHE_LUMPED,
        "source_digest": source_digest,
        "source_ref": source_ref,
    }
    if unit:
        entry["unit"] = unit
    if extra:
        entry.update(extra)
    return entry


def _infer_passive_kind(component: Mapping[str, Any]) -> str | None:
    raw_kind = component.get("kind") or component.get("type") or component.get("component_type")
    if isinstance(raw_kind, str):
        norm = raw_kind.strip().upper()
        if norm in {"R", "RESISTOR"}:
            return "R"
        if norm in {"C", "CAPACITOR"}:
            return "C"
        if norm in {"L", "INDUCTOR"}:
            return "L"
        return None
    ref = str(component.get("ref") or component.get("designator") or "").strip().upper()
    if ref.startswith("R"):
        return "R"
    if ref.startswith("C"):
        return "C"
    if ref.startswith("L"):
        return "L"
    return None


def _base_chora_model(
    *,
    model_id: str,
    mode: str,
    master_seed: int,
    trajectories: int,
    horizon_ns: int,
    parameters: dict[str, dict[str, Any]],
    state: dict[str, dict[str, Any]],
    stochastic: dict[str, dict[str, Any]],
    transitions: list[dict[str, Any]],
    invariants: list[dict[str, Any]],
    metadata: dict[str, Any],
    determinism_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    det: dict[str, Any] = {
        "master_seed": int(master_seed),
        "trajectories": int(trajectories),
        "horizon_ns": int(horizon_ns),
        "fp_contract": "off",
        "reduction": "fixed_tree_4",
    }
    if determinism_extra:
        det.update(determinism_extra)
    return {
        "$schema": CHORA_MODEL_JSON_SCHEMA_URI,
        "schema": CHORA_MODEL_SCHEMA,
        "model_id": model_id,
        "mode": mode,
        "determinism": det,
        "provenance_policy": {
            "allow_caller_assumed": False,
            "halt_on_unbound": True,
        },
        "parameters": parameters,
        "state": state,
        "stochastic": stochastic,
        "transitions": transitions,
        "invariants": invariants,
        "outputs": ["receipt", "min_violating_witness", "quantiles"],
        "metadata": metadata,
    }


def validate_chora_model_v1(model: Mapping[str, Any]) -> dict[str, Any]:
    """CHORA-INV-03 pre-flight gate halting before trajectory 0 on unbound/disallowed params."""
    if model.get("schema") != CHORA_MODEL_SCHEMA:
        raise ValueError(f"Expected schema '{CHORA_MODEL_SCHEMA}', got {model.get('schema')!r}")

    policy = model.get("provenance_policy") or {}
    allow_caller_assumed = bool(policy.get("allow_caller_assumed", False))
    halt_on_unbound = bool(policy.get("halt_on_unbound", True))
    params = model.get("parameters") or {}

    missing: list[str] = []
    rejected: list[str] = []

    for key in sorted(params.keys()):
        spec = params[key]
        if not isinstance(spec, Mapping):
            missing.append(key)
            continue
        status = spec.get("status")
        source_kind = spec.get("source_kind")
        if (
            status == "unbound"
            or source_kind == SOURCE_KIND_UNBOUND
            or "value" not in spec
            or not _is_valid_number(spec.get("value"))
        ):
            missing.append(key)
        elif source_kind == "caller_assumed" and not allow_caller_assumed:
            rejected.append(key)

    if missing and halt_on_unbound:
        return {
            "valid": False,
            "status": "needs_parameters",
            "missing_parameters": missing,
            "rejected_parameters": rejected,
        }
    if rejected:
        return {
            "valid": False,
            "status": "provenance_rejected",
            "missing_parameters": missing,
            "rejected_parameters": rejected,
        }
    return {
        "valid": True,
        "status": "ok",
        "missing_parameters": [],
        "rejected_parameters": [],
    }


# ---------------------------------------------------------------------------
# 1. BOM Passive-Tolerance & Power-Rail Droop Lowerer
# ---------------------------------------------------------------------------


def lower_bom_tolerance_to_chora_model(
    bom: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    power_rails: Sequence[Mapping[str, Any]] | None = None,
    design_id: str | None = None,
    ambient_temp_c: float | None = 25.0,
    operating_temp_c: float | None = 85.0,
    master_seed: int = DEFAULT_MASTER_SEED,
    trajectories: int = DEFAULT_CORNER_COUNT,
    horizon_ns: int = 10_000_000,
) -> dict[str, Any]:
    """Lower BOM passive tolerances (R/L/C) & power-rail droop networks into ``chora.model-v1``."""
    if isinstance(bom, Mapping):
        raw_components = list(bom.get("components") or bom.get("lines") or ())
        resolved_rails = list(
            power_rails if power_rails is not None else (bom.get("power_rails") or ())
        )
        resolved_design = design_id or str(bom.get("design_id") or "morphe_bom")
        if "ambient_temp_c" in bom:
            ambient_temp_c = bom["ambient_temp_c"]
        if "operating_temp_c" in bom:
            operating_temp_c = bom["operating_temp_c"]
        canonical_bom = {
            "design_id": resolved_design,
            "ambient_temp_c": ambient_temp_c,
            "operating_temp_c": operating_temp_c,
            "components": raw_components,
            "power_rails": resolved_rails,
        }
    else:
        raw_components = list(bom)
        resolved_rails = list(power_rails or ())
        resolved_design = design_id or "morphe_bom"
        canonical_bom = {
            "design_id": resolved_design,
            "ambient_temp_c": ambient_temp_c,
            "operating_temp_c": operating_temp_c,
            "components": raw_components,
            "power_rails": resolved_rails,
        }

    bom_sha256 = _sha256_json(canonical_bom)
    parameters: dict[str, dict[str, Any]] = {
        "ambient_temp_c": _param_entry(
            ambient_temp_c,
            source_digest=bom_sha256,
            source_ref="bom://environment/ambient_temp_c",
            unit="C",
        ),
        "operating_temp_c": _param_entry(
            operating_temp_c,
            source_digest=bom_sha256,
            source_ref="bom://environment/operating_temp_c",
            unit="C",
        ),
    }
    stochastic: dict[str, dict[str, Any]] = {}
    transitions: list[dict[str, Any]] = []
    invariants: list[dict[str, Any]] = []
    state: dict[str, dict[str, Any]] = {
        "max_passive_drift_pct": {"type": "f64", "init": 0.0},
        "worst_droop_mv": {"type": "f64", "init": 0.0},
    }

    passive_meta: list[dict[str, Any]] = []
    for idx, comp in enumerate(raw_components):
        kind = _infer_passive_kind(comp)
        if kind is None:
            continue
        ref = str(comp.get("ref") or comp.get("designator") or f"{kind}{idx + 1}")
        unit = _PASSIVE_KIND_UNITS[kind]
        nominal = comp.get("nominal", comp.get("nominal_value", comp.get("value_si")))
        tol_pct = comp.get("tolerance_pct")
        tempco = comp.get("tempco_ppm_c")
        max_drift = comp.get("max_drift_pct")
        if max_drift is None and _is_valid_number(tol_pct):
            max_drift = float(tol_pct) * 1.5 + 1.0

        parameters[f"{ref}.nominal"] = _param_entry(
            nominal,
            source_digest=bom_sha256,
            source_ref=f"bom://components/{ref}/nominal",
            unit=unit,
            extra={"passive_kind": kind},
        )
        parameters[f"{ref}.tolerance_pct"] = _param_entry(
            tol_pct,
            source_digest=bom_sha256,
            source_ref=f"bom://components/{ref}/tolerance_pct",
            unit="%",
            extra={"passive_kind": kind},
        )
        parameters[f"{ref}.tempco_ppm_c"] = _param_entry(
            tempco,
            source_digest=bom_sha256,
            source_ref=f"bom://components/{ref}/tempco_ppm_c",
            unit="ppm/C",
            extra={"passive_kind": kind},
        )

        tol_frac = float(tol_pct) / 100.0 if _is_valid_number(tol_pct) else 0.0
        stochastic[f"tol_{ref}"] = {"dist": "uniform", "lo": -tol_frac, "hi": tol_frac}
        transitions.append(
            {
                "id": f"drift_{ref}",
                "kind": "passive_tolerance",
                "expr": (
                    f"{ref}_eff = {ref}.nominal * (1 + tol_{ref}) * "
                    f"(1 + {ref}.tempco_ppm_c * 1e-6 * (operating_temp_c - ambient_temp_c))"
                ),
            }
        )
        passive_meta.append(
            {
                "ref": ref,
                "kind": kind,
                "unit": unit,
                "rail": comp.get("rail"),
                "max_drift_pct": float(max_drift) if _is_valid_number(max_drift) else None,
            }
        )

    rail_meta: list[dict[str, Any]] = []
    for idx, rail in enumerate(resolved_rails):
        name = str(rail.get("name") or f"rail_{idx + 1}")
        vdd = rail.get("vdd_nominal_v")
        i_load = rail.get("load_current_a")
        r_series = rail.get("series_resistance_ohm", rail.get("esr_ohm"))
        c_bulk = rail.get("bulk_capacitance_f", rail.get("decoupling_capacitance_f"))
        l_pkg_nh = rail.get("package_inductance_nh", 1.5)
        max_droop = rail.get("max_droop_mv", rail.get("droop_limit_mv"))
        di_dt_ns = rail.get("load_step_rise_ns", 25.0)

        parameters[f"rail.{name}.vdd_nominal_v"] = _param_entry(
            vdd,
            source_digest=bom_sha256,
            source_ref=f"bom://power_rails/{name}/vdd_nominal_v",
            unit="V",
        )
        parameters[f"rail.{name}.load_current_a"] = _param_entry(
            i_load,
            source_digest=bom_sha256,
            source_ref=f"bom://power_rails/{name}/load_current_a",
            unit="A",
        )
        parameters[f"rail.{name}.series_resistance_ohm"] = _param_entry(
            r_series,
            source_digest=bom_sha256,
            source_ref=f"bom://power_rails/{name}/series_resistance_ohm",
            unit="ohm",
        )
        parameters[f"rail.{name}.bulk_capacitance_f"] = _param_entry(
            c_bulk,
            source_digest=bom_sha256,
            source_ref=f"bom://power_rails/{name}/bulk_capacitance_f",
            unit="F",
        )
        parameters[f"rail.{name}.package_inductance_nh"] = _param_entry(
            l_pkg_nh,
            source_digest=bom_sha256,
            source_ref=f"bom://power_rails/{name}/package_inductance_nh",
            unit="nH",
        )
        parameters[f"rail.{name}.max_droop_mv"] = _param_entry(
            max_droop,
            source_digest=bom_sha256,
            source_ref=f"bom://power_rails/{name}/max_droop_mv",
            unit="mV",
        )

        state[f"v_{name}"] = {
            "type": "f64",
            "init": float(vdd) if _is_valid_number(vdd) else 0.0,
        }
        transitions.append(
            {
                "id": f"droop_ode_{name}",
                "kind": "ode_rail_droop",
                "expr": (
                    f"dv_{name}/dt = (rail.{name}.vdd_nominal_v - v_{name} - "
                    f"rail.{name}.load_current_a * r_eff_{name}) / (r_eff_{name} * c_eff_{name})"
                ),
            }
        )
        invariants.append(
            {
                "id": f"inv_droop_{name}",
                "expr": f"droop_mv_{name} <= rail.{name}.max_droop_mv",
                "margin_expr": f"rail.{name}.max_droop_mv - droop_mv_{name}",
            }
        )
        rail_meta.append(
            {
                "name": name,
                "load_step_rise_ns": float(di_dt_ns) if _is_valid_number(di_dt_ns) else 25.0,
            }
        )

    unbound = sorted(k for k, v in parameters.items() if v.get("status") == "unbound")
    return _base_chora_model(
        model_id=f"{resolved_design}_bom_tolerance",
        mode="ode_hybrid",
        master_seed=master_seed,
        trajectories=trajectories,
        horizon_ns=horizon_ns,
        parameters=parameters,
        state=state,
        stochastic=stochastic,
        transitions=transitions,
        invariants=invariants,
        metadata={
            "domain": "bom_passive_tolerance",
            "design_id": resolved_design,
            "bom_sha256": bom_sha256,
            "passives": passive_meta,
            "power_rails": rail_meta,
            "unbound_parameters": unbound,
            "kinesis_stage": KINESIS_STAGE_PARKED,
        },
    )


# ---------------------------------------------------------------------------
# 2. Lumped Thermal R_th / C_th Multi-Node Network Lowerer
# ---------------------------------------------------------------------------


def lower_lumped_thermal_to_chora_model(
    thermal_network: Mapping[str, Any],
    *,
    design_id: str | None = None,
    master_seed: int = DEFAULT_MASTER_SEED,
    trajectories: int = DEFAULT_CORNER_COUNT,
    horizon_ns: int = 60_000_000_000,
) -> dict[str, Any]:
    """Lower multi-node lumped thermal ``R_th``/``C_th`` networks into ``chora.model-v1``."""
    resolved_design = design_id or str(thermal_network.get("design_id") or "morphe_thermal")
    ambient_temp_c = thermal_network.get("ambient_temp_c")
    raw_nodes = list(thermal_network.get("nodes") or ())
    raw_edges = list(
        thermal_network.get("edges")
        or thermal_network.get("resistances")
        or thermal_network.get("branches")
        or ()
    )

    thermal_sha256 = _sha256_json(thermal_network)
    parameters: dict[str, dict[str, Any]] = {
        "ambient_temp_c": _param_entry(
            ambient_temp_c,
            source_digest=thermal_sha256,
            source_ref="thermal://environment/ambient_temp_c",
            unit="C",
        )
    }
    state: dict[str, dict[str, Any]] = {}
    stochastic: dict[str, dict[str, Any]] = {
        "ambient_delta_c": {"dist": "uniform", "lo": -2.0, "hi": 5.0},
    }
    transitions: list[dict[str, Any]] = []
    invariants: list[dict[str, Any]] = []

    t_init = float(ambient_temp_c) if _is_valid_number(ambient_temp_c) else 0.0
    node_meta: list[dict[str, Any]] = []
    edge_meta: list[dict[str, Any]] = []

    for idx, node in enumerate(raw_nodes):
        nid = str(node.get("id") or node.get("name") or f"node_{idx}")
        c_th = node.get("c_th_j_per_k")
        power_w = node.get("power_w")
        max_temp = node.get("max_temp_c")
        power_tol_pct = node.get("power_tolerance_pct", 5.0)
        profile = node.get("power_profile") or {}
        peak_multiplier = 1.0
        if isinstance(profile, Mapping) and _is_valid_number(profile.get("peak_w")):
            if _is_valid_number(power_w) and float(power_w) > 0.0:
                peak_multiplier = max(1.0, float(profile["peak_w"]) / float(power_w))

        parameters[f"node.{nid}.c_th_j_per_k"] = _param_entry(
            c_th,
            source_digest=thermal_sha256,
            source_ref=f"thermal://nodes/{nid}/c_th_j_per_k",
            unit="J/K",
        )
        parameters[f"node.{nid}.power_w"] = _param_entry(
            power_w,
            source_digest=thermal_sha256,
            source_ref=f"thermal://nodes/{nid}/power_w",
            unit="W",
        )
        parameters[f"node.{nid}.max_temp_c"] = _param_entry(
            max_temp,
            source_digest=thermal_sha256,
            source_ref=f"thermal://nodes/{nid}/max_temp_c",
            unit="C",
        )
        parameters[f"node.{nid}.power_tolerance_pct"] = _param_entry(
            power_tol_pct,
            source_digest=thermal_sha256,
            source_ref=f"thermal://nodes/{nid}/power_tolerance_pct",
            unit="%",
        )

        # Support inline node-to-ambient resistance shorthand if present.
        if "r_th_to_ambient_k_per_w" in node or "theta_ja_c_per_w" in node:
            r_amb = node.get("r_th_to_ambient_k_per_w", node.get("theta_ja_c_per_w"))
            raw_edges.append(
                {
                    "id": f"{nid}_to_ambient",
                    "from": nid,
                    "to": "ambient",
                    "r_th_k_per_w": r_amb,
                    "tolerance_pct": node.get("r_th_tolerance_pct", 8.0),
                }
            )

        state[f"T_{nid}"] = {"type": "f64", "init": t_init}
        p_tol_frac = float(power_tol_pct) / 100.0 if _is_valid_number(power_tol_pct) else 0.0
        stochastic[f"power_scale_{nid}"] = {
            "dist": "uniform",
            "lo": 1.0 - p_tol_frac,
            "hi": (1.0 + p_tol_frac) * peak_multiplier,
        }
        invariants.append(
            {
                "id": f"inv_thermal_{nid}",
                "expr": f"T_{nid} <= node.{nid}.max_temp_c",
                "margin_expr": f"node.{nid}.max_temp_c - T_{nid}",
            }
        )
        node_meta.append(
            {
                "id": nid,
                "peak_multiplier": peak_multiplier,
            }
        )

    for idx, edge in enumerate(raw_edges):
        src = str(edge.get("from") or edge.get("src") or f"node_{idx}")
        dst = str(edge.get("to") or edge.get("dst") or "ambient")
        eid = str(edge.get("id") or f"{src}__{dst}")
        r_th = edge.get("r_th_k_per_w")
        r_tol = edge.get("tolerance_pct", 8.0)

        parameters[f"edge.{eid}.r_th_k_per_w"] = _param_entry(
            r_th,
            source_digest=thermal_sha256,
            source_ref=f"thermal://edges/{eid}/r_th_k_per_w",
            unit="K/W",
        )
        parameters[f"edge.{eid}.tolerance_pct"] = _param_entry(
            r_tol,
            source_digest=thermal_sha256,
            source_ref=f"thermal://edges/{eid}/tolerance_pct",
            unit="%",
        )
        r_tol_frac = float(r_tol) / 100.0 if _is_valid_number(r_tol) else 0.0
        stochastic[f"r_th_scale_{eid}"] = {
            "dist": "uniform",
            "lo": 1.0 - r_tol_frac,
            "hi": 1.0 + r_tol_frac,
        }
        edge_meta.append({"id": eid, "from": src, "to": dst})

    for nm in node_meta:
        nid = nm["id"]
        incident = [
            f"(T_{nid} - {'ambient_temp_c' if e['to'] == 'ambient' else 'T_' + e['to']}) / "
            f"edge.{e['id']}.r_th_k_per_w"
            if e["from"] == nid
            else f"(T_{nid} - {'ambient_temp_c' if e['from'] == 'ambient' else 'T_' + e['from']})"
            f" / edge.{e['id']}.r_th_k_per_w"
            for e in edge_meta
            if e["from"] == nid or e["to"] == nid
        ]
        flux_sum = " + ".join(incident) if incident else "0.0"
        transitions.append(
            {
                "id": f"thermal_ode_{nid}",
                "kind": "ode_thermal_rc",
                "expr": (
                    f"dT_{nid}/dt = (node.{nid}.power_w * power_scale_{nid} - ({flux_sum})) / "
                    f"node.{nid}.c_th_j_per_k"
                ),
            }
        )

    unbound = sorted(k for k, v in parameters.items() if v.get("status") == "unbound")
    return _base_chora_model(
        model_id=f"{resolved_design}_lumped_thermal",
        mode="ode_hybrid",
        master_seed=master_seed,
        trajectories=trajectories,
        horizon_ns=horizon_ns,
        parameters=parameters,
        state=state,
        stochastic=stochastic,
        transitions=transitions,
        invariants=invariants,
        metadata={
            "domain": "lumped_thermal_rc",
            "design_id": resolved_design,
            "thermal_sha256": thermal_sha256,
            "nodes": node_meta,
            "edges": edge_meta,
            "unbound_parameters": unbound,
            "kinesis_stage": KINESIS_STAGE_PARKED,
        },
    )


# ---------------------------------------------------------------------------
# 3. colliders.glb Rigid-Body RK45 Control-Loop Lowerer (Stage 0 Kinesis)
# ---------------------------------------------------------------------------


def _parse_glb_document(raw_bytes: bytes) -> dict[str, Any]:
    """Decode the JSON chunk of a glTF 2.0 binary (``.glb``) collider artifact."""
    if len(raw_bytes) < 20:
        raise ValueError("Invalid GLB payload: shorter than 20-byte glTF 2.0 header")
    magic, version, total_length = struct.unpack_from("<4sII", raw_bytes, 0)
    if magic != b"glTF" or version != 2:
        raise ValueError(f"Unsupported GLB header: magic={magic!r}, version={version}")
    if total_length > len(raw_bytes):
        raise ValueError("Truncated GLB payload")
    chunk_len, chunk_type = struct.unpack_from("<II", raw_bytes, 12)
    # 0x4E4F534A == b"JSON"
    if chunk_type != 0x4E4F534A or 20 + chunk_len > len(raw_bytes):
        raise ValueError("GLB missing valid leading JSON chunk")
    return json.loads(raw_bytes[20 : 20 + chunk_len].decode("utf-8"))


def _extract_collider_descriptor(
    colliders_source: Path | bytes | Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    """Extract canonical rigid-body/control descriptor and SHA-256 digest from GLB or JSON."""
    if isinstance(colliders_source, Path):
        raw = colliders_source.read_bytes()
        digest = _sha256_bytes(raw)
        if colliders_source.suffix.lower() == ".glb" or raw[:4] == b"glTF":
            doc = _parse_glb_document(raw)
            return doc, digest
        return json.loads(raw.decode("utf-8")), digest

    if isinstance(colliders_source, (bytes, bytearray)):
        raw = bytes(colliders_source)
        digest = _sha256_bytes(raw)
        if raw[:4] == b"glTF":
            return _parse_glb_document(raw), digest
        return json.loads(raw.decode("utf-8")), digest

    if isinstance(colliders_source, Mapping):
        doc = dict(colliders_source)
        return doc, _sha256_json(doc)

    raise TypeError(f"Unsupported colliders_source type: {type(colliders_source).__name__}")


def _extract_inertial_fields(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Pull inertial & control fields from glTF asset/node extras or flat descriptor JSON."""
    merged: dict[str, Any] = {}

    asset = doc.get("asset")
    asset_extras = asset.get("extras") if isinstance(asset, Mapping) else None
    if isinstance(asset_extras, Mapping):
        merged.update(asset_extras)

    # Check collider nodes for per-body inertial metadata if not already in asset.extras.
    nodes = doc.get("nodes")
    if isinstance(nodes, Sequence) and not isinstance(nodes, (str, bytes)):
        for node in nodes:
            if isinstance(node, Mapping) and isinstance(node.get("extras"), Mapping):
                extras = node["extras"]
                is_collider = (
                    extras.get("kind") == "collider"
                    or "mass_kg" in extras
                    or "inertia_diag" in extras
                )
                if is_collider:
                    for key in (
                        "mass_kg",
                        "inertia_diag",
                        "damping",
                        "density_kg_m3",
                        "sensor_noise",
                        "sensor_noise_rad",
                        "pwm_latency_ms",
                        "pid",
                        "kp",
                        "ki",
                        "kd",
                        "kinesis_stage",
                        "live_actuator_hooks",
                    ):
                        if key in extras and key not in merged:
                            merged[key] = extras[key]

    # Top-level descriptor keys override glTF extras.
    for key, val in doc.items():
        if key not in {"asset", "nodes", "meshes", "accessors", "bufferViews", "buffers", "scenes"}:
            merged[key] = val

    # Derive cuboid principal inertia diagonal from glTF envelope_m + density_kg_m3 when provided.
    envelope = merged.get("envelope_m")
    density = merged.get("density_kg_m3")
    if (
        isinstance(envelope, Mapping)
        and "min" in envelope
        and "max" in envelope
        and _is_valid_number(density)
        and float(density) > 0.0
    ):
        lo = envelope["min"]
        hi = envelope["max"]
        if len(lo) == 3 and len(hi) == 3:
            dx = abs(float(hi[0]) - float(lo[0]))
            dy = abs(float(hi[1]) - float(lo[1]))
            dz = abs(float(hi[2]) - float(lo[2]))
            vol = dx * dy * dz
            if vol > 0.0:
                if "mass_kg" not in merged:
                    merged["mass_kg"] = round(float(density) * vol, 8)
                if "inertia_diag" not in merged and _is_valid_number(merged.get("mass_kg")):
                    m = float(merged["mass_kg"])
                    merged["inertia_diag"] = [
                        round(m * (dy * dy + dz * dz) / 12.0, 10),
                        round(m * (dx * dx + dz * dz) / 12.0, 10),
                        round(m * (dx * dx + dy * dy) / 12.0, 10),
                    ]

    return merged


def lower_colliders_control_loop_to_chora_model(
    colliders_source: Path | bytes | Mapping[str, Any],
    control_spec: Mapping[str, Any] | None = None,
    *,
    design_id: str | None = None,
    master_seed: int = DEFAULT_MASTER_SEED,
    trajectories: int = DEFAULT_CORNER_COUNT,
    horizon_ns: int = 2_000_000_000,
) -> dict[str, Any]:
    """Lower ``colliders.glb`` / JSON inertial tensor & RK45 PID loop into ``chora.model-v1``.

    Enforces Stage 0 ``Kinesis`` parking (``kinesis_stage == 0``, zero live actuator hooks).
    """
    doc, colliders_sha256 = _extract_collider_descriptor(colliders_source)
    fields = _extract_inertial_fields(doc)
    if control_spec:
        fields.update(control_spec)

    # Enforce Kinesis Stage 0 parking (zero live actuator hooks).
    kinesis_stage = fields.get("kinesis_stage", KINESIS_STAGE_PARKED)
    live_hooks = fields.get("live_actuator_hooks") or []
    if kinesis_stage != KINESIS_STAGE_PARKED or len(live_hooks) > 0:
        raise ValueError(
            "Kinesis must remain parked at Stage 0 (kinesis_stage=0, live_actuator_hooks=[])"
        )

    combined_digest = (
        _sha256_json({"colliders_sha256": colliders_sha256, "control_spec": dict(control_spec)})
        if control_spec
        else colliders_sha256
    )

    resolved_design = design_id or str(
        fields.get("design_id") or fields.get("title") or "morphe_rigid_body"
    )

    mass_kg = fields.get("mass_kg")
    inertia_diag = fields.get("inertia_diag")
    if isinstance(inertia_diag, Sequence) and not isinstance(inertia_diag, (str, bytes)):
        ixx = inertia_diag[0] if len(inertia_diag) > 0 else None
        iyy = inertia_diag[1] if len(inertia_diag) > 1 else None
        izz = inertia_diag[2] if len(inertia_diag) > 2 else None
    else:
        ixx = iyy = izz = None

    damping = fields.get("damping", fields.get("damping_nm_s_per_rad"))
    sensor_noise = fields.get("sensor_noise", fields.get("sensor_noise_rad"))
    pwm_latency_ms = fields.get("pwm_latency_ms")

    pid_block = fields.get("pid") if isinstance(fields.get("pid"), Mapping) else {}
    kp = fields["kp"] if "kp" in fields else pid_block.get("kp")
    ki = fields["ki"] if "ki" in fields else pid_block.get("ki")
    kd = fields["kd"] if "kd" in fields else pid_block.get("kd")

    max_overshoot_pct = fields.get("max_overshoot_pct", 25.0)
    min_phase_margin_deg = fields.get("min_phase_margin_deg", 30.0)
    disturbance_torque_nm = fields.get("disturbance_torque_nm", 0.05)

    parameters: dict[str, dict[str, Any]] = {
        "mass_kg": _param_entry(
            mass_kg,
            source_digest=combined_digest,
            source_ref="colliders://inertial/mass_kg",
            unit="kg",
        ),
        "inertia_diag.xx": _param_entry(
            ixx,
            source_digest=combined_digest,
            source_ref="colliders://inertial/inertia_diag[0]",
            unit="kg*m^2",
        ),
        "inertia_diag.yy": _param_entry(
            iyy,
            source_digest=combined_digest,
            source_ref="colliders://inertial/inertia_diag[1]",
            unit="kg*m^2",
        ),
        "inertia_diag.zz": _param_entry(
            izz,
            source_digest=combined_digest,
            source_ref="colliders://inertial/inertia_diag[2]",
            unit="kg*m^2",
        ),
        "damping": _param_entry(
            damping,
            source_digest=combined_digest,
            source_ref="colliders://dynamics/damping",
            unit="N*m*s/rad",
        ),
        "sensor_noise": _param_entry(
            sensor_noise,
            source_digest=combined_digest,
            source_ref="colliders://control/sensor_noise",
            unit="rad",
        ),
        "pwm_latency_ms": _param_entry(
            pwm_latency_ms,
            source_digest=combined_digest,
            source_ref="colliders://control/pwm_latency_ms",
            unit="ms",
        ),
        "pid.kp": _param_entry(
            kp,
            source_digest=combined_digest,
            source_ref="colliders://control/pid/kp",
        ),
        "pid.ki": _param_entry(
            ki,
            source_digest=combined_digest,
            source_ref="colliders://control/pid/ki",
        ),
        "pid.kd": _param_entry(
            kd,
            source_digest=combined_digest,
            source_ref="colliders://control/pid/kd",
        ),
        "max_overshoot_pct": _param_entry(
            max_overshoot_pct,
            source_digest=combined_digest,
            source_ref="colliders://control/max_overshoot_pct",
            unit="%",
        ),
        "min_phase_margin_deg": _param_entry(
            min_phase_margin_deg,
            source_digest=combined_digest,
            source_ref="colliders://control/min_phase_margin_deg",
            unit="deg",
        ),
        "disturbance_torque_nm": _param_entry(
            disturbance_torque_nm,
            source_digest=combined_digest,
            source_ref="colliders://control/disturbance_torque_nm",
            unit="N*m",
        ),
    }

    state = {
        "theta_rad": {"type": "f64", "init": 0.0},
        "omega_rad_s": {"type": "f64", "init": 0.0},
        "err_int": {"type": "f64", "init": 0.0},
        "u_act_nm": {"type": "f64", "init": 0.0},
    }
    stochastic = {
        "mass_tol": {"dist": "uniform", "lo": -0.05, "hi": 0.05},
        "inertia_tol": {"dist": "uniform", "lo": -0.08, "hi": 0.08},
        "damping_tol": {"dist": "uniform", "lo": -0.15, "hi": 0.15},
        "latency_jitter": {"dist": "uniform", "lo": 0.0, "hi": 0.35},
        "sensor_noise_sample": {"dist": "uniform", "lo": -1.0, "hi": 1.0},
    }
    transitions = [
        {
            "id": "discrete_pid_pwm_tick",
            "kind": "des_controller_tick",
            "trigger": "periodic_ms(pwm_latency_ms)",
            "expr": (
                "u_cmd = pid.kp * (1.0 - (theta_rad + sensor_noise * sensor_noise_sample)) "
                "+ pid.ki * err_int - pid.kd * omega_rad_s"
            ),
        },
        {
            "id": "rigid_body_rk45_plant",
            "kind": "ode_rk45",
            "expr": (
                "dtheta_rad/dt = omega_rad_s; "
                "domega_rad_s/dt = (u_act_nm - damping * omega_rad_s - disturbance_torque_nm) "
                "/ inertia_diag.zz; "
                "du_act_nm/dt = (u_cmd - u_act_nm) / max(pwm_latency_ms * 1e-3, 1e-4)"
            ),
        },
    ]
    invariants = [
        {
            "id": "inv_control_overshoot",
            "expr": "overshoot_pct <= max_overshoot_pct",
            "margin_expr": "max_overshoot_pct - overshoot_pct",
        },
        {
            "id": "inv_control_phase_margin",
            "expr": "phase_margin_deg >= min_phase_margin_deg",
            "margin_expr": "phase_margin_deg - min_phase_margin_deg",
        },
    ]

    unbound = sorted(k for k, v in parameters.items() if v.get("status") == "unbound")
    return _base_chora_model(
        model_id=f"{resolved_design}_control_loop",
        mode="hybrid_des_ode",
        master_seed=master_seed,
        trajectories=trajectories,
        horizon_ns=horizon_ns,
        parameters=parameters,
        state=state,
        stochastic=stochastic,
        transitions=transitions,
        invariants=invariants,
        determinism_extra={"integrator": "rk45"},
        metadata={
            "domain": "colliders_rk45_control_loop",
            "design_id": resolved_design,
            "colliders_sha256": colliders_sha256,
            "kinesis_stage": KINESIS_STAGE_PARKED,
            "live_actuator_hooks": [],
            "unbound_parameters": unbound,
        },
    )


# ---------------------------------------------------------------------------
# 4. Dormand-Prince RK45 Rigid-Body Control-Loop Integrator (Top-Candidate Refinement)
# ---------------------------------------------------------------------------


def _integrate_rigid_body_rk45(
    *,
    inertia: float,
    damping: float,
    kp: float,
    ki: float,
    kd: float,
    pwm_latency_s: float,
    sensor_noise: float,
    disturbance_nm: float,
    horizon_s: float = 0.8,
) -> tuple[float, float]:
    """Adaptive Dormand-Prince RK45 integration of the rigid-body + delayed-PWM PID loop.

    Returns ``(overshoot_pct, steady_state_error_rad)``.
    """
    inv_i = 1.0 / max(inertia, 1e-6)
    inv_tau = 1.0 / max(pwm_latency_s, 1e-4)
    theta = 0.0
    omega = 0.0
    e_int = 0.0
    u_act = 0.0
    t = 0.0
    dt = min(0.004, max(0.0005, pwm_latency_s * 0.5))
    peak_theta = 0.0
    ref = 1.0

    def deriv(
        th: float, om: float, ei: float, ua: float, step_t: float
    ) -> tuple[float, float, float, float]:
        # Deterministic high-frequency sensor ripple bounded by sensor_noise
        n = sensor_noise * math.sin(step_t * 314.1592653589793)
        err = ref - (th + n)
        u_cmd = kp * err + ki * ei - kd * om
        d_th = om
        d_om = (ua - damping * om - disturbance_nm) * inv_i
        d_ei = err
        d_ua = (u_cmd - ua) * inv_tau
        return d_th, d_om, d_ei, d_ua

    steps = 0
    while t < horizon_s and steps < 400:
        if t + dt > horizon_s:
            dt = horizon_s - t
        k1 = deriv(theta, omega, e_int, u_act, t)
        k2 = deriv(
            theta + dt * (1 / 5) * k1[0],
            omega + dt * (1 / 5) * k1[1],
            e_int + dt * (1 / 5) * k1[2],
            u_act + dt * (1 / 5) * k1[3],
            t + dt * (1 / 5),
        )
        k3 = deriv(
            theta + dt * ((3 / 40) * k1[0] + (9 / 40) * k2[0]),
            omega + dt * ((3 / 40) * k1[1] + (9 / 40) * k2[1]),
            e_int + dt * ((3 / 40) * k1[2] + (9 / 40) * k2[2]),
            u_act + dt * ((3 / 40) * k1[3] + (9 / 40) * k2[3]),
            t + dt * (3 / 10),
        )
        k4 = deriv(
            theta + dt * ((44 / 45) * k1[0] - (56 / 15) * k2[0] + (32 / 9) * k3[0]),
            omega + dt * ((44 / 45) * k1[1] - (56 / 15) * k2[1] + (32 / 9) * k3[1]),
            e_int + dt * ((44 / 45) * k1[2] - (56 / 15) * k2[2] + (32 / 9) * k3[2]),
            u_act + dt * ((44 / 45) * k1[3] - (56 / 15) * k2[3] + (32 / 9) * k3[3]),
            t + dt * (4 / 5),
        )
        k5 = deriv(
            theta
            + dt
            * (
                (19372 / 6561) * k1[0]
                - (25360 / 2187) * k2[0]
                + (64448 / 6561) * k3[0]
                - (212 / 729) * k4[0]
            ),
            omega
            + dt
            * (
                (19372 / 6561) * k1[1]
                - (25360 / 2187) * k2[1]
                + (64448 / 6561) * k3[1]
                - (212 / 729) * k4[1]
            ),
            e_int
            + dt
            * (
                (19372 / 6561) * k1[2]
                - (25360 / 2187) * k2[2]
                + (64448 / 6561) * k3[2]
                - (212 / 729) * k4[2]
            ),
            u_act
            + dt
            * (
                (19372 / 6561) * k1[3]
                - (25360 / 2187) * k2[3]
                + (64448 / 6561) * k3[3]
                - (212 / 729) * k4[3]
            ),
            t + dt * (8 / 9),
        )
        k6 = deriv(
            theta
            + dt
            * (
                (9017 / 3168) * k1[0]
                - (355 / 33) * k2[0]
                + (46732 / 5247) * k3[0]
                + (49 / 176) * k4[0]
                - (5103 / 18656) * k5[0]
            ),
            omega
            + dt
            * (
                (9017 / 3168) * k1[1]
                - (355 / 33) * k2[1]
                + (46732 / 5247) * k3[1]
                + (49 / 176) * k4[1]
                - (5103 / 18656) * k5[1]
            ),
            e_int
            + dt
            * (
                (9017 / 3168) * k1[2]
                - (355 / 33) * k2[2]
                + (46732 / 5247) * k3[2]
                + (49 / 176) * k4[2]
                - (5103 / 18656) * k5[2]
            ),
            u_act
            + dt
            * (
                (9017 / 3168) * k1[3]
                - (355 / 33) * k2[3]
                + (46732 / 5247) * k3[3]
                + (49 / 176) * k4[3]
                - (5103 / 18656) * k5[3]
            ),
            t + dt,
        )

        # 5th-order Dormand-Prince step
        th5 = theta + dt * (
            (35 / 384) * k1[0]
            + (500 / 1113) * k3[0]
            + (125 / 192) * k4[0]
            - (2187 / 6784) * k5[0]
            + (11 / 84) * k6[0]
        )
        om5 = omega + dt * (
            (35 / 384) * k1[1]
            + (500 / 1113) * k3[1]
            + (125 / 192) * k4[1]
            - (2187 / 6784) * k5[1]
            + (11 / 84) * k6[1]
        )
        ei5 = e_int + dt * (
            (35 / 384) * k1[2]
            + (500 / 1113) * k3[2]
            + (125 / 192) * k4[2]
            - (2187 / 6784) * k5[2]
            + (11 / 84) * k6[2]
        )
        ua5 = u_act + dt * (
            (35 / 384) * k1[3]
            + (500 / 1113) * k3[3]
            + (125 / 192) * k4[3]
            - (2187 / 6784) * k5[3]
            + (11 / 84) * k6[3]
        )

        # 4th-order embedded error estimate
        k7 = deriv(th5, om5, ei5, ua5, t + dt)
        err_th = abs(
            dt
            * (
                (71 / 57600) * k1[0]
                - (71 / 16695) * k3[0]
                + (71 / 1920) * k4[0]
                - (17253 / 339200) * k5[0]
                + (22 / 525) * k6[0]
                - (1 / 40) * k7[0]
            )
        )
        tol = 1e-4
        if err_th <= tol or dt <= 1e-4:
            theta, omega, e_int, u_act = th5, om5, ei5, ua5
            t += dt
            if theta > peak_theta:
                peak_theta = theta
            if abs(theta) > 10.0:
                # Divergent unstable corner capped cleanly
                peak_theta = 10.0
                break
            scale = 1.5 if err_th < tol * 0.1 else 1.0
            dt = min(0.01, dt * scale)
        else:
            dt = max(1e-4, dt * 0.5)
        steps += 1

    overshoot_pct = max(0.0, (peak_theta - ref) * 100.0)
    return round(overshoot_pct, 4), round(abs(ref - theta), 5)


# ---------------------------------------------------------------------------
# 5. Receipt Signing & Verification (chora.receipt-v1)
# ---------------------------------------------------------------------------


def _derive_signing_key(receipt_body: Mapping[str, Any], signing_key: bytes | None) -> bytes:
    if signing_key is not None:
        return signing_key
    material = (
        f"{receipt_body.get('chora_binary_sha256', '')}:"
        f"{receipt_body.get('model_sha256', '')}:"
        f"{receipt_body.get('input_provenance_merkle_root', '')}"
    ).encode()
    return hashlib.sha256(_DEFAULT_SIGNING_DOMAIN + b":" + material).digest()


def _sign_chora_receipt(
    receipt_body: dict[str, Any], *, signing_key: bytes | None = None
) -> dict[str, Any]:
    key = _derive_signing_key(receipt_body, signing_key)
    payload = b"chora.receipt-v1\0" + canonical_json_bytes(receipt_body)
    sig_hex = hmac.new(key, payload, hashlib.sha256).hexdigest()
    key_id = hashlib.sha256(key).hexdigest()
    return {
        **receipt_body,
        "signature": {
            "algorithm": "HMAC-SHA256",
            "key_id": f"sha256:{key_id}",
            "value": sig_hex,
        },
    }


def verify_chora_receipt_signature(
    receipt: Mapping[str, Any], *, signing_key: bytes | None = None
) -> bool:
    """Verify the cryptographic provenance signature on a ``chora.receipt-v1`` envelope."""
    sig = receipt.get("signature")
    if not isinstance(sig, Mapping) or sig.get("algorithm") != "HMAC-SHA256":
        return False
    body = {k: v for k, v in receipt.items() if k != "signature"}
    key = _derive_signing_key(body, signing_key)
    expected_key_id = f"sha256:{hashlib.sha256(key).hexdigest()}"
    if sig.get("key_id") != expected_key_id:
        return False
    payload = b"chora.receipt-v1\0" + canonical_json_bytes(body)
    expected_sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(sig.get("value", "")), expected_sig)


# ---------------------------------------------------------------------------
# 6. Fast 10,000-Corner Screening & Top-3 CalculiX/KiCad Handoff
# ---------------------------------------------------------------------------


def _sample_word(seed: int, corner_id: int, word_idx: int) -> int:
    """Counter-based SplitMix64 word for ``(seed, corner_id, word_idx)`` (zero shared state)."""
    z = (
        seed + (corner_id + 1) * 0x9E3779B97F4A7C15 + (word_idx + 1) * 0xBF58476D1CE4E5B9
    ) & _MASK64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    return (z ^ (z >> 31)) & _MASK64


def _sample_unit(seed: int, corner_id: int, slot: int) -> float:
    """Deterministic packed SplitMix64 sample in ``[-1.0, 1.0]`` for contiguous axis ``slot``."""
    word = _sample_word(seed, corner_id, slot >> 2)
    lane = (word >> ((slot & 3) << 4)) & 0xFFFF
    return lane * _INV_32767_5 - 1.0


def _sample_corner_vector(seed: int, corner_id: int, n_axes: int) -> list[float]:
    vec: list[float] = []
    n_words = (n_axes + 3) >> 2
    for w_idx in range(n_words):
        w = _sample_word(seed, corner_id, w_idx)
        vec.append((w & 0xFFFF) * _INV_32767_5 - 1.0)
        vec.append(((w >> 16) & 0xFFFF) * _INV_32767_5 - 1.0)
        vec.append(((w >> 32) & 0xFFFF) * _INV_32767_5 - 1.0)
        vec.append(((w >> 48) & 0xFFFF) * _INV_32767_5 - 1.0)
    return vec[:n_axes]


def _compile_bom_spec(model: Mapping[str, Any]) -> dict[str, Any]:
    params = model["parameters"]
    meta = model.get("metadata") or {}
    t_amb = float(params["ambient_temp_c"]["value"])
    t_op = float(params["operating_temp_c"]["value"])
    delta_t = t_op - t_amb

    passives: list[tuple[str, str, float, float, float, float]] = []
    for p in meta.get("passives") or ():
        ref = str(p["ref"])
        kind = str(p["kind"])
        nom = float(params[f"{ref}.nominal"]["value"])
        tol = float(params[f"{ref}.tolerance_pct"]["value"])
        tempco = float(params[f"{ref}.tempco_ppm_c"]["value"])
        max_drift = float(p.get("max_drift_pct") or (tol * 1.5 + 1.0))
        passives.append((ref, kind, nom, tol, tempco, max_drift))

    rails: list[tuple[str, float, float, float, float, float, float, float]] = []
    for r in meta.get("power_rails") or ():
        name = str(r["name"])
        vdd = float(params[f"rail.{name}.vdd_nominal_v"]["value"])
        i_load = float(params[f"rail.{name}.load_current_a"]["value"])
        r_ser = float(params[f"rail.{name}.series_resistance_ohm"]["value"])
        c_bulk = float(params[f"rail.{name}.bulk_capacitance_f"]["value"])
        l_nh = float(params[f"rail.{name}.package_inductance_nh"]["value"])
        max_droop = float(params[f"rail.{name}.max_droop_mv"]["value"])
        dt_ns = float(r.get("load_step_rise_ns") or 25.0)
        rails.append((name, vdd, i_load, r_ser, c_bulk, l_nh, max_droop, dt_ns))

    return {
        "model_id": model["model_id"],
        "t_amb": t_amb,
        "t_op": t_op,
        "delta_t": delta_t,
        "passives": tuple(passives),
        "rails": tuple(rails),
    }


def _compile_thermal_spec(model: Mapping[str, Any]) -> dict[str, Any]:
    params = model["parameters"]
    meta = model.get("metadata") or {}
    t_amb = float(params["ambient_temp_c"]["value"])
    horizon_s = float(model["determinism"]["horizon_ns"]) * 1e-9

    node_list = list(meta.get("nodes") or ())
    node_idx = {str(n["id"]): i for i, n in enumerate(node_list)}
    nodes: list[tuple[str, float, float, float, float, float]] = []
    for n in node_list:
        nid = str(n["id"])
        c_th = float(params[f"node.{nid}.c_th_j_per_k"]["value"])
        p_w = float(params[f"node.{nid}.power_w"]["value"])
        t_max = float(params[f"node.{nid}.max_temp_c"]["value"])
        p_tol = float(params[f"node.{nid}.power_tolerance_pct"]["value"]) / 100.0
        peak_mult = float(n.get("peak_multiplier") or 1.0)
        nodes.append((nid, c_th, p_w, t_max, p_tol, peak_mult))

    edges: list[tuple[str, int, int, float, float]] = []
    for e in meta.get("edges") or ():
        eid = str(e["id"])
        src_i = node_idx.get(str(e["from"]), -1)
        dst_i = -1 if str(e["to"]) == "ambient" else node_idx.get(str(e["to"]), -1)
        r_th = float(params[f"edge.{eid}.r_th_k_per_w"]["value"])
        r_tol = float(params[f"edge.{eid}.tolerance_pct"]["value"]) / 100.0
        if src_i >= 0:
            edges.append((eid, src_i, dst_i, r_th, r_tol))

    return {
        "model_id": model["model_id"],
        "t_amb": t_amb,
        "horizon_s": horizon_s,
        "nodes": tuple(nodes),
        "edges": tuple(edges),
    }


def _compile_control_spec(model: Mapping[str, Any]) -> dict[str, Any]:
    params = model["parameters"]
    return {
        "model_id": model["model_id"],
        "mass_kg": float(params["mass_kg"]["value"]),
        "ixx": float(params["inertia_diag.xx"]["value"]),
        "iyy": float(params["inertia_diag.yy"]["value"]),
        "izz": float(params["inertia_diag.zz"]["value"]),
        "damping": float(params["damping"]["value"]),
        "sensor_noise": float(params["sensor_noise"]["value"]),
        "pwm_latency_ms": float(params["pwm_latency_ms"]["value"]),
        "kp": float(params["pid.kp"]["value"]),
        "ki": float(params["pid.ki"]["value"]),
        "kd": float(params["pid.kd"]["value"]),
        "max_overshoot_pct": float(params["max_overshoot_pct"]["value"]),
        "min_phase_margin_deg": float(params["min_phase_margin_deg"]["value"]),
        "disturbance_torque_nm": float(params["disturbance_torque_nm"]["value"]),
        "horizon_s": min(1.0, max(0.2, float(model["determinism"]["horizon_ns"]) * 1e-9)),
    }


def _evaluate_exact_corner(
    u_vec: Sequence[float],
    corner_id: int,
    bom_specs: Sequence[dict[str, Any]],
    thermal_specs: Sequence[dict[str, Any]],
    control_specs: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate full exact nonlinear BOM, thermal RC, and Dormand-Prince RK45 physics."""
    param_tuple: dict[str, float] = {}
    worst_droop_mv = 0.0
    derated_vdd_v = 0.0
    max_passive_drift_pct = 0.0
    thermal_peak_c = 25.0
    ambient_temp_c = 25.0
    total_power_w = 0.0
    control_overshoot_pct = 0.0
    control_phase_margin_deg = 90.0
    min_margin = float("inf")
    severity_score = 0.0
    cursor = 0

    # --- BOM passive tolerance + power-rail droop ---
    for bspec in bom_specs:
        u_temp = u_vec[cursor]
        cursor += 1
        dt_eff = bspec["delta_t"] + u_temp * 8.0
        ambient_temp_c = bspec["t_amb"]
        param_tuple["bom.delta_t_c"] = round(dt_eff, 4)

        r_drift_sum = 0.0
        r_count = 0
        c_drift_min = 0.0
        for ref, kind, nom, tol, tempco, max_drift in bspec["passives"]:
            u = u_vec[cursor]
            cursor += 1
            tol_frac = (tol / 100.0) * u
            temp_frac = tempco * 1e-6 * dt_eff
            total_frac = (1.0 + tol_frac) * (1.0 + temp_frac) - 1.0
            drift_pct = abs(total_frac) * 100.0
            val_eff = nom * (1.0 + total_frac)
            param_tuple[f"{ref}_eff"] = round(val_eff, 9)
            if drift_pct > max_passive_drift_pct:
                max_passive_drift_pct = drift_pct
            margin_p = max_drift - drift_pct
            if margin_p < min_margin:
                min_margin = margin_p
            if kind == "R":
                r_drift_sum += total_frac
                r_count += 1
            elif kind == "C" and total_frac < c_drift_min:
                c_drift_min = total_frac

        avg_r_drift = (r_drift_sum / r_count) if r_count else 0.0
        for name, vdd, i_load, r_ser, c_bulk, l_nh, max_droop, dt_ns in bspec["rails"]:
            u_r = u_vec[cursor]
            u_i = u_vec[cursor + 1]
            cursor += 2
            r_eff = r_ser * (1.0 + avg_r_drift + 0.06 * u_r)
            c_eff = max(1e-12, c_bulk * (1.0 + c_drift_min - 0.08 * abs(u_r)))
            i_eff = i_load * (1.0 + 0.12 * u_i)
            ir_mv = i_eff * r_eff * 1000.0
            decap_damp = 1.0 / (1.0 + (c_eff * 1e6) / 10.0)
            ldi_dt_mv = (l_nh * i_eff / max(dt_ns, 0.5)) * 1000.0 * 0.22 * decap_damp
            droop_mv = ir_mv + ldi_dt_mv
            v_derated = max(0.1, vdd - droop_mv / 1000.0)
            param_tuple[f"rail.{name}.r_eff_ohm"] = round(r_eff, 6)
            param_tuple[f"rail.{name}.i_load_a"] = round(i_eff, 6)
            param_tuple[f"rail.{name}.droop_mv"] = round(droop_mv, 4)
            if droop_mv >= worst_droop_mv:
                worst_droop_mv = droop_mv
                derated_vdd_v = v_derated
            margin_d = max_droop - droop_mv
            if margin_d < min_margin:
                min_margin = margin_d
            severity_score += droop_mv / max(max_droop, 1e-6)
        severity_score += max_passive_drift_pct / 20.0

    # --- Lumped Thermal R_th / C_th ---
    for tspec in thermal_specs:
        u_amb = u_vec[cursor]
        cursor += 1
        t_amb_eff = tspec["t_amb"] + 1.5 + u_amb * 3.5  # [-2, +5] C
        ambient_temp_c = t_amb_eff
        param_tuple["thermal.ambient_temp_c"] = round(t_amb_eff, 4)

        n_nodes = len(tspec["nodes"])
        p_effs: list[float] = []
        c_effs: list[float] = []
        t_maxs: list[float] = []
        nids: list[str] = []
        for nid, c_th, p_w, t_max, p_tol, peak_mult in tspec["nodes"]:
            u_p = u_vec[cursor]
            cursor += 1
            p_lo = 1.0 - p_tol
            p_hi = (1.0 + p_tol) * peak_mult
            scale_p = p_lo + 0.5 * (u_p + 1.0) * (p_hi - p_lo)
            p_val = p_w * scale_p
            p_effs.append(p_val)
            c_effs.append(c_th)
            t_maxs.append(t_max)
            nids.append(nid)
            total_power_w += p_val
            param_tuple[f"thermal.{nid}.power_w"] = round(p_val, 5)

        g_amb = [0.0] * n_nodes
        adj: list[list[tuple[int, float]]] = [[] for _ in range(n_nodes)]
        for eid, src_i, dst_i, r_th, r_tol in tspec["edges"]:
            u_e = u_vec[cursor]
            cursor += 1
            r_eff = max(1e-6, r_th * (1.0 + r_tol * u_e))
            g_val = 1.0 / r_eff
            param_tuple[f"thermal.{eid}.r_th_k_per_w"] = round(r_eff, 5)
            if dst_i < 0:
                g_amb[src_i] += g_val
            else:
                adj[src_i].append((dst_i, g_val))
                adj[dst_i].append((src_i, g_val))

        temps = [t_amb_eff] * n_nodes
        for _ in range(14):
            for i in range(n_nodes):
                g_tot = g_amb[i]
                rhs = p_effs[i] + g_amb[i] * t_amb_eff
                for nb, g_ij in adj[i]:
                    g_tot += g_ij
                    rhs += g_ij * temps[nb]
                if g_tot > 0.0:
                    temps[i] = rhs / g_tot

        horizon_s = tspec["horizon_s"]
        for i in range(n_nodes):
            g_tot = g_amb[i] + sum(g_ij for _, g_ij in adj[i])
            tau = c_effs[i] / max(g_tot, 1e-9)
            transient_frac = 1.0 - math.exp(-horizon_s / max(tau, 1e-9))
            t_node = t_amb_eff + (temps[i] - t_amb_eff) * transient_frac
            param_tuple[f"thermal.{nids[i]}.temp_c"] = round(t_node, 4)
            if t_node > thermal_peak_c:
                thermal_peak_c = t_node
            margin_t = t_maxs[i] - t_node
            if margin_t < min_margin:
                min_margin = margin_t
            severity_score += t_node / max(t_maxs[i], 1.0)

    # --- Rigid-Body RK45 Control Loop ---
    for cspec in control_specs:
        u_m = u_vec[cursor]
        u_i = u_vec[cursor + 1]
        u_b = u_vec[cursor + 2]
        u_lat = u_vec[cursor + 3]
        u_n = u_vec[cursor + 4]
        cursor += 5

        mass_eff = cspec["mass_kg"] * (1.0 + 0.05 * u_m)
        izz_eff = cspec["izz"] * (1.0 + 0.08 * u_i)
        damp_eff = max(1e-5, cspec["damping"] * (1.0 + 0.15 * u_b))
        lat_ms_eff = max(0.05, cspec["pwm_latency_ms"] * (1.0 + 0.35 * (0.5 * (u_lat + 1.0))))
        noise_eff = abs(cspec["sensor_noise"] * (1.0 + 0.5 * u_n))

        param_tuple["control.mass_kg"] = round(mass_eff, 6)
        param_tuple["control.inertia_zz"] = round(izz_eff, 8)
        param_tuple["control.damping"] = round(damp_eff, 6)
        param_tuple["control.pwm_latency_ms"] = round(lat_ms_eff, 4)
        param_tuple["control.sensor_noise"] = round(noise_eff, 6)

        overshoot_rk45, ss_err = _integrate_rigid_body_rk45(
            inertia=izz_eff,
            damping=damp_eff,
            kp=cspec["kp"],
            ki=cspec["ki"],
            kd=cspec["kd"],
            pwm_latency_s=lat_ms_eff * 1e-3,
            sensor_noise=noise_eff,
            disturbance_nm=cspec["disturbance_torque_nm"],
            horizon_s=cspec["horizon_s"],
        )
        wn = math.sqrt(max(cspec["kp"], 1e-6) / max(izz_eff, 1e-8))
        zeta = (damp_eff + cspec["kd"]) / (2.0 * math.sqrt(max(cspec["kp"] * izz_eff, 1e-9)))
        phase_lag_deg = math.degrees(wn * (lat_ms_eff * 1e-3))
        phase_margin = max(0.0, min(90.0, math.degrees(math.atan(2.0 * zeta)) - phase_lag_deg))

        param_tuple["control.rk45_overshoot_pct"] = overshoot_rk45
        param_tuple["control.rk45_ss_error_rad"] = ss_err
        param_tuple["control.phase_margin_deg"] = round(phase_margin, 4)

        if overshoot_rk45 > control_overshoot_pct:
            control_overshoot_pct = overshoot_rk45
        if phase_margin < control_phase_margin_deg:
            control_phase_margin_deg = phase_margin

        margin_os = cspec["max_overshoot_pct"] - overshoot_rk45
        margin_pm = phase_margin - cspec["min_phase_margin_deg"]
        if margin_os < min_margin:
            min_margin = margin_os
        if margin_pm < min_margin:
            min_margin = margin_pm
        severity_score += overshoot_rk45 / max(cspec["max_overshoot_pct"], 1.0)
        severity_score += max(0.0, (cspec["min_phase_margin_deg"] - phase_margin) / 30.0)

    if min_margin == float("inf"):
        min_margin = 0.0

    return {
        "corner_id": corner_id,
        "severity_score": round(severity_score, 6),
        "invariant_violated": min_margin < 0.0,
        "min_margin": round(min_margin, 5),
        "worst_droop_mv": round(worst_droop_mv, 4),
        "derated_vdd_v": round(derated_vdd_v, 4),
        "max_passive_drift_pct": round(max_passive_drift_pct, 4),
        "thermal_peak_c": round(thermal_peak_c, 4),
        "ambient_temp_c": round(ambient_temp_c, 4),
        "total_power_w": round(total_power_w, 5),
        "control_overshoot_pct": round(control_overshoot_pct, 4),
        "control_phase_margin_deg": round(control_phase_margin_deg, 4),
        "parameter_tuple": dict(sorted(param_tuple.items())),
    }


def screen_physics_corners_for_fem_drc(
    models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    corners: int = DEFAULT_CORNER_COUNT,
    master_seed: int | None = None,
    top_k: int = 3,
    signing_key: bytes | None = None,
    design_id: str | None = None,
    calculix_part: str = "enclosure_chassis",
    kicad_board: str = "board.kicad_pcb",
) -> dict[str, Any]:
    """Screen 10,000 physics corners (< 300 ms) and emit top-3 CalculiX/KiCad handoff + receipt."""
    t_start = time.perf_counter()

    model_list: list[Mapping[str, Any]] = (
        [models] if isinstance(models, Mapping) else list(models)
    )
    if not model_list:
        raise ValueError("At least one chora.model-v1 manifest is required")
    if corners < 1:
        raise ValueError("corners must be >= 1")
    if top_k < 1:
        raise ValueError("top_k must be >= 1")

    # Resolve deterministic seed and provenance digests before any trajectory runs.
    seed = (
        int(master_seed)
        if master_seed is not None
        else int(model_list[0].get("determinism", {}).get("master_seed", DEFAULT_MASTER_SEED))
    )
    model_ids = [str(m.get("model_id", f"model_{i}")) for i, m in enumerate(model_list)]
    effective_design = design_id or str(
        (model_list[0].get("metadata") or {}).get("design_id") or model_ids[0]
    )
    model_sha256 = _sha256_json(model_list)

    provenance_digests: list[str] = []
    for m in model_list:
        for pspec in (m.get("parameters") or {}).values():
            if isinstance(pspec, Mapping) and pspec.get("source_digest"):
                provenance_digests.append(str(pspec["source_digest"]))
    merkle_root = _merkle_root(provenance_digests)

    # --- CHORA-INV-03: Zero-Guess & Provenance Pre-Flight Gate ---
    all_missing: list[str] = []
    all_rejected: list[str] = []
    for m in model_list:
        val = validate_chora_model_v1(m)
        all_missing.extend(val["missing_parameters"])
        all_rejected.extend(val["rejected_parameters"])

    if all_missing:
        missing_sorted = sorted(set(all_missing))
        output_sha256 = _sha256_json(
            {"status": "needs_parameters", "missing_parameters": missing_sorted}
        )
        receipt = _sign_chora_receipt(
            {
                "schema": CHORA_RECEIPT_SCHEMA,
                "status": "needs_parameters",
                "model_ids": model_ids,
                "chora_binary_sha256": CHORA_KERNEL_BINARY_SHA256,
                "model_sha256": model_sha256,
                "input_provenance_merkle_root": merkle_root,
                "master_seed": seed,
                "trajectories_executed": 0,
                "output_sha256": output_sha256,
                "missing_parameters": missing_sorted,
                "rejected_parameters": [],
                "witness": None,
            },
            signing_key=signing_key,
        )
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
        return {
            "status": "needs_parameters",
            "error_code": "NEEDS_PARAMETERS",
            "design_id": effective_design,
            "corners_screened": 0,
            "elapsed_ms": elapsed_ms,
            "missing_parameters": missing_sorted,
            "top_3_corners": [],
            "handoff": None,
            "receipt": receipt,
        }

    if all_rejected:
        rejected_sorted = sorted(set(all_rejected))
        output_sha256 = _sha256_json(
            {"status": "provenance_rejected", "rejected_parameters": rejected_sorted}
        )
        receipt = _sign_chora_receipt(
            {
                "schema": CHORA_RECEIPT_SCHEMA,
                "status": "provenance_rejected",
                "model_ids": model_ids,
                "chora_binary_sha256": CHORA_KERNEL_BINARY_SHA256,
                "model_sha256": model_sha256,
                "input_provenance_merkle_root": merkle_root,
                "master_seed": seed,
                "trajectories_executed": 0,
                "output_sha256": output_sha256,
                "missing_parameters": [],
                "rejected_parameters": rejected_sorted,
                "witness": None,
            },
            signing_key=signing_key,
        )
        elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
        return {
            "status": "provenance_rejected",
            "error_code": "PROVENANCE_REJECTED",
            "design_id": effective_design,
            "corners_screened": 0,
            "elapsed_ms": elapsed_ms,
            "missing_parameters": [],
            "rejected_parameters": rejected_sorted,
            "top_3_corners": [],
            "handoff": None,
            "receipt": receipt,
        }

    # --- Pre-compile flat numeric tables for ultra-fast pure-Python 10,000-corner sweep ---
    bom_specs: list[dict[str, Any]] = []
    thermal_specs: list[dict[str, Any]] = []
    control_specs: list[dict[str, Any]] = []

    for m in model_list:
        meta = m.get("metadata") or {}
        if meta.get("kinesis_stage", KINESIS_STAGE_PARKED) != KINESIS_STAGE_PARKED:
            raise ValueError("Kinesis must remain parked at Stage 0 during surrogate screening")
        domain = meta.get("domain")
        if domain == "bom_passive_tolerance":
            bom_specs.append(_compile_bom_spec(m))
        elif domain == "lumped_thermal_rc":
            thermal_specs.append(_compile_thermal_spec(m))
        elif domain == "colliders_rk45_control_loop":
            control_specs.append(_compile_control_spec(m))
        else:
            raise ValueError(f"Unsupported Morphe surrogate domain: {domain!r}")

    # --- Exact Response-Surface Calibration from Nonlinear BOM/Thermal/RK45 Physics ---
    n_bom_axes = sum(1 + len(b["passives"]) + 2 * len(b["rails"]) for b in bom_specs)
    n_therm_axes = sum(1 + len(t["nodes"]) + len(t["edges"]) for t in thermal_specs)
    n_ctrl_axes = 5 * len(control_specs)
    n_axes = n_bom_axes + n_therm_axes + n_ctrl_axes

    zero_vec = [0.0] * n_axes
    base_eval = _evaluate_exact_corner(zero_vec, -1, bom_specs, thermal_specs, control_specs)
    base_score = base_eval["severity_score"]

    # Compute exact central-difference linear + quadratic sensitivities per domain slice
    lin_w: list[float] = [0.0] * n_axes
    quad_w: list[float] = [0.0] * n_axes

    domain_slices: list[
        tuple[int, int, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]
    ] = []
    if n_bom_axes:
        domain_slices.append((0, n_bom_axes, bom_specs, [], []))
    if n_therm_axes:
        domain_slices.append((n_bom_axes, n_therm_axes, [], thermal_specs, []))
    if n_ctrl_axes:
        domain_slices.append((n_bom_axes + n_therm_axes, n_ctrl_axes, [], [], control_specs))

    # Track per-domain margin linear models only for domains that can reach margin < 0
    violatable_domains: list[tuple[float, tuple[tuple[int, int, float], ...]]] = []

    for offset, count, b_sub, t_sub, c_sub in domain_slices:
        sub_zero = [0.0] * count
        sub_base = _evaluate_exact_corner(sub_zero, -1, b_sub, t_sub, c_sub)
        sub_base_score = sub_base["severity_score"]
        sub_base_margin = sub_base["min_margin"]
        sub_margin_terms: list[tuple[int, int, float]] = []
        max_margin_drop = 0.0
        probe = [0.0] * count
        for local_i in range(count):
            probe[local_i] = 1.0
            pos_eval = _evaluate_exact_corner(probe, -1, b_sub, t_sub, c_sub)
            probe[local_i] = -1.0
            neg_eval = _evaluate_exact_corner(probe, -1, b_sub, t_sub, c_sub)
            probe[local_i] = 0.0
            axis = offset + local_i
            lin_w[axis] = 0.5 * (pos_eval["severity_score"] - neg_eval["severity_score"])
            quad_w[axis] = 0.5 * (
                pos_eval["severity_score"] + neg_eval["severity_score"] - 2.0 * sub_base_score
            )
            dm = 0.5 * (pos_eval["min_margin"] - neg_eval["min_margin"])
            if dm != 0.0:
                sub_margin_terms.append((axis >> 2, (axis & 3) << 4, dm))
                max_margin_drop += abs(dm)
        if sub_base_margin - max_margin_drop < 0.0:
            violatable_domains.append((sub_base_margin, tuple(sub_margin_terms)))

    # Pack 4 axes per SplitMix64 64-bit word (zero allocations inside 10,000-corner sweep)
    n_words = (n_axes + 3) >> 2
    word_packs: list[
        tuple[int, float, float, float, float, float, float, float, float]
    ] = []
    for w_idx in range(n_words):
        a0 = w_idx << 2
        l0 = lin_w[a0] if a0 < n_axes else 0.0
        l1 = lin_w[a0 + 1] if a0 + 1 < n_axes else 0.0
        l2 = lin_w[a0 + 2] if a0 + 2 < n_axes else 0.0
        l3 = lin_w[a0 + 3] if a0 + 3 < n_axes else 0.0
        q0 = quad_w[a0] if a0 < n_axes else 0.0
        q1 = quad_w[a0 + 1] if a0 + 1 < n_axes else 0.0
        q2 = quad_w[a0 + 2] if a0 + 2 < n_axes else 0.0
        q3 = quad_w[a0 + 3] if a0 + 3 < n_axes else 0.0
        word_packs.append(
            ((w_idx + 1) * 0xBF58476D1CE4E5B9, l0, l1, l2, l3, q0, q1, q2, q3)
        )
    word_packs_t = tuple(word_packs)
    violatable_t = tuple(violatable_domains)

    shortlist_size = min(corners, max(top_k * 6, 20))
    heap: list[tuple[float, int]] = []
    violation_count = 0

    mask64 = _MASK64
    inv_lane = _INV_32767_5
    c_mul = 0x9E3779B97F4A7C15
    mix1 = 0xBF58476D1CE4E5B9
    mix2 = 0x94D049BB133111EB
    heappush = heapq.heappush
    heapreplace = heapq.heapreplace
    words_buf = [0] * n_words

    for cid in range(corners):
        base_seed = (seed + (cid + 1) * c_mul) & mask64
        score = base_score
        w_i = 0
        for w_off, l0, l1, l2, l3, q0, q1, q2, q3 in word_packs_t:
            z = (base_seed + w_off) & mask64
            z = ((z ^ (z >> 30)) * mix1) & mask64
            z = ((z ^ (z >> 27)) * mix2) & mask64
            z = (z ^ (z >> 31)) & mask64
            if violatable_t:
                words_buf[w_i] = z
                w_i += 1
            u0 = (z & 0xFFFF) * inv_lane - 1.0
            u1 = ((z >> 16) & 0xFFFF) * inv_lane - 1.0
            u2 = ((z >> 32) & 0xFFFF) * inv_lane - 1.0
            u3 = ((z >> 48) & 0xFFFF) * inv_lane - 1.0
            score += (
                l0 * u0
                + l1 * u1
                + l2 * u2
                + l3 * u3
                + q0 * u0 * u0
                + q1 * u1 * u1
                + q2 * u2 * u2
                + q3 * u3 * u3
            )

        if violatable_t:
            for d_margin, d_terms in violatable_t:
                m_val = d_margin
                for wi, shift, dm in d_terms:
                    m_val += dm * (((words_buf[wi] >> shift) & 0xFFFF) * inv_lane - 1.0)
                if m_val < 0.0:
                    violation_count += 1
                    break

        entry = (score, -cid)
        if len(heap) < shortlist_size:
            heappush(heap, entry)
        elif entry > heap[0]:
            heapreplace(heap, entry)

    # Exact nonlinear BOM + Gauss-Seidel thermal + Dormand-Prince RK45 refinement of shortlist
    candidate_ids = sorted((-neg_cid for _, neg_cid in heap))
    refined = [
        _evaluate_exact_corner(
            _sample_corner_vector(seed, cid, n_axes),
            cid,
            bom_specs,
            thermal_specs,
            control_specs,
        )
        for cid in candidate_ids
    ]
    # Deterministic ranking: highest severity_score first, tie-broken by lowest corner_id
    refined.sort(key=lambda c: (-c["severity_score"], c["corner_id"]))
    top_corners = [
        {"rank": rank, **corner} for rank, corner in enumerate(refined[:top_k], start=1)
    ]

    any_violated = violation_count > 0 or any(c["invariant_violated"] for c in top_corners)
    receipt_status = "invariant_violated" if any_violated else "verified_envelope"

    # Format CalculiX FEM + KiCad DRC handoff bundle for top-3 worst-case corners
    handoff = {
        "schema": HANDOFF_BUNDLE_SCHEMA,
        "design_id": effective_design,
        "corners_screened": corners,
        "top_k": len(top_corners),
        "calculix_fem_cases": [
            {
                "case_name": f"{effective_design}_corner_{c['rank']}",
                "rank": c["rank"],
                "corner_id": c["corner_id"],
                "part": calculix_part,
                "temperature_c": c["thermal_peak_c"],
                "reference_c": c["ambient_temp_c"],
                "thermal_load_w": c["total_power_w"],
                "severity_score": c["severity_score"],
                "parameter_tuple": c["parameter_tuple"],
            }
            for c in top_corners
        ],
        "kicad_drc_corners": [
            {
                "corner_name": f"{effective_design}_drc_corner_{c['rank']}",
                "rank": c["rank"],
                "corner_id": c["corner_id"],
                "board": kicad_board,
                "worst_droop_mv": c["worst_droop_mv"],
                "derated_vdd_v": c["derated_vdd_v"],
                "max_passive_drift_pct": c["max_passive_drift_pct"],
                "thermal_peak_c": c["thermal_peak_c"],
                "severity_score": c["severity_score"],
                "parameter_tuple": c["parameter_tuple"],
            }
            for c in top_corners
        ],
        "kinesis_stage": KINESIS_STAGE_PARKED,
        "live_actuator_hooks": [],
    }

    worst = top_corners[0]
    witness = {
        "schema": CHORA_WITNESS_SCHEMA,
        "trajectory_id": worst["corner_id"],
        "severity_score": worst["severity_score"],
        "min_margin": worst["min_margin"],
        "parameter_point": worst["parameter_tuple"],
        "ordered_events": [
            {
                "step": 0,
                "event": "corner_sample",
                "corner_id": worst["corner_id"],
                "seed": seed,
            },
            {
                "step": 1,
                "event": "worst_case_handoff_selected",
                "rank": 1,
                "invariant_violated": worst["invariant_violated"],
            },
        ],
    }

    deterministic_output = {
        "status": receipt_status,
        "corners_screened": corners,
        "violation_count": violation_count,
        "top_3_corners": top_corners,
        "handoff": handoff,
    }
    output_sha256 = _sha256_json(deterministic_output)

    receipt = _sign_chora_receipt(
        {
            "schema": CHORA_RECEIPT_SCHEMA,
            "status": receipt_status,
            "model_ids": model_ids,
            "chora_binary_sha256": CHORA_KERNEL_BINARY_SHA256,
            "model_sha256": model_sha256,
            "input_provenance_merkle_root": merkle_root,
            "master_seed": seed,
            "trajectories_executed": corners,
            "violation_count": violation_count,
            "output_sha256": output_sha256,
            "missing_parameters": [],
            "rejected_parameters": [],
            "witness": witness,
        },
        signing_key=signing_key,
    )

    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
    return {
        "status": receipt_status,
        "design_id": effective_design,
        "corners_screened": corners,
        "violation_count": violation_count,
        "elapsed_ms": elapsed_ms,
        "top_3_corners": top_corners,
        "handoff": handoff,
        "receipt": receipt,
    }
