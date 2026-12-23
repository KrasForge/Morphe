"""Compares general and agent-directed routing on the same boards.

    python -m research.routing.run WORK --freerouting FREEROUTING.jar [--output FILE]

general:  Freerouting routes everything.
directed: the critical nets follow research/routing/directed/*.json, locked; Freerouting then
          routes the rest. An agent wrote those files.

Needs KiCad 10 with its Python, Java and bubblewrap. The router runs without network access.
"""

import argparse
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from morphe.models.provenance import file_digest
from research.routing.measure import measure

HERE = Path(__file__).parent
NAMES = ("clock", "analog", "buck", "pair")


def boards(*arguments) -> None:
    command = ["/usr/bin/python3", str(HERE / "boards.py"), *map(str, arguments)]
    subprocess.run(command, check=True, timeout=120, capture_output=True)


def route(board: Path, jar: Path, work: Path) -> float:
    """Writes work/routed.kicad_pcb and returns the seconds that the router took."""
    work = work.resolve()
    (work / "home").mkdir(parents=True)
    boards("dsn", board, work / "in.dsn")
    sandbox = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    sandbox += [
        "--bind",
        str(work),
        str(work),
        "--unshare-net",
        "--setenv",
        "HOME",
        str(work / "home"),
    ]
    java = ["java", "-Xmx700m", f"-Duser.home={work / 'home'}", "-Djava.io.tmpdir=/tmp"]
    files = ["-de", str(work / "in.dsn"), "-do", str(work / "out.ses"), "-mp", "30", "-mt", "1"]
    start = time.monotonic()
    done = subprocess.run(
        [*sandbox, *java, "-jar", str(jar.resolve()), "--gui.enabled=false", *files],
        timeout=300,
        capture_output=True,
        text=True,
        check=False,
    )
    seconds = time.monotonic() - start
    (work / "log.txt").write_text(done.stdout + done.stderr)
    if done.returncode or not (work / "out.ses").is_file():
        raise RuntimeError(f"No route for {board.name}, see {work / 'log.txt'}")
    shutil.copyfile(board.with_suffix(".kicad_pro"), work / "routed.kicad_pro")
    boards("ses", board, work / "out.ses", work / "routed.kicad_pcb")
    return seconds


def general(name: str, work: Path, jar: Path) -> dict:
    target = work / "general" / name
    seconds = route(work / "boards" / name / f"{name}.kicad_pcb", jar, target)
    return {"router_s": round(seconds, 1), **measure(name, target / "routed.kicad_pcb")}


def directed(name: str, work: Path, jar: Path) -> dict:
    target = work / "directed" / name
    source = work / "boards" / name / f"{name}.kicad_pcb"
    prepared = work / "prepared" / f"{name}.kicad_pcb"
    prepared.parent.mkdir(exist_ok=True)
    boards("routes", source, HERE / "directed" / f"{name}.json", prepared)
    shutil.copyfile(source.with_suffix(".kicad_pro"), prepared.with_suffix(".kicad_pro"))
    seconds = route(prepared, jar, target)
    return {"router_s": round(seconds, 1), **measure(name, target / "routed.kicad_pcb")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("--freerouting", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    work = arguments.work.resolve()
    work.mkdir(parents=True)
    boards("build", work / "boards")
    with ThreadPoolExecutor(2) as pool:
        tasks = {
            (name, way.__name__): pool.submit(way, name, work, arguments.freerouting)
            for name in NAMES
            for way in (general, directed)
        }
        results: dict = {name: {} for name in NAMES}
        for (name, way), task in tasks.items():
            results[name][way] = task.result()
    report = {
        "router": arguments.freerouting.name,
        "router_sha256": file_digest(arguments.freerouting),
        "boards": results,
    }
    text = json.dumps(report, indent=2) + "\n"
    if arguments.output:
        arguments.output.write_text(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
