"""Decisions about an export from Modulo's inbox (`modulo.signoff-v1`).

`signoff-card` writes the card that asks, `verify-signoff` reads the signed answer. An answer counts
only for the exact files the reviewer was asked about, and only from the one key the operator
trusts: a receipt carries its public key, so without a pinned one anybody could sign.
"""

import base64
import binascii
import hashlib
import json
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key

from morphe.receipt import check_files

KIND = "fab_release"
FORMAT = "modulo.signoff-v1"
FIELDS = (
    "format", "key_id", "receipt_id", "card_id", "card_revision", "source", "kind", "external_id",
    "artifact_sha256", "artifact_checked", "outcome", "principal", "rationale", "decided_at",
)  # fmt: skip


def make_signoff_card(output: Path) -> dict:
    """The body of `PUT /api/inbox/cards`. The digest is the one of `fab/manifest.json`."""
    receipt = check_files(output)
    return {
        "source": "morphe",
        "externalId": f"{receipt.project}:{receipt.revision}",
        "kind": KIND,
        "title": f"Release {receipt.project} {receipt.revision} for fabrication",
        "summary": "\n".join(f"Not checked: {name}" for name in receipt.skipped),
        "artifactRef": "fab/manifest.json",
        "artifactSha256": receipt.manifest_sha256,
        "payload": {"checks": [c.model_dump(mode="json") for c in receipt.checks]},
    }


def read_signoff(envelope: object, trusted_key: str) -> dict[str, str]:
    """The signed fields. Raises ValueError unless the trusted key signed them."""
    trusted = trusted_key.strip().lower().removeprefix("sha256:")
    try:
        if envelope["formatVersion"] != 1 or envelope["algorithm"] != "Ed25519":
            raise ValueError("The sign-off is unsigned or has an unknown format")
        der = base64.b64decode(envelope["publicKey"], validate=True)
        if hashlib.sha256(der).hexdigest() != trusted:
            raise ValueError("The sign-off is signed with a key that is not trusted")
        key = load_der_public_key(der)
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("The sign-off has to be signed with Ed25519")
        statement = envelope["statement"].encode()
        key.verify(base64.b64decode(envelope["signature"], validate=True), statement)
        values = json.loads(statement)
    except InvalidSignature:
        raise ValueError("The signature does not fit the sign-off") from None
    except (KeyError, TypeError, AttributeError, UnicodeEncodeError, binascii.Error):
        raise ValueError("The sign-off is damaged") from None
    if not isinstance(values, list) or len(values) != len(FIELDS) or values[0] != FORMAT:
        raise ValueError("The sign-off has an unknown format")
    return dict(zip(FIELDS, values, strict=True))


def verify_signoff(output: Path, data: object, trusted_key: str) -> dict[str, str]:
    """The approval of exactly these files, or ValueError.

    `data` is one receipt or an answer of `GET /api/inbox/receipts?source=morphe`.
    """
    receipt = check_files(output)
    release = f"{receipt.project}:{receipt.revision}"
    rows = data if isinstance(data, list) else [data]
    envelopes = [r["envelope"] if isinstance(r, dict) and "envelope" in r else r for r in rows]
    found = [read_signoff(e, trusted_key) for e in envelopes]
    about = [
        f for f in found if (f["source"], f["kind"], f["external_id"]) == ("morphe", KIND, release)
    ]
    if not about:
        raise ValueError(f"Nobody has decided about {release}")
    same = [f for f in about if f["artifact_sha256"] == receipt.manifest_sha256]
    if not same:
        raise ValueError("The files changed after the decision; ask again")
    last = max(same, key=lambda f: f["decided_at"])
    if last["outcome"] != "APPROVED":
        raise ValueError(f"Not approved: {last['outcome'].lower()} by {last['principal']}")
    return last
