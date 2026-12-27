"""GCP 定时定价采集编排管线（抓取 → Diff → 结构化抽取 → 异常熔断 → 自动入库与重建索引 → Grok Bot 通知）。

用法示例（项目根目录）：
    python -m ragbot.corpora.cloud_pricing.collector.pipeline --dry-run --sources openai openrouter
    python -m ragbot.corpora.cloud_pricing.collector.pipeline --save-snapshots --extract --apply-json --notify
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 允许直接运行本文件
_REPO_ROOT = Path(__file__).resolve().parents[5]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / ".pylibs"):
    if _extra.exists() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import httpx  # noqa: E402

from ragbot.core.config import Settings, get_settings  # noqa: E402
from ragbot.corpora.cloud_pricing.collector.differ import (  # noqa: E402
    AnomalyReport,
    SnapshotDiff,
    compute_snapshot_diff,
    validate_price_patch,
)
from ragbot.corpora.cloud_pricing.collector.extractor import (  # noqa: E402
    extract_models_from_snapshot,
    merge_models_registry,
)
from ragbot.corpora.cloud_pricing.collector.fetcher import (  # noqa: E402
    DEFAULT_SNAPSHOT_DIR,
    FetchSnapshot,
    fetch_source,
    load_snapshot,
    save_snapshot,
)
from ragbot.corpora.cloud_pricing.collector.notifier import (  # noqa: E402
    GrokBotNotifier,
    WebhookEvent,
)
from ragbot.corpora.cloud_pricing.collector.sources import (  # noqa: E402
    PricingSource,
    load_pricing_sources,
)
from ragbot.corpora.cloud_pricing.ingest import build_and_index_cloud_pricing  # noqa: E402


@dataclass
class PipelineRunSummary:
    """单次采集巡检汇总结果（供 CLI 输出、Webhook 推送与单测断言）。"""

    run_id: str
    total_sources: int
    succeeded: int
    failed_sources: list[dict[str, str]] = field(default_factory=list)
    zero_model_sources: list[dict[str, str]] = field(default_factory=list)
    changed_sources: list[SnapshotDiff] = field(default_factory=list)
    extracted_count: int = 0
    applied_json: bool = False
    index_rebuilt: bool = False
    post_apply_ok: bool | None = None
    anomaly_report: AnomalyReport | None = None
    pr_blocked_by_anomaly: bool = False
    pr_url: str = ""
    notifications: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "total_sources": self.total_sources,
            "succeeded": self.succeeded,
            "failed_sources": self.failed_sources,
            "zero_model_sources": self.zero_model_sources,
            "changed_sources": [d.to_dict() for d in self.changed_sources],
            "extracted_count": self.extracted_count,
            "applied_json": self.applied_json,
            "index_rebuilt": self.index_rebuilt,
            "post_apply_ok": self.post_apply_ok,
            "anomaly_report": self.anomaly_report.to_dict() if self.anomaly_report else None,
            "pr_blocked_by_anomaly": self.pr_blocked_by_anomaly,
            "pr_url": self.pr_url,
            "notifications": self.notifications,
        }


def create_github_pr(
    repo: str,
    token: str,
    title: str,
    body: str,
    head: str,
    base: str = "main",
    http_client: httpx.Client | None = None,
) -> str:
    """通过 GitHub REST API 开启人工审核 PR，返回 PR HTML URL。"""
    url = f"https://api.github.com/repos/{repo}/pulls"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {"title": title, "body": body, "head": head, "base": base}
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=20.0)
    try:
        resp = client.post(url, headers=headers, json=payload, timeout=20.0)
        resp.raise_for_status()
        return str(resp.json().get("html_url") or "")
    finally:
        if own_client:
            client.close()


def _write_json_atomic(target: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON 文件，避免中断导致 models.json 损坏。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(target)


def run_collection_pipeline(
    sources: list[PricingSource] | None = None,
    snapshot_dir: Path | None = None,
    save_snapshots: bool = False,
    dry_run: bool = False,
    notifier: GrokBotNotifier | None = None,
    send_notifications: bool = False,
    old_models: list[dict[str, Any]] | None = None,
    candidate_models: list[dict[str, Any]] | None = None,
    pytest_passed: bool | None = None,
    http_client: httpx.Client | None = None,
    pr_url: str = "",
    extract: bool = False,
    force_extract: bool = False,
    apply_json: bool = False,
    models_path: Path | None = None,
    rules_path: Path | None = None,
    chunks_out: Path | None = None,
    index_out: Path | None = None,
    post_apply_cmd: str = "",
    llm_client: httpx.Client | None = None,
    settings: Settings | None = None,
) -> PipelineRunSummary:
    """执行完整定时定价巡检流程：抓取 → Diff → 可选结构化抽取与熔断 → 原子落盘/重建索引 → 通知 Grok Bot。"""
    run_id = "collect-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    cfg = settings or get_settings()
    cp_paths = cfg.get_corpus_paths("cloud_pricing")
    target_models_path = Path(models_path) if models_path else cp_paths.models_path
    assert target_models_path is not None

    active_sources = sources if sources is not None else load_pricing_sources()
    snap_root = Path(snapshot_dir) if snapshot_dir else DEFAULT_SNAPSHOT_DIR
    active_notifier = notifier if notifier is not None else (GrokBotNotifier.from_env() if send_notifications else None)

    summary = PipelineRunSummary(run_id=run_id, total_sources=len(active_sources), succeeded=0)
    fetched_pairs: list[tuple[PricingSource, FetchSnapshot, bool]] = []

    # 1. 抓取所有选定源站并与历史快照做规范化 Diff
    for src in active_sources:
        snap = fetch_source(src, client=http_client)
        if not snap.ok:
            summary.failed_sources.append({
                "source_id": src.source_id,
                "provider": src.provider,
                "url": src.url,
                "error": snap.error,
            })
            continue
        summary.succeeded += 1
        prev = load_snapshot(src.source_id, snapshot_dir=snap_root)
        diff = compute_snapshot_diff(prev, snap)
        if diff.changed:
            summary.changed_sources.append(diff)
        fetched_pairs.append((src, snap, diff.changed))
        if save_snapshots and not dry_run:
            save_snapshot(snap, snapshot_dir=snap_root)

    # 1.5 可选结构化抽取并安全合并成候选 models.json（选项 B 自动入库闭环）
    merged_registry: dict[str, Any] | None = None
    if extract and candidate_models is None:
        extracted_all: list[dict[str, Any]] = []
        for src, snap, changed in fetched_pairs:
            if not changed and not force_extract:
                continue
            src_models = extract_models_from_snapshot(
                source=src,
                snapshot=snap,
                settings=cfg,
                http_client=llm_client or http_client,
            )
            if src.channel_type == "first_party" and not src_models:
                summary.zero_model_sources.append({
                    "source_id": src.source_id,
                    "provider": src.provider,
                    "url": src.url,
                    "reason": "HTTP 200 but extracted 0 models",
                })
            extracted_all.extend(src_models)
        summary.extracted_count = len(extracted_all)
        if extracted_all and target_models_path.exists():
            existing_reg = json.loads(target_models_path.read_text(encoding="utf-8"))
            merged_registry = merge_models_registry(existing_reg, extracted_all)
            old_models = existing_reg.get("models") or []
            candidate_models = merged_registry["models"]

    # 2. 若有候选 models.json Patch，执行 >5× 价格突变与批量误删硬熔断检查
    if old_models is not None and candidate_models is not None:
        report = validate_price_patch(old_models, candidate_models)
        summary.anomaly_report = report
        if not report.ok:
            summary.pr_blocked_by_anomaly = True
            if send_notifications and active_notifier is not None:
                ev = WebhookEvent(
                    event_type="price_anomaly_alert",
                    run_id=run_id,
                    changed_providers=sorted({d.provider for d in summary.changed_sources}),
                    diff_summary=report.diff_summary[:20],
                    anomaly_alerts=report.anomalies,
                    pytest_passed=pytest_passed,
                    action_required="触发价格突变/批量误删硬熔断，已阻断自动写入 models.json 与提 PR，请立即人工核对官网定价页！",
                )
                summary.notifications.append(asdict(active_notifier.notify(ev)))
        elif apply_json and not dry_run and merged_registry is not None and report.diff_summary:
            # 熔断通过且存在实质变更：原子落盘 models.json 并立即重建 BM25 检索索引
            _write_json_atomic(target_models_path, merged_registry)
            summary.applied_json = True
            build_and_index_cloud_pricing(
                models_path=target_models_path,
                rules_path=rules_path or cp_paths.rules_path,
                chunks_out=chunks_out or cp_paths.chunks_path,
                index_out=index_out or cp_paths.index_path,
            )
            summary.index_rebuilt = True
            if post_apply_cmd.strip():
                proc = subprocess.run(
                    shlex.split(post_apply_cmd),
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                summary.post_apply_ok = proc.returncode == 0

    # 3. 抓取失败告警直推 Grok Bot
    if summary.failed_sources and send_notifications and active_notifier is not None:
        ev = WebhookEvent(
            event_type="fetch_failed",
            run_id=run_id,
            changed_providers=[f["provider"] for f in summary.failed_sources],
            anomaly_alerts=[
                f"{f['source_id']} ({f['url']}): {f['error']}" for f in summary.failed_sources
            ],
            action_required="部分官方定价页抓取失败，请检查反爬限制、URL 是否改版或网络连通性。",
        )
        summary.notifications.append(asdict(active_notifier.notify(ev)))

    # 3.5 原厂源站 HTTP 200 但抽出 0 款模型告警（杜绝 SPA 空壳/概述页静默过期）
    if summary.zero_model_sources and send_notifications and active_notifier is not None:
        ev = WebhookEvent(
            event_type="zero_models_alert",
            run_id=run_id,
            changed_providers=sorted({z["provider"] for z in summary.zero_model_sources}),
            anomaly_alerts=[
                f"{z['source_id']} ({z['url']}): {z['reason']}" for z in summary.zero_model_sources
            ],
            action_required="原厂官方页返回 200 但结构化抽出 0 款模型，请检查 URL 是否指向概述页或页面结构已改版。",
        )
        summary.notifications.append(asdict(active_notifier.notify(ev)))

    # 4. 仅在无异常熔断且（已自动落盘更新 / 已生成 PR / 校验通过且有变更）时推送摘要给 Grok Bot
    if (
        not summary.pr_blocked_by_anomaly
        and (
            pr_url
            or summary.applied_json
            or (summary.changed_sources and summary.anomaly_report and summary.anomaly_report.ok)
        )
        and send_notifications
        and active_notifier is not None
    ):
        diff_lines = (
            summary.anomaly_report.diff_summary[:25]
            if summary.anomaly_report and summary.anomaly_report.diff_summary
            else [f"{d.source_id}: +{d.added_lines}/-{d.removed_lines} lines" for d in summary.changed_sources]
        )
        action_msg = (
            "已通过 >5× 熔断校验并自动更新 models.json 与 BM25 索引，请抽检本次变动摘要；如有异常可随时回滚。"
            if summary.applied_json
            else "请人工核对官方来源链接与 Diff 后合并 PR，合并后 GCP 将自动拉取更新上线。"
        )
        ev = WebhookEvent(
            event_type="pr_opened",
            run_id=run_id,
            changed_providers=sorted({d.provider for d in summary.changed_sources}),
            diff_summary=diff_lines,
            anomaly_alerts=[],
            pytest_passed=pytest_passed,
            pr_url=pr_url,
            action_required=action_msg,
        )
        summary.notifications.append(asdict(active_notifier.notify(ev)))

    return summary


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Run scheduled cloud pricing collector & diff check")
    parser.add_argument("--sources", nargs="+", help="Optional subset of source_id values")
    parser.add_argument("--channel", choices=["first_party", "aggregator"], help="Filter by channel_type")
    parser.add_argument("--snapshot-dir", type=Path, default=DEFAULT_SNAPSHOT_DIR)
    parser.add_argument("--save-snapshots", action="store_true", help="Persist fetched snapshots locally")
    parser.add_argument("--extract", action="store_true", help="Extract structured models from changed snapshots")
    parser.add_argument("--force-extract", action="store_true", help="Extract from all succeeded snapshots even if unchanged")
    parser.add_argument("--apply-json", action="store_true", help="Auto-write models.json and rebuild BM25 index if guardrail passes")
    parser.add_argument("--post-apply-cmd", default="", help="Optional command run after successful apply (e.g. restart web)")
    parser.add_argument("--dry-run", action="store_true", help="Do not write snapshots, models.json, or open PRs")
    parser.add_argument("--notify", action="store_true", help="Dispatch events to Grok Bot Webhook")
    args = parser.parse_args(argv)

    selected = load_pricing_sources(source_ids=args.sources, channel_type=args.channel)
    if not selected:
        print("[错误] 未匹配到任何采集源。", file=sys.stderr)
        return 1

    summary = run_collection_pipeline(
        sources=selected,
        snapshot_dir=args.snapshot_dir,
        save_snapshots=args.save_snapshots,
        dry_run=args.dry_run,
        send_notifications=args.notify,
        extract=args.extract or args.force_extract,
        force_extract=args.force_extract,
        apply_json=args.apply_json,
        post_apply_cmd=args.post_apply_cmd,
    )
    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 0 if not summary.pr_blocked_by_anomaly else 2


if __name__ == "__main__":
    raise SystemExit(main())
