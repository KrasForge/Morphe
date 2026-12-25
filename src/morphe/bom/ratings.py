"""Ratings of components and materials. Every value cites a document that lies in the project."""

import re
import shutil
import tomllib
from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, model_validator

from morphe.datasheets.locator import (
    Locator,
    LocatorField,
    PdfLocator,
    extract_pdf_mediaboxes,
    extract_pdf_pages_fallback,
)
from morphe.datasheets.registry import Document, Registry
from morphe.models import StrictModel
from morphe.models.provenance import file_digest
from morphe.verification.process import run

TEXT = {".md", ".txt", ".csv"}
PDF = ".pdf"
NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:e[+-]?\d+)?", re.IGNORECASE)

__all__ = [
    "Cited",
    "ComponentRating",
    "Derating",
    "Locator",
    "Material",
    "PdfLocator",
    "Rating",
    "Ratings",
    "Use",
    "extract_pdf_pages",
    "extract_pdf_text",
    "verify_pdf_locator",
]


def extract_pdf_pages(path: Path) -> list[str]:
    """Extracts per-page text from a PDF via pypdf, pdftotext, or pure-Python stream parsing."""
    data = path.read_bytes()
    if not data.startswith(b"%PDF-"):
        raise ValueError(f"{path.name}: not a valid PDF document")
    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError:
        pypdf = None
    if pypdf is not None:
        reader = pypdf.PdfReader(str(path))
        return [page.extract_text() or "" for page in reader.pages]
    if shutil.which("pdftotext"):
        result = run(["pdftotext", "-enc", "UTF-8", str(path), "-"], timeout=30)
        if result.error or result.exit_code != 0:
            reason = result.error or result.stderr.strip() or f"exit code {result.exit_code}"
            raise ValueError(f"Could not extract text from PDF {path.name}: {reason}")
        pages = result.stdout.split("\x0c")
        if pages and pages[-1] == "":
            pages.pop()
        return pages or [""]
    return extract_pdf_pages_fallback(data)[0]


def extract_pdf_text(path: Path) -> str:
    """Extracts text from a PDF datasheet via pypdf, pdftotext, or pure-Python stream parsing."""
    return "\n".join(extract_pdf_pages(path))


def verify_pdf_locator(
    path: Path,
    locator: PdfLocator,
    quote: str,
    *,
    expected_sha256: str | None = None,
) -> str:
    """Verifies a `locator.v1` PDF coordinate (digest, page range, MediaBox, and page quote)."""
    if path.suffix.lower() != PDF:
        raise ValueError(f"{path.name}: pdf_bbox locator requires a PDF document")
    actual_sha256 = file_digest(path)
    if expected_sha256 is not None and locator.digest != expected_sha256:
        raise ValueError(
            f"{path.name}: locator sha256 {locator.digest} does not match "
            f"document sha256 {expected_sha256}"
        )
    if locator.digest != actual_sha256:
        raise ValueError(
            f"{path.name}: locator sha256 {locator.digest} does not match "
            f"file digest {actual_sha256}"
        )
    pages = extract_pdf_pages(path)
    if not pages:
        raise ValueError(f"{path.name}: PDF contains no pages")
    if locator.page < 1 or locator.page > len(pages):
        raise ValueError(
            f"{path.name}: locator page {locator.page} is out of range (1..{len(pages)})"
        )
    mediaboxes = extract_pdf_mediaboxes(path)
    if locator.page <= len(mediaboxes) and mediaboxes[locator.page - 1] is not None:
        mx0, my0, mx1, my1 = mediaboxes[locator.page - 1]  # type: ignore[misc]
        x0, y0, x1, y1 = locator.bbox
        if not (mx0 <= x0 and my0 <= y0 and x1 <= mx1 and y1 <= my1):
            raise ValueError(
                f"{path.name}: locator bbox {list(locator.bbox)} lies outside "
                f"page {locator.page} MediaBox {[mx0, my0, mx1, my1]}"
            )
    page_text = " ".join(pages[locator.page - 1].split())
    if not page_text:
        raise ValueError(
            f"{path.name}: page {locator.page} contains no extractable text"
        )
    norm_quote = " ".join(quote.split())
    if norm_quote not in page_text:
        raise ValueError(f"{path.name}: page {locator.page} does not say {quote!r}")
    if locator.excerpt is not None:
        norm_excerpt = " ".join(locator.excerpt.split())
        if norm_excerpt not in page_text:
            raise ValueError(
                f"{path.name}: page {locator.page} does not contain locator text "
                f"{locator.excerpt!r}"
            )
        if norm_quote not in norm_excerpt and norm_excerpt not in norm_quote:
            raise ValueError(
                f"{path.name}: quote {quote!r} does not match locator text {locator.excerpt!r}"
            )
    return page_text


class Cited(StrictModel):
    value: float
    document: str = Field(min_length=1)
    page: str | None = None
    section: str | None = None
    quote: str = Field(min_length=1)  # the words of the document that state the value
    locator: LocatorField | None = None

    @model_validator(mode="after")
    def locatable(self):
        if not self.page and not self.section and self.locator is None:
            raise ValueError("A citation needs a page, a section, or a locator")
        if (
            self.locator is not None
            and self.page is not None
            and self.page.strip().isdigit()
            and int(self.page.strip()) != self.locator.page
        ):
            raise ValueError(
                f"Citation page {self.page!r} does not match locator page {self.locator.page}"
            )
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
    """Policy of the project: how much of a rating it uses. Every ratio cites a document."""

    voltage: Rating
    power: Rating
    temperature_margin_c: Rating
    ambient_c: float

    @model_validator(mode="after")
    def bounds(self):
        if not 0 < self.voltage.value <= 1:
            raise ValueError("derating.voltage must be in (0, 1]")
        if not 0 < self.power.value <= 1:
            raise ValueError("derating.power must be in (0, 1]")
        if self.temperature_margin_c.value < 0:
            raise ValueError("derating.temperature_margin_c must be >= 0")
        return self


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
        extracted: dict[str, str] = {}
        for owner, name, cited in ratings.citations():
            document = registry.documents.get(cited.document)
            if document is None:
                raise ValueError(f"{owner}: {name} cites the unknown document {cited.document!r}")
            doc_path = root / document.local_path
            if cited.locator is not None:
                try:
                    verify_pdf_locator(
                        doc_path,
                        cited.locator,
                        cited.quote,
                        expected_sha256=document.sha256,
                    )
                except ValueError as exc:
                    raise ValueError(f"{owner}: {exc}") from exc
                continue
            if document.id not in extracted:
                suffix = doc_path.suffix.lower()
                if suffix in TEXT:
                    raw_text = doc_path.read_text(encoding="utf-8")
                elif suffix == PDF:
                    raw_text = extract_pdf_text(doc_path)
                    if not raw_text.strip():
                        raise ValueError(
                            f"{owner}: {document.local_path} contains no extractable text"
                        )
                else:
                    raise ValueError(
                        f"{owner}: unsupported datasheet format {suffix!r} for quote verification"
                    )
                extracted[document.id] = " ".join(raw_text.split())
            if " ".join(cited.quote.split()) not in extracted[document.id]:
                raise ValueError(f"{owner}: {document.local_path} does not say {cited.quote!r}")
        return ratings

    def citations(self):
        if self.derating is not None:
            for name in ("voltage", "power", "temperature_margin_c"):
                yield "derating", name, getattr(self.derating, name)
        for owner in (*self.components, *self.materials):
            label = owner.mpn if isinstance(owner, ComponentRating) else owner.name
            for name in type(owner).model_fields:
                value = getattr(owner, name)
                if isinstance(value, Cited):
                    yield label, name, value

    def document(self, cited: Cited) -> Document:
        return next(d for d in self.documents if d.id == cited.document)
