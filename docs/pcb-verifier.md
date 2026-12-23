# Read-only PCB verifier MCP

Launch `uv run python -m morphe.verifier` from the repository after installation.
The stdio server implements MCP 2025-06-18 initialize, ping, tools/list and tools/call.
`tools/list` supplies the exact Pydantic input schemas. It advertises only implemented
checks; an unknown tool is an error. Tool results contain a typed VerificationReport in
both text and structuredContent. An ERROR sets isError; engineering FAIL remains a
successful tool invocation carrying a failed engineering result. Neither is approval.

The 19 tools are:

| Tool | Input and checked scope |
|---|---|
| check_power_tree | Declared PowerTree graph, sources, loads and current budgets |
| check_regulator | PowerTree and cited Regulator operating/thermal limits |
| check_bom | Canonical per-reference BOM items |
| check_native_bom | BOM items and native board text for reference/value/footprint parity |
| check_bom_sourcing | SourcingRecord and needed quantity; no live lookup |
| check_alternate | Evidence for eight compatibility criteria and timing against the design's budget; no substitution |
| check_fpga_banks | Pin plan and device/package-specific bank rules |
| check_fpga_pin_plan | Pin plan and DeviceRules for dedicated, clock, differential and VREF pins |
| check_fpga_boot | BootPlan and DeviceRules for flash/interface/straps/pulls/header |
| check_fpga_boot_wiring | Cited boot links, straps, pulls, supplies and header against the netlist and the pin plan |
| check_power_sequencing | Cited order, ramp, partial-power and discharge rules, their contradictions, and observed rails |
| check_decoupling | Rules, capacitors and known references |
| check_connector_protection | Interface protection rules, devices and known references |
| check_testpoint_coverage | Required signal/rail accessibility and declared test points |
| check_clock_topology | Cited ClockTree frequency, fanout, termination and domain expectations |
| check_audio_signal_chain | AudioChain loaded gain and its tolerance, full-scale limits, headroom, interfaces and input voltage range |
| check_audio_noise | NoiseBudget with explicit bandwidth and independent-source assumption |
| check_opamp | Cited OpAmpEnvelope operating ranges and known stability constraints |
| check_manufacturability | Profile, measured features, layer count and board thickness |

Run the same bounded checks from a file with
`morphe check check_bom examples/minimal-board/verifier-bom.json`.
This deliberately incomplete example fails for its missing MPN. CLI status is 0 for all
PASS, 2 for WARN/SKIP, and 1 for FAIL/ERROR. Empty reports are not successful.

## Capability boundary

Arguments are data, not file paths, executable names or code. Native board inspection
accepts text supplied by the trusted harness. There are no network, source-file write,
shell, upload, order or mutation operations. An input-schema citation may contain a URL
or path as evidence text; the verifier never opens it. Source content must be collected
and tied to an input digest by the trusted harness before a Reviewer receives it.
Reviewer live KiCad permissions remain empty; optional verifier results can be included
in its frozen review packet. This profile does not grant it the Designer transport.

Each call runs in a separate Python worker with a 15-second parent deadline, a 1 MiB
request limit and an 8 MiB accepted response limit. POSIX workers additionally have a
10-second CPU limit and 512 MiB address-space limit. Output is captured before its size
is checked, so the address-space limit also matters. Non-POSIX hosts need deployment
resource limits. This is a deliberately limited API, not an OS sandbox for arbitrary
agent code. A deployment should also use a read-only filesystem/container policy.

Rules operate on declared inputs. Missing evidence, unknown device rules and unmeasured
geometry do not become PASS. Electrical pin types, footprint-to-datasheet matching,
high-current paths and mounting clearance have only a contract, see below. Electromagnetic
return-path analysis has none. STEP solid collision checking
is a separate optional local Python API; it does not add filesystem access to this MCP.

## Planned checks

These four checks have a contract but no implementation. The server does not list them, and a call
is refused. The input models and rules are in `morphe.verifier.planned`, the JSON schemas in
`schemas/planned/`, an example of each input in `tests/fixtures/planned-checks.json`.

All of them follow the rules of the implemented checks: input is data that a trusted extractor read
from the design, tied to the file by its SHA-256. The verifier opens no file and changes nothing.
Input that breaks the schema is an error of the call. A missing value gives SKIP, never PASS.

### `check_pin_electrical_types`

Compare symbol pin types with the data sheet and find conflicting drivers.

- **Results:** `pins.type.REFERENCE.PIN`, `pins.net.NET`
- **FAIL:** Symbol type differs from the data sheet type; Two push-pull outputs, or two power
  outputs, on one net; An input or power input on a net without any driver; A no-connect pin that is
  connected
- **SKIP:** No data sheet type for a pin; A pin of type unspecified on the net; Only bidirectional,
  passive or tri-state pins could drive an input
- **Provenance:** Digest and extractor of the source file; Citation of each data sheet type
- **Not checked:** Voltage levels; Drive strength; Direction set by firmware
- **Needed to implement it:** Pin types from the KiCad netlist; netlist.parse reads only number and
  net; Data sheet pin tables, see research on data sheet ingestion (#35)

### `check_footprint_datasheet_match`

Compare the pads of a footprint with the cited land pattern.

- **Results:** `footprint.pads.REFERENCE`, `footprint.pad.REFERENCE.NUMBER`
- **FAIL:** Pad numbers that are missing or additional; Position, size or drill outside of the cited
  tolerance; A pattern that fits only mirrored or with other pad numbers
- **SKIP:** No land pattern in the data sheet; A pad of shape custom or trapezoid: its size does not
  describe it
- **Provenance:** Digest and extractor of the source file; Citation of the land pattern with package
  and view
- **Not checked:** Solder mask and paste; Courtyard and height; Whether the symbol numbers match the
  pads
- **Needed to implement it:** Pad geometry with rotation from the footprint; Reviewed land patterns;
  reading drawings from a PDF is not reliable (#35)

### `check_mounting_clearance`

Keep copper, parts and the board edge away from fasteners and tools.

- **Results:** `mounting.POINT.top`, `mounting.POINT.bottom`
- **FAIL:** An obstacle closer to the keepout than clearance_mm on that side; Copper of another net
  inside the keepout, also under solder mask
- **SKIP:** A kind of obstacle that was not extracted
- **Provenance:** Digest and extractor of the source file; Citation of the fastener dimensions
- **Not checked:** Height: the keepout is a cylinder without end; Enclosure and standoffs, see
  mechanical.interference; Tilt and tolerance beyond clearance_mm
- **Needed to implement it:** Outlines of filled zones, rotated pads and bodies from the board

### `check_high_current_paths`

Compare the current of each conductor with a cited ampacity model.

- **Results:** `current.path.PATH`, `current.conductor.PATH.CONDUCTOR`
- **FAIL:** Estimated temperature rise above maximum_rise_c; Estimated voltage drop above
  maximum_drop_v
- **SKIP:** Width, copper or current outside of the range of validity of the rule; Parallel
  conductors: their share of the current is not known without a solver
- **Provenance:** Digest and extractor of the source file; Citation of the ampacity model; Basis of
  each current
- **Not checked:** Heat from neighbours; Short pulses and fuses; Connectors, solder joints and
  thermal reliefs
- **Needed to implement it:** Current paths from tracks, vias and zone necks of the board; A cited
  and validated ampacity model
