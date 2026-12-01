# -*- coding: utf-8 -*-
"""One-off inspection: dump the structure of the knowledge-page HTML.

Outputs:
  data/derived/html_outline.txt  (human-readable outline)
  data/derived/html_structure.json (tables + surrounding text, machine-readable)
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "raw" / "frame_4.html"
OUT_DIR = ROOT / "data" / "derived"

HEADING_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）|\(?[一二三四五六七八九十]+\)?、|第[一二三四五六七八九十]+[章节部分])"
)
SERIES_RE = re.compile(r"联通智家5G全家福.*?(智家版|终端版|全享版|生态版|万兆).*?（广东）")


class DocParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.events: list[tuple[str, object]] = []
        self.in_table = 0
        self.grid: list[list[str]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.span = (1, 1)
        self.pending: dict[int, tuple[int, str]] = {}
        self.col = 0
        self.skip = 0
        self.buf: list[str] = []

    def flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        if text:
            self.events.append(("text", text))
        self.buf = []

    def _fill_pending(self) -> None:
        while self.col in self.pending:
            left, val = self.pending[self.col]
            if self.row is not None:
                self.row.append(val)
            if left - 1 > 0:
                self.pending[self.col] = (left - 1, val)
            else:
                del self.pending[self.col]
            self.col += 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag in ("script", "style"):
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "table":
            self.flush()
            if self.in_table == 0:
                self.grid = []
                self.pending = {}
            self.in_table += 1
        elif tag == "tr" and self.in_table == 1:
            self.row = []
            self.col = 0
        elif tag in ("td", "th") and self.in_table == 1 and self.row is not None:
            self._fill_pending()
            self.cell = []
            try:
                rs, cs = int(a.get("rowspan", 1)), int(a.get("colspan", 1))
            except (TypeError, ValueError):
                rs, cs = 1, 1
            self.span = (rs, cs)
        elif tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr") and not self.in_table:
            self.flush()
        elif tag == "br" and not self.in_table:
            self.buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag in ("td", "th") and self.cell is not None:
            val = re.sub(r"\s+", " ", "".join(self.cell)).strip()
            rs, cs = self.span
            for c in range(self.col, self.col + cs):
                if rs > 1:
                    self.pending[c] = (rs - 1, val)
            for _ in range(cs):
                assert self.row is not None
                self.row.append(val)
                self.col += 1
            self.cell = None
        elif tag == "tr" and self.row is not None and self.in_table == 1:
            self._fill_pending()
            if any(self.row):
                self.grid.append(self.row)
            self.row = None
        elif tag == "table":
            self.in_table -= 1
            if self.in_table == 0 and self.grid:
                self.flush()
                self.events.append(("table", self.grid))
                self.grid = []
        elif tag in ("p", "div", "li") and not self.in_table:
            self.flush()

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.cell is not None:
            self.cell.append(data)
        elif not self.in_table:
            self.buf.append(data)


def main() -> None:
    html = SRC.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'<div[^>]*class="[^"]*kc-detail[^"]*"[^>]*>', html)
    body = html[m.start():] if m else html
    parser = DocParser()
    parser.feed(body)
    parser.flush()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    outline: list[str] = []
    tables: list[dict] = []
    recent_texts: list[str] = []
    last_heading = ""
    table_index = 0
    for kind, payload in parser.events:
        if kind == "text":
            text = str(payload)
            if HEADING_RE.match(text) or SERIES_RE.search(text) or (len(text) <= 40 and re.search(r"（广东）$", text)):
                last_heading = text
                outline.append(f"\n## {text}")
            else:
                outline.append(text)
            recent_texts.append(text)
            recent_texts = recent_texts[-6:]
        elif kind == "table":
            grid = payload
            assert isinstance(grid, list)
            header = grid[0] if grid else []
            sample = grid[1:3]
            tables.append(
                {
                    "index": table_index,
                    "heading": last_heading,
                    "pre_texts": recent_texts[-5:],
                    "n_rows": max(0, len(grid) - 1),
                    "n_cols": max((len(r) for r in grid), default=0),
                    "header": header,
                    "sample_rows": sample,
                }
            )
            outline.append(
                f"\n[TABLE {table_index}] rows={len(grid) - 1} cols={max((len(r) for r in grid), default=0)} "
                f"heading={last_heading!r}\n  header={header}"
            )
            table_index += 1

    (OUT_DIR / "html_outline.txt").write_text("\n".join(outline), encoding="utf-8")
    (OUT_DIR / "html_structure.json").write_text(
        json.dumps(tables, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"events={len(parser.events)} tables={len(tables)}")
    for t in tables:
        print(f"T{t['index']:02d} rows={t['n_rows']:>3} cols={t['n_cols']:>2} heading={t['heading'][:50]}")
        print(f"     header={t['header'][:12]}")


if __name__ == "__main__":
    main()
