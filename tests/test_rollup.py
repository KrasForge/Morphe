import hashlib
import zlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.bom.ratings import Cited, Derating, Ratings, extract_pdf_text
from morphe.bom.rollup import audit, check_pins, derate
from morphe.kicad.netlist import Component, Netlist
from morphe.project import Project

NODE = Path(__file__).parents[1] / "examples/reference-node"
RAILS = {"VCC": 5.0, "GND": 0.0}


def cited(value, **more):
    return {
        "value": value,
        "document": "d",
        "section": "1",
        "quote": f"up to {value} units",
        **more,
    }


def ratings(use, **component):
    text = "up to 10 units, up to 85 units, up to 1 units, up to 100 units"
    document = {
        "id": "d",
        "components": ["X"],
        "manufacturer": "M",
        "title": "T",
        "revision": "1",
        "local_path": "d.md",
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    entry = {"mpn": "X", "voltage_v": cited(10), "temperature_c": cited(85), **component}
    derating = {
        "voltage": cited(0.5),
        "power": cited(0.5),
        "temperature_margin_c": cited(10),
        "ambient_c": 40,
    }
    return Ratings.model_validate(
        {
            "derating": derating,
            "document": [document],
            "component": [entry],
            "use": {"C1": {"basis": "test", **use}},
        }
    )


def netlist(*nets, marks=()):
    return Netlist(
        components={
            "C1": Component(
                value="v",
                fields={"MPN": "X"},
                pins={str(i): n for i, n in enumerate(nets)},
                marks=marks,
            ),
            "J1": Component(
                value="v", pins={str(i): n for i, n in enumerate(nets)}, marks={"exclude_from_bom"}
            ),
        }
    )


@pytest.mark.parametrize(
    "nets, use, component, message",
    [
        (("VCC", "GND"), {"power_w": 0}, {}, None),
        (("VCC", "SIG"), {"power_w": 0}, {}, "nets without a known voltage"),
        (("VCC", "SIG"), {"power_w": 0, "voltage_v": 5}, {}, None),
        (("VCC", "GND"), {"power_w": 0, "voltage_v": 5.1}, {}, "sees 5.1 V, 5 V allowed"),
        (("VCC", "GND"), {"power_w": 1}, {}, "no cited power or theta_ja"),
        (("VCC", "GND"), {"power_w": 0.6}, {"power_w": cited(1)}, "0.6 W, 0.5 W allowed"),
        (("VCC", "GND"), {"power_w": 0.3}, {"theta_ja_c_per_w": cited(100)}, None),
        (("VCC", "GND"), {"power_w": 0.4}, {"theta_ja_c_per_w": cited(100)}, "sees 80 degrees"),
        (("VCC", "GND"), {"power_w": 0}, {"mpn": "Y"}, "no cited rating"),
    ],
)
def test_derating(nets, use, component, message):
    result, limits = derate(netlist(*nets), ratings(use, **component), RAILS)
    if message is None:
        assert result.status == "PASS", result.message
        assert limits["C1"][0].allowed == 5
    else:
        assert result.status == "FAIL" and message in result.message, result.message


def test_a_claim_cannot_hide_what_the_rails_show():
    result, _ = derate(
        netlist("VCC", "GND", "SIG"), ratings({"power_w": 0, "voltage_v": 1}), {"VCC": 9, "GND": 0}
    )
    assert result.status == "FAIL" and "sees 9 V" in result.message


def test_what_is_not_fitted_needs_no_rating():
    result, _ = derate(netlist("VCC", "GND", marks={"dnp"}), ratings({"power_w": 0}), RAILS)
    assert result.status == "PASS"


@pytest.mark.parametrize(
    "change",
    [
        {"quote": "up to 100 units"},
        {"quote": "up to 1010 units"},
        {"quote": "ten units"},
        {"section": None},
        {"document": ""},
    ],
)
def test_a_citation_has_to_state_the_value(change):
    Cited.model_validate(cited(10))
    with pytest.raises(ValidationError):
        Cited.model_validate(cited(10, **change))


def test_ratings_need_a_document(tmp_path):
    (tmp_path / "r.toml").write_text(
        '[[material]]\nname = "x"\n'
        'yield_mpa = { value = 4, document = "no", section = "1", quote = "4 MPa" }\n'
    )
    with pytest.raises(ValueError, match="unknown document"):
        Ratings.load(tmp_path, "r.toml")


def test_a_material_without_ratings_file_fails():
    project = Project.load(NODE)
    project = project.model_copy(update={"ratings": None, "board": None})
    results, bom = audit(project, NODE, None)
    assert [r.check_id for r in results if r.status == "FAIL"] == ["bom.materials"]
    assert [line.quantity for line in bom.lines] == [1, 1, 4]


def test_pads_without_a_pin_have_to_be_named():
    board = '(kicad_pcb (footprint "F" (property "Reference" "J1") (pad "1") (pad "MP") (pad "")))'
    pins = Netlist(components={"J1": Component(value="v", pins={"1": "GND"})})
    assert "pads without a partner: MP" in check_pins(pins, board, {}).message
    assert check_pins(pins, board, {"J1": ("MP",)}).status == "PASS"


def _minimal_pdf(lines: str | list[str], *, compress: bool = False) -> bytes:
    """Constructs a minimal, valid single-page PDF 1.4 containing `lines`."""
    rows = [lines] if isinstance(lines, str) else list(lines)
    commands = ["BT /F1 10 Tf 72 720 Td 14 TL"]
    for index, line in enumerate(rows):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        commands.append(f"({escaped}) Tj" if index == 0 else f"T* ({escaped}) Tj")
    commands.append("ET\n")
    raw_stream = "\n".join(commands).encode("latin-1")
    if compress:
        payload = zlib.compress(raw_stream)
        stream_dict = f"<< /Length {len(payload)} /Filter /FlateDecode >>"
    else:
        payload = raw_stream
        stream_dict = f"<< /Length {len(payload)} >>"

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n{stream_dict}\nstream\n".encode("ascii")
            + payload
            + b"\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
        .encode("ascii")
    )
    return bytes(out)


@pytest.mark.parametrize("compress", [False, True])
@pytest.mark.parametrize("use_fallback", [False, True])
def test_pdf_datasheet_quote_verification(tmp_path, monkeypatch, compress, use_fallback):
    if use_fallback:
        monkeypatch.setattr("morphe.bom.ratings.shutil.which", lambda _: None)
    pdf_bytes = _minimal_pdf(
        [
            "SYNTHETIC-CAP: rated 16 V, temperature up to 105 C",
            "Policy: voltage derating 0.8, power derating 0.5, thermal margin 15 C",
        ],
        compress=compress,
    )
    pdf_path = tmp_path / "sheet.pdf"
    pdf_path.write_bytes(pdf_bytes)
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    assert "rated 16 V" in extract_pdf_text(pdf_path)

    toml_base = f"""[derating]
voltage = {{ value = 0.8, document = "ds", page = "1", quote = "voltage derating 0.8" }}
power = {{ value = 0.5, document = "ds", page = "1", quote = "power derating 0.5" }}
temperature_margin_c = {{ value = 15, document = "ds", page = "1", quote = "thermal margin 15 C" }}
ambient_c = 40

[[document]]
id = "ds"
title = "PDF Datasheet"
components = ["SYNTHETIC-CAP"]
manufacturer = "Test"
revision = "1"
local_path = "sheet.pdf"
sha256 = "{digest}"

[[component]]
mpn = "SYNTHETIC-CAP"
voltage_v = {{ value = 16, document = "ds", page = "1", quote = "rated 16 V" }}
temperature_c = {{ value = 105, document = "ds", page = "1", quote = "up to 105 C" }}
"""
    (tmp_path / "ratings.toml").write_text(toml_base, encoding="utf-8")
    loaded = Ratings.load(tmp_path, "ratings.toml")
    assert loaded.components[0].voltage_v.value == 16
    assert loaded.derating.voltage.value == 0.8

    # Fabricated quote in PDF must fail even though the PDF SHA-256 matches!
    bad = toml_base.replace('quote = "rated 16 V"', 'quote = "fabricated 16 V limit"')
    (tmp_path / "ratings.toml").write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match="does not say"):
        Ratings.load(tmp_path, "ratings.toml")


def test_scanned_empty_pdf_fails_closed(tmp_path):
    empty_pdf = _minimal_pdf("", compress=False)
    (tmp_path / "scan.pdf").write_bytes(empty_pdf)
    digest = hashlib.sha256(empty_pdf).hexdigest()
    (tmp_path / "ratings.toml").write_text(
        f"""[[document]]
id = "ds"
title = "Scanned PDF"
components = ["X"]
manufacturer = "Test"
revision = "1"
local_path = "scan.pdf"
sha256 = "{digest}"

[[material]]
name = "M"
yield_mpa = {{ value = 40, document = "ds", page = "1", quote = "yield 40 MPa" }}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no extractable text"):
        Ratings.load(tmp_path, "ratings.toml")


@pytest.mark.parametrize(
    "field, bare",
    [
        ("voltage", 0.8),
        ("power", 0.5),
        ("temperature_margin_c", 10),
    ],
)
def test_bare_derating_constants_are_refused(field, bare):
    valid = {
        "voltage": cited(0.8),
        "power": cited(0.5),
        "temperature_margin_c": cited(10),
        "ambient_c": 40,
    }
    Derating.model_validate(valid)
    with pytest.raises(ValidationError, match="bare value"):
        Derating.model_validate({**valid, field: bare})


@pytest.mark.parametrize(
    "field, bad_value",
    [
        ("voltage", 1.5),
        ("voltage", 0.0),
        ("power", 1.2),
        ("temperature_margin_c", -5),
    ],
)
def test_out_of_range_derating_constants_are_refused(field, bad_value):
    valid = {
        "voltage": cited(0.8),
        "power": cited(0.5),
        "temperature_margin_c": cited(10),
        "ambient_c": 40,
    }
    with pytest.raises(ValidationError, match="derating"):
        Derating.model_validate({**valid, field: cited(bad_value)})
