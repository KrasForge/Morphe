"""The advanced checks together on one design: the reference node, real KiCad, the real verifier."""

import re
import shutil
import sys
from pathlib import Path

import pytest

from morphe.agents.change_plan import ChangePlan
from morphe.kicad.mcp import StdioTransport
from morphe.kicad.netlist import read_netlist
from morphe.kicad.snapshot import capture
from morphe.kicad.visual import ViewSet, render_board
from morphe.kicad.visual_review import VisualReview
from morphe.kicad.workflow import mutate_verify
from morphe.models.provenance import file_digest

NODE = Path(__file__).resolve().parents[1] / "examples/reference-node"
BOARD, SHEET = Path("node.kicad_pcb"), Path("node.kicad_sch")
EVIDENCE = {
    "document": "SYNTHETIC-FPGA16",
    "manufacturer": "Morphe test fixture",
    "revision": "1",
    "section": "1",
    "extracted_constraint": "Test fixture, no real device",
    "source_location": "datasheets/synthetic-fpga16.md",
}
pytestmark = pytest.mark.integration


@pytest.fixture
def node(tmp_path):
    if not shutil.which("kicad-cli"):
        pytest.skip("KiCad CLI unavailable")
    root = tmp_path / "node"
    shutil.copytree(NODE, root, ignore=shutil.ignore_patterns("build", "*.kicad_prl"))
    return root


def status(report) -> dict[str, str]:
    return {r.check_id: r.status.value for r in report.results}


def test_a_planned_change_is_followed_from_the_plan_to_the_images(node, tmp_path):
    """C1 is moved onto C2: allowed by the plan, found by DRC, and only then a fault in an image."""
    before = capture(node, (BOARD, SHEET), "A")
    plan = ChangePlan(
        id="C1-move",
        input_digest=before.identity.digest,
        rationale="Bring C1 closer to U2",
        affected_objects=("C1",),
        operations=("move C1",),
        expected_effects=("shorter supply path",),
        risks=("overlap",),
        verification_checks=("pcb.drc",),
        rollback_strategy="Restore the snapshot",
        rollback_artifacts=("snapshot.json",),
    )

    def move():
        parts = (node / BOARD).read_text().split("\n\t(footprint ")
        index = next(i for i, p in enumerate(parts) if '"Reference" "C1"' in p)
        parts[index], count = re.subn(r"\(at 25 9\b", "(at 34 9", parts[index], count=1)
        assert count == 1
        (node / BOARD).write_text("\n\t(footprint ".join(parts))

    holes = {f"H{n}": "A hole has no body" for n in range(1, 5)}
    old = render_board(node / BOARD, tmp_path / "old", exemptions=holes)
    assert old.exit_code == 0
    changed = mutate_verify(node, (BOARD, SHEET), "A", move, tmp_path / "checks", plan=plan)
    found = status(changed.verification)
    assert found["change.scope"] == found["change.sensitive"] == "PASS"
    assert changed.prior_evidence_invalidated
    drc = next(
        r
        for r in changed.verification.results
        if r.status == "FAIL" and "courtyard" in f"{r.check_id} {r.message}".lower()
    )
    with pytest.raises(ValueError, match="stale"):
        plan.authorize(changed.after.identity.digest)

    assert render_board(node / BOARD, tmp_path / "new", exemptions=holes).exit_code == 0
    described = tmp_path / "new/views.json"
    views = ViewSet.model_validate_json(described.read_text())
    assert views.board_sha256 == file_digest(node / BOARD)

    def review(*corroboration):
        observation = {
            "category": "overlap",
            "seen": "fault",
            "views": ("top",),
            "affected_objects": ("C1", "C2"),
            "description": "C1 stands on C2",
            "corroboration": corroboration,
        }
        return VisualReview.model_validate(
            {
                "views_sha256": file_digest(described),
                "reviewer": "Test",
                "observations": (observation,),
            }
        )

    confirmed = {"check_id": drc.check_id, "status": drc.status.value, "detail": drc.message}
    digest = file_digest(described)
    assert status(review().audit(views, digest))["visual.review.overlap"] == "WARN"
    assert status(review(confirmed).audit(views, digest))["visual.review.overlap"] == "FAIL"
    # A review of these images says nothing about the board before the change.
    earlier = file_digest(tmp_path / "old/views.json")
    assert set(status(review().audit(views, earlier)).values()) == {"ERROR"}


def test_the_verifier_checks_one_design_with_shared_rules(node, tmp_path):
    """Pin plan, boot wiring, sequencing, decoupling, clock and audio in one server session."""
    import json

    netlist = read_netlist(node / SHEET, tmp_path / "node.net").model_dump(mode="json")
    pins = netlist["components"]["U1"]["pins"]
    banks = json.loads((node / "fpga/device.json").read_text())
    device = {
        "banks": banks,
        "pins": {p: {"role": "io", "evidence": EVIDENCE} for p in banks["pin_banks"]},
        "boot_interfaces": ["SPI"],
        "required_configuration_pins": {},
        "required_boot_straps": {"SPI": {}},
        "evidence": EVIDENCE,
    }
    plan = {"fpga": {"part": banks["part"], "package": banks["package"], "banks": {}}}
    for pin, bank in banks["pin_banks"].items():
        signals = plan["fpga"]["banks"].setdefault(bank, {"voltage": 3.3, "signals": []})["signals"]
        if not pins[pin].startswith("unconnected-"):
            signals.append(
                {
                    "name": pins[pin].strip("/"),
                    "pin": pin,
                    "io_standard": "LVCMOS33",
                    "required_voltage_v": 3.3,
                }
            )
    assert sum(len(b["signals"]) for b in plan["fpga"]["banks"].values()) == 4
    boot = {
        "plan": {
            "part": banks["part"],
            "package": banks["package"],
            "interface": "SPI",
            "boot_mpn": "TEST-FLASH",
            "compatible_boot_mpns": ["TEST-FLASH"],
            "flash_supply_v": 3.3,
            "bank_supply_v": 3.3,
            "required_straps": {},
            "actual_straps": {},
            "pull_resistors": {},
            "evidence": EVIDENCE,
        },
        "device": device,
        "rules": {
            "interface": "SPI",
            "flash": {
                "mpn": "TEST-FLASH",
                "supply_pins": ["8"],
                "ground_pins": ["4"],
                "minimum_supply_v": 2.7,
                "maximum_supply_v": 3.6,
                "evidence": EVIDENCE,
            },
            "configuration_supply_pins": ["1"],
            "links": [{"function": "CS", "fpga_pin": "5", "flash_pin": "1", "evidence": EVIDENCE}],
        },
        "pin_plan": plan,
        "netlist": netlist,
        "rails": {"+3V3": 3.3, "GND": 0},
        "fpga": "U1",
        "flash": "U9",
    }
    capacitor = {
        "reference": "C1",
        "rail": "+3V3",
        "local_to": "U1",
        "effective_f": 1e-7,
        "evidence": EVIDENCE,
    }
    rule = {
        "component": "U1",
        "power_pin": "1",
        "rail": "+3V3",
        "minimum_effective_f": 1e-7,
        "maximum_distance_mm": 3,
        "evidence": EVIDENCE,
    }
    order = {
        "id": "one-rail",
        "direction": "up",
        "rail": "+3V3",
        "maximum_ms": 5,
        "evidence": EVIDENCE,
    }
    stage = {
        "id": "buffer",
        "gain_db": 0,
        "input_maximum_vrms": 1,
        "output_maximum_vrms": 1,
        "input_impedance_ohm": 1e4,
        "output_impedance_ohm": 100,
        "input_mode": "unbalanced",
        "output_mode": "unbalanced",
        "coupling": "dc",
        "filtering": "none",
        "evidence": EVIDENCE,
    }
    with StdioTransport((sys.executable, "-B", "-m", "morphe.verifier")) as server:

        def check(name, arguments):
            reply = server.request("tools/call", {"name": name, "arguments": arguments})
            found = {r["check_id"]: r["status"] for r in reply["structuredContent"]["results"]}
            return set(found.values()), reply.get("isError", False)

        assert check("check_fpga_pin_plan", {"plan": plan, "rules": device}) == ({"PASS"}, False)
        other = json.loads(json.dumps(plan).replace("LVCMOS33", "LVCMOS18"))
        assert "FAIL" in check("check_fpga_pin_plan", {"plan": other, "rules": device})[0]
        # The node has no boot flash: the real netlist is read, and nothing passes.
        assert check("check_fpga_boot_wiring", boot) == ({"ERROR"}, True)
        # Each value that nobody measured stays open.
        sequencing = {"rules": {"rails": ["+3V3"], "ramps": [order]}, "observation_source": "none"}
        assert "SKIP" in check("check_power_sequencing", sequencing)[0]
        references = sorted(netlist["components"])
        decoupling = {"rules": [rule], "capacitors": [capacitor], "references": references}
        assert check("check_decoupling", decoupling) == ({"SKIP"}, False)
        decoupling["capacitors"] = [capacitor | {"distance_mm": 2}]
        assert check("check_decoupling", decoupling) == ({"PASS"}, False)
        chain = {
            "nominal_input_vrms": 0.1,
            "maximum_input_vrms": 2,
            "required_headroom_db": 3,
            "stages": [stage],
            "level_convention": "RMS",
        }
        assert {"FAIL", "SKIP"} <= check("check_audio_signal_chain", chain)[0]
