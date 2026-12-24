"""Offline unit tests for Function Calling schemas, corpus tool isolation, and Agent loop."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from ragbot.agent.prompts import build_agentic_cloud_pricing_prompt
from ragbot.agent.runner import CloudPricingAgent
from ragbot.agent.tools_schema import (
    dispatch_tool_call,
    get_registered_model_ids,
    get_tools_for_corpus,
)
from ragbot.config import REPO_ROOT, Settings


def test_tools_isolated_by_corpus_and_has_12_model_enum() -> None:
    """约束 1 & 2：工具按 corpus 严格隔离，且 cloud_pricing 的 model_id enum 包含全部 12 款模型。"""
    assert get_tools_for_corpus("unicom_5g") == []

    cp_tools = get_tools_for_corpus("cloud_pricing")
    tool_names = [t["function"]["name"] for t in cp_tools]
    assert tool_names == [
        "estimate_monthly_api_cost",
        "check_model_eligibility",
        "compare_models_cost",
    ]

    enum_ids = cp_tools[0]["function"]["parameters"]["properties"]["model_id"]["enum"]
    assert len(enum_ids) >= 12
    assert "deepseek-flash" in enum_ids
    assert "qwen4-max-intl" in enum_ids
    assert "kimi-k3.1-pro" in enum_ids

    # 跨语料越权调用必须被路由器拦截
    blocked = dispatch_tool_call(
        corpus="unicom_5g",
        tool_name="estimate_monthly_api_cost",
        raw_arguments={"model_id": "deepseek-flash", "monthly_input_m_tokens": 10, "monthly_output_m_tokens": 2},
    )
    assert blocked["ok"] is False
    assert blocked["error_type"] == "unauthorized_or_unknown_tool"


def test_legacy_unicom_paths_unaffected_by_ragbot_corpus_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """确认即使环境变量设置了 RAGBOT_CORPUS=cloud_pricing，旧联通脚本依赖的默认目录也不变。"""
    monkeypatch.setenv("RAGBOT_CORPUS", "cloud_pricing")
    cfg = Settings()
    assert cfg.corpus == "cloud_pricing"
    assert cfg.raw_dir == REPO_ROOT / "data" / "raw"
    assert cfg.corpus_dir == REPO_ROOT / "data" / "corpus"
    assert cfg.derived_dir == REPO_ROOT / "data" / "derived"
    assert cfg.index_dir == REPO_ROOT / "data" / "index"
    assert cfg.eval_dir == REPO_ROOT / "data" / "eval"


def test_prompt_contains_date_anchor_and_anti_substitution_guardrail() -> None:
    """确认 System Prompt 显式注入了基准日期、YYYY-MM-DD 格式要求与防替代调用硬规则。"""
    prompt = build_agentic_cloud_pricing_prompt(current_date="2026-12-13")
    assert "2026-12-13" in prompt
    assert "YYYY-MM-DD" in prompt
    assert "严禁从 `model_id` 枚举列表里挑任何其他模型代替调用工具" in prompt
    for mid in get_registered_model_ids():
        assert mid in prompt


def test_dispatch_tool_call_catches_value_error_as_structured_json() -> None:
    """PUB-03 核心机制：工具抛出 ValueError 时不崩溃，转为结构化错误回传给模型。"""
    obs = dispatch_tool_call(
        corpus="cloud_pricing",
        tool_name="estimate_monthly_api_cost",
        raw_arguments=json.dumps(
            {
                "model_id": "qwen4-max-intl",
                "monthly_input_m_tokens": 50,
                "monthly_output_m_tokens": 10,
                "cache_hit_ratio": 0.8,
                "use_batch_api": True,
            }
        ),
    )
    assert obs["ok"] is False
    assert obs["error_type"] == "rule_or_validation_error"
    assert "不可叠加" in obs["error"]


def test_agent_loop_multi_turn_tool_execution_and_max_steps() -> None:
    """使用 MockTransport 离线验证完整的多轮 Function Calling 消息协议与步数上限兜底。"""
    captured_payloads: list[dict[str, Any]] = []
    responses = [
        # 第 1 轮：模型发起 estimate_monthly_api_cost 工具调用
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_pub01",
                                "type": "function",
                                "function": {
                                    "name": "estimate_monthly_api_cost",
                                    "arguments": json.dumps(
                                        {
                                            "model_id": "deepseek-flash",
                                            "monthly_input_m_tokens": 100,
                                            "monthly_output_m_tokens": 20,
                                            "cache_hit_ratio": 0.6,
                                            "use_off_peak": True,
                                        }
                                    ),
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 500, "completion_tokens": 45},
        },
        # 第 2 轮：模型收到 role="tool" 结果后收敛给出最终回答
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "根据工具测算，deepseek-flash 非高峰月费为 $18.18。",
                    }
                }
            ],
            "usage": {"prompt_tokens": 680, "completion_tokens": 30},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        idx = len(captured_payloads) - 1
        return httpx.Response(200, json=responses[idx])

    cfg = Settings(deepseek_api_key="test-mock-key")
    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    agent = CloudPricingAgent(corpus="cloud_pricing", settings=cfg, http_client=mock_client)

    res = agent.run(
        "每月 100M 输入 20M 输出，缓存命中 60%，非高峰跑 deepseek-flash 要多少钱？",
        mode="agentic_rag",
    )
    assert res.llm_steps == 2
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].ok is True
    assert res.tool_calls[0].observation["result"]["total_monthly_cost"] == pytest.approx(18.18, abs=1e-2)
    assert "$18.18" in res.answer
    assert res.prompt_tokens == 1180
    assert res.completion_tokens == 75
    assert res.stopped_by_max_steps is False

    # 校验第 2 轮发给 DeepSeek 的 messages 中包含标准 role="tool" 回填消息
    second_turn_msgs = captured_payloads[1]["messages"]
    tool_msgs = [m for m in second_turn_msgs if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "call_pub01"
    assert "18.18" in tool_msgs[0]["content"]


def test_agent_loop_stops_gracefully_when_max_steps_reached() -> None:
    """验证当模型连续调用工具达到 max_steps 上限时，循环自动关闭 tools 强制收敛输出。"""
    call_count = 0

    def endless_tool_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        if body.get("tools"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"call_{call_count}",
                                        "type": "function",
                                        "function": {
                                            "name": "check_model_eligibility",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "已收敛总结候选模型。"}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 15},
            },
        )

    cfg = Settings(deepseek_api_key="test-mock-key")
    mock_client = httpx.Client(transport=httpx.MockTransport(endless_tool_handler))
    agent = CloudPricingAgent(corpus="cloud_pricing", settings=cfg, http_client=mock_client)

    res = agent.run("筛选合规模型", mode="agentic_rag", max_steps=2)
    assert res.stopped_by_max_steps is True
    assert len(res.tool_calls) == 2
    assert res.llm_steps == 3  # 2 轮工具调用 + 1 轮关闭 tools 收敛生成
    assert res.answer == "已收敛总结候选模型。"
