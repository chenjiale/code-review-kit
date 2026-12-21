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

import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class ProviderError(RuntimeError):
    """模型调用失败：调用方应记为 child_failed / no_artifacts，不得降级为通过。"""


def _default_configs() -> tuple[Path, ...]:
    env = os.environ.get("CR_OPENCODE_CONFIG")
    paths = [
        Path(env) if env else None,
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "opencode.jsonc",
    ]
    return tuple(path for path in paths if path is not None)


def _read_json_config(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        stripped = "\n".join(line for line in text.splitlines() if not line.strip().startswith("//"))
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def _load_config() -> dict:
    for path in _default_configs():
        if not path.exists():
            continue
        data = _read_json_config(path)
        if data is not None:
            return data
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
        if not provider_part and (not model_map or resolved_model not in model_map):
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

    if bool(base_url) != bool(api_key):
        raise ProviderError("--base-url and --api-key must be provided together")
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


def _strip_authorization(request: urllib.request.Request) -> None:
    for mapping in (request.headers, request.unredirected_hdrs):
        for key in [name for name in mapping if name.lower() == "authorization"]:
            mapping.pop(key, None)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(new.full_url)
        if (old.scheme, old.netloc) != (target.scheme, target.netloc):
            _strip_authorization(new)
        return new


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
        opener = urllib.request.build_opener(_SafeRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise ProviderError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError, OSError, http.client.HTTPException) as exc:
        raise ProviderError(f"network error calling {url}: {type(exc).__name__}: {exc}") from exc

    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected response shape from {url}: {raw[:200]}") from exc
    if not isinstance(content, str):
        raise ProviderError(f"model returned non-string content from {url}")
    return content
