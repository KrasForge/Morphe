---
type: integration
title: MCP servers and the Praxis validator
description: The tools, scopes, tokens and limits of morphe-mcp, the validation endpoint for Praxis, the read-only pcb-verifier, and the audited mapping to external MCP servers.
tags: [mcp, praxis, security, api]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-a6b0376d4f21483876ca12a4
    resource: repo://src/morphe/server/__init__.py
  - id: openwiki-source-30a42b88636261517491659e
    resource: repo://src/morphe/server/access.py
  - id: openwiki-source-3df517d8876225ce096d8219
    resource: repo://src/morphe/server/store.py
  - id: openwiki-source-19294e787dc9018656085f7c
    resource: repo://src/morphe/server/tools.py
  - id: openwiki-source-df5333ba75dade333ec6d0c3
    resource: repo://src/morphe/verifier/__main__.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# MCP servers and the Praxis validator

Morphe has two MCP servers and can use others as a client.

## morphe-mcp

`src/morphe/server/` offers the [project gates](../workflows/project-verification.md) to agents. It needs the extra `server`.

```sh
morphe-mcp --stdio --projects DIR --state DIR --scope morphe:read
morphe-mcp --projects DIR --state DIR --tokens FILE
```

| Tool | Scope |
|---|---|
| `build_parametric_cad` | `morphe:build` |
| `run_eda_checks`, `check_assembly_interference`, `render_orthographic_views`, `audit_bom` | `morphe:read` |
| `verify_and_pack_fabrication` | `morphe:fabricate` |

A caller sees only the tools of its scopes. With `--stdio` the scope is `morphe:read` unless others are named.

### Candidates

The server never writes into a project. A candidate is a copy of the sources, named by its digest, and every tool works on one. A caller can change values of parameters that the manifest already names. It cannot add parameters or change code. A candidate or artifact whose content no longer fits its name is refused.

Answers stay within about 2 KB. The full report, drawings and files are artifacts, readable as `morphe://artifacts/<digest>`. The verdict is PASS, FAIL, INCOMPLETE or ERROR, and only PASS is a pass. Packed fabrication files always say `approved: false`.

The state directory may hold 5 GiB. After that the operator has to clear old candidates. Tools run one at a time, because KiCad and OpenCASCADE need a lot of memory.

### Access over HTTP

- Default address is `127.0.0.1:8250`, path `/mcp`. `/health` needs no token.
- Every request needs a bearer token from the token file. Tokens have at least 32 characters. Others may not read the file, and the group may not write it.
- A changed token file counts at once. A broken one lets nobody in.
- An address that other machines can reach requires TLS with client certificates.
- Renewed certificates are picked up while running.

Each call is written to `audit.jsonl` before it runs. If that fails, the call does not run. The log contains up to 500 characters of the arguments.

### Validation for Praxis

With `--receipt-public-key` the server also answers `POST /v1/validate` for callers with `morphe:validate`. Praxis sends the files of a snapshot. They pass only if they are the output of `export-fab` with a receipt signed by that key. Nothing that was sent is run. The limit is 64 MiB.

## pcb-verifier

`python -m morphe.verifier` speaks MCP over stdio and offers 19 checks from `verifier/catalog.py`, all read-only and all on data in the request. The same checks run from the command line with `morphe check TOOL FILE`:

- power: `check_power_tree`, `check_regulator`, `check_power_sequencing`
- parts: `check_bom`, `check_native_bom`, `check_bom_sourcing`, `check_alternate`
- FPGA: `check_fpga_banks`, `check_fpga_pin_plan`, `check_fpga_boot`, `check_fpga_boot_wiring`
- board: `check_decoupling`, `check_connector_protection`, `check_testpoint_coverage`, `check_manufacturability`
- signals: `check_clock_topology`, `check_audio_signal_chain`, `check_audio_noise`, `check_opamp`

Each call runs in a child process with 10 seconds of CPU, 512 MiB of memory and 15 seconds in total. What the checks mean is under [Electrical checks](../domains/engineering-checks.md). Planned checks are not offered.

## External servers

`DesignerTools` in `kicad/mcp.py` maps a few operations to tools of a KiCad MCP server. The profile in `config/integrations/kicad-mcp.json` holds a digest of the server's tool list. If the list changes, the connection is refused until somebody qualifies it again. Writing needs `allow_write` for each call.

[Reviewers](../agents/roles-and-review.md) get no server at all. `morphe doctor --probe-mcp` tests whether the servers named in the environment answer, not whether they work correctly.

Tests: `tests/test_server.py`, `tests/test_validate.py`, `tests/test_planned_checks.py`.
