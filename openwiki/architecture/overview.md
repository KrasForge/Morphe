---
type: architecture
title: Architecture
description: The layers of Morphe, its entry points, how a check travels from a design to a verdict, and where untrusted code and external tools are kept apart.
tags: [architecture, trust-boundaries, processes]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-cfa9ba98687a19923d350efe
    resource: repo://src/morphe/cad/__init__.py
  - id: openwiki-source-4831ba3d5d859aa0d62db73d
    resource: repo://src/morphe/kicad/__init__.py
  - id: openwiki-source-307b0fa8dd16a674eb706eb2
    resource: repo://src/morphe/verification/process.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Architecture

Morphe is a Python library with three programs. It checks hardware designs and writes fabrication files only if the checks pass. Designs live in their own repositories. This one holds the engine, test projects and research.

```mermaid
flowchart LR
  CLI["morphe (CLI)"] --> Gates["gates.py"]
  MCP["morphe-mcp (server)"] --> Gates
  CLI --> Release["release/"]
  CLI --> Catalog["verifier catalog"]
  PV["pcb-verifier (MCP)"] --> Catalog
  Gates --> Domains["kicad, bom, cad, mechanical, fea, engineering"]
  Release --> Domains
  Catalog --> Pure["engineering, bom, manufacturing: pure data"]
  Domains --> Tools["kicad-cli, OpenCASCADE, Gmsh, CalculiX"]
  Domains --> Report["VerificationReport"]
  Pure --> Report
```

## Entry points

| Program | Code | Purpose |
|---|---|---|
| `morphe` | `src/morphe/cli/` | every command for people and CI |
| `morphe-mcp` | `src/morphe/server/` | the project gates for agents, over stdio or HTTP |
| `python -m morphe.verifier` | `src/morphe/verifier/` | read-only checks on data that the caller supplies |

## Two ways to a result

**Project gates** read `morphe.toml` and check everything that it names. This is the everyday path, see [Project gates](../workflows/project-verification.md).

**The signed release** adds reviews and approvals by other people and works in two phases, see [Manufacturing release](../workflows/manufacturing-release.md). It has a configuration file of its own and does not read `morphe.toml`.

Passing the first does not replace the second. The files of `export-fab` say so in their manifest.

## Layers

- `models/`: results, reports and content digests, used by everything else. See [Results and evidence](../concepts/verification-model.md).
- `verification/process.py`: how the domains start external programs. It takes a list of arguments and no shell command, always has a timeout, and turns a missing program or a timeout into data.
- Domains: [KiCad](../domains/kicad.md), [electrical checks](../domains/engineering-checks.md), [CAD and mechanics](../domains/mechanical-and-fea.md), [parts and datasheets](../domains/components-and-datasheets.md).
- `gates.py` and `release/`: decide.
- `agents/`: [roles and review](../agents/roles-and-review.md) for a harness outside of this repository.

## Boundaries

**A project's CAD modules are code.** They run in a fresh process with a small fixed environment, so they do not see the variables of the caller. This keeps secrets out of the environment, but it is no sandbox: the process can still read files of the same user. That is why signing is a command of its own, and why the image's smoke test never mounts the key where project code runs.

**KiCad works on a copy.** The adapter copies the design to a temporary directory with a KiCad configuration of its own, and compares the originals afterwards.

**The verifier opens no design files.** It gets text and numbers, and works in a child process with limits for time, CPU and memory.

**The server writes into no project.** It checks copies named by their digest, see [MCP servers](../integrations/mcp-servers.md).

## Rules that hold everywhere

- Morphe's own data models are strict: unknown fields, NaN and infinity are refused.
- Results are bound to the digest of what was checked. A change during a run is an error.
- Output goes to a new directory. Existing results are not overwritten.
- A failure of a tool is ERROR, and what could not be examined is SKIP. Neither is a pass.
