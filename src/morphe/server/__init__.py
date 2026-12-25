"""morphe-mcp: the gates as MCP tools, over stdio or over HTTP on port 8250.

Over HTTP each request carries its token and stands for itself. A caller sees only the tools it may
use. A listener that other machines can reach needs mutual TLS.
"""

import argparse
import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import signal
import ssl
import uuid
from pathlib import Path

import anyio
import jsonschema
import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from morphe.receipt import load_trusted_keys
from morphe.server.access import READ, SCOPES, VALIDATE, Caller, Refused, Tokens, record
from morphe.server.store import Store
from morphe.server.tools import TOOLS
from morphe.server.validate import LARGEST_SNAPSHOT, answer

PORT = 8250
LARGEST_REQUEST = 2**18
WHO = "morphe.caller"
INSTRUCTIONS = (
    "Start with build_parametric_cad and use the candidate it returns for the other tools. PASS "
    "means that every check ran and passed; INCOMPLETE and ERROR are not a pass. Answers are "
    "short: the artifacts, readable as resources, hold the full report, drawings and files."
)

logger = logging.getLogger("morphe.server")


def call(store: Store, caller: Caller, name: str, arguments: dict) -> types.CallToolResult:
    """Runs one tool. Whatever goes wrong is an error for the caller, never a pass."""
    number = uuid.uuid4().hex[:12]
    log = store.state / "audit.jsonl"
    entry = {"id": number, "caller": caller.id, "tool": name[:100]}
    try:
        record(log, entry | {"arguments": json.dumps(arguments)[:500], "outcome": "asked"})
        tool = TOOLS.get(name)
        if tool is None:
            raise Refused("There is no such tool")
        caller.need(tool.scope)
        checker = jsonschema.Draft202012Validator(tool.schema_for(store.names()))
        if wrong := next(checker.iter_errors(arguments), None):
            where = ".".join(map(str, wrong.absolute_path))
            raise Refused(f"Wrong arguments: {where} {wrong.message[:300]}")
        found = tool.run(store, **arguments)
        failed = found["status"] == "ERROR"
        record(log, entry | {"outcome": found["status"], "candidate": found["candidate"]})
    except Refused as exc:
        found, failed = {"status": "ERROR", "error": str(exc)[:1000]}, True
        with contextlib.suppress(OSError):
            record(log, entry | {"outcome": "refused", "problem": str(exc)[:300]})
    except Exception:
        logger.exception("%s failed (%s)", name[:100], number)
        found = {"status": "ERROR", "error": f"Internal error, see {number} in the server's log"}
        failed = True
    text = types.TextContent(type="text", text=json.dumps(found))
    return types.CallToolResult(content=[text], structuredContent=found, isError=failed)


def protocol(store: Store, stdio: Caller | None = None) -> Server:
    """`stdio`: who is at the other end of the pipe. Over HTTP each request says it."""
    server = Server("morphe-mcp", version="0.1.0", instructions=INSTRUCTIONS)
    one_at_a_time = anyio.CapacityLimiter(1)  # KiCad and OpenCASCADE need a lot of memory

    def caller() -> Caller:
        return stdio or server.request_context.request.scope[WHO]

    async def listed() -> list[types.Tool]:
        who = caller()
        projects = store.names()
        return [
            types.Tool(
                name=name,
                description=tool.description,
                inputSchema=tool.schema_for(projects),
                annotations=types.ToolAnnotations(
                    readOnlyHint=tool.scope == READ, destructiveHint=False, openWorldHint=False
                ),
            )
            for name, tool in TOOLS.items()
            if tool.scope in who.scopes
        ]

    async def called(name: str, arguments: dict) -> types.CallToolResult:
        who = caller()
        return await anyio.to_thread.run_sync(
            call, store, who, name, arguments, limiter=one_at_a_time
        )

    async def read(uri) -> list[ReadResourceContents]:
        caller().need(READ)
        data = await anyio.to_thread.run_sync(store.read, str(uri))
        try:
            return [ReadResourceContents(content=data.decode(), mime_type="text/plain")]
        except UnicodeDecodeError:
            return [ReadResourceContents(content=data, mime_type="application/octet-stream")]

    server.list_tools()(listed)
    server.call_tool(validate_input=False)(called)  # call() checks them
    server.read_resource()(read)
    return server


class Guard:
    """Lets a request through only with a token of the file, and notes whose it is."""

    def __init__(self, inner, tokens: Tokens):
        self.inner, self.tokens = inner, tokens

    async def __call__(self, scope, receive, send):
        given = [value for name, value in scope["headers"] if name == b"authorization"]
        kind, _, token = (given[0] if len(given) == 1 else b"").decode("latin-1").partition(" ")
        caller = self.tokens.caller(token.strip()) if kind.lower() == "bearer" else None
        if caller is None:
            reply = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        elif scope["method"] != "POST":  # no stream of the server's own and no session to end
            reply = Response(status_code=405, headers={"Allow": "POST"})
        else:
            return await self.inner({**scope, WHO: caller}, receive, send)
        await reply(scope, receive, send)


async def health(_) -> Response:
    return JSONResponse({"status": "ok"})


def validation(public_key: Path):
    async def endpoint(scope, receive, send):
        request = Request(scope, receive)
        try:
            scope[WHO].need(VALIDATE)
        except Refused as exc:
            return await JSONResponse({"error": str(exc)}, 403)(scope, receive, send)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > LARGEST_SNAPSHOT:
                return await JSONResponse({"error": "too large"}, 413)(scope, receive, send)
        try:
            found = await anyio.to_thread.run_sync(answer, bytes(body), public_key)
        except ValueError as exc:
            text = f"The request is not usable: {str(exc)[:500]}"
            return await JSONResponse({"error": text}, 422)(scope, receive, send)
        await JSONResponse(found)(scope, receive, send)

    return endpoint


def application(store: Store, tokens: Tokens, public_key: Path | None = None) -> Starlette:
    manager = StreamableHTTPSessionManager(
        protocol(store), json_response=True, stateless=True, max_request_body_size=LARGEST_REQUEST
    )

    @contextlib.asynccontextmanager
    async def lifespan(_):
        async with manager.run():
            yield

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/mcp", Guard(manager.handle_request, tokens)),
            *([Route("/v1/validate", Guard(validation(public_key), tokens))] if public_key else []),
        ],
    )


class Listener(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):
        yield  # two share the process, so neither takes the signals


async def serve_http(app: Starlette, host: str, port: int, tls: dict, health_port: int | None):
    common = {"host": host, "server_header": False, "log_config": None}
    config = uvicorn.Config(app, port=port, lifespan="on", timeout_graceful_shutdown=30, **common)
    if tls:
        config = uvicorn.Config(
            app,
            port=port,
            lifespan="on",
            timeout_graceful_shutdown=30,
            ssl_certfile=tls["cert"],
            ssl_keyfile=tls["key"],
            ssl_ca_certs=str(tls["ca"]),
            ssl_cert_reqs=ssl.CERT_REQUIRED,
            **common,
        )
    config.load()  # wrong certificates end the start here
    listeners = [Listener(config)]
    if health_port:
        probe = Starlette(routes=[Route("/health", health, methods=["GET"])])
        listeners.append(Listener(uvicorn.Config(probe, port=health_port, **common)))
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)

    async def renew():
        """Takes over a renewed certificate for new connections."""

        def stamp():
            return [os.stat(tls[name]).st_mtime_ns for name in ("cert", "key")]

        seen = stamp()
        while True:
            await asyncio.sleep(30)
            with contextlib.suppress(OSError):  # a pair that does not fit yet: try again later
                if (now := stamp()) != seen:
                    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(tls["cert"], tls["key"])
                    config.ssl.load_cert_chain(tls["cert"], tls["key"])
                    seen = now

    renewing = asyncio.create_task(renew()) if tls else None
    running = [asyncio.create_task(listener.serve()) for listener in listeners]
    stopping = asyncio.create_task(stop.wait())
    logger.info("serving on %s:%d", host, port)
    await asyncio.wait([stopping, *running], return_when=asyncio.FIRST_COMPLETED)
    for listener in listeners:
        listener.should_exit = True
    try:
        await asyncio.gather(*running)
    finally:
        for task in filter(None, (stopping, renewing)):
            task.cancel()


async def serve_stdio(store: Store, caller: Caller):
    server = protocol(store, caller)
    async with stdio_server() as (incoming, outgoing):
        await server.run(incoming, outgoing, server.create_initialization_options())


def loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="morphe-mcp", description=__doc__.splitlines()[0])
    parser.add_argument("--projects", type=Path, required=True, help="Directory of the projects")
    parser.add_argument("--state", type=Path, required=True, help="Candidates and artifacts")
    parser.add_argument("--stdio", action="store_true", help="Serve whoever started this program")
    parser.add_argument("--scope", action="append", choices=sorted(SCOPES), help="With --stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--tokens", type=Path, help="Token file, required for HTTP")
    parser.add_argument(
        "--receipt-public-key",
        type=Path,
        help="Serve /v1/validate using an Ed25519 PEM public key or trusted_keys.json ring",
    )
    parser.add_argument(
        "--trusted-keys",
        type=Path,
        help="Serve /v1/validate using a multi-key trusted_keys.json ring",
    )
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--tls-client-ca", type=Path)
    parser.add_argument("--health-port", type=int, help="Plain /health for probes, says nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    if not args.projects.is_dir():
        parser.error(f"{args.projects} is no directory")
    try:
        store = Store(args.projects, args.state)
        if args.stdio:
            caller = Caller(id="stdio", scopes=frozenset(args.scope or [READ]))
            asyncio.run(serve_stdio(store, caller))
            return 0
        if not args.tokens:
            parser.error("HTTP needs --tokens")
        tls = {"cert": args.tls_cert, "key": args.tls_key, "ca": args.tls_client_ca}
        if any(tls.values()) and not all(tls.values()):
            parser.error("TLS needs --tls-cert, --tls-key and --tls-client-ca")
        if not loopback(args.host) and not all(tls.values()):
            parser.error("A listener that others can reach needs TLS with client certificates")
        if args.receipt_public_key and args.trusted_keys:
            parser.error("Use either --receipt-public-key or --trusted-keys, not both")
        key_source = args.trusted_keys or args.receipt_public_key
        app = application(store, Tokens(args.tokens), key_source)
        if key_source:
            load_trusted_keys(key_source)
        tls = tls if all(tls.values()) else {}
        asyncio.run(serve_http(app, args.host, args.port, tls, args.health_port))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"morphe-mcp: {exc}\n")
    return 0
