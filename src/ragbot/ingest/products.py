"""Turn the six product tables into typed product records.

The four consumer series plus the two 万兆 tables contain 48 product rows.
Other tables (bundle members, fees, availability, promotions) are handled by
``overrides`` so a product keeps one authoritative record.
"""

from __future__ import annotations

import re
from pathlib import Path

from ragbot.ingest.html_tables import HtmlTable, extract_tables, load_html
from ragbot.schemas import Product, Promotion, SourceRef

PRODUCT_TABLES: dict[int, tuple[str, str]] = {
    0: ("zhijia", "智家版（广东）"),
    1: ("terminal", "终端版（广东）"),
    2: ("quanxiang", "全享版（广东）"),
    3: ("shengtai", "生态版（广东）"),
    4: ("wan999", "999万兆套餐（广东）"),
    6: ("wan599", "599万兆套餐（广东2026）"),
}

SERIES_ORDER = ["zhijia", "terminal", "quanxiang", "shengtai", "wan999", "wan599"]
EXPECTED_COUNTS = {"zhijia": 22, "terminal": 7, "quanxiang": 10, "shengtai": 7, "wan999": 1, "wan599": 1}

_ID_RE = re.compile(r"^\d{6,}$")
_DATE_RE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_DIGITS_RE = re.compile(r"(\d+(?:\.\d+)?)")


def clean_header(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def canon_header(value: str) -> str:
    return re.sub(r"\s+", "", value).replace("（", "(").replace("）", ")").lower()


def _find(headers: list[str], *needles: str, exclude: tuple[str, ...] = ()) -> int | None:
    normalized = tuple(canon_header(needle) for needle in needles)
    excluded = tuple(canon_header(bad) for bad in exclude)
    for index, header in enumerate(headers):
        compact = canon_header(header)
        if all(needle in compact for needle in normalized) and not any(bad in compact for bad in excluded):
            return index
    return None


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return row[index].strip()


def parse_date(raw: str) -> str | None:
    match = _DATE_RE.search(raw or "")
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def parse_yuan(raw: str) -> int | None:
    text = (raw or "").replace(",", "").strip()
    if not text:
        return None
    if "免费" in text and not _DIGITS_RE.search(text):
        return 0
    match = _DIGITS_RE.search(text)
    if not match:
        return None
    return int(float(match.group(1)))


def parse_speed_mbps(raw: str) -> int | None:
    text = (raw or "").replace(" ", "")
    if not text:
        return None
    downstream = re.search(r"下行(\d+(?:\.\d+)?)M", text)
    if downstream:
        return int(float(downstream.group(1)))
    match = re.search(r"(\d+(?:\.\d+)?)M", text, re.IGNORECASE)
    if match:
        return int(float(match.group(1)))
    digits = re.search(r"(\d+(?:\.\d+)?)", text)
    if digits:
        return int(float(digits.group(1)))
    return None


def parse_int(raw: str) -> int | None:
    match = _DIGITS_RE.search((raw or "").replace(",", ""))
    if not match:
        return None
    return int(float(match.group(1)))


def _attributes(headers: list[str], row: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for col, header in enumerate(headers):
        key = clean_header(header)
        if not key:
            continue
        if key in result:
            key = f"{key} ({col + 1})"
        value = _cell(row, col)
        if value and value not in {"-", "—", "/", "无"}:
            result[key] = value
    return result


def _product_from_row(table: HtmlTable, row: list[str], row_index: int, series: str, label: str) -> Product | None:
    headers = table.header
    id_idx = _find(headers, "产品id")
    name_idx = _find(headers, "产品名称")
    tier_idx = _find(headers, "档位")
    fee_idx = _find(headers, "调测费")
    from_idx = _find(headers, "上线")
    to_idx = _find(headers, "下线")

    product_id = _cell(row, id_idx)
    name = _cell(row, name_idx)
    if not _ID_RE.match(product_id) or not name:
        return None

    voice_idx = _find(headers, "语音")
    data_idx = _find(headers, "流量")
    broadband_idx = _find(headers, "宽带(m)")
    sub_broadband_idx = _find(headers, "副宽(m)")

    tier = _cell(row, tier_idx)
    tier_digits = _DIGITS_RE.search(tier)
    monthly_fee = int(float(tier_digits.group(1))) if tier_digits else None
    attributes = _attributes(headers, row)
    fee_raw = _cell(row, fee_idx)
    product = Product(
        product_id=product_id,
        name=name,
        series=series,
        series_label=label,
        tier=tier or (str(monthly_fee) if monthly_fee is not None else None),
        monthly_fee_yuan=monthly_fee,
        voice_minutes=parse_int(_cell(row, voice_idx)),
        data_gb=parse_int(_cell(row, data_idx)),
        broadband_mbps=parse_speed_mbps(_cell(row, broadband_idx)),
        sub_broadband_mbps=parse_speed_mbps(_cell(row, sub_broadband_idx)),
        install_fee_yuan=parse_yuan(fee_raw),
        attributes=attributes,
        effective_from=parse_date(_cell(row, from_idx)),
        effective_to=parse_date(_cell(row, to_idx)),
        source=SourceRef(document="frame_4.html", table_index=table.index, row_index=row_index),
    )
    if fee_idx is not None:
        product.attributes.setdefault("安装调测费", fee_raw)
    return product


def extract_products(tables: list[HtmlTable]) -> tuple[list[Product], dict[str, int]]:
    by_id: dict[str, Product] = {}
    duplicates = 0
    for table_index, (series, label) in PRODUCT_TABLES.items():
        if table_index >= len(tables):
            raise ValueError(f"expected product table {table_index} missing")
        table = tables[table_index]
        for offset, row in enumerate(table.rows, start=1):
            product = _product_from_row(table, row, offset, series, label)
            if product is None:
                continue
            if product.product_id in by_id:
                duplicates += 1
                existing = by_id[product.product_id]
                for key, value in product.attributes.items():
                    existing.attributes.setdefault(key, value)
                existing.effective_from = existing.effective_from or product.effective_from
                existing.effective_to = existing.effective_to or product.effective_to
                continue
            by_id[product.product_id] = product

    products = sorted(by_id.values(), key=lambda p: (SERIES_ORDER.index(p.series), p.monthly_fee_yuan or 0))
    stats = {
        "products": len(products),
        "duplicates": duplicates,
        **{series: sum(1 for p in products if p.series == series) for series in SERIES_ORDER},
    }
    return products, stats


def extract_fee_overrides(tables: list[HtmlTable]) -> dict[str, int]:
    """T14: explicit install-fee table (mostly terminal/device packages)."""
    result: dict[str, int] = {}
    for table in tables:
        id_idx = _find(table.header, "产品id")
        fee_idx = _find(table.header, "安装调测费")
        if id_idx is None or fee_idx is None:
            continue
        for row in table.rows:
            product_id = _cell(row, id_idx)
            fee = parse_yuan(_cell(row, fee_idx))
            if _ID_RE.match(product_id) and fee is not None:
                result[product_id] = fee
    return result


def extract_availability(tables: list[HtmlTable]) -> dict[str, tuple[str | None, str | None]]:
    """Tables with 类型/产品ID/产品名称/上线时间/下线时间."""
    result: dict[str, tuple[str | None, str | None]] = {}
    for table in tables:
        id_idx = _find(table.header, "产品id")
        from_idx = _find(table.header, "上线")
        to_idx = _find(table.header, "下线")
        if id_idx is None or (from_idx is None and to_idx is None):
            continue
        for row in table.rows:
            product_id = _cell(row, id_idx)
            if not _ID_RE.match(product_id):
                continue
            result[product_id] = (parse_date(_cell(row, from_idx)), parse_date(_cell(row, to_idx)))
    return result


def apply_overrides(
    products: list[Product],
    fees: dict[str, int],
    availability: dict[str, tuple[str | None, str | None]],
) -> None:
    for product in products:
        if product.product_id in fees and not parse_yuan(product.attributes.get("安装调测费", "")):
            product.attributes["安装调测费"] = f"{fees[product.product_id]}元"
        dates = availability.get(product.product_id)
        if dates:
            product.effective_from = product.effective_from or dates[0]
            product.effective_to = product.effective_to or dates[1]


def load_products(html_path: Path) -> tuple[list[Product], dict[str, int]]:
    tables = extract_tables(load_html(html_path))
    products, stats = extract_products(tables)
    apply_overrides(products, extract_fee_overrides(tables), extract_availability(tables))
    return products, stats
