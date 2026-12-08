"""Reading order for scanned resumes read by the Structural Vision Model (Marker).

Marker reads a page as blocks (paragraphs, tables, page headers) with their positions. Resume
layouts confuse three of its choices, so for resumes the blocks are adjusted before they become
text:

* Text at the very top or bottom of a page is labelled a page header/footer and dropped. On a
  resume that is usually an education or job entry cut by the page break, so it is kept unless
  it repeats on several pages or is a page number.
* Dates printed on the right ("2015 - 2019" beside a degree) are separate blocks that Marker can
  put before their line, or several entries' dates in one block. Each date range goes straight
  after the line it sits beside.
* A "degree ... years" line with the school under it is read as a table. Its rows become plain
  lines, and a degree wrapped onto a second row ("... and Digital | 2005 -" then
  "Forensics | 2009") is joined back into one line.
"""

from __future__ import annotations

import html as html_lib
import re
from collections import Counter
from typing import Any

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE = rf"(?:{_MONTH}\s*'?\s*)?(?:19|20)\d{{2}}|(?:0?[1-9]|1[0-2])[/.](?:19|20)\d{{2}}"
_OPEN_END = r"present|current|now|ongoing|till\s+date|to\s+date|pursuing"
_DASH = r"\s*(?:-|–|—|to)\s*"
_RANGE_RE = re.compile(rf"(?:{_DATE}){_DASH}(?:{_DATE}|{_OPEN_END})|(?:{_DATE}){_DASH}$|(?:{_DATE})", re.IGNORECASE)
_DATES_ONLY_RE = re.compile(rf"^(?:\s*(?:{_DATE}|{_OPEN_END})\s*(?:-|–|—|to)?)+\s*$", re.IGNORECASE)
# A date cut by a line wrap: "Sep 2023 -" or "Dec 2023 - Jan" (alone or ending a cell), finished
# at the start of a cell on the next row ("Present", "2026", "2023 Collective").
_CUT_TAIL_RE = re.compile(rf"(?:{_DATE}){_DASH}(?:{_MONTH})?\s*$", re.IGNORECASE)
_END_HEAD_RE = re.compile(rf"^\s*((?:19|20)\d{{2}}|{_OPEN_END})\b\s*(.*)$", re.IGNORECASE)
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_PAGE_NUMBER_RE = re.compile(r"^(?:page\s*)?\d{1,3}(?:\s*(?:/|of)\s*\d{1,3})?$", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CELL_RE = re.compile(r"<t[hd][^>]*>(.*?)</t[hd]>", re.IGNORECASE | re.DOTALL)

_ENTRY_START_RE = re.compile(
    r"\b(?:Bachelor|Master|Doctor|BSc|MSc|BA|MA|MBA|BS|MS|BCA|MCA|BBA|PhD|Ph\.D|B\.\s?Tech|M\.\s?Tech|B\.E|M\.E|"
    r"Associate|Professional|Advanced|Foundation|Higher|Graduate|Postgraduate|Diploma|Certificate|Secondary|A-Levels)\b"
)
_PLACE_END_RE = re.compile(r",\s*[A-Z][\w.'’-]*(?:\s+[A-Z][\w.'’-]*){0,2}$")
_EDGE_TYPES = {"PageHeader", "PageFooter"}
_DATE_BLOCK_TYPES = {"Text", "Equation", "PageHeader", "PageFooter", "SectionHeader"}
_ROW_TOLERANCE = 6.0  # points: two blocks whose tops are this close are on the same line


def _type(block: Any) -> str:
    kind = getattr(block, "block_type", "")
    return str(getattr(kind, "name", kind))


def plain_text(fragment: str) -> str:
    """Visible text of an HTML fragment; letter-spaced digits ("2 0 1 1") are joined."""
    text = html_lib.unescape(_TAG_RE.sub(" ", fragment or ""))
    text = re.sub(r"(?<=\d) (?=\d)", "", " ".join(text.split()))
    return text.strip()


def is_date_text(text: str) -> bool:
    return bool(text) and bool(_DATES_ONLY_RE.match(text)) and bool(_YEAR_RE.search(text))


def date_ranges(text: str) -> list[str]:
    return [m.group(0).strip() for m in _RANGE_RE.finditer(text)]


def _is_header_row(row: list[str]) -> bool:
    cells = [c for c in row if c]
    return len(cells) == len(row) >= 2 and all(len(c.split()) <= 3 and not re.search(r"\d", c) for c in cells)


def _is_bullet(cell: str) -> bool:
    return cell.startswith(("•", "●", "▪", "◦"))


def layout_table_lines(table_html: str) -> list[str] | None:
    """Plain lines for a table that is really a resume layout (dates in its cells and no header
    row); None for a real table with column headings.

    A row cut by a line wrap ("... — Brightford | Sep 2023 -" then "Conduit Systems | Present")
    is joined back, and a bulleted sidebar read as the table's last column ("• Docker") is moved
    after the rows instead of being glued to each job line."""
    rows = [[plain_text(c) for c in _CELL_RE.findall(row)] for row in _ROW_RE.findall(table_html or "")]
    rows = [r for r in rows if any(r)]
    if not rows or _is_header_row(rows[0]) or not any(_YEAR_RE.search(c) for r in rows for c in r):
        return None
    side: list[str] = []
    main: list[list[str]] = []
    for k, row in enumerate(rows):
        keep: list[str] = []
        if k == 0 and len(row) > 1 and row[0].isupper() and any(c.isupper() for c in row[1:]):
            # "EXPERIENCE | SKILLS": the sidebar's heading goes with the sidebar.
            side.extend(c for c in row[1:] if c)
            row = row[:1]
        j = 0
        while j < len(row):
            cell = row[j]
            if j > 0 and cell in {"•", "●", "▪", "◦"}:
                if j + 1 < len(row) and row[j + 1]:
                    side.append(f"• {row[j + 1]}")
                j += 2
                continue
            if j > 0 and _is_bullet(cell):
                side.append(cell)
            else:
                keep.append(cell)
            j += 1
        main.append(keep)
    merged: list[list[str]] = []
    for row in main:
        prev = merged[-1] if merged else None
        hit = None
        for i, cell in enumerate(prev or []):
            if not (m := _CUT_TAIL_RE.search(cell)):
                continue
            for j in ([i] if i < len(row) else []) + [x for x in range(len(row)) if x != i]:
                if e := _END_HEAD_RE.match(row[j]):
                    hit = (i, m, j, e)
                    break
            if hit:
                break
        if prev is None or hit is None:
            merged.append(list(row))
            continue
        # A row cut by a line wrap: "... and Digital | 2005 -" + "Forensics | 2009", or
        # "... Silberhof Web | Jun 2020 - Apr" + "2023 Collective". The date is finished and
        # the wrapped words continue the first text cell (the degree or the company).
        i, m, j, e = hit
        head = prev[i][: m.start()].strip()
        date = f"{m.group(0).strip()} {e.group(1)}"
        extra = [c for c in ((e.group(2).strip() if x == j else c) for x, c in enumerate(row)) if c]
        texts = [c for x, c in enumerate(prev) if x != i and c]
        if head:
            texts.insert(min(i, len(texts)), head)
        if texts:
            texts[0] = " ".join([texts[0], *extra])
        elif extra:
            texts = [" ".join(extra)]
        merged[-1] = [*texts, date]
    lines = [" | ".join(c for c in row if c) for row in merged if any(row)]
    return lines + side


def _edge_key(text: str) -> str:
    text = text.lower()
    return re.sub(r"\d+", "#", text) if "page" in text else text


def keep_page_edges(blocks_by_page: list[list[Any]], text_of) -> None:
    """Un-hide page header/footer blocks unless they repeat on several pages or are page numbers."""
    edges = [b for blocks in blocks_by_page for b in blocks if _type(b) in _EDGE_TYPES]
    counts = Counter(_edge_key(text_of(b)) for b in edges)
    for block in edges:
        text = text_of(block)
        if text and counts[_edge_key(text)] < 2 and not _PAGE_NUMBER_RE.match(text):
            block.ignore_for_output = False


def _box(block: Any) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = block.polygon.bbox
    return x0, y0, x1, y1


def _entry_cuts(text: str) -> list[int]:
    return [m.start() for m in _ENTRY_START_RE.finditer(text)
            if _PLACE_END_RE.search(before := text[: m.start()].rstrip())
            and not _ENTRY_START_RE.fullmatch(before.split()[-1])]  # "Professional Diploma": one start


def split_entries(text: str, count: int | None = None) -> list[str] | None:
    """Split a paragraph that holds several education entries read as one block ("BSc in X Riga
    College, Riga, Latvia Professional Diploma in Y Kurzeme Institute, Liepaja, Latvia ..."): a
    new entry starts with a qualification right after a "…, Place" ending. With ``count``, only
    when exactly that many entries are found."""
    cuts = _entry_cuts(text)
    if not cuts or (count is not None and len(cuts) != count - 1):
        return None
    bounds = [0, *cuts, len(text)]
    return [text[a:b].strip() for a, b in zip(bounds, bounds[1:])]


def place_dates(order: list[Any], blocks: dict[Any, Any], text_of, table_lines: dict[Any, list[str]] | None = None) -> list[Any]:
    """Return ``order`` (block ids) with each right-hand date block moved straight after the
    line it sits beside. A block holding several entries' ranges is split over the entries that
    start beside it, when there is one entry per range."""
    table_lines = table_lines or {}
    shown = [i for i in order if not getattr(blocks[i], "ignore_for_output", False)]
    dates = [i for i in shown if _type(blocks[i]) in _DATE_BLOCK_TYPES and is_date_text(text_of(blocks[i]))]
    order = list(order)

    def same_column(a: Any, b: Any) -> bool:
        return abs(_box(blocks[a])[0] - _box(blocks[b])[0]) <= 30

    for d in dates:
        text = text_of(blocks[d])
        if _type(blocks[d]) == "Equation" or re.search(r"\d \d", _TAG_RE.sub(" ", blocks[d].html or "")):
            blocks[d].html = f"<p>{html_lib.escape(text)}</p>"  # "2 0 1 1 - 2 0 1 4" read as maths
        dx0, dy0, _dx1, dy1 = _box(blocks[d])
        lefts = [i for i in shown if i not in dates and _box(blocks[i])[2] <= dx0 + 2
                 and _box(blocks[i])[1] <= dy1 + _ROW_TOLERANCE and _box(blocks[i])[3] >= dy0 - _ROW_TOLERANCE]
        if not lefts:
            # Read inside a layout table whose first line has no dates of its own.
            for t, lines in table_lines.items():
                tx0, ty0, tx1, _ty1 = _box(blocks[t])
                if lines and tx0 < dx0 <= tx1 and abs(ty0 - dy0) <= _ROW_TOLERANCE and not _YEAR_RE.search(lines[0]):
                    lines[0] = f"{lines[0]} | {text}"
                    blocks[t].html = "".join(f"<p>{html_lib.escape(line)}</p>" for line in lines)
                    order.remove(d)
                    break
            continue
        # Only the nearest column: a sidebar further left is not beside the date.
        nearest = max(lefts, key=lambda i: _box(blocks[i])[2])
        lefts = [i for i in lefts if same_column(i, nearest)]
        ranges = date_ranges(text)
        starts = sorted((i for i in lefts if dy0 - _ROW_TOLERANCE <= _box(blocks[i])[1] < dy1), key=lambda i: _box(blocks[i])[1])
        if len(ranges) > 1 and len(starts) == len(ranges) and all(getattr(blocks[i], "html", None) for i in starts[1:]):
            blocks[d].html = f"<p>{html_lib.escape(ranges[0])}</p>"
            for i, extra in zip(starts[1:], ranges[1:]):
                blocks[i].html = f"{blocks[i].html}<p>{html_lib.escape(extra)}</p>"
            anchor = starts[0]
        elif len(ranges) > 1 and len(starts) == 1 and _type(blocks[starts[0]]) == "Text" and getattr(blocks[starts[0]], "html", None) \
                and (parts := split_entries(text_of(blocks[starts[0]]), len(ranges))):
            # Several entries read as one paragraph, their dates as one block beside it.
            blocks[starts[0]].html = "".join(f"<p>{html_lib.escape(p)}</p><p>{html_lib.escape(r)}</p>" for p, r in zip(parts, ranges))
            order.remove(d)
            continue
        else:
            same_line = [i for i in lefts if abs(_box(blocks[i])[1] - dy0) <= _ROW_TOLERANCE]
            if same_line:
                anchor = min(same_line, key=lambda i: abs(_box(blocks[i])[1] - dy0))
            else:
                above = [i for i in lefts if _box(blocks[i])[1] <= dy0]
                if not above:
                    continue
                anchor = max(above, key=lambda i: _box(blocks[i])[1])
            # A line wrapped beside the same dates ("... Business Administration and Process" /
            # "Design") is still that entry: the dates go after its last line.
            pos = order.index(anchor)
            while pos + 1 < len(order):
                nxt = order[pos + 1]
                if nxt == d:
                    pos += 1
                    continue
                if nxt not in blocks or getattr(blocks[nxt], "ignore_for_output", False) or not same_column(nxt, anchor) \
                        or not (_box(blocks[anchor])[1] < _box(blocks[nxt])[1] < dy1 - 2) or nxt in dates:
                    break
                anchor, pos = nxt, pos + 1
        order.remove(d)
        order.insert(order.index(anchor) + 1, d)
    return order


def fix_resume_reading_order(document: Any) -> None:
    """Apply the resume adjustments to a Marker ``Document`` before it is rendered."""

    def text_of(block: Any) -> str:
        return plain_text(block.html) if getattr(block, "html", None) else plain_text(block.raw_text(document))

    pages = list(document.pages)
    blocks_by_page = [page.structure_blocks(page) for page in pages]
    for block in (b for blocks in blocks_by_page for b in blocks):
        # A tall, narrow column of year ranges looks like line numbers to Marker, which hides it.
        if getattr(block, "ignore_for_output", False) and _type(block) == "Text" and is_date_text(text_of(block)):
            block.ignore_for_output = False
    keep_page_edges(blocks_by_page, text_of)
    for page, blocks in zip(pages, blocks_by_page):
        by_id = {b.id: b for b in blocks}
        table_lines: dict[Any, list[str]] = {}
        for block in blocks:
            if _type(block) == "Table" and getattr(block, "html", None):
                lines = layout_table_lines(block.html)
                if lines:
                    block.html = "".join(f"<p>{html_lib.escape(line)}</p>" for line in lines)
                    table_lines[block.id] = lines
        if page.structure:
            for block in blocks:
                html = getattr(block, "html", None) or ""
                text = text_of(block)
                if _type(block) == "Text" and html.count("<p") <= 1 and len(text) < 400 and (parts := split_entries(text)):
                    block.html = "".join(f"<p>{html_lib.escape(p)}</p>" for p in parts)
            page.structure = place_dates([i for i in page.structure if i in by_id], by_id, text_of, table_lines) + [
                i for i in page.structure if i not in by_id
            ]
