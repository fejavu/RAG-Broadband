"""Function Calling JSON Schema 定义与工具分发路由器（按 corpus 物理隔离）。

面试核心设计点（Design Trade-offs）：
1. 按语料隔离工具集（get_tools_for_corpus）：防止公开版算费工具混入私有语料，或跨语料越权调用。
2. 动态枚举防替代幻觉（model_id enum）：从 models.json 动态读取当前收录的 12 个合法 model_id 写入 JSON Schema，
   从协议层锁死合法入参空间，配合 System Prompt 杜绝模型瞎编 ID 或拿近似模型顶替未收录厂商。
3. 结构化错误回填（Structured Error Observation）：当工具因业务规则冲突（如百炼 Batch+缓存叠加）抛出 ValueError 时，
   路由器捕获异常并序列化为结构化 JSON 回传给 LLM（role="tool"），让模型如实解释冲突原因，而非进程崩溃或自行心算。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from ragbot.core.config import CorpusName, get_settings
from ragbot.corpora.cloud_pricing.tools.pricing_tools import (
    check_model_eligibility,
    compare_models_cost,
    estimate_monthly_api_cost,
    load_models_registry,
)


def get_registered_model_ids(models_path: Path | None = None) -> list[str]:
    """动态读取当前公开语料收录的全部合法 model_id 列表（当前共 12 款）。"""
    paths = get_settings().get_corpus_paths("cloud_pricing")
    registry = load_models_registry(models_path or paths.models_path)
    return [m["model_id"] for m in registry["models"]]


def _build_cloud_pricing_tools_schema(models_path: Path | None = None) -> list[dict[str, Any]]:
    """构建 cloud_pricing 语料专属的 3 个确定性工具 OpenAI/DeepSeek Function Calling Schema。"""
    model_ids = get_registered_model_ids(models_path)
    return [
        {
            "type": "function",
            "function": {
                "name": "estimate_monthly_api_cost",
                "description": (
                    "确定性计算指定大模型的月度 API 账单费用，自动校验错峰折扣、Batch 异步折扣、"
                    "Batch 与缓存互斥冲突、数据驻留加价、跨年定时调价（billing_date）、"
                    "显式缓存写入费（5m/1h）、缓存小时存储费、阶梯全量跳档及跨币种汇率折算。"
                    "注意：仅限调用 enum 中已收录的模型；未收录/未发布厂商（如 Anthropic Claude、GPT-7）严禁调用其他模型替代！"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "model_id": {
                            "type": "string",
                            "enum": model_ids,
                            "description": "知识库已收录的精确模型 ID（严禁用近似模型替代未收录模型）。",
                        },
                        "monthly_input_m_tokens": {
                            "type": "number",
                            "description": "月度总输入 Token 量，单位为百万（Million Tokens，例如 100M 传 100）。",
                        },
                        "monthly_output_m_tokens": {
                            "type": "number",
                            "description": "月度总输出 Token 量，单位为百万（Million Tokens，例如 20M 传 20）。",
                        },
                        "cache_hit_ratio": {
                            "type": "number",
                            "description": "输入 Token 的缓存命中比例，取值范围 0.0 ~ 1.0（如 60% 传 0.6，默认 0.0）。",
                            "default": 0.0,
                        },
                        "cache_write_m_tokens": {
                            "type": "number",
                            "description": "每月显式写入缓存的 Token 量，单位为百万（Million Tokens，默认 0.0）。",
                            "default": 0.0,
                        },
                        "cache_write_ttl": {
                            "type": "string",
                            "enum": ["5m", "1h"],
                            "description": "显式缓存写入保留时长档位，仅限 '5m' 或 '1h'（默认 '5m'）。",
                            "default": "5m",
                        },
                        "cache_storage_m_tokens_hours": {
                            "type": "number",
                            "description": "缓存驻留存储总量，单位为“百万 Token × 小时”（M·hr，默认 0.0）。",
                            "default": 0.0,
                        },
                        "avg_input_tokens_per_request": {
                            "type": "integer",
                            "description": "可选：典型单次请求输入 Token 数（用于阶梯全量跳档与窗口超限校验，未提及时勿传）。",
                        },
                        "use_off_peak": {
                            "type": "boolean",
                            "description": "是否运行在非高峰错峰折扣时段（如 DeepSeek 非高峰 5 折，默认 false）。",
                            "default": False,
                        },
                        "use_batch_api": {
                            "type": "boolean",
                            "description": "是否使用 24 小时异步 Batch API 批处理接口（默认 false）。",
                            "default": False,
                        },
                        "use_data_residency": {
                            "type": "boolean",
                            "description": "是否启用指定区域数据驻留合规附加项（如 OpenAI Data Residency +10%，默认 false）。",
                            "default": False,
                        },
                        "billing_date": {
                            "type": "string",
                            "description": (
                                "账单结算日期，必须为 YYYY-MM-DD 格式（默认 '2026-12-15'）。"
                                "涉及跨年或特定月份调价对比时（如 2026 年 12 月 vs 2027 年 1 月），"
                                "必须分别传入对应月份日期（如 '2026-12-15' 与 '2027-01-15'）各调用一次工具。"
                            ),
                            "default": "2026-12-15",
                        },
                        "target_currency": {
                            "type": "string",
                            "enum": ["USD", "CNY"],
                            "description": "可选目标折算币种（'USD' 或 'CNY'），按知识库参考汇率自动换算。",
                        },
                    },
                    "required": ["model_id", "monthly_input_m_tokens", "monthly_output_m_tokens"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "check_model_eligibility",
                "description": (
                    "根据硬性合规与技术指标筛选候选大模型，返回所有达标模型（eligible_models）"
                    "及不达标模型的明确淘汰原因（rejected_models，包括未披露并发上限、备案不合规、上下文不足、"
                    "或实时对话与 24h Batch 冲突）。凡涉及合规、上下文、并发/QPS、Batch 可行性判断必须调用本工具。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "require_china_filing": {
                            "type": "boolean",
                            "description": "是否要求满足中国大陆境内备案合规（国内面向公众上线业务必须设为 true）。",
                            "default": False,
                        },
                        "min_context_tokens": {
                            "type": "integer",
                            "description": "单次请求所需的最小上下文窗口 Token 数（例如 500K 传 500000，400K 传 400000）。",
                            "default": 0,
                        },
                        "min_concurrency": {
                            "type": "integer",
                            "description": (
                                "所需的最低并发/QPS 上限（例如 1000 并发传 1000；若用户询问某模型具体并发上限，"
                                "也可传入大于 0 的探测值如 1 以核验公开表是否披露了明确并发配额）。"
                            ),
                            "default": 0,
                        },
                        "require_batch_api": {
                            "type": "boolean",
                            "description": "是否要求使用 Batch API 异步批处理折扣。",
                            "default": False,
                        },
                        "require_realtime": {
                            "type": "boolean",
                            "description": "是否为在线实时对话/低延迟交互场景（与 Batch API 互斥检验）。",
                            "default": False,
                        },
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "compare_models_cost",
                "description": (
                    "确定性多模型批量算费、合规过滤与统一币种升序比价工具。"
                    "当用户对比两款及以上模型谁更便宜、或要求在合规/上下文/并发约束下找出最便宜的模型与差价时，"
                    "优先调用本工具，并严格引用返回的 cheapest_model_id、ranked_models、savings_vs_second 与 skipped_models。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "monthly_input_m_tokens": {
                            "type": "number",
                            "description": "月度总输入 Token 量，单位为百万（Million Tokens）。",
                        },
                        "monthly_output_m_tokens": {
                            "type": "number",
                            "description": "月度总输出 Token 量，单位为百万（Million Tokens）。",
                        },
                        "model_ids": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": model_ids,
                            },
                            "description": "可选：指定参与对比的模型 ID 列表；不传则按下方合规/技术条件自动筛选全部达标模型。",
                        },
                        "require_china_filing": {
                            "type": "boolean",
                            "description": "未传 model_ids 时是否仅保留中国大陆境内备案合规模型。",
                            "default": False,
                        },
                        "min_context_tokens": {
                            "type": "integer",
                            "description": "未传 model_ids 时要求的最小上下文窗口 Token 数。",
                            "default": 0,
                        },
                        "min_concurrency": {
                            "type": "integer",
                            "description": "未传 model_ids 时要求的最低并发/QPS 上限。",
                            "default": 0,
                        },
                        "cache_hit_ratio": {
                            "type": "number",
                            "description": "输入 Token 缓存命中比例（0.0 ~ 1.0，默认 0.0）。",
                            "default": 0.0,
                        },
                        "cache_write_m_tokens": {
                            "type": "number",
                            "description": "每月显式写入缓存的百万 Token 数（默认 0.0）。",
                            "default": 0.0,
                        },
                        "cache_write_ttl": {
                            "type": "string",
                            "enum": ["5m", "1h"],
                            "description": "显式缓存写入 TTL 档位（'5m' 或 '1h'，默认 '5m'）。",
                            "default": "5m",
                        },
                        "cache_storage_m_tokens_hours": {
                            "type": "number",
                            "description": "缓存存储总量（百万 Token × 小时，默认 0.0）。",
                            "default": 0.0,
                        },
                        "avg_input_tokens_per_request": {
                            "type": "integer",
                            "description": "可选：典型单次请求输入 Token 数（用于阶梯全量跳档与窗口校验）。",
                        },
                        "use_off_peak": {
                            "type": "boolean",
                            "description": "是否启用错峰折扣（如 DeepSeek 5 折，默认 false）。",
                            "default": False,
                        },
                        "use_batch_api": {
                            "type": "boolean",
                            "description": "是否启用 Batch API 异步折扣（默认 false）。",
                            "default": False,
                        },
                        "use_data_residency": {
                            "type": "boolean",
                            "description": "是否启用数据驻留加价项（默认 false）。",
                            "default": False,
                        },
                        "billing_date": {
                            "type": "string",
                            "description": "账单结算日期（YYYY-MM-DD 格式，默认 '2026-12-15'）。",
                            "default": "2026-12-15",
                        },
                        "target_currency": {
                            "type": "string",
                            "enum": ["CNY", "USD"],
                            "description": "统一折算对比币种（'CNY' 或 'USD'，默认 'CNY'）。",
                            "default": "CNY",
                        },
                    },
                    "required": ["monthly_input_m_tokens", "monthly_output_m_tokens"],
                },
            },
        },
    ]


def get_tools_for_corpus(
    corpus: CorpusName,
    models_path: Path | None = None,
) -> list[dict[str, Any]]:
    """按语料返回物理隔离的 Function Calling 工具定义列表（严禁全局混用）。"""
    if corpus == "cloud_pricing":
        return _build_cloud_pricing_tools_schema(models_path=models_path)
    if corpus == "unicom_5g":
        # 联通 5G 私有语料暂不挂载 cloud_pricing 公开工具，保持严格隔离
        return []
    raise ValueError(f"Unsupported corpus '{corpus}'.")


def _get_tool_handlers_for_corpus(
    corpus: CorpusName,
    models_path: Path | None = None,
) -> dict[str, Callable[..., dict[str, Any]]]:
    """按语料绑定可执行工具函数映射表，防止跨语料越权调用。"""
    if corpus == "cloud_pricing":
        paths = get_settings().get_corpus_paths("cloud_pricing")
        effective_models_path = models_path or paths.models_path
        return {
            "estimate_monthly_api_cost": lambda **kwargs: estimate_monthly_api_cost(
                models_path=effective_models_path,
                **kwargs,
            ),
            "check_model_eligibility": lambda **kwargs: check_model_eligibility(
                models_path=effective_models_path,
                **kwargs,
            ),
            "compare_models_cost": lambda **kwargs: compare_models_cost(
                models_path=effective_models_path,
                **kwargs,
            ),
        }
    if corpus == "unicom_5g":
        return {}
    raise ValueError(f"Unsupported corpus '{corpus}'.")


def dispatch_tool_call(
    corpus: CorpusName,
    tool_name: str,
    raw_arguments: str | dict[str, Any],
    models_path: Path | None = None,
) -> dict[str, Any]:
    """安全分发单次工具调用，将业务异常（ValueError）转化为结构化 JSON 观测回传给大模型。

    返回值始终为可 JSON 序列化的 dict：
    - 成功：{"ok": True, "tool": tool_name, "result": <工具原始返回 dict>}
    - 业务拦截/参数错误：{"ok": False, "tool": tool_name, "error_type": "...", "error": "<中文/英文错误详情>"}
    """
    handlers = _get_tool_handlers_for_corpus(corpus, models_path=models_path)
    if tool_name not in handlers:
        return {
            "ok": False,
            "tool": tool_name,
            "error_type": "unauthorized_or_unknown_tool",
            "error": f"工具 '{tool_name}' 未在语料 '{corpus}' 中注册或无权调用。",
        }

    # 1. 解析模型生成的 JSON 参数字符串
    if isinstance(raw_arguments, str):
        try:
            parsed_args = json.loads(raw_arguments) if raw_arguments.strip() else {}
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "tool": tool_name,
                "error_type": "invalid_json_arguments",
                "error": f"工具入参 JSON 解析失败：{exc}",
            }
    elif isinstance(raw_arguments, dict):
        parsed_args = dict(raw_arguments)
    else:
        return {
            "ok": False,
            "tool": tool_name,
            "error_type": "invalid_argument_type",
            "error": f"不支持的参数类型：{type(raw_arguments).__name__}",
        }

    # 2. 防御模型偶发传入 models_path 覆盖内部安全路径
    parsed_args.pop("models_path", None)

    # 3. 执行确定性工具并捕获业务护栏异常（如 PUB-03 折扣叠加冲突、未收录 model_id、负数 Token）
    try:
        result = handlers[tool_name](**parsed_args)
        return {
            "ok": True,
            "tool": tool_name,
            "arguments": parsed_args,
            "result": result,
        }
    except ValueError as exc:
        return {
            "ok": False,
            "tool": tool_name,
            "arguments": parsed_args,
            "error_type": "rule_or_validation_error",
            "error": str(exc),
        }
    except TypeError as exc:
        return {
            "ok": False,
            "tool": tool_name,
            "arguments": parsed_args,
            "error_type": "argument_signature_error",
            "error": f"参数签名不匹配：{exc}",
        }
