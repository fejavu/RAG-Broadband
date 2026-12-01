"""Compare retrieval configurations against the golden set."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ragbot.config import get_settings
from ragbot.eval.cases import load_cases
from ragbot.eval.retrieval import evaluate
from ragbot.index.bm25 import BM25Index
from ragbot.retrieve.enhanced import BoostedRetriever, ExpandedRetriever, MultiQueryRetriever


def render(plain: dict, expanded: dict, boosted: dict, enhanced: dict) -> str:
    lines = [
        "# 检索消融：BM25 vs 查询扩展",
        "",
        "| 配置 | Hit@10 | Recall@10 | Hit@5 | Recall@5 | MRR |",
        "|---|---|---|---|---|---|",
    ]
    reports = (
        ("BM25", plain),
        ("BM25+单查询扩展", expanded),
        ("BM25+扩展+意图加权", boosted),
        ("BM25+多查询RRF", enhanced),
    )
    for name, report in reports:
        summary = report["summary"]
        lines.append(
            f"| {name} | {summary['hit_at']['10']:.1%} | {summary['recall_at']['10']:.1%} | "
            f"{summary['hit_at']['5']:.1%} | {summary['recall_at']['5']:.1%} | {summary['mrr']:.3f} |"
        )
    lines += ["", "## 仍缺失的证据（扩展+意图加权）", ""]
    for miss in boosted["summary"]["misses"]:
        lines.append(f"- `{miss['case_id']}`：{', '.join(miss['missing'])}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Retrieval ablation")
    parser.add_argument("--cases", type=Path, default=settings.eval_dir / "golden_core.json")
    parser.add_argument("--index", type=Path, default=settings.index_dir / "bm25.json")
    parser.add_argument("--out", type=Path, default=settings.eval_dir / "reports")
    args = parser.parse_args(argv)

    cases = load_cases(args.cases)
    index = BM25Index.load(args.index)
    plain = evaluate(cases, index, top_k=10)
    expanded = evaluate(cases, ExpandedRetriever(index), top_k=10)
    boosted = evaluate(cases, BoostedRetriever(index), top_k=10)
    enhanced = evaluate(cases, MultiQueryRetriever(index), top_k=10)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "retrieval_ablation.json").write_text(
        json.dumps(
            {
                "plain": plain["summary"],
                "expanded": expanded["summary"],
                "boosted": boosted["summary"],
                "multiquery": enhanced["summary"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (args.out / "retrieval_ablation.md").write_text(
        render(plain, expanded, boosted, enhanced), encoding="utf-8"
    )
    print(render(plain, expanded, boosted, enhanced))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
