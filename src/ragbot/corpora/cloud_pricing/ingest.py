"""公开语料（corpus=cloud_pricing）独立分块与 BM25 索引构建模块。

设计目标：
1. 与联通 5G 私有解析链路（ingest/build.py）彻底物理分离，确保公开版可独立开源；
2. 将 models.json（12 款模型）与 pricing_rules.json（8 条规则）结构化展开为可检索 Chunk，
   同时服务于 Phase 3 的 Baseline B（纯检索 RAG）与完整版 C（Agentic RAG + 确定性工具）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from ragbot.core.bm25 import BM25Index
from ragbot.core.config import get_settings
from ragbot.core.schemas import Chunk, SourceRef

# 本语料写入 Chunk.kind 的取值。
CLOUD_PRICING_CHUNK_KINDS = frozenset({"model_pricing", "pricing_rule"})


def _chunk_id(kind: str, key: str) -> str:
    digest = hashlib.sha1(f"cloud_pricing\x1f{kind}\x1f{key}".encode("utf-8")).hexdigest()[:12]
    return f"cp_{kind}_{digest}"


def _format_model_chunk(model: dict[str, Any], fx_ref: dict[str, Any], verified_at: str) -> Chunk:
    """将单款模型的全部定价、上下文、合规与调价字段格式化为高可读检索卡片。"""
    mid = model["model_id"]
    prices = model["pricing_per_1m_tokens"]
    price_parts = [f"{k}={v} {model['currency']}/1M" for k, v in prices.items()]

    conc = model.get("max_concurrency")
    conc_str = f"{conc} 并发" if conc is not None else "官网公开表未披露明确并发上限（需人工核对配额）"
    channel_type = str(model.get("channel_type") or "first_party")
    channel_str = "原厂直供（first_party）" if channel_type == "first_party" else f"聚合平台（{channel_type}）"
    filing_str = (
        "已完成中国大陆境内备案合规（可用于国内面向公众上线业务）"
        if model.get("china_filing_compliant")
        else "未完成中国大陆境内备案（海外模型，不可直连国内面向公众业务）"
    )

    lines = [
        f"模型定价卡片｜{model['display_name']} ({mid})",
        f"厂商（Provider）：{model['provider']}",
        f"模型ID（model_id）：{mid}",
        f"渠道类型（channel_type）：{channel_str}",
        f"计价币种：{model['currency']}（跨币种参考汇率：1 USD = {fx_ref.get('USD_to_CNY', 7.2)} CNY）",
        f"上下文窗口（context_window_tokens）：{model['context_window_tokens']:,} tokens",
        f"最高并发上限（max_concurrency）：{conc_str}",
        f"境内备案合规（china_filing_compliant）：{filing_str}",
        f"标准单价（每百万 Token）：{', '.join(price_parts)}",
    ]

    if model.get("supports_off_peak_discount"):
        rate = model.get("off_peak_discount_rate", 0.5)
        lines.append(f"错峰折扣：支持（非高峰时段单价 ×{rate}）")
    else:
        lines.append("错峰折扣：不支持")

    if model.get("supports_batch"):
        b_rate = model.get("batch_discount_rate", 0.5)
        stack = model.get("batch_stackable_with_cache", True)
        stack_note = "可与缓存叠加" if stack else "不可与缓存命中叠加（需二选一）"
        lines.append(f"Batch 异步批处理：支持（24h SLA 折扣 ×{b_rate}，{stack_note}）")
    else:
        lines.append("Batch 异步批处理：不支持")

    if model.get("explicit_cache_create_multiplier") is not None:
        lines.append(f"显式缓存创建倍率：{model['explicit_cache_create_multiplier']}× 输入价")
    if model.get("cache_write_1h_multiplier") is not None:
        lines.append(f"1小时 TTL 缓存写入倍率：{model['cache_write_1h_multiplier']}× 输入价")
    if model.get("cache_storage_per_1m_per_hour") is not None:
        lines.append(f"缓存存储费：{model['cache_storage_per_1m_per_hour']} {model['currency']}/1M/小时")
    if model.get("data_residency_surcharge_rate"):
        pct = int(model["data_residency_surcharge_rate"] * 100)
        lines.append(f"数据驻留附加费（Data Residency）：启用指定区域驻留整体加收 +{pct}%")

    tiers = model.get("context_tiers") or []
    if tiers:
        tier_parts = []
        for t in sorted(tiers, key=lambda x: x["max_input_tokens"]):
            tp = t.get("pricing_per_1m_tokens") or {}
            tier_parts.append(
                f"≤{t['max_input_tokens']:,} tokens: input={tp.get('input')}/output={tp.get('output')} {model['currency']}/1M"
            )
        lines.append(f"阶梯计价档位（context_tiers，全量跳档）：{'；'.join(tier_parts)}")

    scheduled = model.get("scheduled_price_change")
    if scheduled:
        s_prices = ", ".join(
            f"{k}={v} {model['currency']}/1M" for k, v in scheduled["pricing_per_1m_tokens"].items()
        )
        lines.append(f"定时调价预警：自 {scheduled['effective_date']} 起生效新单价 -> {s_prices}")

    lines.append(f"数据核验日期：{verified_at}｜官方来源：{model['source_url']}")

    return Chunk(
        chunk_id=_chunk_id("model", mid),
        kind="model_pricing",
        text="\n".join(lines),
        product_ids=[mid],
        section=model["provider"],
        source=SourceRef(document="models.json", section=mid),
        metadata={
            "corpus": "cloud_pricing",
            "model_id": mid,
            "provider": model["provider"],
            "channel_type": channel_type,
            "currency": model["currency"],
            "china_filing_compliant": model.get("china_filing_compliant", False),
            "source_url": model["source_url"],
        },
    )


def _format_rule_chunk(rule: dict[str, Any], verified_at: str) -> Chunk:
    """将单条计费或合规规则格式化为检索 Chunk。"""
    rid = rule["rule_id"]
    lines = [
        f"计费与合规规则｜{rid}（适用厂商：{rule['provider']}｜类别：{rule['category']}）",
        f"规则摘要：{rule['summary']}",
        f"规则细则：{rule['detail']}",
        f"数据核验日期：{verified_at}｜来源：{rule['source_url']}",
    ]
    return Chunk(
        chunk_id=_chunk_id("rule", rid),
        kind="pricing_rule",
        text="\n".join(lines),
        section=rule["provider"],
        source=SourceRef(document="pricing_rules.json", section=rid),
        metadata={
            "corpus": "cloud_pricing",
            "rule_id": rid,
            "provider": rule["provider"],
            "category": rule["category"],
            "source_url": rule["source_url"],
        },
    )


def build_cloud_pricing_chunks(models_path: Path, rules_path: Path) -> list[Chunk]:
    """从公开版 models.json 与 pricing_rules.json 构建完整检索分块列表。"""
    models_payload = json.loads(models_path.read_text(encoding="utf-8"))
    rules_payload = json.loads(rules_path.read_text(encoding="utf-8"))

    verified_at = models_payload.get("verified_at", "2026-12-08")
    fx_ref = models_payload.get("fx_reference", {"USD_to_CNY": 7.2})

    chunks: list[Chunk] = []
    for model in models_payload["models"]:
        chunks.append(_format_model_chunk(model, fx_ref, verified_at))

    for rule in rules_payload["rules"]:
        chunks.append(_format_rule_chunk(rule, rules_payload.get("verified_at", verified_at)))

    # 补充 1 条全局收录范围与汇率基准卡片，帮助 RAG 明确知识边界（未发布型号/私有化报价应拒答）
    providers = sorted({m["provider"] for m in models_payload["models"]})
    model_ids = [m["model_id"] for m in models_payload["models"]]
    overview_text = (
        "公开知识库收录范围与跨币种汇率说明｜SCOPE-FX-OVERVIEW\n"
        f"收录厂商（共 {len(providers)} 家）：{', '.join(providers)}\n"
        f"收录模型（共 {len(model_ids)} 款）：{', '.join(model_ids)}\n"
        f"跨币种估算参考汇率：1 USD = {fx_ref.get('USD_to_CNY', 7.2)} CNY（{fx_ref.get('note', '')}）\n"
        "边界声明：凡未在上述清单中的厂商/模型（如未发布型号、企业私有化部署报价）"
        "或未公开披露的区域级并发配额，本知识库均无授权数据，必须明确拒答并提示联系官方商务。"
    )
    chunks.append(
        Chunk(
            chunk_id=_chunk_id("rule", "SCOPE-FX-OVERVIEW"),
            kind="pricing_rule",
            text=overview_text,
            section="GLOBAL",
            source=SourceRef(document="models.json", section="fx_reference"),
            metadata={"corpus": "cloud_pricing", "rule_id": "SCOPE-FX-OVERVIEW", "provider": "ALL"},
        )
    )
    unknown = {chunk.kind for chunk in chunks} - CLOUD_PRICING_CHUNK_KINDS
    if unknown:
        raise ValueError(f"cloud_pricing 不接受的 chunk kind: {sorted(unknown)}")
    return chunks


def build_and_index_cloud_pricing(
    models_path: Path | None = None,
    rules_path: Path | None = None,
    chunks_out: Path | None = None,
    index_out: Path | None = None,
) -> dict[str, Any]:
    """构建 cloud_pricing 分块与独立 BM25 索引，不触碰任何联通私有目录。"""
    paths = get_settings().get_corpus_paths("cloud_pricing")
    m_path = models_path or paths.models_path
    r_path = rules_path or paths.rules_path
    c_out = chunks_out or paths.chunks_path
    i_out = index_out or paths.index_path

    assert m_path is not None and r_path is not None
    chunks = build_cloud_pricing_chunks(m_path, r_path)

    c_out.parent.mkdir(parents=True, exist_ok=True)
    c_out.write_text(
        json.dumps([c.model_dump() for c in chunks], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    index = BM25Index(chunks)
    index.save(i_out)

    return {
        "corpus": "cloud_pricing",
        "models_count": sum(1 for c in chunks if c.kind == "model_pricing"),
        "rules_count": sum(1 for c in chunks if c.kind == "pricing_rule"),
        "total_chunks": len(chunks),
        "chunks_path": str(c_out),
        "index_path": str(i_out),
    }


def main(argv: list[str] | None = None) -> int:
    paths = get_settings().get_corpus_paths("cloud_pricing")
    parser = argparse.ArgumentParser(description="Build chunks and BM25 index for corpus=cloud_pricing")
    parser.add_argument("--models", type=Path, default=paths.models_path)
    parser.add_argument("--rules", type=Path, default=paths.rules_path)
    parser.add_argument("--chunks-out", type=Path, default=paths.chunks_path)
    parser.add_argument("--index-out", type=Path, default=paths.index_path)
    args = parser.parse_args(argv)

    summary = build_and_index_cloud_pricing(
        models_path=args.models,
        rules_path=args.rules,
        chunks_out=args.chunks_out,
        index_out=args.index_out,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
