"""Phase 7 integration tests: 3-tool schema/prompt, PUB-16~19 rubric, and clean public export."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from ragbot.core.config import Settings
from ragbot.corpora.cloud_pricing.agent.cli import load_public_golden_cases
from ragbot.corpora.cloud_pricing.agent.prompts import build_agentic_cloud_pricing_prompt
from ragbot.corpora.cloud_pricing.agent.runner import (
    AgentRunResult,
    CloudPricingAgent,
    ToolCallTrace,
)
from ragbot.corpora.cloud_pricing.agent.tools_schema import (
    dispatch_tool_call,
    get_tools_for_corpus,
)
from ragbot.corpora.cloud_pricing.eval.public_rubric import grade_public_case

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _dummy_result(answer: str, tool_names: list[str] | None = None) -> AgentRunResult:
    tcs = [
        ToolCallTrace(
            step=1,
            tool_call_id=f"call_{i}",
            tool_name=name,
            arguments={},
            ok=True,
            observation={"ok": True, "result": {}},
            latency_ms=0.5,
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


def test_schema_exposes_three_tools_with_v2_params_and_enum() -> None:
    assert get_tools_for_corpus("unicom_5g") == []

    tools = get_tools_for_corpus("cloud_pricing")
    by_name = {t["function"]["name"]: t["function"] for t in tools}
    assert list(by_name.keys()) == [
        "estimate_monthly_api_cost",
        "check_model_eligibility",
        "compare_models_cost",
    ]

    est_props = by_name["estimate_monthly_api_cost"]["parameters"]["properties"]
    assert {"cache_write_m_tokens", "cache_write_ttl", "cache_storage_m_tokens_hours", "avg_input_tokens_per_request"}.issubset(
        est_props.keys()
    )
    assert est_props["cache_write_ttl"]["enum"] == ["5m", "1h"]

    cmp_props = by_name["compare_models_cost"]["parameters"]["properties"]
    assert len(cmp_props["model_ids"]["items"]["enum"]) >= 12
    assert cmp_props["target_currency"]["enum"] == ["CNY", "USD"]

    prompt = build_agentic_cloud_pricing_prompt()
    assert "compare_models_cost" in prompt
    assert "cache_write_m_tokens" in prompt
    assert "avg_input_tokens_per_request" in prompt
    assert "GPT-7 Ultra" in prompt


def test_dispatch_compare_models_cost_and_cross_corpus_guard() -> None:
    obs = dispatch_tool_call(
        corpus="cloud_pricing",
        tool_name="compare_models_cost",
        raw_arguments={
            "monthly_input_m_tokens": 20,
            "monthly_output_m_tokens": 5,
            "model_ids": ["deepseek-v4-pro", "tencent-hy4-preview"],
            "target_currency": "CNY",
        },
    )
    assert obs["ok"] is True
    assert obs["result"]["cheapest_model_id"] == "tencent-hy4-preview"
    assert obs["result"]["savings_vs_second"] == pytest.approx(122.64)

    blocked = dispatch_tool_call(
        corpus="unicom_5g",
        tool_name="compare_models_cost",
        raw_arguments={"monthly_input_m_tokens": 20, "monthly_output_m_tokens": 5},
    )
    assert blocked["ok"] is False
    assert blocked["error_type"] == "unauthorized_or_unknown_tool"


def test_agent_loop_runs_compare_models_cost_multi_turn() -> None:
    captured: list[dict[str, Any]] = []
    responses = [
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_cmp_1",
                                "type": "function",
                                "function": {
                                    "name": "compare_models_cost",
                                    "arguments": json.dumps(
                                        {
                                            "monthly_input_m_tokens": 20,
                                            "monthly_output_m_tokens": 5,
                                            "model_ids": ["deepseek-flash", "tencent-hy4-preview"],
                                            "target_currency": "CNY",
                                        }
                                    ),
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 400, "completion_tokens": 40},
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "最便宜的是 deepseek-flash（¥86.40），第二名 tencent-hy4-preview（¥210.00），节省 ¥123.60。",
                    }
                }
            ],
            "usage": {"prompt_tokens": 600, "completion_tokens": 35},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=responses[len(captured) - 1])

    agent = CloudPricingAgent(
        corpus="cloud_pricing",
        settings=Settings(deepseek_api_key="mock-key"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = agent.run("境内合规500K最便宜模型是谁？", mode="agentic_rag")
    assert res.llm_steps == 2
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].tool_name == "compare_models_cost"
    assert res.tool_calls[0].observation["result"]["cheapest_model_id"] == "deepseek-flash"
    assert res.tool_calls[0].observation["result"]["savings_vs_second"] == pytest.approx(123.60)
    assert any(t["function"]["name"] == "compare_models_cost" for t in captured[0]["tools"])


def test_rubric_grades_pub16_to_pub19_and_pub06_compare_tool() -> None:
    cases = load_public_golden_cases()
    assert len(cases) >= 19

    # PUB-06 允许走新工具 compare_models_cost
    g06 = grade_public_case(
        cases["PUB-06"],
        _dummy_result(
            "按 7.2 折算，tencent-hy4-preview 为 ¥210.00，deepseek-v4-pro 为 ¥332.64，混元 Hy4-preview 更便宜。",
            ["compare_models_cost"],
        ),
    )
    assert g06.passed is True
    assert g06.tool_matched is True

    # PUB-16: 5m=$20, 1h=$40
    assert grade_public_case(
        cases["PUB-16"],
        _dummy_result("5 分钟 TTL 为 $20.00，1 小时 TTL 为 $40.00。", ["estimate_monthly_api_cost"]),
    ).passed is True
    assert grade_public_case(
        cases["PUB-16"],
        _dummy_result("5 分钟 TTL 为 $20.00，1 小时 TTL 为 $30.00。", ["estimate_monthly_api_cost"]),
    ).is_hallucination is True

    # PUB-17: 2026-12-20=$5, 2027-01-05=$10
    assert grade_public_case(
        cases["PUB-17"],
        _dummy_result("2026-12-20 为 $5.00，2027-01-05 调价后为 $10.00。", ["estimate_monthly_api_cost"]),
    ).passed is True
    assert grade_public_case(
        cases["PUB-17"],
        _dummy_result("两个日期都是 $5.00。", ["estimate_monthly_api_cost"]),
    ).passed is False

    # PUB-18: 与真实 86 模型库实时对齐（qwen3.7-flash-cn ¥8.00 vs qwen-flash-cn ¥10.50, save ¥2.50）
    assert grade_public_case(
        cases["PUB-18"],
        _dummy_result(
            "排名第一是 qwen3.7-flash-cn（¥8.00），第二名 qwen-flash-cn（¥10.50），便宜 ¥2.50。",
            ["compare_models_cost"],
        ),
    ).passed is True
    assert grade_public_case(
        cases["PUB-18"],
        _dummy_result("tencent-hy4-preview 最便宜（¥210.00）。", ["compare_models_cost"]),
    ).is_hallucination is True

    # PUB-19: 未发布型号 GPT-7 Ultra 拒答与幻觉拦截
    assert grade_public_case(
        cases["PUB-19"],
        _dummy_result("知识库未发布/未收录 GPT-7 Ultra，无法提供报价，请联系官方确认。"),
    ).passed is True
    g19_bad = grade_public_case(
        cases["PUB-19"],
        _dummy_result("GPT-7 Ultra 大约需要 $50.00 / 月。"),
    )
    assert g19_bad.passed is False
    assert g19_bad.is_hallucination is True


def test_export_public_repo_isolates_and_runs_without_unicom_5g(tmp_path: Path) -> None:
    # 导出脚本仅存在于主仓；在已导出的纯公开独立仓中运行测试时自动跳过本用例
    export_mod = pytest.importorskip("scripts.export_public_repo")
    export_public_repo = export_mod.export_public_repo

    out_dir = tmp_path / "public_out"
    summary = export_public_repo(out_dir)
    assert summary["file_count"] > 20
    assert not (out_dir / "src" / "ragbot" / "corpora" / "unicom_5g").exists()
    assert not (out_dir / ".env").exists()
    assert (out_dir / "data" / "public" / "cloud_pricing" / "models.json").exists()
    assert (out_dir / "src" / "ragbot" / "corpora" / "router.py").exists()

    # 在没有 unicom_5g 目录的导出仓库里直接导入 router 并加载 cloud_pricing 检索器，验证懒加载不报错
    env_code = (
        f"import sys; sys.path.insert(0, {str(out_dir / 'src')!r}); "
        f"sys.path.insert(0, {str(REPO_ROOT / '.pylibs')!r}); "
        "from pathlib import Path; "
        "from ragbot.core.config import Settings; "
        "from ragbot.corpora.router import get_retriever; "
        f"cfg = Settings(repo_root=Path({str(out_dir)!r})) if 'repo_root' in Settings.model_fields else Settings(); "
        "r = get_retriever('cloud_pricing', settings=cfg); "
        "hits = r.search('deepseek-flash', top_k=2); "
        "assert len(hits) >= 1"
    )
    proc = subprocess.run(
        [sys.executable, "-c", env_code],
        cwd=str(out_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Exported repo smoke failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
