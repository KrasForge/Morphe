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


class Part(StrictModel):
    name: Name
    # "cad/enclosure.py:lid": a function that returns one build123d shape in millimetres.
    entrypoint: str = Field(pattern=r"^[^:]+\.py:[A-Za-z_][A-Za-z0-9_]*$")
    parameters: dict[str, bool | int | float | str] = Field(default_factory=dict)
    process: Process
    solids: int = Field(default=1, ge=1)
    envelope_mm: tuple[Positive, Positive, Positive] | None = None

    @property
    def module(self) -> str:
        return self.entrypoint.rpartition(":")[0]

    @property
    def function(self) -> str:
        return self.entrypoint.rpartition(":")[2]


class Board(StrictModel):
    """The KiCad design. Both files lie in one directory, as KiCad has it."""

    pcb: str = Field(pattern=r"\.kicad_pcb$")
    schematic: str = Field(pattern=r"\.kicad_sch$")
    rails: dict[str, Annotated[float, Field(ge=0)]] = Field(default_factory=dict)  # net: volts

    @model_validator(mode="after")
    def together(self):
        if (
            PurePosixPath(relative(self.pcb)).parent
            != PurePosixPath(relative(self.schematic)).parent
        ):
            raise ValueError("The board and its schematic belong into one directory")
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
    board: Board | None = None
    fpgas: tuple[Fpga, ...] = Field(default=(), alias="fpga")
    parts: tuple[Part, ...] = Field(default=(), alias="part")

    @model_validator(mode="after")
    def consistent(self):
        names = [p.name for p in self.parts]
        if len(names) != len(set(names)):
            raise ValueError("Part names must be unique")
        for part in self.parts:
            relative(part.module)
        for fpga in self.fpgas:
            relative(fpga.constraints), relative(fpga.device)
        if self.fpgas and not self.board:
            raise ValueError("An FPGA needs a board")
        if len({f.refdes for f in self.fpgas}) != len(self.fpgas):
            raise ValueError("Each FPGA can be listed once")
        return self

    @classmethod
    def load(cls, root: Path) -> "Project":
        with (root / MANIFEST).open("rb") as stream:
            return cls.model_validate(tomllib.load(stream))
