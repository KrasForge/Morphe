"""Qualifies an installed KiCad MCP server for the five operations that Morphe allows.

Usage: python scripts/qualify_kicad_mcp.py SERVER_DIRECTORY NEW_OUTPUT_DIRECTORY
Works on a disposable copy of the outline fixture and never opens a project.
"""

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from morphe.kicad.mcp import DesignerTools, MCPProfile, StdioTransport
from morphe.kicad.snapshot import capture
from morphe.kicad.workflow import mutate_verify
from morphe.models.provenance import file_digest

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/integrations"
FILES = {
    "npm_lock_sha256": ("kicad-mcp-package-lock.json", "package-lock.json"),
    "npm_manifest_sha256": ("kicad-mcp-package.json", "package.json"),
}
BOARD = Path("outline.kicad_pcb")


def installed(server: Path) -> dict[str, str]:
    """The checkout has to be the pinned commit with exactly Morphe's dependency files."""
    pinned = json.loads((CONFIG / "qualification.json").read_text())["commit"]
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=server, capture_output=True, text=True, check=True
    ).stdout.strip()
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=server,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    if commit != pinned or any(
        line and line[3:] not in {"package.json", "package-lock.json"} for line in changed
    ):
        raise ValueError("The server differs from the pinned commit")
    digests = {}
    for key, (ours, theirs) in FILES.items():
        digests[key] = file_digest(CONFIG / ours)
        if file_digest(server / theirs) != digests[key]:
            raise ValueError(f"{theirs} is not the one in config/integrations")
    requirements = CONFIG / "kicad-mcp-requirements.txt"
    digests["python_requirements_sha256"] = file_digest(requirements)
    wanted = {line.strip() for line in requirements.read_text().splitlines() if line.strip()}
    found = subprocess.run(
        [
            str(server / "venv/bin/python"),
            "-c",
            "import sys, importlib.metadata as m\n"
            "for line in sys.argv[1:]:\n"
            " name = line.split('==')[0]\n"
            " print(name + '==' + m.version(name))",
            *sorted(wanted),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    if set(found) != wanted:
        raise ValueError(f"Other Python packages are installed: {sorted(set(found) ^ wanted)}")
    return digests


def qualify(server: Path, output: Path) -> dict:
    digests = installed(server)
    output.mkdir(parents=True)
    work = output.resolve() / "board"
    work.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(ROOT / "tests/fixtures/kicad" / f"outline{suffix}", work)
    profile = json.loads((CONFIG / "kicad-mcp.json").read_text())
    profile["command"] = [
        part.replace("${MORPHE_KICAD_MCP_ROOT}", str(server)) for part in profile["command"]
    ]
    profile = MCPProfile.model_validate(profile)
    os.environ.update(KICAD_BACKEND="swig", KICAD_AUTO_LAUNCH="false", KICAD_MCP_LOG_LEVEL="error")
    before = capture(work, (BOARD,), "qualification")
    results = {}
    with StdioTransport(profile.command, timeout=60) as transport:
        tools = DesignerTools(profile, transport)  # refuses a changed tool inventory

        def call(operation: str, **arguments) -> str:
            reply = tools.call(operation, arguments, allow_write=True)
            return " ".join(part.get("text", "") for part in reply.get("content", []))

        for attempt in range(30):  # only this read is repeated, never a change
            try:
                results["backend.read"] = call("backend.read")
                break
            except RuntimeError:
                if attempt == 29:
                    raise
                time.sleep(1)
        results["board.open"] = call("board.open", boardPath=str(work / BOARD))
        results["board.read"] = call("board.read")

        def route() -> None:
            call(
                "board.route",
                start={"x": 5, "y": 5, "unit": "mm"},
                end={"x": 15, "y": 5, "unit": "mm"},
                layer="F.Cu",
                width=0.25,
                net="",
            )
            call("board.save")

        mutation = mutate_verify(work, (BOARD,), "qualification", route, output / "drc")
    if mutation.after is None:
        raise RuntimeError("The saved board cannot be read")
    added = len(mutation.after.objects("segment")) - len(before.objects("segment"))
    drc = [f"{r.status.value} {r.check_id}: {r.message}" for r in mutation.verification.results]
    if added != 1:
        raise RuntimeError(f"Expected one saved trace, found {added}: {drc}")
    if not any("Track has unconnected end" in line for line in drc):
        raise RuntimeError(f"The independent DRC missed the loose end: {drc}")
    kicad = subprocess.run(["kicad-cli", "version"], capture_output=True, text=True, check=True)
    result = {
        **digests,
        "kicad_cli": kicad.stdout.strip(),
        "inventory_digest": profile.inventory_digest,
        "operations": {name: json.loads(text) for name, text in results.items()},
        "saved_traces": added,
        "independent_drc": drc,
    }
    (output / "qualification.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", type=Path)
    parser.add_argument("output", type=Path)
    arguments = parser.parse_args()
    print(json.dumps(qualify(arguments.server.resolve(), arguments.output), indent=2))
