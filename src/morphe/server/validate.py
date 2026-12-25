"""`POST /v1/validate`: the gate that Praxis asks before it publishes fabrication files.

Praxis sends the files of a snapshot (`praxis.validation-request` v1). They pass only if they hold
the output of `morphe export-fab` with a receipt signed by the configured key or multi-key
`trusted_keys.json` ring. Nothing of what was sent is run.
"""

import base64
import binascii
import hashlib
import tempfile
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import Field

from morphe.models import StrictModel
from morphe.models.provenance import Digest
from morphe.receipt import verify

LARGEST_SNAPSHOT = 64 * 2**20


class File(StrictModel):
    path: str = Field(min_length=1, max_length=1024)
    sha256: Digest
    content_base64: str


class Check(StrictModel):
    check_id: str = Field(min_length=1)
    parameters: dict


class Request(StrictModel):
    schema_id: Literal["praxis.validation-request"] = Field(alias="schema")
    schema_version: Literal[1]
    process_id: str
    attempt_id: str
    snapshot_id: str
    check: Check
    files: tuple[File, ...]


def answer(raw: bytes, public_key: Path) -> dict:
    """Raises ValueError if the request itself is not usable."""
    request = Request.model_validate_json(raw)
    parameters = request.check.parameters
    if set(parameters) - {"output"} or not isinstance(parameters.get("output", ""), str):
        raise ValueError("The only parameter is `output`, the directory written by export-fab")
    output = PurePosixPath(parameters.get("output", "."))
    if output.is_absolute() or ".." in output.parts:
        raise ValueError("`output` has to stay inside the snapshot")
    status, reason, detail = "pass", "morphe.receipt_verified", ""
    with tempfile.TemporaryDirectory(prefix="morphe-validate-") as temporary:
        root = Path(temporary)
        for file in request.files:
            path = PurePosixPath(file.path)
            if path.is_absolute() or ".." in path.parts or "\0" in file.path:
                raise ValueError(f"Not a path inside the snapshot: {file.path!r}")
            if not path.is_relative_to(output):
                continue
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = base64.b64decode(file.content_base64, validate=True)
                if hashlib.sha256(data).hexdigest() != file.sha256:
                    raise ValueError(f"{file.path} is not what its digest says")
                with target.open("xb") as stream:
                    stream.write(data)
            except (binascii.Error, OSError) as exc:
                raise ValueError(f"{file.path}: {exc}") from exc
        try:
            receipt = verify(root / output, public_key)
            detail = f"{receipt.project} {receipt.revision}, sources {receipt.input_digest}"
        except (OSError, KeyError, TypeError, ValueError) as exc:
            status, reason = "fail", "morphe.receipt_refused"
            detail = str(exc).replace(temporary, "snapshot")[:1000]
    return {
        "schema": "praxis.validation-result",
        "schema_version": 1,
        "process_id": request.process_id,
        "attempt_id": request.attempt_id,
        "snapshot_id": request.snapshot_id,
        "check_id": request.check.check_id,
        "status": status,
        "reason": reason,
        "stdout": detail,
    }
