# Return-path analysis research (#45)

Decision: treat geometric checks as counterexample detectors and evidence for review,
not a binary proof of electromagnetic correctness. A nearby GND object is insufficient.
A useful analysis needs the routed segment, the adjacent reference plane geometry,
voids/antipads, layer transitions, stitching paths, stackup and the relevant edge spectrum.

## Evaluation against a field model

`research/return_path_solver.py` calculates where the return current flows, from 1 kHz to 100 MHz,
and how much the impedance of the loop grows compared with the same trace over whole planes. It
covers 12 synthetic cases and four signals of `examples/reference-node` over the filled ground
plane saved in its board file, two of them also with the plane cut under the trace. All values are
in [return-path-solver.json](return-path-solver.json).

**The model:** partial inductances of square plane cells and of the trace, sheet resistance with
skin effect, vias, and the capacitance between planes. For a long trace over a whole plane it gives
0.762 nH/mm; the formula for a wire over a plane gives 0.770. The inductance from the voltage and
from the field energy agree to 15 digits.

| Case | Loop impedance, times reference: 1 kHz | 1 MHz and up | Trace over copper | Way through copper, times shortest |
|---|---|---|---|---|
| Row of antipads under the trace | 1.04 | 1.02 | 0.70 | 1.03 |
| Short slot across the trace | 1.03 | 1.02 | 0.97 | 1.08 |
| Slot along the trace, 2 mm beside it | 1.04 | 1.00 | 1.00 | 1.00 |
| Trace at the edge of the plane | 1.73 | 1.08 | 1.00 | 1.00 |
| Long slot across the trace | 1.29 | 1.09 | 0.97 | 1.25 |
| Plane joined only by a neck far away | 2.78 | **1.34** | 0.90 | 1.28 |
| Reference node, SDA and SCL | 1.01 | 1.00 | 1.00 | 1.00 |
| Reference node, TX and RX | 1.6 | 1.07 to 1.12 | 0.91 | 1.35 |
| Reference node, SDA, plane cut | 1.73 | **1.32** | 0.89 | 2.00 |
| Reference node, TX, plane cut | 2.38 | **1.39** | 0.83 | 2.15 |
| Layer change, via at 1, 5, 14 mm | 1.5 to 1.6 | 1.03, 1.08, 1.13 | 1.00 | 1.00 |
| Layer change without a via | no path | **10 at 100 MHz**, more below | 1.00 | 1.00 |

If a growth by 20 % at 1 MHz and above counts as a problem, four of these cases are problems (bold).
The simple rules do this with them:

| Rule | Problems found | What goes wrong |
|---|---|---|
| Ground near both ends | 0 of 4 | True in every case, so it says nothing |
| Trace completely over copper | 3 of 4 | Five false alarms. The lowest coverage, 0.70, is nearly harmless; 0.90 can be a problem |
| Way through the copper at least 1.27 times the shortest | 3 of 4 | Two false alarms (TX, RX). Blind to layer changes |
| Layer change without a via between the planes | 1 of 4 | Finds just the case that the others miss |

- **The length of the way through the copper is the best simple measure,** together with a rule for
  layer changes. How much copper lies under a trace is a bad one.
- **The answer depends on frequency.** At 1 kHz the current spreads and a neck or an edge matters
  much more. From about 1 MHz on, 82 % of it stays within three heights of the trace.
- **Between two planes without a via the current has to pass through their capacitance.** That is a
  gap at low frequency and still ten times the impedance at 100 MHz.

**Limits.** With cells of 1.25 instead of 1 mm the cut planes give 1.33 and 1.34, but TX without a
cut gives 1.01 instead of 1.12, because the row of connector holes falls differently on the cells.
Differences below about 0.15 therefore mean nothing. The threshold of 1.27 was chosen after looking
at these cases and has no independent test. The model is quasi-static: no resonance along the
board, no radiation, no dielectric loss, no return through cables or an enclosure, and one trace at
a time. Loop impedance is not a limit for emission or signal quality. Nothing was measured on
hardware or compared with a commercial field solver. The layer changes are synthetic, because the
reference node has only one plane.

**Recommendation:** feasible as a review aid. A future check can report a layer change without a
via, and a way through the copper that is clearly longer than needed, with the place on the board.
No go as a release gate, and no PASS: a clean result only means that these two measures found
nothing. No such check is offered today.

To repeat it (a few minutes, needs the extra `science`):

```console
OPENBLAS_NUM_THREADS=4 python -m research.return_path_solver --output return-path-solver.json
```

## Earlier probe and background

The reproducible `research/return_path_probe.py` compares three synthetic grid planes.
Both signal endpoints lie over copper in every case. The continuous plane has a
16-step path; a partial slot forces a 24-step detour; a full slot disconnects the two
regions. `return-path-probe.json` contains the measurements. This demonstrates a failure
of endpoint/nearby-ground heuristics. Grid path length is not current density, impedance,
loop inductance or radiation, and the chosen grid is not a production field solver.

TI's [high-speed interface guidance](https://www.ti.com/lit/an/spma056/spma056.pdf)
discusses avoiding reference-plane discontinuities beneath high-speed signals.
[High-speed layout guidance](https://www.ti.com/lit/an/scaa082a/scaa082a.pdf) also treats
return paths and functional placement. The implementation should preserve plane continuity
and reason about where currents close, without prescribing arbitrary analog/digital splits.

Candidate pipeline: read saved filled-zone polygons and layer adjacency; project each
critical route onto its actual reference plane; detect crossing of voids/disconnected
copper; inspect return-transfer structures at vias; report affected native UUIDs and a
geometric overlay. Respect fill freshness and net identity. A coarse corridor can nominate
regions for review but cannot certify an entire net, especially across power references,
frequency-dependent capacitive paths or connector/cable returns.

Evaluate against continuous-plane, slot, neck, isolated-pour, layer-change, stitching-via,
connector and mixed-signal cases at multiple resolutions. Compare nominated problems
with field-solver or measured reference cases before deriving quantitative thresholds.
No release-gate implementation is exposed for return paths yet: unresolved geometry,
frequency or reference selection must remain unknown. The current mandatory critical-net
review remains independent and evidence-backed.
