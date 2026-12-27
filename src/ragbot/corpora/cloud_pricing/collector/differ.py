"""快照 Diff 计算与价格 Patch 异常波动熔断校验模块（Human-in-the-Loop 核心护栏）。

为什么绝不能让爬虫抓完直接写死覆盖 models.json？
- 官网表格经常在"每千 Token"与"每百万 Token"之间切换，一旦错抽就会造成 1000 倍算费事故！
- validate_price_patch 强制校验：① 字段完整性与非负合法性；② 单价突变 >5× 硬熔断告警；
  ③ 模型条目批量丢失（>20%）硬熔断告警——触发任一告警立即中止自动开 PR 并直推 Grok Bot 告警。
"""

from __future__ import annotations

import difflib
from dataclasses import asdict, dataclass, field
from typing import Any

from ragbot.corpora.cloud_pricing.collector.fetcher import FetchSnapshot

VALID_CURRENCIES = {"USD", "CNY", "EUR"}
# 仅用于异常熔断的跨币种量级对齐参考汇率（折算为 USD 后再比较 >5× 突变，避免 OpenRouter USD -> 国内原厂 CNY 升级误熔断）
_FX_TO_USD = {"USD": 1.0, "CNY": 1.0 / 7.2, "EUR": 1.08}
REQUIRED_MODEL_FIELDS = ("model_id", "provider", "currency", "context_window_tokens", "pricing_per_1m_tokens")


@dataclass
class SnapshotDiff:
    """单个采集源两次规范化快照之间的差异摘要。"""

    source_id: str
    provider: str
    changed: bool
    is_new: bool
    old_sha256: str
    new_sha256: str
    unified_diff: str
    added_lines: int
    removed_lines: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_snapshot_diff(
    old_snap: FetchSnapshot | None,
    new_snap: FetchSnapshot,
    max_lines: int = 120,
) -> SnapshotDiff:
    """对比旧快照与新快照的规范化文本，输出截断可控的 unified diff。"""
    if old_snap is None:
        new_lines = new_snap.normalized_text.splitlines()
        return SnapshotDiff(
            source_id=new_snap.source_id,
            provider=new_snap.provider,
            changed=True,
            is_new=True,
            old_sha256="",
            new_sha256=new_snap.content_sha256,
            unified_diff=f"[NEW SNAPSHOT] {len(new_lines)} lines captured from {new_snap.url}",
            added_lines=len(new_lines),
            removed_lines=0,
        )

    if old_snap.content_sha256 == new_snap.content_sha256:
        return SnapshotDiff(
            source_id=new_snap.source_id,
            provider=new_snap.provider,
            changed=False,
            is_new=False,
            old_sha256=old_snap.content_sha256,
            new_sha256=new_snap.content_sha256,
            unified_diff="",
            added_lines=0,
            removed_lines=0,
        )

    diff_iter = list(
        difflib.unified_diff(
            old_snap.normalized_text.splitlines(),
            new_snap.normalized_text.splitlines(),
            fromfile=f"{old_snap.source_id}@prev",
            tofile=f"{new_snap.source_id}@curr",
            lineterm="",
            n=2,
        )
    )
    added = sum(1 for ln in diff_iter if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_iter if ln.startswith("-") and not ln.startswith("---"))
    truncated = diff_iter[:max_lines]
    if len(diff_iter) > max_lines:
        truncated.append(f"... (diff truncated, {len(diff_iter) - max_lines} more lines)")

    return SnapshotDiff(
        source_id=new_snap.source_id,
        provider=new_snap.provider,
        changed=True,
        is_new=False,
        old_sha256=old_snap.content_sha256,
        new_sha256=new_snap.content_sha256,
        unified_diff="\n".join(truncated),
        added_lines=added,
        removed_lines=removed,
    )


@dataclass
class AnomalyReport:
    """候选 models.json Patch 校验与异常波动熔断报告。"""

    ok: bool
    anomalies: list[str] = field(default_factory=list)
    diff_summary: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_price_patch(
    old_models: list[dict[str, Any]],
    candidate_models: list[dict[str, Any]],
    max_price_ratio: float = 5.0,
    max_drop_ratio: float = 0.2,
) -> AnomalyReport:
    """对候选 models.json 执行 Schema 合法性与 >5× 价格突变/批量误删熔断检查。"""
    anomalies: list[str] = []
    diff_summary: list[str] = []

    if not candidate_models:
        anomalies.append("候选 models.json 为空列表，疑似解析失败，已拦截。")
        return AnomalyReport(ok=False, anomalies=anomalies, diff_summary=diff_summary)

    old_map = {str(m["model_id"]).lower(): m for m in old_models if "model_id" in m}
    cand_map: dict[str, dict[str, Any]] = {}

    for m in candidate_models:
        mid = str(m.get("model_id") or "").strip()
        if not mid:
            anomalies.append("存在缺失 model_id 的模型条目。")
            continue
        key = mid.lower()
        if key in cand_map:
            anomalies.append(f"候选清单中出现重复 model_id：{mid}")
            continue
        cand_map[key] = m

        for req in REQUIRED_MODEL_FIELDS:
            if req not in m or m[req] is None:
                anomalies.append(f"{mid}: 缺少必填字段 '{req}'。")
        currency = str(m.get("currency") or "").upper()
        if currency and currency not in VALID_CURRENCIES:
            anomalies.append(f"{mid}: 非法币种 '{currency}'（仅允许 {sorted(VALID_CURRENCIES)}）。")

        ctx = m.get("context_window_tokens")
        if not isinstance(ctx, (int, float)) or ctx <= 0:
            anomalies.append(f"{mid}: context_window_tokens 必须为正数（当前={ctx}）。")

        prices = m.get("pricing_per_1m_tokens")
        if not isinstance(prices, dict):
            anomalies.append(f"{mid}: pricing_per_1m_tokens 必须为字典对象。")
            continue

        for p_key in ("input", "cache_hit", "output"):
            if p_key not in prices:
                continue
            val = prices[p_key]
            if not isinstance(val, (int, float)) or val < 0:
                anomalies.append(f"{mid}: 单价 {p_key} 非法或为负数（当前={val}）。")

    # 检查现有模型是否被大面积误删
    if old_map:
        missing_ids = sorted(set(old_map.keys()) - set(cand_map.keys()))
        drop_ratio = len(missing_ids) / len(old_map)
        if drop_ratio > max_drop_ratio:
            anomalies.append(
                f"批量删除熔断：缺失 {len(missing_ids)}/{len(old_map)} 款已有模型"
                f"（{drop_ratio:.1%} > 阈值 {max_drop_ratio:.0%}），缺失列表={missing_ids[:8]}"
            )
        elif missing_ids:
            for mid in missing_ids:
                diff_summary.append(f"{old_map[mid]['model_id']}: REMOVED")

    # 逐模型对比单价突变（>5× 强熔断，防 1K/1M 单位误解析）
    for key, cand in cand_map.items():
        mid = str(cand["model_id"])
        currency = str(cand.get("currency") or "").upper()
        if key not in old_map:
            diff_summary.append(f"{mid}: NEW ({cand.get('provider')}, {currency})")
            continue

        old = old_map[key]
        old_currency = str(old.get("currency") or currency).upper()
        old_prices = old.get("pricing_per_1m_tokens") or {}
        new_prices = cand.get("pricing_per_1m_tokens") or {}
        for p_key in ("input", "cache_hit", "output"):
            old_v = old_prices.get(p_key)
            new_v = new_prices.get(p_key)
            if not isinstance(old_v, (int, float)) or not isinstance(new_v, (int, float)):
                continue
            if old_v == new_v and old_currency == currency:
                continue
            if old_v > 0:
                if old_currency == currency:
                    pct = (new_v - old_v) / old_v * 100.0
                    diff_summary.append(f"{mid}: {p_key} {old_v} -> {new_v} {currency}/1M ({pct:+.1f}%)")
                    cmp_old, cmp_new = float(old_v), float(new_v)
                else:
                    cmp_old = float(old_v) * _FX_TO_USD.get(old_currency, 1.0)
                    cmp_new = float(new_v) * _FX_TO_USD.get(currency, 1.0)
                    pct = (cmp_new - cmp_old) / cmp_old * 100.0 if cmp_old > 0 else 0.0
                    diff_summary.append(
                        f"{mid}: {p_key} {old_v} {old_currency} -> {new_v} {currency}/1M ({pct:+.1f}% USD-eq)"
                    )
                if cmp_new > 0 and cmp_old > 0:
                    ratio = max(cmp_new / cmp_old, cmp_old / cmp_new)
                    if ratio > max_price_ratio:
                        anomalies.append(
                            f"价格突变熔断：{mid} 的 {p_key} 单价从 {old_v} {old_currency} 变为 {new_v} {currency}/1M"
                            f"（折算 USD 变动倍数 {ratio:.2f}× > 阈值 {max_price_ratio:.1f}×，疑似每千/每百万 Token 单位错抽）"
                        )
            else:
                diff_summary.append(f"{mid}: {p_key} {old_v} {old_currency} -> {new_v} {currency}/1M")

    return AnomalyReport(ok=len(anomalies) == 0, anomalies=anomalies, diff_summary=diff_summary)
