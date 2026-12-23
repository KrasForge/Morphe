# Advanced engineering contracts

The M5 modules validate declared engineering facts. They do not extract a complete
physical/electrical model from an arbitrary board. Every reported PASS is limited to
its named check, input assumptions and cited rule set.

`engineering.audio.AudioChain` uses loaded voltage gains and sine-equivalent RMS levels.
It follows levels and gain tolerances through the chain; see "Audio signal chain" below.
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

### FPGA boot wiring

`check_fpga_boot` judges what a boot plan declares. `check_fpga_boot_wiring` compares it with the
schematic: it takes the netlist (`kicad.netlist.read_netlist`), the pin plan, the voltages of the
rails and cited wiring rules for one interface.

| Result `fpga.boot-wiring.*` | What it compares |
|---|---|
| `parts` | MPN of the fitted FPGA and flash with the boot plan and the rules |
| `link.FUNCTION` | FPGA pin with flash pin, directly or through one allowed series resistor, and the name in the pin plan |
| `level.FUNCTION` | Side and resistance of each strap and pull. Parts marked "do not populate" do not count |
| `straps` | Whether the wiring rules cover every strap of the device rules |
| `supplies` | Voltages at flash and configuration bank with the boot plan and the flash limits |
| `header` | Each programming function from the FPGA pin to the header pin |

Resistors are parts named R and a number with two pins. A value that cannot be read, a rail without
a voltage or a missing rule is SKIP. The check does not see other parts that drive a boot net,
resistors inside a network or another part, translators, or signal quality.

### Power sequencing

`check_power_sequencing` takes the cited rules of one device and the observed rails. Each rail has
two events in each direction: going up it leaves zero (`start`) and becomes valid (`done`); going
down it leaves its valid range (`start`) and is discharged (`done`).

| Rule | What it limits |
|---|---|
| `order` | The time from `before` being done to `after` starting |
| `ramps` | The time a rail takes from start to done |
| `partial_power` | How long one rail may carry a voltage while another is not valid; 0 means never. Applies in both directions |
| `discharge` | The voltage left on a rail before it rises again |

`fpga.sequencing.rules.up` and `.down` fail if no sequence can satisfy all rules, and name rules
that contradict each other. There may be more than one such group; correct one and run it again.
A rail that was not observed gives SKIP. The times come from a measurement or simulation of the
caller; the check does not derive them from regulators or a schematic, and does not look at the
shape of a ramp. `check_sequence` stays for simple order rules with one time for each rail.

### Audio signal chain

`AudioChain.audit()` gives three results for each stage:

| Result | What it compares |
|---|---|
| `audio.headroom.STAGE` | The largest input signal with the input, output, ADC and DAC limits, at nominal, lowest and highest gain. The message names the corner and the place |
| `audio.interface.STAGE` | Balanced or unbalanced output of the stage before with the input |
| `audio.common-mode.STAGE` | The voltage to ground at the input with `input_limits_v` |

`gain_tolerance_db` has to cover parts, temperature and supply. Tolerances of the stages before
add up (all stages at their limit at once). A stage without a tolerance makes its own corners and
those of every later stage unknown.

`coupling` says how the input of a stage is connected. With `ac` the direct voltage is the stage's
`input_bias_v`; with `dc` it is `output_bias_v` of the stage before, or `source_bias_v` for the
first stage. An unbalanced input also moves by the peak of the signal at the highest gain, with a
crest factor of a sine. The common mode of a balanced input does not.

A missing value is SKIP. A failure that is certain without the missing value stays FAIL. The caller
accounts for loading and frequency dependence in the declared gains, and for a higher crest factor
in the declared levels. Common-mode rejection and turn-on transients are not checked.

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

`kicad.visual.render_board` generates top, bottom and isometric PNGs using KiCad 10. Next to them
it writes `renders.json` with the check results and `views.json` (schema `morphe.views-v1`) with
what is needed to read the images:

- hash of the board file and version of KiCad
- camera of each view, and the direction of the board axes in it. The bottom view is mirrored
- outline, drill/place origin and grid origin in millimetres of the board file
- layers that KiCad shows. It follows the plot settings of the board; a hidden copper, mask,
  silkscreen or outline layer gives WARN, because a clean image would prove nothing
- 3D models that are drawn, with hashes, and those that are missing. KiCad leaves a missing model
  out without an error, so it gives WARN here. `exemptions` names parts that need no model

Without KiCad 10 there is a single ERROR `visual.pcb.renderer` and no image. Pixel positions are
not recorded: KiCad centres the view on everything it draws, not on the outline. Manufacturing Gerber rendering uses explicit Gerbonara
layer mappings. Artifact-generation PASS is not visual approval. Use the
[visual rubric](../skills/pcb-red-team/references/visual-review.md), record the review as
`kicad.visual_review.VisualReview` ([evaluation](research/visual-review.md)) and retain view/layer/
revision identity. Empty native fixtures qualify the tool path, not populated-board quality.

See the [verifier MCP API](pcb-verifier.md) for check schemas and the bounded CLI. The
[PDF ingestion](research/datasheet-ingestion.md), [return-path](research/return-paths.md)
and [critical-routing](research/critical-routing.md) research reports document observed
failure modes, source citations, practical approaches and remaining experiments.
