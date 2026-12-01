"""Turn structured records and the cleaned markdown into retrieval chunks."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ragbot.schemas import Chunk, Product, Promotion, Rule, SourceRef

DOCUMENT = "联通智家5G全家福_清洗版.md"
JUNK_MARKERS = ("确认收藏", "取消收藏", "知识评价", "发送短信", "AI文档助手", "分享推荐", "审批")
HEADING_RE = re.compile(r"^(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）)")

MAX_PRODUCT_CHARS = 3000
MAX_CHUNK_CHARS = 650
MIN_CHUNK_CHARS = 40


def _chunk_id(kind: str, text: str) -> str:
    return hashlib.sha1(f"{kind}\x1f{text}".encode("utf-8")).hexdigest()[:16]


def _chunk(kind: str, text: str, **kwargs) -> Chunk:
    text = text.strip()
    return Chunk(chunk_id=_chunk_id(kind, text), kind=kind, text=text, **kwargs)


def product_chunks(products: list[Product]) -> list[Chunk]:
    chunks: list[Chunk] = []
    for product in products:
        full_lines = [product.card_text()]
        for key, value in product.attributes.items():
            if value:
                full_lines.append(f"{key}：{value}")
        full = "\n".join(full_lines)[:MAX_PRODUCT_CHARS]
        source = product.source.model_copy()
        chunks.append(
            _chunk(
                "product",
                full,
                product_ids=[product.product_id],
                section=product.series_label,
                source=source,
                metadata={"name": product.name, "tier": product.monthly_fee_yuan},
            )
        )
        summary = product.card_text()
        chunks.append(
            _chunk(
                "product_summary",
                summary,
                product_ids=[product.product_id],
                section=product.series_label,
                source=source,
                metadata={"name": product.name, "tier": product.monthly_fee_yuan},
            )
        )
    return chunks


def promotion_chunks(promotions: list[Promotion]) -> list[Chunk]:
    return [
        _chunk(
            "promotion",
            promotion.card_text(),
            product_ids=[promotion.promotion_id],
            section=promotion.source.section,
            source=promotion.source.model_copy(),
            metadata={"name": promotion.name},
        )
        for promotion in promotions
    ]


def rule_chunks(rules: list[Rule]) -> list[Chunk]:
    return [
        _chunk(
            "rule",
            f"{rule.topic}\n{rule.text}\n原文：{rule.quote}",
            section=rule.section,
            source=SourceRef(document=DOCUMENT, section=rule.section),
            metadata={"rule_id": rule.rule_id, "tags": rule.tags},
        )
        for rule in rules
    ]


def _should_stop(line: str) -> bool:
    stripped = line.strip().lstrip("#").strip()
    return stripped in JUNK_MARKERS


def _is_heading(line: str) -> bool:
    compact = line.strip()
    if not compact or len(compact) > 60:
        return False
    if compact.endswith("。"):
        return False
    return bool(HEADING_RE.match(compact))


def doc_chunks(markdown: str, document: str = DOCUMENT) -> list[Chunk]:
    """Split prose into section-aware chunks, skipping recovered table rows."""
    lines = markdown.splitlines()
    top_section = ""
    sub_section = ""
    paragraphs: list[str] = []
    chunks: list[Chunk] = []
    seen: set[str] = set()

    def flush() -> None:
        nonlocal paragraphs
        if not paragraphs:
            return
        text = "\n".join(paragraphs).strip()
        paragraphs = []
        if len(text) < MIN_CHUNK_CHARS:
            return
        section = " / ".join(part for part in (top_section, sub_section) if part) or None
        if section:
            text = f"【{section}】\n{text}"
        if text in seen:
            return
        seen.add(text)
        chunks.append(
            _chunk(
                "doc",
                text,
                section=section,
                source=SourceRef(document=document, section=section),
                metadata={"source": "cleaned_markdown"},
            )
        )

    for raw in lines:
        line = raw.strip()
        if _should_stop(line):
            break
        if not line or line.startswith("|") or line.startswith("#"):
            continue
        if _is_heading(line):
            flush()
            if line.startswith("（"):
                sub_section = line
            else:
                top_section = line
                sub_section = ""
            continue
        paragraphs.append(line)
        if sum(len(p) + 1 for p in paragraphs) >= MAX_CHUNK_CHARS:
            flush()
    flush()
    return chunks


def build_chunks(products: list[Product], promotions: list[Promotion], rules: list[Rule], markdown: str) -> list[Chunk]:
    chunks = [
        *product_chunks(products),
        *promotion_chunks(promotions),
        *rule_chunks(rules),
        *doc_chunks(markdown),
    ]
    ids = [chunk.chunk_id for chunk in chunks]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate chunk_id produced; check chunk text uniqueness")
    return chunks


def load_markdown(path: Path) -> str:
    return path.read_text(encoding="utf-8")
