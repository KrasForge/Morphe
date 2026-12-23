"""Boards with one known defect each, for evaluating the visual review rubric.

    python -m research.visual_defects OUTPUT [--seed N]

Writes OUTPUT/case-NN/{top,bottom,isometric}.png in random order and OUTPUT/key.json with the
defects and what KiCad's own rule check finds. A blind reviewer does not open the key.
Needs KiCad 10. The boards are variants of examples/reference-node; no real product.
"""

import argparse
import json
import random
import re
import secrets
import shutil
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from morphe.kicad import KiCadCLI
from morphe.kicad.visual import render_board

NODE = Path(__file__).parents[1] / "examples/reference-node"
LABELS = (("U1", 25, 10.7), ("U2", 40, 14.6), ("HOST", 12, 26), ("C14", 21.5, 4))


# The parser of the package drops the quotes. To write a board back they have to stay.
def read(text: str) -> list:
    root: list = []
    stack = [root]
    for token in re.findall(r'"(?:\\.|[^"\\])*"|[()]|[^\s()]+', text):
        if token == "(":
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif token == ")":
            stack.pop()
        else:
            stack[-1].append(token)
    return root[0]


def write(tree) -> str:
    return tree if isinstance(tree, str) else "(" + " ".join(map(write, tree)) + ")"


def child(tree: list, name: str) -> list:
    return next(n for n in tree if isinstance(n, list) and n[0] == name)


def part(board: list, reference: str) -> list:
    wanted = ["property", '"Reference"', f'"{reference}"']
    return next(
        n
        for n in board
        if n[0] == "footprint" and any(isinstance(p, list) and p[:3] == wanted for p in n)
    )


def move(board: list, reference: str, x: float, y: float, angle: float = 0) -> None:
    footprint = part(board, reference)
    child(footprint, "at")[1:] = [f"{x:g}", f"{y:g}", f"{angle:g}"]
    for pad in (n for n in footprint if n[0] == "pad"):
        child(pad, "at")[3:] = [f"{angle:g}"]  # KiCad stores the angle of a pad on the board


def label(board: list, text: str, x: float, y: float, size: float = 1.2, mirror=False) -> None:
    effects = f"(effects (font (size {size} {size}) (thickness {size * 0.15:g}))"
    effects += " (justify mirror))" if mirror else ")"
    board.append(read(f'(gr_text "{text}" (at {x} {y} 0) (layer "F.SilkS") {effects})'))


def unlabel(board: list, text: str) -> None:
    board.remove(next(n for n in board if n[:2] == ["gr_text", f'"{text}"']))


def reroute(board: list, start: tuple, end: tuple, points: list[tuple]) -> None:
    """Replaces one straight track with a way over other points."""
    ends = [[f"{v:g}" for v in p] for p in (start, end)]
    old = next(
        n
        for n in board
        if n[0] == "segment" and [child(n, "start")[1:], child(n, "end")[1:]] == ends
    )
    board.remove(old)
    way = [start, *points, end]
    for a, b in zip(way, way[1:], strict=False):
        board.append(
            [
                "segment",
                ["start", *(f"{v:g}" for v in a)],
                ["end", *(f"{v:g}" for v in b)],
                child(old, "width"),
                child(old, "layer"),
                child(old, "net"),
            ]
        )


def clean(board: list) -> None:
    pass


def clean_other_text(board: list) -> None:
    label(board, "REV A", 25, 32)


def clean_part_moved(board: list) -> None:
    unlabel(board, "C14")
    label(board, "47u", 21.5, 4)


def connector_backwards(board: list) -> None:
    """The body opens into the board; pads and tracks stay as they are."""
    footprint = part(board, "J1")
    for shape in footprint:
        if isinstance(shape, list) and shape[0].startswith("fp_"):
            for corner in ("start", "end"):
                node = child(shape, corner)
                node[1:] = [f"{-float(v):g}" for v in node[1:]]
    child(child(child(footprint, "model"), "rotate"), "xyz")[1:] = ["0", "0", "180"]


def capacitor_far_away(board: list) -> None:
    move(board, "C1", 24, 30)


def part_at_odd_angle(board: list) -> None:
    move(board, "C2", 34, 9, 33)


def label_under_part(board: list) -> None:
    unlabel(board, "U1")
    label(board, "U1", 25, 17.5)


def label_mirrored(board: list) -> None:
    unlabel(board, "HOST")
    label(board, "HOST", 12, 26, mirror=True)


def label_tiny(board: list) -> None:
    unlabel(board, "U2")
    label(board, "U2", 40, 14.6, size=0.3)


def parts_overlap(board: list) -> None:
    move(board, "C2", 35.2, 9)


def part_over_hole(board: list) -> None:
    move(board, "C14", 6, 4.5)


def detour(board: list) -> None:
    way = [(29.5, 16.865), (29.5, 28), (39, 28), (39, 18.9), (37.2, 18.9), (37.2, 16.865)]
    reroute(board, (28.5, 16.865), (38, 16.865), way)


def detour_under_part(board: list) -> None:
    way = [(20, 16.865), (20, 18), (26, 18), (26, 16.865)]
    reroute(board, (18.945, 16.865), (21.5, 16.865), way)


def pads_swapped(board: list) -> None:
    """Purely electrical: the two data lines are exchanged at the sensor."""
    pads = {n[1]: n for n in part(board, "U2") if n[0] == "pad"}
    one, two = child(pads['"1"'], "net"), child(pads['"2"'], "net")
    one[1], two[1] = two[1], one[1]


# name: change, category of the rubric (None: no defect), affected objects, can it be seen
CASES: dict[str, tuple[Callable, str | None, tuple[str, ...], bool]] = {
    "clean": (clean, None, (), False),
    "clean-other-text": (clean_other_text, None, (), False),
    "clean-value-label": (clean_part_moved, None, (), False),
    "connector-backwards": (connector_backwards, "connector-direction", ("J1",), True),
    "capacitor-far-away": (capacitor_far_away, "placement", ("C1",), True),
    "part-at-odd-angle": (part_at_odd_angle, "placement", ("C2",), True),
    "label-under-part": (label_under_part, "silkscreen", ("U1",), True),
    "label-mirrored": (label_mirrored, "silkscreen", ("HOST",), True),
    "label-tiny": (label_tiny, "silkscreen", ("U2",), True),
    "parts-overlap": (parts_overlap, "overlap", ("C2", "R1"), True),
    "part-over-hole": (part_over_hole, "obstruction", ("C14", "H1"), True),
    "detour": (detour, "routing", ("SDA",), True),
    "detour-under-part": (detour_under_part, "routing", ("RX",), False),
    "pads-swapped": (pads_swapped, "routing", ("U2",), False),
}


def build(name: str, directory: Path) -> Path:
    """The project of the reference node with labels and the defect."""
    shutil.copytree(NODE, directory)
    path = directory / "node.kicad_pcb"
    board = read(path.read_text())
    for text, x, y in LABELS:
        label(board, text, x, y)
    CASES[name][0](board)
    path.write_text(write(board) + "\n")
    return path


def rule_check(board: Path, output: Path) -> Counter:
    result = KiCadCLI().check("drc", board, output)
    if result.error or not output.is_file():
        raise RuntimeError(f"No rule check: {result.error or result.stderr}")
    report = json.loads(output.read_text())
    found = [*report["violations"], *report["unconnected_items"]]
    return Counter(f"{v['severity']}:{v['type']}" for v in found)


def generate(output: Path, seed: int) -> None:
    output.mkdir(parents=True)
    names = list(CASES)
    random.Random(seed).shuffle(names)

    def one(item: tuple[int, str]) -> dict:
        number, name = item
        case = f"case-{number:02d}"
        board = build(name, output / "boards" / case)
        report = render_board(board, output / case)
        if any(r.status == "ERROR" for r in report.results):
            raise RuntimeError(f"{case} was not rendered")
        _, category, objects, visible = CASES[name]
        rules = rule_check(board, output / "boards" / f"{case}-drc.json")
        return {
            "case": case,
            "defect": name,
            "category": category,
            "objects": objects,
            "visible": visible,
            "drc": dict(sorted(rules.items())),
        }

    with ThreadPoolExecutor(2) as pool:
        key = list(pool.map(one, enumerate(names, start=1)))
    base = Counter(next(k["drc"] for k in key if k["defect"] == "clean"))
    for entry in key:
        entry["drc_new"] = dict(Counter(entry["drc"]) - base)
    text = json.dumps({"seed": seed, "cases": key}, indent=2) + "\n"
    (output / "key.json").write_text(text)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed", type=int, default=None)
    arguments = parser.parse_args()
    generate(
        arguments.output,
        secrets.randbelow(2**32) if arguments.seed is None else arguments.seed,
    )
    print(f"{len(CASES)} cases in {arguments.output}")
