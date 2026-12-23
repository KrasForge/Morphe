# Evaluation of the visual review rubric

**Result:** On 14 synthetic boards the images showed 10 of 11 defects and gave no false alarm on 3
clean boards. The missed one, two exchanged nets, cannot be seen. This supports the rubric as a
second look next to DRC. It does not support a visual approval.

## Method

`research/visual_defects.py` makes variants of `examples/reference-node` with one known defect each,
renders them with KiCad 10.0.6 and runs KiCad's DRC. The cases are in random order and the key is a
separate file. One reviewer looked at the images, wrote down one finding per case, and then opened
the key. All findings are in [visual-review-evaluation.json](visual-review-evaluation.json).

To repeat it with another reviewer:

```console
python -m research.visual_defects /tmp/visual-cases
```

## Findings

| Category | Defect | Seen in the images | New DRC results |
|---|---|---|---|
| Connector direction | Body opens into the board | yes | Only `lib_footprint_mismatch`, a warning |
| Placement | Capacitor far from its part | yes | Unconnected items |
| Placement | Part turned by 33 degrees | yes | Clearance, courtyard overlap |
| Silkscreen | Label under a part | yes, as a missing label | **none** |
| Silkscreen | Mirrored label | yes | Mirrored text, a warning |
| Silkscreen | Text 0.3 mm high | yes | Text height, a warning |
| Overlap | Two parts in one place | yes | Courtyard overlap, short |
| Obstruction | Part over a mounting hole | yes | Hole clearance, courtyard overlap |
| Routing | Long detour of a data line | yes | Crossing tracks, clearance |
| Routing | Detour under a part | yes, by its visible ends | Short |
| Routing | Two nets exchanged at a part | **no** | Shorts |
| None | Three clean boards | nothing seen | none |

- Images and DRC miss different defects. DRC has no rule for a label under a part. It noticed the
  connector only because the test changed the footprint and not the library: with a library drawn
  the wrong way round, DRC would have nothing to report.
- A part hides what is under it. The detour under a part was found only because its ends stick out.
- The label U1 touches a capacitor on every board but one, which the reviewer noted. It is a flaw
  of the test boards, not a planned defect.

## Limits

- One reviewer, one pass, one small board with eight parts. The rates say little about real boards.
- The reviewer, a language model, wrote the generator and knew the list of possible defects. That
  makes the result better than it would be for an unprepared reviewer.
- The cases differ only in one place, so a comparison between them helps. A real review has no such
  reference.
- Several defects also break electrical rules, so DRC gets some of its hits from side effects.
- Only two layers, plain grey models and no manufacturer drawings. Defects on inner layers, wrong
  models and pin 1 markings were not tested.

## Consequence for the rubric

`kicad.visual_review.VisualReview` records a review. A fault seen in an image is WARN until a check
that does not use images confirms it; then it is FAIL. "Nothing seen" is SKIP unless another check
agrees and the images show the parts and layers in question.
