"""命令行单题验证与完整 Trace 可视化入口。

用法示例：
    .venv\\Scripts\\python.exe -m ragbot.agent.cli --case PUB-01 PUB-03 PUB-13 PUB-14
    .venv\\Scripts\\python.exe -m ragbot.agent.cli --question "Claude 4.5 Sonnet 私有化部署多少钱？"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 允许直接运行本文件，或运行兼容入口 src/ragbot/agent/cli.py
_REPO_ROOT = Path(__file__).resolve().parents[5]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / ".pylibs"):
    if _extra.exists() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from ragbot.core.config import get_settings
from ragbot.corpora.cloud_pricing.agent.runner import AgentMode, AgentRunResult, CloudPricingAgent


def load_public_golden_cases(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """读取 data/public/cloud_pricing/eval/golden_public.jsonl，按 id 建立索引。"""
    eval_path = path or get_settings().get_corpus_paths("cloud_pricing").eval_path
    cases: dict[str, dict[str, Any]] = {}
    for line in eval_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        item = json.loads(stripped)
        cases[item["id"]] = item
    return cases


def format_trace_markdown(result: AgentRunResult, golden: dict[str, Any] | None = None) -> str:
    """将单题运行结果渲染为清晰的 Markdown Trace，方便人工审阅与面试讲解。"""
    lines: list[str] = []
    title = f"## [{golden['id']}] ({golden['category']})" if golden else "## 自定义问题单题 Trace"
    lines.append(title)
    lines.append(f"- **运行模式**：`{result.mode}`｜**语料**：`{result.corpus}`")
    lines.append(f"- **用户问题**：{result.question}")
    if golden:
        lines.append(
            f"- **金标预期**：`expected_tool={golden['expected_tool']}`｜"
            f"`must_refuse={golden['must_refuse']}`｜"
            f"`expected_facts={golden['expected_facts']}`"
        )

    lines.append(
        f"- **检索命中（Top-{len(result.retrieved_chunks)}）**："
        + (
            ", ".join(f"`{c.ref_id}` ({c.score})" for c in result.retrieved_chunks)
            if result.retrieved_chunks
            else "（无检索）"
        )
    )

    if result.tool_calls:
        lines.append(f"- **Function Calling 工具轨迹（共 {len(result.tool_calls)} 次调用）**：")
        for idx, tc in enumerate(result.tool_calls, start=1):
            status = "OK" if tc.ok else f"ERROR ({tc.observation.get('error_type')})"
            args_str = json.dumps(tc.arguments, ensure_ascii=False)
            lines.append(f"  {idx}. [Step {tc.step}] `{tc.tool_name}({args_str})` -> **{status}**")
            if tc.ok:
                obs_res = tc.observation.get("result", {})
                # 针对 check_model_eligibility 做紧凑摘要展示，保留核心字段防刷屏
                if tc.tool_name == "check_model_eligibility":
                    compact = {
                        "status": obs_res.get("status"),
                        "message": obs_res.get("message"),
                        "eligible_count": obs_res.get("eligible_count"),
                        "eligible_ids": [m["model_id"] for m in obs_res.get("eligible_models", [])],
                        "rejected_sample": obs_res.get("rejected_models", [])[:4],
                    }
                    lines.append(f"     - 返回摘要：`{json.dumps(compact, ensure_ascii=False)}`")
                else:
                    lines.append(f"     - 返回结果：`{json.dumps(obs_res, ensure_ascii=False)}`")
            else:
                lines.append(f"     - 拦截报错：`{tc.observation.get('error')}`")
    else:
        lines.append("- **Function Calling 工具轨迹**：（0 次工具调用）")

    lines.append(
        f"- **开销统计**：LLM 轮数={result.llm_steps}｜"
        f"Tokens={result.prompt_tokens}+{result.completion_tokens}｜"
        f"估算成本≈¥{result.estimated_cost_cny:.5f}｜耗时={result.latency_ms:.0f} ms"
    )
    lines.append("\n**最终回答**：\n")
    lines.append(result.answer)
    lines.append("\n---\n")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Run CloudPricingAgent on single cases with full trace")
    parser.add_argument("--case", nargs="+", help="Golden case IDs, e.g. PUB-01 PUB-03 PUB-13 PUB-14")
    parser.add_argument("--question", type=str, help="Ad-hoc question to run")
    parser.add_argument(
        "--mode",
        choices=["direct", "basic_rag", "agentic_rag"],
        default="agentic_rag",
        help="Execution mode (default: agentic_rag)",
    )
    parser.add_argument("--top-k", type=int, default=6)
    parser.add_argument("--save-json", type=Path, help="Optional path to save raw JSON trace records")
    args = parser.parse_args(argv)

    if not args.case and not args.question:
        parser.error("请至少提供 --case <ID...> 或 --question <文本> 之一。")

    agent = CloudPricingAgent(corpus="cloud_pricing")
    records: list[dict[str, Any]] = []

    if args.case:
        golden_map = load_public_golden_cases()
        for cid in args.case:
            key = cid.upper()
            if key not in golden_map:
                print(f"[错误] 未在 golden_public.jsonl 中找到题号：{cid}", file=sys.stderr)
                return 1
            golden = golden_map[key]
            res = agent.run(golden["question"], mode=args.mode, top_k=args.top_k)  # type: ignore[arg-type]
            print(format_trace_markdown(res, golden=golden))
            records.append({"case": golden, "trace": res.to_dict()})

    if args.question:
        mode_typed: AgentMode = args.mode  # type: ignore[assignment]
        res = agent.run(args.question, mode=mode_typed, top_k=args.top_k)
        print(format_trace_markdown(res))
        records.append({"case": None, "trace": res.to_dict()})

    if args.save_json:
        args.save_json.parent.mkdir(parents=True, exist_ok=True)
        args.save_json.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
