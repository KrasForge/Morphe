# Critical-net routing research (#46)

Decision: use agent decisions for constraints, floorplanning and routing order, and keep
native routing plus independent readback/DRC as the geometric execution boundary. The
comparison below supports this: a general router completes boards without DRC errors, but it
does not know what a net is for. Routing a few critical nets first fixes that, at a price
elsewhere. It does not show that an agent routes whole boards better.

## Comparison on four boards

`research/routing/` builds four small two-layer boards with synthetic parts, a ground plane on
the back and one obstacle each, except for the converter. Placement, rules and router are the same
for both ways:

- **General:** [Freerouting](https://github.com/freerouting/freerouting) 2.6.0 routes everything.
- **Directed:** a language model wrote coordinates for the critical nets
  (`research/routing/directed/`). They are locked, and Freerouting routes the rest.

All eight results are complete and have no DRC violation. All measures are in
[routing-comparison.json](routing-comparison.json).

| Net | Measure | General | Directed |
|---|---|---|---|
| Clock to three loads | Difference in length | 15.4 mm | **0.01 mm** |
| | Vias in the clock | 2 | **0** |
| Analog input past three PWM lines | Length beside PWM | 0.3 mm | **0 mm** |
| | Crossings with PWM | **0** | 3 |
| | Signals cut into the ground plane | **0 mm** | 16.5 mm |
| Converter, input capacitor to pin | Resistance | 3.5 mΩ | 2.3 mΩ (wider track) |
| Converter, inductor to output | Resistance | 9.5 mΩ | 4.8 mΩ (wider track) |
| Switch node | Length | 4.7 mm | 4.7 mm |
| Feedback | Length, distance to switch node | 8.5 mm, clear | 8.5 mm, clear |
| Differential pair | Length not side by side | 31.8 of 34.5 mm | **0 mm** |
| | Difference in length | **0.03 mm** | 0.21 mm |
| | Signals cut into the ground plane | 43.9 mm | **12.3 mm** |

What follows from it:

- **Clean DRC says nothing about critical nets.** The general router split the pair around the hole
  and gave the clock branches lengths that differ by 15 mm, without a violation.
- **Directed routing helps where the purpose is not in the rules:** equal branches, coupled pairs.
- **It is not better everywhere.** On the analog board the general router found a way without a
  single crossing. The directed one crosses under the input and cuts the ground plane three times.
- **The converter shows no gain from routing.** The lower resistance comes only from wider tracks,
  which a net class would give the general router as well.

Limits: four boards of 32 to 42 mm with up to eight parts, one set of directed routes, no second
model or person. The author of the directed routes also wrote the boards and the measures. The
general router got net classes, but the export from KiCad carries no rule for pairs or equal
lengths, and KiCad's own interactive router was not compared. Freerouting does not give exactly
the same tracks each time; the converter varied between two runs. The measures are geometric:
no impedance, crosstalk or emission was simulated or measured.

To repeat it (about one minute, needs KiCad 10, Java and bubblewrap):

```console
python -m research.routing.run /tmp/routing --freerouting freerouting-2.6.0.jar
```

**Recommendation:** go for directed routes of named critical nets, locked, with a general router
for the rest, and compare both results with measures per net class. No go for unattended routing:
DRC cannot tell a good result from a bad one, and the measures here cover only these cases.

## Background

The [KiCad 10 PCB editor documentation](https://docs.kicad.org/10.0/en/pcbnew/pcbnew.html)
describes interactive shove/walk-around behavior, differential pairs and length tuning.
These operations address geometry that a simple coordinate trace-insertion tool does
not. Qualifying the external MCP's `route_trace` showed persistence of a requested segment;
independent DRC then reported its intentionally dangling end. This is evidence for a
write/readback/check contract, not automatic route completion or constraint satisfaction.

Prioritize short sensitive feedback/switching loops, reference distribution, analog
inputs, clocks, differential pairs and power routes before ordinary control wiring.
The objective differs by net class: matching length alone cannot establish controlled
impedance, return continuity, switching-loop inductance, thermal current capacity or
analog noise performance. Agent-generated ordering should be reviewed alongside placement
and stackup before mutations. Never change I/O voltages or stackup to make a route fit.

A larger benchmark should freeze board, component positions, rules, stackup, tool
versions and time budget; compare native interactive routing, general autorouting and
agent-directed native operations. Record completion, DRC, critical-net review findings,
via/layer changes, skew, reroute churn, changes to previously approved nets and runtime.
Use held-out designs with obstacles and return-plane discontinuities. Keep failed runs.
A higher completion fraction or lower trace length alone is not an engineering win.

Next qualification targets are pad-to-pad routing, via transitions, differential-pair
routing and undo/readback semantics on populated boards. Server-advertised capability
counts are not evidence. This research establishes the evaluation and execution boundary;
it deliberately does not ship an unqualified autonomous critical-net routing algorithm.
