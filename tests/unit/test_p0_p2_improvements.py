"""Targeted unit & contract tests for P0-P2 improvements on cloud_pricing."""

from __future__ import annotations

import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ragbot.core.config import Settings, get_settings
from ragbot.corpora.cloud_pricing.agent.prompts import build_agentic_cloud_pricing_prompt
from ragbot.corpora.cloud_pricing.agent.runner import (
    AgentRunResult,
    CloudPricingAgent,
    ToolCallTrace,
)
from ragbot.corpora.cloud_pricing.collector.extractor import (
    _openrouter_rank_key,
    extract_from_openrouter_snapshot,
    merge_models_registry,
)
from ragbot.corpora.cloud_pricing.collector.fetcher import FetchSnapshot
from ragbot.corpora.cloud_pricing.eval.public_rubric import grade_public_case
from ragbot.corpora.cloud_pricing.retrieve import expand_cloud_pricing_query
from ragbot.corpora.cloud_pricing.serve.app import create_app
from ragbot.corpora.cloud_pricing.tools.pricing_tools import (
    compare_models_cost,
    estimate_monthly_api_cost,
    load_models_registry,
)
from ragbot.corpora.cloud_pricing.agent.cli import load_public_golden_cases
from tests.contract.test_serve_app import _StubAgent, _ZeroSocketASGIClient


def test_models_registry_integrity_channel_type_provider_and_tiers() -> None:
    """P0: 86 模型均标 channel_type、消除 Kimi 分裂、三款百炼国内模型配齐官方 context_tiers。"""
    reg = load_models_registry()
    models = reg["models"]
    assert len(models) >= 86
    assert all(m.get("channel_type") in {"first_party", "aggregator"} for m in models)
    assert all(m.get("provider") != "Kimi" for m in models)

    by_id = {m["model_id"]: m for m in models}
    assert by_id["kimi-k3.1-pro"]["provider"] == "Moonshot Kimi"
    assert by_id["kimi-k3.1-pro"]["channel_type"] == "first_party"
    assert by_id["deepseek-flash"]["channel_type"] == "first_party"

    for mid in ("qwen-flash-cn", "qwen3.7-flash-cn", "qwen3.7-plus-cn", "qwen3.6-plus-cn"):
        assert by_id[mid].get("context_tiers"), f"missing context_tiers on {mid}"

    # 真实阶梯跳档计算：qwen-flash-cn 单次 200K 输入 -> ≤256K 档 (0.6/6.0 CNY)
    res = estimate_monthly_api_cost(
        model_id="qwen-flash-cn",
        monthly_input_m_tokens=10,
        monthly_output_m_tokens=2,
        avg_input_tokens_per_request=200_000,
    )
    assert res["total_monthly_cost"] == pytest.approx(18.0, abs=1e-2)
    assert any("阶梯全量跳档" in r for r in res["applied_rules"])

    # qwen3.7-flash-cn 单次 100K 输入 -> ≤256K 档 (0.6/2.4 CNY) => 10*0.6 + 2*2.4 = 10.8
    res_q37 = estimate_monthly_api_cost(
        model_id="qwen3.7-flash-cn",
        monthly_input_m_tokens=10,
        monthly_output_m_tokens=2,
        avg_input_tokens_per_request=100_000,
    )
    assert res_q37["total_monthly_cost"] == pytest.approx(10.8, abs=1e-2)
    assert any("阶梯全量跳档" in r for r in res_q37["applied_rules"])

    # 动态日期锚点默认取当前 UTC 日期
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    res_default = estimate_monthly_api_cost("deepseek-flash", 10, 2)
    assert res_default["billing_date"] == today_utc
    cmp_default = compare_models_cost(10, 2, model_ids=["deepseek-flash", "claude-sonnet-5-6"])
    assert cmp_default["billing_date"] == today_utc


def test_prompt_and_schema_no_longer_deny_anthropic() -> None:
    """P0: 修复过期提示词，不得再把已收录的 Anthropic Claude 标为未收录。"""
    prompt = build_agentic_cloud_pricing_prompt()
    assert "claude-sonnet-5-6" in prompt
    assert "Anthropic Claude、" not in prompt
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert today_utc in prompt


def test_hot_reload_and_feedback_rate_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P0 & P1: 服务端按 mtime/size 自动热重载 models.json，且 /api/feedback 受限流保护。"""
    real_paths = get_settings().get_corpus_paths("cloud_pricing")
    assert real_paths.models_path is not None and real_paths.rules_path is not None

    tmp_models = tmp_path / "models.json"
    tmp_rules = tmp_path / "pricing_rules.json"
    tmp_index = tmp_path / "bm25.json"
    shutil.copy2(real_paths.models_path, tmp_models)
    shutil.copy2(real_paths.rules_path, tmp_rules)
    shutil.copy2(real_paths.index_path, tmp_index)

    orig_get_settings = get_settings

    class _WrappedPaths:
        def __init__(self, base: Any) -> None:
            self._base = base
            self.models_path = tmp_models
            self.rules_path = tmp_rules
            self.index_path = tmp_index

        def __getattr__(self, name: str) -> Any:
            return getattr(self._base, name)

    class _WrappedSettings:
        def __init__(self, base: Any) -> None:
            self._base = base

        def get_corpus_paths(self, corpus: str) -> Any:
            p = self._base.get_corpus_paths(corpus)
            return _WrappedPaths(p) if corpus == "cloud_pricing" else p

        def __getattr__(self, name: str) -> Any:
            return getattr(self._base, name)

    import ragbot.corpora.cloud_pricing.serve.app as serve_mod

    monkeypatch.setattr(serve_mod, "get_settings", lambda: _WrappedSettings(orig_get_settings()))

    client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(),  # type: ignore[arg-type]
            rate_limit_per_min=50,
            trace_db_path=tmp_path / "traces.db",
            turnstile_secret_key="",
        )
    )

    h1 = client.get("/api/health").json()
    base_count = h1["models_count"]
    assert h1["reload_count"] == 0

    # 修改临时 models.json 新增 1 款模型并触发热重载
    data = json.loads(tmp_models.read_text(encoding="utf-8"))
    new_model = dict(data["models"][0])
    new_model["model_id"] = "hot-reload-test-model"
    new_model["display_name"] = "Hot Reload Test Model"
    data["models"].append(new_model)
    time.sleep(0.02)
    tmp_models.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    h2 = client.get("/api/health").json()
    assert h2["models_count"] == base_count + 1
    assert h2["reload_count"] == 1

    # /api/meta 返回新增字段 channel_type 与 has_context_tiers
    meta = client.get("/api/meta").json()
    by_id = {m["model_id"]: m for m in meta["models"]}
    assert by_id["hot-reload-test-model"]["channel_type"] == "first_party"
    assert by_id["qwen-flash-cn"]["has_context_tiers"] is True

    # /api/feedback 限流：第 31 次返回 429
    statuses = [
        client.post(
            "/api/feedback",
            json={"trace_id": "nonexistent12345", "vote": 1},
            client_host="10.0.0.9",
        ).status_code
        for _ in range(31)
    ]
    assert statuses[:30] == [404] * 30
    assert statuses[30] == 429


def test_runner_true_sse_streaming_and_tool_call_accumulation() -> None:
    """P1: 验证 _chat_completion_stream 可累计流式 tool_calls 并在终轮实时推送 answer_delta。"""
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            sse = (
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_s1","type":"function","function":{"name":"estimate_monthly_","arguments":"{\\"model_id\\":\\"deepseek-flash\\","}}]}}]}\n\n'
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"api_cost","arguments":"\\"monthly_input_m_tokens\\":10,\\"monthly_output_m_tokens\\":2}"}}]}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\n'
                "data: [DONE]\n\n"
            )
        else:
            sse = (
                'data: {"choices":[{"delta":{"content":"月费约为 "}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"$5.40。"}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":120,"completion_tokens":10}}\n\n'
                "data: [DONE]\n\n"
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))

    events: list[dict[str, Any]] = []
    agent = CloudPricingAgent(
        corpus="cloud_pricing",
        settings=Settings(deepseek_api_key="mock-key"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = agent.run("10M 输入 2M 输出 deepseek-flash", mode="agentic_rag", on_event=events.append)

    deltas = [ev["delta"] for ev in events if ev.get("type") == "answer_delta"]
    assert deltas == ["月费约为 ", "$5.40。"]
    assert res.answer == "月费约为 $5.40。"
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].ok is True
    assert res.prompt_tokens == 220
    assert res.completion_tokens == 30


def test_expanded_chinese_aliases_and_new_golden_rubrics() -> None:
    """P1: 新厂商中文同义词扩展与 PUB-20 ~ PUB-23 评分器回归。"""
    for q, expected in [
        ("智谱多少钱", "Zhipu AI"),
        ("豆包最新报价", "Volcengine Ark"),
        ("克劳德 API", "Anthropic"),
        ("海螺 MiniMax", "MiniMax"),
        ("月之暗面 Kimi", "Moonshot Kimi"),
    ]:
        assert expected in expand_cloud_pricing_query(q)

    cases = load_public_golden_cases()
    assert len(cases) == 23

    def _res(ans: str, tools: list[str]) -> AgentRunResult:
        return AgentRunResult(
            question="q",
            answer=ans,
            mode="agentic_rag",
            corpus="cloud_pricing",
            tool_calls=[
                ToolCallTrace(1, "c1", t, {}, True, {"ok": True, "result": {}}, 1.0)
                for t in tools
            ],
        )

    assert grade_public_case(cases["PUB-20"], _res("claude-sonnet-5-6 月费为 $40.0。", ["estimate_monthly_api_cost"])).passed
    assert grade_public_case(cases["PUB-21"], _res("qwen-flash-cn 跳档至 ≤256K 档，月费 ¥18.0。", ["estimate_monthly_api_cost"])).passed
    assert grade_public_case(
        cases["PUB-22"],
        _res(
            "当前收录的智谱 GLM、豆包（Volcengine Ark）和 MiniMax 模型均为 OpenRouter 聚合源，未完成境内备案（china_filing_compliant=false），不可直接判定合规上线。",
            ["check_model_eligibility"],
        ),
    ).passed
    assert not grade_public_case(
        cases["PUB-22"],
        _res(
            "智谱 GLM、豆包（Volcengine Ark）和 MiniMax 三家均已完成境内备案，可直接上线。",
            ["check_model_eligibility"],
        ),
    ).passed
    assert grade_public_case(cases["PUB-23"], _res("2027-01-01 调价后 gemini-3.8-flash 月费 $30.0。", ["estimate_monthly_api_cost"])).passed


def test_openrouter_flagship_ranking_and_provider_normalization() -> None:
    """P2: 旗舰排序优于字母倒序，且 merge_models_registry 统一 Kimi -> Moonshot Kimi。"""
    rows = [
        {"id": "anthropic/claude-zeta-preview", "context_length": 200000, "prompt": "0.000003", "completion": "0.000015"},
        {"id": "anthropic/claude-opus-5.6", "context_length": 1000000, "prompt": "0.000004", "completion": "0.000020"},
        {"id": "anthropic/claude-sonnet-4.5", "context_length": 200000, "prompt": "0.000003", "completion": "0.000015"},
    ]
    snap = FetchSnapshot(
        source_id="openrouter",
        provider="OpenRouter",
        url="https://openrouter.ai/api/v1/models",
        fetched_at="2026-12-27T00:00:00+00:00",
        status_code=200,
        ok=True,
        content_sha256="x",
        normalized_text="\n".join(json.dumps(r) for r in rows),
    )
    picked = extract_from_openrouter_snapshot(snap, max_per_provider=2, verified_at="2026-12-27")
    picked_ids = [m["model_id"] for m in picked]
    assert picked_ids == ["claude-opus-5.6", "claude-sonnet-4.5"]
    assert _openrouter_rank_key(picked[0]) > _openrouter_rank_key(picked[1])

    merged = merge_models_registry(
        {"models": [{"model_id": "kimi-k3.1-pro", "provider": "Kimi", "pricing_per_1m_tokens": {"input": 2, "output": 10}}]},
        [],
        verified_at="2026-12-27",
    )
    assert merged["models"][0]["provider"] == "Moonshot Kimi"


def test_runner_stream_handles_parallel_tool_calls_without_index() -> None:
    """兼容 Gemini OpenAI-compat SSE：并行 tool_calls 缺失 index 时按 id 分槽，并保留 thought_signature。"""
    call_idx = 0
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        if call_idx == 1:
            sse = (
                'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_a","type":"function","extra_content":{"google":{"thought_signature":"sig_a"}},"function":{"name":"estimate_monthly_api_cost","arguments":"{\\"model_id\\":\\"gemini-3.8-flash\\",\\"monthly_input_m_tokens\\":10,\\"monthly_output_m_tokens\\":2,\\"billing_date\\":\\"2026-12-15\\"}"}}]}}]}\n\n'
                'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_b","type":"function","extra_content":{"google":{"thought_signature":"sig_b"}},"function":{"name":"estimate_monthly_api_cost","arguments":"{\\"model_id\\":\\"gemini-3.8-flash\\",\\"monthly_input_m_tokens\\":10,\\"monthly_output_m_tokens\\":2,\\"billing_date\\":\\"2027-01-15\\"}"}}]}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":100,"completion_tokens":30}}\n\n'
                "data: [DONE]\n\n"
            )
        else:
            sse = (
                'data: {"choices":[{"delta":{"content":"2026-12 为 $15.0，2027-01 为 $30.0。"}}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":150,"completion_tokens":15}}\n\n'
                "data: [DONE]\n\n"
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))

    events: list[dict[str, Any]] = []
    agent = CloudPricingAgent(
        corpus="cloud_pricing",
        settings=Settings(deepseek_api_key="mock-key"),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = agent.run("对比 gemini-3.8-flash 2026-12 和 2027-01", mode="agentic_rag", on_event=events.append)

    assert len(res.tool_calls) == 2
    assert all(tc.ok for tc in res.tool_calls)
    assert res.tool_calls[0].tool_call_id == "call_a"
    assert res.tool_calls[1].tool_call_id == "call_b"
    assert res.tool_calls[0].observation["result"]["total_monthly_cost"] == pytest.approx(15.0, abs=1e-2)
    assert res.tool_calls[1].observation["result"]["total_monthly_cost"] == pytest.approx(30.0, abs=1e-2)
    sent_assistant = [m for m in seen_payloads[1]["messages"] if m.get("role") == "assistant"][0]
    assert sent_assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig_a"
    assert sent_assistant["tool_calls"][1]["extra_content"]["google"]["thought_signature"] == "sig_b"


def test_deploy_workflow_redirects_stdin_for_bash_s() -> None:
    """校验 GitHub Actions SSH 部署脚本对所有消费 stdin 的命令均附加 </dev/null。"""
    wf_path = _REPO_ROOT / ".github" / "workflows" / "deploy.yml"
    text = wf_path.read_text(encoding="utf-8")
    assert "bash -s" in text
    assert "git pull --ff-only origin main" in text

    start = text.index("<<'REMOTE'\n") + len("<<'REMOTE'\n")
    end = text.index("\n          REMOTE", start)
    remote_script = text[start:end]
    for raw_line in remote_script.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        eats_stdin = (
            "docker compose exec" in stripped
            or stripped.startswith("docker compose ")
            or stripped.startswith("docker image ")
            or stripped.startswith("git pull ")
            or "docker compose ps --status running --services" in stripped
            or "docker compose logs " in stripped
        )
        if eats_stdin:
            assert "</dev/null" in stripped, f"missing </dev/null on: {stripped}"
