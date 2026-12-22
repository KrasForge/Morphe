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
ratings = "engineering/ratings.toml"    # cited limits, required for a board

[board]                                 # optional
pcb = "node.kicad_pcb"                  # next to its schematic
schematic = "node.kicad_sch"
rails = { "+3V3" = 3.3, GND = 0 }       # voltage of the supply nets
flat = []                               # components that need no 3D model
extra_pads = { J1 = ["MP"] }            # pads that have no pin in the symbol

[[fpga]]                                # optional, one per device
refdes = "U1"
constraints = "fpga/node.lpf"           # .xdc, .lpf or .pcf
device = "fpga/device.json"             # banks, supply pins and I/O standards, with citations
nets = { uart_tx = "TX" }               # ports whose net has another name
unused = []                             # nets at I/O pins that the design leaves alone
io_standard = "LVCMOS33"                # only for ports whose constraints name none

[[part]]
name = "lid"
entrypoint = "cad/enclosure.py:lid"     # a function that returns one build123d shape, in mm
parameters = { width = 60.0 }           # its keyword arguments
process = { kind = "FDM", min_wall_mm = 1.2 }
material = "PLA-X"                      # optional, a material of the ratings file
solids = 1                              # default
envelope_mm = [70, 50, 20]              # optional largest size
at = [0, 0, 0]                          # place in the frame of the board, default
rotate = [0, 0, 0]                      # degrees about x, y and z, default

[[hardware]]                            # bought parts, one for each place in `at`
name = "screw"
manufacturer = "..."
mpn = "..."
entrypoint = "cad/fasteners.py:screw"
at = [[3.5, -3.5, 11.9], [46.5, -3.5, 11.9]]
cuts_into = { base = 9.0 }              # mm3 that each thread may displace

[[keepout]]                             # room that has to stay free
name = "cable"
low_mm = [-20, -23.8, 1.6]
high_mm = [-2, -11.2, 8.6]
allows = ["J1"]                         # what may reach into it

[[section]]                             # further cut for the drawings
name = "screws"
axis = "y"                              # x, y or z
at = -3.5

[[fea]]                                 # stress of one part, in the frame of that part
name = "tip-load"
part = "arm"
required = true                         # default; false lets a missing solver pass as skipped
target_sf = 2.0                         # yield strength over highest von Mises stress
mesh_mm = 2.0
fixed = [[0, -5, -2.5], [0, 5, 2.5]]    # box around the faces that are held
load = [{ face = [[50, -5, -2.5], [50, 5, 2.5]], force_n = [0, 0, -27] }]
temperature_c = 60                      # optional, of the whole part
reference_c = 20                        # temperature without stress, default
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
Each object of a violation has a location: x and y in millimetres, layer, net and severity. A
violation of the schematic has no layer. KiCad 10.0.6 writes the positions of an ERC report 100
times too small and 10.0.9 writes them right; Morphe compares them with the drawing and corrects
them where needed.

**FPGA pins.** Every port in the constraint file has to be on an I/O pin of the device that the
schematic connects to the net of that name. `led[3]`, `LED_3` and `/io/LED3` count as the same
name; any other difference needs an entry in `nets`. The I/O standard of a port has to suit the
voltage that the schematic feeds its bank with, and a voltage for a bank in the constraint file
has to be the same. A connected I/O pin that no port uses blocks too, unless it is in `unused`.

The device file is the `FamilyRules` model in `src/morphe/engineering/fpga.py`. It cites the data
sheet, which has to lie in the project with the digest that the file names. The readers accept
plain assignments only: a loop or variable in an `.xdc`, or an unknown command, is an error.

## Interference gate

A board and its enclosure are never checked apart. As soon as a project has parts and anything
to put them together with, the populated board as KiCad exports it, the parts, every piece of
hardware and the keep-outs are intersected in pairs. A common volume above 0.0001 mm3 (rounding)
blocks, and the finding names both sides, for example `C14 and lid`, with the volume and its
place. Touching is allowed.

- **Frame.** That of KiCad's STEP export: X along the board, Y opposite to KiCad's, Z = 0 at the
  bottom of the board, in millimetres.
- **Not compared.** Components with the board they sit on, and keep-outs with each other.
- **Bodies.** A component without a 3D model blocks, because nothing can be said about it. List
  fiducials and the like in `board.flat`. Footprints that are only on the board, such as
  mounting holes, need none. The result is only as good as the models.
- **Threads.** The overlap of a thread with its hole has to be declared in `cuts_into`.

The gate finds overlap, not too little distance: it has no check for tolerances yet.

## Drawings

`drawings/` holds SVG line drawings of the assembly: `front`, `top`, `right` and `iso` with
hidden lines dashed, sections through the middle across x and y, those of `[[section]]`, and one
through each of the first five collisions. Overlaps that block are red. Each line belongs to a
body that its `<title>` names. The same project gives the same bytes. OpenCASCADE draws them, so
no display is needed.

## Colliders

`build/colliders.glb` holds the parts, the board and the hardware for a spatial twin, as glTF 2.0
in metres with Y up: the point (x, y, z) of the design becomes (x, z, -y) / 1000. The conversion
is in the vertices, no node has a scale or a rotation, so a reader has nothing to convert. Under
`extras` (`morphe.colliders-v1`) stands the exact size of each solid to compare with. The
triangles lie at most 0.05 mm from the surface.

`[[anchor]]` names a point where the assembly is mounted, in the frame of the board:

```toml
[[anchor]]
name = "foot-left"
part = "base"
at = [3.5, -17.5, -6.0]
normal = [0, 0, -1]
```

It has to lie on a flat face of that part that looks along `normal`, otherwise the check
`assembly.colliders` fails.

## Receipt and release card

`export-fab` also writes `build/export/receipt.json` (`morphe.receipt-v1`): the digest of the
sources, the result of each check, the versions of the tools and the digest of
`fab/manifest.json`, which in turn has that of every file. Without a signature it proves nothing
about who made it.

```sh
morphe sign-receipt build/export --key receipt.pem          # Ed25519, closed to others
morphe verify-receipt build/export --public-key receipt.pub # also compares every file
morphe release-card build/export --workspace WORKSPACE --key release-a \
  --previous OLD_EXPORT --public-key receipt.pub
```

Keep the key where no agent can reach it. `release-card` writes one HTML page (checks, drawings
with new lines green and removed ones red, changes of the BOM, the receipt) and a proposal for
Praxis into the workspace of a task. Praxis binds the digest of the page and Modulo's Reviewer
Inbox shows the proposal. The card asks for a decision and is none: the files are not approved
for manufacturing.

## Stress

`[[fea]]` asks for a linear static case: Gmsh makes the mesh, CalculiX solves it, and the yield
strength divided by the highest von Mises stress at any node has to reach `target_sf`. Yield
strength, stiffness and thermal expansion have to be cited in the ratings file. A force spreads
evenly over the faces inside its box; a held face cannot move at all. The gate compares the
reaction of the support with the applied force before it believes a result.

Without `gmsh` or `ccx` the result is `SKIPPED_MISSING_BINARY`. A required case then fails. With
`required = false` it is skipped: `verify` and `export-fab` end with exit code 2, the files are
written, and their `manifest.json` lists the case under `skipped`.

**Limits.** One material without preferred direction, although printed plastic has one. No
contact, buckling, fatigue, creep or heat flow; a temperature is the same everywhere. A sharp
inner corner gives a higher stress with every finer mesh, so model the fillet, and compare two
values of `mesh_mm` before you trust a result.

## Bill of materials and ratings

`bom.json` (`morphe.bom-v1`, [schema](../schemas/morphe.bom-v1.json)) lists the components of
the schematic, the hardware and the parts the project makes. The gates want a part number for
every component, the same components on board and schematic, and a pad for every pin and the
other way round. KiCad's "do not populate" and "exclude from BOM" are respected.

The ratings file holds what components and materials withstand. A bare number is refused:

```toml
[derating]                 # policy of the project
voltage = 0.8              # share of the rated voltage that may be used
power = 0.5
temperature_margin_c = 10
ambient_c = 40

[[document]]               # has to lie in the project with this digest
id = "cap"
title = "..."
components = ["..."]
manufacturer = "..."
revision = "..."
local_path = "datasheets/cap.pdf"
sha256 = "..."

[[component]]              # voltage_v and temperature_c; power_w and theta_ja_c_per_w optional
mpn = "..."
voltage_v = { value = 10, document = "cap", page = "2", quote = "Rated voltage 10 V" }
temperature_c = { value = 105, document = "cap", page = "2", quote = "-40 to 105 C" }

[[material]]               # yield_mpa; stiffness, Poisson's ratio, temperature_c optional
name = "PLA-X"
yield_mpa = { value = 40, document = "pla", page = "1", quote = "Yield strength 40 MPa" }

[use]                      # what the design asks of each component, and why
C14 = { power_w = 0, basis = "between supply and ground" }
R1 = { power_w = 0.0024, voltage_v = 3.3, basis = "line held low" }
```

The quote has to state the value. In text files (`.md`, `.txt`, `.csv`) it also has to occur
literally. **In a PDF it is not looked up**; there only the digest of the file is checked, so
compare the quote yourself. The voltage at a component follows from `board.rails`. If one of its
nets is not a rail, `use.voltage_v` has to say it, and it never counts for less than the rails
show. Temperature is `ambient_c` plus power times thermal resistance.

Noesis is not used here: its materials pack excludes design allowables on purpose and has no
yield strengths.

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
