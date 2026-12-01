"""Extract tables and text blocks from the knowledge-page HTML.

The source page is a CMS article: headings and paragraphs are ordinary text
blocks, and every data table is a plain ``<table>`` with colspan/rowspan.
This module turns that HTML into a stable, testable structure so downstream
parsing never has to touch raw markup again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

HEADING_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）|\(?[一二三四五六七八九十]+\)?、|第[一二三四五六七八九十]+[章节部分])"
)
SERIES_RE = re.compile(r"联通智家5G全家福.*?(?:智家版|终端版|全享版|生态版|万兆).*?（广东）")


@dataclass
class Cell:
    text: str
    rowspan: int = 1
    colspan: int = 1


@dataclass
class HtmlTable:
    index: int
    heading: str
    pre_texts: list[str]
    header: list[str]
    rows: list[list[str]]

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    @property
    def n_cols(self) -> int:
        return max((len(r) for r in self.rows), default=0)


@dataclass
class _RawTable:
    rows: list[list[Cell]] = field(default_factory=list)
    heading: str = ""
    pre_texts: list[str] = field(default_factory=list)


def is_heading(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return False
    if HEADING_RE.match(compact) and len(compact) <= 80:
        return True
    # Series titles are short; long policy notes also mention product names, so
    # only accept short blocks as headings.
    return len(compact) <= 60 and bool(SERIES_RE.search(compact))


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _build_grid(rows: list[list[Cell]]) -> list[list[str]]:
    grid: list[list[str | None]] = []
    for r_idx, cells in enumerate(rows):
        while len(grid) <= r_idx:
            grid.append([])
        col = 0
        for cell in cells:
            row = grid[r_idx]
            while col < len(row) and row[col] is not None:
                col += 1
            for dr in range(max(1, cell.rowspan)):
                rr = r_idx + dr
                while len(grid) <= rr:
                    grid.append([])
                target = grid[rr]
                while len(target) < col + max(1, cell.colspan):
                    target.append(None)
                for dc in range(max(1, cell.colspan)):
                    if target[col + dc] is None:
                        target[col + dc] = cell.text
            col += max(1, cell.colspan)
    width = max((len(r) for r in grid), default=0)
    result: list[list[str]] = []
    for row in grid:
        values = ["" if v is None else v for v in row]
        values.extend([""] * (width - len(values)))
        if any(v.strip() for v in values):
            result.append(values)
    return result


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[_RawTable] = []
        self.texts: list[str] = []
        self._depth = 0
        self._rows: list[list[Cell]] = []
        self._row: list[Cell] | None = None
        self._cell: list[str] | None = None
        self._span = (1, 1)
        self._buf: list[str] = []
        self._skip = 0
        self._recent: list[str] = []
        self._heading = ""

    def _flush(self) -> None:
        text = _norm("".join(self._buf))
        self._buf = []
        if not text:
            return
        self.texts.append(text)
        self._recent = [*self._recent[-7:], text]
        if is_heading(text):
            self._heading = text

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag in ("script", "style"):
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "table":
            if self._depth == 0:
                self._flush()
                self._rows = []
            self._depth += 1
        elif self._depth == 1 and tag == "tr":
            self._row = []
        elif self._depth == 1 and tag in ("td", "th") and self._row is not None:
            self._cell = []
            try:
                rowspan = int(attr.get("rowspan", 1))
                colspan = int(attr.get("colspan", 1))
            except (TypeError, ValueError):
                rowspan, colspan = 1, 1
            self._span = (max(1, rowspan), max(1, colspan))
        elif self._depth == 0 and tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "br"):
            self._flush()
        elif tag == "br":
            (self._cell if self._cell is not None else self._buf).append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
            return
        if self._skip:
            return
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(Cell(_norm("".join(self._cell)), *self._span))
            self._cell = None
        elif tag == "tr" and self._depth == 1 and self._row is not None:
            if any(c.text for c in self._row):
                self._rows.append(self._row)
            self._row = None
        elif tag == "table":
            self._depth = max(0, self._depth - 1)
            if self._depth == 0 and self._rows:
                grid = _build_grid(self._rows)
                if grid:
                    self.tables.append(
                        _RawTable(rows=self._rows, heading=self._heading, pre_texts=list(self._recent[-5:]))
                    )
                    self._rows = []
        elif tag in ("p", "div", "li") and self._depth == 0:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._cell is not None:
            self._cell.append(data)
        elif self._depth == 0:
            self._buf.append(data)


def load_html(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def extract_tables(html: str, start_marker: str = "kc-detail") -> list[HtmlTable]:
    start = 0
    if start_marker:
        match = re.search(rf'<div[^>]*class="[^"]*{re.escape(start_marker)}[^"]*"[^>]*>', html)
        if match:
            start = match.start()
    parser = _Extractor()
    parser.feed(html[start:])
    parser.close()
    parser._flush()

    tables: list[HtmlTable] = []
    for index, raw in enumerate(parser.tables):
        grid = _build_grid(raw.rows)
        if not grid:
            continue
        header, *body = grid
        tables.append(
            HtmlTable(
                index=index,
                heading=raw.heading,
                pre_texts=raw.pre_texts,
                header=header,
                rows=body,
            )
        )
    return tables


def extract_text_blocks(html: str, start_marker: str = "kc-detail") -> list[str]:
    start = 0
    if start_marker:
        match = re.search(rf'<div[^>]*class="[^"]*{re.escape(start_marker)}[^"]*"[^>]*>', html)
        if match:
            start = match.start()
    parser = _Extractor()
    parser.feed(html[start:])
    parser.close()
    parser._flush()
    return parser.texts
