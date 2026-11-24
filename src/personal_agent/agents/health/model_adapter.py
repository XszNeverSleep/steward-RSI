import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml

from personal_agent.agents.health.context import HealthError
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelRequest, ModelResponse, completion_params


class TokenlinkHealthClient:
    def __init__(self, config_path: Path, *, transport=None, thinking_enabled: bool | None = None):
        config = yaml.safe_load(config_path.read_text())
        role = config["roles"]["sub_agent"]
        provider = config["providers"][role["provider"]]
        self.model = role["model"]
        self.base_url = provider["base_url"].rstrip("/")
        parsed = urlsplit(self.base_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "tokenlink.woa.com"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise HealthError("健康模型适配器只允许已确认的HTTPS tokenlink端点")
        if self.model != "hy4-flash":
            raise HealthError("健康主体必须复用当前hy4-flash配置")
        self.key_env = provider["api_key_env"]
        self.timeout_seconds = min(45, max(1, float(provider.get("timeout_s", 30))))
        self.transport = transport
        self.default_params = dict(role.get("params") or {})
        self.thinking_enabled = thinking_enabled

    def effective_params(self, params: dict) -> dict:
        return completion_params(
            self.model, self.default_params | params, thinking_enabled=self.thinking_enabled
        )

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.role != "sub_agent":
            raise HealthError("健康适配器只允许sub_agent角色")
        key = os.environ.get(self.key_env)
        if not key:
            raise HealthError(f"缺少环境变量 {self.key_env}，未调用模型")
        if any(not isinstance(message.content, str) for message in request.messages):
            raise HealthError("此适配器只处理文字，图片必须通过共享M0授权脱敏通道")
        body = {
            "model": self.model,
            "messages": [message.model_dump(exclude_none=True) for message in request.messages],
        }
        body.update(self.effective_params(request.params))
        if request.response_format:
            body["response_format"] = request.response_format
        if request.tools:
            body["tools"] = request.tools
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds, follow_redirects=False, trust_env=False, transport=self.transport
            ) as client:
                response = await client.post(
                    self.base_url + "/chat/completions",
                    json=body,
                    headers={"Authorization": f"Bearer {key}"},
                )
            if response.status_code != 200:
                raise HealthError(f"tokenlink返回HTTP {response.status_code}，响应正文未记录")
            payload = response.json()
            choice = payload["choices"][0]
            message = choice["message"]
            usage = payload.get("usage", {})
            return ModelResponse(
                content=message.get("content"),
                tool_calls=message.get("tool_calls") or [],
                finish_reason=choice.get("finish_reason"),
                model=payload.get("model", self.model),
                usage=Usage(
                    input_tokens=max(0, usage.get("prompt_tokens", 0)),
                    output_tokens=max(0, usage.get("completion_tokens", 0)),
                    model_calls=1,
                ),
            )
        except httpx.HTTPError as exc:
            raise HealthError("tokenlink网络请求失败，未记录请求体或敏感信息") from exc
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise HealthError("tokenlink返回协议不符，未记录敏感响应正文") from exc
