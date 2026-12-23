# Datasheet ingestion research (#35)

**Recommendation: go for proposals that a person checks against the page, from PDFs with text.
No go for reading limits without a review, and no go for OCR as a source of limits.** Nothing
of this is part of Morphe today; `morphe` still only accepts limits that somebody entered.

## Evaluation on an annotated corpus

The corpus is 12 pages from seven manufacturers with 290 rows and 458 values (`research/datasheets/`).
The labels were written by looking at the page images, not by correcting an extractor's output.
The PDFs are not in the repository; `corpus.json` has their addresses, revisions and SHA-256, and a
file with another hash is refused.

- **Development, 7 pages:** Texas Instruments (one part in two revisions), Diodes, Vishay. The
  extractor was adjusted until it read them. Each is also read as an image, once clean and once
  tilted, blurred, noisy and compressed.
- **Held out, 5 pages:** Microchip, STMicroelectronics, two real scans from 1985 and 1987, and a
  scan from 1966 without any table of limits. The extractor was committed before they were labelled.

Three ways to read a table: **text lines** (numbers at the end of a line), **table finder** (cells of
PyMuPDF as they come) and **geometry** (cells from the lines on the page, each number under the
nearest heading, and a list of reasons to distrust a row).

| Pages | Method | Values right | Units right | Rows completely right | Wrong rows without a warning |
|---|---|---|---|---|---|
| Development, text | Text lines | 224 of 319 | 93 of 202 | 0 of 202 | 221 |
| | Table finder | 48 of 319 | 146 of 202 | 11 of 202 | 175 |
| | Geometry | 319 of 319 | 202 of 202 | 202 of 202 | 0 |
| Development, clean image | Geometry | 314 of 319 | 87 of 202 | 46 of 202 | 8 |
| Development, worn image | Geometry | 310 of 319 | 139 of 202 | 36 of 202 | 23 |
| **Held out, text** | Geometry | 52 of 58 | 27 of 34 | **17 of 34** | **0** |
| **Held out, real scans** | Geometry | 24 of 81 | 18 of 54 | **0 of 54** | **0** |

A row is completely right if parameter, conditions, all values and the unit are right. All numbers
are in [datasheet-evaluation.json](datasheet-evaluation.json).

**The perfect result on the development pages is worth little.** On unknown layouts only one sheet
of four came out right (STMicroelectronics, 17 of 17 rows). What helps is that no wrong row of the
held-out pages came without a warning. But rows can be missing: 3 of 34 on text pages and 34 of 54
on the scans, and only a comparison with the page shows that.

### Kinds of errors

| Error | Example | Where |
|---|---|---|
| Value under the wrong heading | Typical 0.5 and maximum 4 both reported as minimum | Table finder, whenever no line separates the columns |
| Unknown layout | Conditions to the right of the unit; column called "Characteristic" | Microchip, 1987 scan |
| Rows without a line between them | Three currents joined to "±1.0 19 1100" | Microchip |
| Heading words in the text | "V_CC = MIN" taken for the heading of a column | 1985 scan, all 34 rows lost |
| Characters of a symbol font | Ω and Δ come out as private characters | Microchip |
| Lost superscript | 10¹³ Ω becomes 1013 | Microchip, reported as not a number |
| OCR: unit | Ω read as Q, √ lost in nV/√Hz, the heading "UNIT" read as "LINN" | All images |
| OCR: condition | "TLV1117I-15" read as "TLV11171-15", another part | Worn images, not always with a warning |
| OCR: sign | A minus lost | Worn images, 2 values |

### Citations

Each value carries its place on the page. For 374 of the 379 values read from text, the PDF has
exactly this value there. The others are values in two lines or with raised digits, where only the
order of the parts differs. A citation shows where to look. It does not show that the
heading, unit or condition is right.

### Changes between revisions

Between the first and the current revision of the OPA1656 sheet, 17 rows or values differ on this
page. Among them: the minimum open-loop gain rose from 120 to 134 dB and the channel separation went
from -140 to -135 dB. Compared as text, all 17 were found and none was invented. With the new
revision read from an image, 5 to 7 were found among about 60 false ones. So revisions can only be
compared if both have text.

### Supported inputs and behaviour in doubt

- **Works:** PDF with text, a table with ruled rows, headings Min, Typ, Max, a parameter column on
  the left and the conditions between it and the values.
- **Gives nothing:** pages without such a table. The 1966 page gave no rows. An image without OCR
  also gives nothing.
- **Gives a warning with the row:** no unit or an unknown one, a value that is not a plain number,
  minimum, typical and maximum out of order, a missing column, OCR less than 90 % sure.
- **Not noticed:** missing rows, footnotes (their marks are removed), the general conditions above
  the table, and OCR errors that look plausible.

### Limits of this evaluation

One page per document and four manufacturers with modern sheets are few. One reader wrote the
labels, a language model that also wrote the extractor and had seen the plain text of three
development pages before; nobody checked them a second time. The held-out pages were
chosen after a look at their images. One fix was made after the freeze: the extractor stopped with an
error on the page without a table. It changes no other result. The worn images are artificial.
Graphs, pin tables, package drawings and absolute maximum ratings were not tested, nor was reading
pages directly with a language model. PyMuPDF is licensed under the AGPL, so a product would need
another library or a commercial licence.

Before a product: a second person's labels, at least ten manufacturers, a count of the expected
rows, footnotes attached to their rows, and an interface that shows each value next to its place on
the page.

To repeat it (OCR takes about half a minute per page):

```console
python -m research.datasheets.run PDF_FOLDER CACHE_FOLDER --output datasheet-evaluation.json
```

## Earlier probe

Decision: use native PDF text plus coordinates and table candidates as the first pass;
retain the original document hash and require independent review before promoting a
candidate into a verified constraint. OCR is a fallback for image-only pages and must
never be the sole authority for a numeric electrical limit.

The reproducible probe in `research/datasheet_probe.py` used PyMuPDF 1.28.2 against TI's
[OPA1655/OPA1656 datasheet](https://www.ti.com/lit/ds/symlink/opa1656.pdf), revision SBOS901C
(September 2022). The PDF stays outside the repository; `datasheet-probe.json` records
its SHA-256 and structural measurements. No datasheet body or vendor model is redistributed.
Run the script with a local PDF and `--output` to repeat against that exact document hash.

The probe found a 47×8 table on page 6 and a 9×7 table on page 7. Page 6 has 228 empty
extracted cells; these include intentionally blank/merged cells and **are not an error
rate**. Visual inspection of page 6 confirmed grouped parameters, conditional rows,
separate minimum/typical/maximum columns and units. Flattened reading order alone cannot
safely associate a number with its complete condition, limit type and footnotes. A table
of contents also matched the heading search, demonstrating that heading presence does
not identify a constraint table reliably.

[PyMuPDF text extraction](https://pymupdf.readthedocs.io/en/latest/recipes-text.html)
provides positioned text/words, while its [table API](https://pymupdf.readthedocs.io/en/latest/page.html)
can propose cell structures. These are extraction aids, not proof of transcription or
applicability. Keep text spans, page/crop coordinates, table headers, row context, units,
conditions, footnotes and document revision together in any candidate record.

Promotion boundary: unreviewed candidate → cited, condition-specific constraint →
independently accepted rule data. Store the acceptance outside the Designer's mutation
surface. `datasheets.Registry` and `SourcedLimit` already preserve file identity and
numeric units, but they do not implement candidate extraction, OCR, authenticity checking
or automatic acceptance.
