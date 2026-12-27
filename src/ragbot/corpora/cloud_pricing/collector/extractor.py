"""双引擎结构化定价抽取与安全合并模块（Phase 8：打通采集到 models.json 自动入库）。

设计原则：
1. OpenRouter JSON 确定性抽取（零 LLM 成本）：直接读取 /api/v1/models 规范化快照，
   过滤 :free / 非对话模态，确定性换算 $/token -> $/1M，标记 channel_type="aggregator"。
2. 18 处原厂官方 HTML -> LLM 严格 JSON 抽取：仅对首次入库或文本变动的官方页调用
   Gemini/DeepSeek（temperature=0.0），强制区分国内 CNY 与国际 USD、未披露并发填 null。
3. 原厂优先安全合并：永远保留已有核心验证模型不被误删，更新同 ID 模型时保留人工核验规则字段。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ragbot.core.config import Settings, get_settings
from ragbot.corpora.cloud_pricing.collector.fetcher import FetchSnapshot
from ragbot.corpora.cloud_pricing.collector.sources import PricingSource

# OpenRouter 官方厂商前缀映射 -> (规范化 provider 名, 官方定价页参考链接)
_OPENROUTER_PREFIX_MAP: dict[str, tuple[str, str]] = {
    "openai": ("OpenAI", "https://developers.openai.com/api/docs/pricing"),
    "anthropic": ("Anthropic", "https://docs.anthropic.com/en/docs/about-claude/pricing"),
    "google": ("Google Gemini", "https://ai.google.dev/gemini-api/docs/pricing"),
    "x-ai": ("xAI", "https://docs.x.ai/docs/models"),
    "meta-llama": ("Meta", "https://llama.developer.meta.com/"),
    "mistralai": ("Mistral AI", "https://mistral.ai/pricing/"),
    "cohere": ("Cohere", "https://cohere.com/pricing"),
    "deepseek": ("DeepSeek", "https://api-docs.deepseek.com/quick_start/pricing/"),
    "qwen": ("Alibaba Cloud Bailian", "https://www.alibabacloud.com/help/zh/model-studio/model-pricing"),
    "z-ai": ("Zhipu AI", "https://open.bigmodel.cn/pricing"),
    "moonshotai": ("Moonshot Kimi", "https://platform.kimi.ai/docs/pricing/chat"),
    "minimax": ("MiniMax", "https://platform.minimaxi.com/document/Price"),
    "stepfun": ("StepFun", "https://platform.stepfun.com/docs/pricing/details"),
    "baidu": ("Baidu Qianfan", "https://cloud.baidu.com/doc/WENXINWORKSHOP/s/hlrk4akp7"),
    "bytedance": ("Volcengine Ark", "https://www.volcengine.com/docs/82379/1099320"),
    "bytedance-seed": ("Volcengine Ark", "https://www.volcengine.com/docs/82379/1099320"),
}

_SKIP_OPENROUTER_MARKERS = (
    ":free",
    ":beta",
    ":extended",
    ":nitro",
    ":floor",
    ":online",
    ":batch",
    ":tee",
    "embed",
    "rerank",
    "moderation",
    "guard",
    "whisper",
    "tts",
    "image",
    "audio",
    "realtime",
    "safeguard",
    "vision-only",
    "-batch",
    "-tee",
)

_DIGIT_HYPHEN_RE = re.compile(r"(?<=\d)-(?=\d)")

# 原厂官网自营品牌前缀白名单：防止百炼/千帆/TokenHub/MiniMax 页面中的第三方托管或竞品对比表跨厂商串标
_OWN_BRAND_PREFIXES: dict[str, tuple[str, ...]] = {
    "openai": ("gpt", "o1", "o3", "o4", "o5", "chat-latest", "codex"),
    "anthropic": ("claude",),
    "google_gemini": ("gemini", "gemma"),
    "xai_grok": ("grok",),
    "meta_llama": ("llama",),
    "cohere": ("command", "aya"),
    "deepseek": ("deepseek",),
    "alibaba_bailian_cn": ("qwen", "qwq", "qvq"),
    "alibaba_bailian_intl": ("qwen", "qwq", "qvq"),
    "volcengine_ark": ("doubao", "seed"),
    "tencent_hunyuan": ("hy", "hunyuan"),
    "zhipu_glm": ("glm", "chatglm", "codegeex"),
    "moonshot_kimi_cn": ("kimi", "moonshot"),
    "moonshot_kimi_intl": ("kimi", "moonshot"),
    "stepfun_step": ("step",),
    "minimax": ("minimax", "abab"),
    "baidu_qianfan": ("ernie", "qianfan"),
    "mistral": ("mistral", "codestral", "pixtral", "ministral", "devstral", "voxtral", "magistral"),
}


def _canonical_dedup_key(model_id: str) -> str:
    """将版本连字符与点号归一（如 claude-sonnet-5-6 <-> claude-sonnet-5.6），避免双站重复入库。"""
    return _DIGIT_HYPHEN_RE.sub(".", model_id.strip().lower())

_CURRENCY_CUES = ("$", "¥", "￥", "元", "USD", "CNY", "1M", "百万", "千", "token", "Token")
_VALID_CURRENCIES = {"USD", "CNY", "EUR"}
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_DATED_SUFFIX_RE = re.compile(r"-\d{4}-?\d{2}-?\d{2}$|-\d{8}$")

# 人工维护的核心规则字段：自动更新价格时绝不覆盖抹掉
_CURATED_RULE_FIELDS = (
    "scheduled_price_change",
    "batch_stackable_with_cache",
    "off_peak_discount_rate",
    "supports_off_peak_discount",
    "batch_discount_rate",
    "supports_batch",
    "data_residency_surcharge_rate",
    "explicit_cache_create_multiplier",
    "cache_write_1h_multiplier",
    "cache_storage_per_1m_per_hour",
    "context_tiers",
    "max_concurrency",
)


_PROVIDER_ALIASES: dict[str, str] = {
    "Kimi": "Moonshot Kimi",
    "kimi": "Moonshot Kimi",
}


def _normalize_provider(provider: str) -> str:
    cleaned = provider.strip()
    return _PROVIDER_ALIASES.get(cleaned, cleaned)


_FLAGSHIP_TIER_TOKENS = ("opus", "fable", "pro", "max", "ultra", "sonnet", "plus", "flash", "mini", "haiku", "lite")
_PENALIZED_MARKERS = ("preview", "exp", "experimental", "alpha", "beta", "thinking", "coder", "instruct")
_VERSION_RE = re.compile(r"(?<!\d)(\d+)(?:[.\-](\d+))?")


def _openrouter_rank_key(model: dict[str, Any]) -> tuple[int, tuple[int, int], int, int, str]:
    """按稳定性、版本号、旗舰档位与上下文窗口排序，避免按字母倒序误裁最新旗舰。"""
    mid = str(model.get("model_id") or "").lower()
    is_clean = 0 if any(tok in mid for tok in _PENALIZED_MARKERS) else 1

    best_ver = (0, 0)
    for m in _VERSION_RE.finditer(mid):
        major = int(m.group(1))
        if major > 50:
            # 过滤 2025/2026 日期或 32k/70b 等参数数字，仅保留模型代数
            continue
        minor = int(m.group(2)) if m.group(2) is not None else 0
        if (major, minor) > best_ver:
            best_ver = (major, minor)

    tier_score = 0
    for idx, tok in enumerate(_FLAGSHIP_TIER_TOKENS):
        if tok in mid:
            tier_score = len(_FLAGSHIP_TIER_TOKENS) - idx
            break

    ctx = int(model.get("context_window_tokens") or 0)
    return (is_clean, best_ver, tier_score, ctx, mid)


def _today_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return num


def _normalize_slug(raw_id: str) -> str:
    slug = raw_id.strip().lower().split("/", 1)[-1]
    slug = re.sub(r"[^a-z0-9.\-_]", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug


def extract_from_openrouter_snapshot(
    snapshot: FetchSnapshot,
    max_per_provider: int = 4,
    verified_at: str | None = None,
) -> list[dict[str, Any]]:
    """确定性解析 OpenRouter /api/v1/models 快照（零 LLM 成本），每厂商精选最多 max_per_provider 款主流模型。"""
    if not snapshot.ok or not snapshot.normalized_text.strip():
        return []

    stamp = verified_at or _today_iso()
    by_provider: dict[str, list[dict[str, Any]]] = {}
    seen_base_slugs: set[str] = set()

    for line in snapshot.normalized_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        raw_id = str(item.get("id") or "").strip().lower()
        if "/" not in raw_id:
            continue
        if any(marker in raw_id for marker in _SKIP_OPENROUTER_MARKERS):
            continue
        if raw_id.endswith((":batch", ":tee", "-batch", "-tee")):
            continue

        prefix = raw_id.split("/", 1)[0]
        mapping = _OPENROUTER_PREFIX_MAP.get(prefix)
        if not mapping:
            continue
        provider, official_url = mapping

        ctx = _to_float(item.get("context_length"))
        if ctx is None or ctx < 8192:
            continue

        p_in_tok = _to_float(item.get("prompt"))
        p_out_tok = _to_float(item.get("completion"))
        if p_in_tok is None or p_out_tok is None or p_in_tok <= 0 or p_out_tok <= 0:
            continue

        input_per_m = round(p_in_tok * 1_000_000, 4)
        output_per_m = round(p_out_tok * 1_000_000, 4)
        if not (0.001 <= input_per_m <= 500.0 and 0.001 <= output_per_m <= 1000.0):
            continue

        cache_read_tok = _to_float(item.get("input_cache_read"))
        cache_write_tok = _to_float(item.get("input_cache_write"))
        cache_hit_per_m = (
            round(cache_read_tok * 1_000_000, 4)
            if cache_read_tok is not None and cache_read_tok >= 0
            else input_per_m
        )

        prices: dict[str, float] = {
            "input": input_per_m,
            "cache_hit": cache_hit_per_m,
            "output": output_per_m,
        }
        if cache_write_tok is not None and cache_write_tok > 0:
            prices["cache_write_5m"] = round(cache_write_tok * 1_000_000, 4)

        slug = _normalize_slug(raw_id)
        base_slug = _DATED_SUFFIX_RE.sub("", slug)
        dedup_key = _canonical_dedup_key(base_slug)
        if not slug or dedup_key in seen_base_slugs:
            continue
        seen_base_slugs.add(dedup_key)

        display = f"{provider} {base_slug}"
        entry: dict[str, Any] = {
            "model_id": base_slug,
            "provider": provider,
            "display_name": display,
            "currency": "USD",
            "context_window_tokens": int(ctx),
            "max_concurrency": None,
            "china_filing_compliant": False,
            "region_edition": "global_intl",
            "channel_type": "aggregator",
            "source_id": snapshot.source_id,
            "supports_batch": False,
            "supports_kv_cache": cache_read_tok is not None and cache_read_tok >= 0,
            "supports_off_peak_discount": False,
            "off_peak_discount_rate": 1.0,
            "pricing_per_1m_tokens": prices,
            "source_url": official_url,
            "verified_at": stamp,
        }
        by_provider.setdefault(provider, []).append(entry)

    selected: list[dict[str, Any]] = []
    for provider in sorted(by_provider.keys()):
        candidates = sorted(
            by_provider[provider],
            key=_openrouter_rank_key,
            reverse=True,
        )
        selected.extend(candidates[:max_per_provider])
    return selected


_PRICE_TABLE_CUES = (
    "元/百万",
    "百万 tokens",
    "百万tokens",
    "per 1m",
    "模型名称",
    "hy4",
    "gemini",
    "doubao",
    "qwen",
    "ernie",
    "glm",
    "step-",
    "minimax",
    "kimi",
    "$",
    "¥",
    "￥",
    "元",
)


def _slice_pricing_text(text: str, max_chars: int = 36_000) -> str:
    """保留定价密集段落及完整表格上下文窗口（上限 36,000 字符），避免逐单元格 HTML 表格被截断。"""
    if len(text) <= max_chars:
        return text
    lines = text.splitlines()
    keep_idx: set[int] = set()
    for i, ln in enumerate(lines):
        low = ln.lower()
        if any(cue in low for cue in _PRICE_TABLE_CUES):
            for j in range(max(0, i - 2), min(len(lines), i + 16)):
                keep_idx.add(j)
    focused = "\n".join(lines[i] for i in sorted(keep_idx)) if keep_idx else text
    return focused[:max_chars]


def _parse_json_array(raw_content: str) -> list[dict[str, Any]]:
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = _FENCE_RE.sub("", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", cleaned)
        if not match:
            return []
        try:
            parsed = json.loads(match.group(1))
        except json.JSONDecodeError:
            return []
    if isinstance(parsed, dict) and isinstance(parsed.get("models"), list):
        return [m for m in parsed["models"] if isinstance(m, dict)]
    if isinstance(parsed, list):
        return [m for m in parsed if isinstance(m, dict)]
    return []


def _call_extractor_llm(
    prompt: str,
    settings: Settings,
    http_client: httpx.Client | None = None,
) -> str:
    endpoints = settings.get_llm_endpoints()
    if not endpoints:
        return ""
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=settings.llm_timeout_seconds)
    try:
        for ep in endpoints:
            url = ep.base_url.rstrip("/") + "/chat/completions"
            headers = {
                "Authorization": f"Bearer {ep.api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": ep.model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "你是严格的大模型官方定价表 JSON 抽取器。"
                            "只能依据给定网页正文抽取明确写出的价格，严禁编造或猜测任何数字；"
                            "仅输出合法 JSON 对象，格式为 {\"models\": [...]}。"
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
                "max_tokens": max(4096, settings.answer_max_tokens),
            }
            try:
                resp = client.post(url, headers=headers, json=payload, timeout=settings.llm_timeout_seconds)
                if resp.status_code != 200:
                    continue
                body = resp.json()
                content = (body.get("choices") or [{}])[0].get("message", {}).get("content") or ""
                if content.strip():
                    return content
            except (httpx.HTTPError, ValueError, KeyError, IndexError):
                continue
    finally:
        if own_client:
            client.close()
    return ""


def _sanitize_extracted_model(
    raw: dict[str, Any],
    source: PricingSource,
    verified_at: str,
) -> dict[str, Any] | None:
    mid = _normalize_slug(str(raw.get("model_id") or raw.get("display_name") or ""))
    if not mid:
        return None
    # 跳过批处理/TEE 变体马甲与内部占位符
    if mid.endswith(("-batch", "-tee")) or "internal-model" in mid:
        return None
    # 原厂源站仅收录本厂商自有品牌模型，避免托管平台/对比表将他厂旗舰错标到本厂名下
    allowed_prefixes = _OWN_BRAND_PREFIXES.get(source.source_id)
    if allowed_prefixes and not mid.startswith(allowed_prefixes):
        return None
    prices_raw = raw.get("pricing_per_1m_tokens")
    if not isinstance(prices_raw, dict):
        return None
    p_in = _to_float(prices_raw.get("input"))
    p_out = _to_float(prices_raw.get("output"))
    if p_in is None or p_out is None or p_in < 0 or p_out < 0:
        return None
    if p_in == 0 and p_out == 0:
        return None

    p_hit = _to_float(prices_raw.get("cache_hit"))
    prices: dict[str, float] = {
        "input": round(p_in, 4),
        "cache_hit": round(p_hit, 4) if p_hit is not None and p_hit >= 0 else round(p_in, 4),
        "output": round(p_out, 4),
    }
    for opt_k in ("cache_write_5m", "cache_write_1h"):
        opt_v = _to_float(prices_raw.get(opt_k))
        if opt_v is not None and opt_v >= 0:
            prices[opt_k] = round(opt_v, 4)

    ctx_raw = _to_float(raw.get("context_window_tokens"))
    ctx = int(ctx_raw) if ctx_raw is not None and ctx_raw >= 1024 else 128000

    currency = str(raw.get("currency") or source.currency).upper()
    if currency not in _VALID_CURRENCIES:
        currency = source.currency

    # 国内站如果 model_id 与国际站容易撞名，统一加 -cn 后缀隔离币种与备案口径
    if source.region_edition == "cn_mainland" and currency == "CNY" and not mid.endswith("-cn"):
        mid = f"{mid}-cn"

    conc_raw = _to_float(raw.get("max_concurrency"))
    max_conc = int(conc_raw) if conc_raw is not None and conc_raw > 0 else None

    entry: dict[str, Any] = {
        "model_id": mid,
        "provider": _normalize_provider(source.provider),
        "display_name": str(raw.get("display_name") or mid).strip(),
        "currency": currency,
        "context_window_tokens": ctx,
        "max_concurrency": max_conc,
        "china_filing_compliant": bool(source.china_filing_compliant),
        "region_edition": source.region_edition,
        "channel_type": source.channel_type,
        "source_id": source.source_id,
        "supports_batch": bool(raw.get("supports_batch", False)),
        "supports_kv_cache": bool(raw.get("supports_kv_cache", p_hit is not None)),
        "supports_off_peak_discount": bool(raw.get("supports_off_peak_discount", False)),
        "off_peak_discount_rate": _to_float(raw.get("off_peak_discount_rate")) or 1.0,
        "pricing_per_1m_tokens": prices,
        "source_url": source.url,
        "verified_at": verified_at,
    }
    return entry


def extract_from_html_snapshot(
    source: PricingSource,
    snapshot: FetchSnapshot,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    verified_at: str | None = None,
) -> list[dict[str, Any]]:
    """使用 Gemini/DeepSeek 从原厂官方 HTML 去噪快照中抽取标准 models.json 条目。"""
    if not snapshot.ok or len(snapshot.normalized_text) < 200:
        return []
    if not any(cue in snapshot.normalized_text for cue in _CURRENCY_CUES):
        return []

    cfg = settings or get_settings()
    if not cfg.get_llm_endpoints():
        return []

    excerpt = _slice_pricing_text(snapshot.normalized_text)
    stamp = verified_at or _today_iso()
    prompt = (
        f"厂商：{source.provider}\n"
        f"版本区域：{source.region_edition}（默认币种：{source.currency}）\n"
        f"官方来源：{source.url}\n\n"
        "请从下方网页正文中抽取最多 8 款主流文本对话/推理大模型 API 定价（优先包含 Flash/Mini/Lite/Standard/Pro 档位）。\n"
        "严格要求：\n"
        "1. 所有价格必须统一换算为「每 1M（百万）Tokens」；如果原文写的是「每千 Tokens / 1K」，请乘以 1000。\n"
        "2. 仅抽取属于本厂商自有品牌的模型，严禁抽取同一页面中托管的第三方厂商模型或竞品对比行；未明确写出缓存命中价时可省略 cache_hit，未明确写出并发上限时 max_concurrency 必须填 null，严禁编造。\n"
        "3. 若原文明确给出最新型号（如 hy4-flash / Hy4.1 flash、glm-5.3-flash、glm-5.4、step-5、doubao-...、ernie-5.5-flash），务必完整保留官方 model_id 与真实 display_name。\n"
        "4. 只返回 JSON 对象 {\"models\": [ ... ]}，每项字段：\n"
        "   model_id (小写连字符), display_name, currency (USD/CNY/EUR), context_window_tokens (整数),\n"
        "   max_concurrency (整数或null), supports_batch (bool), supports_kv_cache (bool),\n"
        "   supports_off_peak_discount (bool), pricing_per_1m_tokens ({input, cache_hit?, output, cache_write_5m?, cache_write_1h?})。\n"
        "5. 若正文没有明确的模型 API 单价表（如纯 JS 空壳页面），返回 {\"models\": []}。\n\n"
        f"【网页正文】\n{excerpt}"
    )

    raw_reply = _call_extractor_llm(prompt, settings=cfg, http_client=http_client)
    if not raw_reply:
        return []

    parsed = _parse_json_array(raw_reply)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_item in parsed[:8]:
        clean = _sanitize_extracted_model(raw_item, source=source, verified_at=stamp)
        if clean and clean["model_id"] not in seen:
            seen.add(clean["model_id"])
            results.append(clean)
    return results


def extract_models_from_snapshot(
    source: PricingSource,
    snapshot: FetchSnapshot,
    settings: Settings | None = None,
    http_client: httpx.Client | None = None,
    verified_at: str | None = None,
) -> list[dict[str, Any]]:
    """按采集源 fetch_mode 自动路由到确定性 JSON 抽取或原厂 HTML 结构化抽取。"""
    if source.fetch_mode == "json_api":
        return extract_from_openrouter_snapshot(snapshot, verified_at=verified_at)
    return extract_from_html_snapshot(
        source=source,
        snapshot=snapshot,
        settings=settings,
        http_client=http_client,
        verified_at=verified_at,
    )


def merge_models_registry(
    existing_registry: dict[str, Any],
    extracted_models: list[dict[str, Any]],
    verified_at: str | None = None,
) -> dict[str, Any]:
    """安全合并候选模型到 models.json 注册表。

    保障措施：
    1. 永远保留原有全部已收录模型（绝不因某个源站抓取失败而删除旧模型）；
    2. 同 model_id 优先采用原厂（first_party）数据覆盖聚合平台（aggregator）；
    3. 更新已有 model_id 时保留人工核验的规则字段（调价预警、互斥规则、阶梯档位等）。
    """
    stamp = verified_at or _today_iso()
    existing_list = list(existing_registry.get("models") or [])
    merged_by_id: dict[str, dict[str, Any]] = {}
    dedup_to_existing: dict[str, str] = {}
    original_order: list[str] = []

    for m in existing_list:
        mid = str(m["model_id"]).lower()
        normalized = dict(m)
        normalized["provider"] = _normalize_provider(str(normalized.get("provider") or ""))
        merged_by_id[mid] = normalized
        dedup_to_existing[_canonical_dedup_key(mid)] = mid
        original_order.append(mid)

    # 先按 channel_type 排序：aggregator 在前，first_party 在后，确保原厂价格最终胜出
    ordered_extracted = sorted(
        extracted_models,
        key=lambda m: (0 if m.get("channel_type") == "aggregator" else 1, str(m.get("model_id", ""))),
    )

    new_keys: dict[str, dict[str, Any]] = {}
    for cand in ordered_extracted:
        mid = str(cand.get("model_id") or "").strip().lower()
        if not mid:
            continue
        dkey = _canonical_dedup_key(mid)
        existing_key = mid if mid in merged_by_id else dedup_to_existing.get(dkey)
        if existing_key is not None:
            base = dict(merged_by_id[existing_key])
            # 原厂核心手工维护的模型若已有数据，仅在同源 first_party 抽取时刷新价格，避免聚合价覆盖原厂特调价
            if cand.get("channel_type") == "aggregator" and base.get("channel_type", "first_party") != "aggregator":
                continue
            # 保护 12 款核心基准模型（source_id=None）：若新候选币种或版本区域不同，另建 -cn 独立条目而不覆盖基准
            is_curated_baseline = base.get("source_id") is None and base.get("channel_type", "first_party") == "first_party"
            diff_currency_or_region = (
                str(cand.get("currency") or "").upper() != str(base.get("currency") or "").upper()
                or str(cand.get("region_edition") or "") != str(base.get("region_edition") or "")
            )
            if is_curated_baseline and diff_currency_or_region:
                alt_mid = mid
                if str(cand.get("region_edition") or "") == "cn_mainland" and not alt_mid.endswith("-cn"):
                    alt_mid = f"{alt_mid}-cn"
                elif not alt_mid.endswith("-intl"):
                    alt_mid = f"{alt_mid}-intl"
                item_copy = dict(cand)
                item_copy["model_id"] = alt_mid
                item_copy["provider"] = _normalize_provider(str(item_copy.get("provider") or ""))
                new_keys[_canonical_dedup_key(alt_mid)] = item_copy
                continue
            updated = dict(cand)
            updated["model_id"] = base["model_id"]
            for field_name in _CURATED_RULE_FIELDS:
                if field_name in base:
                    updated[field_name] = base[field_name]
            merged_by_id[existing_key] = updated
        else:
            item_copy = dict(cand)
            item_copy["provider"] = _normalize_provider(str(item_copy.get("provider") or ""))
            new_keys[dkey] = item_copy

    final_models = [merged_by_id[k] for k in original_order]
    final_models.extend(
        sorted(new_keys.values(), key=lambda m: (str(m.get("provider", "")), str(m.get("model_id", ""))))
    )

    result = dict(existing_registry)
    result["verified_at"] = stamp
    result["models"] = final_models
    return result
