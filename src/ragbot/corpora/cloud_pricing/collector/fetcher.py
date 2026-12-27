"""轻量官网定价页快照抓取与规范化模块（无无头浏览器重依赖，适配 2GB GCP VM）。"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import httpx

from ragbot.core.config import REPO_ROOT
from ragbot.corpora.cloud_pricing.collector.sources import PricingSource

DEFAULT_SNAPSHOT_DIR = REPO_ROOT / "data" / "public" / "cloud_pricing" / "collector_snapshots"
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n[\s\S]*?\r?\n---\s*(?:\r?\n|$)")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_SKIP_TAGS = {"script", "style", "noscript", "svg", "head"}
_BLOCK_TAGS = {"p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article"}
_WS_RE = re.compile(r"[ \t\r\f\v]+")


class _HTMLTextExtractor(HTMLParser):
    """基于标准库 HTMLParser 的去噪文本提取器（自动剔除 script/style/svg 等噪音标签）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        cleaned_lines: list[str] = []
        for line in raw.splitlines():
            compact = _WS_RE.sub(" ", line).strip()
            if compact:
                cleaned_lines.append(compact)
        return "\n".join(cleaned_lines)


def normalize_html_to_text(raw_html: str) -> str:
    """将 HTML 页面规范化为稳定的逐行纯文本，用于消除无关样式/脚本变更造成的伪 Diff。"""
    extractor = _HTMLTextExtractor()
    extractor.feed(raw_html)
    extractor.close()
    return extractor.get_text()


def normalize_markdown_to_text(raw_md: str) -> str:
    """规范化官方 Markdown 定价文档：剥离 YAML frontmatter，压缩多余空行，完整保留表格。"""
    text = _FRONTMATTER_RE.sub("", raw_md.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [_WS_RE.sub(" ", ln).rstrip() for ln in text.splitlines()]
    compact = "\n".join(lines)
    return _MULTI_BLANK_RE.sub("\n\n", compact).strip()


def normalize_openrouter_json(raw_json: str) -> str:
    """提取 OpenRouter /api/v1/models 中定价核心字段并按 model id 排序，消除无关元数据噪音。"""
    payload = json.loads(raw_json)
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    rows: list[str] = []
    for m in items:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        ctx = m.get("context_length")
        pricing = m.get("pricing") or {}
        prompt = pricing.get("prompt")
        completion = pricing.get("completion")
        cache_read = pricing.get("input_cache_read")
        cache_write = pricing.get("input_cache_write")
        rows.append(
            json.dumps(
                {
                    "id": mid,
                    "context_length": ctx,
                    "prompt": prompt,
                    "completion": completion,
                    "input_cache_read": cache_read,
                    "input_cache_write": cache_write,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    rows.sort()
    return "\n".join(rows)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class FetchSnapshot:
    """单次源站抓取后的规范化快照记录。"""

    source_id: str
    provider: str
    url: str
    fetched_at: str
    status_code: int
    ok: bool
    content_sha256: str
    normalized_text: str
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "FetchSnapshot":
        return cls(
            source_id=str(data["source_id"]),
            provider=str(data["provider"]),
            url=str(data["url"]),
            fetched_at=str(data["fetched_at"]),
            status_code=int(data.get("status_code") or 0),
            ok=bool(data.get("ok")),
            content_sha256=str(data.get("content_sha256") or ""),
            normalized_text=str(data.get("normalized_text") or ""),
            error=str(data.get("error") or ""),
        )


def fetch_source(
    source: PricingSource,
    client: httpx.Client | None = None,
    timeout: float = 25.0,
    max_retries: int = 2,
) -> FetchSnapshot:
    """抓取单个官方定价源并规范化内容（失败返回 ok=False，不抛出未捕获异常阻断全量采集）。"""
    own_client = client is None
    http = client or httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT},
    )
    fetched_at = datetime.now(timezone.utc).isoformat()
    last_error = ""
    last_status = 0

    try:
        attempts = max(1, max_retries + 1)
        for attempt in range(1, attempts + 1):
            try:
                resp = http.get(source.url, timeout=timeout)
                last_status = resp.status_code
                if resp.status_code in {429, 500, 502, 503, 504} and attempt < attempts:
                    time.sleep(0.5 * attempt)
                    continue
                if resp.status_code != 200:
                    last_error = f"HTTP {resp.status_code}"
                    break
                if source.fetch_mode == "json_api":
                    normalized = normalize_openrouter_json(resp.text)
                elif source.fetch_mode == "markdown":
                    normalized = normalize_markdown_to_text(resp.text)
                else:
                    normalized = normalize_html_to_text(resp.text)
                return FetchSnapshot(
                    source_id=source.source_id,
                    provider=source.provider,
                    url=source.url,
                    fetched_at=fetched_at,
                    status_code=resp.status_code,
                    ok=True,
                    content_sha256=_sha256_text(normalized),
                    normalized_text=normalized,
                )
            except (httpx.HTTPError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < attempts:
                    time.sleep(0.5 * attempt)
                    continue
                break
    finally:
        if own_client:
            http.close()

    return FetchSnapshot(
        source_id=source.source_id,
        provider=source.provider,
        url=source.url,
        fetched_at=fetched_at,
        status_code=last_status,
        ok=False,
        content_sha256="",
        normalized_text="",
        error=last_error,
    )


def snapshot_path_for(source_id: str, snapshot_dir: Path | None = None) -> Path:
    base = Path(snapshot_dir) if snapshot_dir else DEFAULT_SNAPSHOT_DIR
    return base / f"{source_id}.json"


def load_snapshot(source_id: str, snapshot_dir: Path | None = None) -> FetchSnapshot | None:
    path = snapshot_path_for(source_id, snapshot_dir)
    if not path.exists():
        return None
    return FetchSnapshot.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_snapshot(snapshot: FetchSnapshot, snapshot_dir: Path | None = None) -> Path:
    path = snapshot_path_for(snapshot.source_id, snapshot_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path
