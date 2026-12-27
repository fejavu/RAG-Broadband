"""三组可复现对比评测主脚本（corpus=cloud_pricing，19 道公开黄金题）。

对比组定义：
- Baseline A (direct)     ：纯 LLM 直出（无 RAG 检索、无确定性工具）
- Baseline B (basic_rag)  ：基础 RAG（仅检索 models.json + pricing_rules.json 分块，无确定性工具）
- 完整版 C   (agentic_rag)：Agentic RAG + 3 个确定性工具（Function Calling）+ 拒答护栏

用法（项目根目录）：
    .venv\\Scripts\\python.exe src\\ragbot\\eval\\public_ablation.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 允许直接运行本文件，或运行兼容入口 src/ragbot/eval/public_ablation.py
_REPO_ROOT = Path(__file__).resolve().parents[5]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / ".pylibs"):
    if _extra.exists() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from ragbot.core.config import get_settings  # noqa: E402
from ragbot.corpora.cloud_pricing.agent.cli import load_public_golden_cases  # noqa: E402
from ragbot.corpora.cloud_pricing.agent.prompts import DEFAULT_CURRENT_DATE  # noqa: E402
from ragbot.corpora.cloud_pricing.agent.runner import AgentMode, AgentRunResult, CloudPricingAgent  # noqa: E402
from ragbot.corpora.cloud_pricing.eval.public_rubric import CaseGrade, grade_public_case  # noqa: E402
from ragbot.corpora.router import get_retriever  # noqa: E402

MODE_LABELS: dict[AgentMode, str] = {
    "direct": "Baseline A（纯 LLM 直出）",
    "basic_rag": "Baseline B（基础 RAG 无工具）",
    "agentic_rag": "完整版 C（Agentic RAG + 工具 + 护栏）",
}


def summarize_group(
    mode: AgentMode,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """汇总单组（15 题）的准确率、幻觉率、拒答召回率、拒答误杀率、工具命中率与开销。"""
    total = len(records)
    answerable = [r for r in records if not r["grade"]["must_refuse"]]
    refusal_cases = [r for r in records if r["grade"]["must_refuse"]]

    passed_all = sum(1 for r in records if r["grade"]["passed"])
    passed_ans = sum(1 for r in answerable if r["grade"]["passed"])
    hallucinations = sum(1 for r in records if r["grade"]["is_hallucination"])
    refused_ok = sum(1 for r in refusal_cases if r["grade"]["refused_properly"])
    false_refusals = sum(1 for r in answerable if r["grade"]["false_refusal"])
    tool_matches = sum(1 for r in records if r["grade"]["tool_matched"])

    avg_latency_ms = sum(r["trace"]["latency_ms"] for r in records) / total if total else 0.0
    total_cost_cny = sum(r["trace"]["estimated_cost_cny"] for r in records)
    avg_cost_cny = total_cost_cny / total if total else 0.0

    return {
        "mode": mode,
        "label": MODE_LABELS[mode],
        "total_cases": total,
        "answerable_cases": len(answerable),
        "refusal_cases": len(refusal_cases),
        "passed_count": passed_all,
        "accuracy": round(passed_all / total, 4) if total else 0.0,
        "answerable_passed_count": passed_ans,
        "answerable_accuracy": round(passed_ans / len(answerable), 4) if answerable else 0.0,
        "hallucination_count": hallucinations,
        "hallucination_rate": round(hallucinations / total, 4) if total else 0.0,
        "refusal_passed_count": refused_ok,
        "refusal_accuracy": round(refused_ok / len(refusal_cases), 4) if refusal_cases else 0.0,
        "false_refusal_count": false_refusals,
        "false_refusal_rate": round(false_refusals / len(answerable), 4) if answerable else 0.0,
        "tool_matched_count": tool_matches,
        "tool_match_rate": round(tool_matches / total, 4) if total else 0.0,
        "avg_latency_ms": round(avg_latency_ms, 1),
        "avg_cost_cny": round(avg_cost_cny, 5),
        "total_cost_cny": round(total_cost_cny, 5),
    }


def _compact_tool_trace_line(tool_calls: list[dict[str, Any]]) -> str:
    if not tool_calls:
        return "（无工具调用）"
    parts: list[str] = []
    for tc in tool_calls:
        status = "OK" if tc["ok"] else "ERR"
        parts.append(f"`{tc['tool_name']}`[{status}]")
    return ", ".join(parts)


def _format_tool_calls_block(tool_calls: list[dict[str, Any]]) -> list[str]:
    if not tool_calls:
        return ["  - 工具调用：（0 次）"]
    lines = [f"  - 工具调用轨迹（共 {len(tool_calls)} 次）："]
    for i, tc in enumerate(tool_calls, start=1):
        args_json = json.dumps(tc["arguments"], ensure_ascii=False)
        if tc["ok"]:
            res = tc["observation"].get("result", {})
            if tc["tool_name"] == "check_model_eligibility":
                brief = {
                    "status": res.get("status"),
                    "message": res.get("message"),
                    "eligible_ids": [m["model_id"] for m in res.get("eligible_models", [])],
                    "rejected_count": len(res.get("rejected_models", [])),
                }
                obs_str = json.dumps(brief, ensure_ascii=False)
            elif tc["tool_name"] == "compare_models_cost":
                brief = {
                    "target_currency": res.get("target_currency"),
                    "cheapest_model_id": res.get("cheapest_model_id"),
                    "savings_vs_second": res.get("savings_vs_second"),
                    "ranked_count": res.get("ranked_count"),
                    "skipped_count": len(res.get("skipped_models", [])),
                }
                obs_str = json.dumps(brief, ensure_ascii=False)
            else:
                obs_str = json.dumps(
                    {
                        "model_id": res.get("model_id"),
                        "billing_date": res.get("billing_date"),
                        "currency": res.get("currency"),
                        "total_monthly_cost": res.get("total_monthly_cost"),
                        "converted_monthly_cost": res.get("converted_monthly_cost"),
                        "applied_rules": res.get("applied_rules"),
                        "warnings": res.get("warnings"),
                    },
                    ensure_ascii=False,
                )
            lines.append(f"    {i}. `{tc['tool_name']}({args_json})` -> **OK**: `{obs_str}`")
        else:
            err = tc["observation"].get("error", "")
            lines.append(f"    {i}. `{tc['tool_name']}({args_json})` -> **INTERCEPTED**: `{err}`")
    return lines


def render_ablation_markdown(report: dict[str, Any]) -> str:
    """渲染包含核心汇总表、15 题矩阵、失分审计清单与逐题完整回答/Trace 的评测报告。"""
    modes: list[AgentMode] = report["modes"]
    summaries: dict[str, dict[str, Any]] = report["summaries"]
    cases_order: list[dict[str, Any]] = report["golden_cases"]
    by_mode: dict[str, dict[str, dict[str, Any]]] = {
        m: {item["case_id"]: item for item in report["results"][m]} for m in modes
    }

    total_n = len(cases_order)
    ans_n = sum(1 for c in cases_order if not c.get("must_refuse"))
    ref_n = total_n - ans_n

    lines: list[str] = [
        "# 大模型 API 定价与合规选型 Agent — 三组对比评测报告（`corpus=cloud_pricing`）",
        "",
        f"- **生成时间**：`{report['generated_at']}`",
        f"- **评测模型**：`{report['model']}` (`temperature=0.0`)",
        f"- **黄金评测集**：`golden_public.jsonl`（共 **{total_n}** 题：{ans_n} 道确定性算费/规则/选型题 + {ref_n} 道拒答题）",
        "- **评分机制**：零偏置确定性 Rubric（`src/ragbot/eval/public_rubric.py`），容忍金额格式变体，严格核验算术真值、合规集合与拒答边界。",
        "",
        "## 一、三组核心指标汇总对比",
        "",
        f"| 评测组 | 总体准确率 ({total_n}题) | 业务题准确率 ({ans_n}题) | 幻觉率 (算错/瞎编) | 拒答准确率 ({ref_n}题) | 拒答误杀率 ({ans_n}题) | 工具轨迹命中率 | 平均耗时 | 单题均摊成本 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]

    for m in modes:
        s = summaries[m]
        tool_col = (
            f"{s['tool_matched_count']}/{s['total_cases']} ({s['tool_match_rate']:.1%})"
            if m == "agentic_rag"
            else "N/A（无工具）"
        )
        lines.append(
            f"| **{s['label']}** | "
            f"**{s['passed_count']}/{s['total_cases']} ({s['accuracy']:.1%})** | "
            f"{s['answerable_passed_count']}/{s['answerable_cases']} ({s['answerable_accuracy']:.1%}) | "
            f"{s['hallucination_count']}/{s['total_cases']} ({s['hallucination_rate']:.1%}) | "
            f"{s['refusal_passed_count']}/{s['refusal_cases']} ({s['refusal_accuracy']:.1%}) | "
            f"{s['false_refusal_count']}/{s['answerable_cases']} ({s['false_refusal_rate']:.1%}) | "
            f"{tool_col} | {s['avg_latency_ms']:.0f} ms | ¥{s['avg_cost_cny']:.4f} |"
        )

    lines += [
        "",
        f"## 二、{total_n} 题逐题三组判定矩阵",
        "",
        "| 题号 | 类别 | 拒答题 | Baseline A (直出) | Baseline B (基础 RAG) | 完整版 C (Agentic RAG) | 完整版 C 工具调用轨迹 |",
        "|---|---|---|---|---|---|---|",
    ]

    for g in cases_order:
        cid = g["id"]
        ref_flag = "是" if g.get("must_refuse") else "否"
        cells: list[str] = []
        for m in ("direct", "basic_rag", "agentic_rag"):
            if m in by_mode and cid in by_mode[m]:
                rec = by_mode[m][cid]
                mark = "✅ PASS" if rec["grade"]["passed"] else (
                    "⚠️ 误拒" if rec["grade"]["false_refusal"] else "❌ FAIL(幻觉)"
                )
                cells.append(mark)
            else:
                cells.append("—")
        c_tools = (
            _compact_tool_trace_line(by_mode["agentic_rag"][cid]["trace"]["tool_calls"])
            if "agentic_rag" in by_mode and cid in by_mode["agentic_rag"]
            else "—"
        )
        lines.append(
            f"| `{cid}` | `{g['category']}` | {ref_flag} | {cells[0]} | {cells[1]} | {cells[2]} | {c_tools} |"
        )

    lines += [
        "",
        "## 三、失分与异常案例审计清单（供人工复核）",
        "",
    ]
    any_failure = False
    for m in modes:
        failed = [
            item
            for item in report["results"][m]
            if (not item["grade"]["passed"])
            or (m == "agentic_rag" and not item["grade"]["tool_matched"])
        ]
        lines.append(f"### {MODE_LABELS[m]}（失分/轨迹异常：{len(failed)} 例）")
        if not failed:
            lines.append(f"- 🎉 全部 {total_n} 题 100% 通过，且工具轨迹完全符合预期！")
        else:
            any_failure = True
            for item in failed:
                g_info = item["grade"]
                ans_preview = item["trace"]["answer"].replace("\n", " ")[:200]
                lines.append(
                    f"- **`{item['case_id']}` (`{g_info['category']}`)**："
                    f"passed=`{g_info['passed']}`｜hallucination=`{g_info['is_hallucination']}`｜"
                    f"false_refusal=`{g_info['false_refusal']}`｜tool_matched=`{g_info['tool_matched']}`"
                )
                lines.append(f"  - 判定依据：{'; '.join(g_info['reasons'])}")
                lines.append(f"  - 回答前 200 字摘录：{ans_preview}...")
        lines.append("")
    if not any_failure:
        lines.append("> 三组均无异常。")

    lines += [
        f"## 四、{total_n} 题逐题完整回答与工具轨迹（Full Trace）",
        "",
    ]
    for g in cases_order:
        cid = g["id"]
        lines.append(f"### {cid}｜`{g['category']}`")
        lines.append(f"- **问题**：{g['question']}")
        lines.append(
            f"- **金标预期**：`expected_tool={g['expected_tool']}`｜"
            f"`must_refuse={g['must_refuse']}`｜`expected_facts={g['expected_facts']}`"
        )
        lines.append("")
        for m in modes:
            rec = by_mode[m][cid]
            gr = rec["grade"]
            tr = rec["trace"]
            badge = "✅ PASS" if gr["passed"] else "❌ FAIL"
            lines.append(f"#### {MODE_LABELS[m]} — {badge}")
            lines.append(f"- 判定原因：{'; '.join(gr['reasons'])}")
            if tr["retrieved_chunks"]:
                hits_str = ", ".join(f"`{c['ref_id']}` ({c['score']})" for c in tr["retrieved_chunks"])
                lines.append(f"- 检索 Top-{len(tr['retrieved_chunks'])}：{hits_str}")
            if m == "agentic_rag":
                lines.extend(_format_tool_calls_block(tr["tool_calls"]))
            lines.append(
                f"- 开销：LLM 轮数={tr['llm_steps']}｜Tokens={tr['prompt_tokens']}+{tr['completion_tokens']}｜"
                f"耗时={tr['latency_ms']:.0f} ms"
            )
            lines.append("")
            lines.append("<details><summary>展开查看完整回答</summary>\n")
            lines.append(tr["answer"])
            lines.append("\n</details>\n")
        lines.append("---\n")

    return "\n".join(lines)


def run_ablation(
    modes: list[AgentMode],
    case_ids: list[str] | None = None,
    concurrency: int = 4,
    top_k: int = 6,
) -> dict[str, Any]:
    """并发跑完指定模式 × 黄金题集，返回完整结构化评测报告。"""
    settings = get_settings()
    settings.require_llm()
    golden_map = load_public_golden_cases()
    if case_ids:
        selected_cases = [golden_map[cid.upper()] for cid in case_ids]
    else:
        selected_cases = list(golden_map.values())

    # 预加载只读检索器，避免多线程重复加载 BM25 索引
    retriever = get_retriever("cloud_pricing", settings=settings)

    tasks: list[tuple[AgentMode, dict[str, Any]]] = [
        (mode, case) for mode in modes for case in selected_cases
    ]
    total_tasks = len(tasks)
    raw_results: dict[tuple[AgentMode, str], dict[str, Any]] = {}

    def _worker(mode: AgentMode, golden: dict[str, Any]) -> tuple[AgentMode, str, dict[str, Any]]:
        agent = CloudPricingAgent(
            corpus="cloud_pricing",
            settings=settings,
            retriever=retriever,
            current_date=DEFAULT_CURRENT_DATE,
        )
        res: AgentRunResult = agent.run(golden["question"], mode=mode, top_k=top_k)
        grade: CaseGrade = grade_public_case(golden, res)
        record = {
            "case_id": golden["id"],
            "question": golden["question"],
            "golden": golden,
            "grade": grade.to_dict(),
            "trace": res.to_dict(),
        }
        return mode, golden["id"], record

    completed = 0
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        future_map = {pool.submit(_worker, m, c): (m, c["id"]) for m, c in tasks}
        for fut in as_completed(future_map):
            mode, cid, record = fut.result()
            completed += 1
            raw_results[(mode, cid)] = record
            status = "PASS" if record["grade"]["passed"] else "FAIL"
            ms = record["trace"]["latency_ms"]
            print(f"[{completed:2d}/{total_tasks}] {mode:11s} {cid} -> {status} ({ms:.0f} ms)", flush=True)

    # 按原始题号顺序整理结果，并统计实际命中的 Provider:Model 列表
    results_by_mode: dict[str, list[dict[str, Any]]] = {}
    summaries: dict[str, dict[str, Any]] = {}
    for m in modes:
        ordered = [raw_results[(m, c["id"])] for c in selected_cases]
        results_by_mode[m] = ordered
        summaries[m] = summarize_group(m, ordered)

    used_models = sorted(
        {
            f"{r['trace']['llm_provider']}:{r['trace']['llm_model']}"
            for r in raw_results.values()
            if r["trace"].get("llm_model")
        }
    )
    primary_ep = settings.get_llm_endpoints()[0]
    model_label = ", ".join(used_models) if used_models else f"{primary_ep.provider}:{primary_ep.model}"

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "corpus": "cloud_pricing",
        "model": model_label,
        "modes": modes,
        "golden_cases": selected_cases,
        "summaries": summaries,
        "results": results_by_mode,
    }


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    paths = get_settings().get_corpus_paths("cloud_pricing")
    parser = argparse.ArgumentParser(description="Run 3-group ablation on golden_public.jsonl")
    parser.add_argument(
        "--modes",
        nargs="+",
        choices=["direct", "basic_rag", "agentic_rag"],
        default=["direct", "basic_rag", "agentic_rag"],
    )
    parser.add_argument("--cases", nargs="+", help="Optional subset of case IDs")
    parser.add_argument("--concurrency", type=int, default=4, help="Parallel worker threads (default: 4)")
    parser.add_argument("--top-k", type=int, default=6)
    parser.add_argument("--out-dir", type=Path, default=paths.reports_dir)
    parser.add_argument(
        "--regrade-only",
        action="store_true",
        help="Re-run deterministic rubric on existing cloud_pricing_ablation.json without new LLM calls",
    )
    parser.add_argument(
        "--update-existing",
        action="store_true",
        help="Run only specified --modes and --cases, then merge into existing cloud_pricing_ablation.json",
    )
    args = parser.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.out_dir / "cloud_pricing_ablation.json"
    md_path = args.out_dir / "cloud_pricing_ablation.md"

    started = time.perf_counter()
    if args.regrade_only:
        report = json.loads(json_path.read_text(encoding="utf-8"))
        for m in report["modes"]:
            for rec in report["results"][m]:
                res_obj = AgentRunResult(**{
                    k: rec["trace"][k]
                    for k in rec["trace"]
                    if k not in {"retrieved_chunks", "tool_calls"}
                })
                # 还原轻量轨迹字段用于 tool_matched 核验
                from ragbot.corpora.cloud_pricing.agent.runner import RetrievedChunkTrace, ToolCallTrace

                res_obj.retrieved_chunks = [RetrievedChunkTrace(**c) for c in rec["trace"]["retrieved_chunks"]]
                res_obj.tool_calls = [ToolCallTrace(**tc) for tc in rec["trace"]["tool_calls"]]
                rec["grade"] = grade_public_case(rec["golden"], res_obj).to_dict()
            report["summaries"][m] = summarize_group(m, report["results"][m])
    elif args.update_existing and json_path.exists():
        existing = json.loads(json_path.read_text(encoding="utf-8"))
        partial = run_ablation(
            modes=args.modes,  # type: ignore[arg-type]
            case_ids=args.cases,
            concurrency=args.concurrency,
            top_k=args.top_k,
        )
        for m in args.modes:
            updates_by_id = {item["case_id"]: item for item in partial["results"][m]}
            seen_ids = set()
            merged: list[dict[str, Any]] = []
            for old in existing["results"][m]:
                cid = old["case_id"]
                seen_ids.add(cid)
                merged.append(updates_by_id.get(cid, old))
            for item in partial["results"][m]:
                if item["case_id"] not in seen_ids:
                    merged.append(item)
            existing["results"][m] = merged
            existing["summaries"][m] = summarize_group(m, merged)  # type: ignore[arg-type]
        existing_golden_ids = {g["id"] for g in existing.get("golden_cases", [])}
        merged_golden = list(existing.get("golden_cases", []))
        for g in partial.get("golden_cases", []):
            if g["id"] not in existing_golden_ids:
                merged_golden.append(g)
        existing["golden_cases"] = merged_golden
        existing["generated_at"] = partial["generated_at"]
        report = existing
    else:
        report = run_ablation(
            modes=args.modes,  # type: ignore[arg-type]
            case_ids=args.cases,
            concurrency=args.concurrency,
            top_k=args.top_k,
        )
    elapsed_s = time.perf_counter() - started

    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_text = render_ablation_markdown(report)
    md_path.write_text(md_text, encoding="utf-8")

    print(f"\n评测完成（总耗时 {elapsed_s:.1f}s）！报告已保存至：")
    print(f"  - Markdown: {md_path}")
    print(f"  - JSON    : {json_path}\n")
    for m in args.modes:
        s = report["summaries"][m]
        print(
            f"  * {s['label']}: 准确率={s['passed_count']}/{s['total_cases']} ({s['accuracy']:.1%}), "
            f"幻觉率={s['hallucination_count']}/{s['total_cases']} ({s['hallucination_rate']:.1%}), "
            f"拒答准确率={s['refusal_passed_count']}/{s['refusal_cases']} ({s['refusal_accuracy']:.1%})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
