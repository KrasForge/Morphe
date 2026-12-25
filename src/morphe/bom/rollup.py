"""One bill of materials for the board, the parts and the hardware (`morphe.bom-v1`)."""

from pathlib import Path
from typing import Literal

from pydantic import Field

from morphe.bom import BOMItem, check_board_bom, check_bom
from morphe.bom.ratings import Ratings
from morphe.kicad.netlist import Netlist
from morphe.kicad.snapshot import nodes, parse_sexpr
from morphe.models import CheckResult, CheckStatus, StrictModel
from morphe.models.provenance import Digest
from morphe.project import Project


class Limit(StrictModel):
    """How much of a cited rating the design uses."""

    kind: Literal["voltage_v", "power_w", "temperature_c"]
    used: float
    allowed: float
    rated: float
    document: str
    document_sha256: Digest
    quote: str


class Line(StrictModel):
    kind: Literal["electronic", "hardware", "made"]
    references: tuple[str, ...] = Field(min_length=1)
    quantity: int = Field(ge=1)
    name: str
    manufacturer: str | None = None
    mpn: str | None = None
    footprint: str | None = None
    pins: int | None = None
    process: str | None = None
    material: str | None = None
    limits: tuple[Limit, ...] = ()  # the worst of all references


class Bom(StrictModel):
    schema_id: Literal["morphe.bom-v1"] = Field(default="morphe.bom-v1", alias="schema")
    project: str
    revision: str
    lines: tuple[Line, ...]


def pads(board: str) -> dict[str, set[str]]:
    """Numbered pads of every footprint on the board."""
    found = {}
    for footprint in nodes(parse_sexpr(board), "footprint"):
        fields = [f for f in footprint if isinstance(f, list)]
        reference = next(f[2] for f in fields if f[:2] == ["property", "Reference"])
        found[reference] = {f[1] for f in fields if f[0] == "pad" and f[1]}
    return found


def check_pins(netlist: Netlist, board: str, extra: dict[str, tuple[str, ...]]) -> CheckResult:
    on_board = pads(board)
    faults, affected = [], []
    for reference, component in sorted(netlist.components.items()):
        symbol = set(component.pins)
        footprint = on_board.get(reference, set()) - set(extra.get(reference, ()))
        if symbol != footprint:
            affected.append(reference)
            text = f"{reference} has {len(symbol)} pins and {len(footprint)} pads"
            for label, only in (("pins", symbol - footprint), ("pads", footprint - symbol)):
                if only:
                    text += f", {label} without a partner: {', '.join(sorted(only))}"
            faults.append(text)
    return CheckResult(
        check_id="bom.pins",
        name="Pins and pads",
        status=CheckStatus.FAIL if faults else CheckStatus.PASS,
        message="; ".join(faults) or f"{len(netlist.components)} components agree",
        affected_objects=tuple(affected),
        source="KiCad netlist and board",
    )


def stress_v(pins: dict[str, str], rails: dict[str, float], ends) -> tuple[float, bool]:
    """Largest voltage between pins on nets of known voltage, and whether all nets are known."""
    nets = {net for net in pins.values() if ends(net) > 1}
    voltages = [rails[net] for net in nets & rails.keys()] or [0.0]
    return max(voltages) - min(voltages), bool(nets) and not nets - rails.keys()


def derate(
    netlist: Netlist, ratings: Ratings, rails: dict[str, float]
) -> tuple[CheckResult, dict[str, tuple[Limit, ...]]]:
    faults: list[str] = []
    affected: list[str] = []
    limits: dict[str, tuple[Limit, ...]] = {}
    policy = ratings.derating
    rated = {c.mpn: c for c in ratings.components}

    def limit(kind, cited, used, allowed) -> Limit:
        document = ratings.document(cited)
        return Limit(
            kind=kind,
            used=round(used, 9),
            allowed=round(allowed, 9),
            rated=cited.value,
            document=document.title,
            document_sha256=document.sha256,
            quote=cited.quote,
        )

    def check(reference: str) -> list[str]:
        component = netlist.components[reference]
        rating = rated.get(component.fields.get("MPN", ""))
        use = ratings.use.get(reference)
        if rating is None:
            return [f"{reference} has no cited rating"]
        if use is None:
            return [f"{reference} has no entry in [use]"]
        found, wrong = [], []
        # The designer's figure counts, but never less than what the supply nets already show.
        stress, complete = stress_v(component.pins, rails, netlist.ends)
        if use.voltage_v is not None:
            stress = max(use.voltage_v, stress)
        elif not complete:
            wrong.append(f"{reference} is on nets without a known voltage: state use.voltage_v")
        allowed = policy.voltage.value * rating.voltage_v.value
        found.append(limit("voltage_v", rating.voltage_v, stress, allowed))
        if rating.power_w:
            allowed = policy.power.value * rating.power_w.value
            found.append(limit("power_w", rating.power_w, use.power_w, allowed))
        if use.power_w and not rating.theta_ja_c_per_w and not rating.power_w:
            wrong.append(f"{reference} dissipates power, but has no cited power or theta_ja")
        rise = use.power_w * rating.theta_ja_c_per_w.value if rating.theta_ja_c_per_w else 0.0
        allowed = rating.temperature_c.value - policy.temperature_margin_c.value
        found.append(limit("temperature_c", rating.temperature_c, policy.ambient_c + rise, allowed))
        limits[reference] = tuple(found)
        units = {"voltage_v": "V", "power_w": "W", "temperature_c": "degrees C"}
        for entry in found:
            if entry.used > entry.allowed + 1e-9:
                unit = units[entry.kind]
                wrong.append(
                    f"{reference} sees {entry.used:g} {unit}, {entry.allowed:g} {unit} allowed "
                    f"of {entry.rated:g} {unit}"
                )
        return wrong

    if policy is None:
        faults.append("The ratings file has no [derating]")
    else:
        for reference in sorted(netlist.fitted()):
            if wrong := check(reference):
                faults += wrong
                affected.append(reference)
    for reference in sorted(ratings.use.keys() - netlist.components.keys()):
        faults.append(f"[use] names {reference}, which the schematic does not have")
    return CheckResult(
        check_id="bom.derating",
        name="Derating",
        status=CheckStatus.FAIL if faults else CheckStatus.PASS,
        message="; ".join(faults) or f"{len(limits)} components within their derated ratings",
        affected_objects=tuple(affected),
        evidence=tuple(d.model_dump_json() for d in ratings.documents),
        source="cited data sheets",
    ), limits


def check_materials(project: Project, ratings: Ratings) -> CheckResult:
    known = {m.name: m for m in ratings.materials}
    faults, affected = [], []
    for part in (p for p in project.parts if p.material):
        material = known.get(part.material)
        if material is None:
            faults.append(f"{part.name}: no cited values for {part.material}")
        elif material.temperature_c and ratings.derating:
            policy = ratings.derating
            allowed = material.temperature_c.value - policy.temperature_margin_c.value
            if policy.ambient_c <= allowed:
                continue
            faults.append(
                f"{part.name}: {policy.ambient_c:g} degrees C, {allowed:g} allowed for "
                f"{part.material}"
            )
        else:
            continue
        affected.append(part.name)
    return CheckResult(
        check_id="bom.materials",
        name="Materials",
        status=CheckStatus.FAIL if faults else CheckStatus.PASS,
        message="; ".join(faults) or "Every named material has cited values",
        affected_objects=tuple(affected),
        source="cited data sheets",
    )


def electronic_lines(netlist: Netlist, limits: dict[str, tuple[Limit, ...]]) -> tuple[Line, ...]:
    groups: dict[tuple, list[str]] = {}
    for reference, component in sorted(netlist.fitted().items()):
        fields = component.fields
        key = (fields.get("Manufacturer"), fields.get("MPN"), component.value, component.footprint)
        groups.setdefault(key, []).append(reference)
    lines = []
    for (manufacturer, mpn, value, footprint), references in groups.items():
        worst: dict[str, Limit] = {}
        for entry in (e for r in references for e in limits.get(r, ())):
            if entry.kind not in worst or entry.used > worst[entry.kind].used:
                worst[entry.kind] = entry
        lines.append(
            Line(
                kind="electronic",
                references=tuple(references),
                quantity=len(references),
                name=value,
                manufacturer=manufacturer or None,
                mpn=mpn or None,
                footprint=footprint,
                pins=len(netlist.components[references[0]].pins),
                limits=tuple(worst.values()),
            )
        )
    return tuple(lines)


def mechanical_lines(project: Project) -> tuple[Line, ...]:
    made = (
        Line(
            kind="made",
            references=(p.name,),
            quantity=1,
            name=p.name,
            process=p.process.kind,
            material=p.material,
        )
        for p in project.parts
    )
    bought = (
        Line(
            kind="hardware",
            references=tuple(f"{h.name}#{n}" for n in range(1, len(h.at) + 1)),
            quantity=len(h.at),
            name=h.name,
            manufacturer=h.manufacturer,
            mpn=h.mpn,
        )
        for h in project.hardware
    )
    return *made, *bought


def error(check_id: str, name: str, message: str, status=CheckStatus.FAIL) -> CheckResult:
    return CheckResult(check_id=check_id, name=name, status=status, message=message)


def audit(
    project: Project, root: Path, netlist: Netlist | None
) -> tuple[tuple[CheckResult, ...], Bom]:
    """Checks the bill of materials and returns it. `netlist` is None if there is no board."""
    results: list[CheckResult] = []
    ratings = None
    if project.ratings:
        try:
            ratings = Ratings.load(root, project.ratings)
            text = f"{sum(1 for _ in ratings.citations())} values cite a document of the project"
            results.append(error("bom.ratings", "Cited ratings", text, CheckStatus.PASS))
        except (OSError, ValueError) as exc:
            results.append(error("bom.ratings", "Cited ratings", str(exc)))
    elif project.board:
        text = "The manifest names no ratings file, so no component can be derated"
        results.append(error("bom.ratings", "Cited ratings", text))
    if any(p.material for p in project.parts) and (ratings or not project.ratings):
        results.append(check_materials(project, ratings or Ratings()))
    lines: tuple[Line, ...] = ()
    if netlist is not None:
        board = (root / project.board.pcb).read_text()
        items = [
            BOMItem(
                reference=reference,
                value=component.value,
                package=component.footprint,
                mpn=component.fields.get("MPN") or None,
                manufacturer=component.fields.get("Manufacturer") or None,
            )
            for reference, component in sorted(netlist.fitted().items())
        ]
        results += [*check_bom(items), check_board_bom(items, board)]
        results.append(check_pins(netlist, board, project.board.extra_pads))
        limits: dict[str, tuple[Limit, ...]] = {}
        if ratings:
            derated, limits = derate(netlist, ratings, project.board.rails)
            results.append(derated)
        lines += electronic_lines(netlist, limits)
    lines += mechanical_lines(project)
    return tuple(results), Bom(project=project.name, revision=project.revision, lines=lines)
