"""OpenAI-compatible chat completions adapter (tokenlink / hy4 / hy4-flash)."""

import asyncio
import json
import os
import time

import httpx

from personal_agent.contracts.agent import Usage
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.runtime.config import Settings
from personal_agent.runtime.media.errors import ModalityUnsupportedError
from personal_agent.runtime.media.store import MediaStore
from personal_agent.runtime.models.client import Message, ModelClient, ModelRequest, ModelResponse
from personal_agent.runtime.models.roles import ModelRoleConfig, ProviderConfig


class ModelAPIError(Exception):
    """Non-retryable or retries-exhausted API failure. Maps to ErrorCode.MODEL_API_ERROR."""


class OpenAICompatClient(ModelClient):
    def __init__(
        self,
        provider: ProviderConfig,
        roles: dict[str, ModelRoleConfig],
        media: MediaStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.provider = provider
        self.roles = roles
        self.media = media
        self._transport = transport

    def with_media(self, media: MediaStore) -> "OpenAICompatClient":
        return OpenAICompatClient(self.provider, self.roles, media=media, transport=self._transport)

    def _api_key(self) -> str:
        key = os.getenv(self.provider.api_key_env)
        if not key:
            secret = getattr(Settings(), self.provider.api_key_env.lower(), None)
            key = secret.get_secret_value() if secret is not None else None
        if not key:
            raise ModelAPIError(f"missing API key env {self.provider.api_key_env}")
        return key

    def _content(self, message: Message, role: ModelRoleConfig) -> str | list[dict]:
        if isinstance(message.content, str):
            return message.content
        parts: list[dict] = []
        for part in message.content:
            if isinstance(part, TextPart):
                parts.append({"type": "text", "text": part.text})
            elif isinstance(part, MediaPart):
                if "image" not in role.modalities:
                    raise ModalityUnsupportedError(f"role {role.role} does not accept images")
                if self.media is None:
                    raise ModalityUnsupportedError("no media store configured for image input")
                parts.append(self.media.to_model_part(part.media))
        return parts

    async def complete(self, request: ModelRequest) -> ModelResponse:
        role = self.roles[request.role]
        streaming = request.on_delta is not None and not request.tools
        payload: dict = {
            "model": role.model,
            "messages": [
                {"role": m.role, "content": self._content(m, role)}
                | ({"tool_call_id": m.tool_call_id} if m.tool_call_id else {})
                | ({"tool_calls": m.tool_calls} if m.tool_calls else {})
                for m in request.messages
            ],
            **role.params,
            **request.params,
        }
        if request.tools:
            payload["tools"] = request.tools
        if request.response_format is not None:
            payload["response_format"] = request.response_format
        if streaming:
            payload["stream"] = True
            payload.pop("response_format", None)  # a streamed answer is plain text, not JSON
            payload["stream_options"] = {"include_usage": True}
        headers = {"Authorization": f"Bearer {self._api_key()}"}

        started = time.monotonic()
        last_error = ""
        async with httpx.AsyncClient(timeout=self.provider.timeout_s, transport=self._transport) as client:
            for attempt in range(self.provider.max_retries + 1):
                try:
                    if streaming:
                        response = await self._stream(
                            client, f"{self.provider.base_url.rstrip('/')}/chat/completions",
                            headers, payload, request.on_delta,
                        )
                        break
                    response = await client.post(
                        f"{self.provider.base_url.rstrip('/')}/chat/completions",
                        headers=headers,
                        json=payload,
                    )
                except httpx.TransportError as exc:
                    last_error = type(exc).__name__
                else:
                    if response.status_code < 400:
                        break
                    last_error = f"HTTP {response.status_code}"
                    if response.status_code < 500 and response.status_code != 429:
                        raise ModelAPIError(f"model API error {last_error}: {response.text[:300]}")
                if attempt < self.provider.max_retries:
                    await asyncio.sleep(min(2**attempt, 8))
            else:
                raise ModelAPIError(f"model API failed after retries: {last_error}")

        data = response.json()
        choice = data["choices"][0]
        message = choice.get("message", {})
        usage = data.get("usage") or {}
        return ModelResponse(
            content=message.get("content"),
            tool_calls=message.get("tool_calls") or [],
            finish_reason=choice.get("finish_reason"),
            usage=Usage(
                input_tokens=usage.get("prompt_tokens", 0),
                output_tokens=usage.get("completion_tokens", 0),
                model_calls=1,
                latency_s=time.monotonic() - started,
            ),
            model=data.get("model", role.model),
        )

    async def _stream(
        self, client: httpx.AsyncClient, url: str, headers: dict, payload: dict, on_delta,
    ) -> httpx.Response:
        """Consume an SSE chat stream, handing text deltas to `on_delta`, and rebuild the response.

        The caller keeps one code path afterwards: what is returned behaves like the non-streamed
        HTTP response (status, json() with assembled content and usage).
        """
        text: list[str] = []
        usage: dict = {}
        finish: str | None = None
        model = payload.get("model", "")
        async with client.stream("POST", url, headers=headers, json=payload) as response:
            if response.status_code >= 400:
                await response.aread()
                return response
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if not chunk or chunk == "[DONE]":
                    continue
                try:
                    event = json.loads(chunk)
                except ValueError:
                    continue
                usage = event.get("usage") or usage
                for choice in event.get("choices") or []:
                    finish = choice.get("finish_reason") or finish
                    delta = (choice.get("delta") or {}).get("content")
                    if delta:
                        text.append(delta)
                        on_delta(delta)
        body = {
            "choices": [{"message": {"content": "".join(text)}, "finish_reason": finish or "stop"}],
            "usage": usage,
            "model": model,
        }
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))
