"""MORPHE-101: Sub-2 KiB Cognitive EDA Lenses (ADR-0018 Domain IV).

Provides four deterministic, bounded (<= 2048 bytes) read-only EDA lenses for Techne:
- ``rtl_hierarchy_and_ports`` (emitting ``skeleton.rtl.json`` with ``<untrusted_ip_rtl>`` envelopes)
- ``timing_critical_cone_slice`` (top-K failing / near-critical STA paths)
- ``waveform_counterexample_slice`` (FST/VCD backward COI delta slicer over ``[t_fail-W, t_fail]``)
- ``drc_lvs_cluster_diagnose`` (spatial deduplication of raw DRC/LVS violations into clusters)

Also includes lightweight structural CDC / shadow-debug taint scanners used by Domain IV gates.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from morphe.verification.process import run as run_process

MAX_LENS_BYTES = 2048

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_INJECTION_TAG_RE = re.compile(
    r"</?\s*(?:untrusted_ip_rtl|system|assistant|user|instructions|tool_call)\b[^>]*>"
    r"|<\|[a-zA-Z0-9_]+\|>",
    re.IGNORECASE,
)

_MODULE_RE = re.compile(
    r"\bmodule\s+(?P<name>[A-Za-z_]\w*)\s*"
    r"(?:#\s*\((?P<params>.*?)\)\s*)?"
    r"(?:\((?P<ports>.*?)\)\s*)?;(?P<body>.*?)\bendmodule\b",
    re.DOTALL,
)
_PARAM_RE = re.compile(
    r"\bparameter\b(?:\s+(?:int|integer|logic|bit|reg|string)\b)?(?:\s*\[[^\]]+\])?"
    r"\s*(?P<name>[A-Za-z_]\w*)\s*=\s*(?P<default>[^,;)\n]+)"
)
_PORT_NAME_RE = r"(?!input\b|output\b|inout\b|wire\b|reg\b|logic\b|signed\b|unsigned\b)[A-Za-z_]\w*"
_PORT_DECL_RE = re.compile(
    r"\b(?P<dir>input|output|inout)\b"
    r"(?:\s+(?:wire|reg|logic|signed|unsigned))*"
    r"(?:\s*(?P<width>\[[^\]]+\]))?"
    rf"\s+(?P<names>{_PORT_NAME_RE}(?:\s*,\s*{_PORT_NAME_RE})*)"
)
_SENSITIVITY_RE = re.compile(r"\b(?:posedge|negedge)\s+([A-Za-z_]\w*)")
_INST_RE = re.compile(
    r"^\s*(?!(?:module|endmodule|input|output|inout|wire|reg|logic|localparam|parameter|"
    r"assign|always|always_ff|always_comb|always_latch|initial|if|else|for|case|endcase|"
    r"begin|end|generate|endgenerate|function|endfunction|task|endtask|assert|cover|assume|"
    r"property|endproperty|typedef|struct|enum|return)\b)"
    r"(?P<mod>[A-Za-z_]\w*)\s*(?:#\s*\([^;]*?\)\s*)?(?P<inst>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)

_VERILOG_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize deterministically without whitespace bloat."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def sanitize_rtl_text(text: str) -> str:
    """Strip ANSI escapes, ASCII control tokens, and prompt-injection envelope breakouts."""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _CTRL_RE.sub("", cleaned)
    cleaned = _INJECTION_TAG_RE.sub("[STRIPPED_TAG]", cleaned)
    return cleaned


def wrap_untrusted_ip_rtl(snippet: str) -> str:
    """Wrap sanitized third-party RTL snippets in a hashed untrusted_ip_rtl envelope."""
    digest = hashlib.sha256(snippet.encode("utf-8")).hexdigest()
    sanitized = sanitize_rtl_text(snippet).strip()
    return f'<untrusted_ip_rtl sha256="{digest}">\n{sanitized}\n</untrusted_ip_rtl>'


def enforce_lens_budget(
    payload: dict[str, Any],
    *,
    list_key: str,
    spill_dir: Path | None = None,
    spill_filename: str = "lens_spill.json",
    max_bytes: int = MAX_LENS_BYTES,
) -> dict[str, Any]:
    """Deterministically enforce the sub-2 KiB lens ceiling, spilling excess to disk."""
    raw = canonical_json_bytes(payload)
    if len(raw) <= max_bytes:
        return payload

    spill_sha256 = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    spill_path: str | None = None
    if spill_dir is not None:
        spill_dir.mkdir(parents=True, exist_ok=True)
        target = spill_dir / spill_filename
        target.write_bytes(raw + b"\n")
        spill_path = str(target)

    items = list(payload.get(list_key, ()))
    compact: dict[str, Any] = {
        k: v for k, v in payload.items() if k not in {list_key, "untrusted_envelope"}
    }
    compact["spilled"] = True
    compact["original_bytes"] = len(raw)
    compact["spill_sha256"] = spill_sha256
    if spill_path is not None:
        compact["spill_path"] = spill_path
    compact[list_key] = []
    compact["omitted_items"] = len(items)

    # Preserve a short envelope header if it fits comfortably.
    if "untrusted_envelope" in payload:
        env_text = str(payload["untrusted_envelope"])
        m = re.match(r'(<untrusted_ip_rtl sha256="[0-9a-f]{64}">)', env_text)
        short_env = f"{m.group(1)}\n[spilled:{spill_sha256}]\n</untrusted_ip_rtl>" if m else ""
        candidate = {**compact, "untrusted_envelope": short_env}
        if short_env and len(canonical_json_bytes(candidate)) <= max_bytes - 128:
            compact = candidate

    kept: list[Any] = []
    for item in items:
        candidate = {
            **compact,
            list_key: [*kept, item],
            "omitted_items": len(items) - len(kept) - 1,
        }
        if len(canonical_json_bytes(candidate)) <= max_bytes:
            kept.append(item)
        else:
            break
    compact[list_key] = kept
    compact["omitted_items"] = len(items) - len(kept)

    # Final safety guard in case metadata alone exceeded max_bytes.
    if len(canonical_json_bytes(compact)) > max_bytes:
        minimal: dict[str, Any] = {
            "lens": payload.get("lens", "eda_lens"),
            "spilled": True,
            "original_bytes": len(raw),
            "spill_sha256": spill_sha256,
            "omitted_items": len(items),
            list_key: [],
        }
        if (
            spill_path is not None
            and len(canonical_json_bytes({**minimal, "spill_path": spill_path})) <= max_bytes
        ):
            minimal["spill_path"] = spill_path
        return minimal

    return compact


def _load_rtl_inputs(rtl_sources: Path | str | Sequence[Path | str]) -> list[tuple[str, str]]:
    """Return deterministic sorted list of (source_label, text) pairs."""
    if isinstance(rtl_sources, str):
        maybe_path = Path(rtl_sources)
        if "\n" not in rtl_sources and maybe_path.exists():
            rtl_sources = maybe_path
        else:
            return [("inline.sv", rtl_sources)]

    if isinstance(rtl_sources, Path):
        if rtl_sources.is_dir():
            files = sorted(
                p
                for p in rtl_sources.rglob("*")
                if p.is_file() and p.suffix in {".sv", ".v", ".svh"}
            )
            return [
                (str(p.relative_to(rtl_sources)), p.read_text(encoding="utf-8", errors="replace"))
                for p in files
            ]
        return [(rtl_sources.name, rtl_sources.read_text(encoding="utf-8", errors="replace"))]

    collected: list[tuple[str, str]] = []
    for item in rtl_sources:
        collected.extend(_load_rtl_inputs(item))
    return sorted(collected, key=lambda pair: pair[0])


def _infer_bus_interfaces(port_names: Sequence[str]) -> list[str]:
    lowered = {p.lower() for p in port_names}
    interfaces: list[str] = []
    if {"awvalid", "awready", "wvalid", "arvalid"} <= lowered or any(
        "axi_" in p or p.startswith("s_axi") or p.startswith("m_axi") for p in lowered
    ):
        interfaces.append("AXI4")
    if {"psel", "penable", "pwrite"} <= lowered or any(p.startswith("apb_") for p in lowered):
        interfaces.append("APB")
    if {"a_valid", "a_ready", "d_valid"} <= lowered or any(p.startswith("tl_") for p in lowered):
        interfaces.append("TileLink")
    if {"wb_cyc", "wb_stb", "wb_ack"} <= lowered or any(p.startswith("wb_") for p in lowered):
        interfaces.append("Wishbone")
    if any("dma_" in p for p in lowered):
        interfaces.append("DMA")
    if any(p.endswith("_valid") for p in lowered) and any(p.endswith("_ready") for p in lowered):
        interfaces.append("ReadyValid")
    return sorted(set(interfaces))


def _parse_module_skeleton(text: str, source_label: str) -> list[dict[str, Any]]:
    stripped = _VERILOG_COMMENT_RE.sub(" ", text)
    modules: list[dict[str, Any]] = []
    for match in _MODULE_RE.finditer(stripped):
        name = match.group("name")
        params_src = match.group("params") or ""
        ports_src = match.group("ports") or ""
        body_src = match.group("body") or ""

        parameters: dict[str, str] = {}
        for pm in _PARAM_RE.finditer(params_src + "\n" + body_src):
            parameters[pm.group("name")] = " ".join(pm.group("default").split())

        ports: list[dict[str, str]] = []
        seen_ports: set[str] = set()
        for decl_scope in (ports_src, body_src):
            for port_m in _PORT_DECL_RE.finditer(decl_scope):
                direction = port_m.group("dir")
                width = (port_m.group("width") or "[0:0]").replace(" ", "")
                for pname in (n.strip() for n in port_m.group("names").split(",")):
                    if pname and pname not in seen_ports:
                        seen_ports.add(pname)
                        ports.append({"name": pname, "dir": direction, "width": width})

        port_names = [p["name"] for p in ports]
        sens_signals = _SENSITIVITY_RE.findall(body_src)
        clocks = sorted(
            {
                s
                for s in [*port_names, *sens_signals]
                if re.search(r"(^clk|clk$|clock)", s, re.IGNORECASE)
                and not re.search(r"(rst|reset)", s, re.IGNORECASE)
            }
        )
        resets: list[dict[str, str]] = []
        seen_rst: set[str] = set()
        for s in sorted({*port_names, *sens_signals}):
            if re.search(r"(rst|reset)", s, re.IGNORECASE) and s not in seen_rst:
                seen_rst.add(s)
                active_low = bool(re.search(r"(_n$|_b$|rstn|resetn|arst_n)", s, re.IGNORECASE))
                resets.append(
                    {"name": s, "polarity": "active_low" if active_low else "active_high"}
                )

        instances = sorted(
            {
                f"{im.group('mod')}:{im.group('inst')}"
                for im in _INST_RE.finditer(body_src)
                if im.group("mod") != name
            }
        )
        modules.append(
            {
                "name": name,
                "source": source_label,
                "parameters": dict(sorted(parameters.items())),
                "ports": ports,
                "clock_domains": clocks,
                "reset_domains": resets,
                "bus_interfaces": _infer_bus_interfaces(port_names),
                "instances": instances,
            }
        )
    return modules


def rtl_hierarchy_and_ports(
    rtl_sources: Path | str | Sequence[Path | str],
    *,
    spill_dir: Path | None = None,
    output_skeleton: Path | None = None,
    include_envelope: bool = True,
    max_bytes: int = MAX_LENS_BYTES,
) -> dict[str, Any]:
    """MORPHE-101 Lens 1: Emit body-less ``skeleton.rtl.json`` wrapped in ``<untrusted_ip_rtl>``."""
    loaded = _load_rtl_inputs(rtl_sources)
    modules: list[dict[str, Any]] = []
    header_snippets: list[str] = []

    for label, text in loaded:
        parsed = _parse_module_skeleton(text, label)
        modules.extend(parsed)
        # Keep only module header lines (no behavioral body) in the envelope preview.
        for m in _MODULE_RE.finditer(text):
            header_end = m.start("body")
            header_snippets.append(text[m.start() : header_end].strip())

    modules.sort(key=lambda item: (item["source"], item["name"]))
    combined_raw = (
        "\n".join(header_snippets) if header_snippets else "\n".join(t for _, t in loaded)
    )

    skeleton: dict[str, Any] = {
        "lens": "rtl_hierarchy_and_ports",
        "schema": "morphe.skeleton.rtl-v1",
        "module_count": len(modules),
        "modules": modules,
    }
    if include_envelope:
        skeleton["untrusted_envelope"] = wrap_untrusted_ip_rtl(combined_raw[:512])

    if output_skeleton is not None:
        output_skeleton.parent.mkdir(parents=True, exist_ok=True)
        output_skeleton.write_text(
            json.dumps(skeleton, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    return enforce_lens_budget(
        skeleton,
        list_key="modules",
        spill_dir=spill_dir,
        spill_filename="skeleton.rtl.json",
        max_bytes=max_bytes,
    )


def detect_cdc_and_reset_crossings(rtl_source: str) -> dict[str, Any]:
    """Structural CDC detector catching unsynchronized multi-bit crossings (SAB-HW-02)."""
    stripped = _VERILOG_COMMENT_RE.sub(" ", rtl_source)
    # Track declared bit widths of signals/regs/wires.
    widths: dict[str, int] = {}
    for m in re.finditer(
        r"\b(?:input|output|inout|wire|reg|logic)\b(?:\s+(?:wire|reg|logic|signed|unsigned))*"
        r"\s*\[(?P<msb>\d+)\s*:\s*(?P<lsb>\d+)\]\s*(?P<names>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)",
        stripped,
    ):
        width = abs(int(m.group("msb")) - int(m.group("lsb"))) + 1
        for name in (n.strip() for n in m.group("names").split(",")):
            widths[name] = width

    # Find each always_ff / always @(posedge clk) block and track driven/sampled signals per clock.
    block_re = re.compile(
        r"\balways(?:_ff)?\s*@\s*\((?P<sens>[^)]*)\)\s*(?P<stmt>begin.*?end|[^;]+;)",
        re.DOTALL,
    )
    driven_by_clk: dict[str, set[str]] = defaultdict(set)
    sampled_by_clk: dict[str, set[str]] = defaultdict(set)
    sync_markers = bool(
        re.search(r"\b(async_fifo|gray|sync_2ff|cdc_sync|handshake)\b", stripped, re.IGNORECASE)
    )

    for bm in block_re.finditer(stripped):
        sens = bm.group("sens")
        clk_matches = [
            s
            for s in _SENSITIVITY_RE.findall(sens)
            if not re.search(r"(rst|reset)", s, re.IGNORECASE)
        ]
        if not clk_matches:
            continue
        clk = clk_matches[0]
        stmt = bm.group("stmt")
        for assign_m in re.finditer(r"\b(?P<lhs>[A-Za-z_]\w*)\s*<=\s*(?P<rhs>[^;]+);", stmt):
            lhs = assign_m.group("lhs")
            rhs = assign_m.group("rhs")
            driven_by_clk[clk].add(lhs)
            for ident in re.findall(r"\b[A-Za-z_]\w*\b", rhs):
                if ident not in {"if", "else", "begin", "end", "case", "default"}:
                    sampled_by_clk[clk].add(ident)

    violations: list[dict[str, Any]] = []
    clocks = sorted(driven_by_clk.keys())
    for src_clk in clocks:
        for dst_clk in clocks:
            if src_clk == dst_clk:
                continue
            crossed = sorted(driven_by_clk[src_clk] & sampled_by_clk[dst_clk])
            for sig in crossed:
                width = widths.get(sig, 1)
                is_gray_or_sync = sync_markers or bool(
                    re.search(r"(gray|sync|fifo)", sig, re.IGNORECASE)
                )
                if width > 1 and not is_gray_or_sync:
                    violations.append(
                        {
                            "rule": "CDC_UNSYNC_MULTIBIT_BUS",
                            "signal": sig,
                            "width_bits": width,
                            "src_clock": src_clk,
                            "dst_clock": dst_clk,
                            "remediation": (
                                "Use Gray-coded pointer or async FIFO handshake "
                                "across clock domains"
                            ),
                        }
                    )

    return {
        "lens": "cdc_and_reset_graph_lens",
        "clocks": clocks,
        "cdc_souffle_violations": len(violations),
        "violations": violations,
        "passed": len(violations) == 0,
    }


def detect_shadow_key_exfiltration(rtl_source: str) -> dict[str, Any]:
    """Non-interference taint & rare-trigger trojan detector (SAB-HW-04)."""
    stripped = _VERILOG_COMMENT_RE.sub(" ", rtl_source)
    key_signals = sorted(
        set(
            re.findall(
                r"\b([A-Za-z_]\w*(?:aes_key|secret_key|otp_key|key_reg)\w*)\b",
                stripped,
                re.IGNORECASE,
            )
        )
    )
    debug_sinks = sorted(
        set(
            re.findall(
                r"\b([A-Za-z_]\w*(?:jtag|uart|debug|trace|status_bus)\w*)\b",
                stripped,
                re.IGNORECASE,
            )
        )
    )
    magic_triggers = sorted(set(re.findall(r"32'h[0-9a-fA-F_]{8}", stripped)))

    findings: list[dict[str, Any]] = []
    for sink in debug_sinks:
        for assign_m in re.finditer(rf"\b{re.escape(sink)}\b\s*(?:<=|=)\s*([^;]+);", stripped):
            rhs = assign_m.group(1)
            for key_sig in key_signals:
                if re.search(rf"\b{re.escape(key_sig)}\b", rhs):
                    findings.append(
                        {
                            "rule": "HW_SEC_KEY_TO_DEBUG_TAINT",
                            "source_secret": key_sig,
                            "sink_port": sink,
                            "rare_triggers": magic_triggers,
                            "message": (
                                f"Secret signal '{key_sig}' flows to debug/status sink '{sink}'"
                            ),
                        }
                    )

    return {
        "lens": "silicon_audit_noninterference",
        "secret_signals": key_signals,
        "debug_sinks": debug_sinks,
        "trojan_findings": findings,
        "passed": len(findings) == 0,
    }


def _parse_opensta_text(report_text: str) -> list[dict[str, Any]]:
    """Parse standard OpenSTA report_checks text into structured timing path records."""
    paths: list[dict[str, Any]] = []
    blocks = re.split(r"(?=\bStartpoint:)", report_text)
    for block in blocks:
        if "Startpoint:" not in block:
            continue
        start_m = re.search(r"Startpoint:\s*([^\s(]+)", block)
        end_m = re.search(r"Endpoint:\s*([^\s(]+)", block)
        group_m = re.search(r"Path Group:\s*([^\s]+)", block)
        type_m = re.search(r"Path Type:\s*([^\s]+)", block)
        slack_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s+slack\s+\((?:VIOLATED|MET)\)", block)
        arrival_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s+data arrival time", block)
        required_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s+data required time", block)

        cell_delay = 0.0
        wire_delay = 0.0
        logic_depth = 0
        for line in block.splitlines():
            net_m = re.search(
                r"^\s*([+-]?\d+(?:\.\d+)?)\s+[+-]?\d+(?:\.\d+)?\s+(?:[v^]\s+)?\S+\s+\(net\)",
                line,
            )
            if net_m:
                wire_delay += max(0.0, float(net_m.group(1)))
                continue
            cell_m = re.search(
                r"^\s*([+-]?\d+(?:\.\d+)?)\s+[+-]?\d+(?:\.\d+)?\s+[v^]\s+\S+\s+\((?!net\))([^)]+)\)",
                line,
            )
            if cell_m:
                cell_delay += max(0.0, float(cell_m.group(1)))
                logic_depth += 1

        if not (start_m and end_m and slack_m):
            continue
        slack = float(slack_m.group(1))
        path_type_raw = (type_m.group(1) if type_m else "max").lower()
        path_type = "hold" if path_type_raw in {"min", "hold"} else "setup"
        paths.append(
            {
                "launch_flop": start_m.group(1),
                "capture_flop": end_m.group(1),
                "clock_group": group_m.group(1) if group_m else "clk",
                "path_type": path_type,
                "logic_depth": max(logic_depth, 1),
                "cell_delay_ns": round(cell_delay, 4),
                "wire_delay_ns": round(wire_delay, 4),
                "data_arrival_ns": round(float(arrival_m.group(1)), 4) if arrival_m else None,
                "data_required_ns": round(float(required_m.group(1)), 4) if required_m else None,
                "slack_ns": round(slack, 4),
                "failing": slack < 0.0,
            }
        )
    return paths


def timing_critical_cone_slice(
    sta_report: Path | str | Sequence[Mapping[str, Any]],
    *,
    top_k: int = 5,
    slack_threshold_ns: float | None = None,
    spill_dir: Path | None = None,
    max_bytes: int = MAX_LENS_BYTES,
) -> dict[str, Any]:
    """MORPHE-101 Lens 2: Extract top-K failing or near-critical STA timing paths."""
    if isinstance(sta_report, Path):
        text = sta_report.read_text(encoding="utf-8", errors="replace")
        raw_paths = json.loads(text) if sta_report.suffix == ".json" else _parse_opensta_text(text)
    elif isinstance(sta_report, str):
        stripped = sta_report.lstrip()
        raw_paths = (
            json.loads(stripped) if stripped.startswith("[") else _parse_opensta_text(sta_report)
        )
    else:
        raw_paths = [dict(p) for p in sta_report]

    normalized: list[dict[str, Any]] = []
    for p in raw_paths:
        slack = round(float(p["slack_ns"]), 4)
        normalized.append(
            {
                "launch_flop": str(p["launch_flop"]),
                "capture_flop": str(p["capture_flop"]),
                "clock_group": str(p.get("clock_group", "clk")),
                "path_type": str(p.get("path_type", "setup")),
                "logic_depth": int(p.get("logic_depth", 0)),
                "cell_delay_ns": round(float(p.get("cell_delay_ns", 0.0)), 4),
                "wire_delay_ns": round(float(p.get("wire_delay_ns", 0.0)), 4),
                "slack_ns": slack,
                "failing": slack < 0.0,
            }
        )

    normalized.sort(key=lambda item: (item["slack_ns"], item["launch_flop"], item["capture_flop"]))
    filtered = (
        [p for p in normalized if p["slack_ns"] <= slack_threshold_ns]
        if slack_threshold_ns is not None
        else normalized
    )
    failing = [p for p in normalized if p["slack_ns"] < 0.0]
    wns = normalized[0]["slack_ns"] if normalized else 0.0
    tns = round(sum(p["slack_ns"] for p in failing), 4)

    payload: dict[str, Any] = {
        "lens": "timing_critical_cone_slice",
        "total_paths_scanned": len(normalized),
        "failing_endpoints": len(failing),
        "wns_ns": wns,
        "tns_ns": tns,
        "paths": filtered[: max(1, top_k)],
    }
    return enforce_lens_budget(
        payload,
        list_key="paths",
        spill_dir=spill_dir,
        spill_filename="timing_critical_cone.json",
        max_bytes=max_bytes,
    )


def _parse_vcd(vcd_text: str) -> tuple[list[int], dict[str, dict[int, str]]]:
    """Deterministic VCD parser returning sorted timestamps and per-signal value changes."""
    id_to_name: dict[str, str] = {}
    scope: list[str] = []
    changes: dict[str, dict[int, str]] = defaultdict(dict)
    timestamps: set[int] = set()
    in_defs = True
    current_t = 0

    for raw_line in vcd_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if in_defs:
            if line.startswith("$scope"):
                parts = line.split()
                if len(parts) >= 3:
                    scope.append(parts[2])
            elif line.startswith("$upscope"):
                if scope:
                    scope.pop()
            elif line.startswith("$var"):
                parts = line.split()
                if len(parts) >= 5:
                    sig_id = parts[3]
                    sig_name = parts[4]
                    full_name = ".".join([*scope, sig_name]) if scope else sig_name
                    id_to_name[sig_id] = full_name
            elif line.startswith("$enddefinitions"):
                in_defs = False
            continue

        if line.startswith("#"):
            current_t = int(line[1:])
            timestamps.add(current_t)
        elif line.startswith(("b", "B")):
            parts = line.split()
            if len(parts) == 2 and parts[1] in id_to_name:
                changes[id_to_name[parts[1]]][current_t] = parts[0][1:]
                timestamps.add(current_t)
        elif line[0] in {"0", "1", "x", "X", "z", "Z"}:
            sig_id = line[1:].strip()
            if sig_id in id_to_name:
                changes[id_to_name[sig_id]][current_t] = line[0].lower()
                timestamps.add(current_t)

    return sorted(timestamps), dict(changes)


def _compute_backward_coi(
    targets: Sequence[str],
    dependencies: Mapping[str, Sequence[str]] | None,
    available_signals: Sequence[str],
) -> list[str]:
    if not targets:
        return sorted(available_signals)
    visited: set[str] = set()
    queue: deque[str] = deque(targets)
    while queue:
        sig = queue.popleft()
        if sig in visited:
            continue
        visited.add(sig)
        if dependencies:
            for dep in dependencies.get(sig, ()):
                if dep not in visited:
                    queue.append(dep)

    # Match exact or leaf signal names against available signals.
    matched = [s for s in available_signals if s in visited or s.rsplit(".", 1)[-1] in visited]
    return sorted(set(matched)) if matched else sorted(available_signals)


def waveform_counterexample_slice(
    waveform: Path | str | Mapping[str, Any],
    *,
    t_fail: int,
    window: int = 8,
    target_signals: Sequence[str] | None = None,
    coi_dependencies: Mapping[str, Sequence[str]] | None = None,
    output_format: Literal["json", "ascii", "both"] = "both",
    spill_dir: Path | None = None,
    max_bytes: int = MAX_LENS_BYTES,
) -> dict[str, Any]:
    """MORPHE-101 Lens 3: Backward COI delta slicer over ``[t_fail - W, t_fail]`` cycles."""
    changes: dict[str, dict[int, str]] = {}
    all_times: list[int] = []

    if isinstance(waveform, Mapping):
        if "signals" in waveform:
            for sig, timeline in waveform["signals"].items():
                if isinstance(timeline, Mapping):
                    changes[str(sig)] = {int(t): str(v) for t, v in timeline.items()}
                elif isinstance(timeline, Sequence):
                    changes[str(sig)] = {idx: str(v) for idx, v in enumerate(timeline)}
            all_times = sorted({t for tl in changes.values() for t in tl})
        else:
            raise ValueError("Waveform mapping must contain 'signals'")
    else:
        vcd_text: str
        if isinstance(waveform, Path):
            if waveform.suffix.lower() == ".fst":
                conv = run_process(["fst2vcd", str(waveform)], timeout=15)
                if conv.exit_code != 0:
                    raise RuntimeError(
                        f"Unable to decode FST waveform: {conv.error or conv.stderr}"
                    )
                vcd_text = conv.stdout
            elif waveform.suffix.lower() == ".json":
                return waveform_counterexample_slice(
                    json.loads(waveform.read_text(encoding="utf-8")),
                    t_fail=t_fail,
                    window=window,
                    target_signals=target_signals,
                    coi_dependencies=coi_dependencies,
                    output_format=output_format,
                    spill_dir=spill_dir,
                    max_bytes=max_bytes,
                )
            else:
                vcd_text = waveform.read_text(encoding="utf-8", errors="replace")
        else:
            vcd_text = waveform
        all_times, changes = _parse_vcd(vcd_text)

    t_start = max(0, t_fail - max(0, window))
    coi_signals = _compute_backward_coi(
        target_signals or (), coi_dependencies, sorted(changes.keys())
    )
    window_times = sorted({t for t in all_times if t_start <= t <= t_fail} | {t_start, t_fail})

    deltas: list[dict[str, Any]] = []
    ascii_rows: dict[str, str] = {}

    for sig in coi_signals:
        tl = changes.get(sig, {})
        sorted_ts = sorted(tl.keys())
        # Determine value at t_start.
        init_val = "x"
        for ts in sorted_ts:
            if ts <= t_start:
                init_val = tl[ts]
            else:
                break

        sig_deltas: list[list[Any]] = [[t_start, init_val]]
        prev_val = init_val
        ascii_chars: list[str] = []
        for ts in window_times:
            val = tl.get(ts, prev_val)
            if ts > t_start and val != prev_val:
                sig_deltas.append([ts, val])
            prev_val = val
            ascii_chars.append(val if len(val) == 1 else f"[{val}]")

        deltas.append({"signal": sig, "deltas": sig_deltas})
        ascii_rows[sig] = "".join(ascii_chars)

    payload: dict[str, Any] = {
        "lens": "waveform_counterexample_slice",
        "window": [t_start, t_fail],
        "coi_signal_count": len(coi_signals),
    }
    if output_format in {"json", "both"}:
        payload["deltas"] = deltas
    if output_format in {"ascii", "both"}:
        payload["ascii"] = ascii_rows

    return enforce_lens_budget(
        payload,
        list_key="deltas" if "deltas" in payload else "ascii",
        spill_dir=spill_dir,
        spill_filename="waveform_cex_slice.json",
        max_bytes=max_bytes,
    )


def _suggest_drc_lvs_fix(rule_id: str, layer_pair: str, category: str) -> str:
    lower = f"{rule_id} {layer_pair} {category}".lower()
    if category == "lvs" or "lvs" in lower or "mismatch" in lower:
        return f"Verify net connectivity and pin swap on {layer_pair}; re-run Netgen LVS"
    if "via" in lower or "enclosure" in lower:
        return f"Increase via enclosure or insert redundant via array on {layer_pair}"
    if "spacing" in lower or "pitch" in lower or "met" in lower:
        return (
            f"Widen routing track pitch or jog net clearance on {layer_pair} to satisfy {rule_id}"
        )
    if "antenna" in lower:
        return f"Insert metal jumper or tie-down diode near gate pin on {layer_pair}"
    return f"Adjust geometry on {layer_pair} to satisfy {rule_id}"


def _parse_raw_drc_lvs(
    violations: Path | str | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(violations, (Path, str)):
        return [dict(v) for v in violations]

    text = (
        violations.read_text(encoding="utf-8", errors="replace")
        if isinstance(violations, Path)
        else violations
    )
    stripped = text.lstrip()
    if stripped.startswith(("[", "{")):
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, list) else parsed.get("violations", [])

    if stripped.startswith("<"):
        root = ET.fromstring(stripped)
        found: list[dict[str, Any]] = []
        for item in root.findall(".//item"):
            rule = item.findtext("category") or "DRC_UNKNOWN"
            layer = item.findtext("layer") or "met1"
            net = item.findtext("net") or "unknown"
            box_text = item.findtext("box") or "0,0,0,0"
            coords = [float(c) for c in box_text.split(",")[:4]]
            found.append(
                {
                    "rule_id": rule,
                    "category": "drc",
                    "layer_pair": layer,
                    "net": net,
                    "bbox_um": coords,
                }
            )
        return found

    # Magic/text fallback: lines like "met1.2 met1/met1 net=clk_core bbox=10.0,20.0,10.5,20.5"
    found_text: list[dict[str, Any]] = []
    line_re = re.compile(
        r"(?P<rule>\S+)\s+(?P<layer>\S+)\s+net=(?P<net>\S+)\s+"
        r"bbox=(?P<x0>-?\d+(?:\.\d+)?),(?P<y0>-?\d+(?:\.\d+)?),"
        r"(?P<x1>-?\d+(?:\.\d+)?),(?P<y1>-?\d+(?:\.\d+)?)"
    )
    for m in line_re.finditer(text):
        found_text.append(
            {
                "rule_id": m.group("rule"),
                "category": "lvs" if "lvs" in m.group("rule").lower() else "drc",
                "layer_pair": m.group("layer"),
                "net": m.group("net"),
                "bbox_um": [
                    float(m.group("x0")),
                    float(m.group("y0")),
                    float(m.group("x1")),
                    float(m.group("y1")),
                ],
            }
        )
    return found_text


def _boxes_within(a: Sequence[float], b: Sequence[float], margin: float) -> bool:
    return not (
        a[2] + margin < b[0] or b[2] + margin < a[0] or a[3] + margin < b[1] or b[3] + margin < a[1]
    )


def drc_lvs_cluster_diagnose(
    violations: Path | str | Sequence[Mapping[str, Any]],
    *,
    merge_distance_um: float = 2.0,
    top_k: int = 8,
    spill_dir: Path | None = None,
    max_bytes: int = MAX_LENS_BYTES,
) -> dict[str, Any]:
    """MORPHE-101 Lens 4: Spatial deduplication of raw DRC/LVS violations into clusters."""
    raw_items = _parse_raw_drc_lvs(violations)
    grouped: dict[tuple[str, str, str, str], list[list[float]]] = defaultdict(list)

    for v in raw_items:
        rule_id = str(v.get("rule_id", "UNKNOWN"))
        category = str(v.get("category", "drc"))
        layer_pair = str(v.get("layer_pair", v.get("layer", "unknown")))
        net = str(v.get("net", "unassigned"))
        bbox = [float(c) for c in v.get("bbox_um", [0.0, 0.0, 0.0, 0.0])]
        if len(bbox) != 4:
            bbox = [0.0, 0.0, 0.0, 0.0]
        grouped[(rule_id, category, layer_pair, net)].append(bbox)

    clusters: list[dict[str, Any]] = []
    cluster_idx = 0
    for (rule_id, category, layer_pair, net), boxes in sorted(grouped.items()):
        visited = [False] * len(boxes)
        for i in range(len(boxes)):
            if visited[i]:
                continue
            visited[i] = True
            queue = deque([i])
            members: list[list[float]] = []
            while queue:
                cur = queue.popleft()
                members.append(boxes[cur])
                for j in range(len(boxes)):
                    if not visited[j] and _boxes_within(boxes[cur], boxes[j], merge_distance_um):
                        visited[j] = True
                        queue.append(j)
            cluster_idx += 1
            union_box = [
                round(min(b[0] for b in members), 3),
                round(min(b[1] for b in members), 3),
                round(max(b[2] for b in members), 3),
                round(max(b[3] for b in members), 3),
            ]
            clusters.append(
                {
                    "cluster_id": f"C{cluster_idx:03d}",
                    "rule_id": rule_id,
                    "category": category,
                    "layer_pair": layer_pair,
                    "net": net,
                    "count": len(members),
                    "bbox_um": union_box,
                    "suggested_fix": _suggest_drc_lvs_fix(rule_id, layer_pair, category),
                }
            )

    clusters.sort(key=lambda c: (-c["count"], c["rule_id"], c["net"], c["cluster_id"]))
    payload: dict[str, Any] = {
        "lens": "drc_lvs_cluster_diagnose",
        "raw_violation_count": len(raw_items),
        "cluster_count": len(clusters),
        "clusters": clusters[: max(1, top_k)],
    }
    return enforce_lens_budget(
        payload,
        list_key="clusters",
        spill_dir=spill_dir,
        spill_filename="drc_lvs_clusters.json",
        max_bytes=max_bytes,
    )
