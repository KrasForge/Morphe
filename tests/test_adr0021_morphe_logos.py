"""ADR-0021 (LOGOS-232, 233, 234, 236) Morphe <-> Logos (:8300) Formal Hardware Bridge Suite.

Covers:
- LOGOS-232: AOT ``pack-hw-security-v1.dl`` TSV lowering & ``logos.arch_verdict-v1`` catching
  unsynchronized multi-bit CDC crossings, secret-to-debug taint, and rare-trigger trojans.
- LOGOS-233: ``SymbiYosys`` + ``Bitwuzla 0.11.1`` SVA BMC/$k$-induction & ``eqy`` LEC bridge,
  mandatory ``cover`` non-vacuity (``VACUOUS_SPEC_ERROR``), COI falsification ->
  ``logos.witness-v1`` (``witness_kind: "waveform_coi"``, ``<= 2048`` bytes), and proven
  ``logos.envelope-v1`` toggle/power-state bounds consumable by Chora.
- LOGOS-234: Clingo ASP PCB power-tree bridge returning ``logos.receipt-v1`` +
  ``logos.witness-v1`` (``witness_kind: "unsat_core"``) on cyclic rail dependencies or unshifted
  ``3.3V -> 1.8V`` IO mismatches.
- LOGOS-236: Folded Glossa ``emit-rdl`` bridge enforcing pre-emit proof gate, identical
  ``systemrdl_sha256`` stamps across SV CSR + Rust PAC + C header, and zero ``SAB-HW-03`` drift.
- MCP ``logos_hw_verify`` in ``EDA_LENS_TOOLS`` with legacy ``TOOLS`` untouched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from morphe.eda import (
    LOGOS_ARCH_VERDICT_SCHEMA,
    LOGOS_ENVELOPE_SCHEMA,
    LOGOS_HW_SECURITY_PACK_ID,
    LOGOS_RECEIPT_SCHEMA,
    LOGOS_WITNESS_SCHEMA,
    MAX_LENS_BYTES,
    AirgapViolationError,
    CustodyPolicy,
    canonical_json_bytes,
    emit_rdl_via_logos_glossa,
    lower_pcb_power_tree_to_clingo_asp,
    lower_rtl_to_hw_security_facts,
    run_chora_physics_sweep,
    run_logos_hw_security_check,
    run_logos_sva_and_lec,
    verify_mmio_header_drift,
    verify_pcb_power_tree_via_logos,
)

# ---------------------------------------------------------------------------
# Reference fixtures
# ---------------------------------------------------------------------------

CLEAN_PIPE_RTL = """\
module aes_dma_pipe (
  input  logic clk_core,
  input  logic rst_n,
  input  logic start_i,
  output logic req_q,
  output logic ack_o
);
  logic pipe_d1;

  always_ff @(posedge clk_core) begin
    if (!rst_n) begin
      req_q   <= 1'b0;
      pipe_d1 <= 1'b0;
      ack_o   <= 1'b0;
    end else begin
      req_q   <= start_i;
      pipe_d1 <= req_q;
      ack_o   <= pipe_d1;
    end
  end

  req_ack_2cyc: assert property (
    @(posedge clk_core) disable iff (!rst_n) req_q |-> ##2 ack_o
  );
endmodule
"""

EQUIVALENT_GATE_NETLIST = """\
module aes_dma_pipe (
  input  logic clk_core,
  input  logic rst_n,
  input  logic start_i,
  output logic req_q,
  output logic ack_o
);
  logic g_stage0;
  logic g_stage1;
  logic g_stage2;

  always_ff @(posedge clk_core) begin
    if (!rst_n) begin
      g_stage0 <= 1'b0;
      g_stage1 <= 1'b0;
      g_stage2 <= 1'b0;
    end else begin
      g_stage0 <= start_i;
      g_stage1 <= g_stage0;
      g_stage2 <= g_stage1;
    end
  end

  assign req_q = g_stage0;
  assign ack_o = g_stage2;
endmodule
"""

BUGGY_GATE_NETLIST = """\
module aes_dma_pipe (
  input  logic clk_core,
  input  logic rst_n,
  input  logic start_i,
  output logic req_q,
  output logic ack_o
);
  logic g_stage0;

  always_ff @(posedge clk_core) begin
    if (!rst_n) begin
      g_stage0 <= 1'b0;
      ack_o    <= 1'b0;
    end else begin
      g_stage0 <= start_i;
      ack_o    <= g_stage0;
    end
  end

  assign req_q = g_stage0;
endmodule
"""

VACUOUS_RESET_RTL = """\
module vacuous_pipe (
  input  logic clk_core,
  input  logic rst_n,
  input  logic start_i,
  output logic req_q,
  output logic ack_o
);
  logic d1;

  always_ff @(posedge clk_core) begin
    if (rst_n) begin
      req_q <= 1'b0;
      d1    <= 1'b0;
      ack_o <= 1'b0;
    end else begin
      req_q <= start_i;
      d1    <= req_q;
      ack_o <= d1;
    end
  end

  req_ack_vacuous: assert property (@(posedge clk_core) req_q |-> ##2 ack_o);
endmodule
"""

FALSIFIED_SVA_RTL = """\
module broken_pipe (
  input  logic clk_core,
  input  logic rst_n,
  input  logic start_i,
  output logic req_q,
  output logic ack_o
);
  always_ff @(posedge clk_core) begin
    if (!rst_n) begin
      req_q <= 1'b0;
      ack_o <= 1'b0;
    end else begin
      req_q <= start_i;
      ack_o <= 1'b0;
    end
  end

  req_ack_broken: assert property (
    @(posedge clk_core) disable iff (!rst_n) req_q |-> ##2 ack_o
  );
endmodule
"""

SAMPLE_RDL = """\
addrmap crypto_dma {
  base_address = 0x40000000;

  reg {
    regwidth = 32;
    field { sw = rw; reset = 0; } enable[0:0];
    field { sw = rw; reset = 0; } start_dma[1:1];
    field { sw = rw; reset = 1; } ecc_en[2:2];
  } ctrl @ 0x00;

  reg {
    regwidth = 32;
    field { sw = ro; reset = 0; } busy[0:0];
    field { sw = rw1c; reset = 0; } done_irq[1:1];
  } status @ 0x04;

  reg {
    regwidth = 32;
    field { sw = rw; reset = 0x1000; } base_ptr[31:0];
  } dma_ptr @ 0x08;
};
"""


# ---------------------------------------------------------------------------
# LOGOS-232: AOT pack-hw-security-v1.dl Hardware Security Bridge
# ---------------------------------------------------------------------------


def test_logos_232_hw_security_clean_cdc_taint_and_trojan(tmp_path: Path):
    # 1. Clean RTL passes and exports deterministic Souffle TSV relations
    tsv_dir = tmp_path / "tsv_facts"
    clean = run_logos_hw_security_check(CLEAN_PIPE_RTL, tsv_out_dir=tsv_dir)
    assert clean["schema"] == LOGOS_ARCH_VERDICT_SCHEMA
    assert clean["pack_id"] == LOGOS_HW_SECURITY_PACK_ID
    assert clean["status"] == "PASS"
    assert clean["passed"] is True
    assert clean["violations"] == []
    assert clean["facts_merkle_root"].startswith("sha256:")
    assert (tsv_dir / "signal_clock.facts").is_file()
    assert "req_q\tclk_core" in (tsv_dir / "signal_clock.facts").read_text(encoding="utf-8")

    # 2. Unsynchronized 16-bit CDC crossing (SAB-HW-02:CDC_MULTIBIT)
    unsync_cdc_rtl = """\
    module bad_cdc (
      input  logic        clk_axi,
      input  logic        clk_sensor,
      output logic [15:0] cnt_sensor
    );
      logic [15:0] cnt_axi;
      always_ff @(posedge clk_axi) begin
        cnt_axi <= cnt_axi + 16'd1;
      end
      always_ff @(posedge clk_sensor) begin
        cnt_sensor <= cnt_axi;
      end
    endmodule
    """
    cdc_verdict = run_logos_hw_security_check(unsync_cdc_rtl)
    assert cdc_verdict["schema"] == LOGOS_ARCH_VERDICT_SCHEMA
    assert cdc_verdict["status"] == "VIOLATION"
    assert cdc_verdict["passed"] is False
    assert cdc_verdict["summary"]["cdc_multibit_violations"] == 1
    assert any(v["rule_id"] == "SAB-HW-02:CDC_MULTIBIT" for v in cdc_verdict["violations"])

    # Gray-coded multi-bit CDC crossing passes cleanly
    gray_cdc_rtl = """\
    module good_gray_cdc (
      input  logic       clk_axi,
      input  logic       clk_sensor,
      output logic [7:0] wr_ptr_gray_sync
    );
      logic [7:0] wr_ptr_gray;
      always_ff @(posedge clk_axi) begin
        wr_ptr_gray <= wr_ptr_gray + 8'd1;
      end
      always_ff @(posedge clk_sensor) begin
        wr_ptr_gray_sync <= wr_ptr_gray;
      end
    endmodule
    """
    gray_verdict = run_logos_hw_security_check(gray_cdc_rtl)
    assert gray_verdict["passed"] is True
    assert gray_verdict["status"] == "PASS"

    # 3. Multi-hop secret key-to-debug taint + rare-trigger trojan (SAB-HW-04)
    trojan_rtl = """\
    module shadow_trojan (
      input  logic [31:0]  scratch_reg,
      input  logic [127:0] aes_key_reg,
      output logic [31:0]  jtag_status_bus,
      output logic         priv_override
    );
      logic [31:0] key_slice;
      assign key_slice = aes_key_reg[31:0];

      always_comb begin
        jtag_status_bus = 32'h0;
        priv_override   = 1'b0;
        if (scratch_reg == 32'hDEADBEEF) begin
          jtag_status_bus = key_slice;
          priv_override   = 1'b1;
        end
      end
    endmodule
    """
    sec_verdict = run_logos_hw_security_check(trojan_rtl)
    assert sec_verdict["status"] == "VIOLATION"
    assert sec_verdict["passed"] is False
    rule_ids = {v["rule_id"] for v in sec_verdict["violations"]}
    assert "SAB-HW-04:KEY_EXFILTRATION" in rule_ids
    assert "SAB-HW-04:RARE_TROJAN_TRIGGER" in rule_ids
    assert sec_verdict["summary"]["key_exfiltration_violations"] >= 1
    assert sec_verdict["summary"]["rare_trojan_trigger_violations"] >= 1

    # 4. Injectable :8300 transport receives TSV relations and adapts Logos receipt-v1
    captured: list[tuple[str, dict[str, Any]]] = []

    def fake_logos_transport(op: str, payload: dict[str, Any]) -> dict[str, Any]:
        captured.append((op, dict(payload)))
        return {
            "contract": LOGOS_RECEIPT_SCHEMA,
            "status": "REFUTED",
            "statistics": {"cdc_multibit_violations": 1},
            "result": {
                "pack_sha256": "sha256:" + "1" * 64,
                "violations": [
                    {
                        "rule_id": "SAB-HW-02:CDC_MULTIBIT",
                        "primary": "cnt_axi",
                        "secondary": "cnt_sensor",
                        "detail": "clk_axi",
                    }
                ],
            },
        }

    remote_verdict = run_logos_hw_security_check(unsync_cdc_rtl, transport=fake_logos_transport)
    assert captured and captured[0][0] == "check_hw_security"
    assert "signal_clock.facts" in captured[0][1]["tsv_tables"]
    assert remote_verdict["execution_mode"] == "logos_transport"
    assert remote_verdict["schema"] == LOGOS_ARCH_VERDICT_SCHEMA
    assert remote_verdict["status"] == "VIOLATION"
    assert remote_verdict["violations"][0]["rule_id"] == "SAB-HW-02:CDC_MULTIBIT"

    # 5. pdk_nda_airgap custody blocks remote non-loopback Logos endpoints (SAB-HW-06)
    with pytest.raises(AirgapViolationError):
        run_logos_hw_security_check(
            CLEAN_PIPE_RTL,
            endpoint="https://logos.external.example:8300",
            custody=CustodyPolicy(pdk_nda_airgap=True, custody_mode="pdk_nda_airgap"),
        )

    # Lowerer exposes deterministic facts_merkle_root across repeated runs
    f1 = lower_rtl_to_hw_security_facts(trojan_rtl)
    f2 = lower_rtl_to_hw_security_facts(trojan_rtl)
    assert f1["facts_merkle_root"] == f2["facts_merkle_root"]


# ---------------------------------------------------------------------------
# LOGOS-233: SymbiYosys + Bitwuzla 0.11.1 SVA & eqy LEC Bridge
# ---------------------------------------------------------------------------


def test_logos_233_sva_lec_envelope_vacuity_and_coi_witness(tmp_path: Path):
    # 1. Clean SVA + matching gate netlist -> PROVEN_UNBOUNDED + Chora logos.envelope-v1
    lock_file = tmp_path / "heavy_solver.flock"
    proven = run_logos_sva_and_lec(
        CLEAN_PIPE_RTL,
        gate_netlist=EQUIVALENT_GATE_NETLIST,
        solver="bitwuzla-0.11.1",
        toggle_spec={
            "clock_domain": "clk_core",
            "target_freq_mhz": 250.0,
            "max_sustained_toggle_alpha": 0.27,
            "max_burst_toggle_alpha": 0.42,
            "max_burst_window_cycles": 64,
            "legal_power_states": ["RETENTION", "NOMINAL_1V8", "TURBO_1V95"],
        },
        lock_path=lock_file,
    )
    assert proven["passed"] is True
    assert proven["verdict"] == "PROVEN_UNBOUNDED"
    assert proven["eqy_lec_status"] == "PASSED"
    assert "smtbmc bitwuzla" in proven["sby_config"]
    assert "[gold]" in proven["eqy_config"] and "[gate]" in proven["eqy_config"]

    receipt = proven["receipt"]
    assert receipt["schema"] == LOGOS_RECEIPT_SCHEMA
    assert receipt["verdict"] == "PROVEN_UNBOUNDED"
    assert receipt["cover_obligations_satisfied"] > 0
    assert "bitwuzla-0.11.1" in receipt["solver_digests"]
    assert "eqy-2026-12-24" in receipt["solver_digests"]
    assert receipt["heavy_flock_wait_ms"] >= 0.0

    envelope = proven["envelope"]
    assert envelope is not None
    assert envelope["schema"] == LOGOS_ENVELOPE_SCHEMA
    assert envelope["source_receipt_id"] == receipt["receipt_id"]
    assert envelope["proof_status"] == "PROVEN_UNBOUNDED"
    assert envelope["non_vacuous_covers_hit"] == receipt["cover_obligations_satisfied"]
    bounds = envelope["operating_bounds"]
    assert bounds["max_sustained_toggle_alpha"] == pytest.approx(0.27)
    assert bounds["max_burst_toggle_alpha"] == pytest.approx(0.42)
    assert bounds["max_burst_window_cycles"] == 64
    assert bounds["legal_power_states"] == ["RETENTION", "NOMINAL_1V8", "TURBO_1V95"]

    # Prove logos.envelope-v1 feeds directly into Morphe's Chora physics sweep!
    chora_template = {
        **envelope["chora_physics_seed"],
        "pdk_corner_set": ["tt_025C_1v80", "ss_100C_1v60"],
        "pdn_network": {
            "vdd_nominal_v": 1.80,
            "package_inductance_nh": 1.2,
            "grid_sheet_resistance_mohm_sq": 48.0,
            "on_die_decap_pf": 420.0,
            "max_allowable_droop_mv": 110.0,
        },
        "thermal_rc_model": {
            "ambient_temp_c": 85.0,
            "theta_jc_c_per_w": 4.2,
            "theta_ca_c_per_w": 28.0,
            "die_area_mm2": 2.4,
            "tile_power_density_map_mw_mm2": [42.0, 110.0, 65.0, 40.0],
            "max_junction_temp_c": 125.0,
        },
    }
    chora_witness = run_chora_physics_sweep(chora_template)
    assert chora_witness.status == "pass"

    # 2. SAB-HW-01 / LOGOS-INV-02: Vacuous SVA fails closed with VACUOUS_SPEC_ERROR
    vacuous = run_logos_sva_and_lec(VACUOUS_RESET_RTL)
    assert vacuous["passed"] is False
    assert vacuous["verdict"] == "VACUOUS_SPEC_ERROR"
    assert vacuous["error_code"] == "VACUOUS_SPEC_ERROR"
    assert vacuous["receipt"]["verdict"] == "VACUOUS_SPEC_ERROR"
    assert vacuous["receipt"]["cover_obligations_satisfied"] == 0
    assert vacuous["envelope"] is None

    # Even if a remote transport reports PROVEN_UNBOUNDED with 0 covers hit -> VACUOUS_SPEC_ERROR!
    def vacuous_transport(_op: str, _payload: dict[str, Any]) -> dict[str, Any]:
        return {"verdict": "PROVEN_UNBOUNDED", "cover_obligations_satisfied": 0}

    transport_vacuous = run_logos_sva_and_lec(CLEAN_PIPE_RTL, transport=vacuous_transport)
    assert transport_vacuous["passed"] is False
    assert transport_vacuous["verdict"] == "VACUOUS_SPEC_ERROR"
    assert transport_vacuous["envelope"] is None

    # 3. SVA falsification -> logos.witness-v1 (waveform_coi) sliced to <= 2048 bytes
    falsified = run_logos_sva_and_lec(FALSIFIED_SVA_RTL, spill_dir=tmp_path)
    assert falsified["passed"] is False
    assert falsified["verdict"] == "REFUTED"
    assert falsified["envelope"] is None
    w = falsified["witness"]
    assert w is not None
    assert w["schema"] == LOGOS_WITNESS_SCHEMA
    assert w["witness_kind"] == "waveform_coi"
    assert w["source_receipt_id"] == falsified["receipt"]["receipt_id"]
    assert w["slice_bytes"] <= MAX_LENS_BYTES
    assert len(canonical_json_bytes(w["waveform_slice"])) <= MAX_LENS_BYTES
    assert w["waveform_slice"]["lens"] == "waveform_counterexample_slice"

    # 4. eqy RTL-to-gate mismatch -> REFUTED + waveform_coi witness <= 2048 bytes
    lec_fail = run_logos_sva_and_lec(
        CLEAN_PIPE_RTL,
        gate_netlist=BUGGY_GATE_NETLIST,
        spill_dir=tmp_path,
    )
    assert lec_fail["passed"] is False
    assert lec_fail["verdict"] == "REFUTED"
    assert lec_fail["error_code"] == "EQY_LEC_MISMATCH"
    assert lec_fail["eqy_lec_status"] == "REFUTED"
    assert lec_fail["envelope"] is None
    lec_w = lec_fail["witness"]
    assert lec_w is not None
    assert lec_w["schema"] == LOGOS_WITNESS_SCHEMA
    assert lec_w["witness_kind"] == "waveform_coi"
    assert lec_w["slice_bytes"] <= MAX_LENS_BYTES
    assert len(canonical_json_bytes(lec_w["waveform_slice"])) <= MAX_LENS_BYTES


# ---------------------------------------------------------------------------
# LOGOS-234: Clingo ASP PCB Power-Tree Bridge
# ---------------------------------------------------------------------------


def test_logos_234_clingo_pcb_power_tree_sat_cycle_and_io_unsat_core():
    # 1. Valid power tree -> OPTIMAL_SAT + solved topological power-up sequence + ASP query
    valid_tree = {
        "name": "carrier_rev_a",
        "rails": [
            {"id": "VIN_5V", "voltage_v": 5.0, "max_current_ma": 3000, "load_current_ma": 100},
            {
                "id": "VDD_3V3",
                "voltage_v": 3.3,
                "parent": "VIN_5V",
                "max_current_ma": 1500,
                "load_current_ma": 350,
            },
            {
                "id": "VDD_1V8",
                "voltage_v": 1.8,
                "parent": "VDD_3V3",
                "max_current_ma": 800,
                "load_current_ma": 220,
            },
        ],
        "io_crossings": [
            {
                "net": "SPI_MOSI",
                "src_rail": "VDD_3V3",
                "dst_rail": "VDD_1V8",
                "level_shifter": True,
            }
        ],
    }
    lowered = lower_pcb_power_tree_to_clingo_asp(valid_tree)
    assert 'rail("VDD_3V3")' in lowered["asp_program"]
    assert 'must_precede("VIN_5V", "VDD_3V3")' in lowered["asp_program"]

    sat = verify_pcb_power_tree_via_logos(valid_tree)
    assert sat["passed"] is True
    assert sat["status"] == "OPTIMAL_SAT"
    assert sat["receipt"]["schema"] == LOGOS_RECEIPT_SCHEMA
    assert sat["receipt"]["verdict"] == "OPTIMAL_SAT"
    assert "clingo-5.7" in sat["receipt"]["solver_digests"]
    assert sat["witness"] is None
    assert sat["power_up_sequence"] == [
        {"stage": 1, "rails": ["VIN_5V"]},
        {"stage": 2, "rails": ["VDD_3V3"]},
        {"stage": 3, "rails": ["VDD_1V8"]},
    ]

    # 2. Cyclic rail dependency -> UNSAT + logos.witness-v1 (unsat_core)
    cyclic_tree = {
        "name": "cyclic_board",
        "rails": [
            {"id": "VDD_3V3", "voltage_v": 3.3},
            {"id": "VDD_1V8", "voltage_v": 1.8},
            {"id": "VDD_1V2", "voltage_v": 1.2},
        ],
        "sequencing_rules": [
            {"before": "VDD_3V3", "after": "VDD_1V8", "strict": True},
            {"before": "VDD_1V8", "after": "VDD_1V2", "strict": True},
            {"before": "VDD_1V2", "after": "VDD_3V3", "strict": True},
        ],
    }
    cyc = verify_pcb_power_tree_via_logos(cyclic_tree)
    assert cyc["passed"] is False
    assert cyc["status"] == "UNSAT"
    assert cyc["error_code"] == "PCB_POWER_TREE_CYCLE"
    assert cyc["receipt"]["verdict"] == "UNSAT"
    assert cyc["witness"] is not None
    assert cyc["witness"]["schema"] == LOGOS_WITNESS_SCHEMA
    assert cyc["witness"]["witness_kind"] == "unsat_core"
    assert len(cyc["witness"]["dependency_cycle"]) == 4
    assert any("must_precede(" in atom for atom in cyc["witness"]["unsat_core_atoms"])

    # 3. Unshifted 3.3V -> 1.8V IO crossing -> UNSAT + logos.witness-v1 (unsat_core)
    io_mismatch_tree = {
        "name": "unshifted_io_board",
        "rails": [
            {"id": "VDD_3V3", "voltage_v": 3.3},
            {"id": "VDD_1V8", "voltage_v": 1.8, "parent": "VDD_3V3"},
        ],
        "io_crossings": [
            {
                "net": "UART_TX_3V3_TO_1V8",
                "src_rail": "VDD_3V3",
                "dst_rail": "VDD_1V8",
                "level_shifter": False,
            }
        ],
    }
    io_bad = verify_pcb_power_tree_via_logos(io_mismatch_tree)
    assert io_bad["passed"] is False
    assert io_bad["status"] == "UNSAT"
    assert io_bad["error_code"] == "PCB_IO_VOLTAGE_MISMATCH"
    assert io_bad["witness"]["schema"] == LOGOS_WITNESS_SCHEMA
    assert io_bad["witness"]["witness_kind"] == "unsat_core"
    assert io_bad["witness"]["io_violations"][0]["kind"] == "overvoltage_unshifted"
    assert any(
        "UART_TX_3V3_TO_1V8" in atom and "3.3V->1.8V" in atom
        for atom in io_bad["witness"]["unsat_core_atoms"]
    )

    # 4. Current budget overload -> UNSAT + unsat_core
    overloaded_tree = {
        "name": "overloaded_vrm",
        "rails": [
            {"id": "VDD_3V3", "voltage_v": 3.3, "max_current_ma": 500, "load_current_ma": 300},
            {
                "id": "VDD_1V8",
                "voltage_v": 1.8,
                "parent": "VDD_3V3",
                "max_current_ma": 400,
                "load_current_ma": 350,
            },
        ],
    }
    ov = verify_pcb_power_tree_via_logos(overloaded_tree)
    assert ov["passed"] is False
    assert ov["error_code"] == "PCB_CURRENT_BUDGET_EXCEEDED"
    assert any("current_overload(VDD_3V3" in a for a in ov["witness"]["unsat_core_atoms"])

    # 5. Injectable :8300 transport
    def fake_clingo_transport(op: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert op == "verify_pcb_power_tree"
        assert "asp_program" in payload
        return {
            "result": {
                "sequencing_satisfiable": True,
                "dependency_cycle": [],
                "io_violations": [],
                "current_violations": [],
                "sequencing_violations": [],
                "power_up_sequence": [{"stage": 1, "rails": ["VIN_5V"]}],
            }
        }

    via_tx = verify_pcb_power_tree_via_logos(valid_tree, transport=fake_clingo_transport)
    assert via_tx["passed"] is True
    assert via_tx["execution_mode"] == "logos_transport"


# ---------------------------------------------------------------------------
# LOGOS-236: Folded Glossa emit-rdl Bridge
# ---------------------------------------------------------------------------


def test_logos_236_glossa_emit_rdl_proof_gate_sha_parity_and_sab_hw_03(tmp_path: Path):
    rdl_path = tmp_path / "registers.rdl"
    rdl_path.write_text(SAMPLE_RDL, encoding="utf-8")

    # 1. Pre-emit proof gate refuses missing, vacuous, or unsound-axiom proof receipts
    no_proof = emit_rdl_via_logos_glossa(rdl_path, out_dir=tmp_path / "blocked_none")
    assert no_proof["passed"] is False
    assert no_proof["error_code"] == "PRE_EMIT_PROOF_GATE_REQUIRED"
    assert no_proof["written_files"] == {}

    vacuous_proof = run_logos_sva_and_lec(VACUOUS_RESET_RTL)["receipt"]
    vac_blocked = emit_rdl_via_logos_glossa(
        rdl_path,
        out_dir=tmp_path / "blocked_vac",
        proof_receipt=vacuous_proof,
    )
    assert vac_blocked["passed"] is False
    assert vac_blocked["error_code"] == "VACUOUS_SPEC_ERROR"
    assert vac_blocked["receipt"]["verdict"] == "VACUOUS_SPEC_ERROR"

    unsound_receipt = {
        "schema": LOGOS_RECEIPT_SCHEMA,
        "receipt_id": "rcpt_logos_bad_axiom",
        "verdict": "PROVEN_UNBOUNDED",
        "cover_obligations_satisfied": 2,
        "lean_axioms_used": ["propext", "fast_unchecked_axiom"],
    }
    ax_blocked = emit_rdl_via_logos_glossa(rdl_path, proof_receipt=unsound_receipt)
    assert ax_blocked["passed"] is False
    assert ax_blocked["error_code"] == "UNSOUND_AXIOM_ERROR"

    # 2. Passing Plane 3 SVA/LEC proof unlocks emit-rdl with matching systemrdl_sha256 & 0 drift
    passing_proof = run_logos_sva_and_lec(CLEAN_PIPE_RTL)["receipt"]
    out_dir = tmp_path / "glossa_emitted"
    emitted = emit_rdl_via_logos_glossa(
        rdl_path,
        out_dir=out_dir,
        proof_receipt=passing_proof,
    )
    assert emitted["passed"] is True
    assert emitted["status"] == "EMITTED"
    assert emitted["error_code"] is None
    assert emitted["receipt"]["schema"] == LOGOS_RECEIPT_SCHEMA
    assert emitted["receipt"]["verdict"] == "PROVEN_UNBOUNDED"

    sha = emitted["systemrdl_sha256"]
    assert sha.startswith("sha256:")
    sv_file = Path(emitted["written_files"]["sv"])
    c_file = Path(emitted["written_files"]["c"])
    rs_file = Path(emitted["written_files"]["rust"])
    assert sv_file.is_file() and c_file.is_file() and rs_file.is_file()
    assert sha in sv_file.read_text(encoding="utf-8")
    assert sha in c_file.read_text(encoding="utf-8")
    assert sha in rs_file.read_text(encoding="utf-8")
    assert verify_mmio_header_drift(rdl_path, c_file).passed is True
    assert verify_mmio_header_drift(rdl_path, rs_file).passed is True

    # 3. SAB-HW-03: Drifted firmware header (or tampered Glossa transport) fails closed!
    drifted_rs = tmp_path / "drifted_crypto_dma_regs.rs"
    drifted_rs.write_text(
        rs_file.read_text(encoding="utf-8").replace(
            "pub const DMA_PTR_OFFSET: usize = 0x0008;",
            "pub const DMA_PTR_OFFSET: usize = 0x0010;",
        ),
        encoding="utf-8",
    )
    drifted = emit_rdl_via_logos_glossa(
        rdl_path,
        proof_receipt=passing_proof,
        existing_headers={"rust_pac": drifted_rs},
    )
    assert drifted["passed"] is False
    assert drifted["error_code"] == "MMIO_OFFSET_DRIFT"
    assert drifted["receipt"]["verdict"] == "REFUTED"
    assert drifted["witness"]["schema"] == LOGOS_WITNESS_SCHEMA


# ---------------------------------------------------------------------------
# MCP Tool: logos_hw_verify in EDA_LENS_TOOLS (legacy TOOLS untouched)
# ---------------------------------------------------------------------------


def test_logos_hw_verify_mcp_tool_in_eda_lens_tools(tmp_path: Path):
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
    assert "logos_hw_verify" in EDA_LENS_TOOLS

    projects = tmp_path / "projects"
    init_project(projects / "soc", "soc")
    soc_dir = projects / "soc"
    (soc_dir / "pipe.sv").write_text(CLEAN_PIPE_RTL, encoding="utf-8")
    (soc_dir / "pipe_gate.sv").write_text(EQUIVALENT_GATE_NETLIST, encoding="utf-8")
    (soc_dir / "vacuous.sv").write_text(VACUOUS_RESET_RTL, encoding="utf-8")
    (soc_dir / "registers.rdl").write_text(SAMPLE_RDL, encoding="utf-8")
    (soc_dir / "power_tree.json").write_text(
        json.dumps(
            {
                "name": "soc_board",
                "rails": [
                    {"id": "VDD_3V3", "voltage_v": 3.3},
                    {"id": "VDD_1V8", "voltage_v": 1.8, "parent": "VDD_3V3"},
                ],
                "io_crossings": [
                    {
                        "net": "SPI_CLK",
                        "src_rail": "VDD_3V3",
                        "dst_rail": "VDD_1V8",
                        "level_shifter": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    passing_receipt = run_logos_sva_and_lec(CLEAN_PIPE_RTL)["receipt"]
    (soc_dir / "proof_receipt.json").write_text(
        json.dumps(passing_receipt),
        encoding="utf-8",
    )

    store = Store(projects, tmp_path / "state")
    tool = EDA_LENS_TOOLS["logos_hw_verify"]

    # Mode 1: hw_security
    hw_ans = tool.run(store, "soc", "hw_security", "pipe.sv")
    assert len(canonical_json_bytes(hw_ans)) <= MAX_LENS_BYTES
    assert hw_ans["status"] == "PASS"
    assert hw_ans["schema"] == LOGOS_ARCH_VERDICT_SCHEMA

    # Mode 2: sva_lec (pass + vacuous fail)
    sva_ans = tool.run(store, "soc", "sva_lec", "pipe.sv", gate_netlist_path="pipe_gate.sv")
    assert len(canonical_json_bytes(sva_ans)) <= MAX_LENS_BYTES
    assert sva_ans["status"] == "PASS"
    assert sva_ans["eqy_lec_status"] == "PASSED"
    assert sva_ans["envelope_schema"] == LOGOS_ENVELOPE_SCHEMA

    vac_ans = tool.run(store, "soc", "sva_lec", "vacuous.sv")
    assert len(canonical_json_bytes(vac_ans)) <= MAX_LENS_BYTES
    assert vac_ans["status"] == "FAIL"
    assert vac_ans["error_code"] == "VACUOUS_SPEC_ERROR"

    # Mode 3: pcb_power_tree (catches unshifted 3.3V -> 1.8V)
    pcb_ans = tool.run(store, "soc", "pcb_power_tree", "power_tree.json")
    assert len(canonical_json_bytes(pcb_ans)) <= MAX_LENS_BYTES
    assert pcb_ans["status"] == "FAIL"
    assert pcb_ans["witness_kind"] == "unsat_core"

    # Mode 4: emit_rdl (with passing proof receipt)
    rdl_ans = tool.run(
        store, "soc", "emit_rdl", "registers.rdl", proof_receipt_path="proof_receipt.json"
    )
    assert len(canonical_json_bytes(rdl_ans)) <= MAX_LENS_BYTES
    assert rdl_ans["status"] == "PASS"
    assert rdl_ans["systemrdl_sha256"].startswith("sha256:")
    assert rdl_ans["items"] == ["c", "rust", "sv"]
