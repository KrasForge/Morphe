"""Evaluates data sheet extraction on the annotated corpus.

    python -m research.datasheets.run PDFS CACHE [--output FILE] [--read DOCUMENT:PAGE:KIND ...]

PDFS holds the files named in corpus.json as NAME.pdf; a file with another hash is refused.
CACHE keeps the OCR results, which take most of the time. With --read only these pages go
through OCR (KIND is `scan`, `clean` or `worn`), so that several can run side by side.
Needs pymupdf, rapidocr-onnxruntime and opencv, which Morphe itself does not use.
"""

import argparse
import importlib.metadata
import json
from pathlib import Path

import pymupdf

from morphe.models.provenance import file_digest
from research.datasheets import evaluate, extract, scan

HERE = Path(__file__).parent
SUMS = (
    "rows", "values", "values_right", "parameter_right", "condition_right", "unit_right",
    "rows_right", "rows_flagged", "rows_wrong_without_flag",
)  # fmt: skip


def opened(folder: Path, name: str, documents: dict):
    path = folder / f"{name}.pdf"
    if file_digest(path) != documents[name]["sha256"]:
        raise ValueError(f"{path} is not the revision that was annotated")
    return pymupdf.open(path)


def seen(page, cache: Path, key: str, kind: str) -> tuple[list, list]:
    path = cache / f"{key}-{kind}.json"
    if not path.is_file():
        gray = scan.image(page)
        path.write_text(json.dumps(scan.read(scan.worn(gray) if kind == "worn" else gray)))
    return tuple(json.loads(path.read_text()))


def total(results: list[dict]) -> dict:
    found = {key: sum(r[key] for r in results) for key in SUMS}
    kinds: dict[str, int] = {}
    for r in results:
        for kind, count in r["errors"].items():
            kinds[kind] = kinds.get(kind, 0) + count
    return {**found, "errors": dict(sorted(kinds.items(), key=lambda item: -item[1]))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdfs", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--read", nargs="*")
    arguments = parser.parse_args()
    corpus = json.loads((HERE / "corpus.json").read_text())
    documents = corpus["documents"]
    arguments.cache.mkdir(exist_ok=True)
    if arguments.read:
        for item in arguments.read:
            name, number, kind = item.split(":")
            page = opened(arguments.pdfs, name, documents)[int(number) - 1]
            seen(page, arguments.cache, f"{name}-{number}", kind)
        return

    pages, groups, rows_of = [], {}, {}
    for entry in corpus["pages"]:
        name, number = entry["document"], entry["page"]
        page = opened(arguments.pdfs, name, documents)[number - 1]
        expected = [row for label in entry["labels"] for row in evaluate.labels(label)]
        found = {}
        if entry["scan"]:
            kinds = ("scan",)
        else:
            kinds = ("clean", "worn") if entry["set"] == "development" else ()
            found["text lines"] = extract.from_text(page)
            found["table finder"] = extract.from_table(page)
            found["geometry"] = extract.from_geometry(page)
        for kind in kinds:
            read = seen(page, arguments.cache, f"{name}-{number}", kind)
            found[f"geometry, {kind}"] = extract.from_geometry(None, *read)
        result = {"document": name, "page": number, "set": entry["set"]}
        for method, rows in found.items():
            result[method] = evaluate.score(rows, expected)
            groups.setdefault(f"{entry['set']}: {method}", []).append(result[method])
            rows_of[name, method] = rows
            if method.startswith("geometry") and not entry["scan"]:
                right, count = evaluate.cited(rows, page.get_text("words"))
                result[method]["citations_right"], result[method]["citations"] = right, count
        pages.append(result)

    true = evaluate.changes(evaluate.labels("opa1656-2019"), evaluate.labels("opa1656-c"))
    revisions = {"labelled": len(true)}
    for method in ("geometry", "geometry, clean", "geometry, worn"):
        got = evaluate.changes(rows_of["opa1656-2019", "geometry"], rows_of["opa1656", method])
        revisions[method] = {"found": len(got & true), "false": len(got - true)}
    report = {
        "versions": {
            p: importlib.metadata.version(p)
            for p in ("pymupdf", "rapidocr-onnxruntime", "opencv-python")
        },
        "extractor_sha256": file_digest(HERE / "extract.py"),
        "totals": {name: total(results) for name, results in groups.items()},
        "revision_changes": revisions,
        "pages": pages,
    }
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if arguments.output:
        arguments.output.write_text(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
