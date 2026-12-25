"""The gate for Praxis: only files with a receipt signed by the known key pass."""

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("mcp", reason="Optional server extra unavailable")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError
from starlette.testclient import TestClient

from morphe.cli import main as cli_main
from morphe.models import CheckStatus
from morphe.receipt import (
    Checked,
    Receipt,
    Signature,
    TrustedKeyRing,
    key_id,
    load_trusted_keys,
    sign,
    verify,
)
from morphe.server import application
from morphe.server.access import Tokens
from morphe.server.store import Store

PRAXIS, OTHER = "p" * 40, "o" * 40


def write_keys(folder, name):
    key = Ed25519PrivateKey.generate()
    private, public = folder / name, folder / f"{name}.pub"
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


@pytest.fixture
def output(tmp_path):
    """What export-fab leaves, small and without the tools."""
    fab = tmp_path / "out/build/fab"
    fab.mkdir(parents=True)
    (fab / "board.gbr").write_text("G04*")
    digest = hashlib.sha256(b"G04*").hexdigest()
    manifest = json.dumps({"input_digest": "a" * 64, "files": {"board.gbr": digest}})
    (fab / "manifest.json").write_text(manifest)
    Receipt(
        project="node",
        revision="A",
        input_digest="a" * 64,
        checks=(Checked(id="erc", name="ERC", status=CheckStatus.PASS),),
        manifest_sha256=hashlib.sha256(manifest.encode()).hexdigest(),
        tools={},
    ).write(fab.parent)
    return tmp_path / "out"


@pytest.fixture
def client(tmp_path):
    (tmp_path / "projects").mkdir()
    tokens = tmp_path / "tokens.json"
    tokens.write_text(
        json.dumps(
            {
                PRAXIS: {"client_id": "praxis", "scopes": ["morphe:validate"]},
                OTHER: {"client_id": "techne", "scopes": ["morphe:read"]},
            }
        )
    )
    tokens.chmod(0o600)
    _, public = write_keys(tmp_path, "trusted")
    store = Store(tmp_path / "projects", tmp_path / "state")
    with TestClient(application(store, Tokens(tokens), public)) as client:
        yield client


def ask(client, root, token=PRAXIS, **change):
    files = [
        {
            "path": p.relative_to(root).as_posix(),
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "content_base64": base64.b64encode(p.read_bytes()).decode(),
        }
        for p in sorted(root.rglob("*"))
        if p.is_file()
    ]
    body = {
        "schema": "praxis.validation-request",
        "schema_version": 1,
        "process_id": "p",
        "attempt_id": "a",
        "snapshot_id": "s",
        "check": {"check_id": "fab", "parameters": {"output": "build"}},
        "files": files,
    } | change
    return client.post(
        "/v1/validate", json=body, headers={"Authorization": f"Bearer {token}"} if token else {}
    )


def test_a_signed_receipt_passes(client, output, tmp_path):
    sign(output / "build", tmp_path / "trusted")
    found = ask(client, output)
    assert found.status_code == 200
    assert found.json() | {"stdout": ""} == {
        "schema": "praxis.validation-result",
        "schema_version": 1,
        "process_id": "p",
        "attempt_id": "a",
        "snapshot_id": "s",
        "check_id": "fab",
        "status": "pass",
        "reason": "morphe.receipt_verified",
        "stdout": "",
    }


def test_everything_else_fails(client, output, tmp_path):
    def refused():
        found = ask(client, output).json()
        assert found["status"] == "fail"
        return found["stdout"]

    assert "not signed" in refused()
    private, _ = write_keys(tmp_path, "unknown")
    sign(output / "build", private)
    assert "another key" in refused()
    sign(output / "build", tmp_path / "trusted")
    (output / "build/fab/board.gbr").write_text("G04 changed*")
    assert "board.gbr" in refused()
    (output / "build/receipt.json").unlink()
    assert "receipt.json" in refused()


def test_unusable_requests_are_no_verdict(client, output, tmp_path):
    file = {"path": "../x", "sha256": "a" * 64, "content_base64": ""}
    parameters = {"check_id": "fab", "parameters": {"output": "/etc"}}
    for change in (
        {"files": [file]},
        {"files": [file | {"path": "build/x", "content_base64": "?"}]},
        {"files": [file | {"path": "build/x", "content_base64": "eA=="}]},
        {"check": parameters},
        {"check": {"check_id": "fab", "parameters": {"force": True}}},
        {"schema_version": 2},
    ):
        found = ask(client, output, **change)
        assert found.status_code == 422 and "status" not in found.json()
    assert ask(client, output, token=OTHER).status_code == 403
    assert ask(client, output, token=None).status_code == 401


def _write_ring(path, entries):
    path.write_text(
        json.dumps({"schema": "morphe.trusted-keys-v1", "keys": entries}, indent=2) + "\n"
    )
    return path


def test_trusted_keys_ring_active_and_retired_window(tmp_path, output):
    (tmp_path / "projects").mkdir()
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps({PRAXIS: {"client_id": "praxis", "scopes": ["morphe:validate"]}}))
    tokens.chmod(0o600)

    old_priv, old_pub = write_keys(tmp_path, "old")
    new_priv, new_pub = write_keys(tmp_path, "new")
    cutoff = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)

    ring_file = _write_ring(
        tmp_path / "trusted_keys.json",
        [
            {
                "public_key_pem": new_pub.read_text(),
                "status": "active",
            },
            {
                "public_key_pem": old_pub.read_text(),
                "status": "retired",
                "retired_valid_until": cutoff.isoformat(),
            },
        ],
    )
    store = Store(tmp_path / "projects", tmp_path / "state")
    with TestClient(application(store, Tokens(tokens), ring_file)) as ring_client:
        # 1. Active key verifies cleanly (current time).
        sign(output / "build", new_priv)
        assert ask(ring_client, output).json()["status"] == "pass"
        assert (
            cli_main(
                ["verify-receipt", str(output / "build"), "--trusted-keys", str(ring_file)]
            )
            == 0
        )

        # 2. Historical receipt signed BEFORE retired_valid_until verifies cleanly.
        sign(output / "build", old_priv, signed_at=cutoff - timedelta(seconds=1))
        assert ask(ring_client, output).json()["status"] == "pass"

        # 3. Historical receipt signed AT exact boundary retired_valid_until verifies cleanly.
        sign(output / "build", old_priv, signed_at=cutoff)
        assert ask(ring_client, output).json()["status"] == "pass"

        # 4. Receipt signed AFTER retired_valid_until is refused (fail closed).
        sign(output / "build", old_priv, signed_at=cutoff + timedelta(seconds=1))
        refused = ask(ring_client, output).json()
        assert refused["status"] == "fail"
        assert refused["reason"] == "morphe.receipt_refused"
        assert "after key retirement" in refused["stdout"]
        assert (
            cli_main(
                ["verify-receipt", str(output / "build"), "--trusted-keys", str(ring_file)]
            )
            == 1
        )

        # 5. Hot rotation on disk: retiring `new` immediately enforces its cutoff on next call.
        _write_ring(
            ring_file,
            [
                {
                    "public_key_pem": new_pub.read_text(),
                    "status": "retired",
                    "retired_valid_until": (cutoff - timedelta(days=1)).isoformat(),
                }
            ],
        )
        sign(output / "build", new_priv, signed_at=cutoff)
        hot_refused = ask(ring_client, output).json()
        assert hot_refused["status"] == "fail"
        assert "after key retirement" in hot_refused["stdout"]


def test_key_rotation_sabotage_attacks_fail_closed(tmp_path, output):
    old_priv, old_pub = write_keys(tmp_path, "old")
    new_priv, new_pub = write_keys(tmp_path, "new")
    cutoff = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)

    old_key_obj = serialization.load_pem_public_key(old_pub.read_bytes())
    new_key_obj = serialization.load_pem_public_key(new_pub.read_bytes())
    raw_new_b64 = base64.b64encode(
        new_key_obj.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()

    ring_file = _write_ring(
        tmp_path / "trusted_keys.json",
        [
            {"key_id": key_id(new_key_obj), "public_key_base64": raw_new_b64, "status": "active"},
            {
                "key_id": key_id(old_key_obj),
                "public_key_pem": old_pub.read_text(),
                "status": "retired",
                "retired_valid_until": cutoff.isoformat(),
            },
        ],
    )
    # Raw base64 active key verifies cleanly.
    sign(output / "build", new_priv)
    assert verify(output / "build", ring_file).signature.key_id == key_id(new_key_obj)

    # Sabotage 1: Backdating attack — sign after cutoff, then mutate signed_at to before cutoff.
    sign(output / "build", old_priv, signed_at=cutoff + timedelta(hours=2))
    receipt_path = output / "build/receipt.json"
    tampered = json.loads(receipt_path.read_text())
    tampered["signed_at"] = (cutoff - timedelta(hours=2)).isoformat()
    receipt_path.write_text(json.dumps(tampered, indent=2) + "\n")
    with pytest.raises(ValueError, match="does not fit"):
        verify(output / "build", ring_file)

    # Sabotage 2: Timestamp-stripping / legacy unsigned-timestamp receipt against retired key.
    raw_receipt = Receipt.read(output / "build").model_copy(
        update={"signed_at": None, "signature": None}
    )
    priv_obj = serialization.load_pem_private_key(old_priv.read_bytes(), password=None)
    legacy_sig = Signature(
        key_id=key_id(old_key_obj),
        value=base64.b64encode(priv_obj.sign(raw_receipt.payload())).decode(),
    )
    raw_receipt.model_copy(update={"signature": legacy_sig}).write(output / "build")
    with pytest.raises(ValueError, match="no signed_at timestamp for retired key"):
        verify(output / "build", ring_file)

    # Same legacy receipt WITHOUT signed_at still verifies cleanly against an active key.
    active_priv_obj = serialization.load_pem_private_key(new_priv.read_bytes(), password=None)
    legacy_active_sig = Signature(
        key_id=key_id(new_key_obj),
        value=base64.b64encode(active_priv_obj.sign(raw_receipt.payload())).decode(),
    )
    raw_receipt.model_copy(update={"signature": legacy_active_sig}).write(output / "build")
    assert verify(output / "build", ring_file).signed_at is None

    # Sabotage 3: Malformed / adversarial trusted_keys.json configurations fail closed.
    bad_rings = [
        # Empty key list
        {"schema": "morphe.trusted-keys-v1", "keys": []},
        # Retired key missing retired_valid_until
        {
            "schema": "morphe.trusted-keys-v1",
            "keys": [{"public_key_pem": old_pub.read_text(), "status": "retired"}],
        },
        # Active key with retired_valid_until
        {
            "schema": "morphe.trusted-keys-v1",
            "keys": [
                {
                    "public_key_pem": old_pub.read_text(),
                    "status": "active",
                    "retired_valid_until": cutoff.isoformat(),
                }
            ],
        },
        # Timezone-naive retired_valid_until
        {
            "schema": "morphe.trusted-keys-v1",
            "keys": [
                {
                    "public_key_pem": old_pub.read_text(),
                    "status": "retired",
                    "retired_valid_until": "2026-06-01T00:00:00",
                }
            ],
        },
        # Spoofed key_id mismatching actual public key
        {
            "schema": "morphe.trusted-keys-v1",
            "keys": [
                {
                    "key_id": key_id(new_key_obj),
                    "public_key_pem": old_pub.read_text(),
                    "status": "active",
                }
            ],
        },
        # Duplicate key_id attempting to reactivate a retired key
        {
            "schema": "morphe.trusted-keys-v1",
            "keys": [
                {
                    "public_key_pem": old_pub.read_text(),
                    "status": "retired",
                    "retired_valid_until": cutoff.isoformat(),
                },
                {"public_key_pem": old_pub.read_text(), "status": "active"},
            ],
        },
        # Typo field `retired_until` must not be silently ignored
        {
            "schema": "morphe.trusted-keys-v1",
            "keys": [
                {
                    "public_key_pem": old_pub.read_text(),
                    "retired_until": cutoff.isoformat(),
                }
            ],
        },
    ]
    for bad in bad_rings:
        with pytest.raises(ValidationError):
            TrustedKeyRing.model_validate(bad)

    # Corrupted trusted_keys.json on disk fails closed via HTTP /v1/validate.
    ring_file.write_text("{broken json")
    with pytest.raises(ValueError):
        load_trusted_keys(ring_file)
