"""The manifest `morphe.toml` of a hardware project (schema `morphe.project-v1`)."""

import tomllib
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from morphe.models import StrictModel

MANIFEST = "morphe.toml"
Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=64)]
Positive = Annotated[float, Field(gt=0)]


def relative(path: str) -> str:
    pure = PurePosixPath(path)
    if not path or pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"Path must stay inside the project: {path!r}")
    return path


class Process(StrictModel):
    """How a part is made. The limits are the shop's, so the project has to state them."""

    kind: Literal["FDM", "SLA", "CNC", "sheet_metal"]
    min_wall_mm: Positive
    max_overhang_deg: Annotated[float, Field(gt=0, lt=90)] | None = None
    min_draft_deg: Annotated[float, Field(gt=0, lt=90)] | None = None
    build_direction: "Point" = (0, 0, 1)
    exports: tuple[Literal["step", "stl", "3mf"], ...] = ("step", "stl", "3mf")

    @model_validator(mode="after")
    def valid_process(self):
        if not any(self.build_direction):
            raise ValueError("build_direction cannot be the zero vector")
        if "step" not in self.exports:
            raise ValueError("process.exports must include 'step'")
        if len(self.exports) != len(set(self.exports)):
            raise ValueError("process.exports cannot repeat a format")
        return self


Point = tuple[float, float, float]


class Shape(StrictModel):
    name: Name
    # "cad/enclosure.py:lid": a function that returns one build123d shape in millimetres.
    entrypoint: str = Field(pattern=r"^[^:]+\.py:[A-Za-z_][A-Za-z0-9_]*$")
    parameters: dict[str, bool | int | float | str] = Field(default_factory=dict)
    solids: int = Field(default=1, ge=1)
    envelope_mm: tuple[Positive, Positive, Positive] | None = None

    @property
    def module(self) -> str:
        return self.entrypoint.rpartition(":")[0]

    @property
    def function(self) -> str:
        return self.entrypoint.rpartition(":")[2]


class Part(Shape):
    """Something the project makes. `at` and `rotate` put it into the frame of the board."""

    process: Process
    material: str | None = None  # a name in the ratings file
    max_mass_g: Positive | None = None
    at: Point = (0, 0, 0)
    rotate: Point = (0, 0, 0)


class Hardware(Shape):
    """Something the project buys and puts in, such as a screw, once for each place in `at`."""

    manufacturer: str = Field(min_length=1)
    mpn: str = Field(min_length=1)
    at: tuple[Point, ...] = Field(min_length=1)
    rotate: Point = (0, 0, 0)
    cuts_into: dict[str, Positive] = Field(default_factory=dict)  # part: mm3 a thread displaces


class Keepout(StrictModel):
    """Room that has to stay free, for example for the plug of a cable."""

    name: Name
    low_mm: Point
    high_mm: Point
    allows: tuple[str, ...] = ()  # what may reach into it

    @model_validator(mode="after")
    def ordered(self):
        if any(a >= b for a, b in zip(self.low_mm, self.high_mm, strict=True)):
            raise ValueError("low_mm has to be below high_mm on every axis")
        return self


class Clearance(StrictModel):
    """Minimum distance between two bodies (e.g. ergonomic grip or fastener tool access)."""

    name: Name
    a: str = Field(min_length=1)
    b: str = Field(min_length=1)
    min_mm: Positive
    kind: Literal["clearance", "ergonomic_grip", "fastener_access"] = "clearance"


Box = tuple[Point, Point]  # lowest and highest corner


class Load(StrictModel):
    """A force spread evenly over the faces that lie in the box, in the frame of the part."""

    face: Box
    force_n: Point


class Case(StrictModel):
    """Stress of one part under loads, a temperature, or both."""

    name: Name
    part: Name
    required: bool = True
    target_sf: float = Field(gt=1)
    mesh_mm: Positive
    fixed: Box
    loads: tuple[Load, ...] = Field(default=(), alias="load")
    temperature_c: float | None = None  # of the whole part
    reference_c: float = 20  # without thermal stress

    @model_validator(mode="after")
    def loaded(self):
        if self.temperature_c is None and not any(any(x.force_n) for x in self.loads):
            raise ValueError(f"{self.name} has neither a load nor a temperature")
        return self


class Anchor(StrictModel):
    """Where the assembly is mounted: a point on a flat face of a part, in the board's frame."""

    name: Name
    part: Name
    at: Point
    normal: Point  # points away from the part

    @model_validator(mode="after")
    def directed(self):
        if not any(self.normal):
            raise ValueError(f"{self.name} has no normal")
        return self


class Section(StrictModel):
    """A cut for the drawings, across the axis at the given place in the frame of the board."""

    name: Name
    axis: Literal["x", "y", "z"]
    at: float


class Board(StrictModel):
    """The KiCad design. Both files lie in one directory, as KiCad has it."""

    pcb: str = Field(pattern=r"\.kicad_pcb$")
    schematic: str = Field(pattern=r"\.kicad_sch$")
    rails: dict[str, Annotated[float, Field(ge=0)]] = Field(default_factory=dict)  # net: volts
    flat: tuple[str, ...] = ()  # components without a body worth checking, such as fiducials
    extra_pads: dict[str, tuple[str, ...]] = Field(default_factory=dict)  # pads without a pin
    models: tuple[str, ...] = ()  # explicit project-relative 3D model files (.step/.stp/.wrl)

    @model_validator(mode="after")
    def together(self):
        if (
            PurePosixPath(relative(self.pcb)).parent
            != PurePosixPath(relative(self.schematic)).parent
        ):
            raise ValueError("The board and its schematic belong into one directory")
        for model in self.models:
            relative(model)
        return self


class ReleaseConfig(StrictModel):
    """Release settings stored directly inside `morphe.toml` (deduplicating `release.yaml`)."""

    design_author: str = Field(min_length=1)
    spec: str = Field(min_length=1)
    bom: str = Field(min_length=1)
    manufacturing_profile: str = Field(min_length=1)
    critical_net_plan: str | None = None
    model_exemptions: dict[str, str] = Field(default_factory=dict)
    expected_drills: tuple[Literal["combined", "PTH", "NPTH"], ...] = ("combined",)
    additional_inputs: tuple[str, ...] = ()
    gerber_layers: tuple[str, ...] = Field(min_length=3)
    parity: Literal[True] = True
    pick_and_place: bool = True

    @model_validator(mode="after")
    def valid_release(self):
        for path in (
            self.spec,
            self.bom,
            self.manufacturing_profile,
            *((self.critical_net_plan,) if self.critical_net_plan else ()),
            *self.additional_inputs,
        ):
            relative(path)
        if (
            len(self.gerber_layers) != len(set(self.gerber_layers))
            or "Edge.Cuts" not in self.gerber_layers
        ):
            raise ValueError("Distinct layers including Edge.Cuts required")
        return self


class Fpga(StrictModel):
    """An FPGA whose constraint file has to agree with the schematic."""

    refdes: str = Field(min_length=1)
    constraints: str = Field(pattern=r"\.(xdc|lpf|pcf)$")
    device: str = Field(pattern=r"\.json$")
    nets: dict[str, str] = Field(default_factory=dict)  # port: net with another name
    unused: tuple[str, ...] = ()  # nets that the design leaves alone
    io_standard: str | None = None  # for ports whose constraints name none


class Project(StrictModel):
    schema_id: Literal["morphe.project-v1"] = Field(alias="schema")
    name: Name
    revision: str = Field(min_length=1)
    ratings: str | None = Field(default=None, pattern=r"\.toml$")  # cited limits
    board: Board | None = None
    fpgas: tuple[Fpga, ...] = Field(default=(), alias="fpga")
    parts: tuple[Part, ...] = Field(default=(), alias="part")
    hardware: tuple[Hardware, ...] = ()
    keepouts: tuple[Keepout, ...] = Field(default=(), alias="keepout")
    clearances: tuple[Clearance, ...] = Field(default=(), alias="clearance")
    sections: tuple[Section, ...] = Field(default=(), alias="section")
    fea: tuple[Case, ...] = ()
    anchors: tuple[Anchor, ...] = Field(default=(), alias="anchor")
    release: ReleaseConfig | None = None

    @model_validator(mode="after")
    def consistent(self):
        shapes = (*self.parts, *self.hardware)
        names = ["board", *(s.name for s in (*shapes, *self.keepouts))]
        if len(names) != len(set(names)):
            raise ValueError("Part names must be unique, and none can be called board")
        cuts = [s.name for s in self.sections]
        if len(cuts) != len(set(cuts)) or {"x", "y"} & set(cuts):
            raise ValueError("Section names must be unique; x and y are drawn anyway")
        if len({c.name for c in self.fea}) != len(self.fea):
            raise ValueError("Names of FEA cases must be unique")
        if len({a.name for a in self.anchors}) != len(self.anchors):
            raise ValueError("Names of anchors must be unique")
        if len({c.name for c in self.clearances}) != len(self.clearances):
            raise ValueError("Names of clearances must be unique")
        for anchor in self.anchors:
            if anchor.part not in {p.name for p in self.parts}:
                raise ValueError(f"{anchor.name} is on something that is no part")
        for case in self.fea:
            if case.part not in {p.name for p in self.parts}:
                raise ValueError(f"{case.name} loads something that is no part")
        if self.ratings:
            relative(self.ratings)
        for shape in shapes:
            relative(shape.module)
        for item in self.hardware:
            if item.cuts_into.keys() - {p.name for p in self.parts}:
                raise ValueError(f"{item.name} cuts into something that is no part")
        for fpga in self.fpgas:
            relative(fpga.constraints), relative(fpga.device)
        if self.fpgas and not self.board:
            raise ValueError("An FPGA needs a board")
        if self.release and not self.board:
            raise ValueError("A release section needs a board")
        if len({f.refdes for f in self.fpgas}) != len(self.fpgas):
            raise ValueError("Each FPGA can be listed once")
        return self

    @classmethod
    def load_file(cls, path: Path) -> "Project":
        with path.open("rb") as stream:
            return cls.model_validate(tomllib.load(stream))

    @classmethod
    def load(cls, root: Path) -> "Project":
        return cls.load_file(root / MANIFEST)
