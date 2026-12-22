"""`receipt.json` next to the fabrication files: what was checked, on what, with which result.

A signature says that the holder of a key ran these gates. It is not an approval for manufacturing.
No tool for agents signs: that is a command of its own, for whoever holds the key.
"""

import base64
import hashlib
import json
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import Field

from morphe.models import CheckStatus, StrictModel, VerificationReport
from morphe.models.provenance import Digest, file_digest
from morphe.verification.process import run

NOTICE = "The gates passed for exactly these sources. Nobody has approved them for manufacturing."


class Checked(StrictModel):
    id: str
    name: str
    status: CheckStatus


class Signature(StrictModel):
    algorithm: Literal["Ed25519"] = "Ed25519"
    key_id: Digest  # SHA-256 of the raw public key
    value: str


class Receipt(StrictModel):
    schema_id: Literal["morphe.receipt-v1"] = Field(default="morphe.receipt-v1", alias="schema")
    project: str
    revision: str
    input_digest: Digest  # of every source file of the project
    checks: tuple[Checked, ...] = Field(min_length=1)
    skipped: tuple[str, ...] = ()  # optional checks whose solver was missing
    manifest_sha256: Digest  # of fab/manifest.json, which has the digest of every other file
    tools: dict[str, str]
    notice: Literal[
        "The gates passed for exactly these sources. Nobody has approved them for manufacturing."
    ] = NOTICE
    signature: Signature | None = None

    def payload(self) -> bytes:
        data = self.model_dump(mode="json", by_alias=True, exclude={"signature"})
        text = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return b"morphe.receipt-v1\0" + text.encode()

    def write(self, output: Path) -> None:
        text = self.model_dump_json(by_alias=True, indent=2) + "\n"
        (output / "receipt.json").write_text(text)

    @classmethod
    def read(cls, output: Path) -> "Receipt":
        return cls.model_validate_json((output / "receipt.json").read_text())


def tools(project) -> dict[str, str]:
    found = {}
    for name in ("morphe", *(("build123d",) if project.parts else ())):
        try:
            found[name] = version(name)
        except PackageNotFoundError:
            found[name] = "unknown"
    commands = [("kicad-cli", ["version"])] if project.board else []
    if project.fea:
        commands += [("gmsh", ["--version"]), ("ccx", ["-v"])]
    for name, arguments in commands:
        answer = run([name, *arguments], timeout=30)
        text = (answer.stdout + answer.stderr).strip()
        found[name] = "missing" if answer.error else " ".join(text.split())[:100]
    return found


def make_receipt(project, report: VerificationReport, output: Path, skipped: list[str]) -> Receipt:
    return Receipt(
        project=project.name,
        revision=project.revision,
        input_digest=report.input_digest,
        checks=tuple(Checked(id=r.check_id, name=r.name, status=r.status) for r in report.results),
        skipped=tuple(skipped),
        manifest_sha256=file_digest(output / "fab/manifest.json"),
        tools=tools(project),
    )


def check_files(output: Path) -> Receipt:
    """The receipt, if the fabrication files are exactly the ones it was written for."""
    receipt = Receipt.read(output)
    fab = output / "fab"
    if file_digest(fab / "manifest.json") != receipt.manifest_sha256:
        raise ValueError("fab/manifest.json is not the one of the receipt")
    manifest = json.loads((fab / "manifest.json").read_text())
    if manifest["input_digest"] != receipt.input_digest:
        raise ValueError("The files were made from other sources than the receipt says")
    paths = [p for p in fab.rglob("*") if not p.is_dir()]
    if any(p.is_symlink() for p in paths):
        raise ValueError("The fabrication files contain a symbolic link")
    found = {p.relative_to(fab).as_posix(): file_digest(p) for p in paths}
    del found["manifest.json"]
    if found != manifest["files"]:
        names = sorted(
            n for n in found.keys() | manifest["files"] if found.get(n) != manifest["files"].get(n)
        )
        raise ValueError(f"Changed, missing or additional: {', '.join(names)}")
    allowed = {c.id for c in receipt.checks if c.status == CheckStatus.PASS}
    allowed |= {
        c.id
        for c in receipt.checks
        if c.status == CheckStatus.SKIP and any(s.startswith(f"{c.id}: ") for s in receipt.skipped)
    }
    if open_ := sorted({c.id for c in receipt.checks} - allowed):
        raise ValueError(f"Not passed: {', '.join(open_)}")
    return receipt


def raw(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_id(key: Ed25519PublicKey) -> str:
    return hashlib.sha256(raw(key)).hexdigest()


def sign(output: Path, key_file: Path) -> Receipt:
    receipt = check_files(output)
    if key_file.stat().st_mode & 0o007:
        raise ValueError("Others may not have access to the key file")
    key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("The key has to be an Ed25519 private key")
    signature = Signature(
        key_id=key_id(key.public_key()),
        value=base64.b64encode(key.sign(receipt.payload())).decode(),
    )
    signed = receipt.model_copy(update={"signature": signature})
    signed.write(output)
    return signed


def verify(output: Path, public_key: Path) -> Receipt:
    receipt = check_files(output)
    key = serialization.load_pem_public_key(public_key.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("The key has to be an Ed25519 public key")
    if receipt.signature is None:
        raise ValueError("The receipt is not signed")
    if receipt.signature.key_id != key_id(key):
        raise ValueError("The receipt is signed with another key")
    try:
        key.verify(base64.b64decode(receipt.signature.value, validate=True), receipt.payload())
    except InvalidSignature:
        raise ValueError("The signature does not fit the receipt") from None
    return receipt
