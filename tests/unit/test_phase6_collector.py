"""Offline unit tests for Phase 6 collector, >5x anomaly guardrail, Grok Bot Webhook, and Docker isolation."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from ragbot.core.config import REPO_ROOT
from ragbot.corpora.cloud_pricing.collector.differ import (
    compute_snapshot_diff,
    validate_price_patch,
)
from ragbot.corpora.cloud_pricing.collector.fetcher import (
    fetch_source,
    normalize_html_to_text,
    normalize_openrouter_json,
)
from ragbot.corpora.cloud_pricing.collector.notifier import (
    GrokBotNotifier,
    WebhookEvent,
)
from ragbot.corpora.cloud_pricing.collector.pipeline import (
    create_github_pr,
    run_collection_pipeline,
)
from ragbot.corpora.cloud_pricing.collector.sources import load_pricing_sources


def test_sources_registry_has_16_first_party_and_4_aggregators() -> None:
    """校验全球 16 家原厂（含 GLM、StepFun、Mistral、Anthropic、xAI、Meta）与 4 家头部聚合平台齐全。"""
    all_sources = load_pricing_sources()
    fp_providers = {s.provider for s in all_sources if s.channel_type == "first_party"}
    agg_providers = {s.provider for s in all_sources if s.channel_type == "aggregator"}

    assert len(fp_providers) == 16
    assert len(agg_providers) == 4
    for required in (
        "OpenAI",
        "Anthropic",
        "Google Gemini",
        "xAI",
        "Meta",
        "Cohere",
        "DeepSeek",
        "Alibaba Cloud Bailian",
        "Volcengine Ark",
        "Tencent Cloud ADP",
        "Zhipu AI",
        "Moonshot Kimi",
        "StepFun",
        "MiniMax",
        "Baidu Qianfan",
        "Mistral AI",
    ):
        assert required in fp_providers, f"Missing first-party provider: {required}"

    assert agg_providers == {"OpenRouter", "SiliconFlow", "Together AI", "AWS Bedrock"}


def test_fetcher_normalizes_html_and_openrouter_json() -> None:
    """验证 HTML 去噪提取（剔除 script/style）与 OpenRouter JSON 排序规范化。"""
    html = """
    <html><head><title>Pricing</title><style>.x{color:red}</style></head>
    <body><script>console.log("noise")</script>
    <div><h1>OpenAI Pricing</h1><p>gpt-6.1-sol: $2.00 / 1M</p></div></body></html>
    """
    text = normalize_html_to_text(html)
    assert "console.log" not in text
    assert "color:red" not in text
    assert "gpt-6.1-sol: $2.00 / 1M" in text

    raw_a = json.dumps({
        "data": [
            {"id": "z-model", "context_length": 1000, "pricing": {"prompt": "0.1", "completion": "0.2"}},
            {"id": "a-model", "context_length": 2000, "pricing": {"prompt": "0.3", "completion": "0.4"}, "desc": "ignored"},
        ]
    })
    raw_b = json.dumps({
        "data": [
            {"id": "a-model", "context_length": 2000, "pricing": {"prompt": "0.3", "completion": "0.4"}, "desc": "changed-desc"},
            {"id": "z-model", "context_length": 1000, "pricing": {"prompt": "0.1", "completion": "0.2"}},
        ]
    })
    assert normalize_openrouter_json(raw_a) == normalize_openrouter_json(raw_b)


def test_differ_and_anomaly_guardrail_blocks_5x_mutation_and_mass_delete() -> None:
    """验证 >5× 价格突变（如 1K/1M 单位错抽）与 >20% 批量误删均会被硬熔断拦截。"""
    old_models = [
        {"model_id": f"m{i}", "provider": "P", "currency": "USD", "context_window_tokens": 128000,
         "pricing_per_1m_tokens": {"input": 2.0, "cache_hit": 0.2, "output": 10.0}}
        for i in range(5)
    ]

    # 1. 正常降价 -10% 应通过校验并生成可读 Diff 摘要
    ok_cand = [dict(m) for m in old_models]
    ok_cand[0] = {**ok_cand[0], "pricing_per_1m_tokens": {"input": 1.8, "cache_hit": 0.2, "output": 10.0}}
    ok_report = validate_price_patch(old_models, ok_cand)
    assert ok_report.ok is True
    assert any("m0: input 2.0 -> 1.8 USD/1M (-10.0%)" in line for line in ok_report.diff_summary)

    # 2. 单价突变 1000×（错把每千当每百万）必须硬熔断拦截
    bad_price = [dict(m) for m in old_models]
    bad_price[0] = {**bad_price[0], "pricing_per_1m_tokens": {"input": 0.002, "cache_hit": 0.2, "output": 10.0}}
    bad_report = validate_price_patch(old_models, bad_price)
    assert bad_report.ok is False
    assert any("价格突变熔断" in a for a in bad_report.anomalies)

    # 3. 批量误删（缺失 2/5 = 40% > 20%）必须硬熔断拦截
    del_report = validate_price_patch(old_models, old_models[:3])
    assert del_report.ok is False
    assert any("批量删除熔断" in a for a in del_report.anomalies)


def test_grok_bot_notifier_bearer_hmac_and_smtp_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 Grok Bot Webhook 的 Bearer 鉴权、GitHub 风格 HMAC 签名与失败回退 SMTP。"""
    captured: list[httpx.Request] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"accepted": True})

    ev = WebhookEvent(
        event_type="pr_opened",
        run_id="collect-test-1",
        changed_providers=["OpenAI"],
        diff_summary=["gpt-6.1-sol: input 2.0 -> 1.8 USD/1M (-10.0%)"],
        pytest_passed=True,
        pr_url="https://github.com/example/frontierbrief/pull/1",
    )

    # 1. Bearer 模式
    bearer_notifier = GrokBotNotifier(
        webhook_url="https://example.invalid/webhook",
        webhook_key="super-secret",
        auth_header="bearer",
        http_client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    res_b = bearer_notifier.notify(ev)
    assert res_b.ok is True
    assert res_b.channel == "webhook"
    assert captured[0].headers["authorization"] == "Bearer super-secret"
    assert captured[0].headers["content-type"] == "application/json"

    # 2. HMAC X-Hub-Signature-256 模式
    hmac_notifier = GrokBotNotifier(
        webhook_url="https://example.invalid/webhook",
        webhook_key="super-secret",
        auth_header="hmac",
        http_client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    res_h = hmac_notifier.notify(ev)
    assert res_h.ok is True
    expected_sig = "sha256=" + hmac.new(b"super-secret", captured[1].content, hashlib.sha256).hexdigest()
    assert captured[1].headers["x-hub-signature-256"] == expected_sig

    # 3. Webhook 连续失败后自动回退 SMTP
    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    smtp_called = False

    class _FakeSMTP:
        def __init__(self, host: str, port: int, timeout: int = 15) -> None:
            pass

        def __enter__(self) -> "_FakeSMTP":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def starttls(self) -> None:
            pass

        def login(self, user: str, password: str) -> None:
            pass

        def send_message(self, msg: Any) -> None:
            nonlocal smtp_called
            smtp_called = True

    monkeypatch.setattr("ragbot.corpora.cloud_pricing.collector.notifier.smtplib.SMTP", _FakeSMTP)
    fb_notifier = GrokBotNotifier(
        webhook_url="https://example.invalid/webhook",
        webhook_key="k",
        smtp_host="smtp.example.com",
        smtp_to="admin@example.com",
        http_client=httpx.Client(transport=httpx.MockTransport(fail_handler)),
        max_retries=1,
    )
    res_fb = fb_notifier.notify(ev)
    assert res_fb.ok is True
    assert res_fb.channel == "smtp"
    assert smtp_called is True


def test_pipeline_end_to_end_anomaly_blocks_pr_and_notifies(tmp_path: Path) -> None:
    """验证采集管线：保存快照、检测 Diff、>5× 突变拦截 PR 并推送 price_anomaly_alert 到 Webhook。"""
    pushed_events: list[dict[str, Any]] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "example.invalid/webhook" in url:
            pushed_events.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})
        if "api.github.com/repos/" in url:
            return httpx.Response(201, json={"html_url": "https://github.com/org/repo/pull/99"})
        return httpx.Response(200, text="<html><body><p>openai gpt-6.1-sol $2.00</p></body></html>")

    client = httpx.Client(transport=httpx.MockTransport(transport_handler))
    src = load_pricing_sources(source_ids=["openai"])
    notifier = GrokBotNotifier(
        webhook_url="https://example.invalid/webhook",
        webhook_key="tok",
        http_client=client,
    )

    # 首次运行建立快照
    s1 = run_collection_pipeline(
        sources=src,
        snapshot_dir=tmp_path / "snaps",
        save_snapshots=True,
        http_client=client,
    )
    assert s1.succeeded == 1
    assert len(s1.changed_sources) == 1
    assert s1.changed_sources[0].is_new is True

    # 再次运行相同内容 -> 零变更
    s2 = run_collection_pipeline(
        sources=src,
        snapshot_dir=tmp_path / "snaps",
        http_client=client,
    )
    assert len(s2.changed_sources) == 0

    # 传入发生 >10× 突变的候选模型 -> 必须阻断 PR 并推送 price_anomaly_alert
    old_m = [{"model_id": "gpt-6.1-sol", "provider": "OpenAI", "currency": "USD",
              "context_window_tokens": 272000, "pricing_per_1m_tokens": {"input": 2.0, "cache_hit": 0.1, "output": 10.0}}]
    bad_m = [{"model_id": "gpt-6.1-sol", "provider": "OpenAI", "currency": "USD",
              "context_window_tokens": 272000, "pricing_per_1m_tokens": {"input": 20.0, "cache_hit": 0.1, "output": 10.0}}]
    s3 = run_collection_pipeline(
        sources=src,
        snapshot_dir=tmp_path / "snaps",
        notifier=notifier,
        send_notifications=True,
        old_models=old_m,
        candidate_models=bad_m,
        http_client=client,
    )
    assert s3.pr_blocked_by_anomaly is True
    assert len(pushed_events) == 1
    assert pushed_events[0]["event_type"] == "price_anomaly_alert"

    # 验证 create_github_pr 封装可用
    pr_url = create_github_pr("org/repo", "gh-tok", "chore: update prices", "body", "price-update", http_client=client)
    assert pr_url == "https://github.com/org/repo/pull/99"

    # 验证单快照 diff
    snap_a = fetch_source(src[0], client=client)
    d_same = compute_snapshot_diff(snap_a, snap_a)
    assert d_same.changed is False


def test_docker_isolation_excludes_private_unicom_paths() -> None:
    """红线检查：Dockerfile 白名单拷贝且 .dockerignore 显式排除所有联通 5G 私有目录与 .env。"""
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    for forbidden in (
        "data/raw/",
        "data/corpus/",
        "data/derived/",
        "data/index/",
        "data/eval/",
        "src/ragbot/corpora/unicom_5g/",
        ".env",
        "*.docx",
    ):
        assert forbidden in dockerignore, f"{forbidden} must be excluded in .dockerignore"

    assert "unicom_5g" not in dockerfile
    assert "COPY data/public/cloud_pricing" in dockerfile
    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
