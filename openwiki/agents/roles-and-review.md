---
type: subsystem
title: Agent roles and independent review
description: Which capabilities architect, designer, reviewer and release gate have, how a review stays independent, and how findings, change plans, critical nets and lifecycle stages are enforced.
tags: [agents, review, sandbox, lifecycle]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-4c80de2e6a1c9e94898ac6c9
    resource: repo://src/morphe/agents/critical_nets.py
  - id: openwiki-source-66bafc48650c4ea785233262
    resource: repo://src/morphe/agents/history.py
  - id: openwiki-source-91f810b65998dfb39ef91f78
    resource: repo://src/morphe/agents/review.py
  - id: openwiki-source-167fe209c68980febb584599
    resource: repo://src/morphe/agents/roles.py
  - id: openwiki-source-33cf32591d72daa6b4572cdb
    resource: repo://src/morphe/agents/sandbox.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Agent roles and independent review

`src/morphe/agents/` holds contracts for a harness that lets agents work on a board. The idea behind all of them: whoever edits a design is never the only judge of it. Nothing here calls a model. `config/agents.yaml` names model targets, and the harness that uses them is outside of this repository.

## Roles

`Role` in `roles.py` limits each role to a fixed set of operations. A definition that asks for more does not load.

| Role | Operations | Source files |
|---|---|---|
| architect, reviewer | `snapshot.read`, `snapshot.objects` | none, only a frozen snapshot |
| designer | `board.open`, `board.read`, `board.route`, `board.save`, `backend.read` | may be mounted |
| release-gate | `checks.execute`, `artifacts.write` | may be mounted |

No role gets a shell. The release gate cannot have a model: its decision is a computation. `RoleTools` refuses to attach a live designer connection to any other role. It is a dispatch surface and not a sandbox, so code written by a model must not run in that process.

The operations of the designer reach KiCad through an audited tool mapping, see [MCP servers](../integrations/mcp-servers.md).

## Independent review

`independent_review` in `review.py` gives a reviewer a `ReviewPacket`: snapshot, verification report, author and requested scope. It refuses the answer if

- the reviewer is the design author,
- the report describes another state than the snapshot,
- the answer names another reviewer, digest or revision, or
- the answer leaves out a requested scope.

Even a review without findings gives WARN and not PASS. A [signed approval](../workflows/manufacturing-release.md) is still needed. A review blocks if it lists any limitation, or an unresolved finding of severity `blocker` or `major`. An `accepted` finding still blocks, because it is not `resolved`.

### Isolation

`isolated_review` runs the reviewer's worker through `isolated_call` in `sandbox.py`. This needs Linux with bubblewrap. Without it the call fails, and there is no weaker fallback. Inside, the worker has

- its own namespaces, no network, no capabilities and an empty environment,
- only Python, system libraries, the worker and optional read-only evidence,
- a seccomp filter that blocks new processes, sockets and mounts, set by `sandbox_bootstrap.py` before the worker starts,
- limits: 60 seconds at most for the deadline, 20 seconds of CPU, 512 MiB of memory, 4 MiB of input and 8 MiB of output.

## Findings and remediation

A finding keeps its id, title and severity. `reconcile` refuses a later review in which an earlier finding has disappeared or changed. Closing one needs evidence.

`remediate` lets a designer work on selected findings. It stops if the review belongs to another state of the design. A successful edit sets a finding to `in_progress` at most: only a later review can resolve it.

`ReviewHistory` stores reviews in a JSON Lines file in which each entry carries the digest of the one before. If the same blocker stays open for three reviews in a row (the default), it returns FAIL and automatic remediation stops.

## Change plans

A `ChangePlan` says before an edit which objects will change, why, and how to go back. It is bound to a digest, so a stale plan stops before the edit. Substitutions, bank voltages and stackup changes need `explicit_user_intent`, which has to come from the user through the harness and never from the model.

After the edit `compare` checks what really changed:

- `change.scope` fails for any object outside of the plan,
- `change.completeness` warns about planned objects that did not change,
- `change.sensitive` fails for undeclared changes of parts, values or stackup.

Bank voltages cannot be read from a board, so an undeclared change of one is not found here. The edit itself runs in `mutate_verify`, described under [KiCad](../domains/kicad.md).

## Critical nets

`check_critical_nets` compares a classification with the nets that are really on the board. Unclassified and unknown nets both fail. Every class except ordinary digital has topics that an independent reviewer must cover for the current digest, for example impedance, skew and return path for a differential pair.

## Lifecycle

`Lifecycle` moves a project through 13 stages from `SPEC` to `RELEASED`, one at a time. Each step needs its gate. Any changed input calls `invalidate`, which sends the project back to `SPEC`.

## Tests

`tests/test_sandbox.py` and `tests/test_remaining_review.py` cover isolation and review, `tests/test_change_plan.py` the plans. CI sets `MORPHE_REQUIRE_REVIEWER_ISOLATION=1`, so a missing sandbox cannot be skipped there.
