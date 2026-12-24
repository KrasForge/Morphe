"""What the drawers at home have for a parts list, asked of Modulo. Taking out is a second step."""

import json
import math
import os
import re
from collections.abc import Callable
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from morphe.bom.rollup import Bom
from morphe.models import CheckResult, CheckStatus

ROUTE = "/api/plugin-state/callback/stock"
Post = Callable[[str, dict], dict]


class StockRefused(ValueError):
    """Modulo said no; the message is its code and the parts it is about."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the token is for one server


def client(url: str | None = None, token_file: str | None = None) -> Post:
    """Address and token of the owner's Modulo: MORPHE_STOCK_URL and MORPHE_STOCK_TOKEN_FILE."""
    url = (url or os.environ.get("MORPHE_STOCK_URL", "")).rstrip("/")
    token_file = token_file or os.environ.get("MORPHE_STOCK_TOKEN_FILE", "")
    if not url or not token_file:
        raise ValueError("Set MORPHE_STOCK_URL and MORPHE_STOCK_TOKEN_FILE")
    parts = urlsplit(url)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (local and parts.scheme == "http"):
        raise ValueError("The stock is asked over https only")
    token = Path(token_file).read_text(encoding="utf-8").strip()

    def post(path: str, body: dict) -> dict:
        headers = {"Content-Type": "application/json", "X-Modulo-Plugin-Token": token}
        request = Request(url + ROUTE + path, json.dumps(body).encode(), headers, method="POST")
        try:
            with build_opener(_NoRedirect).open(request, timeout=20) as response:
                return json.loads(response.read(4_000_000))
        except HTTPError as refused:
            try:
                said = json.loads(refused.read(100_000))
                message = " ".join([str(said["code"]), *map(str, said.get("parts", []))])
            except (ValueError, KeyError, TypeError):
                message = f"HTTP {refused.code}"
            raise StockRefused(message) from None
        except URLError as unreachable:
            raise OSError(f"Modulo cannot be reached: {unreachable.reason}") from None

    return post


def wanted(bom: Bom, boards: int) -> list[dict]:
    if boards < 1:
        raise ValueError("At least one board")
    return [
        {
            "references": list(line.references),
            "mpn": line.mpn,
            "value": line.name,
            "footprint": line.footprint,
            "quantity": line.quantity * boards,
        }
        for line in bom.lines
        if line.kind != "made"
    ]


def check_stock(bom: Bom, boards: int, post: Post) -> tuple[CheckResult, list[dict]]:
    """Changes nothing. The second value is what a booking would take out."""
    lines = wanted(bom, boards)
    if not lines:
        raise ValueError("The list has no parts that are bought")
    found = post("/check", {"lines": lines})["lines"]
    if len(found) != len(lines) or not all(math.isfinite(line["missing"]) for line in found):
        raise ValueError("Modulo answered for another list")
    short = [line for line in found if line["missing"] > 0]
    # The same value is not the same part: somebody has to look at it.
    guessed = [line for line in found if line["by"] == "value" and line["missing"] <= 0]
    message = "; ".join(
        [f"missing {line['missing']} x {line['wanted']}" for line in short]
        + [f"{line['wanted']} found by value only: {line['part']}" for line in guessed]
    )
    result = CheckResult(
        check_id="bom.local-stock",
        name="Local stock",
        status=CheckStatus.WARN if short or guessed else CheckStatus.PASS,
        message=message or f"The stock has all {len(found)} lines",
        evidence=(json.dumps(found),),
        affected_objects=tuple(r for line in short for r in line["references"]),
    )
    # Two lines can be the same part, so the pieces of a part are added up there.
    picks = [] if short else [{"partId": f["partId"], "quantity": f["quantity"]} for f in found]
    return result, picks


def book_stock(bom: Bom, boards: int, booking: str, post: Post) -> CheckResult:
    """Takes out exactly what a check found, all or nothing; the same booking counts once."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}", booking):
        raise ValueError("A booking has a name of letters, digits, dot, dash, colon, underscore")
    checked, picks = check_stock(bom, boards, post)
    if not picks:
        raise StockRefused(f"Nothing booked: {checked.message}")
    purpose = f"{bom.project} {bom.revision}, {boards} x"
    done = post("/bookings", {"id": booking, "lines": picks, "purpose": purpose})
    back = " (it was put back since)" if done.get("reversedAt") else ""
    return CheckResult(
        check_id="bom.stock-booking",
        name="Booking",
        status=CheckStatus.WARN if back else CheckStatus.PASS,
        message=f"Booking {done['id']} took out {len(done['lines'])} parts{back}",
        evidence=(json.dumps(done),),
    )
