---
type: domain
title: Electrical checks and simulation
description: Checks of power, sequencing, FPGA pins, boot wiring, clocks, audio, decoupling and test points on declared data, and ngspice runs with audited models.
tags: [electrical, fpga, power, simulation]
verified:
  - by: openwiki/0.11.0
    at: 2026-12-24T01:45:53.752Z
sources:
  - id: openwiki-source-34966f9d17f77010c1307111
    resource: repo://src/morphe/engineering/boot.py
  - id: openwiki-source-99c784594b607f0421a57744
    resource: repo://src/morphe/engineering/constraints.py
  - id: openwiki-source-aff840973b28b3bad19543a9
    resource: repo://src/morphe/engineering/power.py
  - id: openwiki-source-5b738d1607ccbb97fbab62da
    resource: repo://src/morphe/simulation/__init__.py
  - id: openwiki-source-1b478986e728860d8e4bd41f
    resource: repo://src/morphe/simulation/models.py
  - id: openwiki-source-3dca18851ae5c7ae28efc3f3
    resource: repo://src/morphe/verifier/planned.py
generated: { by: "claude-code", at: "2026-12-24T01:45:53.752Z" }
---

# Electrical checks and simulation

Most checks in `src/morphe/engineering/` work on data that somebody declared, with citations. They calculate and compare; they do not read a board, and they cannot know whether the declaration matches the hardware. Only the FPGA pin check takes its data from the project files and runs with the [project gates](../workflows/project-verification.md). The others run through `morphe check` or the [pcb-verifier](../integrations/mcp-servers.md).

## FPGA pins

`compare_pins` compares a constraint file (`.xdc`, `.lpf` or `.pcf`) with the netlist from KiCad. It fails if

- a port sits on a pin that is open, no I/O pin, already used, or connected to another net,
- the I/O standard is unknown or does not suit the supply of its bank,
- a bank has no single known supply voltage, or
- a connected I/O pin is not used by any constraint and not listed as `unused`.

`led[3]`, `LED_3` and `/io/LED3` count as one name. Other names are mapped with `nets` in the manifest. A constraint command that the reader does not know is an error, because it could move a pin.

Device facts come from a JSON file in the project, with cited documents. Morphe has no built-in voltages of any manufacturer.

`check_fpga_banks`, `check_fpga_pin_plan`, `check_fpga_boot` and `check_fpga_boot_wiring` work on a declared plan. The boot check follows links, straps, pulls and supplies through the netlist. For a pull it calculates the total of parallel resistors. Several parallel resistors in a link are reported as unknown.

## Power

- `PowerTree` adds up peak currents through the tree. Switching converters use the highest output voltage, lowest input voltage and lowest efficiency.
- `check_regulator` checks input range and dropout and estimates the junction temperature. Without a cited thermal resistance and its conditions the thermal part is SKIP.
- `SequencingInput` first checks whether the rules contradict each other, then compares order, ramps, partial power and discharge with observed times. What was not observed is SKIP.

## Signals

- `ClockTree`: frequency ratios, fanout, domains, termination and jitter.
- `AudioChain`: headroom, interface and common mode through nominal, lowest and highest gain.
- `NoiseBudget`: root sum of squares of independent white noise. Sources that nobody declared are not in it.
- `OpAmpEnvelope`: supply, common mode, swing, bandwidth, stable gain and capacitive load. It is no phase margin analysis.

## Board rules

`audits.py` checks decoupling (count, effective capacitance, distance), protection of connectors, and test points. An unknown distance or clearance that matters gives SKIP.

## Simulation with ngspice

`morphe simulate` runs a job that names a netlist, assumptions and limits with units. ngspice 42 or newer is required. If the run fails, its measurements are SKIP.

SPICE control blocks can start programs, so `simulate` accepts only a short list of analysis commands. Included models must be declared with digest, licence, approver and evidence. They are copied into one file before the run, and nothing is loaded from a network.

`morphe simulate-corners` builds the circuit itself: `audio-filter` for a loaded RC filter, `power-source` for the start and load step of a source with resistance. Each value list has at most three entries. Both are ideal models and say nothing about a real regulator or amplifier.

## Not implemented

`verifier/planned.py` describes four checks that do not exist yet: electrical pin types, footprint against datasheet, clearance around mounting holes, and high-current paths. Calling one is an error. The return path of a signal is a review topic for [critical nets](../agents/roles-and-review.md), and only a research solver looks at it.

Placement measures are under [KiCad](kicad.md).
