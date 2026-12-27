"""DeepSeek OpenAI-compatible Function Calling Agent Loop (supports A / B / C modes).

架构说明（统一支撑 Phase 2 单题验证、Phase 3 三组对比评测与 Phase 4 Web Demo）：
- direct      (Baseline A)：纯 DeepSeek 直出（无 RAG 检索上下文、无工具）
- basic_rag   (Baseline B)：基础 RAG（检索 Top-K 证据注入上下文、无确定性工具）
- agentic_rag (完整版 C)  ：Agentic RAG（检索 Top-K 证据提供标准 model_id/规则锚点 + 2 个确定性工具循环 + 拒答护栏）
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

import httpx

from ragbot.core.config import CorpusName, LLMEndpoint, Settings, get_settings
from ragbot.core.retrieve import Retriever
from ragbot.corpora.cloud_pricing.agent.prompts import (
    DEFAULT_CURRENT_DATE,
    build_agentic_cloud_pricing_prompt,
    build_basic_rag_cloud_pricing_prompt,
    build_direct_llm_prompt,
    get_current_utc_date,
)
from ragbot.corpora.cloud_pricing.agent.tools_schema import (
    dispatch_tool_call,
    get_registered_model_ids,
    get_tools_for_corpus,
)
from ragbot.corpora.router import get_retriever

AgentMode = Literal["direct", "basic_rag", "agentic_rag"]


@dataclass
class RetrievedChunkTrace:
    """单条检索命中证据摘要，便于评测审计与前端展示。"""

    rank: int
    chunk_id: str
    kind: str
    score: float
    ref_id: str
    preview: str
    source_url: str = ""


@dataclass
class ToolCallTrace:
    """单次工具调用完整轨迹（入参、是否成功、确定性返回或规则冲突报错）。"""

    step: int
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any] | str
    ok: bool
    observation: dict[str, Any]
    latency_ms: float


@dataclass
class AgentRunResult:
    """一次问答执行的完整结果与可回放 Trace。"""

    question: str
    answer: str
    mode: AgentMode
    corpus: CorpusName
    retrieved_chunks: list[RetrievedChunkTrace] = field(default_factory=list)
    tool_calls: list[ToolCallTrace] = field(default_factory=list)
    llm_steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_cny: float = 0.0
    latency_ms: float = 0.0
    stopped_by_max_steps: bool = False
    trace_id: str = ""
    llm_provider: str = ""
    llm_model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _format_evidence_block(hits: list[tuple[Any, float]]) -> tuple[str, list[RetrievedChunkTrace]]:
    """将检索命中的 Chunk 列表格式化为带编号的证据上下文，并提取结构化 Trace。"""
    blocks: list[str] = []
    traces: list[RetrievedChunkTrace] = []
    for rank, (chunk, score) in enumerate(hits, start=1):
        ref_id = (
            chunk.metadata.get("model_id")
            or chunk.metadata.get("rule_id")
            or (chunk.product_ids[0] if chunk.product_ids else chunk.chunk_id)
        )
        blocks.append(f"【证据 {rank}｜{chunk.chunk_id}｜{ref_id}】\n{chunk.text}")
        first_line = chunk.text.splitlines()[0] if chunk.text else ""
        traces.append(
            RetrievedChunkTrace(
                rank=rank,
                chunk_id=chunk.chunk_id,
                kind=chunk.kind,
                score=round(float(score), 4),
                ref_id=str(ref_id),
                preview=first_line[:120],
                source_url=str(chunk.metadata.get("source_url") or ""),
            )
        )
    return "\n\n".join(blocks), traces


class CloudPricingAgent:
    """支持三模式切换与受限步数工具路由的 DeepSeek Agent 运行器。"""

    def __init__(
        self,
        corpus: CorpusName = "cloud_pricing",
        settings: Settings | None = None,
        retriever: Retriever | None = None,
        http_client: httpx.Client | None = None,
        models_path: Path | None = None,
        current_date: str | None = None,
    ) -> None:
        self.corpus: CorpusName = corpus
        self.settings = settings or get_settings()
        self._retriever = retriever
        self._external_client = http_client
        self.models_path = models_path
        self.current_date = current_date

    def _get_retriever(self) -> Retriever:
        if self._retriever is None:
            self._retriever = get_retriever(self.corpus, settings=self.settings)
        return self._retriever

    def _chat_completion(
        self,
        client: httpx.Client,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
    ) -> tuple[dict[str, Any], LLMEndpoint]:
        """调用 OpenAI 兼容 /chat/completions（主通道重试 + 自动故障切换备选 Provider）。"""
        self.settings.require_llm()
        endpoints = self.settings.get_llm_endpoints()
        max_attempts = max(1, self.settings.llm_max_retries + 1)
        last_exc: Exception | None = None

        for ep in endpoints:
            url = ep.base_url.rstrip("/") + "/chat/completions"
            headers = {
                "Authorization": f"Bearer {ep.api_key}",
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "model": ep.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": self.settings.answer_max_tokens,
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"

            for attempt in range(1, max_attempts + 1):
                try:
                    resp = client.post(
                        url,
                        headers=headers,
                        json=payload,
                        timeout=self.settings.llm_timeout_seconds,
                    )
                    if resp.status_code in {429, 500, 502, 503, 504} and attempt < max_attempts:
                        time.sleep(0.8 * attempt)
                        continue
                    resp.raise_for_status()
                    return resp.json(), ep
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    last_exc = exc
                    if (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code < 500
                        and exc.response.status_code != 429
                    ):
                        # 400/401/403 等客户端错误不重试同端点，若存在兜底端点则尝试切换
                        break
                    if attempt < max_attempts:
                        time.sleep(0.8 * attempt)
                        continue
                    break

        assert last_exc is not None
        raise last_exc

    def _chat_completion_stream(
        self,
        client: httpx.Client,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_delta: Callable[[str], None] | None = None,
        temperature: float = 0.0,
    ) -> tuple[dict[str, Any], LLMEndpoint]:
        """SSE token 级真流式调用 /chat/completions；若上游/桩返回标准 JSON 则自动无损回退。"""
        self.settings.require_llm()
        endpoints = self.settings.get_llm_endpoints()
        max_attempts = max(1, self.settings.llm_max_retries + 1)
        last_exc: Exception | None = None

        for ep in endpoints:
            url = ep.base_url.rstrip("/") + "/chat/completions"
            headers = {
                "Authorization": f"Bearer {ep.api_key}",
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "model": ep.model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": self.settings.answer_max_tokens,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"

            for attempt in range(1, max_attempts + 1):
                try:
                    with client.stream(
                        "POST",
                        url,
                        headers=headers,
                        json=payload,
                        timeout=self.settings.llm_timeout_seconds,
                    ) as resp:
                        if resp.status_code in {429, 500, 502, 503, 504} and attempt < max_attempts:
                            time.sleep(0.8 * attempt)
                            continue
                        resp.raise_for_status()
                        content_type = (resp.headers.get("content-type") or "").lower()
                        if "text/event-stream" not in content_type:
                            raw_bytes = resp.read()
                            body = json.loads(raw_bytes.decode("utf-8"))
                            return body, ep

                        content_parts: list[str] = []
                        tc_accum: dict[int, dict[str, Any]] = {}
                        usage: dict[str, Any] = {}
                        for raw_line in resp.iter_lines():
                            line = raw_line.strip()
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            if chunk.get("usage"):
                                usage = chunk["usage"]
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            delta = choices[0].get("delta") or {}
                            text_delta = delta.get("content")
                            if text_delta:
                                content_parts.append(text_delta)
                                if on_delta is not None:
                                    on_delta(text_delta)
                            for tc_delta in delta.get("tool_calls") or []:
                                # Gemini OpenAI 兼容 SSE 端点可能省略 index；缺失时按 id 归槽或分配新槽位
                                raw_idx = tc_delta.get("index")
                                if raw_idx is None:
                                    tc_id = tc_delta.get("id")
                                    if tc_id and any(s["id"] == tc_id for s in tc_accum.values()):
                                        idx = next(k for k, s in tc_accum.items() if s["id"] == tc_id)
                                    elif tc_id or not tc_accum:
                                        idx = len(tc_accum)
                                    else:
                                        idx = max(tc_accum)
                                else:
                                    idx = int(raw_idx)
                                slot = tc_accum.setdefault(
                                    idx,
                                    {
                                        "id": "",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""},
                                    },
                                )
                                if tc_delta.get("id"):
                                    slot["id"] = tc_delta["id"]
                                if tc_delta.get("type"):
                                    slot["type"] = tc_delta["type"]
                                # 保留 Gemini 思考型模型工具调用必需的 extra_content.google.thought_signature，否则第 2 轮会 400
                                if tc_delta.get("extra_content"):
                                    slot["extra_content"] = tc_delta["extra_content"]
                                fn_delta = tc_delta.get("function") or {}
                                if fn_delta.get("name"):
                                    slot["function"]["name"] += fn_delta["name"]
                                if fn_delta.get("arguments"):
                                    slot["function"]["arguments"] += fn_delta["arguments"]

                        assembled_msg: dict[str, Any] = {
                            "role": "assistant",
                            "content": "".join(content_parts),
                        }
                        if tc_accum:
                            assembled_msg["tool_calls"] = [tc_accum[k] for k in sorted(tc_accum)]
                        return {"choices": [{"message": assembled_msg}], "usage": usage}, ep
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    last_exc = exc
                    if (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code < 500
                        and exc.response.status_code != 429
                    ):
                        break
                    if attempt < max_attempts:
                        time.sleep(0.8 * attempt)
                        continue
                    break

        assert last_exc is not None
        raise last_exc

    def run(
        self,
        question: str,
        mode: AgentMode = "agentic_rag",
        top_k: int = 6,
        max_steps: int | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        """执行单次问答，按 mode 切换直出 / 基础 RAG / Agentic Function Calling 循环。"""
        def _emit(event: dict[str, Any]) -> None:
            if on_event is not None:
                on_event(event)

        started = time.perf_counter()
        step_budget = max_steps if max_steps is not None else self.settings.agent_max_steps
        active_date = (self.current_date or "").strip() or get_current_utc_date()

        # 1. 构建检索上下文（direct 模式跳过检索；basic_rag 与 agentic_rag 执行当前语料隔离检索）
        retrieved_traces: list[RetrievedChunkTrace] = []
        evidence_text = ""
        if mode in {"basic_rag", "agentic_rag"}:
            hits = self._get_retriever().search(question, top_k=top_k)
            evidence_text, retrieved_traces = _format_evidence_block(hits)
            _emit({"type": "retrieval", "chunks": [asdict(c) for c in retrieved_traces]})
        else:
            _emit({"type": "retrieval", "chunks": []})

        # 2. 按模式绑定 System Prompt 与语料隔离工具集
        if mode == "direct":
            system_prompt = build_direct_llm_prompt(current_date=active_date)
            user_content = question
            tools_schema: list[dict[str, Any]] = []
        elif mode == "basic_rag":
            system_prompt = build_basic_rag_cloud_pricing_prompt(current_date=active_date)
            user_content = f"【用户问题】\n{question}\n\n【知识库检索资料】\n{evidence_text}"
            tools_schema = []
        elif mode == "agentic_rag":
            reg_ids = (
                get_registered_model_ids(self.models_path)
                if self.corpus == "cloud_pricing"
                else []
            )
            system_prompt = build_agentic_cloud_pricing_prompt(
                current_date=active_date,
                registered_models=reg_ids,
                models_path=self.models_path,
            )
            user_content = (
                f"【用户问题】\n{question}\n\n"
                f"【知识库检索资料（供核对精确 model_id、规则编号与收录边界，算费与筛选必须调用工具）】\n"
                f"{evidence_text}"
            )
            tools_schema = get_tools_for_corpus(self.corpus, models_path=self.models_path)
        else:
            raise ValueError(f"Unsupported mode '{mode}'.")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        tool_traces: list[ToolCallTrace] = []
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_cost_cny = 0.0
        used_provider = ""
        used_model = ""
        llm_steps = 0
        final_answer = ""
        stopped_by_max_steps = False

        # 3. 执行多轮 Function Calling 工具路由循环
        own_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=self.settings.llm_timeout_seconds)
        try:
            for step_idx in range(1, step_budget + 1):
                if on_event is not None:
                    body, ep = self._chat_completion_stream(
                        client=client,
                        messages=messages,
                        tools=tools_schema if tools_schema else None,
                        on_delta=lambda d: _emit({"type": "answer_delta", "delta": d}),
                    )
                else:
                    body, ep = self._chat_completion(
                        client=client,
                        messages=messages,
                        tools=tools_schema if tools_schema else None,
                    )
                llm_steps += 1
                used_provider = ep.provider
                used_model = ep.model
                usage = body.get("usage") or {}
                step_pt = int(usage.get("prompt_tokens") or 0)
                step_ct = int(usage.get("completion_tokens") or 0)
                total_prompt_tokens += step_pt
                total_completion_tokens += step_ct
                total_cost_cny += (
                    step_pt / 1_000_000 * ep.price_input_per_m
                    + step_ct / 1_000_000 * ep.price_output_per_m
                )
                _emit({"type": "llm_step", "step": step_idx, "provider": ep.provider, "model": ep.model})

                msg = body["choices"][0]["message"]
                tool_calls = msg.get("tool_calls") or []

                # 若模型未发起工具调用（或处于 direct / basic_rag 模式），直接收敛输出答案
                if not tool_calls:
                    final_answer = (msg.get("content") or "").strip()
                    break

                # 将模型的 tool_calls 消息原样追加入对话历史（符合 OpenAI/Gemini/DeepSeek 多轮协议）
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        "tool_calls": tool_calls,
                    }
                )

                # 逐个执行本轮并发请求的工具（如跨年两次算费、两款模型比价），并回填 role="tool"
                for tc in tool_calls:
                    call_id = tc.get("id", f"call_{step_idx}")
                    fn_info = tc.get("function") or {}
                    fn_name = fn_info.get("name", "")
                    raw_args = fn_info.get("arguments", "{}")

                    try:
                        parsed_args_preview: dict[str, Any] | str = (
                            json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else raw_args
                        )
                    except json.JSONDecodeError:
                        parsed_args_preview = raw_args
                    _emit({
                        "type": "tool_start",
                        "step": step_idx,
                        "tool_name": fn_name,
                        "arguments": parsed_args_preview,
                    })

                    t0 = time.perf_counter()
                    observation = dispatch_tool_call(
                        corpus=self.corpus,
                        tool_name=fn_name,
                        raw_arguments=raw_args,
                        models_path=self.models_path,
                    )
                    tc_ms = round((time.perf_counter() - t0) * 1000, 2)

                    tc_trace = ToolCallTrace(
                        step=step_idx,
                        tool_call_id=call_id,
                        tool_name=fn_name,
                        arguments=observation.get("arguments", raw_args),
                        ok=bool(observation.get("ok")),
                        observation=observation,
                        latency_ms=tc_ms,
                    )
                    tool_traces.append(tc_trace)
                    _emit({
                        "type": "tool_result",
                        "step": step_idx,
                        "tool_name": fn_name,
                        "ok": tc_trace.ok,
                        "trace": asdict(tc_trace),
                    })
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": json.dumps(observation, ensure_ascii=False),
                        }
                    )
            else:
                # 步数耗尽兜底保护：关闭 tools 强制模型基于已获取的工具结果生成总结回答
                stopped_by_max_steps = True
                messages.append(
                    {
                        "role": "user",
                        "content": "已达到最大工具调用步数上限，请立即基于上方已返回的工具结果与检索资料给出最终回答。",
                    }
                )
                if on_event is not None:
                    body, ep = self._chat_completion_stream(
                        client=client,
                        messages=messages,
                        tools=None,
                        on_delta=lambda d: _emit({"type": "answer_delta", "delta": d}),
                    )
                else:
                    body, ep = self._chat_completion(client=client, messages=messages, tools=None)
                llm_steps += 1
                used_provider = ep.provider
                used_model = ep.model
                usage = body.get("usage") or {}
                step_pt = int(usage.get("prompt_tokens") or 0)
                step_ct = int(usage.get("completion_tokens") or 0)
                total_prompt_tokens += step_pt
                total_completion_tokens += step_ct
                total_cost_cny += (
                    step_pt / 1_000_000 * ep.price_input_per_m
                    + step_ct / 1_000_000 * ep.price_output_per_m
                )
                _emit({"type": "llm_step", "step": llm_steps, "provider": ep.provider, "model": ep.model})
                final_answer = (body["choices"][0]["message"].get("content") or "").strip()
        finally:
            if own_client:
                client.close()

        total_ms = round((time.perf_counter() - started) * 1000, 1)
        cost_cny = round(total_cost_cny, 6)

        return AgentRunResult(
            question=question,
            answer=final_answer,
            mode=mode,
            corpus=self.corpus,
            retrieved_chunks=retrieved_traces,
            tool_calls=tool_traces,
            llm_steps=llm_steps,
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            estimated_cost_cny=cost_cny,
            latency_ms=total_ms,
            stopped_by_max_steps=stopped_by_max_steps,
            llm_provider=used_provider,
            llm_model=used_model,
        )
