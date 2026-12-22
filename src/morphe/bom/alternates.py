"""Evidence-backed alternate qualification, separate from permission to substitute."""

from typing import Literal, get_args

from pydantic import Field, model_validator

from morphe.datasheets import DatasheetEvidence
from morphe.models import CheckResult, CheckStatus, StrictModel

Criterion = Literal[
    "pinout",
    "electrical",
    "footprint",
    "timing",
    "thermal",
    "firmware",
    "assembly",
    "lifecycle",
]


class Compatibility(StrictModel):
    criterion: Criterion
    compatible: bool | None
    explanation: str = Field(min_length=1)
    evidence: tuple[DatasheetEvidence, ...] = Field(min_length=1)


class TimeRange(StrictModel):
    """Seconds. A missing end is not specified, which is not the same as unlimited."""

    minimum_s: float | None = None
    maximum_s: float | None = None

    @model_validator(mode="after")
    def ordered(self):
        if self.minimum_s is None and self.maximum_s is None:
            raise ValueError("A time range needs at least one end")
        if None not in (self.minimum_s, self.maximum_s) and self.minimum_s > self.maximum_s:
            raise ValueError("Inverted time range")
        return self

    def within(self, limits: "TimeRange") -> bool | None:
        """None if an end that the limits demand is not specified here."""
        unknown = False
        for own, limit, sign in (
            (self.minimum_s, limits.minimum_s, 1),
            (self.maximum_s, limits.maximum_s, -1),
        ):
            if limit is None:
                continue
            if own is None:
                unknown = True
            elif sign * own < sign * limit:
                return False
        return None if unknown else True

    def text(self) -> str:
        ends = ("?" if end is None else f"{end:.4g}" for end in (self.minimum_s, self.maximum_s))
        return f"[{', '.join(ends)}] s"


class TimingParameter(StrictModel):
    """One time of both parts, next to what the design does with it.

    `delivers`: the part produces the time (propagation delay, start-up time) and the design
    accepts the range in `design`. `requires`: the part needs the time (setup, reset pulse) and
    the design provides the range in `design`.
    """

    name: str = Field(min_length=1)
    role: Literal["delivers", "requires"]
    original: TimeRange
    candidate: TimeRange | None = None
    design: TimeRange | None = None
    conditions: str = Field(min_length=1)
    original_evidence: DatasheetEvidence
    candidate_evidence: DatasheetEvidence | None = None
    design_evidence: str | None = Field(default=None, min_length=1)

    def compatible(self) -> bool | None:
        if self.candidate is None or self.design is None:
            return None
        fits = (
            self.candidate.within(self.design)
            if self.role == "delivers"
            else self.design.within(self.candidate)
        )
        if fits and (self.candidate_evidence is None or self.design_evidence is None):
            return None
        return fits

    def difference(self) -> str:
        candidate = self.candidate.text() if self.candidate else "unknown"
        design = self.design.text() if self.design else "unknown"
        verb = "accepts" if self.role == "delivers" else "provides"
        return (
            f"{self.name}: {self.original.text()} becomes {candidate}, the design {verb} {design}"
        )


class Alternate(StrictModel):
    original_mpn: str = Field(min_length=1)
    original_manufacturer: str = Field(min_length=1)
    candidate_mpn: str = Field(min_length=1)
    candidate_manufacturer: str = Field(min_length=1)
    assessments: tuple[Compatibility, ...]
    timing: tuple[TimingParameter, ...] = ()
    no_timing_reason: str | None = Field(default=None, min_length=1)  # e.g. a plain resistor
    design_context: str = Field(min_length=1)

    @model_validator(mode="after")
    def consistent(self):
        if len({t.name for t in self.timing}) != len(self.timing):
            raise ValueError("Duplicate timing parameters")
        if self.timing and self.no_timing_reason:
            raise ValueError("Timing parameters contradict the reason for having none")
        return self

    def check(self) -> CheckResult:
        by_criterion = {a.criterion: a for a in self.assessments}
        if len(by_criterion) != len(self.assessments):
            raise ValueError("Duplicate alternate criteria")
        failures = {a.criterion for a in self.assessments if a.compatible is False}
        unknown = set(get_args(Criterion)) - by_criterion.keys()
        unknown |= {a.criterion for a in self.assessments if a.compatible is None}
        # A statement that the timing fits does not outweigh the numbers.
        for parameter in self.timing:
            fits = parameter.compatible()
            if fits is False:
                failures.add(f"timing of {parameter.name}")
            elif fits is None:
                unknown.add(f"timing of {parameter.name}")
        if not self.timing and not self.no_timing_reason:
            unknown.add("timing parameters")
        differences = "; ".join(parameter.difference() for parameter in self.timing)
        return CheckResult(
            check_id="bom.alternate",
            name="Alternate compatibility evidence",
            status=CheckStatus.FAIL
            if failures
            else CheckStatus.SKIP
            if unknown
            else CheckStatus.PASS,
            message=f"Incompatible: {sorted(failures)}; unassessed: {sorted(unknown)}. "
            + (f"Timing: {differences}. " if differences else "")
            + "This assessment does not authorize component substitution.",
            evidence=(self.model_dump_json(),),
            affected_objects=(self.original_mpn, self.candidate_mpn),
        )
