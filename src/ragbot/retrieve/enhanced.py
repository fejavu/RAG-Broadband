"""Query expansion and multi-query fusion on top of BM25."""

from __future__ import annotations

from ragbot.index.bm25 import BM25Index
from ragbot.schemas import Chunk

# Curated consumer-to-canonical expansions. Each trigger appends retrieval
# hints without changing the user's wording.
EXPANSIONS: dict[str, list[str]] = {
    "两百": ["199元", "2000M"],
    "200以内": ["199元", "2000M"],
    "最便宜": ["59元", "100分钟", "50GB", "500M"],
    "网盘": ["联通云盘", "2T云盘"],
    "摄像头": ["摄像头", "云回看", "智家权益"],
    "安装费": ["安装调测费"],
    "千兆": ["1000M"],
    "万兆": ["10000M"],
    "副卡": ["副卡", "12元"],
    "全享版": ["全享版", "电子券"],
    "生态版": ["生态版", "生态权益"],
    "终端版": ["终端版", "终端权益"],
    "组网": ["组网", "WiFi6", "FTTR"],
    "首月": ["首月", "按天计费"],
    "结转": ["结转", "次月底"],
    "会员": ["会员月卡", "权益礼包"],
    "违约": ["违约金", "已发券金额"],
}

MAX_VARIANTS = 6


def expand_queries(query: str) -> list[str]:
    variants = [query]
    for trigger, additions in EXPANSIONS.items():
        if trigger in query:
            variants.append(" ".join(additions))
    # De-duplicate while preserving order and cap the fan-out.
    deduped: list[str] = []
    for variant in variants:
        if variant not in deduped:
            deduped.append(variant)
    return deduped[:MAX_VARIANTS]


def expand_query_text(query: str) -> str:
    additions: list[str] = []
    for trigger, hints in EXPANSIONS.items():
        if trigger in query:
            additions.extend(hints)
    deduped = list(dict.fromkeys(additions))
    return query if not deduped else f"{query} {' '.join(deduped)}"


class ExpandedRetriever:
    """Append curated canonical terms to the query, then run one BM25 search."""

    def __init__(self, index: BM25Index) -> None:
        self.index = index

    def search(self, query: str, top_k: int = 10, kinds: set[str] | None = None) -> list[tuple[Chunk, float]]:
        return self.index.search(expand_query_text(query), top_k=top_k, kinds=kinds)


RULE_HINTS = ("规则", "能不能", "可以", "怎么", "如何", "违约", "结转", "退订", "变更", "首月", "封顶", "限制", "条件", "是否")
PROMO_HINTS = ("优惠", "活动", "减免", "促销", "券", "赠送")


class BoostedRetriever:
    """Expanded retrieval with intent-aware boosts for rules and promotions."""

    def __init__(self, index: BM25Index, rule_boost: float = 1.25, promo_boost: float = 1.15) -> None:
        self.index = index
        self.rule_boost = rule_boost
        self.promo_boost = promo_boost

    def search(self, query: str, top_k: int = 10, kinds: set[str] | None = None) -> list[tuple[Chunk, float]]:
        hits = self.index.search(expand_query_text(query), top_k=top_k * 2, kinds=kinds)
        rule_intent = any(hint in query for hint in RULE_HINTS)
        promo_intent = any(hint in query for hint in PROMO_HINTS)
        adjusted: list[tuple[Chunk, float]] = []
        for chunk, score in hits:
            if rule_intent and chunk.kind == "rule":
                score *= self.rule_boost
            elif promo_intent and chunk.kind == "promotion":
                score *= self.promo_boost
            adjusted.append((chunk, score))
        adjusted.sort(key=lambda item: item[1], reverse=True)
        return adjusted[:top_k]


class MultiQueryRetriever:
    """Fuse BM25 rankings from the original query and its expansions with RRF."""

    def __init__(self, index: BM25Index, rrf_k: int = 60) -> None:
        self.index = index
        self.rrf_k = rrf_k
        self._by_id = {chunk.chunk_id: chunk for chunk in index.chunks}

    def search(self, query: str, top_k: int = 10, kinds: set[str] | None = None) -> list[tuple[Chunk, float]]:
        fused: dict[str, float] = {}
        for variant in expand_queries(query):
            for rank, (chunk, _score) in enumerate(self.index.search(variant, top_k=top_k * 2, kinds=kinds), start=1):
                fused[chunk.chunk_id] = fused.get(chunk.chunk_id, 0.0) + 1.0 / (self.rrf_k + rank)
        ranked = sorted(fused.items(), key=lambda item: item[1], reverse=True)[:top_k]
        return [(self._by_id[chunk_id], score) for chunk_id, score in ranked]
