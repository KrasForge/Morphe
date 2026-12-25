"""Contract tests for the air-gapped OCI container image and Oikos deployment manifest."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "deploy/oci/Dockerfile"
SMOKE = ROOT / "deploy/oci/smoke.sh"
OIKOS_MANIFEST = ROOT / "deploy/oikos/morphe.yaml"


def _logical_lines(text: str) -> list[str]:
    """Joins Dockerfile line continuations while preserving instruction boundaries."""
    lines: list[str] = []
    buf = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            lines.append((buf + stripped).strip())
            buf = ""
    if buf.strip():
        lines.append(buf.strip())
    return lines


def test_dockerfile_installs_bubblewrap_and_ngspice_deterministically():
    text = DOCKERFILE.read_text(encoding="utf-8")
    instructions = _logical_lines(text)

    # All external base images must be digest-pinned.
    from_lines = [line for line in instructions if line.startswith("FROM ")]
    stages: set[str] = set()
    for line in from_lines:
        parts = line.split()
        image = parts[1]
        if image not in stages:
            assert re.search(r"@sha256:[0-9a-f]{64}$", image), f"Unpinned base image: {line}"
        if "AS" in parts:
            stages.add(parts[parts.index("AS") + 1])

    # Every remote ADD must verify a SHA-256 checksum.
    add_lines = [line for line in instructions if line.startswith("ADD ")]
    assert add_lines
    for line in add_lines:
        assert re.search(r"--checksum=sha256:[0-9a-f]{64}", line), f"Unpinned ADD: {line}"

    # Base layer uses Debian snapshot, installs bubblewrap & ngspice without recommends,
    # verifies tool versions, and removes apt caches.
    apt_runs = [line for line in instructions if "apt-get" in line and "install" in line]
    assert len(apt_runs) == 1
    apt_run = apt_runs[0]
    assert "snapshot.debian.org" in apt_run
    assert "--no-install-recommends" in apt_run
    install_match = re.search(r"install\s+[^;]+", apt_run)
    assert install_match is not None
    packages = set(install_match.group(0).split())
    for required in ("bubblewrap", "ngspice", "gmsh", "ca-certificates"):
        assert required in packages, f"Missing required OCI package: {required}"

    for check in ("bwrap --version", "ngspice --version", "gmsh --version", "ccx -v"):
        assert check in apt_run, f"Missing build-time tool verification: {check}"
    assert "/var/lib/apt/lists/*" in apt_run
    assert "/var/cache/apt" in apt_run

    # Air-gapped Python build uses locked dependencies with no runtime downloads.
    assert "UV_PYTHON_DOWNLOADS=never" in text
    uv_runs = [line for line in instructions if "uv sync" in line]
    assert uv_runs and all("--locked" in line and "--no-cache" in line for line in uv_runs)

    # Final runtime stage must drop privileges to non-root UID/GID 1000.
    user_lines = [line for line in instructions if line.startswith("USER ")]
    assert user_lines[-1] == "USER 1000:1000"


def test_smoke_script_checks_airgapped_tools():
    text = SMOKE.read_text(encoding="utf-8")
    for required in (
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "bwrap --version",
        "ngspice --version",
        "gmsh --version",
        "kicad-cli version",
    ):
        assert required in text, f"Missing smoke check requirement: {required}"


def test_oikos_manifest_preserves_restricted_non_root_security_context():
    docs = list(yaml.safe_load_all(OIKOS_MANIFEST.read_text(encoding="utf-8")))
    deployments = [d for d in docs if isinstance(d, dict) and d.get("kind") == "Deployment"]
    assert len(deployments) == 1
    pod_spec = deployments[0]["spec"]["template"]["spec"]
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    assert pod_spec["securityContext"]["runAsUser"] == 1000
    container = pod_spec["containers"][0]
    ctx = container["securityContext"]
    assert ctx["allowPrivilegeEscalation"] is False
    assert ctx["readOnlyRootFilesystem"] is True
    assert ctx["runAsNonRoot"] is True
    assert ctx["capabilities"]["drop"] == ["ALL"]
