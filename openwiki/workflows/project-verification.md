---
type: workflow
title: Project gates and fabrication files
description: The morphe.toml manifest, the order of the gates in verify, what export-fab writes, and how receipts, signatures and the release card work.
tags: [manifest, gates, export, receipt]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-8f4f9998551446a6bf16b102
    resource: repo://src/morphe/gates.py
  - id: openwiki-source-131b0f164ed235265ffab521
    resource: repo://src/morphe/receipt.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Project gates and fabrication files

## The manifest

A project is a directory with `morphe.toml` (schema `morphe.project-v1`, model in `src/morphe/project.py`). Only `schema`, `name` and `revision` are required.

| Entry | Content |
|---|---|
| `ratings` | file with [cited limits](../domains/components-and-datasheets.md) |
| `[board]` | KiCad board and schematic in one directory, voltages of the rails, components without a body |
| `[[fpga]]` | constraint file, device file and net names |
| `[[part]]` | something the project makes: entry point, parameters, process, position |
| `[[hardware]]` | something it buys: manufacturer, part number, positions |
| `[[keepout]]` | space that must stay free |
| `[[fea]]` | a stress case |
| `[[section]]`, `[[anchor]]` | extra cuts for drawings, mounting points |

Paths must stay inside the project, names must be unique, and unknown entries are refused. Symbolic links in a project are an error.

## verify

`verify_project` in `gates.py` runs whatever the manifest asks for:

1. digest of every source file; `build/`, `.git`, `.venv` and caches do not count,
2. [KiCad](../domains/kicad.md) ERC, DRC with parity, netlist and FPGA pins,
3. bill of materials and derating,
4. [parts, collisions, drawings and stress](../domains/mechanical-and-fea.md),
5. the digests again. A change during the run is an error.

A gate that the manifest does not ask for does not run and does not appear in the report. A project without a board gets no electrical check, and nothing warns about that.

The report is `verification.json` in the output directory.

## export-fab

`export_fab` runs all gates itself. There is no way to hand in an older report or to leave a gate out. Every result has to be PASS. The one exception is a stress case with `required = false` whose solver is missing: the files then list it under `skipped`.

`fab/` contains Gerbers, drill files, positions, KiCad's BOM and STEP for a board, plus `bom.json`, drawings, colliders and STEP files of the parts. `manifest.json` holds the digest of each file and the notice that nobody has approved them. If an export fails, the directory stays `fab.unfinished`.

## Receipt

Next to `fab/` lies `receipt.json`: project, revision, source digest, every check with its status, tool versions and the digest of the manifest.

```sh
morphe sign-receipt build/export --key receipt.pem
morphe verify-receipt build/export --public-key receipt.pub
```

Both commands first check that `fab/` holds exactly the files of the receipt. The key is Ed25519, and other users may not have access to its file. The signature says that the holder of the key ran these gates. **It is not an approval for manufacturing**, which is the [signed release](manufacturing-release.md). No tool for agents signs.

## Release card

`morphe release-card` writes an HTML page and an effect proposal into a Praxis workspace, so that a person can decide in Modulo's Reviewer Inbox. The page shows the checks, changes in the BOM, and drawings with new and removed lines compared with a previous export. Without `--public-key` the page says that the signature was not checked.

Praxis itself can check a receipt through the [validation endpoint](../integrations/mcp-servers.md).

Tests: `tests/test_project.py`, `tests/test_handoff.py`, `tests/test_sabotage.py`.
