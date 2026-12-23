---
type: domain
title: KiCad
description: How Morphe runs KiCad 10 on a copy, reads ERC and DRC reports strictly, takes snapshots, checks edits, renders boards and judges visual reviews.
tags: [kicad, erc, drc, rendering, snapshots]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-4831ba3d5d859aa0d62db73d
    resource: repo://src/morphe/kicad/__init__.py
  - id: openwiki-source-d7756de83984093c4363fa37
    resource: repo://src/morphe/kicad/reports.py
  - id: openwiki-source-edcf2c4ce477e1c6fcf70f1b
    resource: repo://src/morphe/kicad/visual_review.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# KiCad

`src/morphe/kicad/` wraps `kicad-cli`. Only KiCad 10 is accepted. Any other version is an error.

## Running KiCad

`KiCadCLI` copies the design files to a temporary directory, runs the command there, and compares the originals with their digests afterwards. A design that changed meanwhile, or an empty output, is an error. The output path must be new.

The run has a KiCad configuration of its own, so the result does not depend on somebody's settings. KiCad's own libraries are offered only if the design uses more than it brings along, because loading them takes more than a gigabyte of memory.

Zones are never refilled, because a check must not change the design. Whoever edits the board has to save it with filled zones.

## ERC and DRC

`interpret` in `reports.py` does not trust the exit code alone. It gives ERROR if the report is not from this run, has another schema or source, leaves out a severity or category, or contradicts the exit code.

- An error in KiCad is FAIL.
- A warning is WARN, and so is an excluded violation: excluding it in KiCad does not hide it here.
- Checks that the project ignores are listed as WARN.

Each finding gets a position, layer and net where they can be found. Some KiCad versions write ERC positions 100 times too small. The reader recognises this from the drawing, and gives no position if it cannot tell.

Project gates run ERC, and DRC with schematic parity. `morphe check-kicad` checks single files and needs `--parity` for that.

## Netlist and snapshots

`netlist.py` reads components, pins and nets from KiCad's own export, for the BOM and the [FPGA pins](engineering-checks.md).

A `Snapshot` holds the text of design files with their digests. [Reviewers](../agents/roles-and-review.md) get this instead of access to files.

## Editing with a check

`mutate_verify` in `workflow.py` wraps an edit: snapshot, change plan if there is one, edit, new snapshot, ERC and DRC. Checks run even if the edit failed halfway. If the files cannot be read afterwards, the result is ERROR and earlier evidence counts as invalid.

## Images

`render_board` draws top, bottom and isometric PNGs. It writes `views.json` with cameras, visible layers, and which 3D models were drawn, missing or exempt with a reason. A missing model or a hidden layer gives WARN.

`VisualReview` turns observations into results. An image can only nominate a fault:

| Seen | Other check | Result |
|---|---|---|
| fault | FAIL | FAIL |
| fault | anything else, or none | WARN |
| nothing | FAIL or WARN | that status |
| nothing | PASS | PASS, if models and layers were visible |
| nothing | none | SKIP |
| hidden | PASS or none | SKIP |

A category that nobody reviewed is SKIP too. The evaluation behind this is in `research/results/visual-review-evaluation.json`.

## Placement

`src/morphe/layout/` checks declared regions, mechanical anchors and distances. It measures from the anchor of a footprint and not from pads or bodies. Distances without data are SKIP.

Tests: `tests/test_m1.py`, `tests/test_kicad_configuration.py`, `tests/test_visual.py`, `tests/test_visual_review.py`.
