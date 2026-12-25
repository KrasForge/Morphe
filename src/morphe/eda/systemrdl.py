"""MORPHE-102: Deterministic SystemRDL / IP-XACT Single Source of Truth (ADR-0018 Domain IV).

Lowers a canonical ``registers.rdl`` specification deterministically into:
1. Synthesizable SystemVerilog CSR block (``<name>_csr.sv``)
2. C MMIO Peripheral Access Crate header (``<name>_regs.h``)
3. Rust MMIO Peripheral Access Crate header (``<name>_regs.rs``)

All outputs embed ``systemrdl_sha256``. ``verify_mmio_header_drift`` enforces SAB-HW-03
fail-closed (``MMIO_OFFSET_DRIFT``) on any manual edit to a C/Rust MMIO header.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal

from pydantic import Field

from morphe.models import StrictModel

_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_ADDRMAP_RE = re.compile(r"\baddrmap\s+(?P<name>[A-Za-z_]\w*)\s*\{(?P<body>.*)\}\s*;", re.DOTALL)
_REG_RE = re.compile(
    r"\breg\s*(?:[A-Za-z_]\w*\s*)?\{(?P<body>.*?)\}\s*(?P<name>[A-Za-z_]\w*)"
    r"\s*@\s*(?P<offset>0x[0-9a-fA-F]+|\d+)\s*;",
    re.DOTALL,
)
_FIELD_RE = re.compile(
    r"\bfield\s*\{(?P<props>.*?)\}\s*(?P<name>[A-Za-z_]\w*)"
    r"\s*\[\s*(?P<msb>\d+)(?:\s*:\s*(?P<lsb>\d+))?\s*\]\s*;",
    re.DOTALL,
)


class FieldSpec(StrictModel):
    name: str = Field(min_length=1)
    msb: int = Field(ge=0)
    lsb: int = Field(ge=0)
    access: Literal["rw", "ro", "wo", "rw1c"] = "rw"
    reset: int = Field(default=0, ge=0)
    description: str = ""

    @property
    def width(self) -> int:
        return self.msb - self.lsb + 1

    @property
    def mask(self) -> int:
        return ((1 << self.width) - 1) << self.lsb


class RegisterSpec(StrictModel):
    name: str = Field(min_length=1)
    offset: int = Field(ge=0)
    width: int = Field(default=32, ge=8)
    fields: tuple[FieldSpec, ...]
    description: str = ""


class AddrmapSpec(StrictModel):
    name: str = Field(min_length=1)
    base_address: int = Field(default=0, ge=0)
    registers: tuple[RegisterSpec, ...]
    systemrdl_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class LoweredArtifacts(StrictModel):
    spec: AddrmapSpec
    systemrdl_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    sv_code: str = ""
    c_header: str = ""
    rust_header: str = ""
    written_files: dict[str, str] = Field(default_factory=dict)


class DriftItem(StrictModel):
    symbol: str
    expected: str
    actual: str | None
    reason: str


class DriftVerificationResult(StrictModel):
    passed: bool
    error_code: str | None = None
    expected_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    header_sha256: str | None = None
    drifts: tuple[DriftItem, ...] = ()


def _parse_int(token: str) -> int:
    tok = token.strip().replace("_", "")
    if "'h" in tok.lower():
        return int(tok.lower().split("'h", 1)[1], 16)
    if "'b" in tok.lower():
        return int(tok.lower().split("'b", 1)[1], 2)
    if "'d" in tok.lower():
        return int(tok.lower().split("'d", 1)[1], 10)
    return int(tok, 0)


def _load_rdl_text(rdl_source: Path | str) -> str:
    if isinstance(rdl_source, Path):
        return rdl_source.read_text(encoding="utf-8")
    maybe = Path(rdl_source)
    if "\n" not in rdl_source and maybe.is_file():
        return maybe.read_text(encoding="utf-8")
    return rdl_source


def parse_systemrdl(rdl_source: Path | str) -> AddrmapSpec:
    """Parse canonical SystemRDL 2.0 addrmap with fail-closed overlap & range checks."""
    raw_text = _load_rdl_text(rdl_source)
    digest = f"sha256:{hashlib.sha256(raw_text.encode('utf-8')).hexdigest()}"
    cleaned = _COMMENT_RE.sub(" ", raw_text)

    am_match = _ADDRMAP_RE.search(cleaned)
    if not am_match:
        raise ValueError("Invalid SystemRDL: missing top-level addrmap block")

    am_name = am_match.group("name")
    am_body = am_match.group("body")

    base_m = re.search(r"\bbase_address\s*=\s*(0x[0-9a-fA-F]+|\d+)\s*;", am_body)
    base_address = _parse_int(base_m.group(1)) if base_m else 0

    registers: list[RegisterSpec] = []
    seen_offsets: set[int] = set()
    seen_reg_names: set[str] = set()

    for reg_m in _REG_RE.finditer(am_body):
        rname = reg_m.group("name")
        offset = _parse_int(reg_m.group("offset"))
        rbody = reg_m.group("body")

        if rname in seen_reg_names:
            raise ValueError(f"Duplicate register name in SystemRDL: {rname}")
        if offset in seen_offsets:
            raise ValueError(f"Duplicate register offset 0x{offset:x} in SystemRDL: {rname}")
        seen_reg_names.add(rname)
        seen_offsets.add(offset)

        rw_m = re.search(r"\bregwidth\s*=\s*(\d+)\s*;", rbody)
        regwidth = int(rw_m.group(1)) if rw_m else 32
        rdesc_m = re.search(r'\bdesc\s*=\s*"([^"]*)"\s*;', rbody)
        rdesc = rdesc_m.group(1) if rdesc_m else ""

        fields: list[FieldSpec] = []
        used_bits: set[int] = set()
        seen_fnames: set[str] = set()

        for fm in _FIELD_RE.finditer(rbody):
            fname = fm.group("name")
            msb = int(fm.group("msb"))
            lsb = int(fm.group("lsb")) if fm.group("lsb") is not None else msb
            if msb < lsb or msb >= regwidth:
                raise ValueError(
                    f"Invalid bit range [{msb}:{lsb}] for {rname}.{fname} (regwidth={regwidth})"
                )
            bit_range = set(range(lsb, msb + 1))
            if used_bits & bit_range:
                raise ValueError(f"Overlapping bitfield in {rname}.{fname}")
            if fname in seen_fnames:
                raise ValueError(f"Duplicate field {rname}.{fname}")
            used_bits |= bit_range
            seen_fnames.add(fname)

            props = fm.group("props")
            sw_m = re.search(r"\bsw\s*=\s*(rw1c|rw|ro|wo|r|w)\s*;", props)
            sw_raw = sw_m.group(1) if sw_m else "rw"
            access_map: dict[str, Literal["rw", "ro", "wo", "rw1c"]] = {
                "rw": "rw",
                "r": "ro",
                "ro": "ro",
                "w": "wo",
                "wo": "wo",
                "rw1c": "rw1c",
            }
            access = access_map[sw_raw]
            if re.search(r"\bonwrite\s*=\s*woclr\s*;", props):
                access = "rw1c"

            rst_m = re.search(r"\breset\s*=\s*([^;]+);", props)
            reset = _parse_int(rst_m.group(1)) if rst_m else 0
            fdesc_m = re.search(r'\bdesc\s*=\s*"([^"]*)"\s*;', props)
            fdesc = fdesc_m.group(1) if fdesc_m else ""

            fields.append(
                FieldSpec(
                    name=fname,
                    msb=msb,
                    lsb=lsb,
                    access=access,
                    reset=reset,
                    description=fdesc,
                )
            )

        if not fields:
            raise ValueError(f"Register {rname} declares no fields")
        fields.sort(key=lambda f: f.lsb)
        registers.append(
            RegisterSpec(
                name=rname,
                offset=offset,
                width=regwidth,
                fields=tuple(fields),
                description=rdesc,
            )
        )

    if not registers:
        raise ValueError(f"Addrmap {am_name} declares no registers")

    registers.sort(key=lambda r: r.offset)
    return AddrmapSpec(
        name=am_name,
        base_address=base_address,
        registers=tuple(registers),
        systemrdl_sha256=digest,
    )


def _render_sv_csr(spec: AddrmapSpec) -> str:
    lines: list[str] = [
        f"// Auto-generated by Morphe MORPHE-102 SystemRDL lowering for {spec.name}",
        f"// systemrdl_sha256: {spec.systemrdl_sha256}",
        "// DO NOT EDIT MANUALLY — edit registers.rdl and re-lower.",
        f"module {spec.name}_csr #(",
        "  parameter int ADDR_W = 12,",
        "  parameter int DATA_W = 32",
        ") (",
        "  input  logic              clk,",
        "  input  logic              rst_n,",
        "  input  logic              req_valid,",
        "  input  logic              req_write,",
        "  input  logic [ADDR_W-1:0] req_addr,",
        "  input  logic [DATA_W-1:0] req_wdata,",
        "  output logic [DATA_W-1:0] resp_rdata,",
        "  output logic              resp_ready,",
    ]
    hw_ports: list[str] = []
    for reg in spec.registers:
        for fld in reg.fields:
            sig = f"{reg.name}_{fld.name}"
            rng = f"[{fld.width - 1}:0] " if fld.width > 1 else ""
            if fld.access == "ro":
                hw_ports.append(f"  input  logic {rng}hw_{sig}_i")
            else:
                hw_ports.append(f"  output logic {rng}hw_{sig}_o")
    for idx, port in enumerate(hw_ports):
        suffix = "," if idx < len(hw_ports) - 1 else ""
        lines.append(f"{port}{suffix}")
    lines.append(");")
    lines.append("  assign resp_ready = req_valid;")
    lines.append("")

    # Storage registers for non-ro fields
    for reg in spec.registers:
        for fld in reg.fields:
            if fld.access != "ro":
                rng = f"[{fld.width - 1}:0] " if fld.width > 1 else ""
                lines.append(f"  logic {rng}{reg.name}_{fld.name}_q;")
                lines.append(f"  assign hw_{reg.name}_{fld.name}_o = {reg.name}_{fld.name}_q;")
    lines.append("")

    # Sequential write / reset logic
    lines.append("  always_ff @(posedge clk or negedge rst_n) begin")
    lines.append("    if (!rst_n) begin")
    for reg in spec.registers:
        for fld in reg.fields:
            if fld.access != "ro":
                lines.append(f"      {reg.name}_{fld.name}_q <= {fld.width}'h{fld.reset:x};")
    lines.append("    end else if (req_valid && req_write) begin")
    lines.append("      unique case (req_addr)")
    for reg in spec.registers:
        writable = [f for f in reg.fields if f.access != "ro"]
        if not writable:
            continue
        lines.append(f"        12'h{reg.offset:03x}: begin")
        for fld in writable:
            bit_sel = f"[{fld.msb}:{fld.lsb}]" if fld.width > 1 else f"[{fld.lsb}]"
            if fld.access == "rw1c":
                reg_sig = f"{reg.name}_{fld.name}_q"
                lines.append(f"          {reg_sig} <= {reg_sig} & ~req_wdata{bit_sel};")
            else:
                lines.append(f"          {reg.name}_{fld.name}_q <= req_wdata{bit_sel};")
        lines.append("        end")
    lines.append("        default: ;")
    lines.append("      endcase")
    lines.append("    end")
    lines.append("  end")
    lines.append("")

    # Combinational read mux
    lines.append("  always_comb begin")
    lines.append("    resp_rdata = '0;")
    lines.append("    unique case (req_addr)")
    for reg in spec.registers:
        lines.append(f"      12'h{reg.offset:03x}: begin")
        for fld in reg.fields:
            if fld.access == "wo":
                continue
            bit_sel = f"[{fld.msb}:{fld.lsb}]" if fld.width > 1 else f"[{fld.lsb}]"
            src = (
                f"hw_{reg.name}_{fld.name}_i" if fld.access == "ro" else f"{reg.name}_{fld.name}_q"
            )
            lines.append(f"        resp_rdata{bit_sel} = {src};")
        lines.append("      end")
    lines.append("      default: resp_rdata = '0;")
    lines.append("    endcase")
    lines.append("  end")
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def _render_c_header(spec: AddrmapSpec) -> str:
    prefix = spec.name.upper()
    guard = f"MORPHE_{prefix}_REGS_H"
    lines: list[str] = [
        f"/* Auto-generated by Morphe MORPHE-102 SystemRDL lowering for {spec.name} */",
        f"/* systemrdl_sha256: {spec.systemrdl_sha256} */",
        f"#ifndef {guard}",
        f"#define {guard}",
        "",
        "#include <stdint.h>",
        "",
        f'#define {prefix}_SYSTEMRDL_SHA256 "{spec.systemrdl_sha256}"',
        f"#define {prefix}_BASE_ADDR 0x{spec.base_address:08X}U",
        "",
    ]
    for reg in spec.registers:
        rpre = f"{prefix}_{reg.name.upper()}"
        lines.append(f"#define {rpre}_OFFSET 0x{reg.offset:04X}U")
        for fld in reg.fields:
            fpre = f"{rpre}_{fld.name.upper()}"
            lines.append(f"#define {fpre}_SHIFT {fld.lsb}U")
            lines.append(f"#define {fpre}_MASK 0x{fld.mask:08X}U")
            lines.append(f"#define {fpre}_RESET 0x{fld.reset:08X}U")
        lines.append("")
    lines.append(f"#endif /* {guard} */")
    return "\n".join(lines) + "\n"


def _render_rust_header(spec: AddrmapSpec) -> str:
    lines: list[str] = [
        f"// Auto-generated by Morphe MORPHE-102 SystemRDL lowering for {spec.name}",
        f"// systemrdl_sha256: {spec.systemrdl_sha256}",
        "#![allow(dead_code)]",
        "",
        f'pub const SYSTEMRDL_SHA256: &str = "{spec.systemrdl_sha256}";',
        f"pub const BASE_ADDR: usize = 0x{spec.base_address:08X};",
        "",
    ]
    for reg in spec.registers:
        rpre = reg.name.upper()
        lines.append(f"pub const {rpre}_OFFSET: usize = 0x{reg.offset:04X};")
        for fld in reg.fields:
            fpre = f"{rpre}_{fld.name.upper()}"
            lines.append(f"pub const {fpre}_SHIFT: u32 = {fld.lsb};")
            lines.append(f"pub const {fpre}_MASK: u32 = 0x{fld.mask:08X};")
            lines.append(f"pub const {fpre}_RESET: u32 = 0x{fld.reset:08X};")
        lines.append("")
    return "\n".join(lines) + "\n"


def lower_systemrdl(
    rdl_source: Path | str,
    out_dir: Path | None = None,
    *,
    emit_sv: bool = True,
    emit_c: bool = True,
    emit_rust: bool = True,
) -> LoweredArtifacts:
    """Deterministically lower SystemRDL into SystemVerilog CSR + C/Rust MMIO headers."""
    spec = parse_systemrdl(rdl_source)
    sv_code = _render_sv_csr(spec) if emit_sv else ""
    c_header = _render_c_header(spec) if emit_c else ""
    rust_header = _render_rust_header(spec) if emit_rust else ""

    written: dict[str, str] = {}
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        if emit_sv:
            p = out_dir / f"{spec.name}_csr.sv"
            p.write_text(sv_code, encoding="utf-8")
            written["sv"] = str(p)
        if emit_c:
            p = out_dir / f"{spec.name}_regs.h"
            p.write_text(c_header, encoding="utf-8")
            written["c"] = str(p)
        if emit_rust:
            p = out_dir / f"{spec.name}_regs.rs"
            p.write_text(rust_header, encoding="utf-8")
            written["rust"] = str(p)

    return LoweredArtifacts(
        spec=spec,
        systemrdl_sha256=spec.systemrdl_sha256,
        sv_code=sv_code,
        c_header=c_header,
        rust_header=rust_header,
        written_files=written,
    )


def _extract_c_constants(text: str) -> tuple[str | None, dict[str, int]]:
    sha_m = re.search(r'#define\s+[A-Z0-9_]+_SYSTEMRDL_SHA256\s+"(sha256:[0-9a-f]{64})"', text)
    consts: dict[str, int] = {}
    for m in re.finditer(
        r"#define\s+([A-Z0-9_]+(?:_OFFSET|_SHIFT|_MASK|_RESET|_BASE_ADDR))\s+(0x[0-9a-fA-F]+|\d+)[uUlL]*",
        text,
    ):
        consts[m.group(1)] = int(m.group(2), 0)
    return (sha_m.group(1) if sha_m else None), consts


def _extract_rust_constants(text: str) -> tuple[str | None, dict[str, int]]:
    sha_m = re.search(
        r'pub\s+const\s+SYSTEMRDL_SHA256\s*:\s*&str\s*=\s*"(sha256:[0-9a-f]{64})"\s*;', text
    )
    consts: dict[str, int] = {}
    for m in re.finditer(
        r"pub\s+const\s+([A-Z0-9_]+(?:_OFFSET|_SHIFT|_MASK|_RESET|BASE_ADDR))\s*:\s*(?:usize|u32|u64)\s*=\s*(0x[0-9a-fA-F_]+|\d+)\s*;",
        text,
    ):
        consts[m.group(1)] = int(m.group(2).replace("_", ""), 0)
    return (sha_m.group(1) if sha_m else None), consts


def verify_mmio_header_drift(
    rdl_path: Path | str,
    header_path: Path | str,
) -> DriftVerificationResult:
    """SAB-HW-03: Fail-closed drift detector rejecting any manual edit to C/Rust MMIO headers."""
    header_p = Path(header_path)
    header_text = header_p.read_text(encoding="utf-8") if header_p.is_file() else str(header_path)
    spec = parse_systemrdl(rdl_path)

    is_rust = header_p.suffix == ".rs" or "pub const " in header_text
    expected_text = _render_rust_header(spec) if is_rust else _render_c_header(spec)

    if is_rust:
        exp_sha, exp_consts = _extract_rust_constants(expected_text)
        act_sha, act_consts = _extract_rust_constants(header_text)
    else:
        exp_sha, exp_consts = _extract_c_constants(expected_text)
        act_sha, act_consts = _extract_c_constants(header_text)

    drifts: list[DriftItem] = []
    if act_sha != exp_sha:
        drifts.append(
            DriftItem(
                symbol="SYSTEMRDL_SHA256",
                expected=str(exp_sha),
                actual=act_sha,
                reason="Embedded systemrdl_sha256 missing or mismatched against registers.rdl",
            )
        )

    for sym, exp_val in sorted(exp_consts.items()):
        act_val = act_consts.get(sym)
        if act_val is None:
            drifts.append(
                DriftItem(
                    symbol=sym,
                    expected=hex(exp_val),
                    actual=None,
                    reason="Missing MMIO constant in firmware header",
                )
            )
        elif act_val != exp_val:
            drifts.append(
                DriftItem(
                    symbol=sym,
                    expected=hex(exp_val),
                    actual=hex(act_val),
                    reason="MMIO offset/mask/shift/reset manually drifted from SystemRDL",
                )
            )

    for sym in sorted(set(act_consts) - set(exp_consts)):
        drifts.append(
            DriftItem(
                symbol=sym,
                expected="<absent>",
                actual=hex(act_consts[sym]),
                reason="Undeclared MMIO constant not present in SystemRDL",
            )
        )

    # Also fail-closed if non-comment structural text drifted even outside parsed macros.
    if not drifts and header_text.strip() != expected_text.strip():
        drifts.append(
            DriftItem(
                symbol="HEADER_CANONICAL_TEXT",
                expected=hashlib.sha256(expected_text.strip().encode()).hexdigest(),
                actual=hashlib.sha256(header_text.strip().encode()).hexdigest(),
                reason="Firmware MMIO header diverges from canonical SystemRDL lowering",
            )
        )

    passed = len(drifts) == 0
    return DriftVerificationResult(
        passed=passed,
        error_code=None if passed else "MMIO_OFFSET_DRIFT",
        expected_sha256=spec.systemrdl_sha256,
        header_sha256=act_sha,
        drifts=tuple(drifts),
    )
