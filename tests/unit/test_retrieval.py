from __future__ import annotations

from ragbot.index.bm25 import BM25Index
from ragbot.retrieve.enhanced import (
    BoostedRetriever,
    ExpandedRetriever,
    expand_queries,
    expand_query_text,
)
from ragbot.schemas import Chunk, SourceRef


def _chunk(chunk_id: str, kind: str, text: str) -> Chunk:
    return Chunk(chunk_id=chunk_id, kind=kind, text=text, source=SourceRef(document="test"))


def test_expand_query_text_adds_canonical_terms() -> None:
    text = expand_query_text("月租两百以内，含摄像头，安装费多少")
    assert "199元" in text
    assert "摄像头" in text
    assert "安装调测费" in text


def test_expand_query_text_keeps_original() -> None:
    assert expand_query_text("129元档送什么") == "129元档送什么"


def test_expand_queries_returns_variants_without_duplicates() -> None:
    variants = expand_queries("万兆宽带违约金")
    assert variants[0] == "万兆宽带违约金"
    assert "10000M" in variants
    assert any(variant.startswith("违约金") for variant in variants)
    assert len(variants) == len(set(variants))


def test_boosted_retriever_scales_rule_scores_for_rule_intent() -> None:
    chunks = [
        _chunk("rule:R-017", "rule", "规则编号：R-017 129元档 摄像头 智家权益"),
        _chunk("product:1", "product", "129元档 摄像头 产品 2000M"),
        _chunk("doc:2", "doc", "其他说明 宽带 500M"),
    ]
    index = BM25Index(chunks)
    query = "129元档摄像头能不能用"
    plain = {chunk.chunk_id: score for chunk, score in index.search(query, top_k=3)}
    boosted = {chunk.chunk_id: score for chunk, score in BoostedRetriever(index, rule_boost=2.0).search(query, top_k=3)}
    assert boosted["rule:R-017"] > plain["rule:R-017"] * 1.9
    assert boosted["product:1"] > 0


def test_expanded_retriever_uses_expansion_terms() -> None:
    index = BM25Index(
        [
            _chunk("product:1", "product", "联通云盘 2T 会员"),
            _chunk("product:2", "product", "宽带 500M 套餐"),
            _chunk("rule:1", "rule", "办理规则 证件"),
        ]
    )
    plain = index.search("网盘权益", top_k=2)
    expanded = ExpandedRetriever(index).search("网盘权益", top_k=2)
    assert plain == []
    assert expanded[0][0].chunk_id == "product:1"
