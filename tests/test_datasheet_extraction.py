"""The table reader of the data sheet research, on tables made of plain words and lines."""

import csv
import json
import re
from pathlib import Path

import pytest

from research.datasheets.evaluate import align, changes, cited, errors, labels, score
from research.datasheets.extract import FIELDS, from_geometry, plain

ROOT = Path(__file__).parents[1]
CORPUS = json.loads((ROOT / "research/datasheets/corpus.json").read_text())
REPORT = json.loads((ROOT / "docs/research/datasheet-evaluation.json").read_text())

COLUMNS = (0, 100, 200, 240, 280, 320, 360)  # parameter, condition, min, typ, max, unit


def table(*rows, titles=("PARAMETER", "CONDITIONS", "MIN", "TYP", "MAX", "UNIT"), height=20):
    """Words and lines of a ruled table; a row is a list of cells."""
    words, lines = [], []
    for n, cells in enumerate((titles, *rows)):
        for x, text in zip(COLUMNS, cells, strict=False):
            for part in text.split():
                words.append(
                    (x + 5, n * height + 5, x + 5 + 4 * len(part), n * height + 13, part, 0)
                )
                x += 4 * len(part) + 2
    bottom = (len(rows) + 1) * height
    lines += [(0, y, COLUMNS[-1], y) for y in range(0, bottom + 1, height)]
    lines += [(x, 0, x, bottom) for x in COLUMNS]
    return words, lines


def read(*rows, **options):
    return from_geometry(None, *table(*rows, **options))


def test_values_go_under_their_headings():
    (found,) = read(["Offset", "TA = 25°C", "", "0.5", "4", "mV"])
    assert [found[f] for f in FIELDS] == ["Offset", "TA = 25°C", "", "0.5", "4", "mV"]
    assert found["problems"] == []
    assert found["box"]["typ"][0] == 245


def test_values_without_lines_between_them_stay_apart():
    words, lines = table(["Offset", "", "", "0.5", "4", "mV"])
    lines = [k for k in lines if not (k[0] == k[2] and k[0] in (240, 280))]
    (found,) = from_geometry(None, words, lines)
    assert (found["min"], found["typ"], found["max"]) == ("", "0.5", "4")


def test_a_cell_can_span_rows():
    words, lines = table(["Offset", "cold", "", "1", "2", "mV"], ["", "hot", "", "3", "4", "mV"])
    lines.remove((0, 40, COLUMNS[-1], 40))
    lines.append((100, 40, COLUMNS[-1], 40))
    assert [r["parameter"] for r in from_geometry(None, words, lines)] == ["Offset", "Offset"]


@pytest.mark.parametrize(
    ("cells", "problem"),
    [
        (["Offset", "", "", "1", "", ""], "no unit"),
        (["Offset", "", "", "1", "", "kQ"], "unknown unit: kQ"),
        (["Offset", "", "", "V+", "", "V"], "typ is not a plain number: V+"),
        (["Offset", "", "5", "1", "", "V"], "min, typ and max are out of order"),
        (["", "", "", "1", "", "V"], "no parameter"),
    ],
)
def test_a_doubtful_row_says_why(cells, problem):
    (found,) = read(cells)
    assert problem in found["problems"]


def test_an_unknown_column_is_reported_and_not_guessed():
    titles = ("Characteristic", "CONDITIONS", "MIN", "TYP", "MAX", "UNIT")
    (found,) = read(["Offset", "", "", "1", "", "V"], titles=titles)
    assert found["parameter"] == "" and "no column PARAM" in found["problems"]


def test_unsure_ocr_is_reported():
    words, lines = table(["Offset", "", "", "1", "", "V"])
    words = [(*w[:5], 0.6 if w[4] == "1" else 0.99) for w in words]
    assert from_geometry(None, words, lines)[0]["problems"] == ["unsure reading: 1"]


def test_a_page_without_a_table_gives_nothing():
    assert from_geometry(None, [(0, 0, 9, 9, "Applications", 0)], []) == []
    assert from_geometry(None, [], []) == []


def test_spelling_is_unified_but_meaning_is_kept():
    assert plain("−40℃  (2)") == "-40°C"
    assert plain("5 μA") == "5 µA"
    assert plain("(V+) – 2.25") == "(V+) - 2.25"


def label(**values):
    return {**dict.fromkeys(FIELDS, ""), "parameter": "Offset", "unit": "V", **values}


def test_errors_are_told_apart():
    right = label(condition="VS = 5 V", typ="-1", max="4")
    assert errors(right, right) == []
    assert errors({**right, "typ": "1"}, right) == ["sign wrong"]
    joined = errors({**right, "typ": "-1 4", "max": ""}, right)
    assert "values joined" in joined
    assert errors({**right, "condition": "VS = 6 V"}, right) == ["numbers in the condition wrong"]
    assert errors({**right, "condition": "Vs-5V"}, right) == ["numbers in the condition wrong"]
    assert errors({**right, "unit": "mV"}, right) == ["unit wrong"]


def test_missing_and_invented_rows_count():
    one, two = label(typ="1"), label(parameter="Drift", condition="hot", typ="2")
    found = [
        {**one, "problems": [], "box": {}},
        {**label(parameter="X", condition="cold", unit="A", typ="9"), "problems": []},
    ]
    result = score(found, [one, two])
    assert result["rows_right"] == 1 and result["rows_wrong_without_flag"] == 1
    assert result["errors"] == {"row missing": 1, "row invented": 1}
    assert len(align(found, [one, two])) == 3


def test_changes_between_revisions():
    old = [label(min="120"), label(parameter="Old", typ="1")]
    new = [label(min="134"), label(parameter="New", typ="1")]
    assert {c[0] for c in changes(old, new)} == {"changed", "added", "removed"}
    assert ("changed", "offset", "", "v", "min", "120", "134") in changes(old, new)
    assert changes(old, old) == set()


def test_a_citation_needs_the_value_at_its_place():
    words, _ = table(["Offset", "", "", "1", "", "V"])
    (found,) = read(["Offset", "", "", "1", "", "V"])
    assert cited([found], words) == (1, 1)
    assert cited([{**found, "typ": "2"}], words) == (0, 1)


def test_labels_are_well_formed():
    for path in (ROOT / "research/datasheets/labels").glob("*.tsv"):
        with path.open(encoding="utf-8", newline="") as file:
            rows = list(csv.reader(file, delimiter="\t", quoting=csv.QUOTE_NONE))
        assert rows[0] == list(FIELDS)
        assert all(len(r) == 6 and r[0] and any(r[2:5]) for r in rows[1:]), path.name


def test_corpus_names_each_document_with_its_hash():
    used = {p["document"] for p in CORPUS["pages"]}
    assert used == set(CORPUS["documents"])
    for document in CORPUS["documents"].values():
        assert re.fullmatch(r"[0-9a-f]{64}", document["sha256"])
        assert document["revision"] and document["url"].startswith("https://")
    count = sum(len(labels(name)) for p in CORPUS["pages"] for name in p["labels"])
    assert count == 290


def test_the_report_says_what_was_measured():
    text = (ROOT / "docs/research/datasheet-ingestion.md").read_text()
    totals = REPORT["totals"]
    for name in ("development: geometry", "held-out: geometry", "held-out: geometry, scan"):
        t = totals[name]
        assert f"{t['values_right']} of {t['values']}" in text
        assert f"{t['rows_right']} of {t['rows']}" in text
    held = [totals[n] for n in totals if n.startswith("held-out: geometry")]
    assert all(t["rows_wrong_without_flag"] == 0 for t in held)
    pages = [p["geometry"] for p in REPORT["pages"] if "geometry" in p]
    right, count = (sum(p[k] for p in pages) for k in ("citations_right", "citations"))
    assert f"For {right} of the {count} values" in text
