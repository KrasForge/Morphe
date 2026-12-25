"""`receipt.json` next to the fabrication files: what was checked, on what, with which result.

A signature says that the holder of a key ran these gates. It is not an approval for manufacturing.
No tool for agents signs: that is a command of its own, for whoever holds the key.
"""

import base64
import hashlib
import json
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import Field, field_validator, model_validator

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
    signed_at: datetime | None = None
    signature: Signature | None = None

    @field_validator("signed_at")
    @classmethod
    def _aware_signed_at(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("signed_at must include a timezone offset (ISO-8601 UTC)")
        return value

    def payload(self) -> bytes:
        exclude = {"signature"} if self.signed_at is not None else {"signature", "signed_at"}
        data = self.model_dump(mode="json", by_alias=True, exclude=exclude)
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


class TrustedKey(StrictModel):
    """One Ed25519 verification key in a `trusted_keys.json` ring."""

    key_id: Digest | None = None
    public_key_pem: str | None = None
    public_key_base64: str | None = None
    status: Literal["active", "retired"] | None = None
    retired_valid_until: datetime | None = None

    @model_validator(mode="after")
    def _validate_entry(self) -> "TrustedKey":
        if bool(self.public_key_pem) == bool(self.public_key_base64):
            raise ValueError("Provide exactly one of public_key_pem or public_key_base64")
        pub = self.public_key()
        computed = key_id(pub)
        if self.key_id is not None and self.key_id != computed:
            raise ValueError(
                f"Trusted key key_id {self.key_id} does not match public key {computed}"
            )
        if self.retired_valid_until is not None:
            if (
                self.retired_valid_until.tzinfo is None
                or self.retired_valid_until.utcoffset() is None
            ):
                raise ValueError(
                    "retired_valid_until must include a timezone offset (ISO-8601 UTC)"
                )
            if self.status == "active":
                raise ValueError("Active key cannot declare retired_valid_until")
        elif self.status == "retired":
            raise ValueError("Retired key must declare retired_valid_until")
        return self

    @property
    def effective_key_id(self) -> str:
        return self.key_id or key_id(self.public_key())

    @property
    def effective_status(self) -> Literal["active", "retired"]:
        if self.status is not None:
            return self.status
        return "retired" if self.retired_valid_until is not None else "active"

    def public_key(self) -> Ed25519PublicKey:
        if self.public_key_pem is not None:
            key = serialization.load_pem_public_key(self.public_key_pem.encode())
            if not isinstance(key, Ed25519PublicKey):
                raise ValueError("The key has to be an Ed25519 public key")
            return key
        assert self.public_key_base64 is not None
        raw_bytes = base64.b64decode(self.public_key_base64, validate=True)
        if len(raw_bytes) != 32:
            raise ValueError("Ed25519 raw public key must be 32 bytes")
        return Ed25519PublicKey.from_public_bytes(raw_bytes)


class TrustedKeyRing(StrictModel):
    """Multi-key receipt verification ring (`morphe.trusted-keys-v1`)."""

    schema_id: Literal["morphe.trusted-keys-v1"] = Field(
        default="morphe.trusted-keys-v1", alias="schema"
    )
    keys: tuple[TrustedKey, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_keys(self) -> "TrustedKeyRing":
        ids = [entry.effective_key_id for entry in self.keys]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate key_id in trusted key ring")
        return self

    def lookup(self, target_key_id: str) -> TrustedKey | None:
        for entry in self.keys:
            if entry.effective_key_id == target_key_id:
                return entry
        return None


def load_trusted_keys(source: Path) -> TrustedKeyRing:
    """Loads either a single Ed25519 PEM public key or a `trusted_keys.json` key ring."""
    raw_bytes = source.read_bytes()
    stripped = raw_bytes.lstrip()
    if source.suffix.lower() == ".json" or stripped.startswith(b"{"):
        return TrustedKeyRing.model_validate_json(raw_bytes.decode("utf-8"))
    key = serialization.load_pem_public_key(raw_bytes)
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("The key has to be an Ed25519 public key")
    pem = key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    return TrustedKeyRing(keys=(TrustedKey(key_id=key_id(key), public_key_pem=pem),))


def sign(output: Path, key_file: Path, *, signed_at: datetime | None = None) -> Receipt:
    receipt = check_files(output)
    if key_file.stat().st_mode & 0o007:
        raise ValueError("Others may not have access to the key file")
    key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("The key has to be an Ed25519 private key")
    if signed_at is None:
        stamp = datetime.now(UTC)
    else:
        if signed_at.tzinfo is None or signed_at.utcoffset() is None:
            raise ValueError("signed_at must include a timezone offset (ISO-8601 UTC)")
        stamp = signed_at.astimezone(UTC)
    dated = receipt.model_copy(update={"signed_at": stamp})
    signature = Signature(
        key_id=key_id(key.public_key()),
        value=base64.b64encode(key.sign(dated.payload())).decode(),
    )
    signed = dated.model_copy(update={"signature": signature})
    signed.write(output)
    return signed


def verify(output: Path, public_key: Path) -> Receipt:
    receipt = check_files(output)
    ring = load_trusted_keys(public_key)
    if receipt.signature is None:
        raise ValueError("The receipt is not signed")
    entry = ring.lookup(receipt.signature.key_id)
    if entry is None:
        raise ValueError("The receipt is signed with another key")
    try:
        entry.public_key().verify(
            base64.b64decode(receipt.signature.value, validate=True), receipt.payload()
        )
    except (InvalidSignature, ValueError):
        raise ValueError("The signature does not fit the receipt") from None
    if entry.retired_valid_until is not None:
        if receipt.signed_at is None:
            raise ValueError("The receipt has no signed_at timestamp for retired key")
        signed_utc = receipt.signed_at.astimezone(UTC)
        until_utc = entry.retired_valid_until.astimezone(UTC)
        if signed_utc > until_utc:
            raise ValueError(
                f"The receipt was signed at {signed_utc.isoformat()} after "
                f"key retirement {until_utc.isoformat()}"
            )
    return receipt
