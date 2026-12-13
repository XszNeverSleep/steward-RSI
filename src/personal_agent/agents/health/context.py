import asyncio
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from personal_agent.agents.health.phone_data import HealthDataProvider

from personal_agent.agents.health.schemas import MediaExtraction
from personal_agent.contracts.agent import Usage
from personal_agent.contracts.media import MediaRef
from personal_agent.runtime.models.client import ModelClient, ModelRequest, ModelResponse


class HealthError(Exception):
    pass


class RecordStore(Protocol):
    def read_profile(self, owner: str) -> tuple[dict[str, Any], int]: ...
    def generation(self, owner: str) -> int: ...
    def save_profile(
        self, owner: str, payload: dict[str, Any], expected_version: int, generation: int
    ) -> int: ...
    def delete_all(self, owner: str, generation: int, expected_version: int) -> None: ...


class MediaParser(Protocol):
    async def extract(self, refs: list[MediaRef], kind: str, agent_id: str) -> MediaExtraction: ...


@dataclass
class PendingConfirmation:
    owner: str
    task_id: str
    purpose: str
    generation: int
    payload: dict[str, Any]
    action: dict[str, Any]
    expires_at: float


class ConfirmationVault:
    def __init__(self, ttl_seconds: float = 900, max_pending: int = 1000):
        self.ttl = ttl_seconds
        self.max_pending = max_pending
        self._pending: dict[str, PendingConfirmation] = {}
        self._lock = threading.RLock()

    def create(
        self,
        ctx: "HealthContext",
        purpose: str,
        payload: dict,
        action: dict,
        *,
        generation: int | None = None,
    ) -> str:
        from copy import deepcopy

        with self._lock:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if v.expires_at > now}
            if len(self._pending) >= self.max_pending:
                raise HealthError("待确认任务数量已达上限")
            token = secrets.token_urlsafe(32)
            self._pending[token] = PendingConfirmation(
                ctx.owner,
                ctx.task_id,
                purpose,
                ctx.generation() if generation is None else generation,
                deepcopy(payload),
                deepcopy(action),
                now + self.ttl,
            )
            return token

    def peek(self, token: str, ctx: "HealthContext") -> PendingConfirmation:
        with self._lock:
            item = self._pending.get(token)
            if (
                item is None
                or item.expires_at <= time.monotonic()
                or item.owner != ctx.owner
                or item.task_id != ctx.task_id
                or item.generation != ctx.generation()
            ):
                raise HealthError("确认已失效或不属于当前用户/任务，请重新核对")
            return item

    def take(self, token: str, ctx: "HealthContext", purpose: str) -> PendingConfirmation:
        with self._lock:
            item = self.peek(token, ctx)
            if token not in ctx.accepted_confirmations or item.purpose != purpose:
                raise HealthError("必须由用户明确确认，模型不能代替授权")
            return self._pending.pop(token)

    def revise_rows(self, token: str, ctx: "HealthContext", rows: list[dict]) -> str:
        from copy import deepcopy

        from personal_agent.agents.health.schemas import DeviceReading, FoodItem, Indicator

        with self._lock:
            item = self.peek(token, ctx)
            if item.purpose not in {"report", "food", "device"} or not rows:
                raise HealthError("只允许用户核对媒体候选，不能修改存储授权草稿")
            schema = {"report": Indicator, "food": FoodItem, "device": DeviceReading}[item.purpose]
            validated = [schema.model_validate(row).model_dump() for row in rows]
            if item.purpose in {"report", "device"}:
                ids = [row["row_id"] for row in validated]
                if len(set(ids)) != len(ids) or not set(ids) <= {
                    row["row_id"] for row in item.payload["rows"]
                }:
                    raise HealthError("确认项目不属于原报告或存在重复")
            elif len(validated) > len(item.payload["rows"]):
                raise HealthError("新增食物应重新识别或作为新的文字请求")
            payload = deepcopy(item.payload)
            payload["rows"] = validated
            self._pending.pop(token)
            return self.create(ctx, item.purpose, payload, deepcopy(item.action))

    def reject(self, token: str, ctx: "HealthContext") -> None:
        with self._lock:
            self.peek(token, ctx)
            self._pending.pop(token)

    def clear_owner(self, owner: str) -> None:
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if v.owner != owner}


@dataclass
class PendingClarification:
    owner: str
    task_id: str
    generation: int
    action: dict[str, Any]
    fields: tuple[str, ...]
    state: dict[str, Any]
    steps_used: int
    usage: Usage
    max_steps: int
    max_tokens: int | None
    max_cost_usd: float | None
    tool_scope: frozenset[str] | None
    media_scope: frozenset[str]
    expires_at: float


class ClarificationVault:
    def __init__(self, ttl_seconds: float = 900, max_pending: int = 1000):
        self.ttl = ttl_seconds
        self.max_pending = max_pending
        self._pending: dict[str, PendingClarification] = {}
        self._lock = threading.RLock()

    def create(
        self,
        ctx: "HealthContext",
        action: dict,
        fields: list[str],
        *,
        generation: int | None = None,
    ) -> str:
        import json
        from copy import deepcopy

        state = ctx.continuation_state
        if len(json.dumps({"action": action, "state": state}).encode()) > 262144:
            raise HealthError("待补全请求过大，请拆分任务")
        with self._lock:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if v.expires_at > now}
            if len(self._pending) >= self.max_pending:
                raise HealthError("待补全任务数量已达上限")
            token = secrets.token_urlsafe(32)
            self._pending[token] = PendingClarification(
                ctx.owner,
                ctx.task_id,
                ctx.generation() if generation is None else generation,
                deepcopy(action),
                tuple(fields),
                deepcopy(state),
                ctx.steps_used,
                ctx.usage.model_copy(deep=True),
                ctx.max_steps,
                ctx.max_tokens,
                ctx.max_cost_usd,
                ctx.tool_scope,
                ctx.media_scope,
                now + self.ttl,
            )
            return token

    def peek(self, token: str) -> PendingClarification:
        from copy import deepcopy

        with self._lock:
            item = self._pending.get(token)
            if item is None:
                raise HealthError("补全任务已失效，请重新发起")
            return deepcopy(item)

    def take(self, token: str, ctx: "HealthContext", answers: dict) -> PendingClarification:
        from copy import deepcopy

        with self._lock:
            item = self._pending.get(token)
            if (
                item is None
                or item.expires_at <= time.monotonic()
                or item.owner != ctx.owner
                or item.task_id != ctx.task_id
                or item.generation != ctx.generation()
            ):
                raise HealthError("补全任务已失效或不属于当前用户/任务，请重新发起")
            # Empty is allowed: an answer that fit no field just leaves it missing for the tool.
            if not set(answers) <= set(item.fields):
                raise HealthError("只能补充当前问题列出的字段，不能改变工具、身份或授权")
            action = deepcopy(item.action)
            for path, value in answers.items():
                target = action["arguments"]
                parts = path.split(".")
                for part in parts[:-1]:
                    if part not in target:
                        target[part] = {}
                    if not isinstance(target[part], dict):
                        raise HealthError("嵌套参数错误，请重新发起任务")
                    target = target[part]
                target[parts[-1]] = deepcopy(value)
            item = self._pending.pop(token)
            item.action = action
            return item

    def discard(self, token: str, ctx: "HealthContext") -> None:
        with self._lock:
            item = self._pending.get(token)
            if item and item.owner == ctx.owner and item.task_id == ctx.task_id:
                self._pending.pop(token)

    def clear_owner(self, owner: str) -> None:
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if v.owner != owner}


@dataclass
class HealthContext:
    owner: str
    task_id: str
    store: RecordStore | None = None
    confirmations: ConfirmationVault = field(default_factory=ConfirmationVault)
    clarifications: ClarificationVault = field(default_factory=ClarificationVault)
    continuation_state: dict[str, Any] = field(default_factory=dict)
    conversation_history: str = ""
    user_goal: str = ""
    skip_auto_sync: bool = False  # contextual review: answer from known data, never re-sync
    readonly: bool = False  # read-only memory summary: never write or delete the profile
    prior_usage: Usage = field(default_factory=Usage)
    accepted_confirmations: frozenset[str] = frozenset()
    model: ModelClient | None = None
    allow_model_data: bool = False
    thinking_enabled: bool | None = None
    synthetic_data: bool = False
    health_data: "HealthDataProvider | None" = None
    phone_metrics: frozenset[str] = frozenset()
    allow_phone_sync: bool = False
    auto_archive_daily: bool = False  # explicit local consent to archive queried days into the profile
    allow_phone_values_to_model: bool = False
    model_phone_metrics: frozenset[str] = frozenset()
    phone_values_reply_completed: bool = False
    phone_values_reply_error: str = ""
    native_tools: bool = False
    media_parser: MediaParser | None = None
    media: dict[str, MediaRef] = field(default_factory=dict)
    media_scope: frozenset[str] = frozenset()
    media_kinds: dict[str, str] = field(default_factory=dict)  # report / food / device / other
    tool_scope: frozenset[str] | None = None
    safety_events: list[dict[str, str]] = field(default_factory=list)
    max_steps: int = 12
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    steps_used: int = 0
    usage: Usage = field(default_factory=Usage)

    def charge_step(self):
        self.steps_used += 1
        if self.steps_used > self.max_steps:
            raise HealthError("健康任务调用预算已耗尽")

    async def complete_model(self, request: ModelRequest) -> ModelResponse:
        if self.model is None or not self.allow_model_data:
            raise HealthError("模型未配置或未获得数据发送授权")
        if self.max_cost_usd is not None:
            raise HealthError("尚未配置可靠模型计价，不能保证费用上限，不发起模型请求")
        self.charge_step()
        if self.max_tokens is not None:
            remaining = self.max_tokens - self.usage.input_tokens - self.usage.output_tokens
            if remaining <= 0:
                raise HealthError("模型token预算已耗尽")
            request = request.model_copy(
                update={
                    "params": request.params
                    | {"max_tokens": min(request.params.get("max_tokens", 2000), remaining)}
                }
            )
        if self.thinking_enabled is not None:
            request = request.model_copy(update={"params": request.params | {
                "reasoning_effort": "high" if self.thinking_enabled else "no_think"
            }})
        timeout = min(45, max(1, getattr(self.model, "timeout_seconds", 30)))
        async with asyncio.timeout(timeout):
            response = await self.model.complete(request)
        self.usage.input_tokens += response.usage.input_tokens
        self.usage.output_tokens += response.usage.output_tokens
        self.usage.cost_usd += response.usage.cost_usd
        self.usage.model_calls += 1
        if (
            self.max_tokens is not None
            and self.usage.input_tokens + self.usage.output_tokens > self.max_tokens
        ):
            raise HealthError("供应商返回用量超过预算，不再执行后续动作")
        return response

    def __post_init__(self):
        if not self.owner or not self.task_id or self.max_steps < 1:
            raise ValueError("可信用户、任务标识和正数预算必填")

    def generation(self) -> int:
        return self.store.generation(self.owner) if self.store else 0

    def profile(self) -> tuple[dict[str, Any], int]:
        return self.store.read_profile(self.owner) if self.store else ({}, 0)

    def require_store(self) -> RecordStore:
        if self.store is None:
            raise HealthError("未配置加密持久化存储，不能保存或宣称已删除")
        return self.store

    async def extract_media(self, media_ids: list[str], kind: str) -> MediaExtraction:
        if not set(media_ids) <= self.media_scope or not set(media_ids) <= self.media.keys():
            raise HealthError("无权访问请求图片")
        refs = [self.media[x] for x in media_ids]
        if any(ref.mime_type not in {"image/png", "image/jpeg", "image/webp"} for ref in refs):
            raise HealthError("首版只支持已授权的 PNG/JPEG/WebP 图片")
        # The testbench supplies its own parser (it reads the case's description). With none
        # supplied — the console, the CLI — read the real picture with the context's model.
        parser = self.media_parser
        if parser is None:
            from personal_agent.agents.health.tools.media import ModelMediaParser

            parser = ModelMediaParser(self)
        result = await parser.extract(refs, kind, "health")
        if result.kind != kind:
            raise HealthError("M0 图片类型与目标能力不符")
        return result

    async def classify_media(self) -> dict[str, str]:
        """Ask M0 (if it supports classification) what each authorised image is.

        Returns {media_id: "report" | "food" | "device" | "other"}; empty when unsupported.
        """
        classify = getattr(self.media_parser, "classify", None)
        ids = sorted(self.media_scope & self.media.keys())
        if classify is None or not ids:
            return {}
        refs = [self.media[x] for x in ids]
        labels = await classify(refs, "health")
        allowed = {"report", "food", "device", "other"}
        return {
            media_id: labels.get(media_id) if labels.get(media_id) in allowed else "other"
            for media_id in ids
        }


def strip_json_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip() or "{}"
