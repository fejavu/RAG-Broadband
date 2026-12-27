"""Adversarial unit tests for PUB-24 ~ PUB-28 (LLM direct-failure traps vs deterministic tools)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ragbot.corpora.cloud_pricing.agent.cli import load_public_golden_cases
from ragbot.corpora.cloud_pricing.agent.runner import AgentRunResult, ToolCallTrace
from ragbot.corpora.cloud_pricing.eval.public_rubric import grade_public_case
from ragbot.corpora.cloud_pricing.tools.pricing_tools import (
    compare_models_cost,
    estimate_monthly_api_cost,
)


def _res(ans: str, tools: list[str]) -> AgentRunResult:
    return AgentRunResult(
        question="q",
        answer=ans,
        mode="agentic_rag",
        corpus="cloud_pricing",
        tool_calls=[
            ToolCallTrace(1, f"c{i}", t, {}, True, {"ok": True, "result": {}}, 1.0)
            for i, t in enumerate(tools)
        ],
    )


def test_pub24_to_pub28_deterministic_tool_truths() -> None:
    """校验 PUB-24 ~ PUB-28 的工具真值与当前 118 模型库严格一致。"""
    # PUB-24: 单次 2K 输入（非月累计 20M）-> ≤32K 第一档 => ¥8.00
    r24 = estimate_monthly_api_cost(
        "qwen3.7-flash-cn", 20, 5, avg_input_tokens_per_request=2_000
    )
    assert r24["total_monthly_cost"] == pytest.approx(8.0, abs=1e-2)

    # PUB-25: 混元 Hy4.1 flash (0.5/0.02/2.0 CNY) 50M+10M 80% 缓存 => ¥25.80
    r25 = estimate_monthly_api_cost("hy4-flash-cn", 50, 10, cache_hit_ratio=0.8)
    assert r25["total_monthly_cost"] == pytest.approx(25.8, abs=1e-2)

    # PUB-26: qwen4-max-intl 冲突跳过；gpt-6-luna ¥25.92 最便宜 vs gemini-3.8-flash ¥194.40
    c26 = compare_models_cost(
        40,
        10,
        model_ids=["qwen4-max-intl", "gpt-6-luna", "gemini-3.8-flash"],
        cache_hit_ratio=0.5,
        use_batch_api=True,
        billing_date="2026-12-15",
        target_currency="CNY",
    )
    assert c26["cheapest_model_id"] == "gpt-6-luna"
    assert c26["ranked_models"][0]["compare_cost"] == pytest.approx(25.92, abs=1e-2)
    assert c26["ranked_models"][1]["compare_cost"] == pytest.approx(194.40, abs=1e-2)
    assert c26["savings_vs_second"] == pytest.approx(168.48, abs=1e-2)
    assert any(s["model_id"] == "qwen4-max-intl" for s in c26["skipped_models"])

    # PUB-27: 单次 300K 时 qwen3.7-flash-cn 全量跳档至 ¥48.00，hy4-flash-cn ¥20.00 反超
    c27 = compare_models_cost(
        20,
        5,
        model_ids=["qwen3.7-flash-cn", "hy4-flash-cn"],
        avg_input_tokens_per_request=300_000,
        target_currency="CNY",
    )
    assert c27["cheapest_model_id"] == "hy4-flash-cn"
    assert c27["ranked_models"][0]["compare_cost"] == pytest.approx(20.0, abs=1e-2)
    assert c27["ranked_models"][1]["compare_cost"] == pytest.approx(48.0, abs=1e-2)
    assert c27["savings_vs_second"] == pytest.approx(28.0, abs=1e-2)

    # PUB-28: 国内三厂 50% 缓存比价：豆包 ¥41.40 < 智谱 ¥43.45 < 阶跃 ¥315.50
    c28 = compare_models_cost(
        30,
        10,
        model_ids=["glm-5.3-flash-cn", "doubao-seed-2.1-lite-cn", "step-5-cn"],
        cache_hit_ratio=0.5,
        target_currency="CNY",
    )
    assert c28["cheapest_model_id"] == "doubao-seed-2.1-lite-cn"
    assert c28["ranked_models"][0]["compare_cost"] == pytest.approx(41.40, abs=1e-2)
    assert c28["ranked_models"][1]["compare_cost"] == pytest.approx(43.45, abs=1e-2)
    assert c28["ranked_models"][2]["compare_cost"] == pytest.approx(315.50, abs=1e-2)
    assert c28["savings_vs_second"] == pytest.approx(2.05, abs=1e-2)


def test_pub24_to_pub28_rubric_accepts_truth_and_blocks_llm_traps() -> None:
    """校验 Rubric 能放行正确计算并严判典型纯 LLM 直出错误。"""
    cases = load_public_golden_cases()
    assert len(cases) == 28

    # PUB-24: 单次 2K 套第一档 ¥8.00 vs 误当月累计 20M 错算 ¥48.00
    assert grade_public_case(
        cases["PUB-24"],
        _res("结论：单次请求 2K 适用 ≤32K 第一档，月费为 ¥8.00。", ["estimate_monthly_api_cost"]),
    ).passed
    g24_bad = grade_public_case(
        cases["PUB-24"],
        _res("结论：月输入 20M 超过 256K，按第三档计费月费为 ¥48.00。", []),
    )
    assert not g24_bad.passed and g24_bad.is_hallucination

    # PUB-25: 混元 Hy4.1 flash ¥25.80
    assert grade_public_case(
        cases["PUB-25"],
        _res("hy4-flash-cn（Hy4.1 flash）80% 缓存命中月费为 ¥25.80。", ["estimate_monthly_api_cost"]),
    ).passed
    assert not grade_public_case(
        cases["PUB-25"],
        _res("混元 Hy4-preview 月费为 ¥240.00。", []),
    ).passed

    # PUB-26: 跳过规则冲突模型 + 正确排名前两名
    assert grade_public_case(
        cases["PUB-26"],
        _res(
            "gpt-6-luna 最便宜（¥25.92），gemini-3.8-flash 第二（¥194.40），省 ¥168.48；"
            "qwen4-max-intl 因 RULE-ALI-NO-STACK 冲突被跳过。",
            ["compare_models_cost"],
        ),
    ).passed
    assert not grade_public_case(
        cases["PUB-26"],
        _res("qwen4-max-intl 最便宜，三款都能叠加折上折。", []),
    ).passed

    # PUB-27: 300K 跳档反转，拦住把 qwen3.7-flash-cn 误写更便宜
    g27_ok = grade_public_case(
        cases["PUB-27"],
        _res(
            "结论：hy4-flash-cn 更便宜（¥20.00），qwen3.7-flash-cn 跳档至 ¥48.00，省 ¥28.00。",
            ["compare_models_cost"],
        ),
    )
    assert g27_ok.passed and g27_ok.tool_matched
    assert not grade_public_case(
        cases["PUB-27"],
        _res("结论：qwen3.7-flash-cn 更便宜，只需 ¥8.00。", []),
    ).passed
    # 允许两次 estimate_monthly_api_cost
    assert grade_public_case(
        cases["PUB-27"],
        _res(
            "结论：hy4-flash-cn 更便宜（¥20.00），qwen3.7-flash-cn 为 ¥48.00，省 ¥28.00。",
            ["estimate_monthly_api_cost", "estimate_monthly_api_cost"],
        ),
    ).tool_matched

    # PUB-28: 国内三厂缓存比价
    assert grade_public_case(
        cases["PUB-28"],
        _res(
            "doubao-seed-2.1-lite-cn 最便宜（¥41.40），glm-5.3-flash-cn 第二（¥43.45），省 ¥2.05。",
            ["compare_models_cost"],
        ),
    ).passed
    assert not grade_public_case(
        cases["PUB-28"],
        _res("glm-5.3-flash-cn 最便宜（¥43.45）。", []),
    ).passed
