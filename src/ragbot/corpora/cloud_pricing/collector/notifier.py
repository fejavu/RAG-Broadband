"""Grok Bot HTTP Webhook 主通知器 + SMTP 可选兜底通知器。

严格对齐 2026-12-21 Grok Bot 官方确认协议（见 SYNC_BOARD.md 第四节）：
- 请求方式：POST，Content-Type: application/json
- 鉴权方式：
  - bearer（默认）：Authorization: Bearer <GROK_BOT_WEBHOOK_KEY>
  - hmac：GitHub 风格 X-Hub-Signature-256: sha256=<hmac_sha256_hex>
- 覆盖 3 类事件：pr_opened | price_anomaly_alert | fetch_failed
- SMTP 仅作可选兜底（Webhook 未配置或连续重试失败后才触发）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import smtplib
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Literal

import httpx

EventType = Literal["pr_opened", "price_anomaly_alert", "fetch_failed", "zero_models_alert"]
AuthHeaderMode = Literal["bearer", "hmac"]


@dataclass
class WebhookEvent:
    """发往 Grok Bot Webhook 的标准 JSON 事件载荷。"""

    event_type: EventType
    run_id: str
    changed_providers: list[str] = field(default_factory=list)
    diff_summary: list[str] = field(default_factory=list)
    anomaly_alerts: list[str] = field(default_factory=list)
    pytest_passed: bool | None = None
    pr_url: str = ""
    action_required: str = ""
    source: str = "pricing.frontierbrief.app"
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NotifyResult:
    """单次通知派发结果摘要。"""

    ok: bool
    channel: Literal["webhook", "smtp", "none"]
    status_code: int = 0
    attempts: int = 0
    error: str = ""


class GrokBotNotifier:
    """主推 HTTP JSON Webhook（支持 Bearer / HMAC-SHA256），可选 SMTP 邮件兜底。"""

    def __init__(
        self,
        webhook_url: str = "",
        webhook_key: str = "",
        auth_header: AuthHeaderMode = "bearer",
        smtp_host: str = "",
        smtp_port: int = 587,
        smtp_user: str = "",
        smtp_password: str = "",
        smtp_to: str = "",
        http_client: httpx.Client | None = None,
        max_retries: int = 3,
    ) -> None:
        self.webhook_url = webhook_url.strip()
        self.webhook_key = webhook_key.strip()
        self.auth_header: AuthHeaderMode = auth_header
        self.smtp_host = smtp_host.strip()
        self.smtp_port = smtp_port
        self.smtp_user = smtp_user.strip()
        self.smtp_password = smtp_password
        self.smtp_to = smtp_to.strip()
        self._http_client = http_client
        self.max_retries = max(1, max_retries)

    @classmethod
    def from_env(cls, http_client: httpx.Client | None = None) -> "GrokBotNotifier":
        """从运行时环境变量读取 Webhook 与可选 SMTP 凭证（不将密钥写入代码）。"""
        raw_mode = os.environ.get("GROK_BOT_AUTH_HEADER", "bearer").strip().lower()
        auth_mode: AuthHeaderMode = "hmac" if raw_mode == "hmac" else "bearer"
        port_raw = os.environ.get("SMTP_PORT", "587").strip() or "587"
        return cls(
            webhook_url=os.environ.get("GROK_BOT_WEBHOOK_URL", ""),
            webhook_key=os.environ.get("GROK_BOT_WEBHOOK_KEY", ""),
            auth_header=auth_mode,
            smtp_host=os.environ.get("SMTP_HOST", ""),
            smtp_port=int(port_raw),
            smtp_user=os.environ.get("SMTP_USER", ""),
            smtp_password=os.environ.get("SMTP_PASSWORD", ""),
            smtp_to=os.environ.get("SMTP_TO", ""),
            http_client=http_client,
        )

    def _build_headers(self, body_bytes: bytes) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if not self.webhook_key:
            return headers
        if self.auth_header == "hmac":
            sig = hmac.new(self.webhook_key.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
            headers["X-Hub-Signature-256"] = f"sha256={sig}"
        else:
            headers["Authorization"] = f"Bearer {self.webhook_key}"
        return headers

    def _send_webhook(self, event: WebhookEvent) -> NotifyResult:
        body_bytes = json.dumps(event.to_dict(), ensure_ascii=False).encode("utf-8")
        headers = self._build_headers(body_bytes)
        own_client = self._http_client is None
        client = self._http_client or httpx.Client(timeout=15.0)
        last_err = ""
        last_status = 0

        try:
            for attempt in range(1, self.max_retries + 1):
                try:
                    resp = client.post(
                        self.webhook_url,
                        content=body_bytes,
                        headers=headers,
                        timeout=15.0,
                    )
                    last_status = resp.status_code
                    if 200 <= resp.status_code < 300:
                        return NotifyResult(
                            ok=True,
                            channel="webhook",
                            status_code=resp.status_code,
                            attempts=attempt,
                        )
                    last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    if resp.status_code < 500 and resp.status_code != 429:
                        break
                except httpx.HTTPError as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    time.sleep(0.5 * attempt)
        finally:
            if own_client:
                client.close()

        return NotifyResult(
            ok=False,
            channel="webhook",
            status_code=last_status,
            attempts=self.max_retries,
            error=last_err,
        )

    def _send_smtp_fallback(self, event: WebhookEvent) -> NotifyResult:
        msg = EmailMessage()
        msg["Subject"] = f"[FrontierBrief Pricing] {event.event_type} ({event.run_id})"
        msg["From"] = self.smtp_user or "noreply@frontierbrief.app"
        msg["To"] = self.smtp_to
        msg.set_content(json.dumps(event.to_dict(), ensure_ascii=False, indent=2))
        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=15) as server:
                server.starttls()
                if self.smtp_user and self.smtp_password:
                    server.login(self.smtp_user, self.smtp_password)
                server.send_message(msg)
            return NotifyResult(ok=True, channel="smtp", attempts=1)
        except Exception as exc:  # noqa: BLE001
            return NotifyResult(ok=False, channel="smtp", attempts=1, error=f"{type(exc).__name__}: {exc}")

    def notify(self, event: WebhookEvent) -> NotifyResult:
        """发送审核/告警事件：优先走 Grok Bot HTTP Webhook，失败或未配置时按需回退 SMTP。"""
        webhook_res: NotifyResult | None = None
        if self.webhook_url:
            webhook_res = self._send_webhook(event)
            if webhook_res.ok:
                return webhook_res

        if self.smtp_host and self.smtp_to:
            smtp_res = self._send_smtp_fallback(event)
            if webhook_res and not smtp_res.ok:
                smtp_res.error = f"webhook_err=({webhook_res.error}); smtp_err=({smtp_res.error})"
            return smtp_res

        if webhook_res is not None:
            return webhook_res
        return NotifyResult(
            ok=False,
            channel="none",
            error="Neither GROK_BOT_WEBHOOK_URL nor SMTP_HOST/SMTP_TO is configured.",
        )
