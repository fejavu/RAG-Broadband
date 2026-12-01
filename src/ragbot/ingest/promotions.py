"""Extract promotion records from the 提速 and 2026 促销活动 tables."""

from __future__ import annotations

import re

from ragbot.ingest.html_tables import HtmlTable
from ragbot.ingest.products import parse_date
from ragbot.schemas import Promotion, SourceRef

PROMOTION_TABLE_INDEXES = (20, 21, 22)
SPEED_PROMOTION_DATES: dict[str, tuple[str | None, str | None]] = {
    "91370870": ("2024-12-16", "2025-11-16"),
    "91424105": ("2026-05-15", "2027-11-30"),
}


def _find(headers: list[str], needle: str) -> int | None:
    compact = [re.sub(r"\s+", "", h) for h in headers]
    target = re.sub(r"\s+", "", needle)
    for index, header in enumerate(compact):
        if target in header:
            return index
    return None


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return row[index].strip()


def _promotion_from_row(table: HtmlTable, row: list[str]) -> Promotion | None:
    headers = table.header
    pid = _cell(row, _find(headers, "产品ID"))
    name = _cell(row, _find(headers, "产品名称"))
    content = _cell(row, _find(headers, "产品内容"))
    if not re.fullmatch(r"\d{6,}", pid) or not content:
        return None

    valid_period = _cell(row, _find(headers, "有效期限")) or None
    requirements = _cell(row, _find(headers, "在网要求")) or _cell(row, _find(headers, "办理（或限制）条件")) or _cell(
        row, _find(headers, "办理条件")
    )
    requirements = requirements or _cell(row, _find(headers, "计费原则")) or None
    liability = _cell(row, _find(headers, "违约责任")) or None
    effective_from = parse_date(_cell(row, _find(headers, "上线")))
    effective_to = parse_date(_cell(row, _find(headers, "下线")))
    if pid in SPEED_PROMOTION_DATES:
        effective_from, effective_to = SPEED_PROMOTION_DATES[pid]

    return Promotion(
        promotion_id=pid,
        name=name or f"促销活动{pid}",
        content=content,
        valid_period=valid_period,
        requirements=requirements,
        liability=liability,
        effective_from=effective_from,
        effective_to=effective_to,
        source=SourceRef(
            document="frame_4.html",
            table_index=table.index,
            row_index=table.rows.index(row),
            section=table.heading or None,
        ),
    )


def extract_promotions(tables: list[HtmlTable]) -> list[Promotion]:
    promotions: list[Promotion] = []
    seen: set[str] = set()
    for table in tables:
        if table.index not in PROMOTION_TABLE_INDEXES:
            continue
        for row in table.rows:
            promotion = _promotion_from_row(table, row)
            if promotion is None or promotion.promotion_id in seen:
                continue
            seen.add(promotion.promotion_id)
            promotions.append(promotion)
    return promotions
