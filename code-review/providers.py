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


MAX_RESPONSE_BYTES = 5_000_000


def _strip_jsonc_comments(text: str) -> str:
    """去掉 JSONC 的 // 与 /* */ 注释，保留字符串里的内容。"""
    out: list[str] = []
    index = 0
    length = len(text)
    in_string = False
    escaped = False
    while index < length:
        char = text[index]
        nxt = text[index + 1] if index + 1 < length else ""
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == "/" and nxt == "/":
            index += 2
            while index < length and text[index] not in "\r\n":
                index += 1
            continue
        if char == "/" and nxt == "*":
            index += 2
            while index + 1 < length and not (text[index] == "*" and text[index + 1] == "/"):
                index += 1
            index = index + 2 if index + 1 < length else length
            continue
        out.append(char)
        index += 1
    return "".join(out)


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
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        try:
            data = json.loads(_strip_jsonc_comments(text))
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
    if base_url and api_key and base_url.strip() and api_key.strip():
        return base_url.strip(), api_key.strip(), model_part, (provider_part or "explicit")
    return None


def _resolve_env(model_part: str, provider_part: str):
    base = os.environ.get("CR_BASE_URL")
    key = os.environ.get("CR_API_KEY")
    if base and key and base.strip() and key.strip():
        return base.strip(), key.strip(), model_part, (provider_part or "env")
    return None


def _resolve_config(providers: dict, provider_part: str, model_part: str, original: str):
    candidates = [provider_part] if provider_part else list(providers.keys())
    for name in candidates:
        provider = providers.get(name)
        if not isinstance(provider, dict):
            continue
        options = provider.get("options") if isinstance(provider.get("options"), dict) else {}
        model_map = provider.get("models") if isinstance(provider.get("models"), dict) else {}
        resolved_model = model_part if provider_part else original
        if not provider_part and (not model_map or resolved_model not in model_map):
            continue
        base = options.get("baseURL")
        key = options.get("apiKey")
        if isinstance(base, str) and base.strip() and isinstance(key, str) and key.strip():
            return base.strip(), key.strip(), resolved_model, name
    return None


def resolve(model: str, base_url: str | None = None, api_key: str | None = None) -> tuple[str, str, str, str]:
    """返回 (base_url, api_key, model_id, provider_name)。"""
    if not isinstance(model, str):
        raise ProviderError("model must be a string")
    model = model.strip()
    if not model:
        raise ProviderError("empty model id")
    provider_part, sep, model_part = model.partition("/")
    if sep:
        if not provider_part or not model_part:
            raise ProviderError(f"invalid model reference {model!r}; expected provider/model")
    else:
        provider_part, model_part = "", model

    if base_url is not None or api_key is not None:
        if (not isinstance(base_url, str) or not isinstance(api_key, str)
                or not base_url.strip() or not api_key.strip()):
            raise ProviderError("--base-url and --api-key must be provided together and non-empty")
    explicit = _resolve_explicit(model_part, provider_part, base_url, api_key)
    if explicit:
        return explicit
    env = _resolve_env(model_part, provider_part)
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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """POST 审查请求不跟随重定向，避免凭据/请求体被转发或降级。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def call_model(base_url: str, api_key: str, model_id: str, prompt: str, timeout: float = 120.0) -> str:
    if not isinstance(base_url, str) or not isinstance(api_key, str) or not isinstance(model_id, str):
        raise ProviderError("base_url, api_key and model_id must be strings")
    base_url, api_key, model_id = base_url.strip(), api_key.strip(), model_id.strip()
    if not api_key:
        raise ProviderError("empty api key")
    if not model_id:
        raise ProviderError("empty model id")
    try:
        parsed_base = urllib.parse.urlsplit(base_url)
    except ValueError as exc:
        raise ProviderError(f"invalid base URL: {base_url!r}") from exc
    if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
        raise ProviderError(f"unsupported base URL: {base_url!r}")
    if (parsed_base.scheme == "http"
            and parsed_base.hostname not in ("localhost", "127.0.0.1", "::1")):
        raise ProviderError(f"insecure base URL (use https): {base_url!r}")
    if parsed_base.query or parsed_base.fragment:
        raise ProviderError(f"base URL must not contain query or fragment: {base_url!r}")
    trimmed = base_url.rstrip("/")
    url = trimmed if trimmed.endswith("/chat/completions") else trimmed + "/chat/completions"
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
    if not isinstance(prompt, str):
        raise ProviderError("prompt must be a string")
    try:
        body = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"cannot serialize request payload: {exc}") from exc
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
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise ProviderError(f"response too large from {url}")
        raw = raw_bytes.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read(200).decode("utf-8", "replace")
        except (OSError, http.client.HTTPException):
            detail = ""
        finally:
            exc.close()
        raise ProviderError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise ProviderError(f"network error calling {url}: {type(exc).__name__}: {exc}") from exc

    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"unexpected response shape from {url}: {raw[:200]}") from exc
    if not isinstance(content, str):
        raise ProviderError(f"model returned non-string content from {url}")
    return content
