"""Strict interpretation of KiCad 10 ERC/DRC JSON, including omitted/excluded checks."""

import json
import math
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from morphe.kicad.snapshot import parse_sexpr
from morphe.models import CheckResult, CheckSeverity, CheckStatus, Location, VerificationReport
from morphe.models.provenance import file_digest
from morphe.verification.process import ProcessResult


class Item(BaseModel):
    model_config = ConfigDict(extra="allow")
    uuid: str
    description: str
    pos: dict[str, float]


class Violation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str
    description: str
    severity: Literal["error", "warning"]
    items: list[Item]
    excluded: bool = False
    comment: str | None = None


class Sheet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    uuid_path: str
    violations: list[Violation]


class ReportData(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    schema_url: str = Field(alias="$schema")
    source: str
    date: str
    kicad_version: str = Field(pattern=r"^10\.")
    coordinate_units: Literal["mm", "mils", "in"]
    included_severities: list[Literal["error", "warning", "exclusion"]]
    ignored_checks: list[dict[str, str]]
    sheets: list[Sheet] | None = None
    violations: list[Violation] | None = None
    unconnected_items: list[Violation] | None = None
    schematic_parity: list[Violation] | None = None


MM = {"mm": 1.0, "mils": 0.0254, "in": 25.4}


class Place(NamedTuple):
    layer: str | None
    net: str | None
    at: tuple[float, float] | None  # of the object, or of the symbol it belongs to


def places(source: Path) -> dict[str, Place]:
    """Every object of a board, or of all sheets next to a schematic, by its UUID."""
    found = {}

    def visit(node: list, at: tuple[float, float] | None) -> None:
        values = {c[0]: c[1:] for c in node if isinstance(c, list) and c and isinstance(c[0], str)}
        if len(values.get("at", [])) >= 2 and node[0] != "property":
            at = (float(values["at"][0]), float(values["at"][1]))
        if "uuid" in values:
            layers = values.get("layer") or values.get("layers") or []
            net = next((str(n) for n in values.get("net", [])[-1:]), None)
            if node[0] in {"label", "global_label", "hierarchical_label"}:
                net = node[1]
            found[values["uuid"][0]] = Place(",".join(map(str, layers)) or None, net, at)
        for child in node:
            if isinstance(child, list):
                visit(child, at)

    sheets = [source]
    if source.suffix == ".kicad_sch":
        sheets += [p for p in sorted(source.parent.glob("*.kicad_sch")) if p.name != source.name]
    for sheet in sheets:
        try:
            visit(parse_sexpr(sheet.read_text()), None)
        except (OSError, ValueError):
            continue  # The violation counts, also when its layer and net stay unknown.
    return found


def erc_scale(violations: list[Violation], known: dict[str, Place], unit: float) -> float | None:
    """KiCad up to at least 10.0.6 writes the positions of an ERC report 100 times too small, and
    10.0.9 writes them right. The drawing tells which it is: a pin lies near its symbol.
    None if no reported object is in the drawing."""
    pairs = [
        ((item.pos["x"] * unit, item.pos["y"] * unit), known[item.uuid].at)
        for violation in violations
        for item in violation.items
        if item.uuid in known and known[item.uuid].at
    ]
    if not pairs:
        return None
    return min(
        (1.0, 100.0), key=lambda f: sum(math.dist((x * f, y * f), at) for (x, y), at in pairs)
    )


def interpret(
    kind: Literal["erc", "drc"],
    process: ProcessResult,
    output: Path,
    source: Path,
    *,
    allowed_ignored: frozenset[str] = frozenset(),
) -> VerificationReport:
    check_id = "schematic.erc" if kind == "erc" else "pcb.drc"
    try:
        if process.error or process.exit_code not in {0, 5}:
            raise ValueError(process.error or f"KiCad exited {process.exit_code}: {process.stderr}")
        if str(output.resolve()) not in {str(Path(p).resolve()) for p in process.artifacts}:
            raise ValueError("Current invocation did not generate the report")
        if process.artifact_hashes.get(str(output.resolve())) != file_digest(output):
            raise ValueError("Report changed after execution or lacks artifact identity")
        data = ReportData.model_validate_json(output.read_text())
        if data.schema_url != f"https://schemas.kicad.org/{kind}.v1.json":
            raise ValueError("Unexpected report schema")
        if Path(data.source).name != source.name:
            raise ValueError("Report source does not match requested design")
        if set(data.included_severities) != {"error", "warning", "exclusion"}:
            raise ValueError("Report omits severity classes")
        if kind == "erc":
            if data.sheets is None or not data.sheets:
                raise ValueError("ERC report lacks sheets")
            violations = [v for sheet in data.sheets for v in sheet.violations]
        else:
            if any(
                x is None for x in (data.violations, data.unconnected_items, data.schematic_parity)
            ):
                raise ValueError("DRC report lacks required violation categories")
            violations = [*data.violations, *data.unconnected_items, *data.schematic_parity]
        ignored = {x["key"] for x in data.ignored_checks}
        details = []
        known = places(source) if violations else {}
        unit = MM[data.coordinate_units]
        factor = erc_scale(violations, known, unit) if kind == "erc" else 1.0
        for i, violation in enumerate(violations):
            status = (
                CheckStatus.WARN
                if violation.excluded or violation.severity == "warning"
                else (CheckStatus.FAIL)
            )
            severity = CheckSeverity.WARNING if status == CheckStatus.WARN else CheckSeverity.ERROR
            locations = []
            for item in violation.items:
                if factor is None:
                    continue  # Better no position than a wrong one.
                layer, net, _ = known.get(item.uuid, (None, None, None))
                locations.append(
                    Location(
                        x_mm=round(item.pos["x"] * unit * factor, 6),
                        y_mm=round(item.pos["y"] * unit * factor, 6),
                        layer=layer,
                        net=net,
                        severity=severity,
                        note=item.description,
                    )
                )
            details.append(
                CheckResult(
                    check_id=f"{check_id}.{i}",
                    name=violation.type,
                    status=status,
                    severity=severity,
                    locations=tuple(locations),
                    message=violation.description
                    + (f" [excluded: {violation.comment}]" if violation.excluded else ""),
                    evidence=(str(output), json.dumps(violation.model_dump())),
                    affected_objects=tuple(item.uuid for item in violation.items),
                    source="kicad-cli",
                )
            )
        unknown_ignored = ignored - allowed_ignored
        if unknown_ignored:
            details.append(
                CheckResult(
                    check_id=f"{check_id}.ignored",
                    name="Ignored checks",
                    status=CheckStatus.WARN,
                    message=", ".join(sorted(unknown_ignored)),
                    evidence=(str(output),),
                    source="kicad-cli",
                )
            )
        if process.exit_code == 5 and not violations:
            raise ValueError("Violation exit code contradicts an empty report")
        status = (
            CheckStatus.FAIL
            if any(r.status == CheckStatus.FAIL for r in details)
            else (CheckStatus.WARN if details else CheckStatus.PASS)
        )
        summary = CheckResult(
            check_id=check_id,
            name=f"KiCad {kind.upper()}",
            status=status,
            message=(
                f"{len(violations)} violations; {len(unknown_ignored)} unaccepted ignored checks"
            ),
            evidence=(str(output),),
            source="kicad-cli",
        )
        return VerificationReport(
            results=(summary, *details),
            input_digest=process.input_digest,
            tool_versions={"kicad-cli": data.kicad_version},
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return VerificationReport(
            results=(
                CheckResult(
                    check_id=check_id,
                    name=check_id,
                    status=CheckStatus.ERROR,
                    message=str(exc),
                    evidence=(str(output),),
                    source="kicad-cli",
                ),
            )
        )
