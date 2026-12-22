"""What other programs read: colliders, the receipt and the release card."""

import json
import re
import shutil
import struct
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from morphe.card import bom_changes, compare, make_card
from morphe.cli import main
from morphe.project import MANIFEST, Project
from morphe.receipt import Receipt, check_files, sign, verify

FIXTURE = Path(__file__).parent / "fixtures/fea"
ANCHOR = """
[[anchor]]
name = "wall"
part = "arm"
at = [0, 0, 0]
normal = [-1, 0, 0]
"""


def write_project(root, length=50.0, anchor=ANCHOR, revision="A"):
    shutil.copytree(FIXTURE, root)
    text = (root / MANIFEST).read_text().split("[[fea]]")[0]
    text = text.replace('revision = "A"', f'revision = "{revision}"')
    text = text.replace('material = "plastic"', f"parameters = {{ length = {length} }}")
    (root / MANIFEST).write_text(text + anchor)


def export(root, capsys):
    code = main(["export-fab", str(root)])
    report = json.loads(capsys.readouterr().out)
    return code, {r["check_id"]: r for r in report["results"]}, root / "build/export"


@pytest.fixture(scope="module")
def exports(tmp_path_factory):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    base = tmp_path_factory.mktemp("exports")
    found = []
    for name, length, revision in (("one", 50.0, "A"), ("two", 52.0, "B")):
        write_project(base / name, length, revision=revision)
        assert main(["export-fab", str(base / name)]) == 0
        found.append(base / name / "build/export")
    return found


@pytest.fixture
def output(exports, tmp_path):
    return Path(shutil.copytree(exports[0], tmp_path / "output"))


@pytest.fixture
def keys(tmp_path):
    key = Ed25519PrivateKey.generate()
    private, public = tmp_path / "key.pem", tmp_path / "key.pub"
    private.touch(0o600)
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return private, public


def read_glb(path):
    """A reader of its own, straight from the glTF 2.0 specification."""
    data = path.read_bytes()
    magic, version, length = struct.unpack_from("<4sII", data)
    assert (magic, version, length) == (b"glTF", 2, len(data))
    size, kind = struct.unpack_from("<I4s", data, 12)
    assert kind == b"JSON"
    document = json.loads(data[20 : 20 + size])
    binary = data[20 + size + 8 :]
    assert struct.unpack_from("<I4s", data, 20 + size) == (len(binary), b"BIN\0")
    meshes = {}
    for node in document["nodes"]:
        assert "scale" not in node and "rotation" not in node and "matrix" not in node
        if "mesh" not in node:
            continue
        (primitive,) = document["meshes"][node["mesh"]]["primitives"]
        found = []
        for number, code in (
            (primitive["attributes"]["POSITION"], "3f"),
            (primitive["indices"], "I"),
        ):
            accessor = document["accessors"][number]
            view = document["bufferViews"][accessor["bufferView"]]
            chunk = binary[view["byteOffset"] : view["byteOffset"] + view["byteLength"]]
            values = list(struct.iter_unpack(f"<{code}", chunk))
            assert len(values) == accessor["count"]
            found.append(values)
        points, indices = found
        flat = [i for (i,) in indices]
        meshes[node["name"]] = points, list(zip(flat[::3], flat[1::3], flat[2::3], strict=True))
    return document, meshes


@pytest.mark.integration
def test_colliders_are_in_metres(exports):
    document, meshes = read_glb(exports[0] / "fab/colliders.glb")
    points, triangles = meshes["arm"]
    # The beam is 50 x 10 x 5 mm along X, Y and Z of the design. glTF has Y up.
    low = [min(p[i] for p in points) for i in range(3)]
    high = [max(p[i] for p in points) for i in range(3)]
    assert low == pytest.approx([0, -0.0025, -0.005], abs=1e-9)
    assert high == pytest.approx([0.05, 0.0025, 0.005], abs=1e-9)
    exact = document["asset"]["extras"]["envelope_m"]
    assert exact["min"] == pytest.approx(low, abs=1e-8)
    assert exact["max"] == pytest.approx(high, abs=1e-8)
    # Closed and seen from outside: each edge is used once in each direction, the volume is right.
    edges = [e for a, b, c in triangles for e in ((a, b), (b, c), (c, a))]
    assert len(set(edges)) == len(edges) and {(b, a) for a, b in edges} == set(edges)
    volume = 0
    for a, b, c in ([points[i] for i in t] for t in triangles):
        cross = [b[i - 2] * c[i - 1] - b[i - 1] * c[i - 2] for i in range(3)]
        volume += sum(x * y for x, y in zip(a, cross, strict=True)) / 6
    assert volume == pytest.approx(0.05 * 0.01 * 0.005, rel=1e-6)
    (anchor,) = [n for n in document["nodes"] if n["extras"]["kind"] == "anchor"]
    assert anchor["translation"] == [0, 0, 0] and anchor["extras"]["normal"] == [-1, 0, 0]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("at = [0, 0, 0]", "at = [-1, 0, 0]", "wall is not on the surface of arm"),
        ("normal = [-1, 0, 0]", "normal = [1, 0, 0]", "no flat face there has this normal"),
    ],
)
def test_wrong_anchors_block_the_export(tmp_path, capsys, old, new, message):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    write_project(tmp_path / "p", anchor=ANCHOR.replace(old, new))
    code, checks, output = export(tmp_path / "p", capsys)
    assert code == 1 and message in checks["assembly.colliders"]["message"]
    assert not (output / "fab").exists() and not (output / "receipt.json").exists()


def test_anchors_need_a_part_and_a_direction(tmp_path):
    for old, new in (('"arm"', '"leg"'), ("[-1, 0, 0]", "[0, 0, 0]")):
        root = tmp_path / new.strip('"')[:3]
        write_project(root, anchor=ANCHOR.replace(old, new))
        with pytest.raises(ValueError):
            Project.load(root)


@pytest.mark.integration
def test_a_signed_receipt(output, keys, tmp_path, capsys):
    private, public = keys
    with pytest.raises(ValueError, match="not signed"):
        verify(output, public)
    assert main(["sign-receipt", str(output), "--key", str(private)]) == 0
    assert main(["verify-receipt", str(output), "--public-key", str(public)]) == 0
    text = (output / "receipt.json").read_text()
    assert {c.id for c in Receipt.read(output).checks} >= {"cad.geometry.arm", "fab.export"}
    # Every change of the receipt breaks the signature.
    (output / "receipt.json").write_text(text.replace('"revision": "A"', '"revision": "B"'))
    with pytest.raises(ValueError, match="does not fit"):
        verify(output, public)
    (output / "receipt.json").write_text(text)
    other = tmp_path / "other.pub"
    other.write_bytes(
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    with pytest.raises(ValueError, match="another key"):
        verify(output, other)
    private.chmod(0o604)
    with pytest.raises(ValueError, match="access to the key"):
        sign(output, private)


@pytest.mark.integration
@pytest.mark.parametrize("what", ["change", "add", "remove", "status", "manifest"])
def test_nothing_is_signed_that_does_not_fit(output, keys, what):
    step = output / "fab/cad/arm.step"
    if what == "change":
        step.write_text("other")
    elif what == "add":
        (output / "fab/extra.gbr").write_text("x")
    elif what == "remove":
        step.unlink()
    elif what == "manifest":
        manifest = json.loads((output / "fab/manifest.json").read_text())
        (output / "fab/manifest.json").write_text(json.dumps(manifest))
    else:
        receipt = json.loads((output / "receipt.json").read_text())
        receipt["checks"][0]["status"] = "SKIP"
        (output / "receipt.json").write_text(json.dumps(receipt))
    with pytest.raises(ValueError):
        sign(output, keys[0])


@pytest.mark.integration
def test_the_card_shows_what_changed(exports, tmp_path):
    proposal = make_card(exports[1], tmp_path, "release-b", previous=exports[0])
    assert proposal == tmp_path / ".praxis/effects/release-b.json"
    data = json.loads(proposal.read_text())
    # Exactly what Praxis' parser takes: no other field on either level.
    assert set(data) == {"schema", "schema_version", "kind", "target", "payload"}
    assert set(data["payload"]) == {"artifact_path", "media_type", "metadata"}
    assert data["target"] == "modulo:reviewer-inbox"
    summary = data["payload"]["metadata"]
    assert "new" in summary["drawings"]["front.svg"] and summary["bom_changes_total"] == 0
    assert summary["receipt_signature"] == "not signed"
    page = (tmp_path / data["payload"]["artifact_path"]).read_text()
    assert 'class="new"' in page and 'class="old"' in page
    assert not re.search(r"<script|https?://(?!www\.w3\.org)", page)
    with pytest.raises(ValueError, match="already is"):
        make_card(exports[1], tmp_path, "release-b")
    with pytest.raises(ValueError):
        make_card(exports[1], tmp_path, "../b")
    (tmp_path / "b").mkdir()
    same = json.loads(make_card(exports[0], tmp_path / "b", "a", previous=exports[0]).read_text())
    assert set(same["payload"]["metadata"]["drawings"].values()) == {"the same"}


def test_lines_are_compared_by_body():
    def sheet(box, path):
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{box}">'
            f'<path class="part" d="{path}"><title>a&amp;b</title></path></svg>'
        )

    picture, added, gone = compare(
        sheet("0 0 5 5", "M0 0l1 0M0 1l1 0"), sheet("-1 0 5 9", "M0 0l1 0M0 2l1 0")
    )
    assert (added, gone) == (1, 1) and 'viewBox="-1 0 6 9"' in picture and "a&amp;b" in picture
    assert compare(None, sheet("0 0 5 5", "M0 0l1 0"))[1:] == (1, 0)


def test_changes_of_the_bill_of_materials(tmp_path):
    def write(name, *lines):
        (tmp_path / name / "fab").mkdir(parents=True)
        data = {"schema": "morphe.bom-v1", "project": "p", "revision": "A", "lines": lines}
        (tmp_path / name / "fab/bom.json").write_text(json.dumps(data))
        return tmp_path / name

    def part(name, *references):
        line = {"kind": "electronic", "name": name, "quantity": len(references)}
        return line | {"references": references}

    old = write("old", part("1k", "R1", "R2"), part("100n", "C1"))
    new = write("new", part("1k", "R1"), part("2k", "R2"), part("LED", "D1"))
    assert [c[0] for c in bom_changes(old, new)] == [
        "electronic C1",
        "electronic D1",
        "electronic R2",
    ]
    assert len(bom_changes(None, new)) == 3


def test_an_unfinished_export_has_no_receipt(tmp_path):
    with pytest.raises(OSError):
        check_files(tmp_path)
