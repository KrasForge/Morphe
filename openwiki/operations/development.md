---
type: operations
title: Development, CI and container image
description: How to set up Morphe, which extras and tools exist, how tests and workflows are divided, what the image contains, and where research results are.
tags: [development, ci, testing, container]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-05ccef8d4cf1698187f20464
    resource: repo://pyproject.toml
  - id: openwiki-source-a19e7b210f3f5f147c271314
    resource: repo://tests/test_fea.py
  - id: openwiki-source-9d043b795099c284c68dddbd
    resource: repo://tests/test_sabotage.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Development, CI and container image

## Setup

Python 3.12 or newer and `uv`:

```sh
uv sync --extra dev --extra geometry
uv run pytest -m 'not integration'
uv run ruff check .
uv run morphe doctor
```

| Extra | For |
|---|---|
| `dev` | pytest and ruff |
| `geometry` | build123d: parts and assembly checks |
| `server` | `morphe-mcp` |
| `visual` | drawing Gerber files with Gerbonara |
| `science` | the return path solver in `research/` |

External programs: KiCad 10, ngspice 42 or newer, Gmsh, CalculiX, bubblewrap, FreeCAD, gerbv. `morphe doctor` looks for Git, KiCad, ngspice and FreeCAD. It does not look for Gmsh, CalculiX or bubblewrap.

## Tests

Tests that need external programs carry the marker `integration`. Most skip themselves if the program is missing, so a green run on a small machine says little about them. Read the skips with `-ra`. Two CI jobs set variables that turn a skip into a failure: `MORPHE_REQUIRE_FEA` and `MORPHE_REQUIRE_REVIEWER_ISOLATION`.

`tests/test_sabotage.py` shows that the gates work: `examples/reference-node` must export, and every broken version of it in `tests/sabotage/mutations.py` must be stopped by the check that it names. A new gate should get a mutation there.

## Workflows

| Workflow | Does |
|---|---|
| `ci.yml` | tests and ruff on Python 3.12 and 3.13, and one example specification |
| `kicad.yml` | the integration tests with real KiCad and ngspice on Fedora 44 |
| `fea.yml` | stress tests with real Gmsh and CalculiX |
| `reviewer-isolation.yml` | the reviewer sandbox with real bubblewrap |
| `image.yml` | builds and tests the image; on `main` the shared workflow of Oikos publishes it |

## Container image

`deploy/oci/Dockerfile` contains KiCad with its libraries, build123d, Gmsh, CalculiX, Morphe with its server, and the reference node. It is meant for hosts without a network, such as Praxis runs. Base images and archives are pinned by digest, Debian packages by a snapshot day, and Python packages by `uv.lock`. It runs as user 1000 and does not include ngspice, FreeCAD or bubblewrap.

`deploy/oci/smoke.sh IMAGE` exports, signs and verifies the reference node, solves a stress case and starts the server. All of it runs without network, on a read-only file system and without capabilities. The signing key is mounted only for the signing step, because the modules of a project are code.

## Examples

- `examples/reference-node`: a complete project with board, FPGA, enclosure and screws. Its parts are synthetic.
- `examples/populated-fixture`: input for the [signed release](../workflows/manufacturing-release.md).
- `examples/minimal-board`: a specification without a board.
- `examples/simulation`: ngspice jobs.

## Research

`research/` is not part of the package. Its measurements are in `research/results/`, and some tests check them:

| Topic | Program | Result |
|---|---|---|
| Reading tables from datasheets | `research/datasheets/` | `datasheet-evaluation.json` |
| Return current in planes | `return_path_solver.py` | `return-path-solver.json` |
| General against directed routing | `research/routing/` | `routing-comparison.json` |
| What a visual review finds | `visual_defects.py` | `visual-review-evaluation.json` |

The boards in these experiments are synthetic, and nothing there accepts a limit for a design.

## Rules for changes

`AGENTS.md` and `CONTRIBUTING.md` are binding. In short: a new check needs a real implementation and tests of its failures, a schema change needs valid and invalid examples, and datasheets or models are added only with permission to redistribute them.
