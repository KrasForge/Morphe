import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from morphe.bom.rollup import Bom
from morphe.bom.stock import StockRefused, book_stock, check_stock, client
from morphe.cli import main

BOM = Bom.model_validate(
    {
        "project": "amp",
        "revision": "B",
        "lines": [
            {"kind": "electronic", "references": ["R1", "R2"], "quantity": 2, "name": "10k"},
            {
                "kind": "electronic",
                "references": ["U1"],
                "quantity": 1,
                "name": "op amp",
                "mpn": "TL072",
            },
            {"kind": "made", "references": ["case"], "quantity": 1, "name": "case"},
        ],
    }
)


class Modulo:
    def __init__(self, missing=0, by="mpn"):
        self.missing, self.by, self.sent = missing, by, []

    def __call__(self, path, body):
        self.sent.append((path, body))
        if path == "/bookings":
            return {"id": body["id"], "lines": body["lines"], "reversedAt": None}
        return {
            "lines": [
                {
                    "references": line["references"],
                    "wanted": line["mpn"] or line["value"],
                    "quantity": line["quantity"],
                    "partId": f"p{n}",
                    "part": "drawer",
                    "by": self.by,
                    "missing": self.missing,
                }
                for n, line in enumerate(body["lines"])
            ]
        }


def test_a_check_only_asks():
    modulo = Modulo()
    result, picks = check_stock(BOM, 3, modulo)
    assert result.status == "PASS"
    assert [path for path, _ in modulo.sent] == ["/check"]
    assert [line["quantity"] for line in modulo.sent[0][1]["lines"]] == [6, 3]  # no made part
    assert picks == [{"partId": "p0", "quantity": 6}, {"partId": "p1", "quantity": 3}]


def test_short_or_guessed_is_no_pass():
    result, picks = check_stock(BOM, 1, Modulo(missing=1))
    assert (result.status, picks) == ("WARN", [])
    assert result.affected_objects == ("R1", "R2", "U1")
    result, picks = check_stock(BOM, 1, Modulo(by="value"))
    assert result.status == "WARN" and "by value only" in result.message
    assert picks


def test_a_booking_takes_what_was_found_or_nothing():
    modulo = Modulo()
    assert book_stock(BOM, 1, "amp-B-1", modulo).status == "PASS"
    assert modulo.sent[1] == (
        "/bookings",
        {
            "id": "amp-B-1",
            "lines": [{"partId": "p0", "quantity": 2}, {"partId": "p1", "quantity": 1}],
            "purpose": "amp B, 1 x",
        },
    )
    short = Modulo(missing=1)
    with pytest.raises(StockRefused):
        book_stock(BOM, 1, "amp-B-2", short)
    with pytest.raises(ValueError):
        book_stock(BOM, 1, "../x", short)
    assert [path for path, _ in short.sent] == ["/check"]


def test_only_over_https_and_never_elsewhere(tmp_path, monkeypatch):
    monkeypatch.delenv("MORPHE_STOCK_URL", raising=False)
    token = tmp_path / "token"
    token.write_text("secret\n")
    for url in ("", "http://modulo.example", "ftp://localhost"):
        with pytest.raises(ValueError):
            client(url, str(token))


@pytest.fixture
def server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers["X-Modulo-Plugin-Token"], body))
            if self.path.endswith("/bookings"):
                status, said = 409, {"code": "StockTooLow", "parts": ["10k"]}
            elif len(seen) > 5:
                status, said = 302, {}
            else:
                status, said = 200, Modulo()("/check", body)
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(json.dumps(said).encode())

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{http.server_port}", seen
        http.shutdown()


def test_the_commands(tmp_path, monkeypatch, capsys, server):
    url, seen = server
    (tmp_path / "token").write_text("secret\n")
    (tmp_path / "bom.json").write_text(BOM.model_dump_json(by_alias=True))
    monkeypatch.setenv("MORPHE_STOCK_URL", url)
    monkeypatch.setenv("MORPHE_STOCK_TOKEN_FILE", str(tmp_path / "token"))
    assert main(["check-stock", str(tmp_path / "bom.json")]) == 0
    assert seen[0][:2] == ("/api/plugin-state/callback/stock/check", "secret")
    assert len(seen) == 1
    capsys.readouterr()
    assert main(["book-stock", str(tmp_path / "bom.json"), "--id", "amp-1"]) != 0
    said = capsys.readouterr()
    assert "StockTooLow 10k" in said.out + said.err
    assert "secret" not in said.out + said.err
