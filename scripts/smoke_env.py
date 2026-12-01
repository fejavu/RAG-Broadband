"""冒烟测试：验证 .env 中的 DeepSeek 与 SiliconFlow key 可用，并记录一次调用成本。

用法（项目根目录）：
    .venv\\Scripts\\python.exe scripts\\smoke_env.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
try:
    import sys as _sys

    _sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".pylibs"))
except Exception:
    pass

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from ragbot.config import get_settings  # noqa: E402


def fmt_latency(start: float) -> str:
    return f"{(time.perf_counter() - start) * 1000:.0f} ms"


def check_embedding(settings) -> bool:  # type: ignore[no-untyped-def]
    url = settings.siliconflow_base_url.rstrip("/") + "/embeddings"
    payload = {"model": settings.embed_model, "input": ["联通智家 5G 全家福套餐有哪些？"]}
    headers = {"Authorization": f"Bearer {settings.siliconflow_api_key}"}
    start = time.perf_counter()
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=60)
    except Exception as exc:  # network error
        print(f"[embed] FAILED to reach {url}: {exc}")
        return False
    latency = fmt_latency(start)
    if resp.status_code != 200:
        print(f"[embed] HTTP {resp.status_code}: {resp.text[:300]}")
        return False
    body = resp.json()
    vectors = body.get("data") or []
    dim = len(vectors[0]["embedding"]) if vectors else 0
    usage = body.get("usage") or {}
    print(f"[embed] OK  model={settings.embed_model} dim={dim} latency={latency} usage={usage}")
    return dim > 0


def check_chat(settings) -> bool:
    url = settings.deepseek_base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {settings.deepseek_api_key}"}
    payload = {
        "model": settings.deepseek_model,
        "messages": [{"role": "user", "content": "用一句话说明 BM25 是什么。"}],
        "max_tokens": 40,
        "temperature": 0,
    }
    start = time.perf_counter()
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=60)
    except Exception as exc:
        print(f"[chat] FAILED to reach {url}: {exc}")
        return False
    latency = fmt_latency(start)
    if resp.status_code != 200:
        print(f"[chat] HTTP {resp.status_code}: {resp.text[:300]}")
        return False
    body = resp.json()
    text = (body["choices"][0]["message"].get("content") or "").strip()
    usage = body.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    cost = (
        prompt_tokens / 1_000_000 * settings.price_input_per_m
        + completion_tokens / 1_000_000 * settings.price_output_per_m
    )
    print(
        f"[chat] OK  model={settings.deepseek_model} latency={latency} "
        f"tokens={prompt_tokens}+{completion_tokens} cost≈¥{cost:.6f}"
    )
    print(f"[chat] sample: {text[:120]}")
    return bool(text)


def main() -> int:
    settings = get_settings()
    problems = []
    if not settings.siliconflow_api_key:
        problems.append("SILICONFLOW_API_KEY 缺失")
    if not settings.deepseek_api_key:
        problems.append("DEEPSEEK_API_KEY 缺失")
    if problems:
        print("[缺失] .env 未就绪：" + "；".join(problems))
        print("   把 .env 放在项目根目录（模板见 docs/learn/s1.md 第 0 节），再重新运行本脚本。")
        return 1

    print("== 1/2 SiliconFlow embedding (bge-m3) ==")
    emb_ok = check_embedding(settings)
    print("== 2/2 DeepSeek chat ==")
    chat_ok = check_chat(settings)
    print(f"result: embedding={'OK' if emb_ok else 'FAIL'} chat={'OK' if chat_ok else 'FAIL'}")
    return 0 if (emb_ok and chat_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
