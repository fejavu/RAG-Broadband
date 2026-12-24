"""公开语料（corpus=cloud_pricing）专用检索器。

为什么不复用 unicom_5g 的 EXPANSIONS？
- ``ragbot.corpora.unicom_5g.retrieve`` 面向联通 5G 家宽语料（如 "两百" -> "199元 2000M"）；
- 若混入 cloud_pricing，查询 "200M 输入最便宜的模型" 会污染 BM25 词项。
检索路由在 ``ragbot.corpora.router``。
"""

from __future__ import annotations

from ragbot.core.bm25 import BM25Index
from ragbot.core.schemas import Chunk

# 大模型 API 定价与合规领域专属中英同义扩展表（与联通家宽词表完全物理隔离）
CLOUD_PRICING_EXPANSIONS: dict[str, list[str]] = {
    "错峰": ["错峰折扣", "非高峰", "RULE-DS-OFFPEAK", "DeepSeek"],
    "非高峰": ["错峰折扣", "RULE-DS-OFFPEAK", "50%"],
    "备案": ["境内备案", "合规", "RULE-CN-FILING"],
    "大陆": ["中国大陆", "境内备案", "RULE-CN-FILING"],
    "境内": ["境内备案", "合规", "RULE-CN-FILING"],
    "缓存": ["缓存", "cache_hit", "显式缓存"],
    "叠加": ["不可叠加", "二选一", "RULE-ALI-NO-STACK"],
    "阶梯": ["阶梯计价", "全量跳档", "RULE-ALI-TIERED-ALL"],
    "跳档": ["阶梯计价", "全量跳档", "RULE-ALI-TIERED-ALL"],
    "驻留": ["数据驻留", "Data Residency", "RULE-OAI-RESIDENCY"],
    "欧洲": ["数据驻留", "Data Residency", "RULE-OAI-RESIDENCY"],
    "实时": ["实时对话", "24小时异步", "RULE-OAI-BATCH-SLA"],
    "并发": ["并发上限", "max_concurrency"],
    "qps": ["并发上限", "max_concurrency"],
    "汇率": ["跨币种", "7.2", "CNY", "USD"],
    "人民币": ["7.2", "CNY", "腾讯混元"],
    "2027": ["2027-01-01", "定时调价", "RULE-GEM-2027-HIKE"],
    "混元": ["腾讯混元", "Tencent Cloud ADP", "tencent-hy3", "tencent-hy4-preview"],
    "百炼": ["阿里云百炼", "Alibaba Cloud Bailian", "qwen4-max-intl", "qwen3.8-max-intl"],
    "千问": ["通义千问", "Alibaba Cloud Bailian", "qwen4-max-intl"],
}

CLOUD_RULE_HINTS = ("规则", "能不能", "可行", "是否", "叠加", "阶梯", "跳档", "备案", "合规", "实时", "驻留")


def expand_cloud_pricing_query(query: str) -> str:
    """对 cloud_pricing 查询附加领域同义词，不改变原始问题文本。"""
    lowered = query.lower()
    additions: list[str] = []
    for trigger, hints in CLOUD_PRICING_EXPANSIONS.items():
        if trigger in lowered:
            additions.extend(hints)
    deduped = list(dict.fromkeys(additions))
    return query if not deduped else f"{query} {' '.join(deduped)}"


class CloudPricingRetriever:
    """面向大模型定价与合规语料的独立 BM25 检索器（支持规则意图微调加权）。"""

    def __init__(self, index: BM25Index, rule_boost: float = 1.2) -> None:
        self.index = index
        self.rule_boost = rule_boost

    def search(self, query: str, top_k: int = 8, kinds: set[str] | None = None) -> list[tuple[Chunk, float]]:
        expanded = expand_cloud_pricing_query(query)
        hits = self.index.search(expanded, top_k=max(top_k * 2, 12), kinds=kinds)
        rule_intent = any(hint in query for hint in CLOUD_RULE_HINTS)
        adjusted: list[tuple[Chunk, float]] = []
        for chunk, score in hits:
            if rule_intent and chunk.kind == "pricing_rule":
                score *= self.rule_boost
            adjusted.append((chunk, score))
        adjusted.sort(key=lambda item: item[1], reverse=True)
        return adjusted[:top_k]
