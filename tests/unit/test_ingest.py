"""Integration tests over the real knowledge-page artifacts.

The raw HTML is intentionally gitignored, so these tests skip on a fresh clone;
CI installs the fixtures or runs them only in the private pipeline.
"""

from __future__ import annotations

import pytest

from ragbot.ingest.corpus import build_chunks, load_markdown
from ragbot.ingest.html_tables import extract_tables, load_html
from ragbot.ingest.products import apply_overrides, extract_availability, extract_fee_overrides, extract_products
from ragbot.ingest.promotions import extract_promotions
from ragbot.ingest.rules import extract_rules

DATA = __import__("pathlib").Path(__file__).resolve().parents[2] / "data"
RAW_HTML = DATA / "raw" / "frame_4.html"
MARKDOWN = DATA / "corpus" / "联通智家5G全家福_清洗版.md"

pytestmark = pytest.mark.skipif(not RAW_HTML.exists(), reason="raw knowledge HTML is not present (gitignored)")


@pytest.fixture(scope="module")
def artifacts():
    tables = extract_tables(load_html(RAW_HTML))
    products, stats = extract_products(tables)
    apply_overrides(products, extract_fee_overrides(tables), extract_availability(tables))
    promotions = extract_promotions(tables)
    rules = extract_rules()
    chunks = build_chunks(products, promotions, rules, load_markdown(MARKDOWN))
    return products, promotions, rules, chunks, stats


def test_product_inventory(artifacts) -> None:
    products, *_ , stats = artifacts
    assert len(products) == 48
    assert stats["duplicates"] == 0
    assert stats["zhijia"] == 22
    assert stats["terminal"] == 7
    assert stats["quanxiang"] == 10
    assert stats["shengtai"] == 7


def test_normalized_product_fields(artifacts) -> None:
    products, *_ = artifacts
    by_id = {p.product_id: p for p in products}
    wan = by_id["91412811"]
    assert wan.monthly_fee_yuan == 999
    assert wan.broadband_mbps == 10000
    assert wan.install_fee_yuan == 499
    mid = by_id["91428378"]
    assert mid.voice_minutes == 600
    assert mid.data_gb == 60
    assert mid.broadband_mbps == 1000
    assert mid.install_fee_yuan == 399
    old = by_id["91369085"]
    assert old.voice_minutes == 1000
    assert old.sub_broadband_mbps == 1000


def test_promotion_covers_169_discount(artifacts) -> None:
    _, promotions, *_ = artifacts
    by_id = {p.promotion_id: p for p in promotions}
    assert len(promotions) == 5
    assert "91428422" in by_id
    content = by_id["91428422"].content
    assert "169" in content
    assert "10元" in content


def test_rules_and_chunks(artifacts) -> None:
    _, _, rules, chunks, _ = artifacts
    assert len(rules) >= 20
    kinds = {chunk.kind for chunk in chunks}
    assert {"product", "product_summary", "promotion", "rule", "doc"} <= kinds
    assert len({chunk.chunk_id for chunk in chunks}) == len(chunks)
    assert all("确认收藏" not in chunk.text for chunk in chunks)
    assert all("知识评价" not in chunk.text for chunk in chunks)
