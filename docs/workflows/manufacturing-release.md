---
type: workflow
title: Two-phase signed release
description: How morphe release prepares a candidate from reviews and signed approvals, how finalize approves exactly those files, and what cannot be waived.
tags: [release, attestations, signatures, manufacturing]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-601f2c4434d66b93e3f9c640
    resource: repo://src/morphe/release/attestations.py
  - id: openwiki-source-1cb7d87fa2b8dcb7747e3b28
    resource: repo://src/morphe/release/coordinator.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Two-phase signed release

`morphe release` packs a board for manufacturing after independent people have approved it. The code is in `src/morphe/release/`. It never uploads or orders anything.

It is separate from `morphe.toml` and [export-fab](project-verification.md). Its input is a YAML file (`ReleaseProject`) that names author, specification, schematic, board, BOM, manufacturing profile, critical-net plan and Gerber layers. An example is `examples/populated-fixture/release.yaml`.

```mermaid
flowchart LR
  A["--identity-only"] --> B["reviews and signed approvals for the digest"]
  B --> C["prepare: checks, gates, exports"]
  C --> D["candidate-manifest.json"]
  D --> E["signed approvals for the candidate"]
  E --> F["--finalize"]
  F --> G["manifest.json"]
```

## 1. Identity

`--identity-only` prints a digest over the Git revision, the named inputs, the gate policy and the KiCad files next to them. Uncommitted changes are allowed, but their exact bytes are part of the digest. All approvals must name it.

## 2. Prepare

`release` does the following. An input that cannot be used stops it at once, and a failed check or missing approval stops it before anything is exported:

1. the manufacturing profile is qualified and its evidence at most 90 days old; layers and thickness match the board,
2. 3D models are inside the project and part of the digest, the specification is valid, and BOM and board agree,
3. every net is classified, and critical nets are reviewed with a signed binding,
4. at least one current independent review, and none that blocks,
5. fresh ERC, and DRC with parity,
6. all gates, then Gerbers, drill, STEP and positions, each checked.

A baseline of 17 gates is always added. A gate file can add more, but it cannot weaken one of these. Nine of them are signed approvals by people, the other eight are computed.

The result is a candidate with WARN, never PASS. It contains copies of all sources, reviews and approvals.

## 3. Finalize

`--finalize` checks that candidate, sources and Git revision are unchanged. It then needs signed approvals for `gerber.review` and `review.final-artifacts`, bound to the digest of the candidate. This way nobody can approve Gerbers before they exist. Without valid approvals the candidate stays as it is.

## Attestations

An `Attestation` is signed with Ed25519 outside of Morphe, by an issuer in the file given with `--trusted-signers`. It names one check, a digest, a reason, evidence and an expiry.

- An approval counts only for a manual gate, and only from a reviewer who is not the design author.
- A waiver needs an issuer with the role `human` and a gate with `allow_human_waiver`. No gate in `config/release-gates.yaml` allows one.
- An unknown, expired, duplicate or unneeded attestation is an error.

`morphe evaluate-gates` applies the same policy to a report that already exists. It is useful for tests, but it is no release: the release itself never accepts results from outside.

## Limits

- Export checks look at envelopes, layers and drill categories. They do not judge the content.
- `config/manufacturing/jlcpcb-4layer.yaml` is an example of a profile. Whether it counts depends on its `status` and dates.
- Assembly and measured DFM features are separate checks in `src/morphe/manufacturing/`. The gate `dfm.review` is a signed review.

Tests: `tests/test_populated_release.py` runs both phases with real KiCad, `tests/test_foundation.py` and `tests/test_m4.py` cover gates and attestations.

See also [Agent roles](../agents/roles-and-review.md) and [Results and evidence](../concepts/verification-model.md).
