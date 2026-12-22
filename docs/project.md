# The project manifest

`morphe.toml` in the root of a project names what to check (`morphe.project-v1`,
[schema](../schemas/morphe.project-v1.json)). Unknown keys are errors. `morphe verify PROJECT`
runs every gate and writes `verification.json` and the results into `build/verify`, or into
`--output`. The directory has to be new, and the report is bound to the digest of every file of
the project outside of `build/`.

```toml
schema = "morphe.project-v1"
name = "my-node"
revision = "A"

[board]                                 # optional
pcb = "node.kicad_pcb"                  # next to its schematic
schematic = "node.kicad_sch"

[[part]]
name = "lid"
entrypoint = "cad/enclosure.py:lid"     # a function that returns one build123d shape, in mm
parameters = { width = 60.0 }           # its keyword arguments
process = { kind = "FDM", min_wall_mm = 1.2 }
solids = 1                              # default
envelope_mm = [70, 50, 20]              # optional largest size
```

`kind` is `FDM`, `SLA`, `CNC` or `sheet_metal`. The wall limit depends on the shop and the
material, so Morphe has no default for it.

## Export

`morphe export-fab PROJECT` runs every gate again and writes the fabrication files into
`build/export/fab` only if all of them passed: Gerbers, drill files, positions, BOM and STEP of
the board, STEP of the parts, and `manifest.json` with the digest of each file. It takes no
earlier report and has no option to leave a gate out. The files are not approved for
manufacturing; the signed release in [manufacturing-release.md](manufacturing-release.md) is.

## Board gates

KiCad's ERC on the schematic, and its DRC on the board including the comparison with the
schematic. Every violation blocks, also warnings and exclusions, and so does a missing KiCad.

## Reference node

`examples/reference-node` is a small board with an FPGA, a sensor and a two-part enclosure. All
its parts are made up, so it cannot be built. `tests/sabotage/mutations.py` lists the ways to
break it, and each one has to block the export and be noticed by the check that is meant for it.
`tools/make_board.py` and `tools/make_models.py` in the example draw its files.

## Geometry gate

Every part is built twice, each time in a new process with an empty environment and a time limit.
Both results have to be identical. Only a part without any finding is written, as a STEP file.

| Finding | Meaning |
|---|---|
| Invalid vertex, edge, face, shell or solid | OpenCASCADE's `BRepCheck_Analyzer` |
| Open edge, face outside of any solid | The surface does not close |
| Edge shared by more than two faces | The material has no thickness there |
| The surface cuts itself | For example a loft that folds back |
| Wrong number of solids, no positive volume | |
| Wall of x mm, knife edge | Thinner than `process.min_wall_mm` |
| Exceeds the envelope | |

Findings carry coordinates in `locations`, in the frame of the part.

**Walls.** A wall is material between two surfaces that face away from each other to within 45
degrees. Between faces that do not touch, the distance is exact. Where two faces meet, only the
angle in the middle of the edge counts. Curved faces are also probed at 81 points each, so a
thin place between two curved faces that touch can be missed.

**Trust.** CAD modules are programs and run with the rights of the caller. The separate process
makes builds repeatable; it does not contain hostile code. Run projects from others in a
container without network.
