"""Engineering change intent, rollback evidence and the comparison with what really changed."""

import json
import re
from collections import Counter

from pydantic import Field

from morphe.kicad.snapshot import Snapshot, nodes, parse_sexpr
from morphe.models import CheckResult, CheckStatus, StrictModel, VerificationReport
from morphe.models.provenance import Digest

NATIVE = (".kicad_pcb", ".kicad_sch")
# Written by KiCad on every save, or computed from other objects.
DERIVED = {"generator", "generator_version", "filled_polygon"}


class ChangePlan(StrictModel):
    id: str = Field(min_length=1)
    input_digest: Digest
    rationale: str = Field(min_length=1)
    affected_objects: tuple[str, ...] = Field(min_length=1)
    operations: tuple[str, ...] = Field(min_length=1)
    expected_effects: tuple[str, ...] = Field(min_length=1)
    risks: tuple[str, ...]
    verification_checks: tuple[str, ...] = Field(min_length=1)
    rollback_strategy: str = Field(min_length=1)
    rollback_artifacts: tuple[str, ...] = Field(min_length=1)
    substitutions: tuple[str, ...] = ()
    bank_voltage_changes: tuple[str, ...] = ()
    stackup_changes: tuple[str, ...] = ()
    explicit_user_intent: str | None = None

    def authorize(self, current_digest: Digest) -> None:
        if current_digest != self.input_digest:
            raise ValueError("Change plan is stale")
        if (
            self.substitutions or self.bank_voltage_changes or self.stackup_changes
        ) and not self.explicit_user_intent:
            raise PermissionError("Sensitive engineering change requires explicit user intent")
        # Intent must come from the trusted harness/user interaction, never model self-approval.


class Change(StrictModel):
    """One changed object, with every name under which a plan may list it."""

    names: tuple[str, ...]
    action: str  # added, removed or changed
    identity: bool = False  # another value, part number or footprint
    stackup: bool = False


def _plain(node):
    if not isinstance(node, list):
        return node
    return [_plain(n) for n in node if not (isinstance(n, list) and n and n[0] in DERIVED)]


def _child(node: list, name: str) -> str | None:
    values = (n[1] for n in node if isinstance(n, list) and n[:1] == [name] and len(n) > 1)
    return next(map(str, values), None)


def _properties(node: list) -> dict[str, str]:
    return {str(n[1]): str(n[2]) for n in node if n[:1] == ["property"] and len(n) > 2}


def _objects(name: str, text: str) -> dict[tuple[str, ...], list[list]]:
    """Top-level objects by key. Objects without an own identity share the key of their kind."""
    tree = _plain(parse_sexpr(text))
    numbered = {str(n[1]): str(n[2]) for n in tree if n[:1] == ["net"] and len(n) > 2}
    found: dict[tuple[str, ...], list[list]] = {}
    for node in tree[1:]:
        if not isinstance(node, list) or not node:
            continue
        reference = _properties(node).get("Reference")
        identity = _child(node, "uuid")
        names = [f"file:{name}", str(node[0])]
        if reference:
            names.append(reference)
        if identity:
            names.append(f"uuid:{identity}")
        net = _child(node, "net_name") or _child(node, "net")
        if net is not None and node[0] != "net":
            names.append(f"net:{numbered.get(net, net)}")
        if node[0] in {"label", "global_label", "hierarchical_label"} and len(node) > 1:
            names.append(f"net:{node[1]}")
        found.setdefault(tuple(names), []).append(node)
    return found


def _identity(node: list) -> tuple:
    properties = _properties(node)
    library = node[1] if node[0] == "footprint" else _child(node, "lib_id")
    return library, properties.get("Value"), properties.get("MPN"), properties.get("Footprint")


def _own(names: tuple[str, ...]) -> tuple[str, ...]:
    """What stays the same when an object changes: its id, else its kind and names."""
    ids = tuple(n for n in names if n.startswith("uuid:"))
    return (names[0], *ids) if ids else names


def changes(before: Snapshot, after: Snapshot) -> tuple[Change, ...]:
    """Objects that differ. Their order, KiCad's version and computed zone fills do not count."""
    found = []
    old_files, new_files = before.documents, after.documents
    for name in sorted(old_files.keys() | new_files.keys()):
        if old_files.get(name) == new_files.get(name):
            continue
        if name not in old_files or name not in new_files or not name.endswith(NATIVE):
            action = (
                "added" if name not in old_files else "removed" if name not in new_files else None
            )
            found.append(Change(names=(f"file:{name}",), action=action or "changed"))
            continue
        sides = []
        for text in (old_files[name], new_files[name]):
            side: dict[tuple[str, ...], tuple[tuple[str, ...], list[list]]] = {}
            for names, items in _objects(name, text).items():
                known, objects = side.get(_own(names), (names, []))
                side[_own(names)] = (known, objects + items)
            sides.append(side)
        for key in sorted(sides[0].keys() | sides[1].keys()):
            old_names, old = sides[0].get(key, ((), []))
            new_names, new = sides[1].get(key, ((), []))
            if Counter(map(json.dumps, old)) == Counter(map(json.dumps, new)):
                continue
            # A renamed or rewired object counts for its old and its new names.
            kind = (old_names or new_names)[1]
            both = bool(old and new)
            found.append(
                Change(
                    names=tuple(dict.fromkeys((*old_names, *new_names))),
                    action="changed" if both else "added" if new else "removed",
                    identity=both
                    and kind in {"footprint", "symbol"}
                    and [_identity(n) for n in old] != [_identity(n) for n in new],
                    stackup=kind == "layers"
                    or kind in {"general", "setup"}
                    and [list(nodes(n, k)) for n in old for k in ("stackup", "thickness")]
                    != [list(nodes(n, k)) for n in new for k in ("stackup", "thickness")],
                )
            )
    return tuple(found)


def compare(plan: ChangePlan, before: Snapshot, after: Snapshot | None) -> VerificationReport:
    """Every change has to be in the plan. This grants no approval and undoes nothing."""

    def result(part: str, status: CheckStatus, message: str, objects=()) -> CheckResult:
        return CheckResult(
            check_id=f"change.{part}",
            name=f"Change plan {plan.id}: {part}",
            status=status,
            message=message,
            affected_objects=tuple(objects),
            evidence=(plan.model_dump_json(),),
            remediation=None if status == CheckStatus.PASS else plan.rollback_strategy,
            source="native snapshots before and after",
        )

    if before.identity.digest != plan.input_digest:
        message = "The plan was made for another state of the design"
        return VerificationReport(results=(result("scope", CheckStatus.ERROR, message),))
    if after is None:
        message = "The changed state cannot be read"
        return VerificationReport(results=(result("scope", CheckStatus.ERROR, message),))
    planned = set(plan.affected_objects)
    made = changes(before, after)

    def label(change: Change) -> str:
        """The reference, else the kind with its net or id, else the file."""
        if len(change.names) == 1:
            return change.names[0]
        _, kind, *rest = change.names
        references = [n for n in rest if ":" not in n]
        if references:
            return references[0]
        nets = [n for n in rest if n.startswith("net:")]
        return " ".join([kind, *(nets or rest)[:1]])

    def declared(change: Change) -> bool:
        return any(
            re.search(rf"(?<![\w.]){re.escape(name)}(?![\w.])", entry)
            for entry in plan.substitutions
            for name in change.names[2:]
        )

    def covered(change: Change) -> bool:
        """A net counts only if every net of the object is planned: rewiring touches two."""
        nets = {n for n in change.names if n.startswith("net:")}
        return bool(planned & (set(change.names) - nets)) or bool(nets) and nets <= planned

    outside = [c for c in made if not covered(c)]
    untouched = sorted(planned - {name for c in made for name in c.names})
    listed = "; ".join(f"{c.action} {label(c)}" for c in outside[:20])
    more = f" and {len(outside) - 20} more" if len(outside) > 20 else ""
    results = [
        result(
            "scope",
            CheckStatus.FAIL if outside else CheckStatus.PASS,
            f"Outside the plan: {listed}{more}"
            if outside
            else f"All {len(made)} changed objects are in the plan",
            (label(c) for c in outside),
        ),
        result(
            "completeness",
            CheckStatus.WARN if untouched else CheckStatus.PASS,
            f"Planned, but unchanged: {', '.join(untouched)}"
            if untouched
            else "Every planned object has changed",
            untouched,
        ),
    ]
    replaced = [c for c in made if c.identity and not declared(c)]
    stackup = [c for c in made if c.stackup]
    sensitive = [f"part or value of {label(c)}" for c in replaced]
    if stackup and not plan.stackup_changes:
        sensitive.append("layers or stackup")
    results.append(
        result(
            "sensitive",
            CheckStatus.FAIL if sensitive else CheckStatus.PASS,
            f"Changed without being declared: {', '.join(sensitive)}"
            if sensitive
            else "No undeclared change of parts, values or stackup. "
            "Bank voltages cannot be read from the board",
            (label(c) for c in (*replaced, *stackup)),
        )
    )
    return VerificationReport(results=tuple(results), input_digest=after.identity.digest)
