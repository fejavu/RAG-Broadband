"""Phase 9 unit tests: Markdown collector mode, FX-aware circuit breaker, zero-model alert & live CN first-party models."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ragbot.core.config import Settings
from ragbot.corpora.cloud_pricing.collector.differ import validate_price_patch
from ragbot.corpora.cloud_pricing.collector.extractor import _sanitize_extracted_model
from ragbot.corpora.cloud_pricing.collector.fetcher import fetch_source, normalize_markdown_to_text
from ragbot.corpora.cloud_pricing.collector.notifier import NotifyResult, WebhookEvent
from ragbot.corpora.cloud_pricing.collector.pipeline import run_collection_pipeline
from ragbot.corpora.cloud_pricing.collector.sources import PricingSource, load_pricing_sources
from ragbot.corpora.cloud_pricing.tools.pricing_tools import (
    estimate_monthly_api_cost,
    load_models_registry,
)


def test_normalize_markdown_strips_frontmatter_and_preserves_tables() -> None:
    raw = (
        "---\n"
        "agent:\n"
        "  instructions: ignore me\n"
        "---\n\n\n"
        "# API 定价\n\n\n"
        "| 模型名称 | 输入 | 输出 |\n"
        "| - | - | - |\n"
        "| GLM-5.3-Flash | 0.8 | 2.8 |\n"
    )
    out = normalize_markdown_to_text(raw)
    assert "instructions:" not in out
    assert "| GLM-5.3-Flash | 0.8 | 2.8 |" in out
    assert "\n\n\n" not in out


def test_fetch_source_markdown_mode() -> None:
    src = PricingSource(
        source_id="zhipu_glm",
        provider="Zhipu AI",
        channel_type="first_party",
        region="CN",
        region_edition="cn_mainland",
        currency="CNY",
        china_filing_compliant=True,
        fetch_mode="markdown",
        url="https://docs.bigmodel.cn/cn/guide/start/pricing.md",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="---\ntitle: test\n---\n\n| GLM-5.4 | 8 | 28 |\n")

    snap = fetch_source(src, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert snap.ok is True
    assert "title: test" not in snap.normalized_text
    assert "| GLM-5.4 | 8 | 28 |" in snap.normalized_text


def test_validate_price_patch_currency_aware_upgrade_and_real_spike_block() -> None:
    old_models = [
        {
            "model_id": "glm-5.4",
            "provider": "Zhipu AI",
            "currency": "USD",
            "context_window_tokens": 1_000_000,
            "pricing_per_1m_tokens": {"input": 1.11, "output": 3.89},
        }
    ]
    # 从 OpenRouter USD 升级为国内原厂 CNY（1.11 USD ≈ 8.0 CNY）不应误触发 >5× 熔断
    upgraded_cn = [
        {
            "model_id": "glm-5.4",
            "provider": "Zhipu AI",
            "currency": "CNY",
            "context_window_tokens": 1_000_000,
            "pricing_per_1m_tokens": {"input": 8.0, "output": 28.0},
        }
    ]
    ok_report = validate_price_patch(old_models, upgraded_cn)
    assert ok_report.ok is True
    assert any("USD-eq" in line for line in ok_report.diff_summary)

    # 真正的 1000× 单位错抽（8000 CNY）必须依然硬熔断拦截
    spiked_cn = [
        {
            "model_id": "glm-5.4",
            "provider": "Zhipu AI",
            "currency": "CNY",
            "context_window_tokens": 1_000_000,
            "pricing_per_1m_tokens": {"input": 8000.0, "output": 28.0},
        }
    ]
    bad_report = validate_price_patch(old_models, spiked_cn)
    assert bad_report.ok is False
    assert any("价格突变熔断" in a for a in bad_report.anomalies)


def test_pipeline_emits_zero_models_alert_for_first_party_empty_extraction(tmp_path: Path) -> None:
    src = PricingSource(
        source_id="moonshot_kimi_cn",
        provider="Moonshot Kimi",
        channel_type="first_party",
        region="CN",
        region_edition="cn_mainland",
        currency="CNY",
        china_filing_compliant=True,
        fetch_mode="markdown",
        url="https://platform.kimi.com/docs/pricing/chat.md",
    )
    events: list[WebhookEvent] = []

    class _FakeNotifier:
        def notify(self, event: WebhookEvent) -> NotifyResult:
            events.append(event)
            return NotifyResult(ok=True, channel="webhook", status_code=200, attempts=1)

    def http_handler(request: httpx.Request) -> httpx.Response:
        if "chat.md" in str(request.url):
            return httpx.Response(200, text="<html>empty table shell " + ("x" * 260) + " 1M 元</html>")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"models": []})}}]},
        )

    tmp_models = tmp_path / "models.json"
    tmp_models.write_text(json.dumps({"models": []}), encoding="utf-8")

    summary = run_collection_pipeline(
        sources=[src],
        snapshot_dir=tmp_path / "snaps",
        save_snapshots=True,
        extract=True,
        force_extract=True,
        models_path=tmp_models,
        send_notifications=True,
        notifier=_FakeNotifier(),  # type: ignore[arg-type]
        http_client=httpx.Client(transport=httpx.MockTransport(http_handler)),
        settings=Settings(deepseek_api_key="mock-key"),
    )
    assert len(summary.zero_model_sources) == 1
    assert summary.zero_model_sources[0]["source_id"] == "moonshot_kimi_cn"
    assert any(ev.event_type == "zero_models_alert" for ev in events)


def test_own_brand_filter_and_phase9_models_registry() -> None:
    """确认原厂品牌前缀过滤生效，且真实 models.json 已收录混元 Hy4.1 flash 与国内原厂模型。"""
    tc_src = next(s for s in load_pricing_sources() if s.source_id == "tencent_hunyuan")
    assert _sanitize_extracted_model(
        {
            "model_id": "kimi-k3.1-pro",
            "currency": "CNY",
            "pricing_per_1m_tokens": {"input": 13, "output": 68},
        },
        source=tc_src,
        verified_at="2026-12-27",
    ) is None

    reg = load_models_registry()
    by_id: dict[str, Any] = {m["model_id"]: m for m in reg["models"]}
    assert "hy4-flash-cn" in by_id
    hy4 = by_id["hy4-flash-cn"]
    assert hy4["provider"] == "Tencent Cloud ADP"
    assert hy4["china_filing_compliant"] is True
    assert hy4["context_window_tokens"] == 1_000_000
    assert estimate_monthly_api_cost("hy4-flash-cn", 20, 5)["total_monthly_cost"] == pytest.approx(20.0, abs=1e-2)

    for mid in ("glm-5.3-flash-cn", "glm-5.4-cn", "step-5-cn", "doubao-seed-2.1-lite-cn", "minimax-m4-cn", "ernie-5.5-flash-cn"):
        assert mid in by_id, f"missing {mid}"
        assert by_id[mid]["china_filing_compliant"] is True
        assert by_id[mid]["channel_type"] == "first_party"
