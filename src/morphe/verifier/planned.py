"""Contracts of checks that are designed but not implemented. The server does not offer them.

An implementation moves its input model to the catalog and has to keep the rules written here.
"""

from typing import Literal

from pydantic import Field, model_validator

from morphe.datasheets import DatasheetEvidence
from morphe.models import StrictModel


class SourceDigest(StrictModel):
    """Ties extracted values to the file they come from. The verifier never opens it."""

    file: str = Field(min_length=1)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    extractor: str = Field(min_length=1, description="Name and version of the program that read it")


def _unique(what: str, names: list) -> None:
    if len(set(names)) != len(names):
        raise ValueError(f"Repeated {what}")


PinType = Literal[
    "input",
    "output",
    "bidirectional",
    "tri_state",
    "passive",
    "power_in",
    "power_out",
    "open_collector",
    "open_emitter",
    "no_connect",
    "unspecified",
]


class TypedPin(StrictModel):
    reference: str = Field(min_length=1)
    pin: str = Field(min_length=1)
    net: str | None = Field(description="None if the pin is not connected")
    symbol_type: PinType = Field(description="Type in the schematic symbol")
    datasheet_type: PinType | None = Field(
        default=None, description="Type in the data sheet; None if nobody looked it up"
    )
    evidence: DatasheetEvidence | None = None

    @model_validator(mode="after")
    def cited(self):
        if (self.datasheet_type is None) != (self.evidence is None):
            raise ValueError("A data sheet type and its citation belong together")
        return self


class PinElectricalTypesInput(StrictModel):
    source: SourceDigest
    pins: tuple[TypedPin, ...] = Field(min_length=1, max_length=20000)
    driven_externally: dict[str, str] = Field(
        default={}, description="Net: why it has a source outside of the schematic"
    )

    @model_validator(mode="after")
    def consistent(self):
        _unique("pin", [(p.reference, p.pin) for p in self.pins])
        if unknown := self.driven_externally.keys() - {p.net for p in self.pins}:
            raise ValueError(f"No pin on externally driven nets: {sorted(unknown)}")
        return self


class Pad(StrictModel):
    number: str = Field(min_length=1)
    x_mm: float
    y_mm: float
    width_mm: float = Field(gt=0)
    height_mm: float = Field(gt=0)
    shape: Literal["rect", "roundrect", "circle", "oval", "trapezoid", "custom"]
    drill_mm: float | None = Field(default=None, gt=0)


class LandPattern(StrictModel):
    """Recommended pads of a data sheet, in its own coordinates around the centre of the part."""

    package: str = Field(min_length=1)
    seen_from: Literal["top", "bottom"]
    pads: tuple[Pad, ...] = Field(min_length=1, max_length=5000)
    position_tolerance_mm: float = Field(gt=0)
    size_tolerance_mm: float = Field(gt=0)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def unique(self):
        _unique("pad", [p.number for p in self.pads])
        return self


class FootprintDatasheetInput(StrictModel):
    source: SourceDigest
    reference: str = Field(min_length=1)
    mpn: str = Field(min_length=1)
    package: str = Field(min_length=1, description="Package of the ordered part number")
    footprint: str = Field(min_length=1)
    pads: tuple[Pad, ...] = Field(min_length=1, max_length=5000)
    pattern: LandPattern | None = Field(description="None if the data sheet gives none")

    @model_validator(mode="after")
    def same_package(self):
        if self.pattern is not None and self.pattern.package != self.package:
            raise ValueError("The land pattern is for another package")
        return self


class MountingPoint(StrictModel):
    id: str = Field(min_length=1)
    x_mm: float
    y_mm: float
    hole_mm: float = Field(gt=0)
    keepout_top_mm: float = Field(gt=0, description="Diameter of head, washer and tool")
    keepout_bottom_mm: float = Field(gt=0, description="Diameter of standoff, nut and tool")
    net: str | None = Field(default=None, description="Net the fastener may touch")
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def ordered(self):
        if min(self.keepout_top_mm, self.keepout_bottom_mm) < self.hole_mm:
            raise ValueError("A keepout is smaller than its hole")
        return self


class Obstacle(StrictModel):
    """Anything near a hole, as an outline in board coordinates."""

    id: str = Field(min_length=1)
    kind: Literal["body", "pad", "track", "via", "zone", "board-edge"]
    side: Literal["top", "bottom", "both"]
    net: str | None = None
    outline_mm: tuple[tuple[float, float], ...] = Field(min_length=3, max_length=10000)


class MountingClearanceInput(StrictModel):
    source: SourceDigest
    points: tuple[MountingPoint, ...] = Field(min_length=1, max_length=1000)
    obstacles: tuple[Obstacle, ...] = Field(max_length=20000)
    kinds_extracted: tuple[Literal["body", "pad", "track", "via", "zone", "board-edge"], ...] = (
        Field(description="Kinds the extractor looked for; a missing kind is unknown, not absent")
    )
    clearance_mm: float = Field(ge=0)

    @model_validator(mode="after")
    def consistent(self):
        _unique("mounting point", [p.id for p in self.points])
        _unique("obstacle", [o.id for o in self.obstacles])
        if extra := {o.kind for o in self.obstacles} - set(self.kinds_extracted):
            raise ValueError(f"Obstacles of kinds that were not extracted: {sorted(extra)}")
        return self


class Conductor(StrictModel):
    """One piece of copper between two nodes of a current path."""

    id: str = Field(min_length=1)
    kind: Literal["track", "via", "zone-neck"]
    start: str = Field(min_length=1)
    end: str = Field(min_length=1)
    layer: str = Field(min_length=1)
    environment: Literal["external", "internal"]
    width_mm: float = Field(gt=0, description="Narrowest width; barrel circumference of a via")
    length_mm: float = Field(gt=0)
    copper_um: float = Field(gt=0, description="Finished thickness, not the base copper")

    @model_validator(mode="after")
    def different(self):
        if self.start == self.end:
            raise ValueError("A conductor needs two different ends")
        return self


class HighCurrentPath(StrictModel):
    id: str = Field(min_length=1)
    net: str = Field(min_length=1)
    source: str = Field(min_length=1)
    sink: str = Field(min_length=1)
    current_a: float = Field(gt=0, description="Continuous or RMS")
    current_basis: str = Field(min_length=1)
    maximum_drop_v: float | None = Field(default=None, gt=0)
    conductors: tuple[Conductor, ...] = Field(min_length=1, max_length=5000)

    @model_validator(mode="after")
    def connected(self):
        _unique("conductor", [c.id for c in self.conductors])
        reached, grown = {self.source}, True
        while grown:
            before = len(reached)
            for c in self.conductors:
                if reached & {c.start, c.end}:
                    reached |= {c.start, c.end}
            grown = len(reached) > before
        if self.sink not in reached:
            raise ValueError("The conductors do not connect source and sink")
        return self


class AmpacityRule(StrictModel):
    """The model has to be cited: common formulas differ by more than a factor of two."""

    method: str = Field(min_length=1)
    maximum_rise_c: float = Field(gt=0)
    ambient_c: float = Field(ge=-273.15)
    valid_width_mm: tuple[float, float]
    valid_copper_um: tuple[float, float]
    valid_current_a: tuple[float, float]
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def ordered(self):
        for low, high in (self.valid_width_mm, self.valid_copper_um, self.valid_current_a):
            if not 0 <= low < high:
                raise ValueError("Inverted or negative range of validity")
        return self


class HighCurrentPathsInput(StrictModel):
    source: SourceDigest
    paths: tuple[HighCurrentPath, ...] = Field(min_length=1, max_length=500)
    rule: AmpacityRule

    @model_validator(mode="after")
    def unique(self):
        _unique("path", [p.id for p in self.paths])
        return self


class Contract(StrictModel):
    purpose: str
    result_ids: tuple[str, ...]
    fail: tuple[str, ...]
    unknown: tuple[str, ...] = Field(description="Gives SKIP, never PASS")
    error: tuple[str, ...]
    provenance: tuple[str, ...]
    not_checked: tuple[str, ...]
    missing_for_implementation: tuple[str, ...]


COMMON_ERRORS = (
    "Input that breaks the schema: no result, the tool call is an error",
    "Time, memory or output limit of the worker exceeded",
)
SOURCE = "Digest and extractor of the source file"

# name -> (input model, contract)
PLANNED: dict[str, tuple[type[StrictModel], Contract]] = {
    "check_pin_electrical_types": (
        PinElectricalTypesInput,
        Contract(
            purpose="Compare symbol pin types with the data sheet and find conflicting drivers",
            result_ids=("pins.type.REFERENCE.PIN", "pins.net.NET"),
            fail=(
                "Symbol type differs from the data sheet type",
                "Two push-pull outputs, or two power outputs, on one net",
                "An input or power input on a net without any driver",
                "A no-connect pin that is connected",
            ),
            unknown=(
                "No data sheet type for a pin",
                "A pin of type unspecified on the net",
                "Only bidirectional, passive or tri-state pins could drive an input",
            ),
            error=COMMON_ERRORS,
            provenance=(SOURCE, "Citation of each data sheet type"),
            not_checked=("Voltage levels", "Drive strength", "Direction set by firmware"),
            missing_for_implementation=(
                "Pin types from the KiCad netlist; netlist.parse reads only number and net",
                "Data sheet pin tables, see research on data sheet ingestion (#35)",
            ),
        ),
    ),
    "check_footprint_datasheet_match": (
        FootprintDatasheetInput,
        Contract(
            purpose="Compare the pads of a footprint with the cited land pattern",
            result_ids=("footprint.pads.REFERENCE", "footprint.pad.REFERENCE.NUMBER"),
            fail=(
                "Pad numbers that are missing or additional",
                "Position, size or drill outside of the cited tolerance",
                "A pattern that fits only mirrored or with other pad numbers",
            ),
            unknown=(
                "No land pattern in the data sheet",
                "A pad of shape custom or trapezoid: its size does not describe it",
            ),
            error=COMMON_ERRORS,
            provenance=(SOURCE, "Citation of the land pattern with package and view"),
            not_checked=(
                "Solder mask and paste",
                "Courtyard and height",
                "Whether the symbol numbers match the pads",
            ),
            missing_for_implementation=(
                "Pad geometry with rotation from the footprint",
                "Reviewed land patterns; reading drawings from a PDF is not reliable (#35)",
            ),
        ),
    ),
    "check_mounting_clearance": (
        MountingClearanceInput,
        Contract(
            purpose="Keep copper, parts and the board edge away from fasteners and tools",
            result_ids=("mounting.POINT.top", "mounting.POINT.bottom"),
            fail=(
                "An obstacle closer to the keepout than clearance_mm on that side",
                "Copper of another net inside the keepout, also under solder mask",
            ),
            unknown=("A kind of obstacle that was not extracted",),
            error=COMMON_ERRORS,
            provenance=(SOURCE, "Citation of the fastener dimensions"),
            not_checked=(
                "Height: the keepout is a cylinder without end",
                "Enclosure and standoffs, see mechanical.interference",
                "Tilt and tolerance beyond clearance_mm",
            ),
            missing_for_implementation=(
                "Outlines of filled zones, rotated pads and bodies from the board",
            ),
        ),
    ),
    "check_high_current_paths": (
        HighCurrentPathsInput,
        Contract(
            purpose="Compare the current of each conductor with a cited ampacity model",
            result_ids=("current.path.PATH", "current.conductor.PATH.CONDUCTOR"),
            fail=(
                "Estimated temperature rise above maximum_rise_c",
                "Estimated voltage drop above maximum_drop_v",
            ),
            unknown=(
                "Width, copper or current outside of the range of validity of the rule",
                "Parallel conductors: their share of the current is not known without a solver",
            ),
            error=COMMON_ERRORS,
            provenance=(SOURCE, "Citation of the ampacity model", "Basis of each current"),
            not_checked=(
                "Heat from neighbours",
                "Short pulses and fuses",
                "Connectors, solder joints and thermal reliefs",
            ),
            missing_for_implementation=(
                "Current paths from tracks, vias and zone necks of the board",
                "A cited and validated ampacity model",
            ),
        ),
    ),
}
