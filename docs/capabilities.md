# Implementation status

| Capability | Present now | Not established |
|---|---|---|
| Verification | Versioned reports, content identity, exit codes, golden status tests | Trusted automated execution provenance across distributed agents |
| Parametric CAD | `morphe.toml`, build123d parts in separate processes, closed solids, self-intersection, walls, envelope, with coordinates | Overhangs, draft angles, tool access; containment of hostile CAD code |
| Board gates | ERC, DRC and parity with locations (x, y, layer, net); FPGA pins and bank voltages of `.xdc`, `.lpf` and `.pcf` against the netlist | Device files of real FPGA families; constraints that a Tcl program computes |
| Interference | Populated board, parts, hardware and cable keep-outs intersected in pairs, findings by refdes and volume | Tolerances and smallest distances; accuracy of the 3D models |
| Drawings | Deterministic SVG views and sections with hidden lines and collisions in red | Dimensions, tolerances and drawing standards |
| Stress | Linear static and thermal stress with Gmsh and CalculiX against a cited yield strength; checked against hand calculation of a beam | Contact, buckling, fatigue, creep, heat flow, anisotropic prints |
| Fabrication export | `export-fab` for KiCad board and CAD parts, blocked by any gate; reference node with sabotage suite | Approval for manufacturing, which stays with the signed release |
| Handoff | Colliders in metres with mounting anchors; Ed25519-signed receipt over sources, checks and files; release card as a Praxis proposal | Import into Chora, which does not exist yet; a card decided on in a running Modulo |
| Release gates | Mandatory YAML gates, signed independent approvals/human waivers | Deployment trust/key provisioning |
| Design inputs | Design schemas, semantic ranges/references/cycles, migration | Complete physical constraints and vendor device-family datasets |
| KiCad | Real ERC/DRC, export receipts, snapshots and mutation workflow; narrow external MCP SWIG qualification | Interactive IPC and live autonomous design qualification |
| Simulation | Real ngspice execution, log-error detection, declarative assertions, ideal power/audio examples | Vendor regulator stability, automatic vendor-model suitability, board-level analog validation |
| BOM | One BOM for components, hardware and made parts; pins against pads; voltage, power and temperature derating against cited ratings; JSON/CSV import, missing MPN/duplicate/conflict checks, credential-free JLCSearch/Adafruit lookup, sourcing risk | Account-gated official supplier API, qualification of real alternate parts |
| Evidence | Content-addressed document registry and cited numeric limits | PDF extraction, authenticity and automatic applicability verification |
| Electrical checks | Declared device-specific FPGA/boot/sequencing, clock, audio/noise/op-amp, current/thermal, decoupling, protection and test-point audits | Automatic native connectivity/geometry extraction for all audits |
| Agents/MCP | Lifecycle gates, typed roles, frozen review/remediation, critical-net coverage, quantified placement | Live model API transport; reviewer OS boundary is qualified for standard-library workers |
| Manufacturing | Profile/schema rules, native stackup/BOM parity, two-phase manifests, artifact approval, real optional STEP collision and Gerber/PCB rendering | Actual manufacturer capability qualification; FreeCAD MCP is qualified only for the pinned local subset |
| morphe-mcp | Six tools over HTTP with tokens or stdio; works on digest-named copies, answers within 2 KiB; a scripted client resolves a seeded collision in three turns from the answers alone | The same with a live model |
| OCI image | All tools and libraries, inputs pinned; exports and signs the reference node with `--network=none`; receipt check for Praxis | A run in a cluster; identical image digests of two builds |
| Verifier MCP | 17 bounded pure-data checks with no source-file or mutation API | Automatic native extraction for every proposed check |
| CI | Python 3.12/3.13 and Fedora real KiCad/ngspice/render/geometry jobs | Reproducible live supplier or GUI server in CI |

FreeCAD 1.1.3 GUI/console and STEP/native round trips are now locally qualified; a pinned subset of its MCP
profile is also locally qualified. See [FreeCAD setup](freecad.md) and the per-issue
[acceptance audit](issue-acceptance.md), which distinguishes merged code from complete issue scope.

Read [integration qualification](integrations.md) for the exact external tools tested.
Native fixtures include a populated project-owned passive coupon with real ERC/DRC/parity and two-phase release tests; synthetic BOM/profile/approvals are not fabrication authorization.
Electrical checks assess their declared inputs; independent review must reconcile those
inputs against native design state and manufacturer evidence. Unknown information and
skipped checks never become successful mandatory gates.
