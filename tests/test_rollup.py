import hashlib
import json
import zlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from morphe.bom.ratings import (
    Cited,
    Derating,
    PdfLocator,
    Ratings,
    extract_pdf_pages,
    extract_pdf_text,
)
from morphe.bom.rollup import audit, check_pins, derate
from morphe.datasheets.registry import Document, Registry, SourcedLimit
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


def _minimal_multipage_pdf(
    pages: list[list[str]],
    *,
    compress: bool = False,
    mediabox: tuple[int, int, int, int] = (0, 0, 612, 792),
) -> bytes:
    """Constructs a minimal, valid multi-page PDF 1.4 with one content stream per page."""
    # Object 1: Catalog, Object 2: Pages, Object 3: Font
    # For each page i: Page obj = 4 + 2*i, Contents obj = 5 + 2*i
    page_ids = [4 + 2 * i for i in range(len(pages))]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    box = " ".join(str(v) for v in mediabox)
    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>\nendobj\n".encode(
            "ascii"
        ),
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    for idx, rows in enumerate(pages):
        page_num = 4 + 2 * idx
        content_num = 5 + 2 * idx
        commands = ["BT /F1 10 Tf 72 720 Td 14 TL"]
        for row_idx, line in enumerate(rows):
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            commands.append(f"({escaped}) Tj" if row_idx == 0 else f"T* ({escaped}) Tj")
        commands.append("ET\n")
        raw_stream = "\n".join(commands).encode("latin-1")
        if compress:
            payload = zlib.compress(raw_stream)
            stream_dict = f"<< /Length {len(payload)} /Filter /FlateDecode >>"
        else:
            payload = raw_stream
            stream_dict = f"<< /Length {len(payload)} >>"
        objects.append(
            (
                f"{page_num} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [{box}] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_num} 0 R >>\nendobj\n"
            ).encode("ascii")
        )
        objects.append(
            f"{content_num} 0 obj\n{stream_dict}\nstream\n".encode("ascii")
            + payload
            + b"\nendstream\nendobj\n"
        )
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
def test_locator_v1_page_targeted_verification_and_sabotage(
    tmp_path, monkeypatch, compress, use_fallback
):
    if use_fallback:
        monkeypatch.setattr("morphe.bom.ratings.shutil.which", lambda _: None)
    pdf_bytes = _minimal_multipage_pdf(
        [
            ["Overview: SYNTHETIC-REG summary page only"],
            [
                "Absolute Maximum Ratings: input voltage up to 24 V",
                "Operating junction temperature up to 125 C",
            ],
        ],
        compress=compress,
    )
    pdf_path = tmp_path / "reg.pdf"
    pdf_path.write_bytes(pdf_bytes)
    digest = hashlib.sha256(pdf_bytes).hexdigest()

    pages = extract_pdf_pages(pdf_path)
    assert len(pages) == 2
    assert "summary page only" in pages[0]
    assert "input voltage up to 24 V" in pages[1]

    techne_locator = json.dumps(
        {
            "v": 1,
            "capture_id": "cap_datasheet_01",
            "capture_sha256": digest,
            "kind": "pdf_bbox",
            "page": 2,
            "bbox": [72.0, 680.0, 340.0, 730.0],
        }
    )

    temp_locator = (
        f'{{ page = 2, bbox = [72, 660, 340, 710], sha256 = "{digest}", '
        'text = "Operating junction temperature up to 125 C" }'
    )

    temp_entry = (
        '{ value = 125, document = "ds", quote = "temperature up to 125 C", '
        f'locator = {temp_locator} }}'
    )

    def write_ratings(voltage_entry: str) -> None:
        (tmp_path / "ratings.toml").write_text(
            f"""[[document]]
id = "ds"
title = "Regulator Datasheet"
components = ["SYNTHETIC-REG"]
manufacturer = "Test"
revision = "1"
local_path = "reg.pdf"
sha256 = "{digest}"

[[component]]
mpn = "SYNTHETIC-REG"
voltage_v = {voltage_entry}
temperature_c = {temp_entry}
""",
            encoding="utf-8",
        )

    # Valid techne.capture locator.v1 JSON string + inline TOML locator (without page/section).
    write_ratings(
        f"{{ value = 24, document = 'ds', quote = 'input voltage up to 24 V', "
        f"locator = '{techne_locator}' }}"
    )
    loaded = Ratings.load(tmp_path, "ratings.toml")
    assert loaded.components[0].voltage_v.locator is not None
    assert loaded.components[0].voltage_v.locator.page == 2
    assert loaded.components[0].voltage_v.locator.capture_id == "cap_datasheet_01"

    # Sabotage 1: Quote exists on page 2, but locator points to page 1 -> fail closed.
    wrong_page = techne_locator.replace('"page": 2', '"page": 1')
    write_ratings(
        f"{{ value = 24, document = 'ds', quote = 'input voltage up to 24 V', "
        f"locator = '{wrong_page}' }}"
    )
    with pytest.raises(ValueError, match="page 1 does not say"):
        Ratings.load(tmp_path, "ratings.toml")

    # Sabotage 2: Page out of bounds -> fail closed.
    oob_page = techne_locator.replace('"page": 2', '"page": 3')
    write_ratings(
        f"{{ value = 24, document = 'ds', quote = 'input voltage up to 24 V', "
        f"locator = '{oob_page}' }}"
    )
    with pytest.raises(ValueError, match="out of range"):
        Ratings.load(tmp_path, "ratings.toml")

    # Sabotage 3: Bounding box outside page MediaBox (612x792) -> fail closed.
    oob_bbox = techne_locator.replace("[72.0, 680.0, 340.0, 730.0]", "[72.0, 680.0, 700.0, 730.0]")
    write_ratings(
        f"{{ value = 24, document = 'ds', quote = 'input voltage up to 24 V', "
        f"locator = '{oob_bbox}' }}"
    )
    with pytest.raises(ValueError, match="outside page 2 MediaBox"):
        Ratings.load(tmp_path, "ratings.toml")

    # Sabotage 4: SHA-256 digest mismatch between locator and datasheet -> fail closed.
    wrong_hash = techne_locator.replace(digest, "0" * 64)
    write_ratings(
        f"{{ value = 24, document = 'ds', quote = 'input voltage up to 24 V', "
        f"locator = '{wrong_hash}' }}"
    )
    with pytest.raises(ValueError, match="does not match"):
        Ratings.load(tmp_path, "ratings.toml")

    # Sabotage 5: Fabricated locator.text not on page -> fail closed.
    write_ratings(
        f'{{ value = 24, document = "ds", quote = "input voltage up to 24 V", '
        f'locator = {{ page = 2, bbox = [72, 680, 340, 730], sha256 = "{digest}", '
        f'text = "input voltage up to 24 V (fabricated)" }} }}'
    )
    with pytest.raises(ValueError, match="does not contain locator text"):
        Ratings.load(tmp_path, "ratings.toml")


def test_locator_v1_rejects_non_pdf_and_malformed_models(tmp_path):
    md_text = "SYNTHETIC-CAP: rated 16 V, temperature up to 105 C"
    md_path = tmp_path / "sheet.md"
    md_path.write_text(md_text, encoding="utf-8")
    digest = hashlib.sha256(md_text.encode()).hexdigest()
    md_locator = f'{{ page = 1, bbox = [0, 0, 100, 100], sha256 = "{digest}" }}'
    (tmp_path / "ratings.toml").write_text(
        f"""[[document]]
id = "ds"
title = "Markdown Sheet"
components = ["X"]
manufacturer = "Test"
revision = "1"
local_path = "sheet.md"
sha256 = "{digest}"

[[material]]
name = "M"
yield_mpa = {{ value = 16, document = "ds", quote = "rated 16 V", locator = {md_locator} }}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="requires a PDF document"):
        Ratings.load(tmp_path, "ratings.toml")

    for bad in (
        {"page": 1, "bbox": [10, 10, 10, 20], "sha256": digest},  # zero width
        {"page": 0, "bbox": [0, 0, 10, 10], "sha256": digest},  # 0-based page
        {"page": True, "bbox": [0, 0, 10, 10], "sha256": digest},  # bool page
        {"page": 1, "bbox": [0, 0, 10, 10]},  # missing digest
        {"page": 1, "bbox": [0, 0, 10, 10], "sha256": digest, "capture_sha256": "f" * 64},
        {"page": 1, "bbox": [0, 0, 10, 10], "sha256": digest, "extra": 1},
    ):
        with pytest.raises(ValidationError):
            PdfLocator.model_validate(bad)

    # Conflicting citation page vs locator page fails validation.
    with pytest.raises(ValidationError, match="does not match locator page"):
        Cited.model_validate(
            {
                "value": 16,
                "document": "ds",
                "page": "1",
                "quote": "rated 16 V",
                "locator": {"page": 2, "bbox": [0, 0, 10, 10], "sha256": digest},
            }
        )


def test_sourced_limit_verifies_locator_v1_against_pdf(tmp_path):
    pdf_bytes = _minimal_multipage_pdf(
        [
            ["Cover page"],
            ["Supply maximum 3.6 V across temperature"],
        ],
        compress=True,
    )
    pdf_path = tmp_path / "rules.pdf"
    pdf_path.write_bytes(pdf_bytes)
    digest = hashlib.sha256(pdf_bytes).hexdigest()

    registry = Registry(tmp_path)
    registry.register(
        Document(
            id="pdf-v1",
            components=("U1",),
            manufacturer="Fixture",
            title="PDF Rules",
            revision="1",
            local_path="rules.pdf",
            sha256=digest,
        )
    )
    evidence = registry.citation("pdf-v1", constraint="Supply maximum 3.6 V", page="2")
    good_locator = {
        "v": 1,
        "capture_id": "cap_pdf_v1",
        "capture_sha256": digest,
        "kind": "pdf_bbox",
        "page": 2,
        "bbox": [72.0, 680.0, 320.0, 730.0],
    }
    limit = SourcedLimit(
        id="supply",
        maximum=3.6,
        unit="V",
        applicability="PDF locator fixture",
        evidence=evidence,
        locator=json.dumps(good_locator),
    )
    assert limit.check(3.3, "V", registry).status == "PASS"
    assert limit.check(4.0, "V", registry).status == "FAIL"

    # Sabotage: locator points to page 1 where the quote does not appear -> ERROR.
    wrong_page_evidence = registry.citation("pdf-v1", constraint="Supply maximum 3.6 V", page="1")
    bad_page_limit = SourcedLimit(
        id="supply",
        maximum=3.6,
        unit="V",
        applicability="Wrong page",
        evidence=wrong_page_evidence,
        locator={**good_locator, "page": 1},
    )
    res = bad_page_limit.check(3.3, "V", registry)
    assert res.status == "ERROR" and "page 1 does not say" in res.message

    # Sabotage: locator digest disagrees with evidence digest -> ValidationError.
    with pytest.raises(ValidationError, match="does not match evidence sha256"):
        SourcedLimit(
            id="supply",
            maximum=3.6,
            unit="V",
            applicability="Wrong hash",
            evidence=evidence,
            locator={**good_locator, "capture_sha256": "a" * 64},
        )
