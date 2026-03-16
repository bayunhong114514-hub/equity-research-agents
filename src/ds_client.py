#!/usr/bin/env python3
"""ds_client —— DeepSeek API 统一客户端（token 记账 + 重试 + 失败安全）。

所有 LLM 调用走这里，保证：
- 每次调用的 usage（prompt/completion tokens）追加到 state/llm_cost.jsonl（成本可审计）
- 429/5xx 自动退避重试 ×2
- 任何失败抛 DsError，由上层决定跳过（绝不吞错静默返回空）

密钥来源：环境变量 DEEPSEEK_API_KEY。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
COST_LOG = STATE / "llm_cost.jsonl"
_COST_LOCK = threading.Lock()  # 并发辩论时串行化成本流水追加

DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_TIMEOUT = 60
RETRY_DELAYS = (3, 8)  # 秒，两次重试


class DsError(RuntimeError):
    """DeepSeek 调用最终失败。"""


def _key() -> str:
    k = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not k:
        raise DsError("环境变量 DEEPSEEK_API_KEY 缺失")
    return k


def _log_usage(purpose: str, model: str, usage: dict[str, Any]) -> None:
    """追加 token 用量流水（成本审计的原始凭证）。"""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "purpose": purpose,
            "model": model,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "prompt_cache_hit_tokens": usage.get("prompt_cache_hit_tokens"),
        }
        with _COST_LOCK, open(COST_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 记账失败不影响主流程


def chat(messages: list[dict[str, str]], *, purpose: str, model: str = "deepseek-chat",
         max_tokens: int = 1200, temperature: float = 1.0, base_url: str | None = None,
         timeout: int = DEFAULT_TIMEOUT) -> tuple[str, dict[str, Any]]:
    """调用 /chat/completions，返回 (回复文本, usage)。失败抛 DsError。"""
    base = (base_url or os.environ.get("DS_BASE_URL") or DEFAULT_BASE).rstrip("/")
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }).encode("utf-8")
    last_err: str = ""
    for attempt in range(len(RETRY_DELAYS) + 1):
        req = urllib.request.Request(
            f"{base}/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {_key()}"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
            usage = data.get("usage") or {}
            _log_usage(purpose, model, usage)
            return content, usage
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            last_err = f"HTTP {e.code}: {body}"
            if e.code not in (429, 500, 502, 503, 529):
                break  # 非瞬态错误不重试
        except Exception as e:  # noqa: BLE001 —— 网络/解析任何异常都进重试-最终失败链
            last_err = f"{type(e).__name__}: {e}"
        if attempt < len(RETRY_DELAYS):
            time.sleep(RETRY_DELAYS[attempt])
    raise DsError(f"DeepSeek 调用失败（{purpose}）: {last_err}")
