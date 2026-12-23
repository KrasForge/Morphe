"""Three ways to read a parameter table from a data sheet page.

Research code (#35). Nothing here accepts a limit: every row is a candidate for a review.
All functions take a PyMuPDF page and return rows as dicts with FIELDS, `problems` (reasons to
distrust the row) and, where known, `box` (the place on the page for each value).
"""

import math
import re

FIELDS = ("parameter", "condition", "min", "typ", "max", "unit")
LIMITS = ("min", "typ", "max")
HEADERS = {"MIN": "min", "TYP": "typ", "MAX": "max", "UNIT": "unit", "UNITS": "unit"}
NUMBER = r"[±+–−-]?\d+(?:\.\d+)?%?"
UNIT = re.compile(
    r"(?:[pnµmkKMG]?(?:V|A|Ω|W|Hz|s|F|H|J|C)|dB|°C|%|ppm|10\^?\d+Ω)(?:RMS|PP|VO)?"
    r"(?:\s?[/‖]\s?(?:√\s?|1k\s?)?(?:[pnµmkMG]?(?:V|A|W|Hz|s|F)|°C|hr))?"
)


def plain(text: str | None) -> str:
    """One spelling for the characters that data sheets write in several ways."""
    text = text or ""
    for old, new in (
        ("–", "-"), ("−", "-"), ("μ", "µ"), ("Ω", "Ω"), ("∆", "Δ"), ("℃", "°C"), ("||", "‖"),
    ):  # fmt: skip
        text = text.replace(old, new)
    text = re.sub(r"\s*\(\d{1,2}\)(?=\W|$)", "", text)  # a footnote mark is not a value
    text = re.sub(r"°+", "°", text)
    return " ".join(text.split())


def row(**values) -> dict:
    return {**dict.fromkeys(FIELDS, ""), "problems": [], "box": {}, **values}


def from_text(page) -> list[dict]:
    """Baseline 1: lines of text, numbers at the end of a line, no idea of columns."""
    lines: dict[int, list] = {}
    for x0, y0, _, y1, word, *_ in page.get_text("words"):
        lines.setdefault(round((y0 + y1) / 2 / 6), []).append((x0, word))
    rows, last = [], ""
    for _, words in sorted(lines.items()):
        text = plain(" ".join(word for _, word in sorted(words)))
        tokens = text.split()
        unit = tokens.pop() if tokens and UNIT.fullmatch(tokens[-1]) else ""
        numbers: list[str] = []
        while tokens and len(numbers) < 3 and re.fullmatch(NUMBER, tokens[-1]):
            numbers.insert(0, tokens.pop())
        if not numbers:
            continue
        # Without columns the order is all there is: one number is taken as typical.
        names = {1: ("typ",), 2: ("typ", "max"), 3: LIMITS}[len(numbers)]
        last = " ".join(tokens) or last
        rows.append(row(parameter=last, unit=unit, **dict(zip(names, numbers, strict=True))))
    return rows


def _header(cells: list[str]) -> bool:
    found = {re.sub(r"\W", "", c.split("\n")[0]).upper() for c in cells if c}
    return len(found & {"MIN", "TYP", "MAX"}) >= 2


def from_table(page) -> list[dict]:
    """Baseline 2: the cells of the table finder as they come, empty ones filled from above."""
    rows = []
    for table in page.find_tables().tables:
        columns: dict[int, str] = {}
        above: dict[int, str] = {}
        for cells in table.extract():
            cells = [c or "" for c in cells]
            if _header(cells):
                names = [re.sub(r"\W", "", c.split("\n")[0]).upper() for c in cells]
                columns = {i: HEADERS[n] for i, n in enumerate(names) if n in HEADERS}
                first = min(columns)
                continue
            if not columns:
                continue
            for i, cell in enumerate(cells):
                if cell or i not in above:
                    above[i] = cell if columns.get(i) not in LIMITS else ""
            result = row(
                parameter=plain(above.get(1) or above.get(0)),
                condition=plain(" ".join(above.get(i, "") for i in range(2, first))),
            )
            for i, name in columns.items():
                text = plain(above[i] if name == "unit" else cells[i])
                result[name] = "" if text in ("-", "—") else text
            if any(result[name] for name in LIMITS):
                rows.append(result)
    return rows


def _inside(word, box, margin=0.0) -> bool:
    x, y = (word[0] + word[2]) / 2, (word[1] + word[3]) / 2
    return box[0] - margin <= x <= box[2] + margin and box[1] - margin <= y <= box[3] + margin


def _read(words, box) -> str:
    """Text in a box, in reading order. Small raised or lowered text stays with its line."""
    chosen = [w for w in words if _inside(w, box)]
    if not chosen:
        return ""
    tall = max(w[3] - w[1] for w in chosen)
    lines: list[list] = []
    for w in sorted((w for w in chosen if w[3] - w[1] > 0.8 * tall), key=lambda w: w[1] + w[3]):
        if lines and abs((w[1] + w[3]) - (lines[-1][0][1] + lines[-1][0][3])) < tall:
            lines[-1].append(w)
        else:
            lines.append([w])
    for w in (w for w in chosen if w[3] - w[1] <= 0.8 * tall):
        middle = w[1] + w[3]
        near = min(lines, key=lambda line: abs(line[0][1] + line[0][3] - middle))
        near.append(w)
    parts = []
    for line in lines:
        line.sort(key=lambda w: w[0])
        text = line[0][4]
        for left, right in zip(line, line[1:], strict=False):
            text += (" " if right[0] - left[2] > 0.15 * tall else "") + right[4]
        parts.append(text)
    return " ".join(parts)


def ruled(page) -> list[tuple]:
    """Horizontal and vertical lines of a page as (x0, y0, x1, y1), thin boxes included."""
    lines = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                (xa, ya), (xb, yb) = item[1], item[2]
                box = (min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb))
                if box[2] - box[0] < 1 or box[3] - box[1] < 1:
                    lines.append(box)
            elif item[0] == "re":
                x0, y0, x1, y1 = item[1]
                if x1 - x0 < 2 or y1 - y0 < 2:
                    lines.append((x0, y0, x1, y1))
                else:
                    lines += [
                        (x0, y0, x1, y0),
                        (x0, y1, x1, y1),
                        (x0, y0, x0, y1),
                        (x1, y0, x1, y1),
                    ]
    return lines


class Grid:
    """Cells around a point, found by looking for the next line in each direction."""

    def __init__(self, lines, slack=2.0):
        self.flat = [k for k in lines if k[2] - k[0] >= k[3] - k[1] and k[2] - k[0] > 3]
        self.upright = [k for k in lines if k[3] - k[1] > k[2] - k[0] and k[3] - k[1] > 3]
        self.slack = slack

    def cell(self, x, y):
        s = self.slack
        flat = [(k[1] + k[3]) / 2 for k in self.flat if k[0] - s <= x <= k[2] + s]
        upright = [(k[0] + k[2]) / 2 for k in self.upright if k[1] - s <= y <= k[3] + s]
        return (
            max((v for v in upright if v < x), default=-math.inf),
            max((v for v in flat if v < y), default=-math.inf),
            min((v for v in upright if v > x), default=math.inf),
            min((v for v in flat if v > y), default=math.inf),
        )

    def levels(self, x0, x1, y0, y1):
        """Heights of the lines that cover most of x0 to x1, near ones taken together."""
        found: dict[float, float] = {}
        for k in sorted(self.flat, key=lambda k: k[1]):
            y, cover = (k[1] + k[3]) / 2, min(k[2], x1) - max(k[0], x0)
            if cover > 0 and y0 <= y <= y1:
                near = next((v for v in found if abs(v - y) < 3), y)
                found[near] = found.get(near, 0) + cover
        return sorted(y for y, cover in found.items() if cover >= 0.6 * (x1 - x0))


def from_geometry(page, words=None, lines=None) -> list[dict]:
    """Cells come from the lines on the page, every number goes under the nearest heading.

    A row is reported with its problems instead of being completed by a guess. A page without a
    ruled table gives no rows.
    """
    words = [tuple(w) for w in (words if words is not None else page.get_text("words"))]
    grid = Grid(lines if lines is not None else ruled(page))
    rows = []
    for groups, top, bottom, unit in _headings(words):
        rows += _rows(grid, words, groups, top, bottom, unit)
    return rows


def _headings(words):
    """Finds the lines with MIN, TYP and MAX. One line can hold them for several variants."""
    found = [
        (HEADERS[key], w) for w in words if (key := re.sub(r"\W", "", w[4]).upper()) in HEADERS
    ]
    lines: list[list] = []
    for name, w in sorted(found, key=lambda item: item[1][1]):
        if name in LIMITS:
            if lines and abs(lines[-1][0][1][1] - w[1]) < 4:
                lines[-1].append((name, w))
            else:
                lines.append([(name, w)])
    units = [w for name, w in found if name == "unit"]
    result = []
    for line in (line for line in lines if len({name for name, _ in line}) >= 2):
        line.sort(key=lambda item: item[1][0])
        right = [w for w in units if w[0] > line[-1][1][0] and abs(w[1] - line[0][1][1]) < 20]
        groups: list[dict] = []
        for name, w in line:
            if not groups or name in groups[-1]:
                groups.append({})
            groups[-1][name] = w
        result.append((groups, max(w[3] for _, w in line), min(right, default=None)))
    if not result:
        return []
    ends = [min(w[1] for g in groups for w in g.values()) for groups, _, _ in result[1:]]
    return [
        (groups, top, end, unit)
        for (groups, top, unit), end in zip(result, [*ends, math.inf], strict=True)
    ]


def _middle(w):
    return (w[0] + w[2]) / 2


def _rows(grid, words, groups, top, bottom, unit) -> list[dict]:
    heads = [w for g in groups for w in g.values()]
    first, last = min(w[0] for w in heads), max(w[2] for w in heads)
    # The titles of the columns say what the cells below them are.
    kinds = {}
    for word in ("PARAM", "CONDITION", "SYMBOL"):
        titles = [
            w for w in words if word in w[4].upper() and top - 30 < w[3] < top + 15 and w[2] < first
        ]
        if titles:
            x0, _, x1, _ = grid.cell(_middle(titles[0]), (titles[0][1] + titles[0][3]) / 2)
            kinds[word] = (x0, x1)
    levels = grid.levels(first, last, top - 3, bottom)
    rows = []
    for y0, y1 in zip(levels, levels[1:], strict=False):
        if y1 - y0 < 5:
            continue
        if y1 - y0 > 150:
            break  # the table has ended
        y = (y0 + y1) / 2
        start = grid.cell(first + 1, y)[0]
        # Walk to the left, cell by cell.
        left, x = [], start
        while math.isfinite(x) and len(left) < 9:
            wall = grid.cell(x - 3, y)[0]
            if not math.isfinite(wall):
                break
            box = grid.cell((wall + x) / 2, y)  # its middle, away from the ends of other lines
            if not all(map(math.isfinite, box)):
                break
            left.append((box, plain(_read(words, box))))
            x = box[0]
        if not left:
            continue  # a heading over the whole width, or no table at all
        if "PARAM" in kinds and left[-1][0][0] > kinds["PARAM"][1]:
            break  # the table has ended
        unit_text, stop = "", last + 6
        if unit:
            box = grid.cell(_middle(unit), y)
            stop = max(last + 1, box[0]) if box[0] > last - 6 else last + 1
            unit_text = plain(_read(words, (stop, *box[1:])))
        values = [w for w in words if _inside(w, (start, y0, stop, y1))]
        found = _spread(values, heads)
        for number, group in enumerate(groups):
            result = row(unit=unit_text)
            for name, head in group.items():
                near = found.get(head)
                if not near:
                    continue
                box = (
                    min(w[0] for w in near), min(w[1] for w in near),
                    max(w[2] for w in near), max(w[3] for w in near),
                )  # fmt: skip
                text = plain(_read(near, box))
                if text not in ("-", "—", ""):
                    result[name], result["box"][name] = text, [round(v, 1) for v in box]
            if not any(result[name] for name in LIMITS):
                continue
            _describe(result, left, kinds)
            if "PARAM" in result["parameter"].upper():
                continue  # the titles of the next table
            if len(groups) > 1:
                x = sum(map(_middle, group.values())) / len(group)
                cell = grid.cell(x, min(w[1] for w in group.values()) - 5)
                name = plain(_read(words, cell))
                result["condition"] = f"{result['condition']} {name}".strip()
                if not name:
                    result["problems"].append(f"variant {number + 1} without a name")
            _doubt(result)
            # OCR says how sure it is; PyMuPDF has a whole number in this place.
            used = [w for w in words if y0 <= (w[1] + w[3]) / 2 <= y1 and left[-1][0][0] < w[0]]
            unsure = sorted({w[4] for w in used if isinstance(w[5], float) and w[5] < 0.9})
            if unsure:
                result["problems"].append(f"unsure reading: {', '.join(unsure)}")
            rows.append(result)
    return rows


def _spread(values, heads) -> dict:
    """Joins words that belong together, then gives each piece to the nearest heading."""
    pieces: list[list] = []
    for w in sorted(values, key=lambda w: w[0]):
        for piece in pieces:
            last = max(piece, key=lambda o: o[2])
            level = abs(last[1] - w[1]) < 4
            both = all(re.fullmatch(NUMBER, plain(o[4])) for o in (last, w))
            if w[0] - last[2] < 5 and not (level and both):
                piece.append(w)
                break
        else:
            pieces.append([w])
    found: dict[tuple, list] = {}
    for piece in pieces:
        x0, x1 = min(w[0] for w in piece), max(w[2] for w in piece)
        best = min(heads, key=lambda h: min(abs(_middle(h) - (x0 + x1) / 2), abs(h[2] - x1)))
        found.setdefault(best, []).extend(piece)
    return found


def _describe(result, left, kinds) -> None:
    """The title of a column says whether a cell names the parameter or a condition."""

    for title in ("PARAM", "CONDITION"):
        if title not in kinds:
            result["problems"].append(f"no column {title}")
    if "PARAM" not in kinds:
        return
    symbol = kinds.get("SYMBOL", (0, 0))
    cells = [
        ((a + b) / 2, text)
        for (a, _, b, _), text in reversed(left)
        if not symbol[0] <= (a + b) / 2 <= symbol[1]
    ]
    end = kinds["PARAM"][1]
    names = [text for x, text in cells if x <= end]
    result["parameter"] = names[-1] if names else ""  # a symbol may stand before the name
    if not result["parameter"]:
        result["problems"].append("no parameter")
    texts = [text for x, text in cells if x > end and text not in ("", "-", "—")]
    result["condition"] = " ".join(texts)


def _doubt(result) -> None:
    for name in LIMITS:
        text = result[name]
        if text and not re.fullmatch(NUMBER, text):
            result["problems"].append(f"{name} is not a plain number: {text}")
    if result["unit"] and not UNIT.fullmatch(result["unit"]):
        result["problems"].append(f"unknown unit: {result['unit']}")
    if not result["unit"] and not any(result[n].endswith("%") for n in LIMITS):
        result["problems"].append("no unit")
    numbers = []
    for name in LIMITS:
        if re.fullmatch(r"[+\-]?\d+(?:\.\d+)?", result[name]):
            numbers.append(float(result[name]))
    if numbers != sorted(numbers):
        result["problems"].append("min, typ and max are out of order")
