"""Offline unit tests for Phase 8 dual-engine extractor, safe merge, and auto-apply pipeline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from ragbot.core.config import Settings
from ragbot.corpora.cloud_pricing.collector.extractor import (
    extract_from_html_snapshot,
    extract_from_openrouter_snapshot,
    merge_models_registry,
)
from ragbot.corpora.cloud_pricing.collector.fetcher import FetchSnapshot
from ragbot.corpora.cloud_pricing.collector.notifier import GrokBotNotifier
from ragbot.corpora.cloud_pricing.collector.pipeline import run_collection_pipeline
from ragbot.corpora.cloud_pricing.collector.sources import load_pricing_sources


def _make_openrouter_snap(rows: list[dict[str, Any]]) -> FetchSnapshot:
    text = "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows)
    return FetchSnapshot(
        source_id="openrouter",
        provider="OpenRouter",
        url="https://openrouter.ai/api/v1/models",
        fetched_at="2026-12-24T00:00:00+00:00",
        status_code=200,
        ok=True,
        content_sha256="abc",
        normalized_text=text,
    )


def test_extract_from_openrouter_converts_filters_and_caps() -> None:
    rows = [
        {
            "id": "anthropic/claude-sonnet-4.5",
            "context_length": 200000,
            "prompt": "0.000003",
            "completion": "0.000015",
            "input_cache_read": "0.0000003",
            "input_cache_write": "0.00000375",
        },
        # :free 和 embed 必须过滤
        {
            "id": "anthropic/claude-sonnet-4.5:free",
            "context_length": 200000,
            "prompt": "0",
            "completion": "0",
        },
        {
            "id": "openai/text-embedding-3-large",
            "context_length": 8192,
            "prompt": "0.00000013",
            "completion": "0",
        },
        # 同前缀多个型号验证 per-provider 上限
        {"id": "z-ai/glm-5.1", "context_length": 128000, "prompt": "0.000001", "completion": "0.000004"},
        {"id": "z-ai/glm-5.2", "context_length": 128000, "prompt": "0.000001", "completion": "0.000004"},
        {"id": "z-ai/glm-5.3", "context_length": 128000, "prompt": "0.000001", "completion": "0.000004"},
        # :batch 与 :tee 马甲必须过滤，避免挤占主流模型名额
        {"id": "anthropic/claude-sonnet-5.6:batch", "context_length": 200000, "prompt": "0.0000015", "completion": "0.0000075"},
        {"id": "deepseek/deepseek-v4.1-flash:tee", "context_length": 1000000, "prompt": "0.0000003", "completion": "0.0000012"},
        # 未知厂商前缀必须跳过
        {"id": "unknownlab/foo-1", "context_length": 128000, "prompt": "0.000001", "completion": "0.000002"},
    ]
    snap = _make_openrouter_snap(rows)
    extracted = extract_from_openrouter_snapshot(snap, max_per_provider=2, verified_at="2026-12-24")

    by_id = {m["model_id"]: m for m in extracted}
    assert "claude-sonnet-4.5" in by_id
    sonnet = by_id["claude-sonnet-4.5"]
    assert sonnet["provider"] == "Anthropic"
    assert sonnet["currency"] == "USD"
    assert sonnet["china_filing_compliant"] is False
    assert sonnet["channel_type"] == "aggregator"
    assert sonnet["pricing_per_1m_tokens"]["input"] == 3.0
    assert sonnet["pricing_per_1m_tokens"]["output"] == 15.0
    assert sonnet["pricing_per_1m_tokens"]["cache_hit"] == 0.3
    assert sonnet["pricing_per_1m_tokens"]["cache_write_5m"] == 3.75
    assert "foo-1" not in by_id
    assert "text-embedding-3-large" not in by_id
    assert "claude-sonnet-5.6-batch" not in by_id
    assert "deepseek-v4.1-flash-tee" not in by_id
    zhipu_models = [m for m in extracted if m["provider"] == "Zhipu AI"]
    assert len(zhipu_models) == 2


def test_extract_from_html_snapshot_with_mock_llm_and_spa_skip() -> None:
    src = load_pricing_sources(source_ids=["zhipu_glm"])[0]
    tiny_snap = FetchSnapshot(
        source_id="zhipu_glm",
        provider="Zhipu AI",
        url=src.url,
        fetched_at="2026-12-24T00:00:00+00:00",
        status_code=200,
        ok=True,
        content_sha256="tiny",
        normalized_text="<html>loading</html>",
    )
    assert extract_from_html_snapshot(src, tiny_snap, settings=Settings(deepseek_api_key="mock")) == []

    rich_text = ("智谱 GLM 模型价格表 单位：元 / 百万 Token\n" + "GLM-5.3 Flash 输入 0.8 元/1M 输出 2.8 元/1M 上下文 1M\n") * 8
    rich_snap = FetchSnapshot(
        source_id="zhipu_glm",
        provider="Zhipu AI",
        url=src.url,
        fetched_at="2026-12-24T00:00:00+00:00",
        status_code=200,
        ok=True,
        content_sha256="rich",
        normalized_text=rich_text,
    )

    def llm_handler(request: httpx.Request) -> httpx.Response:
        content = (
            "```json\n"
            '{"models":[{"model_id":"glm-5.3-flash","display_name":"GLM 5.3 Flash",'
            '"currency":"CNY","context_window_tokens":1000000,"max_concurrency":null,'
            '"supports_batch":true,"supports_kv_cache":true,"supports_off_peak_discount":false,'
            '"pricing_per_1m_tokens":{"input":0.8,"cache_hit":0.2,"output":2.8}}]}\n'
            "```"
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    extracted = extract_from_html_snapshot(
        src,
        rich_snap,
        settings=Settings(deepseek_api_key="mock"),
        http_client=httpx.Client(transport=httpx.MockTransport(llm_handler)),
        verified_at="2026-12-24",
    )
    assert len(extracted) == 1
    m = extracted[0]
    assert m["model_id"] == "glm-5.3-flash-cn"
    assert m["currency"] == "CNY"
    assert m["china_filing_compliant"] is True
    assert m["pricing_per_1m_tokens"]["input"] == 0.8
    assert m["max_concurrency"] is None


def test_merge_models_registry_preserves_curated_and_prefers_first_party() -> None:
    existing = {
        "schema_version": "1.0.0",
        "verified_at": "2026-12-08",
        "fx_reference": {"USD_to_CNY": 7.2},
        "models": [
            {
                "model_id": "gemini-3.8-flash",
                "provider": "Google Gemini",
                "display_name": "Gemini 3.8 Flash",
                "currency": "USD",
                "context_window_tokens": 1000000,
                "max_concurrency": None,
                "china_filing_compliant": False,
                "pricing_per_1m_tokens": {"input": 0.75, "cache_hit": 0.075, "output": 3.75},
                "scheduled_price_change": {"effective_date": "2027-01-01", "pricing_per_1m_tokens": {"input": 1.5, "cache_hit": 0.15, "output": 7.5}},
                "source_url": "https://ai.google.dev/gemini-api/docs/pricing",
            }
        ],
    }
    extracted = [
        # 聚合版试图覆盖同 ID 模型 -> 必须忽略
        {
            "model_id": "gemini-3.8-flash",
            "provider": "Google Gemini",
            "currency": "USD",
            "context_window_tokens": 1000000,
            "channel_type": "aggregator",
            "pricing_per_1m_tokens": {"input": 99.0, "cache_hit": 99.0, "output": 99.0},
            "source_url": "https://openrouter.ai/api/v1/models",
        },
        # 新模型同时来自聚合和原厂 -> 原厂胜出
        {
            "model_id": "claude-sonnet-4.5",
            "provider": "Anthropic",
            "currency": "USD",
            "context_window_tokens": 200000,
            "channel_type": "aggregator",
            "pricing_per_1m_tokens": {"input": 3.3, "cache_hit": 0.33, "output": 16.5},
            "source_url": "https://openrouter.ai/api/v1/models",
        },
        {
            "model_id": "claude-sonnet-4.5",
            "provider": "Anthropic",
            "currency": "USD",
            "context_window_tokens": 200000,
            "channel_type": "first_party",
            "pricing_per_1m_tokens": {"input": 3.0, "cache_hit": 0.3, "output": 15.0},
            "source_url": "https://docs.anthropic.com/en/docs/about-claude/pricing",
        },
        # 点号与连字符版本等价（claude-sonnet-5-6 vs claude-sonnet-5.6），仅保留原厂条目
        {
            "model_id": "claude-sonnet-5.6",
            "provider": "Anthropic",
            "currency": "USD",
            "context_window_tokens": 200000,
            "channel_type": "aggregator",
            "pricing_per_1m_tokens": {"input": 3.5, "cache_hit": 0.35, "output": 17.5},
            "source_url": "https://openrouter.ai/api/v1/models",
        },
        {
            "model_id": "claude-sonnet-5-6",
            "provider": "Anthropic",
            "currency": "USD",
            "context_window_tokens": 200000,
            "channel_type": "first_party",
            "pricing_per_1m_tokens": {"input": 3.0, "cache_hit": 0.3, "output": 15.0},
            "source_url": "https://docs.anthropic.com/en/docs/about-claude/pricing",
        },
    ]

    merged = merge_models_registry(existing, extracted, verified_at="2026-12-24")
    by_id = {m["model_id"]: m for m in merged["models"]}
    assert merged["verified_at"] == "2026-12-24"
    assert by_id["gemini-3.8-flash"]["pricing_per_1m_tokens"]["input"] == 0.75
    assert "scheduled_price_change" in by_id["gemini-3.8-flash"]
    assert by_id["claude-sonnet-4.5"]["pricing_per_1m_tokens"]["input"] == 3.0
    assert by_id["claude-sonnet-4.5"]["channel_type"] == "first_party"
    # 点号/连字符仅保留 1 条原厂记录
    assert sum(1 for k in by_id if k in {"claude-sonnet-5-6", "claude-sonnet-5.6"}) == 1
    kept_56 = by_id.get("claude-sonnet-5-6") or by_id.get("claude-sonnet-5.6")
    assert kept_56 is not None and kept_56["channel_type"] == "first_party"


def test_pipeline_auto_apply_rebuilds_index_and_blocks_anomaly(tmp_path: Path) -> None:
    models_file = tmp_path / "models.json"
    rules_file = tmp_path / "pricing_rules.json"
    chunks_out = tmp_path / "derived" / "chunks.json"
    index_out = tmp_path / "index" / "bm25.json"

    models_file.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "verified_at": "2026-12-08",
                "fx_reference": {"USD_to_CNY": 7.2},
                "models": [
                    {
                        "model_id": "deepseek-flash",
                        "provider": "DeepSeek",
                        "display_name": "DeepSeek Flash",
                        "currency": "USD",
                        "context_window_tokens": 1000000,
                        "max_concurrency": 2500,
                        "china_filing_compliant": True,
                        "pricing_per_1m_tokens": {"input": 0.3, "cache_hit": 0.006, "output": 1.2},
                        "source_url": "https://api-docs.deepseek.com/quick_start/pricing/",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rules_file.write_text(json.dumps({"rules": []}, ensure_ascii=False), encoding="utf-8")

    pushed_events: list[dict[str, Any]] = []

    def ok_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "example.invalid/webhook" in url:
            pushed_events.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "anthropic/claude-sonnet-4.5",
                        "context_length": 200000,
                        "pricing": {
                            "prompt": "0.000003",
                            "completion": "0.000015",
                            "input_cache_read": "0.0000003",
                        },
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(ok_transport))
    notifier = GrokBotNotifier(
        webhook_url="https://example.invalid/webhook",
        webhook_key="k",
        http_client=client,
    )
    src = load_pricing_sources(source_ids=["openrouter"])

    summary = run_collection_pipeline(
        sources=src,
        snapshot_dir=tmp_path / "snaps",
        save_snapshots=True,
        extract=True,
        force_extract=True,
        apply_json=True,
        models_path=models_file,
        rules_path=rules_file,
        chunks_out=chunks_out,
        index_out=index_out,
        notifier=notifier,
        send_notifications=True,
        http_client=client,
    )
    assert summary.extracted_count == 1
    assert summary.applied_json is True
    assert summary.index_rebuilt is True
    assert summary.pr_blocked_by_anomaly is False
    updated = json.loads(models_file.read_text(encoding="utf-8"))
    assert {m["model_id"] for m in updated["models"]} == {"deepseek-flash", "claude-sonnet-4.5"}
    assert chunks_out.exists()
    assert index_out.exists()
    assert pushed_events[-1]["event_type"] == "pr_opened"

    # 模拟 >5× 异常突变：必须阻断写入 models.json
    def spike_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "example.invalid/webhook" in url:
            pushed_events.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "anthropic/claude-sonnet-4.5",
                        "context_length": 200000,
                        "pricing": {
                            "prompt": "0.000030",  # 10× spike!
                            "completion": "0.000015",
                        },
                    }
                ]
            },
        )

    spike_client = httpx.Client(transport=httpx.MockTransport(spike_transport))
    spike_notifier = GrokBotNotifier(
        webhook_url="https://example.invalid/webhook",
        webhook_key="k",
        http_client=spike_client,
    )
    s_bad = run_collection_pipeline(
        sources=src,
        snapshot_dir=tmp_path / "snaps",
        extract=True,
        force_extract=True,
        apply_json=True,
        models_path=models_file,
        rules_path=rules_file,
        chunks_out=chunks_out,
        index_out=index_out,
        notifier=spike_notifier,
        send_notifications=True,
        http_client=spike_client,
    )
    assert s_bad.pr_blocked_by_anomaly is True
    assert s_bad.applied_json is False
    still = json.loads(models_file.read_text(encoding="utf-8"))
    sonnet = [m for m in still["models"] if m["model_id"] == "claude-sonnet-4.5"][0]
    assert sonnet["pricing_per_1m_tokens"]["input"] == 3.0
    assert pushed_events[-1]["event_type"] == "price_anomaly_alert"
