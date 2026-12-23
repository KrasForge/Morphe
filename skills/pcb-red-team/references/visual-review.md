# Visual PCB review rubric

Record the input snapshot/manifest hash and the exact top, bottom and isometric artifact
names. Establish whether the bottom image is mirrored, the viewing direction, units and
board origin. Identify pin 1 and connector mating direction from manufacturer drawings;
a pleasing render is not evidence of orientation or electrical correctness.

For each image, actively seek reversed connectors, ambiguous pin-1/polarity markings,
connector bodies facing into the board, overlaps, inaccessible fasteners/test points,
component heights conflicting with the enclosure, silkscreen hidden by assembly, and
labels readable from the intended service direction. Compare the 3D model origin and
orientation with native pads and manufacturer dimensions; models can be wrong or absent.

Inspect conspicuous routing anomalies and functional placement: distant local capacitors,
large switching/feedback loops, clocks near sensitive inputs, references routed through
noisy regions, plane splits under critical signals and connectors without a credible
protection path. These observations nominate checks; a visible ground pour does not prove
a return path, and an invisible internal plane cannot be assessed from a top render.

Inspect actual Gerber renders separately from native PCB images. Confirm expected copper,
mask, silk, board outline and drill outputs; compare polarity and orientation across views.
Do not infer plated status, hole tolerances or layer mapping from color alone. Parser
warnings or missing models/layers are limitations, not clean reviews.

Go through these six categories and record each one, also when nothing is seen. Read
`views.json` first: it names the parts and layers that the images do not show.

| Category | Look for | Check that does not use images |
|---|---|---|
| `connector-direction` | Body or opening facing into the board | Manufacturer drawing, enclosure and cable keepout |
| `placement` | Part far from what it serves, odd angle, lone part | Net and distance rules, DRC |
| `silkscreen` | Missing, hidden, mirrored or tiny label | Text position against bodies, DRC text rules |
| `overlap` | Two bodies in one place | Courtyard and STEP interference |
| `obstruction` | Part over a hole, fastener or test point | Hole clearance, mounting and tool space |
| `routing` | Detour, loop, open end, crossing | Netlist, DRC, route length |

Answer `fault`, `nothing` or `occluded` for each. Use `occluded` for everything under a part, on
an inner layer or behind a missing model, and say what hides it. An image only nominates a fault:
add the result of another check, or leave it unconfirmed. Exchanged nets look perfectly normal.
Record the review as `kicad.visual_review.VisualReview`. The
[evaluation](../../../research/results/visual-review-evaluation.json) shows what images found and missed.

Write structured blocker/major/minor/observation findings with evidence, affected objects,
explanation and remediation. State what could not be seen. Verify suspected faults in
native connectivity/geometry, ERC/DRC, electrical calculations, BOM and mechanical models.
Never approve release solely because images look plausible or all available views were generated.
