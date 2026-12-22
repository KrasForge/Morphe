"""The gate for Praxis: only files with a receipt signed by the known key pass."""

import base64
import hashlib
import json

import pytest

pytest.importorskip("mcp", reason="Optional server extra unavailable")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from morphe.models import CheckStatus
from morphe.receipt import Checked, Receipt, sign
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
