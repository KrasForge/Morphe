---
type: domain
title: CAD, assembly checks and FEA
description: How parts are built twice and measured, how collisions, drawings, colliders and anchors are made, how stress is calculated, and where FreeCAD fits in.
tags: [cad, build123d, interference, fea, freecad]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-cfa9ba98687a19923d350efe
    resource: repo://src/morphe/cad/__init__.py
  - id: openwiki-source-eb4c5b80cbba9a3235a4986e
    resource: repo://src/morphe/fea/__init__.py
  - id: openwiki-source-b94dfd847a1d63328c910bd7
    resource: repo://src/morphe/mechanical/colliders.py
  - id: openwiki-source-dedf31edc5b1ef71bffa677b
    resource: repo://src/morphe/mechanical/interference_worker.py
  - id: openwiki-source-e61cadbc263a88d885ab0fdb
    resource: repo://src/morphe/mechanical/interference.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# CAD, assembly checks and FEA

Lengths are in millimetres. The assembly uses the frame of the board.

## Building parts

A part is a Python function that returns one build123d shape. `src/morphe/cad/` builds each part twice, in separate processes with a small fixed environment. If the two STEP files or measurements differ, the part fails, because it depends on time, chance or order.

`worker.py` checks the geometry:

- valid topology, watertight, no edge shared by more than two faces, no loose face,
- the declared number of solids, each with positive volume,
- no surface that cuts itself,
- walls at least as thick as `min_wall_mm`, and no knife edges,
- size within `envelope_mm`, if given.

Walls between flat faces are measured pair by pair. Curved faces are also probed with a grid of rays, so a very local thin spot on a curve can be missed. Bought hardware gets no wall check. A part with a finding is not written, and the finding says where it is.

This needs the extra `geometry`. Without build123d the check is ERROR.

## Interference

`check_interference` intersects the solids of board, components, parts, hardware and keep-outs in pairs and names each collision with its volume and boxes. Board against its own components, and keep-outs against each other, are not compared.

- Every component needs a STEP model. One without is an error unless `board.flat` lists it, since nothing could be said about its fit.
- Threads displace material. `cuts_into` allows a volume for that.
- A keep-out can allow named bodies.
- Only contact and overlap in the nominal position are examined, not tolerances or movement.

`mechanical/collision.py` can also check a minimum distance between two STEP files. No gate calls it.

## Drawings and colliders

A verify run also writes front, top, right and isometric views and sections as SVG, with collisions marked, and `colliders.glb` for robotics and simulation tools. glTF uses metres and Y up, so the vertices themselves are converted. A mounting anchor must lie on a flat face of its part with the stated normal.

## Stress

`src/morphe/fea/` calculates linear static and thermal stress: Gmsh makes the mesh, CalculiX solves. A case names fixed and loaded faces by boxes, a mesh size and a target safety factor. It passes if yield strength divided by the highest von Mises stress reaches the target.

- Material values must be [cited](components-and-datasheets.md).
- The support force must balance the load, otherwise the result is an error.
- Without the programs a required case is FAIL. With `required = false` it is SKIP, and the fabrication files say so.
- One mesh is calculated. There is no check of convergence, buckling, fatigue or contact.

## STEP export of a release

`check_step` checks digest, envelope, millimetres and origin of KiCad's STEP file. `model_inventory` lists components without a model file. Neither checks that a model has the right size. Both belong to the [signed release](../workflows/manufacturing-release.md).

## FreeCAD

FreeCAD is optional and no project gate needs it. `mechanical/mcp.py` offers a designer two operations through an audited MCP server: read an object, and create a box and compare what was stored. `scripts/qualify_freecad.py` tests a real installation, and `config/integrations/freecad.example.json` records what was tested. That does not qualify other operations.

Tests: `tests/test_cad.py`, `tests/test_interference.py`, `tests/test_drawing.py`, `tests/test_fea.py`, `tests/test_freecad.py`.
