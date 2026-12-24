"""Contract tests for the public cloud_pricing FastAPI Web Demo & Phase 5 guardrails.

说明：Windows 无网络沙箱会拦截 asyncio 事件循环底层的 loopback socketpair 创建，
因此本测试使用零套接字纯协程驱动器（_ZeroSocketASGIClient）直接驱动 FastAPI 标准 ASGI 协议栈，
完整经过路由匹配、Pydantic 请求校验（422）、Turnstile（403）、限流器（429）、日预算熔断（503）、
SSE 流式帧推送与 SQLite Trace/Feedback 持久化。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ragbot.corpora.cloud_pricing.agent.runner import (
    AgentMode,
    AgentRunResult,
    RetrievedChunkTrace,
    ToolCallTrace,
)
from ragbot.corpora.cloud_pricing.serve.app import SlidingWindowRateLimiter, create_app


@dataclass
class _ASGIResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        return json.loads(self.text)


class _ZeroSocketASGIClient:
    """零 Socket 纯内存 ASGI 协议驱动器，兼容 Windows 严格无套接字沙箱与 Linux CI。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    def request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        client_host: str = "127.0.0.1",
    ) -> _ASGIResponse:
        raw_body = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else b""
        hdrs: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
        if json_body is not None:
            hdrs.append((b"content-type", b"application/json"))
        for k, v in (headers or {}).items():
            hdrs.append((k.lower().encode("latin-1"), v.encode("latin-1")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": hdrs,
            "client": (client_host, 50000),
            "server": ("testserver", 80),
        }

        sent_request = False
        status_code = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                for hk, hv in message.get("headers", []):
                    resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        coro = self.app(scope, receive, send)
        try:
            while True:
                coro.send(None)
        except StopIteration:
            pass

        return _ASGIResponse(status_code=status_code, headers=resp_headers, body=b"".join(chunks))

    def get(self, path: str, headers: dict[str, str] | None = None) -> _ASGIResponse:
        return self.request("GET", path, headers=headers)

    def post(
        self,
        path: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        client_host: str = "127.0.0.1",
    ) -> _ASGIResponse:
        return self.request("POST", path, json_body=json, headers=headers, client_host=client_host)


class _StubAgent:
    """离线契约测试用桩 Agent，避免消耗真实 API 额度。"""

    def __init__(self, cost_cny: float = 0.00256) -> None:
        self.cost_cny = cost_cny

    def run(self, question: str, mode: AgentMode = "agentic_rag", top_k: int = 6) -> AgentRunResult:
        return AgentRunResult(
            question=question,
            answer=f"[{mode}] 测算结果：$18.18",
            mode=mode,
            corpus="cloud_pricing",
            retrieved_chunks=[
                RetrievedChunkTrace(
                    rank=1,
                    chunk_id="cp_model_1",
                    kind="model_pricing",
                    score=12.5,
                    ref_id="deepseek-flash",
                    preview="模型定价卡片｜DeepSeek",
                    source_url="https://api-docs.deepseek.com/quick_start/pricing/",
                )
            ],
            tool_calls=[
                ToolCallTrace(
                    step=1,
                    tool_call_id="call_1",
                    tool_name="estimate_monthly_api_cost",
                    arguments={"model_id": "deepseek-flash"},
                    ok=True,
                    observation={
                        "ok": True,
                        "result": {
                            "total_monthly_cost": 18.18,
                            "source_url": "https://api-docs.deepseek.com/quick_start/pricing/",
                        },
                    },
                    latency_ms=0.5,
                )
            ],
            llm_steps=2,
            prompt_tokens=800,
            completion_tokens=120,
            estimated_cost_cny=self.cost_cny,
            latency_ms=12.0,
            llm_provider="deepseek",
            llm_model="deepseek-chat",
        )


def test_index_and_meta_endpoints_expose_only_public_cloud_pricing(tmp_path: Path) -> None:
    """验证首页、健康检查与 /api/meta 正常返回 12 模型 + 8 规则 + 15 题，且无私有语料泄露。"""
    client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(),  # type: ignore[arg-type]
            rate_limit_per_min=10,
            trace_db_path=tmp_path / "traces.db",
            turnstile_secret_key="",
        )
    )

    home = client.get("/")
    assert home.status_code == 200
    assert "cloud_pricing" in home.text
    assert "联通" not in home.text

    health = client.get("/api/health").json()
    assert health["status"] == "ok"
    assert health["corpus"] == "cloud_pricing"
    assert health["models_count"] >= 12
    assert health["rules_count"] == 8
    assert health["golden_cases_count"] == 19
    assert "llm_provider" in health
    assert "daily_budget_cny" in health

    meta = client.get("/api/meta").json()
    assert len(meta["models"]) >= 12
    assert any(m["model_id"] == "kimi-k3.1-pro" for m in meta["models"])
    assert len(meta["cases"]) == 19
    assert meta["ablation_summaries"]["agentic_rag"]["total_cases"] == 19
    assert meta["ablation_summaries"]["agentic_rag"]["passed_count"] == 19
    assert meta["turnstile_enabled"] is False


def test_ablation_replay_endpoint_returns_clean_pub06(tmp_path: Path) -> None:
    """验证离线三组评测回放接口可用，且刷新后的 PUB-06 已无边写边改草稿语。"""
    client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(),  # type: ignore[arg-type]
            rate_limit_per_min=10,
            trace_db_path=tmp_path / "traces.db",
        )
    )

    resp = client.get("/api/ablation/PUB-06")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["case_id"] == "PUB-06"
    assert set(payload["comparison"].keys()) == {"direct", "basic_rag", "agentic_rag"}
    c_ans = payload["comparison"]["agentic_rag"]["trace"]["answer"]
    assert "等等，请注意方向" not in c_ans
    assert "Hy4-preview" in c_ans and "更便宜" in c_ans


def test_trust_proxy_blocks_spoofed_xff_and_trusts_cf_ip(tmp_path: Path) -> None:
    """验证 trust_proxy=False 时忽略伪造 X-Forwarded-For；trust_proxy=True 时信任 CF-Connecting-IP。"""
    # 1. 默认直连模式：每次换 X-Forwarded-For 仍会被同一 socket IP 精准拦截
    direct_client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(),  # type: ignore[arg-type]
            rate_limit_per_min=2,
            trust_proxy=False,
            trace_db_path=tmp_path / "direct.db",
            turnstile_secret_key="",
        )
    )
    assert direct_client.post(
        "/api/ask",
        headers={"X-Forwarded-For": "1.1.1.1"},
        json={"question": "q1"},
    ).status_code == 200
    assert direct_client.post(
        "/api/ask",
        headers={"X-Forwarded-For": "2.2.2.2"},
        json={"question": "q2"},
    ).status_code == 200
    spoofed_blocked = direct_client.post(
        "/api/ask",
        headers={"X-Forwarded-For": "3.3.3.3"},
        json={"question": "q3"},
    )
    assert spoofed_blocked.status_code == 429

    # 2. 反代模式：按 CF-Connecting-IP 分桶限流
    proxy_client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(),  # type: ignore[arg-type]
            rate_limit_per_min=2,
            trust_proxy=True,
            trace_db_path=tmp_path / "proxy.db",
            turnstile_secret_key="",
        )
    )
    assert proxy_client.post(
        "/api/ask",
        headers={"CF-Connecting-IP": "203.0.113.10"},
        json={"question": "q1"},
    ).status_code == 200
    assert proxy_client.post(
        "/api/ask",
        headers={"CF-Connecting-IP": "203.0.113.10"},
        json={"question": "q2"},
    ).status_code == 200
    assert proxy_client.post(
        "/api/ask",
        headers={"CF-Connecting-IP": "203.0.113.10"},
        json={"question": "q3"},
    ).status_code == 429
    # 不同真实客户端 IP 不受影响
    assert proxy_client.post(
        "/api/ask",
        headers={"CF-Connecting-IP": "198.51.100.22"},
        json={"question": "other"},
    ).status_code == 200


def test_ask_blocks_private_corpus_turnstile_and_daily_budget(tmp_path: Path) -> None:
    """验证私语料拦截（422）、Turnstile 人机校验（403）与全站每日预算熔断（503）。"""
    client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(cost_cny=1.5),  # type: ignore[arg-type]
            rate_limit_per_min=10,
            daily_budget_cny=2.0,
            trace_db_path=tmp_path / "guard.db",
            turnstile_site_key="site-test",
            turnstile_secret_key="secret-test",
            turnstile_verifier=lambda tok, ip: tok == "valid-token",
        )
    )

    # 1. 私有语料 422 拦截
    assert client.post(
        "/api/ask",
        json={"question": "129元套餐送什么？", "corpus": "unicom_5g", "turnstile_token": "valid-token"},
    ).status_code == 422

    # 2. Turnstile 缺失或错误令牌 403 拦截
    assert client.post("/api/ask", json={"question": "deepseek-flash 月费"}).status_code == 403
    assert client.post(
        "/api/ask",
        json={"question": "deepseek-flash 月费", "turnstile_token": "bad"},
    ).status_code == 403

    # 3. 合法令牌首两次放行（累计 3.0 >= 日预算 2.0），第三次触发 503 预算熔断
    assert client.post(
        "/api/ask",
        json={"question": "第 1 次", "turnstile_token": "valid-token"},
    ).status_code == 200
    assert client.post(
        "/api/ask",
        json={"question": "第 2 次", "turnstile_token": "valid-token"},
    ).status_code == 200
    budget_blocked = client.post(
        "/api/ask",
        json={"question": "第 3 次应熔断", "turnstile_token": "valid-token"},
    )
    assert budget_blocked.status_code == 503
    assert "预算熔断" in budget_blocked.json()["detail"]


def test_sse_stream_and_feedback_persistence(tmp_path: Path) -> None:
    """验证 POST /api/ask/stream 输出标准 SSE 帧且携带 trace_id，POST /api/feedback 可回填 SQLite。"""
    client = _ZeroSocketASGIClient(
        create_app(
            agent=_StubAgent(),  # type: ignore[arg-type]
            rate_limit_per_min=10,
            daily_budget_cny=5.0,
            trace_db_path=tmp_path / "stream.db",
            turnstile_secret_key="",
        )
    )

    resp = client.post("/api/ask/stream", json={"question": "deepseek-flash 月费多少？", "mode": "agentic_rag"})
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers.get("content-type", "")
    assert "event: retrieval" in resp.text
    assert "event: tool_result" in resp.text
    assert "event: done" in resp.text

    # 解析最后一帧 done payload 提取 trace_id
    done_payload: dict[str, Any] = {}
    for block in resp.text.split("\n\n"):
        if "event: done" in block:
            for line in block.splitlines():
                if line.startswith("data:"):
                    done_payload = json.loads(line[5:].strip())
    trace_id = done_payload.get("trace_id", "")
    assert len(trace_id) == 16
    assert done_payload["retrieved_chunks"][0]["source_url"].startswith("https://")

    # 反馈回填成功与未知 ID 返回 404
    fb_ok = client.post("/api/feedback", json={"trace_id": trace_id, "vote": 1, "note": "很准确"})
    assert fb_ok.status_code == 200
    assert fb_ok.json()["ok"] is True

    fb_missing = client.post("/api/feedback", json={"trace_id": "nonexistent12345", "vote": -1})
    assert fb_missing.status_code == 404


def test_sliding_window_limiter_recovers_after_window_expires() -> None:
    """验证滑动时间窗过期后配额自动恢复。"""
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60.0)
    assert limiter.check_and_record("1.2.3.4", now=100.0) == (True, 0)
    assert limiter.check_and_record("1.2.3.4", now=110.0) == (True, 0)
    allowed, retry = limiter.check_and_record("1.2.3.4", now=120.0)
    assert allowed is False
    assert retry >= 40
    assert limiter.check_and_record("1.2.3.4", now=161.0) == (True, 0)
