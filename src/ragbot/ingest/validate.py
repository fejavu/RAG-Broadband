"""Validation for the structured knowledge base and its derived chunks."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from ragbot.schemas import Chunk, Product, Promotion, Rule

EXPECTED_SERIES = {
    "zhijia": 22,
    "terminal": 7,
    "quanxiang": 10,
    "shengtai": 7,
    "wan999": 1,
    "wan599": 1,
}
REQUIRED_PRODUCT_IDS = {
    "91428378",  # 169 融合（广东2026智家版）
    "91412811",  # 999 万兆
    "91431555",  # 599 万兆（广东2026）
}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_dates(products: list[Product], errors: list[str]) -> None:
    for product in products:
        for field_name in ("effective_from", "effective_to"):
            value = getattr(product, field_name)
            if not value:
                continue
            try:
                date.fromisoformat(value)
            except ValueError:
                errors.append(f"日期格式非法: {product.product_id}.{field_name}={value}")


def validate(
    products: list[Product],
    promotions: list[Promotion],
    rules: list[Rule],
    chunks: list[Chunk],
    report_path: Path | None = None,
) -> dict:
    errors: list[str] = []
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            errors.append(f"{name}: {detail}")

    counts: dict[str, int] = {}
    for product in products:
        counts[product.series] = counts.get(product.series, 0) + 1
    check("产品总数=48", len(products) == 48, f"实际 {len(products)}")
    for series, expected in EXPECTED_SERIES.items():
        check(f"系列 {series}={expected}", counts.get(series) == expected, f"实际 {counts.get(series)}")
    check("产品ID唯一", len({p.product_id for p in products}) == len(products), f"实际 {len(products)} 条")

    ids = {p.product_id for p in products}
    missing = sorted(REQUIRED_PRODUCT_IDS - ids)
    check("关键产品ID齐全", not missing, f"缺少 {missing}")

    bad_tier = [p.product_id for p in products if p.monthly_fee_yuan is None]
    check("全部产品可解析月费", not bad_tier, f"异常 {bad_tier}")
    bad_voice = [p.product_id for p in products if p.voice_minutes is None]
    check("全部产品可解析语音", not bad_voice, f"异常 {bad_voice}")
    bad_data = [p.product_id for p in products if p.data_gb is None]
    check("全部产品可解析流量", not bad_data, f"异常 {bad_data}")
    bad_bb = [p.product_id for p in products if p.broadband_mbps is None]
    check("全部产品可解析宽带", not bad_bb, f"异常 {bad_bb}")

    _check_dates(products, errors)
    check("日期格式合法", not any("日期格式非法" in e for e in errors))

    promo_ids = {p.promotion_id for p in promotions}
    check("促销活动=5", len(promotions) == 5, f"实际 {len(promotions)}")
    check("169融合10元促销存在", "91428422" in promo_ids, f"实际 {sorted(promo_ids)}")

    check("规则数>=20", len(rules) >= 20, f"实际 {len(rules)}")
    check("chunk_id唯一", len({c.chunk_id for c in chunks}) == len(chunks), f"实际 {len(chunks)}")
    product_chunk_ids = {cid for chunk in chunks for cid in chunk.product_ids}
    uncovered = sorted(ids - product_chunk_ids)
    check("每个产品都有chunk", not uncovered, f"缺少 {uncovered}")
    check("无CMS垃圾进语料", all("确认收藏" not in c.text and "知识评价" not in c.text for c in chunks))

    summary = {
        "products": len(products),
        "promotions": len(promotions),
        "rules": len(rules),
        "chunks": len(chunks),
        "chunks_by_kind": {
            kind: sum(1 for c in chunks if c.kind == kind)
            for kind in ("product", "product_summary", "promotion", "rule", "doc")
        },
        "series_counts": counts,
        "errors": errors,
        "checks": checks,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if errors:
        raise ValueError("知识库校验失败:\n" + "\n".join(errors))
    return summary
