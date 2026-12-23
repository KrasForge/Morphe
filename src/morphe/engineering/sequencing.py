"""Device-specific power sequencing: declared rules, their contradictions and measured rails.

Every rail has two events in each direction. Going up it leaves zero (`start`) and becomes valid
(`done`); going down it leaves its valid range (`start`) and is discharged (`done`).
"""

from typing import Literal

from pydantic import Field, model_validator

from morphe.datasheets import DatasheetEvidence
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport

Direction = Literal["up", "down"]
TOLERANCE_MS = 1e-9


class RailOrder(StrictModel):
    """`after` starts to change this long after `before` is done."""

    id: str = Field(min_length=1)
    direction: Direction
    before: str = Field(min_length=1)
    after: str = Field(min_length=1)
    minimum_delay_ms: float = Field(default=0, ge=0)
    maximum_delay_ms: float | None = Field(default=None, ge=0)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def ordered(self):
        if self.before == self.after:
            raise ValueError("A rail cannot be ordered against itself")
        if self.maximum_delay_ms is not None and self.maximum_delay_ms < self.minimum_delay_ms:
            raise ValueError("Inverted sequencing delay")
        return self


class RampWindow(StrictModel):
    """How long a rail may take from start to done."""

    id: str = Field(min_length=1)
    direction: Direction
    rail: str = Field(min_length=1)
    minimum_ms: float = Field(default=0, ge=0)
    maximum_ms: float | None = Field(default=None, ge=0)
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def ordered(self):
        if self.maximum_ms is not None and self.maximum_ms < self.minimum_ms:
            raise ValueError("Inverted ramp window")
        if self.maximum_ms is None and self.minimum_ms == 0:
            raise ValueError("A ramp window without any limit")
        return self


class PartialPower(StrictModel):
    """How long `powered` may carry a voltage while `unpowered` is not valid."""

    id: str = Field(min_length=1)
    powered: str = Field(min_length=1)
    unpowered: str = Field(min_length=1)
    maximum_ms: float = Field(ge=0, description="0 if the device never allows this state")
    evidence: DatasheetEvidence

    @model_validator(mode="after")
    def different(self):
        if self.powered == self.unpowered:
            raise ValueError("Partial power needs two rails")
        return self


class Discharge(StrictModel):
    """What has to be left of a rail before it may rise again."""

    id: str = Field(min_length=1)
    rail: str = Field(min_length=1)
    maximum_residual_v: float = Field(ge=0)
    evidence: DatasheetEvidence


class SequencingRules(StrictModel):
    rails: tuple[str, ...] = Field(min_length=1)
    order: tuple[RailOrder, ...] = ()
    ramps: tuple[RampWindow, ...] = ()
    partial_power: tuple[PartialPower, ...] = ()
    discharge: tuple[Discharge, ...] = ()

    @model_validator(mode="after")
    def references(self):
        rules = (*self.order, *self.ramps, *self.partial_power, *self.discharge)
        if len(set(self.rails)) != len(self.rails) or len({r.id for r in rules}) != len(rules):
            raise ValueError("Duplicate rail or rule IDs")
        used = {r for o in self.order for r in (o.before, o.after)}
        used |= {r for p in self.partial_power for r in (p.powered, p.unpowered)}
        used |= {r.rail for r in (*self.ramps, *self.discharge)}
        if unknown := used - set(self.rails):
            raise ValueError(f"Rules name unknown rails: {sorted(unknown)}")
        return self

    def contradictions(self, direction: Direction) -> tuple[str, ...]:
        """IDs of rules that no sequence can satisfy together; empty if one exists.

        Each rule limits the time between two events. Such limits contradict each other exactly
        when they form a cycle with a negative sum (Bellman-Ford).
        """
        events = [(rail, event) for rail in self.rails for event in ("start", "done")]
        # (from, to, limit, rule): time(to) - time(from) <= limit
        edges = [((r, "done"), (r, "start"), 0.0, None) for r in self.rails]
        for rule in self.order:
            if rule.direction == direction:
                first, then = (rule.before, "done"), (rule.after, "start")
                edges.append((then, first, -rule.minimum_delay_ms, rule.id))
                if rule.maximum_delay_ms is not None:
                    edges.append((first, then, rule.maximum_delay_ms, rule.id))
        for ramp in self.ramps:
            if ramp.direction == direction:
                start, done = (ramp.rail, "start"), (ramp.rail, "done")
                edges.append((done, start, -ramp.minimum_ms, ramp.id))
                if ramp.maximum_ms is not None:
                    edges.append((start, done, ramp.maximum_ms, ramp.id))
        for partial in self.partial_power:
            begin, end = _exposure(partial, direction)
            edges.append((begin, end, partial.maximum_ms, partial.id))
        distance = dict.fromkeys(events, 0.0)
        reached_by: dict = {}
        changed = None
        for _ in events:
            changed = None
            for edge in edges:
                source, target, limit, _rule = edge
                if distance[source] + limit < distance[target] - TOLERANCE_MS:
                    distance[target] = distance[source] + limit
                    reached_by[target] = edge
                    changed = target
            if changed is None:
                return ()
        for _ in events:  # walk back until surely inside the cycle
            changed = reached_by[changed][0]
        rules, event = [], changed
        while True:
            source, _, _, rule = reached_by[event]
            if rule is not None and rule not in rules:
                rules.append(rule)
            event = source
            if event == changed:
                return tuple(sorted(rules))


def _exposure(rule: PartialPower, direction: Direction):
    """The events between which `powered` has a voltage and `unpowered` is not valid."""
    if direction == "up":
        return (rule.powered, "start"), (rule.unpowered, "done")
    return (rule.unpowered, "start"), (rule.powered, "done")


class Transition(StrictModel):
    start_ms: float
    done_ms: float

    @model_validator(mode="after")
    def ordered(self):
        if self.done_ms < self.start_ms:
            raise ValueError("A rail is done before it starts")
        return self


class RailObservation(StrictModel):
    """Measured or simulated; what was not observed stays None."""

    rail: str = Field(min_length=1)
    up: Transition | None = None
    down: Transition | None = None
    residual_before_up_v: float | None = Field(default=None, ge=0)


class SequencingInput(StrictModel):
    rules: SequencingRules
    observations: tuple[RailObservation, ...] = ()
    observation_source: str = Field(
        min_length=1, description="Measurement, simulation or design calculation"
    )

    @model_validator(mode="after")
    def known(self):
        names = [o.rail for o in self.observations]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate rail observation")
        if unknown := set(names) - set(self.rules.rails):
            raise ValueError(f"Observations of unknown rails: {sorted(unknown)}")
        return self

    def audit(self) -> VerificationReport:
        rules = self.rules
        if not (rules.order or rules.ramps or rules.partial_power or rules.discharge):
            return VerificationReport(
                results=(
                    self._result(
                        "rules", CheckStatus.SKIP, "No device-specific sequencing rules", (), ()
                    ),
                )
            )
        seen = {o.rail: o for o in self.observations}
        cited = {
            r.id: r for r in (*rules.order, *rules.ramps, *rules.partial_power, *rules.discharge)
        }
        checks = []
        for direction in ("up", "down"):
            conflict = rules.contradictions(direction)
            checks.append(
                self._result(
                    f"rules.{direction}",
                    CheckStatus.FAIL if conflict else CheckStatus.PASS,
                    f"No power-{direction} sequence satisfies all of: {', '.join(conflict)}"
                    if conflict
                    else f"At least one power-{direction} sequence satisfies the rules",
                    conflict,
                    tuple(cited[c].evidence for c in conflict),
                )
            )
        for order in rules.order:
            first = self._event(seen, order.before, order.direction, "done")
            then = self._event(seen, order.after, order.direction, "start")
            checks.append(
                self._limit(
                    f"order.{order.id}",
                    None if first is None or then is None else then - first,
                    order.minimum_delay_ms,
                    order.maximum_delay_ms,
                    f"power-{order.direction} delay from {order.before} to {order.after}",
                    (order.before, order.after),
                    order.evidence,
                )
            )
        for ramp in rules.ramps:
            start = self._event(seen, ramp.rail, ramp.direction, "start")
            done = self._event(seen, ramp.rail, ramp.direction, "done")
            checks.append(
                self._limit(
                    f"ramp.{ramp.id}",
                    None if start is None or done is None else done - start,
                    ramp.minimum_ms,
                    ramp.maximum_ms,
                    f"power-{ramp.direction} ramp of {ramp.rail}",
                    (ramp.rail,),
                    ramp.evidence,
                )
            )
        for partial in rules.partial_power:
            for direction in ("up", "down"):
                (one, first), (other, last) = _exposure(partial, direction)
                begin = self._event(seen, one, direction, first)
                end = self._event(seen, other, direction, last)
                checks.append(
                    self._limit(
                        f"partial.{partial.id}.{direction}",
                        None if begin is None or end is None else max(0.0, end - begin),
                        0,
                        partial.maximum_ms,
                        f"power-{direction} time with {partial.powered} "
                        f"but without {partial.unpowered}",
                        (partial.powered, partial.unpowered),
                        partial.evidence,
                    )
                )
        for discharge in rules.discharge:
            observed = seen.get(discharge.rail)
            checks.append(
                self._limit(
                    f"discharge.{discharge.id}",
                    None if observed is None else observed.residual_before_up_v,
                    0,
                    discharge.maximum_residual_v,
                    f"voltage left on {discharge.rail} before it rises",
                    (discharge.rail,),
                    discharge.evidence,
                    unit="V",
                )
            )
        return VerificationReport(results=tuple(checks))

    @staticmethod
    def _event(seen, rail: str, direction: Direction, event: str) -> float | None:
        observed = seen.get(rail)
        transition = None if observed is None else getattr(observed, direction)
        return None if transition is None else getattr(transition, f"{event}_ms")

    def _limit(self, name, value, minimum, maximum, what, rails, evidence, unit="ms"):
        allowed = f"at least {minimum:.6g} {unit}" if maximum is None else ""
        if maximum is not None:
            allowed = f"{minimum:.6g} to {maximum:.6g} {unit}"
        if value is None:
            return self._result(
                name, CheckStatus.SKIP, f"Not observed: {what}; allowed {allowed}", rails, evidence
            )
        good = value >= minimum - TOLERANCE_MS and (
            maximum is None or value <= maximum + TOLERANCE_MS
        )
        return self._result(
            name,
            CheckStatus.PASS if good else CheckStatus.FAIL,
            f"{value:.6g} {unit} {what}; allowed {allowed}",
            rails,
            evidence,
        )

    def _result(self, name, status, message, affected, evidence) -> CheckResult:
        cited = evidence if isinstance(evidence, tuple) else (evidence,)
        return CheckResult(
            check_id=f"fpga.sequencing.{name}",
            name="Power sequencing",
            status=status,
            message=message,
            affected_objects=tuple(affected),
            evidence=tuple(e.model_dump_json() for e in cited),
            source=self.observation_source,
        )
