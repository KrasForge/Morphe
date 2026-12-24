# Research

Experiments, not part of the `morphe` package. The measurements are in `results/`, and these are the
conclusions. Every board and case here is synthetic unless it says otherwise.

## Reading limits from datasheets (#35)

**Go for proposals that a person checks against the page, from PDFs with text. No go without that review,
and no go for OCR as a source of limits.** Morphe still accepts only limits that somebody entered.

The corpus has 12 pages from seven manufacturers with 290 labelled rows (`datasheets/corpus.json`).

| Pages | Values right | Rows completely right | Wrong rows without a warning |
|---|---|---|---|
| Development, text | 319 of 319 | 202 of 202 | 0 |
| Development, worn image | 310 of 319 | 36 of 202 | 23 |
| **Held out, text** | 52 of 58 | **17 of 34** | 0 |
| **Held out, real scans** | 24 of 81 | **0 of 54** | 0 |

- **Kinds of errors:** a value under the wrong heading, an unknown layout, rows without a line between them,
  characters of symbol fonts, lost superscripts, and with OCR also units, part numbers and minus signs.
- **Not noticed:** missing rows (3 of 34 on held-out text pages, 34 of 54 on scans), footnotes, and general
  conditions above a table.
- **Revisions** can be compared only if both have text: all 17 differences were found, none invented. With
  one revision read from an image there were about 60 false ones.
- **Limits:** one page per document, and one reader wrote the labels, a language model that also wrote the
  extractor. Graphs, pin tables and absolute maximum ratings were not tested.

Repeat: `python -m research.datasheets.run PDFS CACHE`. Results: `results/datasheet-evaluation.json`.

## Return paths (#45)

**Feasible as a review aid. No go as a release gate, and never a PASS:** a clean result means only that the
measures found nothing. Morphe offers no such check.

`return_path_solver.py` calculates the return current from 1 kHz to 100 MHz for 12 synthetic cases and four
signals of the reference node. Four cases are problems, if 20 % more loop impedance from 1 MHz on counts as one:

| Rule | Problems found | Weakness |
|---|---|---|
| Ground near both ends | 0 of 4 | true in every case |
| Trace completely over copper | 3 of 4 | five false alarms |
| Way through the copper at least 1.27 times the shortest | 3 of 4 | two false alarms, blind to layer changes |
| Layer change without a via between the planes | 1 of 4 | finds just the case that the others miss |

- The answer depends on frequency: at 1 kHz the current spreads, from about 1 MHz on it follows the trace.
- **Limits:** quasi-static, one trace at a time, no radiation or resonance, nothing measured on hardware.
  Differences below about 0.15 mean nothing. The 1.27 was chosen after looking at these cases.

Repeat: `python -m research.return_path_solver`. Results: `results/return-path-solver.json`. An earlier probe
is `return_path_probe.py`.

## Routing critical nets (#46)

**Go for directed routes of named critical nets, locked, with a general router for the rest. No go for
unattended routing:** DRC cannot tell a good result from a bad one.

Four two-layer boards were routed by Freerouting alone, and with critical nets first set by a language model.
All eight results are complete and free of DRC violations.

| Net | Measure | General | Directed |
|---|---|---|---|
| Clock to three loads | difference in length | 15.4 mm | **0.01 mm** |
| Differential pair | length not side by side | 31.8 of 34.5 mm | **0 mm** |
| Analog input | crossings with PWM | **0** | 3 |
| Converter | resistance | higher | lower, but only from wider tracks |

- **Limits:** four small boards, one set of directed routes, written by the author of the boards and measures.
  The measures are geometric. KiCad's interactive router was not compared.

Repeat: `python -m research.routing.run WORK --freerouting JAR`. Results: `results/routing-comparison.json`.

## Finding defects in board images (#66)

**Useful as a second look next to DRC, not as an approval.** On 14 boards the images showed 10 of 11 defects,
with no false alarm on the three clean ones. Two exchanged nets cannot be seen.

- Images and DRC miss different things: DRC has no rule for a label under a part.
- This is why a fault seen in an image stays WARN until another check confirms it.
- **Limits:** one small board and one reviewer, a language model that also wrote the test boards and knew the
  list of possible defects. An unprepared reviewer would find less.

Repeat: `python -m research.visual_defects OUTPUT`. Results: `results/visual-review-evaluation.json`.
