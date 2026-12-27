"""生产级可交互 Web Demo 服务端（pricing.frontierbrief.app）。

安全与可观测设计点：
1. 语料硬隔离锁（Public-Only Corpus Lock）：服务端固定绑定 corpus="cloud_pricing"，
   绝不加载或暴露 data/{raw,corpus,derived,index,eval} 下的任何联通 5G 私有数据。
2. 防伪造代理头限流（TRUST_PROXY + CF-Connecting-IP）：仅当显式开启 TRUST_PROXY=true（处于 Cloudflare/Caddy 后）
   才信任 CF-Connecting-IP / X-Forwarded-For；默认直连模式下严格使用 socket IP，彻底堵死伪造头绕过限流。
3. Cloudflare Turnstile + 单 IP 滑动窗口 + 全站每日预算硬熔断：三层护栏保护免费 API 额度。
4. SQLite TraceStore 持久化 + 用户 👍/👎 反馈回填 + SSE /api/ask/stream 实时进度流推送。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import queue
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Literal

# 允许直接运行本文件，或运行兼容入口 src/ragbot/serve/app.py
_REPO_ROOT = Path(__file__).resolve().parents[5]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / ".pylibs"):
    if _extra.exists() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field, field_validator  # noqa: E402

from ragbot.core.bm25 import BM25Index  # noqa: E402
from ragbot.core.config import get_settings  # noqa: E402
from ragbot.corpora.cloud_pricing.agent.cli import load_public_golden_cases  # noqa: E402
from ragbot.corpora.cloud_pricing.agent.runner import AgentMode, CloudPricingAgent  # noqa: E402
from ragbot.corpora.cloud_pricing.retrieve import CloudPricingRetriever  # noqa: E402
from ragbot.corpora.cloud_pricing.tools.pricing_tools import load_models_registry  # noqa: E402
from ragbot.corpora.router import get_retriever  # noqa: E402
from ragbot.obs.trace_store import TraceStore  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

TurnstileVerifier = Callable[[str, str], bool]


class SlidingWindowRateLimiter:
    """线程安全的单 IP 滑动时间窗内存限流器（无 Redis 等外部重依赖，适合轻量公网 Demo）。"""

    def __init__(self, max_requests: int = 10, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def check_and_record(self, client_ip: str, now: float | None = None) -> tuple[bool, int]:
        """校验并记录一次请求。返回 (是否放行, 建议重试等待秒数)。"""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds
        with self._lock:
            bucket = self._hits.get(client_ip)
            if bucket is None:
                bucket = deque()
                self._hits[client_ip] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (ts - bucket[0])) + 1)
                return False, retry_after
            bucket.append(ts)
            # 顺手清理长期闲置的空桶，防止公网长驻内存缓慢增长
            if len(self._hits) > 2048:
                stale_ips = [ip for ip, q in self._hits.items() if not q or q[-1] <= cutoff]
                for ip in stale_ips:
                    self._hits.pop(ip, None)
            return True, 0


class AskRequest(BaseModel):
    """在线问答请求体（锁死仅允许 cloud_pricing 公开语料）。"""

    question: str = Field(..., min_length=1, max_length=1000, description="用户问题（最长 1000 字符）")
    mode: AgentMode = Field(default="agentic_rag", description="direct | basic_rag | agentic_rag")
    corpus: Literal["cloud_pricing"] = Field(
        default="cloud_pricing",
        description="公开版服务端仅允许访问 cloud_pricing 语料",
    )
    top_k: int = Field(default=6, ge=1, le=12)
    turnstile_token: str = Field(default="", max_length=4096)

    @field_validator("question")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("问题内容不能为空。")
        return cleaned


class FeedbackRequest(BaseModel):
    """前端 👍/👎 反馈回填请求体。"""

    trace_id: str = Field(..., min_length=4, max_length=64)
    vote: Literal[1, -1]
    note: str = Field(default="", max_length=500)


def _extract_client_ip(request: Request, trust_proxy: bool = False) -> str:
    """提取真实客户端 IP。仅在 trust_proxy=True 时信任 Cloudflare/反向代理透传头。"""
    if trust_proxy:
        cf_ip = request.headers.get("cf-connecting-ip")
        if cf_ip and cf_ip.strip():
            return cf_ip.strip()
        xff = request.headers.get("x-forwarded-for")
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _verify_turnstile_token(secret_key: str, token: str, client_ip: str) -> bool:
    """向 Cloudflare Turnstile siteverify 接口校验前端人机校验令牌。"""
    if not token:
        return False
    try:
        resp = httpx.post(
            TURNSTILE_VERIFY_URL,
            data={"secret": secret_key, "response": token, "remoteip": client_ip},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return False
        body = resp.json()
        return bool(body.get("success"))
    except httpx.HTTPError:
        return False


def _format_sse(event: str, data: dict[str, Any]) -> str:
    """编码单帧标准 SSE 消息。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _invoke_agent_run(
    agent: Any,
    question: str,
    mode: AgentMode,
    top_k: int,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """兼容支持 on_event 回调的正式 Agent 与测试桩 StubAgent。"""
    sig = inspect.signature(agent.run)
    if on_event is not None and "on_event" in sig.parameters:
        return agent.run(question=question, mode=mode, top_k=top_k, on_event=on_event)
    result = agent.run(question=question, mode=mode, top_k=top_k)
    if on_event is not None:
        raw = result.to_dict()
        on_event({"type": "retrieval", "chunks": raw.get("retrieved_chunks") or []})
        for tc in raw.get("tool_calls") or []:
            on_event({
                "type": "tool_result",
                "step": tc.get("step", 1),
                "tool_name": tc.get("tool_name", ""),
                "ok": bool(tc.get("ok")),
                "trace": tc,
            })
    return result


def create_app(
    agent: CloudPricingAgent | None = None,
    rate_limit_per_min: int | None = None,
    rate_window_seconds: float = 60.0,
    trust_proxy: bool | None = None,
    daily_budget_cny: float | None = None,
    trace_db_path: Path | str | None = None,
    turnstile_site_key: str | None = None,
    turnstile_secret_key: str | None = None,
    turnstile_verifier: TurnstileVerifier | None = None,
) -> FastAPI:
    """构建公开版 Web Demo 的 FastAPI 实例（支持测试注入 mock agent、临时 DB 与校验器）。"""
    settings = get_settings()
    paths = settings.get_corpus_paths("cloud_pricing")

    effective_limit = (
        rate_limit_per_min
        if rate_limit_per_min is not None
        else int(os.environ.get("RAGBOT_RATE_LIMIT_PER_MIN", "10"))
    )
    effective_trust_proxy = settings.trust_proxy if trust_proxy is None else trust_proxy
    effective_budget = settings.daily_budget_cny if daily_budget_cny is None else daily_budget_cny
    effective_db_path = Path(trace_db_path) if trace_db_path is not None else settings.trace_db_path
    effective_site_key = settings.turnstile_site_key if turnstile_site_key is None else turnstile_site_key
    effective_secret_key = (
        settings.turnstile_secret_key if turnstile_secret_key is None else turnstile_secret_key
    )

    limiter = SlidingWindowRateLimiter(
        max_requests=effective_limit,
        window_seconds=rate_window_seconds,
    )
    feedback_limiter = SlidingWindowRateLimiter(
        max_requests=30,
        window_seconds=60.0,
    )
    trace_store = TraceStore(effective_db_path)

    # 预加载公开语料元数据、黄金题与只读检索器，并支持按文件 mtime/size 热重载
    assert paths.models_path is not None and paths.rules_path is not None
    golden_map = load_public_golden_cases(paths.eval_path)
    ablation_json_path = paths.reports_dir / "cloud_pricing_ablation.json"

    class _CorpusState:
        """线程安全的公开语料状态快照：采集器更新 models.json/BM25 后免重启自动热重载。"""

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._sig: tuple[tuple[int, int] | None, ...] = ()
            self.registry: dict[str, Any] = load_models_registry(paths.models_path)
            self.rules_payload: dict[str, Any] = json.loads(paths.rules_path.read_text(encoding="utf-8"))
            self.reload_count = 0
            self._sig = self._snapshot_sig()

        def _file_sig(self, p: Path | None) -> tuple[int, int] | None:
            if p is None or not p.exists():
                return None
            st = p.stat()
            return (st.st_mtime_ns, st.st_size)

        def _snapshot_sig(self) -> tuple[tuple[int, int] | None, ...]:
            return (
                self._file_sig(paths.models_path),
                self._file_sig(paths.rules_path),
                self._file_sig(paths.index_path),
            )

        def reload_if_needed(self, target_agent: Any = None, reload_retriever: bool = False) -> bool:
            current = self._snapshot_sig()
            if current == self._sig:
                return False
            with self._lock:
                current = self._snapshot_sig()
                if current == self._sig:
                    return False
                new_registry = load_models_registry(paths.models_path)
                new_rules = json.loads(paths.rules_path.read_text(encoding="utf-8"))
                if reload_retriever and target_agent is not None and paths.index_path.exists():
                    new_index = BM25Index.load(paths.index_path)
                    target_agent._retriever = CloudPricingRetriever(new_index)
                self.registry = new_registry
                self.rules_payload = new_rules
                self._sig = current
                self.reload_count += 1
                return True

    corpus_state = _CorpusState()

    if agent is None:
        retriever = get_retriever("cloud_pricing", settings=settings)
        runtime_agent: Any = CloudPricingAgent(
            corpus="cloud_pricing",
            settings=settings,
            retriever=retriever,
            models_path=paths.models_path,
        )
    else:
        runtime_agent = agent

    endpoints = settings.get_llm_endpoints()
    active_provider = endpoints[0].provider if endpoints else ""
    active_model = endpoints[0].model if endpoints else ""

    app = FastAPI(
        title="FrontierBrief — 大模型 API 定价与合规选型 Agent (Public Demo)",
        version="0.3.0",
        description="Deterministic Tool-Augmented Agentic RAG Demo (corpus=cloud_pricing)",
    )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _load_ablation_cache() -> dict[str, Any] | None:
        if ablation_json_path.exists():
            return json.loads(ablation_json_path.read_text(encoding="utf-8"))
        return None

    def _check_ask_guards(payload: AskRequest, request: Request) -> tuple[str, JSONResponse | None]:
        """依次执行 Turnstile 人机校验（403）→ 单 IP 滑动窗口限流（429）→ 全局日预算熔断（503）。"""
        client_ip = _extract_client_ip(request, trust_proxy=effective_trust_proxy)

        if effective_secret_key:
            verifier = (
                turnstile_verifier
                if turnstile_verifier is not None
                else (lambda tok, ip: _verify_turnstile_token(effective_secret_key, tok, ip))
            )
            if not verifier(payload.turnstile_token, client_ip):
                return client_ip, JSONResponse(
                    status_code=403,
                    content={"detail": "人机校验未通过，请完成 Cloudflare Turnstile 验证后重试。"},
                )

        allowed, retry_after = limiter.check_and_record(client_ip)
        if not allowed:
            return client_ip, JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={
                    "detail": (
                        f"请求过于频繁：单 IP 每分钟最多调用 {effective_limit} 次在线模型（约 {retry_after} 秒后恢复）。"
                        "你仍可随时点击左侧 PUB-01 ~ PUB-19 秒看离线三组评测回放！"
                    )
                },
            )

        if effective_budget > 0:
            today_spend, _ = trace_store.get_daily_spend_cny()
            if today_spend >= effective_budget:
                return client_ip, JSONResponse(
                    status_code=503,
                    content={
                        "detail": (
                            f"今日公网免费在线体验额度（¥{effective_budget:.2f}）已触发预算熔断，将在 UTC 00:00 自动恢复。"
                            "您仍可无限制点击左侧 PUB-01 ~ PUB-19 查看离线三组对比评测回放！"
                        )
                    },
                )

        return client_ip, None

    def _has_running_loop() -> bool:
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    @app.get("/", include_in_schema=False)
    async def index_page() -> HTMLResponse:
        index_html = STATIC_DIR / "index.html"
        if not index_html.exists():
            raise HTTPException(status_code=404, detail="前端静态页 static/index.html 尚未构建。")
        return HTMLResponse(index_html.read_text(encoding="utf-8"))

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        corpus_state.reload_if_needed(target_agent=runtime_agent, reload_retriever=(agent is None))
        today_spend, today_requests = trace_store.get_daily_spend_cny()
        return {
            "status": "ok",
            "corpus": "cloud_pricing",
            "models_count": len(corpus_state.registry["models"]),
            "rules_count": len(corpus_state.rules_payload["rules"]),
            "golden_cases_count": len(golden_map),
            "rate_limit_per_min": effective_limit,
            "trust_proxy": effective_trust_proxy,
            "llm_configured": bool(endpoints),
            "llm_provider": active_provider,
            "llm_model": active_model,
            "turnstile_enabled": bool(effective_secret_key),
            "daily_budget_cny": effective_budget,
            "today_spend_cny": today_spend,
            "today_requests": today_requests,
            "reload_count": corpus_state.reload_count,
        }

    @app.get("/api/meta")
    async def get_meta() -> dict[str, Any]:
        """返回前端初始化所需的全部模型清单、规则、黄金预设题及三组评测汇总表。"""
        corpus_state.reload_if_needed(target_agent=runtime_agent, reload_retriever=(agent is None))
        registry = corpus_state.registry
        rules_payload = corpus_state.rules_payload
        ablation = _load_ablation_cache()
        per_case_status: dict[str, dict[str, bool]] = {}
        if ablation:
            for mode_key, items in ablation.get("results", {}).items():
                for rec in items:
                    per_case_status.setdefault(rec["case_id"], {})[mode_key] = bool(
                        rec["grade"]["passed"]
                    )

        cases_list = [{**item, "ablation_pass": per_case_status.get(cid, {})} for cid, item in golden_map.items()]
        today_spend, today_requests = trace_store.get_daily_spend_cny()

        return {
            "corpus": "cloud_pricing",
            "verified_at": registry.get("verified_at", "2026-12-08"),
            "fx_reference": registry.get("fx_reference", {}),
            "rate_limit_per_min": effective_limit,
            "trust_proxy": effective_trust_proxy,
            "llm_provider": active_provider,
            "llm_model": active_model,
            "turnstile_enabled": bool(effective_secret_key),
            "turnstile_site_key": effective_site_key if effective_secret_key else "",
            "daily_budget_cny": effective_budget,
            "today_spend_cny": today_spend,
            "today_requests": today_requests,
            "models": [
                {
                    "model_id": m["model_id"],
                    "display_name": m["display_name"],
                    "provider": m["provider"],
                    "currency": m["currency"],
                    "context_window_tokens": m["context_window_tokens"],
                    "max_concurrency": m.get("max_concurrency"),
                    "china_filing_compliant": m.get("china_filing_compliant", False),
                    "supports_batch": m.get("supports_batch", False),
                    "supports_off_peak_discount": m.get("supports_off_peak_discount", False),
                    "pricing_per_1m_tokens": m["pricing_per_1m_tokens"],
                    "channel_type": m.get("channel_type") or "first_party",
                    "has_context_tiers": bool(m.get("context_tiers")),
                    "source_url": m.get("source_url", ""),
                }
                for m in registry["models"]
            ],
            "rules": rules_payload["rules"],
            "cases": cases_list,
            "ablation_summaries": ablation.get("summaries", {}) if ablation else {},
        }

    @app.get("/api/ablation/{case_id}")
    async def get_case_ablation(case_id: str) -> dict[str, Any]:
        """零成本秒开回放指定黄金题的 Baseline A / Baseline B / 完整版 C 三组真实评测结果与 Trace。"""
        key = case_id.upper()
        if key not in golden_map:
            raise HTTPException(status_code=404, detail=f"未找到黄金题号：{case_id}")
        ablation = _load_ablation_cache()
        if not ablation:
            raise HTTPException(status_code=404, detail="评测报告 cloud_pricing_ablation.json 尚未生成。")

        comparison: dict[str, Any] = {}
        for mode_key, items in ablation.get("results", {}).items():
            matched = next((r for r in items if r["case_id"] == key), None)
            if matched:
                comparison[mode_key] = matched

        return {
            "case_id": key,
            "golden": golden_map[key],
            "comparison": comparison,
        }

    @app.post("/api/ask", response_model=None)
    async def ask_question(payload: AskRequest, request: Request) -> dict[str, Any] | JSONResponse:
        """执行在线实时问答（受 Turnstile / 单 IP 限流 / 全局日预算熔断保护并落盘 TraceStore）。"""
        client_ip, blocked = _check_ask_guards(payload, request)
        if blocked is not None:
            return blocked
        corpus_state.reload_if_needed(target_agent=runtime_agent, reload_retriever=(agent is None))

        try:
            if _has_running_loop():
                result = await asyncio.to_thread(
                    _invoke_agent_run,
                    runtime_agent,
                    payload.question,
                    payload.mode,
                    payload.top_k,
                    None,
                )
            else:
                result = _invoke_agent_run(runtime_agent, payload.question, payload.mode, payload.top_k, None)
            data = result.to_dict()
            trace_id = trace_store.record_trace(data, client_ip=client_ip, status="ok")
            data["trace_id"] = trace_id
            return data
        except RuntimeError as exc:
            trace_store.record_trace(
                {"question": payload.question, "mode": payload.mode, "corpus": payload.corpus},
                client_ip=client_ip,
                status="error",
                error_detail=str(exc),
            )
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except httpx.HTTPError as exc:
            trace_store.record_trace(
                {"question": payload.question, "mode": payload.mode, "corpus": payload.corpus},
                client_ip=client_ip,
                status="error",
                error_detail=str(exc),
            )
            raise HTTPException(status_code=502, detail=f"上游大模型接口请求异常：{exc}") from exc

    @app.post("/api/ask/stream", response_model=None)
    async def ask_question_stream(
        payload: AskRequest, request: Request
    ) -> StreamingResponse | JSONResponse:
        """SSE 流式推送检索命中、工具调用起止与最终回答，消除 6~11 秒白屏等待体感。"""
        client_ip, blocked = _check_ask_guards(payload, request)
        if blocked is not None:
            return blocked
        corpus_state.reload_if_needed(target_agent=runtime_agent, reload_retriever=(agent is None))

        if not _has_running_loop():
            # 零套接字纯协程测试模式：同步收集事件后按标准 SSE 帧格式吐出
            collected: list[dict[str, Any]] = []
            try:
                result = _invoke_agent_run(
                    runtime_agent,
                    payload.question,
                    payload.mode,
                    payload.top_k,
                    collected.append,
                )
                data = result.to_dict()
                trace_id = trace_store.record_trace(data, client_ip=client_ip, status="ok")
                data["trace_id"] = trace_id
                frames = [_format_sse(str(ev.get("type", "event")), ev) for ev in collected]
                frames.append(_format_sse("done", data))
            except Exception as exc:  # noqa: BLE001
                trace_store.record_trace(
                    {"question": payload.question, "mode": payload.mode, "corpus": payload.corpus},
                    client_ip=client_ip,
                    status="error",
                    error_detail=str(exc),
                )
                frames = [_format_sse("error", {"detail": str(exc)})]

            return PlainTextResponse(
                "".join(frames),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        # 真实 Uvicorn 异步运行模式：后台线程执行 Agent，实时推送 SSE 进度事件
        event_queue: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

        def _worker() -> None:
            try:
                result = _invoke_agent_run(
                    runtime_agent,
                    payload.question,
                    payload.mode,
                    payload.top_k,
                    lambda ev: event_queue.put((str(ev.get("type", "event")), ev)),
                )
                data = result.to_dict()
                trace_id = trace_store.record_trace(data, client_ip=client_ip, status="ok")
                data["trace_id"] = trace_id
                event_queue.put(("done", data))
            except Exception as exc:  # noqa: BLE001
                trace_store.record_trace(
                    {"question": payload.question, "mode": payload.mode, "corpus": payload.corpus},
                    client_ip=client_ip,
                    status="error",
                    error_detail=str(exc),
                )
                event_queue.put(("error", {"detail": str(exc)}))
            finally:
                event_queue.put(None)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()

        async def _live_gen():
            while True:
                item = await asyncio.to_thread(event_queue.get)
                if item is None:
                    break
                ev_type, ev_payload = item
                yield _format_sse(ev_type, ev_payload)

        return StreamingResponse(
            _live_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/feedback", response_model=None)
    async def submit_feedback(payload: FeedbackRequest, request: Request) -> dict[str, Any] | JSONResponse:
        """接收前端 👍/👎 反馈并回填到 SQLite TraceStore，形成线上数据飞轮（带单 IP 限流）。"""
        client_ip = _extract_client_ip(request, trust_proxy=effective_trust_proxy)
        allowed, retry_after = feedback_limiter.check_and_record(client_ip)
        if not allowed:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={"detail": f"反馈提交过于频繁，请在 {retry_after} 秒后重试。"},
            )
        updated = trace_store.update_feedback(payload.trace_id, payload.vote, payload.note)
        if not updated:
            raise HTTPException(status_code=404, detail=f"未找到 trace_id：{payload.trace_id}")
        return {"ok": True, "trace_id": payload.trace_id, "vote": payload.vote}

    return app


app = create_app()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start the public cloud_pricing Web Demo server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (use 0.0.0.0 for public server)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload for development")
    args = parser.parse_args(argv)

    print(f"启动 FrontierBrief 公开版 Web Demo (corpus=cloud_pricing) -> http://{args.host}:{args.port}")
    target: Any = "ragbot.corpora.cloud_pricing.serve.app:app" if args.reload else app
    uvicorn.run(target, host=args.host, port=args.port, reload=args.reload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
