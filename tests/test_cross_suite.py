"""Cross-suite contract and live E2E tests (MORPHE-008, MORPHE-009, MORPHE-010, #143)."""

import asyncio
import base64
import hashlib
import json
import shutil
import socket
import struct
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import jsonschema
import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from morphe.cli import main
from morphe.gates import init_project, sources
from morphe.receipt import sign

ROOT = Path(__file__).resolve().parents[1]
OIKOS_DIR = ROOT / "deploy" / "oikos"
EXAMPLE_NODE = ROOT / "examples" / "reference-node"
TECHNE_PROFILE = Path("/home/ik/Desktop/Projects/Techne/profiles/hardware-engineer.toml")
TECHNE_RESULT_SCHEMA = Path(
    "/home/ik/Desktop/Projects/Techne/profiles/results/hardware-engineer.json"
)
CHORA_BOARD_SCHEMA = Path("/home/ik/.cache/chora-split/Chora/schemas/chora.board-v1.json")

# Inline copy of Techne's hardware-engineer result schema so contract tests also run standalone.
HARDWARE_ENGINEER_RESULT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["approved", "candidate", "changes", "checks", "open"],
    "properties": {
        "approved": {"type": "boolean"},
        "candidate": {"type": "string", "minLength": 1, "maxLength": 500},
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["what", "before", "after"],
                "properties": {
                    "what": {"type": "string", "minLength": 1},
                    "before": {"type": "string", "minLength": 1},
                    "after": {"type": "string", "minLength": 1},
                },
            },
        },
        "checks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "status"],
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "status": {"type": "string", "minLength": 1},
                },
            },
        },
        "open": {"type": "array", "items": {"type": "string", "minLength": 1}},
    },
}

EXPECTED_TECHNE_MORPHE_TOOLS = {
    "build_parametric_cad",
    "check_assembly_interference",
    "render_orthographic_views",
    "run_eda_checks",
    "audit_bom",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_keypair(directory: Path) -> tuple[Path, Path]:
    key = Ed25519PrivateKey.generate()
    private, public = directory / "receipt.key", directory / "receipt.pub"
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


def _read_glb(path: Path) -> tuple[dict, dict[str, tuple[list[tuple[float, ...]], list[tuple]]]]:
    data = path.read_bytes()
    magic, version, total_len = struct.unpack_from("<4sII", data)
    assert (magic, version, total_len) == (b"glTF", 2, len(data))
    json_len, json_kind = struct.unpack_from("<I4s", data, 12)
    assert json_kind == b"JSON"
    document = json.loads(data[20 : 20 + json_len])
    bin_len, bin_kind = struct.unpack_from("<I4s", data, 20 + json_len)
    assert bin_kind == b"BIN\0"
    binary = data[20 + json_len + 8 : 20 + json_len + 8 + bin_len]
    meshes = {}
    for node in document["nodes"]:
        assert not ({"scale", "rotation", "matrix"} & set(node))
        if "mesh" not in node:
            continue
        (primitive,) = document["meshes"][node["mesh"]]["primitives"]
        pos_acc = document["accessors"][primitive["attributes"]["POSITION"]]
        pos_view = document["bufferViews"][pos_acc["bufferView"]]
        pos_chunk = binary[pos_view["byteOffset"] : pos_view["byteOffset"] + pos_view["byteLength"]]
        points = list(struct.iter_unpack("<3f", pos_chunk))
        idx_acc = document["accessors"][primitive["indices"]]
        idx_view = document["bufferViews"][idx_acc["bufferView"]]
        idx_chunk = binary[idx_view["byteOffset"] : idx_view["byteOffset"] + idx_view["byteLength"]]
        flat = [i for (i,) in struct.iter_unpack("<I", idx_chunk)]
        meshes[node["name"]] = (
            points,
            list(zip(flat[::3], flat[1::3], flat[2::3], strict=True)),
        )
    return document, meshes


def test_oikos_wave11_manifest_enforces_airgap_and_least_privilege():
    kustom = yaml.safe_load((OIKOS_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    assert set(kustom["resources"]) == {"morphe.yaml", "cilium-policy.yaml"}

    docs = list(yaml.safe_load_all((OIKOS_DIR / "morphe.yaml").read_text(encoding="utf-8")))
    by_kind = {}
    for doc in docs:
        by_kind.setdefault(doc["kind"], []).append(doc)

    (ns,) = by_kind["Namespace"]
    assert ns["metadata"]["name"] == "morphe"
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    assert ns["metadata"]["labels"]["oikos.io/mesh"] == "mtls"
    assert ns["metadata"]["labels"]["oikos.io/wave"] == "11"
    assert ns["metadata"]["labels"]["oikos.io/change"] == "OIKOS-018"

    (deploy,) = by_kind["Deployment"]
    pod_spec = deploy["spec"]["template"]["spec"]
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["enableServiceLinks"] is False
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    (container,) = pod_spec["containers"]
    cmd = container["command"]
    assert cmd[:2] == ["morphe", "serve"]
    for flag in (
        "--port",
        "8250",
        "--health-port",
        "8251",
        "--tokens",
        "--receipt-public-key",
        "--tls-cert",
        "--tls-key",
        "--tls-client-ca",
    ):
        assert flag in cmd
    sc = container["securityContext"]
    assert sc["readOnlyRootFilesystem"] is True
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]
    assert sc["seccompProfile"]["type"] == "RuntimeDefault"

    volumes = {v["name"]: v for v in pod_spec["volumes"]}
    assert volumes["clients"]["secret"]["defaultMode"] == 0o400
    assert "private" not in json.dumps(by_kind["ExternalSecret"]).lower()

    secrets = {s["metadata"]["name"]: s for s in by_kind["ExternalSecret"]}
    token_tpl = secrets["morphe-clients"]["spec"]["target"]["template"]["data"]["tokens.json"]
    assert '"morphe:read", "morphe:build"' in token_tpl
    assert "morphe:fabricate" not in token_tpl
    assert '"morphe:validate"' in token_tpl

    policy = yaml.safe_load((OIKOS_DIR / "cilium-policy.yaml").read_text(encoding="utf-8"))
    assert policy["kind"] == "CiliumNetworkPolicy"
    assert policy["spec"]["enableDefaultDeny"] == {"ingress": True, "egress": True}
    assert policy["spec"]["egress"] == []
    ingress_eps = policy["spec"]["ingress"][0]["fromEndpoints"]
    namespaces = {ep["matchLabels"]["k8s:io.kubernetes.pod.namespace"] for ep in ingress_eps}
    assert namespaces == {"techne", "praxis"}
    ports = policy["spec"]["ingress"][0]["toPorts"][0]["ports"]
    assert ports == [{"port": "8250", "protocol": "TCP"}]


def test_techne_hardware_engineer_profile_contract():
    pytest.importorskip("mcp", reason="Optional server extra unavailable")
    from morphe.server.tools import TOOLS

    assert EXPECTED_TECHNE_MORPHE_TOOLS < set(TOOLS)
    assert "verify_and_pack_fabrication" in TOOLS
    assert "verify_and_pack_fabrication" not in EXPECTED_TECHNE_MORPHE_TOOLS

    if TECHNE_PROFILE.is_file():
        profile = tomllib.loads(TECHNE_PROFILE.read_text(encoding="utf-8"))
        assert profile["name"] == "hardware-engineer"
        morphe_scopes = {
            scope.removeprefix("morphe/")
            for scope in profile["scopes"]
            if scope.startswith("morphe/")
        }
        assert morphe_scopes == EXPECTED_TECHNE_MORPHE_TOOLS
        assert "verify_and_pack_fabrication" not in morphe_scopes

    if TECHNE_RESULT_SCHEMA.is_file():
        schema = json.loads(TECHNE_RESULT_SCHEMA.read_text(encoding="utf-8"))
        sample = {
            "approved": True,
            "candidate": "a" * 64,
            "changes": [{"what": "base.opening_width", "before": "11.0", "after": "13.2"}],
            "checks": [{"name": "assembly.interference", "status": "PASS"}],
            "open": [],
        }
        jsonschema.validate(sample, schema)


@pytest.mark.integration
def test_chora_meter_scale_colliders_and_step_contract(tmp_path):
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    root = tmp_path / "chora-node"
    init_project(root, "chora-node")
    manifest = (root / "morphe.toml").read_text(encoding="utf-8") + """
[[anchor]]
name = "mount-bottom"
part = "plate"
at = [0, 0, -1.5]
normal = [0, 0, -1]
"""
    (root / "morphe.toml").write_text(manifest, encoding="utf-8")
    assert main(["export-fab", str(root)]) == 0

    glb_path = root / "build/export/fab/colliders.glb"
    document, meshes = _read_glb(glb_path)
    extras = document["asset"]["extras"]
    assert extras["schema"] == "morphe.colliders-v1"
    assert extras["unit"] == "m"
    assert extras["tolerance_m"] == pytest.approx(5e-5)

    # Box(40, 30, 3) mm -> glTF (x, z, -y) / 1000 in metres:
    # X in [-0.02, 0.02], Y in [-0.0015, 0.0015], Z in [-0.015, 0.015].
    points, triangles = meshes["plate"]
    low = [min(p[i] for p in points) for i in range(3)]
    high = [max(p[i] for p in points) for i in range(3)]
    assert low == pytest.approx([-0.02, -0.0015, -0.015], abs=1e-9)
    assert high == pytest.approx([0.02, 0.0015, 0.015], abs=1e-9)
    assert extras["envelope_m"]["min"] == pytest.approx(low, abs=1e-8)
    assert extras["envelope_m"]["max"] == pytest.approx(high, abs=1e-8)

    volume_m3 = 0.0
    for a, b, c in ([points[i] for i in tri] for tri in triangles):
        cross = [b[i - 2] * c[i - 1] - b[i - 1] * c[i - 2] for i in range(3)]
        volume_m3 += sum(x * y for x, y in zip(a, cross, strict=True)) / 6.0
    assert volume_m3 == pytest.approx(40e-3 * 30e-3 * 3e-3, rel=1e-6)

    (anchor,) = [n for n in document["nodes"] if n["extras"]["kind"] == "anchor"]
    assert anchor["translation"] == pytest.approx([0.0, -0.0015, 0.0], abs=1e-9)
    assert anchor["extras"]["normal"] == pytest.approx([0.0, -1.0, 0.0], abs=1e-9)

    if CHORA_BOARD_SCHEMA.is_file():
        chora_schema = json.loads(CHORA_BOARD_SCHEMA.read_text(encoding="utf-8"))
        board_doc = {
            "schema": "chora.board-v1",
            "name": "chora-node",
            "step": "cad/plate.step",
            "cell": [0.001, 0.001, 0.001],
            "air": {"temperature": 25.0, "film": 10.0},
            "materials": {"pla": {"conductivity": 0.13}},
            "solids": {"*": "pla"},
            "power": {"plate": {"watts": 0.5}},
        }
        jsonschema.validate(board_doc, chora_schema)


@pytest.mark.integration
def test_praxis_remote_validator_live_http_loop(tmp_path):
    pytest.importorskip("mcp", reason="Optional server extra unavailable")
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")

    projects = tmp_path / "projects"
    init_project(projects / "plate", "plate")
    export_dir = projects / "plate" / "build" / "export"
    assert main(["export-fab", str(projects / "plate"), "--output", str(export_dir)]) == 0

    private_key, public_key = _write_keypair(tmp_path)
    sign(export_dir, private_key)

    praxis_token = "p" * 40
    techne_token = "t" * 40
    tokens = tmp_path / "tokens.json"
    tokens.write_text(
        json.dumps(
            {
                praxis_token: {"client_id": "praxis", "scopes": ["morphe:validate"]},
                techne_token: {"client_id": "techne", "scopes": ["morphe:read", "morphe:build"]},
            }
        ),
        encoding="utf-8",
    )
    tokens.chmod(0o600)

    port = _free_port()
    cmd = [
        sys.executable,
        "-c",
        "from morphe.cli import main; raise SystemExit(main())",
        "serve",
        "--projects",
        str(projects),
        "--state",
        str(tmp_path / "state"),
        "--tokens",
        str(tokens),
        "--receipt-public-key",
        str(public_key),
        "--port",
        str(port),
    ]
    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).close()
                break
            except OSError:
                assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
                time.sleep(0.1)

        def post_validate(token: str, files: list[dict]) -> tuple[int, dict]:
            payload = {
                "schema": "praxis.validation-request",
                "schema_version": 1,
                "process_id": "proc-143",
                "attempt_id": "att-1",
                "snapshot_id": "snap-1",
                "check": {"check_id": "morphe.fab", "parameters": {"output": "export"}},
                "files": files,
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/validate",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        snapshot = [
            {
                "path": f"export/{p.relative_to(export_dir).as_posix()}",
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "content_base64": base64.b64encode(p.read_bytes()).decode("ascii"),
            }
            for p in sorted(export_dir.rglob("*"))
            if p.is_file()
        ]
        code, reply = post_validate(praxis_token, snapshot)
        assert code == 200
        assert reply["schema"] == "praxis.validation-result"
        assert reply["status"] == "pass"
        assert reply["reason"] == "morphe.receipt_verified"

        # Techne worker token cannot invoke Praxis validation endpoint
        forbidden_code, _ = post_validate(techne_token, snapshot)
        assert forbidden_code == 403

        # Tampering with exported 3MF inside snapshot must be refused
        tampered = []
        for entry in snapshot:
            if entry["path"].endswith("cad/plate.3mf"):
                bad = b"tampered-3mf"
                tampered.append(
                    {
                        "path": entry["path"],
                        "sha256": hashlib.sha256(bad).hexdigest(),
                        "content_base64": base64.b64encode(bad).decode("ascii"),
                    }
                )
            else:
                tampered.append(entry)
        t_code, t_reply = post_validate(praxis_token, tampered)
        assert t_code == 200
        assert t_reply["status"] == "fail"
        assert t_reply["reason"] == "morphe.receipt_refused"
        assert "cad/plate.3mf" in t_reply["stdout"]
    finally:
        proc.terminate()
        assert proc.wait(timeout=20) == 0


@pytest.mark.integration
def test_techne_hardware_engineer_live_3_turn_resolution(tmp_path):
    pytest.importorskip("mcp", reason="Optional server extra unavailable")
    pytest.importorskip("build123d", reason="Optional geometry extra unavailable")
    if not shutil.which("kicad-cli"):
        pytest.skip("KiCad unavailable")

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    projects = tmp_path / "projects"
    node = projects / "node"
    shutil.copytree(EXAMPLE_NODE, node, ignore=shutil.ignore_patterns("build", "*.kicad_prl"))
    manifest = node / "morphe.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "opening_width = 13.2, opening_bottom = 1.3",
            "opening_width = 11.0, opening_bottom = 3.0",
        ),
        encoding="utf-8",
    )
    before = sources(node)

    techne_token = "h" * 40
    tokens = tmp_path / "tokens.json"
    tokens.write_text(
        json.dumps(
            {
                techne_token: {
                    "client_id": "techne-hardware-engineer",
                    "scopes": ["morphe:read", "morphe:build"],
                }
            }
        ),
        encoding="utf-8",
    )
    tokens.chmod(0o600)

    port = _free_port()
    cmd = [
        sys.executable,
        "-c",
        "from morphe.cli import main; raise SystemExit(main())",
        "serve",
        "--projects",
        str(projects),
        "--state",
        str(tmp_path / "state"),
        "--tokens",
        str(tokens),
        "--port",
        str(port),
    ]
    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1).close()
                break
            except OSError:
                assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
                time.sleep(0.1)

        async def run_playbook() -> dict:
            headers = {"Authorization": f"Bearer {techne_token}"}
            url = f"http://127.0.0.1:{port}/mcp"
            async with streamablehttp_client(url, headers=headers) as (incoming, outgoing, _):
                async with ClientSession(incoming, outgoing) as session:
                    await session.initialize()
                    listed = {t.name for t in (await session.list_tools()).tools}
                    assert listed == EXPECTED_TECHNE_MORPHE_TOOLS

                    async def call(tool: str, **kwargs):
                        res = await session.call_tool(tool, kwargs)
                        return res.structuredContent, res.isError

                    changes, recorded_changes, history = {}, [], []
                    candidate = ""
                    for _ in range(3):
                        built, failed = await call(
                            "build_parametric_cad",
                            project="node",
                            **({"changes": changes} if changes else {}),
                        )
                        assert not failed and built["status"] == "PASS"
                        candidate = built["candidate"]
                        now = built["parameters"]["base"]
                        checked, _ = await call(
                            "check_assembly_interference", project="node", candidate=candidate
                        )
                        views, _ = await call(
                            "render_orthographic_views", project="node", candidate=candidate
                        )
                        assert views["status"] == checked["status"]
                        history.append(checked["status"])
                        if checked["status"] == "PASS":
                            break
                        hit = [f for f in checked["findings"] if "boxes_mm" in f]
                        lows = [low for f in hit for low, _ in f["boxes_mm"]]
                        highs = [high for f in hit for _, high in f["boxes_mm"]]
                        if len(history) == 1:
                            span = max(h[1] for h in highs) - min(low[1] for low in lows)
                            new_w = round(span + 0.6, 2)
                            recorded_changes.append(
                                {
                                    "what": "base.opening_width",
                                    "before": str(now["opening_width"]),
                                    "after": str(new_w),
                                }
                            )
                            changes = {"base": {"opening_width": new_w}}
                        else:
                            new_b = round(min(low[2] for low in lows) - 0.3, 2)
                            recorded_changes.append(
                                {
                                    "what": "base.opening_bottom",
                                    "before": str(now["opening_bottom"]),
                                    "after": str(new_b),
                                }
                            )
                            changes["base"]["opening_bottom"] = new_b

                    eda, eda_err = await call("run_eda_checks", project="node", candidate=candidate)
                    bom, bom_err = await call("audit_bom", project="node", candidate=candidate)
                    assert not eda_err and eda["status"] == "PASS"
                    assert not bom_err and bom["status"] == "PASS"

                    # hardware-engineer scope must NOT be able to pack fabrication directly
                    pack_res, pack_err = await call(
                        "verify_and_pack_fabrication", project="node", candidate=candidate
                    )
                    assert pack_err and "morphe:fabricate" in pack_res["error"]

                    assert history == ["FAIL", "FAIL", "PASS"]
                    return {
                        "approved": True,
                        "candidate": candidate,
                        "changes": recorded_changes,
                        "checks": [
                            {"name": "assembly.interference", "status": "PASS"},
                            {"name": "run_eda_checks", "status": eda["status"]},
                            {"name": "audit_bom", "status": bom["status"]},
                        ],
                        "open": [],
                    }

        result = asyncio.run(run_playbook())
        schema = (
            json.loads(TECHNE_RESULT_SCHEMA.read_text(encoding="utf-8"))
            if TECHNE_RESULT_SCHEMA.is_file()
            else HARDWARE_ENGINEER_RESULT_SCHEMA
        )
        jsonschema.validate(result, schema)
        assert sources(node) == before
    finally:
        proc.terminate()
        assert proc.wait(timeout=20) == 0
