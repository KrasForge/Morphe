# morphe-mcp

The gates of a project as MCP tools for agents.

```sh
uv sync --extra server --extra geometry
morphe-mcp --projects ~/hardware --state ~/.local/state/morphe-mcp --tokens tokens.json
```

It serves `http://127.0.0.1:8250/mcp`. Every directory in `--projects` that has a `morphe.toml` is
a project. With `--stdio` it serves whoever started it, with the scopes given by `--scope`
(`morphe:read` if none).

| Tool | Scope | Does |
| --- | --- | --- |
| `build_parametric_cad` | `morphe:build` | builds all parts, with other parameters if given, as a candidate |
| `run_eda_checks` | `morphe:read` | ERC, DRC, board against schematic, FPGA pins |
| `check_assembly_interference` | `morphe:read` | collisions, with volume and place |
| `render_orthographic_views` | `morphe:read` | views and sections as SVG |
| `audit_bom` | `morphe:read` | BOM, cited ratings, derating, pins |
| `verify_and_pack_fabrication` | `morphe:fabricate` | every gate, then `fab.zip` if all pass |

**Candidates.** The server never writes into a project. A candidate is a copy of its sources, named
by their digest. `build_parametric_cad` can give new values to parameters that `morphe.toml`
already names, and to nothing else: a caller chooses values, never what runs. Whoever keeps the
result writes the values into the project's `morphe.toml`. The digest of the project then differs
from that of the candidate, because the candidate's manifest has no comments, so verify it again.

**Answers.** At most 2 KiB. The full report, drawings, STEP files and the archive are artifacts,
named by their SHA-256 and readable as MCP resources (`morphe://artifacts/<sha256>`). If findings
do not fit, `not_shown` counts them and the first artifact holds the whole answer.

**Status.** `PASS` only if every check ran and passed. `FAIL`, `INCOMPLETE` (skipped or with
warnings) and `ERROR` are not a pass; `ERROR` is also an error in MCP. The packed files are not
approved for manufacturing, which takes the [signed release](manufacturing-release.md).

**Access.** The token file must be readable by nobody but its owner and group:

```json
{"<32 characters or more>": {"client_id": "techne", "scopes": ["morphe:read", "morphe:build"]}}
```

A changed file counts at once, a broken one lets nobody in. A listener beyond the loopback
interface needs `--tls-cert`, `--tls-key` and `--tls-client-ca`. Each call is written to
`audit.jsonl` in the state directory before it runs.

With `--receipt-public-key` it also answers [Praxis' question](image.md#praxis) whether fabrication
files have a valid receipt. That takes the scope `morphe:validate`.

**Limits.** Calls run one after another. A project's CAD modules are Python and run with the rights
of the server, so serve only projects whose sources you trust. The state directory grows up to
5 GiB, then new candidates are refused until its operator clears it. Anyone with `morphe:read` can
read every artifact whose digest they know.
