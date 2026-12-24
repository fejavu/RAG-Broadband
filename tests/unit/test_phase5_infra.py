"""Unit tests for Phase 5 production infra: multi-LLM failover, TraceStore, and source_url propagation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ragbot.core.config import Settings
from ragbot.corpora.cloud_pricing.agent.runner import CloudPricingAgent
from ragbot.obs.trace_store import TraceStore, hash_client_ip


def test_llm_endpoint_resolution_auto_gemini_deepseek() -> None:
    """验证 auto / gemini / deepseek 三种 Provider 路由优先级与备选兜底。"""
    both = Settings(
        llm_provider="auto",
        gemini_api_key="gem-key",
        gemini_model="gemini-2.5-flash",
        deepseek_api_key="ds-key",
        deepseek_model="deepseek-chat",
    )
    assert [ep.provider for ep in both.get_llm_endpoints()] == ["gemini", "deepseek"]

    prefer_ds = Settings(
        llm_provider="deepseek",
        gemini_api_key="gem-key",
        deepseek_api_key="ds-key",
    )
    assert [ep.provider for ep in prefer_ds.get_llm_endpoints()] == ["deepseek", "gemini"]

    only_ds = Settings(llm_provider="auto", gemini_api_key="", deepseek_api_key="ds-key")
    assert [ep.provider for ep in only_ds.get_llm_endpoints()] == ["deepseek"]

    none_cfg = Settings(llm_provider="auto", gemini_api_key="", deepseek_api_key="")
    with pytest.raises(RuntimeError, match="No LLM API key"):
        none_cfg.require_llm()


def test_agent_failover_from_gemini_503_to_deepseek_and_source_url() -> None:
    """模拟 Gemini 主通道返回 503 时，自动无缝切换至 DeepSeek 兜底通道并透出 source_url 与事件流。"""
    calls: list[str] = []
    events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "generativelanguage.googleapis.com" in url:
            return httpx.Response(503, json={"error": {"message": "temporary outage"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "DeepSeek 兜底成功回答"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
            },
        )

    cfg = Settings(
        llm_provider="gemini",
        gemini_api_key="gem-test",
        deepseek_api_key="ds-test",
        llm_max_retries=0,
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    agent = CloudPricingAgent(corpus="cloud_pricing", settings=cfg, http_client=client)

    res = agent.run(
        "deepseek-flash 错峰怎么计费？",
        mode="basic_rag",
        on_event=events.append,
    )
    assert any("generativelanguage.googleapis.com" in u for u in calls)
    assert any("api.deepseek.com" in u for u in calls)
    assert res.llm_provider == "deepseek"
    assert res.llm_model == "deepseek-chat"
    assert res.answer == "DeepSeek 兜底成功回答"
    assert res.estimated_cost_cny > 0
    assert any(c.source_url.startswith("https://") for c in res.retrieved_chunks)
    assert [e["type"] for e in events] == ["retrieval", "llm_step"]


def test_trace_store_recording_hashing_daily_spend_and_feedback(tmp_path: Path) -> None:
    """验证 SQLite TraceStore 正确记录哈希 IP、累加当日费用与回填 👍/👎 反馈。"""
    db_file = tmp_path / "traces.db"
    store = TraceStore(db_file)

    ip_hash = hash_client_ip("203.0.113.7")
    assert len(ip_hash) == 16
    assert "203.0.113.7" not in ip_hash

    tid1 = store.record_trace(
        {
            "question": "q1",
            "answer": "a1",
            "mode": "agentic_rag",
            "llm_provider": "gemini",
            "llm_model": "gemini-2.5-flash",
            "estimated_cost_cny": 0.012,
            "retrieved_chunks": [{"ref_id": "deepseek-flash"}],
            "tool_calls": [{"tool_name": "estimate_monthly_api_cost", "ok": True}],
        },
        client_ip="203.0.113.7",
        utc_date="2026-12-22",
    )
    store.record_trace(
        {
            "question": "q2",
            "answer": "a2",
            "mode": "direct",
            "estimated_cost_cny": 0.008,
        },
        client_ip="198.51.100.9",
        utc_date="2026-12-22",
    )

    spend, count = store.get_daily_spend_cny(utc_date="2026-12-22")
    assert spend == pytest.approx(0.02, abs=1e-6)
    assert count == 2

    assert store.update_feedback(tid1, 1, "准确清晰") is True
    assert store.update_feedback("missing_id", -1) is False
    with pytest.raises(ValueError, match="vote must be 1 or -1"):
        store.update_feedback(tid1, 0)

    stats = store.get_summary_stats(utc_date="2026-12-22")
    assert stats["today_requests"] == 2
    assert stats["total_traces"] == 2
    assert stats["positive_feedback"] == 1
    assert stats["negative_feedback"] == 0
