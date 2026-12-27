"""Deterministic pricing & compliance tools for ragbot (public cloud_pricing corpus).

Design principle:
- Let the LLM understand user intent and call these tools.
- Never let the LLM do arithmetic or guess compliance eligibility in prose.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _default_billing_date() -> str:
    """动态返回当前 UTC 日期（YYYY-MM-DD），确保线上跨年调价自动生效。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

# 默认指向物理隔离的公开语料目录 data/public/cloud_pricing/models.json
REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_MODELS_PATH = REPO_ROOT / "data" / "public" / "cloud_pricing" / "models.json"


def load_models_registry(models_path: Optional[Path] = None) -> Dict[str, Any]:
    """加载公开版模型注册表（models.json）。"""
    path = Path(models_path) if models_path else DEFAULT_MODELS_PATH
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _find_model(model_id: str, registry: Dict[str, Any]) -> Dict[str, Any]:
    """精确匹配 model_id（大小写不敏感）；未收录模型立即抛错拦截幻觉。"""
    for m in registry["models"]:
        if m["model_id"].lower() == model_id.strip().lower():
            return m
    valid_ids = [m["model_id"] for m in registry["models"]]
    raise ValueError(f"Unknown model_id '{model_id}'. Available: {valid_ids}")


def _validate_pricing_inputs(
    monthly_input_m_tokens: float,
    monthly_output_m_tokens: float,
    cache_hit_ratio: float,
    cache_write_m_tokens: float,
    cache_write_ttl: str,
    cache_storage_m_tokens_hours: float,
    avg_input_tokens_per_request: Optional[int],
    billing_date: str,
) -> str:
    """统一校验计费与比价工具的全局入参，非法值立即抛错避免被静默吞掉。"""
    # 入参边界护栏：拒绝负数 Token 与非法缓存命中率
    if monthly_input_m_tokens < 0 or monthly_output_m_tokens < 0:
        raise ValueError("Token volumes must be non-negative.")
    if not (0.0 <= cache_hit_ratio <= 1.0):
        raise ValueError("cache_hit_ratio must be between 0.0 and 1.0.")
    if cache_write_m_tokens < 0 or cache_storage_m_tokens_hours < 0:
        raise ValueError("Cache write and storage volumes must be non-negative.")

    ttl = cache_write_ttl.strip().lower()
    if ttl not in {"5m", "1h"}:
        raise ValueError("cache_write_ttl must be '5m' or '1h'.")

    if avg_input_tokens_per_request is not None and avg_input_tokens_per_request <= 0:
        raise ValueError("avg_input_tokens_per_request must be positive.")

    # 校验账单日期是否为合法 ISO 格式（YYYY-MM-DD）
    date.fromisoformat(billing_date)
    return ttl


def estimate_monthly_api_cost(
    model_id: str,
    monthly_input_m_tokens: float,
    monthly_output_m_tokens: float,
    cache_hit_ratio: float = 0.0,
    use_off_peak: bool = False,
    use_batch_api: bool = False,
    use_data_residency: bool = False,
    billing_date: Optional[str] = None,
    target_currency: Optional[str] = None,
    models_path: Optional[Path] = None,
    cache_write_m_tokens: float = 0.0,
    cache_write_ttl: str = "5m",
    cache_storage_m_tokens_hours: float = 0.0,
    avg_input_tokens_per_request: Optional[int] = None,
) -> Dict[str, Any]:
    """Deterministically estimate monthly LLM API cost with full rule checks.

    Args:
        model_id: Exact model_id from data/public/cloud_pricing/models.json.
        monthly_input_m_tokens: Monthly total input volume in millions of tokens.
        monthly_output_m_tokens: Monthly total output volume in millions of tokens.
        cache_hit_ratio: Fraction of input tokens hitting KV/prompt cache (0.0 to 1.0).
        use_off_peak: Whether workload runs during off-peak window (DeepSeek 50% off).
        use_batch_api: Whether workload uses 24h async Batch API.
        use_data_residency: Whether regional data residency surcharge applies (OpenAI +10%).
        billing_date: ISO date (YYYY-MM-DD) used to resolve scheduled price changes.
        target_currency: Optional 'USD' or 'CNY' conversion using registry fx_reference.
        cache_write_m_tokens: Monthly explicit cache write volume in millions of tokens.
        cache_write_ttl: Explicit cache TTL tier ('5m' or '1h').
        cache_storage_m_tokens_hours: Cached token storage in (million tokens * hours).
        avg_input_tokens_per_request: Typical single-request input length for tiered jump.
    """
    effective_billing_date = (billing_date or "").strip() or _default_billing_date()
    ttl = _validate_pricing_inputs(
        monthly_input_m_tokens=monthly_input_m_tokens,
        monthly_output_m_tokens=monthly_output_m_tokens,
        cache_hit_ratio=cache_hit_ratio,
        cache_write_m_tokens=cache_write_m_tokens,
        cache_write_ttl=cache_write_ttl,
        cache_storage_m_tokens_hours=cache_storage_m_tokens_hours,
        avg_input_tokens_per_request=avg_input_tokens_per_request,
        billing_date=effective_billing_date,
    )

    registry = load_models_registry(models_path)
    model = _find_model(model_id, registry)
    warnings: List[str] = []
    applied_rules: List[str] = []

    # 1. 按账单日期解析生效单价、缓存存储单价与阶梯档位（如 Gemini 3.8 Flash 2027-01-01 调价）
    bill_dt = date.fromisoformat(effective_billing_date)
    prices = dict(model["pricing_per_1m_tokens"])
    storage_unit_price = float(model.get("cache_storage_per_1m_per_hour", 0.0))
    active_tiers = model.get("context_tiers")

    scheduled = model.get("scheduled_price_change")
    if scheduled and bill_dt >= date.fromisoformat(scheduled["effective_date"]):
        prices = dict(scheduled["pricing_per_1m_tokens"])
        if "cache_storage_per_1m_per_hour" in scheduled:
            storage_unit_price = float(scheduled["cache_storage_per_1m_per_hour"])
        if "context_tiers" in scheduled:
            active_tiers = scheduled["context_tiers"]
        warnings.append(
            f"已触发 {scheduled['effective_date']} 生效的调价方案（{model['display_name']} 价格已更新）。"
        )

    # 2. 阶梯计价：单次请求上下文越过阈值后整次请求全量跳档（RULE-ALI-TIERED-ALL）
    if avg_input_tokens_per_request is not None:
        max_window = model["context_window_tokens"]
        if avg_input_tokens_per_request > max_window:
            raise ValueError(
                f"单次请求上下文超出 {model['display_name']} 最大窗口"
                f"（{avg_input_tokens_per_request:,} > {max_window:,}）。"
            )
        if active_tiers:
            sorted_tiers = sorted(active_tiers, key=lambda t: t["max_input_tokens"])
            matched_tier = None
            for tier in sorted_tiers:
                if avg_input_tokens_per_request <= tier["max_input_tokens"]:
                    matched_tier = tier
                    break
            if matched_tier is None:
                matched_tier = sorted_tiers[-1]
                warnings.append(
                    f"单次请求长度（{avg_input_tokens_per_request:,} tokens）超出已配置最高档位上限，"
                    f"已按最高档 ≤{matched_tier['max_input_tokens']:,} 单价估算。"
                )
            prices = {**prices, **matched_tier["pricing_per_1m_tokens"]}
            applied_rules.append(
                f"阶梯全量跳档（单次请求 {avg_input_tokens_per_request:,} tokens，"
                f"适用 ≤{matched_tier['max_input_tokens']:,} 档单价）"
            )

    # 3. 校验折扣互斥规则（如阿里云百炼 / Kimi 的 Batch 与缓存读/写/存储均不可叠加）
    effective_cache_ratio = cache_hit_ratio
    if use_batch_api:
        if not model.get("supports_batch", False):
            raise ValueError(f"{model['display_name']} 不支持 Batch API 折扣。")
        if (
            cache_hit_ratio > 0
            or cache_write_m_tokens > 0
            or cache_storage_m_tokens_hours > 0
        ) and not model.get("batch_stackable_with_cache", True):
            raise ValueError(
                f"规则冲突：{model['provider']} 的 Batch 折扣与缓存命中不可叠加，请二选一。"
            )

    if use_off_peak and not model.get("supports_off_peak_discount", False):
        warnings.append(f"{model['display_name']} 无错峰折扣政策，已按标准单价计算。")

    # 4. 计算基础 Token 费用（未命中输入 + 缓存命中输入 + 输出）
    cached_in_m = monthly_input_m_tokens * effective_cache_ratio
    uncached_in_m = monthly_input_m_tokens * (1.0 - effective_cache_ratio)

    input_cost = uncached_in_m * prices["input"]
    cache_cost = cached_in_m * prices["cache_hit"]
    output_cost = monthly_output_m_tokens * prices["output"]

    # 5. 计算显式缓存写入费（按直写单价 -> 对应 TTL 倍率 -> 标准输入价兜底）与缓存存储费
    write_key = f"cache_write_{ttl}"
    if write_key in prices:
        cache_write_unit_price = float(prices[write_key])
    elif ttl == "5m" and model.get("explicit_cache_create_multiplier") is not None:
        cache_write_unit_price = round(
            float(prices["input"]) * float(model["explicit_cache_create_multiplier"]), 6
        )
    elif ttl == "1h" and model.get("cache_write_1h_multiplier") is not None:
        cache_write_unit_price = round(
            float(prices["input"]) * float(model["cache_write_1h_multiplier"]), 6
        )
    else:
        cache_write_unit_price = float(prices["input"])
        if cache_write_m_tokens > 0:
            warnings.append(
                f"{model['display_name']} 未配置 {ttl} 显式缓存写入单价，已按标准输入价 {cache_write_unit_price}/1M 估算。"
            )

    cache_write_cost = cache_write_m_tokens * cache_write_unit_price
    if cache_write_m_tokens > 0:
        applied_rules.append(
            f"显式缓存写入（TTL={ttl}，单价 {cache_write_unit_price}/1M）"
        )

    cache_storage_cost = cache_storage_m_tokens_hours * storage_unit_price
    if cache_storage_m_tokens_hours > 0:
        if storage_unit_price == 0.0:
            warnings.append(
                f"{model['display_name']} 未配置缓存存储费单价，存储费按 0 计算，请核对官网条款。"
            )
        else:
            applied_rules.append(
                f"缓存存储费（单价 {storage_unit_price}/1M·小时）"
            )

    subtotal = input_cost + cache_cost + output_cost + cache_write_cost + cache_storage_cost

    # 6. 叠乘错峰折扣、Batch 折扣与数据驻留加价系数
    multiplier = 1.0

    if use_off_peak and model.get("supports_off_peak_discount", False):
        rate = model.get("off_peak_discount_rate", 0.50)
        multiplier *= rate
        applied_rules.append(f"错峰折扣 ×{rate}")

    if use_batch_api and model.get("supports_batch", False):
        rate = model.get("batch_discount_rate", 0.50)
        multiplier *= rate
        applied_rules.append(f"Batch 异步折扣 ×{rate} (24h SLA)")

    if use_data_residency:
        surcharge = model.get("data_residency_surcharge_rate", 0.0)
        if surcharge > 0:
            multiplier *= (1.0 + surcharge)
            applied_rules.append(f"数据驻留加价 +{int(surcharge * 100)}%")
        else:
            warnings.append(f"{model['display_name']} 未配置数据驻留加价项，请核对官网条款。")

    total_native = round(subtotal * multiplier, 4)
    native_currency = model["currency"]

    result: Dict[str, Any] = {
        "model_id": model["model_id"],
        "provider": model["provider"],
        "display_name": model["display_name"],
        "billing_date": effective_billing_date,
        "currency": native_currency,
        "breakdown": {
            "uncached_input_m_tokens": round(uncached_in_m, 4),
            "cached_input_m_tokens": round(cached_in_m, 4),
            "output_m_tokens": round(monthly_output_m_tokens, 4),
            "cache_write_m_tokens": round(cache_write_m_tokens, 4),
            "cache_write_ttl": ttl,
            "cache_write_unit_price": round(cache_write_unit_price, 6),
            "cache_write_cost": round(cache_write_cost, 4),
            "cache_storage_m_tokens_hours": round(cache_storage_m_tokens_hours, 4),
            "cache_storage_unit_price": round(storage_unit_price, 6),
            "cache_storage_cost": round(cache_storage_cost, 4),
            "unit_prices_per_1m": prices,
            "subtotal_before_adjustments": round(subtotal, 4),
            "multiplier": round(multiplier, 4),
        },
        "total_monthly_cost": total_native,
        "applied_rules": applied_rules,
        "warnings": warnings,
        "source_url": model["source_url"],
    }

    # 7. 可选跨币种参考汇率折算（USD <-> CNY）
    if target_currency and target_currency.upper() != native_currency:
        fx = registry["fx_reference"]["USD_to_CNY"]
        tgt = target_currency.upper()
        if native_currency == "USD" and tgt == "CNY":
            converted = round(total_native * fx, 2)
        elif native_currency == "CNY" and tgt == "USD":
            converted = round(total_native / fx, 2)
        else:
            raise ValueError(f"Unsupported target_currency: {target_currency}")
        result["converted_currency"] = tgt
        result["converted_monthly_cost"] = converted
        result["fx_used"] = fx

    return result


def compare_models_cost(
    monthly_input_m_tokens: float,
    monthly_output_m_tokens: float,
    model_ids: Optional[List[str]] = None,
    require_china_filing: bool = False,
    min_context_tokens: int = 0,
    min_concurrency: int = 0,
    cache_hit_ratio: float = 0.0,
    cache_write_m_tokens: float = 0.0,
    cache_write_ttl: str = "5m",
    cache_storage_m_tokens_hours: float = 0.0,
    avg_input_tokens_per_request: Optional[int] = None,
    use_off_peak: bool = False,
    use_batch_api: bool = False,
    use_data_residency: bool = False,
    billing_date: Optional[str] = None,
    target_currency: str = "CNY",
    models_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Deterministically price, filter, and rank multiple models in one currency.

    Prevents the LLM from flipping price comparison direction due to prior intuition
    (e.g., PUB-06) by returning an explicitly sorted ranking and savings delta.
    """
    # 先校验全局参数，避免非法币种或负数用量在循环中被误归类为单模型 skipped
    tgt_currency = target_currency.strip().upper()
    if tgt_currency not in {"CNY", "USD"}:
        raise ValueError(f"Unsupported target_currency: {target_currency}")

    effective_billing_date = (billing_date or "").strip() or _default_billing_date()
    ttl = _validate_pricing_inputs(
        monthly_input_m_tokens=monthly_input_m_tokens,
        monthly_output_m_tokens=monthly_output_m_tokens,
        cache_hit_ratio=cache_hit_ratio,
        cache_write_m_tokens=cache_write_m_tokens,
        cache_write_ttl=cache_write_ttl,
        cache_storage_m_tokens_hours=cache_storage_m_tokens_hours,
        avg_input_tokens_per_request=avg_input_tokens_per_request,
        billing_date=effective_billing_date,
    )

    skipped_models: List[Dict[str, str]] = []
    candidate_ids: List[str] = []

    if model_ids is None:
        eligibility = check_model_eligibility(
            require_china_filing=require_china_filing,
            min_context_tokens=min_context_tokens,
            min_concurrency=min_concurrency,
            require_batch_api=use_batch_api,
            models_path=models_path,
        )
        candidate_ids = [m["model_id"] for m in eligibility["eligible_models"]]
        for m in eligibility["rejected_models"]:
            skipped_models.append({
                "model_id": m["model_id"],
                "reason": "；".join(m["reasons"]),
            })
    else:
        # 显式传入列表时按原顺序去重，避免同一模型重复计入排名
        seen = set()
        for mid in model_ids:
            key = mid.strip().lower()
            if key and key not in seen:
                seen.add(key)
                candidate_ids.append(mid)

    ranked_models: List[Dict[str, Any]] = []
    for mid in candidate_ids:
        try:
            res = estimate_monthly_api_cost(
                model_id=mid,
                monthly_input_m_tokens=monthly_input_m_tokens,
                monthly_output_m_tokens=monthly_output_m_tokens,
                cache_hit_ratio=cache_hit_ratio,
                use_off_peak=use_off_peak,
                use_batch_api=use_batch_api,
                use_data_residency=use_data_residency,
                billing_date=effective_billing_date,
                target_currency=tgt_currency,
                models_path=models_path,
                cache_write_m_tokens=cache_write_m_tokens,
                cache_write_ttl=ttl,
                cache_storage_m_tokens_hours=cache_storage_m_tokens_hours,
                avg_input_tokens_per_request=avg_input_tokens_per_request,
            )
        except ValueError as exc:
            # 单模型规则冲突（如 Batch+缓存互斥、超出上下文窗口）跳过并保留原因，不中断整体比价
            skipped_models.append({"model_id": mid, "reason": str(exc)})
            continue

        compare_cost = round(
            float(res.get("converted_monthly_cost", res["total_monthly_cost"])), 2
        )
        ranked_models.append({
            "rank": 0,
            "model_id": res["model_id"],
            "display_name": res["display_name"],
            "provider": res["provider"],
            "native_currency": res["currency"],
            "total_monthly_cost": res["total_monthly_cost"],
            "compare_cost": compare_cost,
            "applied_rules": res["applied_rules"],
            "warnings": res["warnings"],
            "source_url": res["source_url"],
        })

    # 按统一币种月费升序排列，同价时按 model_id 字母序保证结果完全确定
    ranked_models.sort(key=lambda item: (item["compare_cost"], item["model_id"]))
    for idx, item in enumerate(ranked_models, start=1):
        item["rank"] = idx

    cheapest_model_id = ranked_models[0]["model_id"] if ranked_models else None
    savings_vs_second = (
        round(ranked_models[1]["compare_cost"] - ranked_models[0]["compare_cost"], 2)
        if len(ranked_models) >= 2
        else 0.0
    )

    return {
        "status": "ok",
        "target_currency": tgt_currency,
        "billing_date": effective_billing_date,
        "cheapest_model_id": cheapest_model_id,
        "savings_vs_second": savings_vs_second,
        "ranked_count": len(ranked_models),
        "ranked_models": ranked_models,
        "skipped_models": skipped_models,
    }


def check_model_eligibility(
    require_china_filing: bool = False,
    min_context_tokens: int = 0,
    min_concurrency: int = 0,
    require_batch_api: bool = False,
    require_realtime: bool = False,
    models_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Filter models against hard compliance and technical constraints.

    Returns both eligible models and explicit rejection reasons for disqualified models
    so the Agent never hallucinates capability or violates compliance rules.
    """
    registry = load_models_registry(models_path)
    eligible: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []

    # 实时对话与 24h 异步 Batch SLA 天然冲突护栏
    if require_batch_api and require_realtime:
        return {
            "status": "conflict",
            "message": "需求冲突：Batch API 为 24 小时异步任务，不能用于低延迟实时对话场景。",
            "eligible_models": [],
            "rejected_models": [],
        }

    for m in registry["models"]:
        reasons: List[str] = []

        if require_china_filing and not m.get("china_filing_compliant", False):
            reasons.append("未满足中国大陆境内备案合规要求（海外模型不可直连国内面向公众业务）")

        if m["context_window_tokens"] < min_context_tokens:
            reasons.append(
                f"上下文窗口不足（{m['context_window_tokens']:,} < 需求 {min_context_tokens:,}）"
            )

        # 未披露并发上限的模型显式淘汰并提示人工核对，防止大模型编造 QPS
        if min_concurrency > 0:
            max_conc = m.get("max_concurrency")
            if max_conc is None:
                reasons.append("官网公开表未披露明确并发上限，需人工核对配额")
            elif max_conc < min_concurrency:
                reasons.append(f"并发上限不足（{max_conc} < 需求 {min_concurrency}）")

        if require_batch_api and not m.get("supports_batch", False):
            reasons.append("不支持 Batch 异步批处理折扣")

        if reasons:
            rejected.append({
                "model_id": m["model_id"],
                "display_name": m["display_name"],
                "provider": m["provider"],
                "reasons": reasons,
            })
        else:
            eligible.append({
                "model_id": m["model_id"],
                "display_name": m["display_name"],
                "provider": m["provider"],
                "currency": m["currency"],
                "context_window_tokens": m["context_window_tokens"],
                "pricing_per_1m_tokens": m["pricing_per_1m_tokens"],
                "source_url": m["source_url"],
            })

    return {
        "status": "ok",
        "eligible_count": len(eligible),
        "eligible_models": eligible,
        "rejected_models": rejected,
    }
