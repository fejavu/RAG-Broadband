"""Unit tests for upgraded deterministic pricing tools (v2).

Covers:
1. Explicit cache write fees (5m / 1h, direct prices, multipliers, fallback warning, conflict).
2. Cache storage fees including scheduled price hike override (Gemini 3.8 Flash 2027-01-01).
3. Full-request tiered context jump (isolated tmp_path fixture; keeps models.json factual).
4. Batch multi-model comparison & ranking (`compare_models_cost`) with conflict skipping.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ragbot.corpora.cloud_pricing.tools import compare_models_cost as canonical_compare
from ragbot.corpora.cloud_pricing.tools.pricing_tools import estimate_monthly_api_cost
from ragbot.tools import compare_models_cost as shim_compare


def _write_tiered_fixture(tmp_path: Path) -> Path:
    """构造带两档 context_tiers 的隔离测试注册表，避免在真实 models.json 中编造未核实数字。"""
    payload = {
        "schema_version": "1.0.0",
        "verified_at": "2026-12-22",
        "fx_reference": {"USD_to_CNY": 7.2},
        "models": [
            {
                "model_id": "mock-tiered-model",
                "provider": "Mock Provider",
                "display_name": "Mock Tiered Model",
                "currency": "USD",
                "context_window_tokens": 1000000,
                "max_concurrency": 100,
                "china_filing_compliant": True,
                "supports_batch": True,
                "batch_discount_rate": 0.5,
                "batch_stackable_with_cache": True,
                "supports_kv_cache": True,
                "supports_off_peak_discount": False,
                "pricing_per_1m_tokens": {
                    "input": 1.5,
                    "cache_hit": 0.15,
                    "output": 4.5,
                },
                "context_tiers": [
                    {
                        "max_input_tokens": 1000000,
                        "pricing_per_1m_tokens": {
                            "input": 3.0,
                            "cache_hit": 0.3,
                            "output": 9.0,
                        },
                    },
                    {
                        "max_input_tokens": 128000,
                        "pricing_per_1m_tokens": {
                            "input": 1.5,
                            "cache_hit": 0.15,
                            "output": 4.5,
                        },
                    },
                ],
                "source_url": "https://example.com/pricing",
            }
        ],
    }
    models_file = tmp_path / "models.json"
    models_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return models_file


# ---------------------------------------------------------------------------
# 1. 显式缓存写入费（5m / 1h、倍率兜底、冲突与边界校验）
# ---------------------------------------------------------------------------


def test_kimi_cache_write_5m_vs_1h() -> None:
    res_5m = estimate_monthly_api_cost(
        model_id="kimi-k3.1-pro",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_write_m_tokens=10,
        cache_write_ttl="5m",
    )
    res_1h = estimate_monthly_api_cost(
        model_id="kimi-k3.1-pro",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_write_m_tokens=10,
        cache_write_ttl="1h",
    )
    assert res_5m["breakdown"]["cache_write_unit_price"] == pytest.approx(2.0)
    assert res_5m["breakdown"]["cache_write_cost"] == pytest.approx(20.0)
    assert res_5m["total_monthly_cost"] == pytest.approx(20.0)

    assert res_1h["breakdown"]["cache_write_unit_price"] == pytest.approx(4.0)
    assert res_1h["breakdown"]["cache_write_cost"] == pytest.approx(40.0)
    assert res_1h["total_monthly_cost"] == pytest.approx(40.0)
    assert any("TTL=1h" in r for r in res_1h["applied_rules"])


def test_qwen_cache_write_multiplier_fallback() -> None:
    # qwen4-max-intl 未直写 cache_write_5m，但配置了 explicit_cache_create_multiplier=1.25
    res = estimate_monthly_api_cost(
        model_id="qwen4-max-intl",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_write_m_tokens=10,
        cache_write_ttl="5m",
    )
    # 1.5 * 1.25 = 1.875 $/1M -> 10M = $18.75
    assert res["breakdown"]["cache_write_unit_price"] == pytest.approx(1.875)
    assert res["breakdown"]["cache_write_cost"] == pytest.approx(18.75)
    assert res["total_monthly_cost"] == pytest.approx(18.75)


def test_cache_write_missing_rate_warns_and_uses_input_price() -> None:
    res = estimate_monthly_api_cost(
        model_id="deepseek-flash",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_write_m_tokens=10,
        cache_write_ttl="1h",
    )
    # DeepSeek Flash 输入价 0.30 $/1M，兜底 10M = $3.0
    assert res["breakdown"]["cache_write_unit_price"] == pytest.approx(0.3)
    assert res["total_monthly_cost"] == pytest.approx(3.0)
    assert any("未配置 1h 显式缓存写入单价" in w for w in res["warnings"])


def test_cache_write_validation_and_batch_conflict() -> None:
    with pytest.raises(ValueError, match="cache_write_ttl"):
        estimate_monthly_api_cost(
            model_id="kimi-k3.1-pro",
            monthly_input_m_tokens=1,
            monthly_output_m_tokens=1,
            cache_write_m_tokens=1,
            cache_write_ttl="24h",
        )

    with pytest.raises(ValueError, match="non-negative"):
        estimate_monthly_api_cost(
            model_id="kimi-k3.1-pro",
            monthly_input_m_tokens=1,
            monthly_output_m_tokens=1,
            cache_write_m_tokens=-1,
        )

    with pytest.raises(ValueError, match="non-negative"):
        estimate_monthly_api_cost(
            model_id="gemini-3.8-flash",
            monthly_input_m_tokens=1,
            monthly_output_m_tokens=1,
            cache_storage_m_tokens_hours=-5,
        )

    # Kimi 的 Batch 与缓存写入同样不可叠加
    with pytest.raises(ValueError, match="不可叠加"):
        estimate_monthly_api_cost(
            model_id="kimi-k3.1-pro",
            monthly_input_m_tokens=10,
            monthly_output_m_tokens=2,
            cache_write_m_tokens=5,
            use_batch_api=True,
        )


# ---------------------------------------------------------------------------
# 2. 缓存小时存储费（含定时调价覆盖）
# ---------------------------------------------------------------------------


def test_gemini_cache_storage_doubles_after_2027_hike() -> None:
    dec_res = estimate_monthly_api_cost(
        model_id="gemini-3.8-flash",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_storage_m_tokens_hours=10,
        billing_date="2026-12-20",
    )
    jan_res = estimate_monthly_api_cost(
        model_id="gemini-3.8-flash",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_storage_m_tokens_hours=10,
        billing_date="2027-01-05",
    )
    assert dec_res["breakdown"]["cache_storage_unit_price"] == pytest.approx(0.5)
    assert dec_res["breakdown"]["cache_storage_cost"] == pytest.approx(5.0)
    assert dec_res["total_monthly_cost"] == pytest.approx(5.0)

    assert jan_res["breakdown"]["cache_storage_unit_price"] == pytest.approx(1.0)
    assert jan_res["breakdown"]["cache_storage_cost"] == pytest.approx(10.0)
    assert jan_res["total_monthly_cost"] == pytest.approx(10.0)
    assert any("2027-01-01" in w for w in jan_res["warnings"])


def test_cache_storage_missing_rate_emits_warning() -> None:
    res = estimate_monthly_api_cost(
        model_id="deepseek-flash",
        monthly_input_m_tokens=0,
        monthly_output_m_tokens=0,
        cache_storage_m_tokens_hours=10,
    )
    assert res["breakdown"]["cache_storage_cost"] == pytest.approx(0.0)
    assert any("未配置缓存存储费单价" in w for w in res["warnings"])


# ---------------------------------------------------------------------------
# 3. 阶梯计价：单次请求上下文全量跳档（使用隔离 fixture）
# ---------------------------------------------------------------------------


def test_tiered_context_full_request_jump_and_validation(tmp_path: Path) -> None:
    models_file = _write_tiered_fixture(tmp_path)

    # 100K <= 128K -> 低档（input 1.5, output 4.5）: 10*1.5 + 2*4.5 = 24.0
    low = estimate_monthly_api_cost(
        model_id="mock-tiered-model",
        monthly_input_m_tokens=10,
        monthly_output_m_tokens=2,
        avg_input_tokens_per_request=100_000,
        models_path=models_file,
    )
    assert low["total_monthly_cost"] == pytest.approx(24.0)
    assert any("128,000" in r for r in low["applied_rules"])

    # 200K > 128K -> 整次请求全量跳档至高档（input 3.0, output 9.0）: 10*3.0 + 2*9.0 = 48.0
    high = estimate_monthly_api_cost(
        model_id="mock-tiered-model",
        monthly_input_m_tokens=10,
        monthly_output_m_tokens=2,
        avg_input_tokens_per_request=200_000,
        models_path=models_file,
    )
    assert high["total_monthly_cost"] == pytest.approx(48.0)
    assert any("阶梯全量跳档" in r and "1,000,000" in r for r in high["applied_rules"])

    # 边界拦截：<= 0 或超出模型最大上下文窗口必须抛错
    with pytest.raises(ValueError, match="positive"):
        estimate_monthly_api_cost(
            model_id="mock-tiered-model",
            monthly_input_m_tokens=10,
            monthly_output_m_tokens=2,
            avg_input_tokens_per_request=0,
            models_path=models_file,
        )

    with pytest.raises(ValueError, match="超出"):
        estimate_monthly_api_cost(
            model_id="mock-tiered-model",
            monthly_input_m_tokens=10,
            monthly_output_m_tokens=2,
            avg_input_tokens_per_request=1_500_000,
            models_path=models_file,
        )


# ---------------------------------------------------------------------------
# 4. 多模型批量算费与排序比价工具（compare_models_cost）
# ---------------------------------------------------------------------------


def test_compare_models_cost_pub06_cross_currency() -> None:
    res = canonical_compare(
        monthly_input_m_tokens=20,
        monthly_output_m_tokens=5,
        model_ids=["deepseek-v4-pro", "tencent-hy4-preview"],
        target_currency="CNY",
    )
    assert res["status"] == "ok"
    assert res["cheapest_model_id"] == "tencent-hy4-preview"
    # 332.64 (deepseek-v4-pro CNY) - 210.00 (tencent-hy4-preview CNY) = 122.64
    assert res["savings_vs_second"] == pytest.approx(122.64)
    assert [m["rank"] for m in res["ranked_models"]] == [1, 2]
    assert [m["model_id"] for m in res["ranked_models"]] == [
        "tencent-hy4-preview",
        "deepseek-v4-pro",
    ]
    assert res["skipped_models"] == []


def test_compare_models_cost_auto_eligibility_and_shim_export() -> None:
    res = shim_compare(
        monthly_input_m_tokens=20,
        monthly_output_m_tokens=5,
        model_ids=None,
        require_china_filing=True,
        min_context_tokens=500_000,
        target_currency="CNY",
    )
    assert res["ranked_count"] >= 5
    costs = [m["compare_cost"] for m in res["ranked_models"]]
    assert costs == sorted(costs)
    skipped_ids = {m["model_id"] for m in res["skipped_models"]}
    assert "tencent-hy3" in skipped_ids
    assert "gpt-6.1-sol" in skipped_ids
    assert "gemini-3.8-flash" in skipped_ids


def test_compare_models_cost_skips_rule_conflict_gracefully() -> None:
    res = canonical_compare(
        monthly_input_m_tokens=50,
        monthly_output_m_tokens=10,
        model_ids=["qwen4-max-intl", "gemini-3.8-flash"],
        cache_hit_ratio=0.8,
        use_batch_api=True,
        target_currency="USD",
    )
    assert res["ranked_count"] == 1
    assert res["cheapest_model_id"] == "gemini-3.8-flash"
    assert res["savings_vs_second"] == pytest.approx(0.0)
    assert len(res["skipped_models"]) == 1
    assert res["skipped_models"][0]["model_id"] == "qwen4-max-intl"
    assert "不可叠加" in res["skipped_models"][0]["reason"]


def test_compare_models_cost_rejects_invalid_global_args() -> None:
    with pytest.raises(ValueError, match="target_currency"):
        canonical_compare(
            monthly_input_m_tokens=10,
            monthly_output_m_tokens=2,
            target_currency="EUR",
        )

    with pytest.raises(ValueError, match="non-negative"):
        canonical_compare(
            monthly_input_m_tokens=-5,
            monthly_output_m_tokens=2,
            target_currency="CNY",
        )
