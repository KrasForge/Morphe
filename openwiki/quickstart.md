---
type: quickstart
title: Quickstart
description: What Morphe does, how to run it on a first project, how to read the result, and which wiki page answers which question.
tags: [quickstart, overview]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-40ce177be7b5fe339e02b814
    resource: repo://src/morphe/cli/__init__.py
  - id: openwiki-source-8f4f9998551446a6bf16b102
    resource: repo://src/morphe/gates.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Quickstart

Morphe checks hardware projects and writes fabrication files only if every gate passes. It builds parametric CAD, runs KiCad's own checks, audits parts against cited ratings, and records what it checked and on which input.

A PASS means that the named check passed. It does not mean that a board works, and it is no approval for manufacturing.

## First run

```sh
uv sync --extra dev --extra geometry
uv run morphe init my-node            # a project with one part
uv run morphe verify my-node          # every gate of my-node/morphe.toml
uv run morphe export-fab my-node      # the fabrication files, if every gate passes
```

A project with a board also needs KiCad 10, and one with stress cases Gmsh and CalculiX. `morphe doctor` looks for some of these tools. A complete example is `examples/reference-node`.

`verify` writes to `build/verify` and `export-fab` to `build/export` inside the project. Both refuse a directory that already exists, so remove the old one or use `--output`.

## Reading the result

Commands that run checks print a report as JSON. Exit codes: `0` all passed, `1` something failed or could not run, `2` only warnings or skipped checks. Look at `status`, `message` and `locations` of each result. SKIP means that there is no conclusion.

## Where to go

| You want to | Page |
|---|---|
| understand the parts of the engine | [Architecture](architecture/overview.md) |
| know what a status or digest means | [Results and evidence](concepts/verification-model.md) |
| write `morphe.toml`, export or sign a receipt | [Project gates](workflows/project-verification.md) |
| release a board with reviews and signatures | [Manufacturing release](workflows/manufacturing-release.md) |
| understand an ERC, DRC or rendering result | [KiCad](domains/kicad.md) |
| check power, FPGA pins, audio or a simulation | [Electrical checks](domains/engineering-checks.md) |
| fix a CAD, collision or stress finding | [CAD and mechanics](domains/mechanical-and-fea.md) |
| cite ratings or look up a part | [Parts and datasheets](domains/components-and-datasheets.md) |
| let agents design and review | [Agent roles](agents/roles-and-review.md) |
| connect an agent or Praxis | [MCP servers](integrations/mcp-servers.md) |
| change Morphe itself | [Development](operations/development.md) |

## Limits to know

- Most electrical checks compare declared values. They do not measure a board.
- Four further checks are only planned, see [Electrical checks](domains/engineering-checks.md).
- Morphe never orders or uploads anything.
