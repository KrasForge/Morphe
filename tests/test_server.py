"""morphe-mcp over real HTTP and stdio, with the client of the MCP library."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="Optional server extra unavailable")

from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamablehttp_client
from pydantic import AnyUrl

from morphe.gates import init_project, sources
from morphe.models import CheckResult
from morphe.server import main
from morphe.server.access import Refused, Tokens
from morphe.server.store import Store
from morphe.server.tools import LARGEST_ANSWER, TOOLS, answer, pack, size

EXAMPLE = Path(__file__).parents[1] / "examples/reference-node"
ENGINEER, READER = "e" * 40, "r" * 40


def free_port():
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


@pytest.fixture
def place(tmp_path):
    projects = tmp_path / "projects"
    init_project(projects / "plate", "plate")
    shutil.copytree(EXAMPLE, projects / "node", ignore=shutil.ignore_patterns("build"))
    tokens = tmp_path / "tokens.json"
    every = ["morphe:read", "morphe:build", "morphe:fabricate", "morphe:validate"]
    tokens.write_text(
        json.dumps(
            {
                ENGINEER: {"client_id": "engineer", "scopes": every},
                READER: {"client_id": "reader", "scopes": ["morphe:read", "metron:read"]},
            }
        )
    )
    tokens.chmod(0o600)
    return tmp_path


@pytest.fixture
def url(place):
    port = free_port()
    command = [sys.executable, "-c", "from morphe.server import main; raise SystemExit(main())"]
    command += ["--projects", str(place / "projects"), "--state", str(place / "state")]
    command += ["--tokens", str(place / "tokens.json"), "--port", str(port)]
    with (place / "log").open("w") as log:
        process = subprocess.Popen(command, stderr=log)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).close()
                break
            except OSError:
                assert process.poll() is None, (place / "log").read_text()
                time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        assert process.wait(timeout=20) == 0


class Client:
    def __init__(self, session):
        self.session = session
        self.sizes = []

    async def call(self, tool, **arguments):
        found = await self.session.call_tool(tool, arguments)
        self.sizes.append(len(found.content[0].text.encode()))
        assert json.loads(found.content[0].text) == found.structuredContent
        return found.structuredContent, found.isError

    async def read(self, uri):
        return (await self.session.read_resource(AnyUrl(uri))).contents[0]


def with_client(url, token, work):
    async def go():
        headers = {"Authorization": f"Bearer {token}"}
        async with streamablehttp_client(url, headers=headers) as (incoming, outgoing, _):
            async with ClientSession(incoming, outgoing) as session:
                await session.initialize()
                return await work(Client(session))

    return asyncio.run(go())


def test_scopes_and_errors(url, place):
    async def work(client):
        names = [t.name for t in (await client.session.list_tools()).tools]
        refused, failed = await client.call("build_parametric_cad", project="plate")
        unknown, wrong = await client.call("no_such_tool", project="plate")
        extra, also = await client.call("audit_bom", project="plate", force=True)
        outside, last = await client.call("audit_bom", project="../plate")
        assert failed and wrong and also and last
        assert "needs the scope morphe:build" in refused["error"]
        assert "no such tool" in unknown["error"] and "force" in extra["error"]
        assert "../plate" in outside["error"]
        return names

    assert with_client(url, READER, work) == [
        "run_eda_checks",
        "check_assembly_interference",
        "render_orthographic_views",
        "audit_bom",
    ]
    log = [json.loads(line) for line in (place / "state/audit.jsonl").read_text().splitlines()]
    assert [e["outcome"] for e in log] == ["asked", "refused"] * 4
    assert {e["caller"] for e in log} == {"reader"}


def status(url, method="POST", **headers):
    request = urllib.request.Request(url, data=b"{}", headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:
            return reply.status
    except urllib.error.HTTPError as error:
        return error.code


def test_nobody_without_a_token(url, place):
    assert status(url) == 401
    assert status(url, Authorization="Bearer " + "x" * 40) == 401
    assert status(url, method="GET", Authorization=f"Bearer {ENGINEER}") == 405
    (place / "tokens.json").write_text("broken")
    assert status(url, Authorization=f"Bearer {ENGINEER}") == 401


@pytest.mark.integration
def test_a_collision_is_resolved_from_the_answers_alone(url, place):
    """Stands in for the agent: it knows the names of the parameters and what the tools answer."""
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    if not shutil.which("kicad-cli"):
        pytest.skip("KiCad unavailable")
    project = place / "projects/node"
    manifest = project / "morphe.toml"
    text = manifest.read_text()
    assert "opening_width = 13.2, opening_bottom = 1.3" in text
    manifest.write_text(
        text.replace(
            "opening_width = 13.2, opening_bottom = 1.3",
            "opening_width = 11.0, opening_bottom = 3.0",
        )
    )
    before = sources(project)

    async def work(client):
        changes, history = {}, []
        for _ in range(3):
            built, failed = await client.call(
                "build_parametric_cad", project="node", **({"changes": changes} if changes else {})
            )
            assert not failed and built["status"] == "PASS"
            now, candidate = built["parameters"]["base"], built["candidate"]
            checked, _ = await client.call(
                "check_assembly_interference", project="node", candidate=candidate
            )
            views, _ = await client.call(
                "render_orthographic_views", project="node", candidate=candidate
            )
            assert views["status"] == checked["status"]
            history.append(checked["status"])
            if checked["status"] == "PASS":
                break
            hit = [f for f in checked["findings"] if "boxes_mm" in f]
            assert {"J1", "base"} <= set(hit[0]["message"].replace(":", "").split())
            lows = [low for f in hit for low, _ in f["boxes_mm"]]
            highs = [high for f in hit for _, high in f["boxes_mm"]]
            # First as wide as the bodies that collide, then as low as they reach.
            if len(history) == 1:
                width = max(h[1] for h in highs) - min(low[1] for low in lows)
                changes = {"base": {"opening_width": round(width + 0.6, 2)}}
            else:
                bottom = round(min(low[2] for low in lows) - 0.3, 2)
                changes["base"]["opening_bottom"] = bottom
                assert bottom < now["opening_bottom"]
        packed, failed = await client.call(
            "verify_and_pack_fabrication", project="node", candidate=candidate
        )
        assert not failed and packed["status"] == "PASS"
        assert packed["packed"] is True and packed["approved"] is False
        files = {a["name"]: a["uri"] for a in packed["artifacts"]}
        archive = await client.read(files["fab.zip"])
        assert max(client.sizes) <= LARGEST_ANSWER
        return history, files, archive

    history, files, _ = with_client(url, ENGINEER, work)
    assert history == ["FAIL", "FAIL", "PASS"]
    assert sources(project) == before  # the project is as it was
    stored = place / "state/artifacts" / files["fab.zip"].rpartition("/")[2]
    with zipfile.ZipFile(stored) as archive:
        assert {"manifest.json", "bom.json", "board.step"} <= set(archive.namelist())


@pytest.mark.integration
def test_a_failing_candidate_is_not_packed(place, tmp_path):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    store = Store(place / "projects", place / "state")
    thin = store.candidate("plate", {"plate": {"thickness": 0.5}})
    found = TOOLS["verify_and_pack_fabrication"].run(store, "plate", thin)
    # A part that fails is not built, so the gates behind it cannot run.
    assert found["status"] == "ERROR" and found["packed"] is False
    assert not any(a["name"] == "fab.zip" for a in found["artifacts"])
    (geometry,) = [f for f in found["findings"] if f["check"] == "cad.geometry.plate"]
    assert geometry["status"] == "FAIL" and "0.5" in geometry["message"]


def test_stdio(place):
    async def go():
        server = StdioServerParameters(
            command=sys.executable,
            args=[
                *("-c", "from morphe.server import main; raise SystemExit(main())"),
                *("--stdio", "--projects", str(place / "projects")),
                *("--state", str(place / "state")),
            ],
            env={"PATH": os.environ["PATH"]},
        )
        async with stdio_client(server) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as session:
                await session.initialize()
                client = Client(session)
                found, failed = await client.call("audit_bom", project="plate")
                report = await client.read(found["artifacts"][0]["uri"])
                return len((await session.list_tools()).tools), found, failed, report.text

    tools, found, failed, report = asyncio.run(go())
    assert tools == 4  # only reading, unless --scope says more
    assert failed == (found["status"] == "ERROR")
    assert json.loads(report)["input_digest"] == found["candidate"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"lid": {"width": 1.0}}, "no part 'lid'"),
        ({"plate": {"entrypoint": "x"}}, "no parameter 'entrypoint'"),
        ({"plate": {"width": "wide"}}, "of type float"),
        ({"plate": {"width": True}}, "of type float"),
        ({"plate": {"width": float("nan")}}, "finite"),
    ],
)
def test_only_values_of_known_parameters_change(place, changes, message):
    store = Store(place / "projects", place / "state")
    with pytest.raises(Refused, match=message):
        store.candidate("plate", changes)


def test_candidates_and_artifacts_are_what_their_names_say(place):
    store = Store(place / "projects", place / "state")
    first = store.candidate("plate")
    assert store.candidate("plate") == first
    assert store.candidate("plate", {"plate": {"width": 41}}) != first
    (place / "state/candidates/plate" / first / "cad/plate.py").write_text("print('other')")
    with pytest.raises(Refused, match="was changed"):
        store.open("plate", first)
    with pytest.raises(Refused, match="no such candidate"):
        store.open("plate", "../" + first)
    uri = store.keep_text("report", "report.json")["uri"]
    assert store.read(uri) == b"report"
    (place / "state/artifacts" / uri.rpartition("/")[2]).write_text("other")
    for wrong in (uri, "morphe://artifacts/../tokens.json", "file:///etc/passwd"):
        with pytest.raises(Refused):
            store.read(wrong)


def test_long_answers_are_short(place):
    store = Store(place / "projects", place / "state")
    results = tuple(
        CheckResult(check_id=f"c.{i}", name="n", status="FAIL", message="m" * 500)
        for i in range(100)
    )
    files = [store.keep_text(str(i), f"view-{i}.svg") for i in range(20)]
    found = answer(store, results, files, candidate="0" * 64)
    assert size(found) <= LARGEST_ANSWER and found["status"] == "FAIL"
    assert found["findings"] and found["not_shown"] == 100 - len(found["findings"])
    whole = json.loads(store.read(found["artifacts"][0]["uri"]))
    assert len(whole["findings"]) == 100 and len(whole["artifacts"]) == 21
    assert answer(store, (), [], candidate="0" * 64)["status"] == "ERROR"


def test_archives_are_reproducible(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name / "sub").mkdir(parents=True)
        for file in ("sub/2.txt", "1.txt") if name == "a" else ("1.txt", "sub/2.txt"):
            (tmp_path / name / file).write_text(file)
        pack(tmp_path / name, tmp_path / f"{name}.zip")
    assert (tmp_path / "a.zip").read_bytes() == (tmp_path / "b.zip").read_bytes()


def test_tokens_fail_closed(place):
    path = place / "tokens.json"
    path.chmod(0o644)
    with pytest.raises(ValueError, match="only the owner"):
        Tokens(path)
    path.chmod(0o600)
    for wrong in (
        "{}",
        '{"short": {"client_id": "a", "scopes": []}}',
        json.dumps({ENGINEER: {"client_id": "a", "scopes": ["morphe:everything"]}}),
    ):
        path.write_text(wrong)
        with pytest.raises(ValueError):
            Tokens(path)


@pytest.mark.parametrize(
    "arguments", [[], ["--tokens", "t", "--host", "0.0.0.0"], ["--tokens", "t", "--tls-cert", "c"]]
)
def test_unsafe_starts_are_refused(place, arguments):
    with pytest.raises(SystemExit) as stopped:
        main(["--projects", str(place / "projects"), "--state", str(place / "s"), *arguments])
    assert stopped.value.code == 2
