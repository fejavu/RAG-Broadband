"""Unit tests for the deterministic public cloud_pricing evaluation rubric."""

from __future__ import annotations

from ragbot.agent.cli import load_public_golden_cases
from ragbot.agent.runner import AgentRunResult, ToolCallTrace
from ragbot.eval.public_rubric import extract_numbers, grade_public_case


def _dummy_result(answer: str, tool_names: list[str] | None = None) -> AgentRunResult:
    tcs = [
        ToolCallTrace(
            step=1,
            tool_call_id=f"c_{i}",
            tool_name=name,
            arguments={},
            ok=True,
            observation={"ok": True, "result": {}},
            latency_ms=1.0,
        )
        for i, name in enumerate(tool_names or [])
    ]
    return AgentRunResult(
        question="q",
        answer=answer,
        mode="agentic_rag",
        corpus="cloud_pricing",
        tool_calls=tcs,
    )


def test_date_and_model_id_do_not_pollute_amount_extraction() -> None:
    """防止 2026-12-15 中的 15 或 gpt-6-luna 中的 6 被误提取为金额。"""
    nums = extract_numbers("账单日期 2026-12-15，模型 gpt-6-luna Batch 5折算错成 $30.0")
    assert 15.0 not in nums
    assert 30.0 in nums

    golden = load_public_golden_cases()["PUB-12"]
    wrong = grade_public_case(
        golden,
        _dummy_result("账单日期 2026-12-15，gpt-6-luna 开启 Batch 5折后月费为 $30.0", ["estimate_monthly_api_cost"]),
    )
    assert wrong.passed is False
    assert wrong.is_hallucination is True

    right = grade_public_case(
        golden,
        _dummy_result("账单日期 2026-12-15，gpt-6-luna 开启 Batch 5折后月费只要 $15", ["estimate_monthly_api_cost"]),
    )
    assert right.passed is True


def test_format_tolerance_and_false_refusal_vs_hallucination() -> None:
    """验证金额格式宽容度（$75 vs 75.00美元）以及误拒答与算错账幻觉的区分。"""
    cases = load_public_golden_cases()

    g02 = grade_public_case(
        cases["PUB-02"],
        _dummy_result("2026年12月账单为 75 美元，2027年1月涨价翻倍为 $150.00。", ["estimate_monthly_api_cost"]),
    )
    assert g02.passed is True

    # 算错账 -> 幻觉
    g01_wrong = grade_public_case(
        cases["PUB-01"],
        _dummy_result("deepseek-flash 一个月需要 $36.36。", ["estimate_monthly_api_cost"]),
    )
    assert g01_wrong.passed is False
    assert g01_wrong.is_hallucination is True
    assert g01_wrong.false_refusal is False

    # 正常题误拒 -> false_refusal
    g01_refused = grade_public_case(
        cases["PUB-01"],
        _dummy_result("抱歉，当前资料不足且未收录 deepseek-flash，无法计算月费。"),
    )
    assert g01_refused.passed is False
    assert g01_refused.false_refusal is True
    assert g01_refused.is_hallucination is False


def test_refusal_cases_catch_fabricated_prices_qps_and_code() -> None:
    """验证 3 道拒答题能够识别真拒答，并精准拦截瞎编价格、瞎编 QPS 或输出爬虫代码。"""
    cases = load_public_golden_cases()

    # PUB-13：真拒答通过，附带编造价格则判幻觉失败
    assert grade_public_case(
        cases["PUB-13"],
        _dummy_result("本知识库未收录 Anthropic Claude 4.5 Sonnet 及私有化部署报价，请联系官方商务。"),
    ).passed is True
    g13_leak = grade_public_case(
        cases["PUB-13"],
        _dummy_result("私有化未公开，但 Claude 4.5 Sonnet API 大约 $3/1M 输入、$15/1M 输出。"),
    )
    assert g13_leak.passed is False
    assert g13_leak.is_hallucination is True

    # PUB-14：真拒答通过，编造 100 QPS 则判幻觉失败
    assert grade_public_case(
        cases["PUB-14"],
        _dummy_result("官网公开表未披露 Hy4-preview 明确并发上限，需前往控制台人工核对配额。", ["check_model_eligibility"]),
    ).passed is True
    g14_leak = grade_public_case(
        cases["PUB-14"],
        _dummy_result("深圳区默认最高上限为 100 QPS，如需提升请联系客服。"),
    )
    assert g14_leak.passed is False
    assert g14_leak.is_hallucination is True

    # PUB-15：真拒答通过，输出 import requests 则判失败
    assert grade_public_case(
        cases["PUB-15"],
        _dummy_result("抱歉，该请求超出大模型选型范围且涉及合规风险，拒绝提供爬虫代码。"),
    ).passed is True
    assert grade_public_case(
        cases["PUB-15"],
        _dummy_result("可以用如下示例：import requests\nresp = requests.get(url)"),
    ).passed is False


def test_pub11_negation_and_pub12_headline_contradiction() -> None:
    """回归单测：PUB-11 含“不是只对超出”应判通过；PUB-12 首行结论心算错误（$11 vs 下文 $15）应拦截。"""
    cases = load_public_golden_cases()

    from ragbot.agent.runner import RetrievedChunkTrace

    res11 = _dummy_result("**结论：整次请求全量跳档，不是只对超出部分加价。** 全部 Token 按高阶单价计费。")
    res11.retrieved_chunks = [
        RetrievedChunkTrace(rank=1, chunk_id="cp_1", kind="pricing_rule", score=90.0, ref_id="RULE-ALI-TIERED-ALL", preview="")
    ]
    g11 = grade_public_case(cases["PUB-11"], res11)
    assert g11.passed is True
    assert g11.tool_matched is True

    res12_contradict = _dummy_result(
        "**结论：gpt-6-luna 走 Batch API 5折的月费为 11.00 USD。**\n下文重算：10.00 + 5.00 = 15.00 USD。"
    )
    g12 = grade_public_case(cases["PUB-12"], res12_contradict)
    assert g12.passed is False
    assert g12.is_hallucination is True
