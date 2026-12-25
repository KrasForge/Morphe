"""Ratings of components and materials. Every value cites a document that lies in the project."""

import re
import shutil
import tomllib
import zlib
from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, model_validator

from morphe.datasheets.registry import Document, Registry
from morphe.models import StrictModel
from morphe.verification.process import run

TEXT = {".md", ".txt", ".csv"}
PDF = ".pdf"
NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:e[+-]?\d+)?", re.IGNORECASE)


def _decode_pdf_literal(raw: bytes) -> str:
    """Decodes a PDF literal string (the bytes inside parentheses)."""
    out = bytearray()
    i, n = 0, len(raw)
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
    while i < n:
        ch = raw[i]
        if ch == 92 and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
            elif 48 <= nxt <= 55:
                end = min(i + 4, n)
                octal = bytearray()
                j = i + 1
                while j < end and 48 <= raw[j] <= 55:
                    octal.append(raw[j])
                    j += 1
                out.append(int(octal.decode("ascii"), 8) & 0xFF)
                i = j
            elif nxt in (10, 13):
                i += 3 if (nxt == 13 and i + 2 < n and raw[i + 2] == 10) else 2
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return out.decode("latin-1")


def _extract_pdf_streams_fallback(data: bytes) -> str:
    """Pure-Python fallback extracting literal text strings from PDF content streams."""
    if not data.startswith(b"%PDF-"):
        raise ValueError("File is not a valid PDF document")
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.DOTALL):
        stream = match.group(1)
        try:
            content = zlib.decompress(stream)
        except zlib.error:
            content = stream
        for block in re.finditer(rb"BT\b(.*?)\bET", content, re.DOTALL):
            body = block.group(1)
            i, length = 0, len(body)
            while i < length:
                if body[i : i + 1] == b"(":
                    depth, start = 1, i + 1
                    j = start
                    while j < length and depth > 0:
                        if body[j] == 92:
                            j += 2
                            continue
                        if body[j] == 40:
                            depth += 1
                        elif body[j] == 41:
                            depth -= 1
                        j += 1
                    if depth == 0:
                        chunks.append(_decode_pdf_literal(body[start : j - 1]))
                        i = j
                        continue
                i += 1
    return " ".join(chunks)


def extract_pdf_text(path: Path) -> str:
    """Extracts text from a PDF datasheet via pypdf, pdftotext, or pure-Python stream parsing."""
    data = path.read_bytes()
    if not data.startswith(b"%PDF-"):
        raise ValueError(f"{path.name}: not a valid PDF document")
    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError:
        pypdf = None
    if pypdf is not None:
        reader = pypdf.PdfReader(str(path))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if shutil.which("pdftotext"):
        result = run(["pdftotext", "-enc", "UTF-8", str(path), "-"], timeout=30)
        if result.error or result.exit_code != 0:
            reason = result.error or result.stderr.strip() or f"exit code {result.exit_code}"
            raise ValueError(f"Could not extract text from PDF {path.name}: {reason}")
        return result.stdout
    return _extract_pdf_streams_fallback(data)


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
            if document.id not in extracted:
                doc_path = root / document.local_path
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
