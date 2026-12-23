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

The wiki in `openwiki/` is written by [OpenWiki](https://github.com/langchain-ai/openwiki) from source and tests.
Do not edit its pages by hand; ask your coding agent to update it after a change.

| Topic | |
|---|---|
| Where to start | [quickstart.md](openwiki/quickstart.md) |
| Architecture | [architecture/overview.md](openwiki/architecture/overview.md) |
| Results, statuses and evidence | [concepts/verification-model.md](openwiki/concepts/verification-model.md) |
| The manifest, its gates and fabrication files | [workflows/project-verification.md](openwiki/workflows/project-verification.md) |
| Two-phase release with signatures | [workflows/manufacturing-release.md](openwiki/workflows/manufacturing-release.md) |
| KiCad | [domains/kicad.md](openwiki/domains/kicad.md) |
| Electrical checks and simulation | [domains/engineering-checks.md](openwiki/domains/engineering-checks.md) |
| CAD, mechanical checks, FEA | [domains/mechanical-and-fea.md](openwiki/domains/mechanical-and-fea.md) |
| Parts, sourcing, datasheets | [domains/components-and-datasheets.md](openwiki/domains/components-and-datasheets.md) |
| Agents and independent review | [agents/roles-and-review.md](openwiki/agents/roles-and-review.md) |
| MCP servers | [integrations/mcp-servers.md](openwiki/integrations/mcp-servers.md) |
| Development, CI, container image | [operations/development.md](openwiki/operations/development.md) |

The repository was called Kanon until December 2026, and its package `astra_pcb`. MIT license.
