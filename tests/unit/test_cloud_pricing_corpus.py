"""Unit tests for corpus=cloud_pricing physical isolation & user-added kimi-k3.1-pro compatibility."""

from __future__ import annotations

import pytest

from ragbot.config import get_settings
from ragbot.ingest.cloud_pricing import build_cloud_pricing_chunks
from ragbot.retrieve import get_retriever
from ragbot.retrieve.cloud_pricing import expand_cloud_pricing_query
from ragbot.tools.pricing_tools import check_model_eligibility, estimate_monthly_api_cost


def test_corpus_paths_physically_isolated() -> None:
    """红线 1 校验：unicom_5g 与 cloud_pricing 的数据、分块、索引、评测路径完全物理隔离。"""
    settings = get_settings()
    unicom = settings.get_corpus_paths("unicom_5g")
    public = settings.get_corpus_paths("cloud_pricing")

    assert unicom.chunks_path != public.chunks_path
    assert unicom.index_path != public.index_path
    assert unicom.eval_path != public.eval_path
    assert "public" in public.root_dir.parts
    assert "public" not in unicom.root_dir.parts


def test_cloud_pricing_chunks_contain_zero_private_unicom_data() -> None:
    """公开版分块与索引中严禁混入任何联通 5G 私有语料字样，且完整收录 12 款模型与 8 条规则。"""
    paths = get_settings().get_corpus_paths("cloud_pricing")
    assert paths.models_path is not None and paths.rules_path is not None

    chunks = build_cloud_pricing_chunks(paths.models_path, paths.rules_path)
    assert sum(1 for c in chunks if c.kind == "model_pricing") >= 12
    assert sum(1 for c in chunks if c.kind == "pricing_rule") == 9  # 8 规则 + 1 全局范围概览

    forbidden_private_terms = ("联通", "全家福", "智家", "副宽", "安装调测费")
    for chunk in chunks:
        assert chunk.metadata.get("corpus") == "cloud_pricing"
        for term in forbidden_private_terms:
            assert term not in chunk.text, f"Private term '{term}' leaked into public chunk {chunk.chunk_id}"


def test_cloud_pricing_query_expansion_isolated_from_unicom() -> None:
    """公开版查询扩展不得注入联通专属词（如 '200' -> '199元 2000M' 或 '最便宜' -> '59元 500M'）。"""
    expanded = expand_cloud_pricing_query("每月 200M 输入最便宜的境内备案模型")
    assert "199元" not in expanded
    assert "500M" not in expanded
    assert "RULE-CN-FILING" in expanded


def test_cloud_pricing_retriever_hits_rules_and_kimi() -> None:
    """验证 cloud_pricing 独立 BM25 索引可命中百炼阶梯规则（PUB-11）与新增的 Kimi 规则。"""
    retriever = get_retriever("cloud_pricing")

    hits_ali = retriever.search("阿里云百炼的阶梯计价是只对超出的 Token 加价还是整次请求全量跳档？", top_k=5)
    assert any(chunk.metadata.get("rule_id") == "RULE-ALI-TIERED-ALL" for chunk, _ in hits_ali)

    hits_kimi = retriever.search("Kimi K3.1 Pro 的 Cache Write 5分钟和1小时怎么计费？", top_k=5)
    hit_ids = {chunk.metadata.get("rule_id") or chunk.metadata.get("model_id") for chunk, _ in hits_kimi}
    assert "RULE-KIMI-CACHE-WRITE" in hit_ids or "kimi-k3.1-pro" in hit_ids


def test_kimi_k3_1_pro_in_estimate_and_eligibility_tools() -> None:
    """验证用户新增的 kimi-k3.1-pro 在两个确定性工具中均可正常加载与计算，不报错。"""
    # 1. 常规算费 + 缓存命中：10M 输入（50% 命中 => 5M*2 + 5M*0.2 = 11.0）+ 2M 输出（2*10 = 20.0）= $31.0
    cost_std = estimate_monthly_api_cost(
        model_id="kimi-k3.1-pro",
        monthly_input_m_tokens=10,
        monthly_output_m_tokens=2,
        cache_hit_ratio=0.5,
    )
    assert cost_std["provider"] == "Moonshot Kimi"
    assert cost_std["currency"] == "USD"
    assert cost_std["total_monthly_cost"] == pytest.approx(31.0, abs=1e-2)

    # 2. Batch 异步折扣（batch_discount_rate=0.6）：无缓存 (10*2 + 2*10) * 0.6 = $24.0
    cost_batch = estimate_monthly_api_cost(
        model_id="kimi-k3.1-pro",
        monthly_input_m_tokens=10,
        monthly_output_m_tokens=2,
        use_batch_api=True,
    )
    assert cost_batch["total_monthly_cost"] == pytest.approx(24.0, abs=1e-2)

    # 3. Kimi 配置了 batch_stackable_with_cache=False，同时开启应由工具确定性拦截
    with pytest.raises(ValueError, match="不可叠加"):
        estimate_monthly_api_cost(
            model_id="kimi-k3.1-pro",
            monthly_input_m_tokens=10,
            monthly_output_m_tokens=2,
            cache_hit_ratio=0.5,
            use_batch_api=True,
        )

    # 4. 合规与技术筛选：1,048,576 上下文满足 1M 要求；china_filing_compliant=False 在要求境内备案时应被拦截
    elig_overseas = check_model_eligibility(require_china_filing=False, min_context_tokens=1_000_000)
    assert "kimi-k3.1-pro" in {m["model_id"] for m in elig_overseas["eligible_models"]}

    elig_china = check_model_eligibility(require_china_filing=True, min_context_tokens=1_000_000)
    assert "kimi-k3.1-pro" not in {m["model_id"] for m in elig_china["eligible_models"]}
    assert "kimi-k3.1-pro" in {m["model_id"] for m in elig_china["rejected_models"]}
