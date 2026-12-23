"""Compares extracted rows with labels that were written by looking at the page."""

import csv
import re
from pathlib import Path

from research.datasheets.extract import FIELDS, LIMITS, plain

LABELS = Path(__file__).parent / "labels"


def labels(name: str) -> list[dict]:
    with (LABELS / f"{name}.tsv").open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file, delimiter="\t", quoting=csv.QUOTE_NONE))


def bare(text: str) -> str:
    """Only spelling is ignored: spaces, case, separators between cells, the root sign's bar."""
    return re.sub(r"[\s,;^]|(?<=\d)\+-", "", plain(text)).lower()


def numbers(text: str) -> list[str]:
    """Numbers with sign and unit prefix: what makes one condition differ from another."""
    return re.findall(r"[±+\-≤≥]?\d+(?:\.\d+)?[a-zµ%°]?", bare(text))


def same(field: str, one: str, two: str) -> bool:
    return bare(one) == bare(two)


def _likeness(found: dict, label: dict) -> float:
    score = sum(3.0 for f in LIMITS if label[f] and same(f, found[f], label[f]))
    score += sum(1.0 for f in LIMITS if label[f] and bare(label[f]) in map(bare, _values(found)))
    score += 2.0 * same("parameter", found["parameter"], label["parameter"])
    score += 2.0 * same("condition", found["condition"], label["condition"])
    return score + 0.5 * same("unit", found["unit"], label["unit"])


def _values(found: dict) -> list[str]:
    return [part for f in LIMITS for part in found[f].split()] + [found[f] for f in LIMITS]


def align(rows: list[dict], expected: list[dict]) -> list[tuple[dict | None, dict | None]]:
    """Best pairing that keeps the order of both sides."""
    n, m = len(rows), len(expected)
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            like = _likeness(rows[i], expected[j])
            pair = like + best[i + 1][j + 1] if like >= 1 else -1
            best[i][j] = max(pair, best[i + 1][j], best[i][j + 1])
    pairs, i, j = [], 0, 0
    while i < n or j < m:
        like = _likeness(rows[i], expected[j]) if i < n and j < m else 0
        if like >= 1 and best[i][j] == like + best[i + 1][j + 1]:
            pairs.append((rows[i], expected[j]))
            i, j = i + 1, j + 1
        elif i < n and (j == m or best[i][j] == best[i + 1][j]):
            pairs.append((rows[i], None))
            i += 1
        else:
            pairs.append((None, expected[j]))
            j += 1
    return pairs


def errors(found: dict, label: dict) -> list[str]:
    """Kinds of errors in a row that has a label. Empty: the row can be used as it is."""
    kinds = []
    for field in LIMITS:
        if same(field, found[field], label[field]):
            continue
        there, wanted = bare(found[field]), bare(label[field])
        if there and any(there == bare(label[f]) for f in LIMITS if f != field):
            kinds.append("value under the wrong heading")
        elif wanted and wanted in map(bare, _values(found)):
            kinds.append("values joined")
        elif not there:
            kinds.append("value missing")
        elif not wanted:
            kinds.append("value invented")
        elif there.lstrip("+-±") == wanted.lstrip("+-±"):
            kinds.append("sign wrong")
        else:
            kinds.append("digits wrong")
    if not same("unit", found["unit"], label["unit"]):
        kinds.append("unit wrong" if found["unit"] else "unit missing")
    if not same("parameter", found["parameter"], label["parameter"]):
        kinds.append("parameter wrong")
    if numbers(found["condition"]) != numbers(label["condition"]):
        kinds.append("numbers in the condition wrong")
    elif not same("condition", found["condition"], label["condition"]):
        kinds.append("words in the condition wrong")
    return sorted(set(kinds))


def score(rows: list[dict], expected: list[dict]) -> dict:
    pairs = align(rows, expected)
    both = [(r, x) for r, x in pairs if r and x]
    taxonomy: dict[str, int] = {}
    clean = silent = 0
    for found, label in both:
        kinds = errors(found, label)
        clean += not kinds
        # Only wording is wrong: nobody will design with a wrong number because of it.
        grave = [k for k in kinds if k != "words in the condition wrong"]
        silent += bool(grave) and not found["problems"]
        for kind in kinds:
            taxonomy[kind] = taxonomy.get(kind, 0) + 1
    extra = [r for r, x in pairs if x is None]
    missing = sum(r is None for r, _ in pairs)
    if missing:
        taxonomy["row missing"] = missing
    if extra:
        taxonomy["row invented"] = len(extra)
    return {
        "rows": len(expected),
        "values": sum(bool(x[f]) for x in expected for f in LIMITS),
        "values_right": sum(bool(x[f]) and same(f, r[f], x[f]) for r, x in both for f in LIMITS),
        **{
            f"{field}_right": sum(same(field, r[field], x[field]) for r, x in both)
            for field in FIELDS
            if field not in LIMITS
        },
        "rows_right": clean,
        "rows_flagged": sum(bool(r["problems"]) for r, _ in both),
        "rows_wrong_without_flag": silent + sum(not r["problems"] for r in extra),
        "errors": dict(sorted(taxonomy.items(), key=lambda item: -item[1])),
    }


def changes(old: list[dict], new: list[dict]) -> set[tuple]:
    """What differs between two revisions: (kind, parameter, condition, field, old, new)."""

    def index(rows):
        found: dict[tuple, dict] = {}
        for r in rows:
            key = (bare(r["parameter"]), bare(r["condition"]), bare(r["unit"]))
            while key in found:
                key = (*key, "again")
            found[key] = r
        return found

    before, after, result = index(old), index(new), set()
    for key in before.keys() | after.keys():
        one, two = before.get(key), after.get(key)
        if one is None or two is None:
            result.add(("added" if one is None else "removed", *key))
            continue
        for f in LIMITS:
            if not same(f, one[f], two[f]):
                result.add(("changed", *key, f, bare(one[f]), bare(two[f])))
    return result


def cited(rows: list[dict], words: list) -> tuple[int, int]:
    """For how many values does the page itself hold the value at the place cited?

    `words` are those of the PDF, also for rows that were read from an image of the page.
    """
    right = total = 0
    for r in rows:
        for field, (x0, y0, x1, y1) in r["box"].items():
            total += 1
            there = [
                w
                for w in sorted(words, key=lambda w: w[0])
                if x0 - 2 <= (w[0] + w[2]) / 2 <= x1 + 2 and y0 - 2 <= (w[1] + w[3]) / 2 <= y1 + 2
            ]
            right += bare(r[field]) == bare(" ".join(w[4] for w in there))
    return right, total
