"""The card that asks for the approval of a fabrication release in Modulo's Reviewer Inbox.

It is a Praxis effect proposal (`praxis.effect-proposal` v1, `artifact_publish`): Praxis binds the
digest of the page, Modulo shows the summary, and only a signed decision releases it.
"""

import json
import re
import shutil
from html import escape
from pathlib import Path
from xml.etree import ElementTree

from morphe.bom.rollup import Bom
from morphe.models.provenance import file_digest
from morphe.receipt import check_files, verify

TARGET = "modulo:reviewer-inbox"
KEY = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
SVG = "{http://www.w3.org/2000/svg}"
STYLE = """
body{font:15px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#222}
table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:.2rem .6rem;text-align:left}
code{overflow-wrap:anywhere}svg{max-width:100%;height:auto;border:1px solid #ccc}
path{fill:none;stroke-width:.2}.same{stroke:#999}
.new{stroke:#087a3f;stroke-width:.4}.old{stroke:#c4161c;stroke-width:.4;stroke-dasharray:1 .6}
""".strip()


def lines_of(svg: str) -> tuple[list[float], dict[str, set[str]]]:
    """View box and the lines of each body of a drawing."""
    root = ElementTree.fromstring(svg)
    bodies: dict[str, set[str]] = {}
    for path in root.iter(f"{SVG}path"):
        name = f"{path.findtext(f'{SVG}title')} ({path.get('class')})"
        found = bodies.setdefault(name, set())
        found |= {f"M{part}" for part in path.get("d", "").split("M") if part}
    return [float(v) for v in root.get("viewBox", "").split()], bodies


def compare(old: str | None, new: str | None) -> tuple[str, int, int]:
    """One drawing with the lines of both, and how many are new and how many are gone."""
    empty: tuple[list[float], dict] = ([], {})
    (old_box, before), (box, after) = (lines_of(s) if s else empty for s in (old, new))
    boxes = [b for b in (old_box, box) if b]
    low = [min(b[i] for b in boxes) for i in (0, 1)]
    high = [max(b[i] + b[i + 2] for b in boxes) for i in (0, 1)]
    layers, added, gone = [], 0, 0
    for name in sorted(before.keys() | after.keys()):
        one, two = before.get(name, set()), after.get(name, set())
        added, gone = added + len(two - one), gone + len(one - two)
        for css, paths in (("same", one & two), ("old", one - two), ("new", two - one)):
            if paths:
                data = "".join(sorted(paths))
                layers.append(
                    f'<path class="{css}" d="{escape(data)}"><title>{escape(name)}</title></path>'
                )
    size = f"{low[0]:g} {low[1]:g} {high[0] - low[0]:g} {high[1] - low[1]:g}"
    width = f"{4 * (high[0] - low[0]):g}"
    return f'<svg viewBox="{size}" width="{width}">{"".join(layers)}</svg>', added, gone


def entries(bom: Bom) -> dict[str, str]:
    found = {}
    for line in bom.lines:
        facts = (line.name, line.manufacturer, line.mpn, line.footprint, line.process)
        text = ", ".join(f for f in (*facts, line.material) if f)
        found |= {f"{line.kind} {reference}": text for reference in line.references}
    return found


def bom_changes(old: Path | None, new: Path) -> list[tuple[str, str, str]]:
    """(reference, before, after) of everything that is not the same."""
    after = entries(Bom.model_validate_json((new / "fab/bom.json").read_text()))
    before = entries(Bom.model_validate_json((old / "fab/bom.json").read_text())) if old else {}
    names = sorted(before.keys() | after.keys())
    return [
        (n, before.get(n, "none"), after.get(n, "none"))
        for n in names
        if before.get(n) != after.get(n)
    ]


def make_card(
    output: Path,
    workspace: Path,
    key: str,
    *,
    previous: Path | None = None,
    public_key: Path | None = None,
) -> Path:
    """Writes the page and the proposal into a Praxis workspace, returns the proposal."""
    if not KEY.fullmatch(key):
        raise ValueError("A key has up to 63 small letters, digits, dots, dashes and underscores")
    receipt = verify(output, public_key) if public_key else check_files(output)
    old = check_files(previous) if previous else None
    if old and old.project != receipt.project:
        raise ValueError(f"The previous release is one of {old.project}")
    if public_key:
        signed = f"signed with the key {receipt.signature.key_id[:16]}, checked"
    else:
        signed = "signed, but not checked here" if receipt.signature else "not signed"
    changes = bom_changes(previous, output)
    views, summary = [], {}
    folders = [d / "fab/drawings" for d in (previous, output) if d]
    for name in sorted({p.name for folder in folders for p in folder.glob("*.svg")}):
        sheets = [f / name for f in folders]
        texts = [p.read_text() if p.is_file() else None for p in sheets]
        picture, added, gone = compare(texts[0] if previous else texts[-1], texts[-1])
        summary[name] = f"{added} new and {gone} removed lines" if added or gone else "the same"
        if added or gone or not previous:
            views.append(f"<h3>{escape(name)}: {summary[name]}</h3>\n{picture}")
    title = f"{receipt.project}, revision {receipt.revision}"
    since = f"Compared with revision {old.revision}" if old else "First release, nothing to compare"
    rows = "".join(f"<tr><td>{escape(c.name)}</td><td>{c.status}</td></tr>" for c in receipt.checks)
    table = "".join(
        f"<tr>{''.join(f'<td>{escape(v)}</td>' for v in change)}</tr>" for change in changes
    )
    same = [n for n, text in summary.items() if text == "the same"] if previous else []
    page = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><title>{escape(title)}</title><style>{STYLE}</style>
<h1>Fabrication release: {escape(title)}</h1>
<p>{escape(since)}. {escape(receipt.notice)}</p>
<h2>Receipt</h2>
<p>Sources <code>{receipt.input_digest}</code><br>Files <code>{receipt.manifest_sha256}</code><br>
Receipt {escape(signed)}.</p>
<table><tr><th>Check</th><th>Result</th></tr>{rows}</table>
<h2>Bill of materials</h2>
{f"<table><tr><th>Item</th><th>Before</th><th>Now</th></tr>{table}</table>" if changes else ""}
<p>{len(changes) or "No"} changes.</p>
<h2>Drawings</h2>
<p>Green lines are new, red dashed lines are gone.</p>
{chr(10).join(views)}
<p>{escape(f"No change: {', '.join(same)}") if same else ""}</p>
</html>
"""
    folder = f"release/{receipt.project}-{receipt.input_digest[:12]}"
    target = workspace / folder
    proposal = workspace / ".praxis/effects" / f"{key}.json"
    if proposal.exists():
        raise ValueError(f"There already is a proposal {key}")
    target.mkdir(parents=True)
    (target / "card.html").write_text(page)
    shutil.copyfile(output / "receipt.json", target / "receipt.json")
    metadata = {
        "summary": f"Release {title} for fabrication",
        "since": since,
        "gates": f"{sum(c.status == 'PASS' for c in receipt.checks)} passed",
        "skipped": list(receipt.skipped),
        "bom_changes": [f"{n}: {a} -> {b}"[:300] for n, a, b in changes[:20]],
        "bom_changes_total": len(changes),
        "drawings": summary,
        "receipt": f"{folder}/receipt.json",
        "receipt_sha256": file_digest(target / "receipt.json"),
        "receipt_signature": signed,
        "input_digest": receipt.input_digest,
        "fab_manifest_sha256": receipt.manifest_sha256,
    }
    data = {
        "schema": "praxis.effect-proposal",
        "schema_version": 1,
        "kind": "artifact_publish",
        "target": TARGET,
        "payload": {
            "artifact_path": f"{folder}/card.html",
            "media_type": "text/html",
            "metadata": metadata,
        },
    }
    proposal.parent.mkdir(parents=True, exist_ok=True)
    proposal.write_text(json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2) + "\n")
    return proposal
