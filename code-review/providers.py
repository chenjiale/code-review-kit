#!/usr/bin/env python3
"""模型 provider 抽象 —— CM-47 契约里「provider 可自由替换」的部分。

默认实现：OpenAI 兼容的 POST {baseURL}/chat/completions（标准库 urllib，无第三方依赖）。

凭据解析顺序：
    1) 命令行 --base-url / --api-key
    2) 环境变量 CR_BASE_URL / CR_API_KEY
    3) ~/.config/opencode/opencode.json 里 provider.options 的 baseURL / apiKey

模型串：
    "coding-plan/qwen3-32b-20250429"  按 provider 段取 baseURL/apiKey，model 段取模型名
    "qwen3-32b-20250429"              在 provider 表里找含该模型名的 provider
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path


class ProviderError(RuntimeError):
    """模型调用失败：调用方应记为 child_failed / no_artifacts，不得降级为通过。"""


DEFAULT_CONFIGS = (
    Path(os.environ.get("CR_OPENCODE_CONFIG", "")) if os.environ.get("CR_OPENCODE_CONFIG") else None,
    Path.home() / ".config" / "opencode" / "opencode.json",
    Path.home() / ".config" / "opencode" / "opencode.jsonc",
)


def _load_config() -> dict:
    for path in DEFAULT_CONFIGS:
        if path is None or not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            stripped = "\n".join(line for line in text.splitlines() if not line.strip().startswith("//"))
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                continue
    return {}


def _resolve_explicit(model_part: str, provider_part: str, base_url: str | None, api_key: str | None):
    if base_url and api_key:
        return base_url, api_key, (model_part or ""), (provider_part or "explicit")
    return None


def _resolve_env(model_part: str, provider_part: str):
    base = os.environ.get("CR_BASE_URL")
    key = os.environ.get("CR_API_KEY")
    if base and key:
        return base, key, (model_part or ""), (provider_part or "env")
    return None


def _resolve_config(providers: dict, provider_part: str, model_part: str, original: str):
    candidates = [provider_part] if provider_part else list(providers.keys())
    for name in candidates:
        provider = providers.get(name) or {}
        options = provider.get("options") if isinstance(provider.get("options"), dict) else {}
        model_map = provider.get("models") if isinstance(provider.get("models"), dict) else {}
        resolved_model = model_part if provider_part else original
        if not provider_part and model_map and resolved_model not in model_map:
            continue
        base = options.get("baseURL")
        key = options.get("apiKey")
        if base and key:
            return base, key, resolved_model, name
    return None


def resolve(model: str, base_url: str | None = None, api_key: str | None = None) -> tuple[str, str, str, str]:
    """返回 (base_url, api_key, model_id, provider_name)。"""
    provider_part, sep, model_part = model.partition("/")
    if not sep:
        provider_part, model_part = "", model

    explicit = _resolve_explicit(model_part or model, provider_part, base_url, api_key)
    if explicit:
        return explicit
    env = _resolve_env(model_part or model, provider_part)
    if env:
        return env

    config = _load_config()
    providers = config.get("provider") if isinstance(config.get("provider"), dict) else {}
    found = _resolve_config(providers, provider_part, model_part, model)
    if found:
        return found
    raise ProviderError(
        f"cannot resolve provider for model {model!r}; pass --base-url/--api-key or set CR_BASE_URL/CR_API_KEY"
    )


def call_model(base_url: str, api_key: str, model_id: str, prompt: str, timeout: float = 120.0) -> str:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model_id,
        "messages": [
            {
                "role": "system",
                "content": "You are a read-only code reviewer. Reply with a single JSON object only.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "stream": False,
    }
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise ProviderError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        raise ProviderError(f"network error calling {url}: {type(exc).__name__}: {exc}") from exc

    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected response shape from {url}: {raw[:200]}") from exc
    if not isinstance(content, str):
        raise ProviderError(f"model returned non-string content from {url}")
    return content
