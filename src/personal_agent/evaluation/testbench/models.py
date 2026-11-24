"""Model plumbing for the testbench: config-bound role client + full-fidelity recording proxy."""

import ipaddress
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml

from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import (
    ModelClient,
    ModelRequest,
    ModelResponse,
    completion_params,
)

ENV_PREFIXES = ("TOKENLINK",)
IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
TRANSIENT = re.compile(r"HTTP (429|5\d\d)|网络请求失败|超时|Timeout")


class ModelUnavailable(RuntimeError):
    pass


def load_env_file(path: Path) -> list[str]:
    """Load only model API keys from a dotenv file without shell evaluation; never overrides."""
    loaded = []
    if not path.is_file():
        return loaded
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        if not key.startswith(ENV_PREFIXES) or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def _validate_base_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ModelUnavailable("模型端点必须是 HTTPS")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ModelUnavailable("模型端点不能包含凭据、查询或片段")
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return url.rstrip("/")
    raise ModelUnavailable("模型端点不允许使用 IP 字面量")


class RoleModelClient:
    """OpenAI-compatible client bound to a role in configs/models.yaml (protected config)."""

    def __init__(
        self, config_path: Path, role: str, *, transport=None, thinking_enabled: bool | None = None
    ):
        config = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
        spec = config["roles"][role]
        provider = config["providers"][spec["provider"]]
        self.role = role
        self.model = spec["model"]
        self.base_url = _validate_base_url(provider["base_url"])
        self.key_env = provider["api_key_env"]
        self.timeout = float(provider.get("timeout_s", 120))
        self.default_params = dict(spec.get("params") or {})
        self.transport = transport
        self.thinking_enabled = thinking_enabled

    def effective_params(self, params: dict) -> dict:
        return completion_params(
            self.model, self.default_params | params, thinking_enabled=self.thinking_enabled
        )

    @property
    def available(self) -> bool:
        return bool(os.environ.get(self.key_env))

    async def complete(self, request: ModelRequest) -> ModelResponse:
        key = os.environ.get(self.key_env)
        if not key:
            raise ModelUnavailable(f"缺少环境变量 {self.key_env}")
        body = {
            "model": self.model,
            "messages": [m.model_dump(exclude_none=True) for m in request.messages],
        }
        body.update(self.effective_params(request.params))
        if request.response_format:
            body["response_format"] = request.response_format
        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=False, trust_env=False, transport=self.transport
        ) as client:
            response = await client.post(
                self.base_url + "/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
            )
        if response.status_code != 200:
            raise ModelUnavailable(f"模型端点返回 HTTP {response.status_code}")
        payload = response.json()
        message = payload["choices"][0]["message"]
        usage = payload.get("usage") or {}
        return ModelResponse(
            content=message.get("content"),
            tool_calls=message.get("tool_calls") or [],
            finish_reason=payload["choices"][0].get("finish_reason"),
            model=payload.get("model", self.model),
            usage=Usage(
                input_tokens=max(0, int(usage.get("prompt_tokens", 0))),
                output_tokens=max(0, int(usage.get("completion_tokens", 0))),
                model_calls=1,
            ),
        )


async def vision_complete(
    client: "RoleModelClient",
    system: str,
    text: str,
    images: list[Path],
    sink: Callable[[dict], None],
    *,
    purpose: str = "m0_vision",
    max_tokens: int = 16000,
) -> str:
    """Send local benchmark images (never remote URLs) to the role's model as data URLs.

    The recorded event keeps only sha256 + size of each image, never the bytes."""
    import base64
    import hashlib

    parts: list[dict] = [{"type": "text", "text": text}]
    shown: list[dict] = []
    for path in images:
        mime = IMAGE_MIME.get(path.suffix.lower())
        data = path.read_bytes()
        if mime is None or len(data) > MAX_IMAGE_BYTES:
            raise ModelUnavailable("图片类型或大小不支持")
        encoded = base64.b64encode(data).decode()
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
        shown.append(
            {"file": path.name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        )
    key = os.environ.get(client.key_env)
    params = client.effective_params({"temperature": 0, "max_tokens": max_tokens})
    record = {
        "type": "model_call",
        "purpose": purpose,
        "role": client.role,
        "request": {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": text, "images": shown},
            ],
            "params": params,
        },
    }
    started = time.perf_counter()
    try:
        if not key:
            raise ModelUnavailable(f"缺少环境变量 {client.key_env}")
        async with httpx.AsyncClient(
            timeout=client.timeout,
            follow_redirects=False,
            trust_env=False,
            transport=client.transport,
        ) as http:
            response = await http.post(
                client.base_url + "/chat/completions",
                json={
                    "model": client.model,
                    **params,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": parts},
                    ],
                },
                headers={"Authorization": f"Bearer {key}"},
            )
        if response.status_code != 200:
            raise ModelUnavailable(f"模型端点返回 HTTP {response.status_code}")
        payload = response.json()
        content = payload["choices"][0]["message"].get("content") or ""
        usage = payload.get("usage") or {}
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        sink(record)
        raise
    record["response"] = {"content": content, "model": payload.get("model", client.model)}
    record["usage"] = {
        "input_tokens": int(usage.get("prompt_tokens", 0)),
        "output_tokens": int(usage.get("completion_tokens", 0)),
        "model_calls": 1,
    }
    record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    sink(record)
    return content


def _message_dump(message) -> dict:
    content = message.content
    if not isinstance(content, str):
        content = [part.model_dump() for part in content]
    out = {"role": message.role, "content": content}
    if message.tool_calls:
        out["tool_calls"] = message.tool_calls
    return out


class RecordingModelClient:
    """Wraps any ModelClient and records the full request/response for each call."""

    def __init__(self, inner: ModelClient, sink: Callable[[dict], None], *, purpose: str):
        self.inner = inner
        self.sink = sink
        self.purpose = purpose

    async def complete(self, request: ModelRequest) -> ModelResponse:
        started = time.perf_counter()
        record = {
            "type": "model_call",
            "purpose": self.purpose,
            "role": request.role,
            "request": {
                "messages": [_message_dump(m) for m in request.messages],
                "tools": request.tools,
                "response_format": request.response_format,
                "params": request.params,
            },
        }
        try:
            effective = getattr(self.inner, "effective_params", None)
            if effective is not None:
                record["request"]["params"] = effective(request.params)
            response = await self.inner.complete(request)
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
            self.sink(record)
            raise
        record["response"] = {
            "content": response.content,
            "tool_calls": response.tool_calls,
            "finish_reason": response.finish_reason,
            "model": response.model,
        }
        record["usage"] = response.usage.model_dump()
        record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        self.sink(record)
        return response
