"""Build the structured knowledge base and retrieval chunks."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from ragbot.config import get_settings
from ragbot.ingest.corpus import build_chunks, load_markdown
from ragbot.ingest.html_tables import extract_tables, load_html
from ragbot.ingest.products import apply_overrides, extract_availability, extract_fee_overrides, extract_products
from ragbot.ingest.promotions import extract_promotions
from ragbot.ingest.rules import extract_rules
from ragbot.ingest.validate import validate


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build(raw_html: Path, markdown_path: Path, out_dir: Path, check_only: bool = False) -> dict:
    tables = extract_tables(load_html(raw_html))
    products, product_stats = extract_products(tables)
    apply_overrides(products, extract_fee_overrides(tables), extract_availability(tables))
    promotions = extract_promotions(tables)
    rules = extract_rules()
    markdown = load_markdown(markdown_path)
    chunks = build_chunks(products, promotions, rules, markdown)
    summary = validate(products, promotions, rules, chunks, out_dir / "validation_report.json")

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "inputs": {
            "html": {"path": str(raw_html), "sha256": _sha256(raw_html)},
            "markdown": {"path": str(markdown_path), "sha256": _sha256(markdown_path)},
        },
        "counts": {
            "tables": len(tables),
            "products": len(products),
            "promotions": len(promotions),
            "rules": len(rules),
            "chunks": len(chunks),
        },
        "product_stats": product_stats,
        "chunks_by_kind": summary["chunks_by_kind"],
    }
    if check_only:
        return summary

    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "products.json": [p.model_dump() for p in products],
        "promotions.json": [p.model_dump() for p in promotions],
        "rules.json": [r.model_dump() for r in rules],
        "chunks.json": [c.model_dump() for c in chunks],
        "manifest.json": manifest,
    }
    for filename, data in payload.items():
        (out_dir / filename).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Build products/rules/chunks from the knowledge page")
    parser.add_argument("--html", type=Path, default=settings.raw_dir / "frame_4.html")
    parser.add_argument("--markdown", type=Path, default=settings.corpus_dir / "联通智家5G全家福_清洗版.md")
    parser.add_argument("--out", type=Path, default=settings.derived_dir)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args(argv)
    summary = build(args.html, args.markdown, args.out, check_only=args.check_only)
    print(json.dumps({k: v for k, v in summary.items() if k != "checks"}, ensure_ascii=False, indent=2))
    print(f"知识库构建完成，输出目录：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
