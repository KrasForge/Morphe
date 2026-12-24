"""Approvals from Modulo's inbox."""

import base64
import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from morphe.cli import main
from morphe.models.provenance import file_digest
from morphe.receipt import Checked, Receipt
from morphe.signoff import FIELDS, make_signoff_card, read_signoff, verify_signoff

KEY = Ed25519PrivateKey.from_private_bytes(b"\1" * 32)


def der(key):
    return key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)


TRUSTED = hashlib.sha256(der(KEY)).hexdigest()


def write(output, text):
    fab = output / "fab"
    fab.mkdir(exist_ok=True)
    (fab / "board.gbr").write_text(text)
    files = {"board.gbr": file_digest(fab / "board.gbr")}
    (fab / "manifest.json").write_text(json.dumps({"input_digest": "a" * 64, "files": files}))
    Receipt(
        project="amp",
        revision="B",
        input_digest="a" * 64,
        checks=(Checked(id="pcb.drc", name="DRC", status="PASS"),),
        manifest_sha256=file_digest(fab / "manifest.json"),
        tools={},
    ).write(output)


@pytest.fixture
def output(tmp_path):
    write(tmp_path, "one")
    return tmp_path


def answer(card, outcome="APPROVED", key=KEY, **fields):
    values = dict.fromkeys(FIELDS, "x") | {
        "format": "modulo.signoff-v1",
        "source": card["source"],
        "kind": card["kind"],
        "external_id": card["externalId"],
        "artifact_sha256": card["artifactSha256"],
        "outcome": outcome,
        "principal": "https://sso|jo",
        "decided_at": "2026-12-23T10:00:00.000Z",
    }
    statement = json.dumps([(values | fields)[name] for name in FIELDS], separators=(",", ":"))
    return {
        "envelope": {
            "formatVersion": 1,
            "algorithm": "Ed25519",
            "publicKey": base64.b64encode(der(key)).decode(),
            "statement": statement,
            "signature": base64.b64encode(key.sign(statement.encode())).decode(),
        }
    }


def test_an_approval_counts_for_exactly_these_files(output, capsys):
    receipts = output.parent / "receipts.json"
    receipts.write_text(json.dumps([answer(make_signoff_card(output))]))
    command = ["verify-signoff", str(output), "--receipts", str(receipts), "--trusted-key", TRUSTED]
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["principal"] == "https://sso|jo"
    write(output, "two")
    assert main(command) != 0


def test_a_later_no_counts_and_a_waiver_is_no_approval(output):
    card = make_signoff_card(output)
    yes, no = answer(card), answer(card, "REJECTED", decided_at="2026-12-23T11:00:00.000Z")
    with pytest.raises(ValueError, match="rejected by"):
        verify_signoff(output, [no, yes], TRUSTED)
    with pytest.raises(ValueError, match="waived"):
        verify_signoff(output, answer(card, "WAIVED"), TRUSTED)


def test_what_proves_nothing_is_refused(output):
    card = make_signoff_card(output)
    with pytest.raises(ValueError, match="not trusted"):
        verify_signoff(output, answer(card, key=Ed25519PrivateKey.generate()), TRUSTED)
    with pytest.raises(ValueError, match="Nobody"):
        verify_signoff(output, answer(card, external_id="amp:A"), TRUSTED)
    with pytest.raises(ValueError, match="Nobody"):
        verify_signoff(output, answer(card, source="audit-core"), TRUSTED)
    changed = answer(card, "REJECTED")
    changed["envelope"]["statement"] = answer(card)["envelope"]["statement"]
    with pytest.raises(ValueError, match="does not fit"):
        verify_signoff(output, changed, TRUSTED)
    for broken in ({}, {"envelope": None}, {"signatureState": "UNSIGNED"}):
        with pytest.raises(ValueError, match="damaged"):
            verify_signoff(output, broken, TRUSTED)


def test_reads_what_modulo_signs():
    """From shared/approval/vectors.json in Modulo."""
    path = Path(__file__).parent / "fixtures" / "modulo-signoff.json"
    vector = json.loads(path.read_text())
    assert read_signoff(vector["envelope"], vector["fields"]["key_id"]) == vector["fields"]
