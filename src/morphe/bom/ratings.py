"""Ratings of components and materials. Every value cites a document that lies in the project."""

import re
import tomllib
from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, model_validator

from morphe.datasheets.registry import Document, Registry
from morphe.models import StrictModel

TEXT = {".md", ".txt", ".csv"}
NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:e[+-]?\d+)?", re.IGNORECASE)


class Cited(StrictModel):
    value: float
    document: str = Field(min_length=1)
    page: str | None = None
    section: str | None = None
    quote: str = Field(min_length=1)  # the words of the document that state the value

    @model_validator(mode="after")
    def locatable(self):
        if not self.page and not self.section:
            raise ValueError("A citation needs a page or a section")
        if self.value not in (float(n) for n in NUMBER.findall(self.quote)):
            raise ValueError(f"The quote {self.quote!r} does not state {self.value:g}")
        return self


def _no_bare_number(value: Any) -> Any:
    if isinstance(value, int | float | str):
        raise ValueError(f"{value!r} is a bare value: cite the document that states it")
    return value


Rating = Annotated[Cited, BeforeValidator(_no_bare_number)]


class ComponentRating(StrictModel):
    mpn: str = Field(min_length=1)
    voltage_v: Rating
    temperature_c: Rating
    power_w: Rating | None = None
    theta_ja_c_per_w: Rating | None = None


class Material(StrictModel):
    name: str = Field(min_length=1)
    yield_mpa: Rating
    youngs_modulus_mpa: Rating | None = None
    poisson_ratio: Rating | None = None
    thermal_expansion_per_k: Rating | None = None
    temperature_c: Rating | None = None
    density_g_cm3: Rating | None = None


class Use(StrictModel):
    """What the design asks of one component. A claim of the designer, not of a data sheet."""

    power_w: float = Field(ge=0)
    voltage_v: float | None = Field(default=None, ge=0)  # if its nets are not all rails
    basis: str = Field(min_length=1)


class Derating(StrictModel):
    """Policy of the project: how much of a rating it uses."""

    voltage: float = Field(gt=0, le=1)
    power: float = Field(gt=0, le=1)
    temperature_margin_c: float = Field(ge=0)
    ambient_c: float


class Ratings(StrictModel):
    derating: Derating | None = None
    documents: tuple[Document, ...] = Field(default=(), alias="document")
    components: tuple[ComponentRating, ...] = Field(default=(), alias="component")
    materials: tuple[Material, ...] = Field(default=(), alias="material")
    use: dict[str, Use] = Field(default_factory=dict)

    @model_validator(mode="after")
    def unique(self):
        for names in ([c.mpn for c in self.components], [m.name for m in self.materials]):
            if len(names) != len(set(names)):
                raise ValueError("A component or material is rated twice")
        return self

    @classmethod
    def load(cls, root: Path, path: str) -> "Ratings":
        """Reads the file and compares every citation with its document."""
        with (root / path).open("rb") as stream:
            ratings = cls.model_validate(tomllib.load(stream))
        registry = Registry(root, ratings.documents)
        for document in ratings.documents:
            try:
                registry.validate(document)
            except ValueError as exc:
                raise ValueError(f"{document.local_path}: {exc}") from exc
        for owner, name, cited in ratings.citations():
            document = registry.documents.get(cited.document)
            if document is None:
                raise ValueError(f"{owner}: {name} cites the unknown document {cited.document!r}")
            if Path(document.local_path).suffix in TEXT:
                words = " ".join((root / document.local_path).read_text().split())
                if " ".join(cited.quote.split()) not in words:
                    raise ValueError(f"{owner}: {document.local_path} does not say {cited.quote!r}")
        return ratings

    def citations(self):
        for owner in (*self.components, *self.materials):
            label = owner.mpn if isinstance(owner, ComponentRating) else owner.name
            for name in type(owner).model_fields:
                value = getattr(owner, name)
                if isinstance(value, Cited):
                    yield label, name, value

    def document(self, cited: Cited) -> Document:
        return next(d for d in self.documents if d.id == cited.document)
