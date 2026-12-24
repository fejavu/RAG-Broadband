"""轻量 SQLite 线上 Trace 持久化与日预算账本（零外部重依赖）。

设计目标：
1. 线上每次问答（含模式、模型 Provider、检索证据、Function Calling 轨迹、耗时与估算成本）全部落盘；
2. 客户端 IP 仅存 SHA-256 前 16 位不可逆哈希，兼顾限流/异常审计与用户隐私合规；
3. 为全局日预算硬熔断器（DAILY_BUDGET_CNY）提供跨请求、可重启保留的当日累计消耗查询；
4. 支持前端 👍/👎 反馈回填，便于定期捞取真实 Badcase 扩充金标评测集。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def hash_client_ip(client_ip: str) -> str:
    """对客户端 IP 做不可逆 SHA-256 截断哈希，避免明文落盘。"""
    normalized = (client_ip or "unknown").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _utc_now_and_date() -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return now.isoformat(), now.strftime("%Y-%m-%d")


class TraceStore:
    """线程安全的 SQLite Trace 存储与日消耗统计器。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS traces (
                    trace_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    utc_date TEXT NOT NULL,
                    client_ip_hash TEXT NOT NULL,
                    corpus TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    llm_provider TEXT NOT NULL DEFAULT '',
                    llm_model TEXT NOT NULL DEFAULT '',
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    retrieved_json TEXT NOT NULL,
                    tool_calls_json TEXT NOT NULL,
                    llm_steps INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_cny REAL NOT NULL DEFAULT 0.0,
                    latency_ms REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'ok',
                    error_detail TEXT NOT NULL DEFAULT '',
                    feedback INTEGER,
                    feedback_note TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_traces_utc_date ON traces(utc_date)")
            conn.commit()

    def record_trace(
        self,
        result_dict: dict[str, Any],
        client_ip: str = "",
        status: str = "ok",
        error_detail: str = "",
        utc_date: str | None = None,
    ) -> str:
        """持久化单次问答 Trace 并返回唯一 trace_id（16 位十六进制）。"""
        trace_id = str(result_dict.get("trace_id") or "").strip() or uuid.uuid4().hex[:16]
        created_at, default_date = _utc_now_and_date()
        effective_date = utc_date or default_date
        ip_hash = hash_client_ip(client_ip)

        retrieved_json = json.dumps(result_dict.get("retrieved_chunks") or [], ensure_ascii=False)
        tool_calls_json = json.dumps(result_dict.get("tool_calls") or [], ensure_ascii=False)

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO traces (
                    trace_id, created_at, utc_date, client_ip_hash,
                    corpus, mode, llm_provider, llm_model,
                    question, answer, retrieved_json, tool_calls_json,
                    llm_steps, prompt_tokens, completion_tokens,
                    estimated_cost_cny, latency_ms, status, error_detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_id,
                    created_at,
                    effective_date,
                    ip_hash,
                    str(result_dict.get("corpus") or "cloud_pricing"),
                    str(result_dict.get("mode") or ""),
                    str(result_dict.get("llm_provider") or ""),
                    str(result_dict.get("llm_model") or ""),
                    str(result_dict.get("question") or ""),
                    str(result_dict.get("answer") or ""),
                    retrieved_json,
                    tool_calls_json,
                    int(result_dict.get("llm_steps") or 0),
                    int(result_dict.get("prompt_tokens") or 0),
                    int(result_dict.get("completion_tokens") or 0),
                    float(result_dict.get("estimated_cost_cny") or 0.0),
                    float(result_dict.get("latency_ms") or 0.0),
                    status,
                    error_detail,
                ),
            )
            conn.commit()
        return trace_id

    def get_daily_spend_cny(self, utc_date: str | None = None) -> tuple[float, int]:
        """查询指定 UTC 日期（默认今天）的累计估算开销（CNY）与请求总次数。"""
        _, default_date = _utc_now_and_date()
        effective_date = utc_date or default_date
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost_cny), 0.0) AS spend, COUNT(*) AS cnt
                FROM traces
                WHERE utc_date = ?
                """,
                (effective_date,),
            ).fetchone()
        return round(float(row["spend"]), 6), int(row["cnt"])

    def update_feedback(self, trace_id: str, vote: int, note: str = "") -> bool:
        """更新指定 trace_id 的用户评价（1=👍，-1=👎）。未命中返回 False。"""
        if vote not in (1, -1):
            raise ValueError("vote must be 1 or -1.")
        cleaned_note = (note or "").strip()[:500]
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "UPDATE traces SET feedback = ?, feedback_note = ? WHERE trace_id = ?",
                (vote, cleaned_note, trace_id),
            )
            conn.commit()
            return cursor.rowcount > 0

    def get_summary_stats(self, utc_date: str | None = None) -> dict[str, Any]:
        """返回运行观测概览（当日消耗/次数、累计条数与正负反馈统计）。"""
        today_spend, today_count = self.get_daily_spend_cny(utc_date=utc_date)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN feedback = 1 THEN 1 ELSE 0 END) AS pos,
                    SUM(CASE WHEN feedback = -1 THEN 1 ELSE 0 END) AS neg
                FROM traces
                """
            ).fetchone()
        return {
            "today_spend_cny": today_spend,
            "today_requests": today_count,
            "total_traces": int(row["total"] or 0),
            "positive_feedback": int(row["pos"] or 0),
            "negative_feedback": int(row["neg"] or 0),
        }
