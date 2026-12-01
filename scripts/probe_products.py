"""Debug helper: dump extracted tables/products for manual inspection."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ragbot.ingest.html_tables import extract_tables, load_html  # noqa: E402
from ragbot.ingest.products import extract_products, load_products  # noqa: E402

OUT = ROOT / "data" / "derived" / "probe_products.txt"
HTML = ROOT / "data" / "raw" / "frame_4.html"


def main() -> None:
    tables = extract_tables(load_html(HTML))
    products, stats = load_products(HTML)
    lines: list[str] = [f"tables={len(tables)} stats={stats}", ""]
    for table in tables:
        lines.append(f"T{table.index:02d} rows={table.n_rows:>3} cols={table.n_cols:>2} heading={table.heading[:70]!r}")
    lines.append("")
    lines.append("PRODUCTS:")
    for p in products:
        fee = p.attributes.get("安装调测费", "")
        lines.append(
            f"{p.series:8s} {p.product_id} tier={p.tier!s:>5} name={p.name[:42]} fee={fee[:30]!r} "
            f"{p.effective_from}~{p.effective_to}"
        )
    for index in (0, 4, 6, 22):
        table = tables[index]
        lines.append("")
        lines.append(f"=== T{index} header={table.header}")
        for row in table.rows:
            lines.append(json.dumps(row, ensure_ascii=False))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {OUT} lines={len(lines)}")


if __name__ == "__main__":
    main()
