"""Consistent top/bottom/isometric PNG artifacts; vision remains supplementary."""

import os
import re
from pathlib import Path
from typing import Literal

from pydantic import Field

from morphe.kicad import CAMERAS, Camera, KiCadCLI
from morphe.kicad.snapshot import nodes, parse_sexpr
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport
from morphe.models.provenance import file_digest

LIBRARY = Path("/usr/share/kicad/3dmodels")
MODEL_FILES = {".step", ".stp", ".wrl", ".igs", ".iges"}
NEEDED_LAYERS = ("F.Cu", "B.Cu", "F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "Edge.Cuts")

Point = tuple[float, float]


class View(StrictModel):
    file: str
    sha256: str
    camera: Camera


class ViewSet(StrictModel):
    schema_: Literal["morphe.views-v1"] = Field(default="morphe.views-v1", alias="schema")
    board: str
    board_sha256: str
    tool_version: str
    outline_mm: tuple[Point, Point] | None = Field(
        description="Smallest and largest corner of Edge.Cuts in the coordinates of the board file"
    )
    drill_origin_mm: Point
    grid_origin_mm: Point
    layers_shown: tuple[str, ...]
    layers_hidden: tuple[str, ...]
    models_drawn: dict[str, dict[str, str]] = Field(description="Reference: model file: SHA-256")
    models_missing: dict[str, str] = Field(description="Reference: reason")
    models_exempt: dict[str, str] = Field(description="Reference: reason given by the caller")
    views: dict[str, View]


def _numbers(tree: list, name: str) -> list[Point]:
    return [(float(n[1]), float(n[2])) for n in nodes(tree, name) if len(n) >= 3]


def _circle(a: Point, b: Point, c: Point) -> tuple[Point, float] | None:
    """Centre and radius of the circle through three points."""
    d = 2 * (a[0] * (b[1] - c[1]) + b[0] * (c[1] - a[1]) + c[0] * (a[1] - b[1]))
    if abs(d) < 1e-9:
        return None
    squares = [p[0] ** 2 + p[1] ** 2 for p in (a, b, c)]
    x = (squares[0] * (b[1] - c[1]) + squares[1] * (c[1] - a[1]) + squares[2] * (a[1] - b[1])) / d
    y = (squares[0] * (c[0] - b[0]) + squares[1] * (a[0] - c[0]) + squares[2] * (b[0] - a[0])) / d
    return (x, y), ((a[0] - x) ** 2 + (a[1] - y) ** 2) ** 0.5


def _arc(start: Point, middle: Point, end: Point) -> list[Point]:
    """The ends of an arc and those extremes of its circle that lie on it."""
    circle = _circle(start, middle, end)
    points = [start, middle, end]
    if circle is None:
        return points

    def side(p: Point) -> float:
        return (end[0] - start[0]) * (p[1] - start[1]) - (end[1] - start[1]) * (p[0] - start[0])

    (x, y), r = circle
    extremes = [(x + r, y), (x - r, y), (x, y + r), (x, y - r)]
    return points + [p for p in extremes if side(p) * side(middle) > 0]


def outline(board: list) -> tuple[Point, Point] | None:
    """Bounding box of the drawings on Edge.Cuts; those inside footprints are not counted."""
    points: list[Point] = []
    for item in board:
        if not isinstance(item, list) or ["layer", "Edge.Cuts"] not in item:
            continue
        kind = item[0]
        ends = {
            n: _numbers(item, n)[0] for n in ("start", "mid", "end", "center") if _numbers(item, n)
        }
        if kind in {"gr_line", "gr_rect"}:
            points += [ends["start"], ends["end"]]
        elif kind == "gr_arc":
            points += _arc(ends["start"], ends["mid"], ends["end"])
        elif kind == "gr_circle":
            (x, y), (a, b) = ends["center"], ends["end"]
            r = ((x - a) ** 2 + (y - b) ** 2) ** 0.5
            points += [(x - r, y - r), (x + r, y + r)]
        elif kind in {"gr_poly", "gr_curve"}:
            points += _numbers(item, "xy")  # A curve stays inside its control points.
    if not points:
        return None
    xs, ys = zip(*points, strict=True)
    return (min(xs), min(ys)), (max(xs), max(ys))


def layers(board: list) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Names of the layers that the plot settings show and hide; None if there are none."""
    table = next((n for n in board if isinstance(n, list) and n[:1] == ["layers"]), [])
    selected = next(nodes(board, "layerselection"), None)
    if selected is None or not re.fullmatch(r"0x[0-9a-fA-F_]+", str(selected[1])):
        return None
    bits = int(selected[1].replace("_", ""), 16)
    shown, hidden = [], []
    for layer in table[1:]:
        (shown if bits >> int(layer[0]) & 1 else hidden).append(layer[1])
    return tuple(shown), tuple(hidden)


def _model_file(name: str, root: Path) -> Path | None:
    """The file KiCad would draw. Files outside of the project do not reach its copy."""
    variable = re.fullmatch(r"\$\{KICAD\d+_3DMODEL_DIR\}/(.+)", name)
    if variable:
        library = Path(os.environ.get("KICAD10_3DMODEL_DIR", LIBRARY))
        path = library / variable.group(1)
        return path if path.is_file() else None
    path = Path(name.replace("${KIPRJMOD}", str(root)))
    if "$" in str(path):
        return None
    path = (path if path.is_absolute() else root / path).resolve()
    inside = path.is_relative_to(root) and path.suffix in MODEL_FILES
    return path if inside and path.is_file() else None


def models(board: list, root: Path) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """What is drawn and what is missing, by reference."""
    drawn: dict[str, dict[str, str]] = {}
    missing: dict[str, str] = {}
    for index, footprint in enumerate(nodes(board, "footprint")):
        reference = next(
            (p[2] for p in nodes(footprint, "property") if p[1:2] == ["Reference"] and p[2:]), ""
        )
        if not reference or reference in drawn or reference in missing:
            reference = f"{reference or 'footprint'}#{index}"
        assigned = [m for m in nodes(footprint, "model") if len(m) > 1]
        if not assigned:
            missing[reference] = "No model assigned"
            continue
        faults, files = [], {}
        for model in assigned:
            path = _model_file(model[1], root)
            if any(n == ["hide", "yes"] or n == ["hide"] for n in model if isinstance(n, list)):
                faults.append(f"Hidden: {model[1]}")
            elif path is None:
                faults.append(f"Not available to KiCad: {model[1]}")
            else:
                files[model[1]] = file_digest(path)
        if faults:
            missing[reference] = "; ".join(faults)
        else:
            drawn[reference] = files
    return drawn, missing


def _result(name: str, title: str, status: CheckStatus, message: str, **more) -> CheckResult:
    return CheckResult(
        check_id=f"visual.pcb.{name}",
        name=title,
        status=status,
        message=message,
        source="kicad-cli 3D renderer",
        **more,
    )


def render_board(
    board: Path,
    output: Path,
    adapter: KiCadCLI | None = None,
    *,
    exemptions: dict[str, str] | None = None,
) -> VerificationReport:
    """`exemptions` maps references that need no 3D model to the reason."""
    exemptions = exemptions or {}
    if any(not reason.strip() for reason in exemptions.values()):
        raise ValueError("A model exemption needs a reason")
    output.mkdir(parents=True, exist_ok=False)
    adapter = adapter or KiCadCLI(timeout=120)
    source_hash = file_digest(board)
    tree = parse_sexpr(board.read_text())
    checks = []
    views: dict[str, View] = {}
    version = None
    for view, camera in CAMERAS.items():
        target = output / f"{view}.png"
        result = adapter.render(board, target, view=view)
        if result.tool_version is None:
            checks = [
                _result(
                    "renderer",
                    "PCB renderer",
                    CheckStatus.ERROR,
                    f"No usable renderer: {result.error or 'unknown version'}",
                    evidence=(result.model_dump_json(),),
                )
            ]
            break
        version = result.tool_version
        valid = (
            not result.error
            and result.exit_code == 0
            and target.is_file()
            and target.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
            and result.artifact_hashes.get(str(target.resolve())) == file_digest(target)
            and file_digest(board) == source_hash
        )
        checks.append(
            _result(
                view,
                f"PCB {view} rendering",
                CheckStatus.PASS if valid else CheckStatus.ERROR,
                "Native PCB render generated; not engineering approval"
                if valid
                else result.error or "Missing/invalid/changed render artifact",
                evidence=(result.model_dump_json(),),
            )
        )
        if valid:
            views[view] = View(file=target.name, sha256=file_digest(target), camera=camera)
    if version is not None:
        checks += _describe(tree, board, source_hash, version, views, exemptions, output)
    report = VerificationReport(results=tuple(checks))
    (output / "renders.json").write_text(report.model_dump_json(indent=2))
    return report


def _describe(tree, board, source_hash, version, views, exemptions, output) -> list[CheckResult]:
    drawn, missing = models(tree, board.resolve().parent)
    exempt = {r: exemptions[r] for r in missing if r in exemptions}
    missing = {r: reason for r, reason in missing.items() if r not in exempt}
    selection = layers(tree)
    shown, hidden = selection or ((), ())
    unseen = [layer for layer in NEEDED_LAYERS if layer not in shown]
    origins = {
        n: (_numbers(tree, n) or [(0.0, 0.0)])[0] for n in ("aux_axis_origin", "grid_origin")
    }
    described = ViewSet(
        board=board.name,
        board_sha256=source_hash,
        tool_version=version,
        outline_mm=outline(tree),
        drill_origin_mm=origins["aux_axis_origin"],
        grid_origin_mm=origins["grid_origin"],
        layers_shown=shown,
        layers_hidden=hidden,
        models_drawn=drawn,
        models_missing=missing,
        models_exempt=exempt,
        views=views,
    )
    (output / "views.json").write_text(described.model_dump_json(indent=2, by_alias=True) + "\n")
    evidence = (f"views.json sha256:{file_digest(output / 'views.json')}",)
    return [
        _result(
            "models",
            "3D models in the images",
            CheckStatus.WARN if missing else CheckStatus.PASS,
            "The images do not show: " + "; ".join(f"{r} ({why})" for r, why in missing.items())
            if missing
            else f"{len(drawn)} parts drawn, {len(exempt)} exempt; the models may still be wrong",
            affected_objects=tuple(missing),
            evidence=evidence,
        ),
        _result(
            "layers",
            "Layers in the images",
            CheckStatus.SKIP
            if selection is None
            else CheckStatus.WARN
            if unseen
            else CheckStatus.PASS,
            "The board has no plot settings: visible layers unknown"
            if selection is None
            else f"Hidden by the plot settings: {', '.join(unseen)}"
            if unseen
            else "Copper, mask, silkscreen and outline are shown",
            affected_objects=tuple(unseen) if selection else (),
            evidence=evidence,
        ),
    ]
