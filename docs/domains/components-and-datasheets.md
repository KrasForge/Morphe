---
type: domain
title: Parts, sourcing and datasheets
description: How the bill of materials is built and checked, how ratings must cite documents, how derating works, and what supplier lookups and alternate checks do not decide.
tags: [bom, derating, datasheets, sourcing]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-23T21:21:40.407Z
sources:
  - id: openwiki-source-5ad1c17a345d464ff1b3d49f
    resource: repo://src/morphe/bom/alternates.py
  - id: openwiki-source-9078272e8f41551129930176
    resource: repo://src/morphe/bom/jlcsearch.py
  - id: openwiki-source-35dca3fc89a5caa2f6333898
    resource: repo://src/morphe/bom/ratings.py
  - id: openwiki-source-a76867ad4305afefe621a3bd
    resource: repo://src/morphe/bom/sourcing.py
generated: { by: "claude-code", at: "2026-12-23T21:21:40.407Z" }
---

# Parts, sourcing and datasheets

## Bill of materials of a project

`audit` in `src/morphe/bom/rollup.py` builds one list for fitted components, printed or machined parts and bought hardware (`morphe.bom-v1`). [Project gates](../workflows/project-verification.md) run it every time. Its checks:

| Check | Fails if |
|---|---|
| `bom.ratings` | the ratings file is missing for a board, or a citation does not hold |
| `bom.materials` | a part names a material without cited values, or it gets too hot |
| `bom.integrity` | a manufacturer part number is missing or ambiguous, or one number has two values or packages |
| `bom.parity` | schematic and populated footprints disagree |
| `bom.pins` | pins of a symbol and pads of its footprint do not match one to one |
| `bom.derating` | a component exceeds the share of its rating that the project allows |

Pads without a pin have to be declared in `extra_pads` of the manifest.

## Cited ratings

The ratings file is TOML. A bare number is refused: each rating is a value with a document, a page or section, and a quote that contains the number. The document has to be in the project with the right digest. For text files (`.md`, `.txt`, `.csv`) the quote must also occur in the document. In a PDF the quote is **not** looked up, so a person has to check it.

`[use]` says what the design asks of each component. This is a claim of the designer, with a `basis`.

### Derating

`[derating]` sets which share of voltage and power may be used, the ambient temperature and a temperature margin. The voltage across a component is the larger of the designer's figure and what the known supply nets show, so a claim cannot hide a higher supply. A component on a net without a known voltage needs an explicit `voltage_v`. Temperature is ambient plus power times the cited thermal resistance.

## Datasheet registry

`datasheets/registry.py` keeps documents by id and SHA-256. A `SourcedLimit` compares a value with a cited limit, and gives ERROR for an unregistered document, changed content or another unit. `morphe check-datasheet-limits` runs a list of them.

Morphe does not extract values from datasheets. `research/datasheets/` has an experiment for that, and its rows are candidates for a review. See [Development](../operations/development.md).

## Sourcing

`morphe source-part` asks a public catalogue, JLCSearch by default or Adafruit. A found part gives WARN and not PASS, because these sources leave out important facts, such as currency or the age of the stock figure. With `--expected-mpn` any other part number is an error. Nothing is ever substituted.

`sourcing_risk` warns about unknown manufacturer or stock, a lifecycle other than active, old observations (24 hours by default) and fewer than two independent sources. `SupplierAdapter` can use a configured supplier MCP server and gives SKIP without one.

## Alternates

`Alternate.check` compares a candidate over eight criteria: pinout, electrical, footprint, timing, thermal, firmware, assembly and lifecycle. Anything not assessed gives SKIP. Timing is compared with numbers, and a statement that the timing fits does not outweigh them. A PASS never permits a substitution, which needs the owner's intent.

## Other BOM input

`import_bom` reads canonical JSON or a KiCad CSV and expands grouped references. `BOMPolicy` adds manufacturer aliases, exclusions with a reason, and allowed ordering suffixes. The [signed release](../workflows/manufacturing-release.md) uses the import, `morphe check-bom --policy` the policy.

Tests: `tests/test_rollup.py`, `tests/test_alternates.py`, `tests/test_remaining_bom.py`, `tests/test_public_sourcing.py`.
