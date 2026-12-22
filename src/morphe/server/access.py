"""Who calls and what they may do.

The token file has the form of the other servers in the suite, with tokens of 32 characters or more:

    {"<token>": {"client_id": "techne", "scopes": ["morphe:read", "morphe:build"]}}

    morphe:read        the checks, the views and the artifacts
    morphe:build       build_parametric_cad, which makes candidates with other parameters
    morphe:fabricate   verify_and_pack_fabrication
    morphe:validate    POST /v1/validate, for the Praxis host
"""

import fcntl
import hashlib
import hmac
import json
import logging
import os
import stat
import time
from collections.abc import Collection
from pathlib import Path

from morphe.models import StrictModel

READ, BUILD, FABRICATE = "morphe:read", "morphe:build", "morphe:fabricate"
VALIDATE = "morphe:validate"
SCOPES = frozenset({READ, BUILD, FABRICATE, VALIDATE})
SHORTEST_TOKEN = 32

logger = logging.getLogger("morphe.server")


class Refused(ValueError):
    """The call cannot be done as asked. The text is fit for the caller."""


class Caller(StrictModel):
    id: str
    scopes: frozenset[str]

    def need(self, scope: str) -> None:
        if scope not in self.scopes:
            raise Refused(f"{self.id} may not do this: it needs the scope {scope}")


def known_scopes(scopes: Collection[str]) -> frozenset[str]:
    """Those of Morphe. A file may serve other programs too, but a misspelt one is an error."""
    ours = frozenset(s for s in scopes if s.startswith("morphe:"))
    if wrong := sorted(ours - SCOPES):
        raise ValueError(f"there is no scope {', '.join(wrong)}")
    return ours


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest()


class Tokens:
    """The callers of a token file. A changed file counts at once; a broken one lets nobody in."""

    def __init__(self, path: Path):
        self.path = path
        self._stamp, self._callers = self._look(), self._load()

    def caller(self, token: str) -> Caller | None:
        try:
            if (stamp := self._look()) != self._stamp:
                self._stamp, self._callers = stamp, []
                self._callers = self._load()
        except ValueError as exc:
            self._callers = []
            logger.error("nobody gets in: %s", exc)
        given, found = digest(token), None
        for known, caller in self._callers:  # all of them, so the time says nothing
            if hmac.compare_digest(known, given):
                found = caller
        return found

    def _look(self) -> tuple[int, int, int]:
        try:
            found = self.path.stat()
        except OSError as exc:
            raise ValueError(f"the token file cannot be read: {exc.strerror}") from None
        if not stat.S_ISREG(found.st_mode) or found.st_mode & 0o027:
            raise ValueError(
                "only the owner may write the token file, only owner and group read it"
            )
        return found.st_mtime_ns, found.st_ino, found.st_size

    def _load(self) -> list[tuple[bytes, Caller]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # the message of a JSON error could quote a token
            raise ValueError("the token file is not JSON") from None
        if not isinstance(raw, dict) or not raw:
            raise ValueError("the token file names no caller")
        found, names = [], set()
        for token, identity in raw.items():
            if len(token) < SHORTEST_TOKEN or not token.isascii() or token != token.strip():
                raise ValueError(f"a token has {SHORTEST_TOKEN} characters or more, all ASCII")
            if not isinstance(identity, dict) or set(identity) != {"client_id", "scopes"}:
                raise ValueError("a caller has client_id and scopes")
            name, scopes = identity["client_id"], identity["scopes"]
            if not isinstance(name, str) or not name.strip() or name in names:
                raise ValueError("each caller has a client_id of its own")
            if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
                raise ValueError("scopes are a list of texts")
            names.add(name)
            found.append((digest(token), Caller(id=name, scopes=known_scopes(scopes))))
        return found


def record(log: Path, entry: dict) -> None:
    """Adds a line to the audit log. Raises if that fails: nothing runs without a record."""
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = json.dumps({"at": at, **entry}, ensure_ascii=False).encode() + b"\n"
    number = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(number, fcntl.LOCK_EX)
        os.write(number, line)
        os.fsync(number)
    finally:
        os.close(number)
