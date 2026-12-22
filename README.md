# Morphe

Morphe checks hardware projects and lets fabrication files out only when every gate passes. It
builds parametric CAD, runs KiCad's own checks, and records what it checked and on which input.
Designs live in their own repositories; this one holds the engine and small test projects.

A PASS means that the named check passed. It does not mean that a board works. Checks that were
skipped or could not run never count as passed, and a release also needs signed approvals by
somebody other than the designer.

```sh
uv sync --extra dev --extra geometry
uv run morphe init my-node            # a project with one part
uv run morphe verify my-node          # every gate of my-node/morphe.toml
uv run morphe export-fab my-node      # the fabrication files, if every gate passes
uv run morphe doctor                  # which external tools are there
```

Exit codes: 0 all passed, 1 failed, 2 only warnings or skipped checks.

| Topic | |
|---|---|
| The manifest and its gates | [docs/project.md](docs/project.md) |
| What works and what does not | [docs/capabilities.md](docs/capabilities.md) |
| KiCad, simulation, electrical checks | [docs/kicad.md](docs/kicad.md), [docs/engineering-verification.md](docs/engineering-verification.md), [docs/advanced-engineering.md](docs/advanced-engineering.md) |
| Two-phase release with signatures | [docs/manufacturing-release.md](docs/manufacturing-release.md) |
| Container image without a network, Praxis | [docs/image.md](docs/image.md) |
| Agents, MCP servers, integrations | [docs/mcp-server.md](docs/mcp-server.md), [docs/pcb-verifier.md](docs/pcb-verifier.md), [docs/integrations.md](docs/integrations.md), [docs/walkthrough.md](docs/walkthrough.md) |
| Architecture and development | [docs/architecture.md](docs/architecture.md), [docs/development.md](docs/development.md), [AGENTS.md](AGENTS.md) |

The repository was called Kanon until December 2026, and its package `astra_pcb`. MIT license.
