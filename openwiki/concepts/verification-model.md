---
type: concept
title: Results, statuses and evidence
description: What PASS, FAIL, WARN, SKIP and ERROR mean, how reports map to exit codes, and how digests, schemas and citations tie a result to what was checked.
tags: [verification, status, provenance, schemas]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-a75329a686fd92c39a8401aa
    resource: repo://src/morphe/config/specification.py
  - id: openwiki-source-3df99244e686352c31aef857
    resource: repo://src/morphe/models/__init__.py
  - id: openwiki-source-ae5e38968f694bf12bc57079
    resource: repo://src/morphe/models/provenance.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Results, statuses and evidence

Every check returns a `CheckResult`, and every run a `VerificationReport`. Both are defined in `src/morphe/models/__init__.py`.

## Statuses

| Status | Meaning |
|---|---|
| PASS | this check ran and found nothing wrong |
| FAIL | the design breaks the rule |
| WARN | something a person has to look at |
| SKIP | no conclusion: a tool, a value or an observation is missing |
| ERROR | the check itself did not work, or its input cannot be used |

PASS speaks only about the named check. It does not say that a board works. SKIP is never a pass, and `unavailable()` returns it for a check that nobody has written yet.

A result also carries a severity, a message, evidence, affected objects, a source, a hint how to repair it, and locations in millimetres in the frame of the part or board.

## Exit codes

`VerificationReport.exit_code` decides:

- `1` if there are no results at all, or any is FAIL or ERROR,
- `2` if the worst is WARN or SKIP,
- `0` only if everything passed.

An empty report therefore fails.

## Identity

`models/provenance.py` has the two digests that the whole engine uses, both SHA-256: `file_digest` for the bytes of a file, and `canonical_digest` for a JSON value with sorted keys. `InputIdentity` binds a Git revision to the digests of files, and `verify` refuses a missing or changed file and any path that leaves the root.

This is what makes results expire. Reviews, attestations, change plans and receipts all name a digest, and fit nothing else.

## Reviews and decisions

`models/engineering.py` holds records written by people or agents:

- `Finding` has a fixed set of transitions. `resolved` and `accepted` both need evidence.
- `Review` names reviewer, revision, digest, scope, findings and limitations.
- `Decision` records a design choice with alternatives, citations, risks and what would make it invalid. `decision_links.py` checks that its citations are registered documents and that its calculations are files in the project.

## Schemas

JSON Schemas are in `schemas/`; those in `schemas/planned/` belong to checks that do not exist yet. `morphe validate` checks a YAML document against a schema. For a design specification it also checks meaning: unique ids, ranges in the right order, known supplies, no forbidden part, and no cycle in the power dependencies. The result says "engineering completeness not established", because a well-formed specification can still be incomplete.

Version `0.1` of the specification is migrated in memory. The only rename is `requirements` to `functional_requirements`.

## Evidence

`DatasheetEvidence` names document, manufacturer, revision, page or section, the constraint and where the file is. A digest is optional in the model, but the checks that open the document require it. Nothing here proves that a document is genuine or that a value was read correctly. More under [Parts and datasheets](../domains/components-and-datasheets.md).
