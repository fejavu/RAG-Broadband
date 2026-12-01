"""Retrieval-only evaluation over the golden set."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path

from ragbot.config import get_settings
from ragbot.eval.cases import GoldenCase, load_cases, match_target
from ragbot.index.bm25 import BM25Index
from ragbot.retrieve.enhanced import BoostedRetriever


@dataclass
class CaseResult:
    case_id: str
    category: str
    question: str
    targets: list[str]
    ranks: list[int | None] = field(default_factory=list)
    hit_at: dict[int, bool] = field(default_factory=dict)
    recall_at: dict[int, float] = field(default_factory=dict)
    reciprocal_rank: float = 0.0
    top_chunks: list[dict] = field(default_factory=list)


def evaluate(cases: list[GoldenCase], retriever: BM25Index, top_k: int = 10, ks: tuple[int, ...] = (1, 3, 5, 10)) -> dict:
    rows: list[CaseResult] = []
    for case in cases:
        if not case.targets:
            continue
        hits = retriever.search(case.question, top_k=top_k)
        ranks: list[int | None] = []
        for target in case.targets:
            rank = next((r for r, (chunk, _) in enumerate(hits, start=1) if match_target(chunk, target)), None)
            ranks.append(rank)
        result = CaseResult(
            case_id=case.id,
            category=case.category,
            question=case.question,
            targets=list(case.targets),
            ranks=ranks,
            reciprocal_rank=1.0 / min([r for r in ranks if r], default=0) if any(ranks) else 0.0,
        )
        for k in ks:
            result.hit_at[k] = any(rank is not None and rank <= k for rank in ranks)
            result.recall_at[k] = sum(1 for rank in ranks if rank is not None and rank <= k) / len(ranks)
        result.top_chunks = [{"chunk_id": chunk.chunk_id, "kind": chunk.kind, "score": round(score, 4), "text": chunk.text[:160]} for chunk, score in hits[:5]]
        rows.append(result)

    summary = {
        "cases": len(rows),
        "top_k": top_k,
        "hit_at": {str(k): sum(row.hit_at[k] for row in rows) / len(rows) for k in ks},
        "recall_at": {str(k): sum(row.recall_at[k] for row in rows) / len(rows) for k in ks},
        "mrr": sum(row.reciprocal_rank for row in rows) / len(rows),
        "by_category": {},
        "misses": [],
    }
    for category in sorted({row.category for row in rows}):
        subset = [row for row in rows if row.category == category]
        summary["by_category"][category] = {
            "cases": len(subset),
            "hit_at_10": sum(row.hit_at.get(10, False) for row in subset) / len(subset),
            "recall_at_10": sum(row.recall_at.get(10, 0.0) for row in subset) / len(subset),
        }
    for row in rows:
        missing = [target for target, rank in zip(row.targets, row.ranks, strict=True) if rank is None]
        if missing:
            summary["misses"].append({"case_id": row.case_id, "missing": missing, "ranks": row.ranks})

    return {
        "summary": summary,
        "cases": [
            {
                "case_id": row.case_id,
                "category": row.category,
                "question": row.question,
                "targets": row.targets,
                "ranks": row.ranks,
                "hit_at": {str(k): v for k, v in row.hit_at.items()},
                "recall_at": {str(k): v for k, v in row.recall_at.items()},
                "reciprocal_rank": round(row.reciprocal_rank, 4),
                "top_chunks": row.top_chunks,
            }
            for row in rows
        ],
    }


def render_markdown(report: dict) -> str:
    summary = report["summary"]
    lines = [
        "# 检索评测报告（BM25 + 查询扩展 + 意图加权）",
        "",
        f"- 用例数：{summary['cases']}",
        f"- Top-K：{summary['top_k']}",
        f"- MRR：{summary['mrr']:.3f}",
        "",
        "| K | Hit@K | Recall@K |",
        "|---|-------|----------|",
    ]
    for k in summary["hit_at"]:
        lines.append(f"| {k} | {summary['hit_at'][k]:.1%} | {summary['recall_at'][k]:.1%} |")
    lines += ["", "## 分类", "", "| 类别 | 用例 | Hit@10 | Recall@10 |", "|---|---|---|---|"]
    for category, stats in summary["by_category"].items():
        lines.append(f"| {category} | {stats['cases']} | {stats['hit_at_10']:.1%} | {stats['recall_at_10']:.1%} |")
    lines += ["", "## 未命中证据", ""]
    for miss in summary["misses"]:
        lines.append(f"- `{miss['case_id']}`：{', '.join(miss['missing'])}（ranks={miss['ranks']}）")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Evaluate retrieval against golden cases")
    parser.add_argument("--cases", type=Path, default=settings.eval_dir / "golden_core.json")
    parser.add_argument("--index", type=Path, default=settings.index_dir / "bm25.json")
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--out", type=Path, default=settings.eval_dir / "reports")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    retriever = BoostedRetriever(BM25Index.load(args.index))
    report = evaluate(cases, retriever, top_k=args.top_k)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "retrieval_v2.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out / "retrieval_v2.md").write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
