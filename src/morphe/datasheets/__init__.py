"""Evidence identity; extraction and authenticity verification are not implemented."""

from pathlib import Path

from pydantic import Field, model_validator

from morphe.models import StrictModel
from morphe.models.provenance import file_digest


class DatasheetEvidence(StrictModel):
    document: str = Field(min_length=1)
    manufacturer: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    page: str | None = None
    section: str | None = None
    extracted_constraint: str = Field(min_length=1)
    source_location: str = Field(min_length=1)
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def locator(self):
        if not self.page and not self.section:
            raise ValueError("page or section required")
        return self


def check_document(root: Path, evidence: DatasheetEvidence) -> None:
    """The cited document has to lie in the project and be the one that was read."""
    if evidence.sha256 is None:
        raise ValueError(f"No digest for the document {evidence.document!r}")
    path = (root / evidence.source_location).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f"Cited document is missing: {evidence.source_location}")
    if file_digest(path) != evidence.sha256:
        raise ValueError(f"Cited document has changed: {evidence.source_location}")
