"""`locator.v1` PDF datasheet coordinate model and pure-Python page/MediaBox extractor."""

import json
import math
import re
import zlib
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, field_validator, model_validator

from morphe.models import StrictModel
from morphe.models.provenance import Digest

_OBJ_RE = re.compile(rb"(\d+)\s+\d+\s+obj\b(.*?)\bendobj\b", re.DOTALL)
_MEDIABOX_RE = re.compile(
    rb"/MediaBox\s*\[\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+"
    rb"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\]"
)
_REF_RE = re.compile(rb"(\d+)\s+\d+\s+R\b")
_KIDS_RE = re.compile(rb"/Kids\s*\[(.*?)\]", re.DOTALL)
_CONTENTS_ARRAY_RE = re.compile(rb"/Contents\s*\[(.*?)\]", re.DOTALL)
_CONTENTS_SINGLE_RE = re.compile(rb"/Contents\s+(\d+)\s+\d+\s+R\b")
_PAGES_REF_RE = re.compile(rb"/Pages\s+(\d+)\s+\d+\s+R\b")


def _parse_locator_input(value: Any) -> Any:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid locator.v1 JSON: {exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError("locator.v1 JSON must decode to an object")
        return parsed
    return value


class PdfLocator(StrictModel):
    """Compatible with `techne.capture` `locator.v1` (`kind = 'pdf_bbox'`) coordinates."""

    v: Literal[1] = 1
    kind: Literal["pdf_bbox"] = "pdf_bbox"
    capture_id: str | None = Field(default=None, pattern=r"^cap_[A-Za-z0-9_-]+$")
    capture_sha256: Digest | None = None
    sha256: Digest | None = None
    page: int = Field(ge=1)
    bbox: tuple[float, float, float, float]
    text: str | None = None
    quote: str | None = None

    @field_validator("page", mode="before")
    @classmethod
    def _page_is_int(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("locator page must be an integer, not bool")
        return value

    @field_validator("bbox", mode="before")
    @classmethod
    def _bbox_no_bools(cls, value: Any) -> Any:
        if isinstance(value, list | tuple) and any(isinstance(v, bool) for v in value):
            raise ValueError("locator bbox coordinates must be numbers, not bool")
        return value

    @model_validator(mode="after")
    def _validate_locator(self) -> "PdfLocator":
        if self.capture_sha256 is None and self.sha256 is None:
            raise ValueError("locator requires capture_sha256 or sha256")
        if (
            self.capture_sha256 is not None
            and self.sha256 is not None
            and self.capture_sha256 != self.sha256
        ):
            raise ValueError("locator capture_sha256 and sha256 must match")
        x0, y0, x1, y1 = self.bbox
        if not all(math.isfinite(coord) for coord in self.bbox):
            raise ValueError("locator bbox coordinates must be finite")
        if not (x0 < x1 and y0 < y1):
            raise ValueError("locator bbox must satisfy x0 < x1 and y0 < y1")
        if self.text is not None and not self.text.strip():
            raise ValueError("locator text cannot be blank")
        if self.quote is not None and not self.quote.strip():
            raise ValueError("locator quote cannot be blank")
        if (
            self.text is not None
            and self.quote is not None
            and " ".join(self.text.split()) != " ".join(self.quote.split())
        ):
            raise ValueError("locator text and quote conflict")
        return self

    @property
    def digest(self) -> str:
        assert self.capture_sha256 or self.sha256
        return self.capture_sha256 or self.sha256 or ""

    @property
    def excerpt(self) -> str | None:
        return self.text if self.text is not None else self.quote


Locator = PdfLocator
LocatorField = Annotated[PdfLocator, BeforeValidator(_parse_locator_input)]


def decode_pdf_literal(raw: bytes) -> str:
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


def _extract_stream_literals(body: bytes) -> list[str]:
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", body, re.DOTALL):
        stream = match.group(1)
        try:
            content = zlib.decompress(stream)
        except zlib.error:
            content = stream
        for block in re.finditer(rb"BT\b(.*?)\bET", content, re.DOTALL):
            text_ops = block.group(1)
            i, length = 0, len(text_ops)
            while i < length:
                if text_ops[i : i + 1] == b"(":
                    depth, start = 1, i + 1
                    j = start
                    while j < length and depth > 0:
                        if text_ops[j] == 92:
                            j += 2
                            continue
                        if text_ops[j] == 40:
                            depth += 1
                        elif text_ops[j] == 41:
                            depth -= 1
                        j += 1
                    if depth == 0:
                        chunks.append(decode_pdf_literal(text_ops[start : j - 1]))
                        i = j
                        continue
                i += 1
    return chunks


def _parse_mediabox(body: bytes) -> tuple[float, float, float, float] | None:
    match = _MEDIABOX_RE.search(body)
    if not match:
        return None
    return tuple(float(match.group(i)) for i in range(1, 5))  # type: ignore[return-value]


def _page_tree(
    objects: dict[int, bytes],
) -> list[tuple[int, tuple[float, float, float, float] | None]]:
    """Collects (page_obj_num, inherited_mediabox) in document page order."""
    root_pages: int | None = None
    for body in objects.values():
        if re.search(rb"/Type\s*/Catalog\b", body):
            match = _PAGES_REF_RE.search(body)
            if match:
                root_pages = int(match.group(1))
                break
    if root_pages is None:
        for num, body in sorted(objects.items()):
            if re.search(rb"/Type\s*/Pages\b", body) and not re.search(rb"/Parent\b", body):
                root_pages = num
                break

    found: list[tuple[int, tuple[float, float, float, float] | None]] = []
    visited: set[int] = set()

    def walk(obj_num: int, inherited_box: tuple[float, float, float, float] | None) -> None:
        if obj_num in visited or obj_num not in objects:
            return
        visited.add(obj_num)
        body = objects[obj_num]
        box = _parse_mediabox(body) or inherited_box
        if re.search(rb"/Type\s*/Pages\b", body):
            kids = _KIDS_RE.search(body)
            if kids:
                for ref in _REF_RE.finditer(kids.group(1)):
                    walk(int(ref.group(1)), box)
        elif re.search(rb"/Type\s*/Page(?!s)\b", body):
            found.append((obj_num, box))

    if root_pages is not None:
        walk(root_pages, None)
    if not found:
        for num, body in sorted(objects.items()):
            if re.search(rb"/Type\s*/Page(?!s)\b", body):
                found.append((num, _parse_mediabox(body)))
    return found


def extract_pdf_pages_fallback(
    data: bytes,
) -> tuple[list[str], list[tuple[float, float, float, float] | None]]:
    """Pure-Python per-page PDF text and MediaBox extractor."""
    if not data.startswith(b"%PDF-"):
        raise ValueError("File is not a valid PDF document")
    objects = {int(m.group(1)): m.group(2) for m in _OBJ_RE.finditer(data)}
    page_nodes = _page_tree(objects)
    if not page_nodes:
        # Fallback for minimal/raw stream PDFs without explicit Page objects.
        return [" ".join(_extract_stream_literals(data))], [None]
    texts: list[str] = []
    boxes: list[tuple[float, float, float, float] | None] = []
    for page_num, box in page_nodes:
        body = objects[page_num]
        content_refs: list[int] = []
        array_match = _CONTENTS_ARRAY_RE.search(body)
        if array_match:
            content_refs = [int(r.group(1)) for r in _REF_RE.finditer(array_match.group(1))]
        else:
            single_match = _CONTENTS_SINGLE_RE.search(body)
            if single_match:
                content_refs = [int(single_match.group(1))]
        chunks: list[str] = []
        for ref in content_refs:
            if ref in objects:
                chunks.extend(_extract_stream_literals(objects[ref]))
        texts.append(" ".join(chunks))
        boxes.append(box)
    return texts, boxes


def extract_pdf_mediaboxes(path: Path) -> list[tuple[float, float, float, float] | None]:
    """Returns per-page MediaBoxes `[x0, y0, x1, y1]` for a PDF."""
    data = path.read_bytes()
    if not data.startswith(b"%PDF-"):
        raise ValueError(f"{path.name}: not a valid PDF document")
    try:
        import pypdf  # type: ignore[import-not-found]
    except ImportError:
        pypdf = None
    if pypdf is not None:
        reader = pypdf.PdfReader(str(path))
        return [
            tuple(float(v) for v in page.mediabox)  # type: ignore[misc]
            for page in reader.pages
        ]
    return extract_pdf_pages_fallback(data)[1]
