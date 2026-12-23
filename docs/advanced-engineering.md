# Advanced engineering contracts

The M5 modules validate declared engineering facts. They do not extract a complete
physical/electrical model from an arbitrary board. Every reported PASS is limited to
its named check, input assumptions and cited rule set.

`engineering.audio.AudioChain` uses loaded voltage gains and sine-equivalent RMS levels.
It propagates nominal and maximum signals, checks ADC/DAC and stage full-scale envelopes,
headroom, and balanced/unbalanced interface declarations. The caller must account for
loading, DC offsets, frequency dependence and crest factor in the declared limits.
`NoiseBudget` computes first-order Johnson, white amplifier and integrated converter noise
using output gains, equivalent noise bandwidth and root-sum-square combination. Correlated
sources are rejected; 1/f spectra and frequency-dependent transfer functions are not inferred.
`OpAmpEnvelope` checks supply/common-mode/output/GBW constraints and cited minimum stable
gain/capacitive load limits. Unknown stability data is SKIP; it is not a loop-gain solver.

`engineering.fpga_device.DeviceRules` extends the bank adapter with physical pin functions,
clock capability, reciprocal differential partners, VREF requirements, configuration pins,
boot interfaces/straps/qualified flash MPNs, sequencing and device-specific decoupling.
No real vendor-family database is bundled. Rules must be reviewed against the exact
part/package/revision. Rail timing observations distinguish power-up and power-down;
supply separate ordered rules for each direction. Never assume reverse sequencing is valid.
Missing timing/rule information or a device-rule citation is SKIP. Declared boot compatibility does not test hardware.

`engineering.clocks.ClockTree` validates a graph and checks declared ratios, fanout,
termination, jitter budgets and domain changes. It does not establish timing closure or
clock-domain crossing correctness. `bom.alternates.Alternate` requires separate evidence
for pinout, electrical, footprint, timing, thermal, firmware, assembly and lifecycle
compatibility. It never substitutes parts. See "Timing of an alternate part" below. `agents.change_plan.ChangePlan` records intended operations,
affected objects, checks, risks and rollback artifacts. Explicit-user-intent text must
come from the trusted harness; a model filling that field cannot authorize itself.

### Comparing a plan with what changed

`agents.change_plan.compare(plan, before, after)` takes the two snapshots of a change;
`mutate_verify(..., plan=plan)` does it together with ERC and DRC, and stops before the change
if the plan was made for another state. It compares the top-level objects of `.kicad_pcb` and
`.kicad_sch` files, and other files as a whole.

`affected_objects` may name an object by reference (`R1`), net (`net:SDA`, for tracks, vias,
zones and labels), identity (`uuid:...`), kind (`segment`, `setup`) or file
(`file:node.kicad_pcb`). A kind or a file covers everything in it, so prefer the narrow names.
An object that moves to another net needs both nets in the plan.

| Result | Meaning |
|---|---|
| `change.scope` | FAIL: an object changed that the plan does not name. ERROR: stale plan or unreadable result |
| `change.completeness` | WARN: a planned object did not change |
| `change.sensitive` | FAIL: another value, part number, footprint, layer set or stackup without a declaration in the plan |

The order of objects, KiCad's own version text and computed zone fills are no changes. A change
of a bank voltage cannot be read from these files. The comparison approves nothing and undoes
nothing.

### Timing of an alternate part

`Alternate.timing` lists each time that matters, for both parts and for the design:

- `delivers`: the part produces the time, for example a propagation delay. The candidate's
  range has to lie inside the range that the design accepts.
- `requires`: the part needs the time, for example a setup time. The range that the design
  provides has to lie inside the candidate's range.

A violated range is a FAIL, whatever the written assessment says. A missing range, a missing
end that the comparison needs, or a missing source is a SKIP. A part without relevant timing
needs `no_timing_reason`; an empty list alone is a SKIP. The check compares declared numbers
for declared conditions. It does not read datasheets, scale values to other temperatures or
loads, or replace a timing analysis of the whole path.

## Geometry and visual artifacts

Install `uv sync --extra dev --extra visual --extra geometry` for optional Gerbonara and
OpenCascade dependencies. `mechanical.collision.check_collision` reads two immutable STEP
solids in an explicitly evidenced shared coordinate frame. It measures actual boolean
intersection volume and minimum separation in millimetres in a bounded worker. Invalid
or surface-only models cannot prove collision freedom. The test uses overlapping and
separated solids with known 500 mm³ overlap and 2 mm clearance. Geometry completeness,
connector mating space, cable bends and tolerances still require review. FreeCAD remains
an optional unqualified integration; OpenCascade is the qualified geometry backend here.

`kicad.visual.render_board` generates top, bottom and isometric PNGs using KiCad 10 and
records hashes/source receipts. Manufacturing Gerber rendering uses explicit Gerbonara
layer mappings. Artifact-generation PASS is not visual approval. Use the
[visual rubric](../skills/pcb-red-team/references/visual-review.md) and retain view/layer/
revision identity. Empty native fixtures qualify the tool path, not populated-board quality.

See the [verifier MCP API](pcb-verifier.md) for check schemas and the bounded CLI. The
[PDF ingestion](research/datasheet-ingestion.md), [return-path](research/return-paths.md)
and [critical-routing](research/critical-routing.md) research reports document observed
failure modes, source citations, practical approaches and remaining experiments.
