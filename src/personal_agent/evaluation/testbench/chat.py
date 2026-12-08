"""Local, ephemeral health conversations, separate from recorded benchmark runs."""

import asyncio
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from personal_agent.agents.health.context import (
    ClarificationVault,
    ConfirmationVault,
    HealthContext,
    HealthError,
)
from personal_agent.agents.health.model_adapter import TokenlinkHealthClient
from personal_agent.agents.health.phone_data import PHONE_METRICS, StdioHealthSync
from personal_agent.agents.health.schemas import HealthAbilityResult, HealthAction
from personal_agent.agents.health.service import (
    ABILITIES,
    COMBINATIONS,
    HealthService,
    for_external_reply,
)
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.contracts.agent import Usage
from personal_agent.evaluation.testbench.adapters import MemoryHealthStore
from personal_agent.evaluation.testbench.demo import (
    DEMO_IDENTITIES,
    DemoPhone,
    DemoProfiles,
    demo_enabled,
    demo_identity,
    demo_owner,
)


class ChatError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ChatCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_model_data: StrictBool = False
    thinking_enabled: StrictBool = True
    read_phone_cache: StrictBool = False
    persistent_profile: StrictBool = False
    allow_health_values_to_model: StrictBool = False
    health_value_metrics: list[str] = Field(default_factory=list, max_length=len(PHONE_METRICS))
    identity_id: str = Field(default="self", max_length=64)
    demo_mode: StrictBool = False


class DemoPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity_id: str = Field(max_length=64)
    demo_mode: StrictBool


class ChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_model_data: StrictBool = False
    allow_health_values_to_model: StrictBool = False
    thinking_enabled: StrictBool | None = None
    action: Literal["message", "resume", "confirm", "reject"] = "message"
    message: str = Field(default="", max_length=4000)
    answers: dict[str, Any] = Field(default_factory=dict, max_length=3)
    pending_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{40,64}$")


class CacheOnlyPhone:
    cache_only = True
    delivery_mode = "pull"

    def __init__(self, provider: StdioHealthSync):
        self.provider = provider
        self.owner = provider.owner
        self.allowed_metrics = provider.allowed_metrics
        self.provider.env["HEALTHSYNC_ALLOW_PHONE_SYNC"] = "no"

    async def call(self, name: str, arguments: dict) -> dict:
        if name != "get_health_data":
            raise HealthError("聊天只允许读取本地缓存，不连接手机")
        return await self.provider.call(name, arguments)


@dataclass
class ChatSession:
    context: HealthContext
    persistent_profile: bool = False
    identity_id: str = "self"
    identity_label: str = "本人 · 真实数据"
    lock: threading.Lock = field(default_factory=threading.Lock)
    touched: float = field(default_factory=time.monotonic)
    history: list[dict[str, str]] = field(default_factory=list)
    result: HealthAbilityResult | None = None
    goal: str = ""
    turns: int = 0
    model_calls: int = 0

    def discard(self):
        ctx = self.context
        ctx.allow_model_data = False
        ctx.allow_phone_values_to_model = False
        ctx.model_phone_metrics = frozenset()
        ctx.phone_values_reply_completed = False
        ctx.phone_values_reply_error = ""
        ctx.confirmations.clear_owner(ctx.owner)
        ctx.clarifications.clear_owner(ctx.owner)
        ctx.conversation_history = ""
        self.history.clear()
        self.result = None
        self.goal = ""
        ctx.store = None


class ChatManager:
    def __init__(self, repo: Path, *, context_factory=None, ttl: float = 900, max_sessions: int = 16):
        self.repo = repo
        self.context_factory = context_factory or self._context
        self.ttl = ttl
        self.max_sessions = max_sessions
        self.sessions: dict[str, ChatSession] = {}
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(4)
        self.demo_profiles = DemoProfiles(repo)

    def identities(self) -> dict:
        demo_only = os.environ.get("HEALTH_TESTBENCH_DEMO_ONLY") == "yes"
        return {"demo_available": demo_enabled(), "demo_only": demo_only, "identities": [
            *([] if demo_only else [{"id": "self", "label": "本人 · 真实数据", "synthetic": False,
             "description": "仅使用本机当前用户的真实缓存与加密档案，不生成真实健康记录"}]),
            *[{"id": identity_id, "label": info["label"], "synthetic": True,
               "description": info["description"]}
              for identity_id, info in DEMO_IDENTITIES.items() if demo_enabled()],
        ]}

    def preview_demo(self, body: dict) -> dict:
        request = DemoPreview.model_validate(body)
        if not request.demo_mode:
            raise ChatError(403, "请先开启模拟数据展示")
        try:
            return self.demo_profiles.preview(request.identity_id)
        except (HealthError, OSError, ValueError) as exc:
            raise ChatError(503, "演示档案不可用，请检查 HEALTH_ENCRYPTION_KEY 与演示存储配置。") from exc

    def _context(self, phone_access: bool) -> HealthContext:
        owner = os.environ.get("HEALTH_USER_ID", f"local-os-user:{os.getuid()}")
        model = TokenlinkHealthClient(self.repo / "configs/models.yaml")
        if not os.environ.get(model.key_env):
            raise ChatError(503, "模型密钥未配置，请在本机.env配置后重启测试台；不要在聊天中输入密钥。")
        phone = None
        if phone_access:
            provider = StdioHealthSync.from_env(owner)
            if provider is None or provider.env.get("HEALTHSYNC_CACHE_CONSENT") != "yes":
                raise ChatError(503, "手机缓存未配置或未获授权，请先完成本机健康数据配置。")
            phone = CacheOnlyPhone(provider)
        return HealthContext(
            owner=owner,
            task_id=secrets.token_urlsafe(16),
            model=model,
            store=MemoryHealthStore(),
            allow_model_data=True,
            health_data=phone,
            phone_metrics=phone.allowed_metrics if phone else frozenset(),
            allow_phone_sync=False,
            tool_scope=frozenset((set(ABILITIES) | set(COMBINATIONS)) - {"health.sync_phone_data"}),
            confirmations=ConfirmationVault(ttl_seconds=self.ttl, max_pending=4),
            clarifications=ClarificationVault(ttl_seconds=self.ttl, max_pending=4),
            max_steps=16,
            max_tokens=32000,
        )

    def _prune(self):
        now = time.monotonic()
        for token, session in list(self.sessions.items()):
            if now - session.touched > self.ttl and session.lock.acquire(blocking=False):
                try:
                    session.discard()
                    del self.sessions[token]
                finally:
                    session.lock.release()

    def create(self, body: dict) -> dict:
        request = ChatCreate.model_validate(body)
        if not request.allow_model_data:
            raise ChatError(403, "请先明确同意把本次输入、会话上下文和必要结果发送给配置的模型。")
        if request.demo_mode:
            try:
                demo_identity(request.identity_id)
            except HealthError as exc:
                raise ChatError(403, "模拟模式下请选择有效的演示身份。") from exc
            if request.read_phone_cache:
                raise ChatError(403, "模拟模式不能同时读取真实手机缓存。")
            if not request.persistent_profile:
                raise ChatError(403, "请同意使用该演示身份的独立加密档案。")
        elif os.environ.get("HEALTH_TESTBENCH_DEMO_ONLY") == "yes":
            raise ChatError(403, "当前入口只提供模拟身份，不开放本人真实数据。")
        elif request.identity_id != "self":
            raise ChatError(403, "真实数据仅限本机本人身份，不能选择其他用户。")
        selected = frozenset(request.health_value_metrics)
        if request.allow_health_values_to_model:
            if not (request.read_phone_cache or request.demo_mode) or not selected or not selected <= PHONE_METRICS:
                raise ChatError(403, "请先允许读取健康数据，并至少选择一项；也可以全选。")
        elif selected:
            raise ChatError(403, "未同意发送健康数值，不能指定外发指标。")
        with self.lock:
            self._prune()
            if len(self.sessions) >= self.max_sessions:
                raise ChatError(429, "聊天会话已达上限，请结束旧会话或等待15分钟后再试。")
            try:
                context = self.context_factory(False if request.demo_mode else request.read_phone_cache)
                if request.demo_mode:
                    context.owner = demo_owner(request.identity_id)
                    context.synthetic_data = True
                    context.health_data = DemoPhone(request.identity_id)
                    context.phone_metrics = context.health_data.allowed_metrics
                    context.allow_phone_sync = False
                elif context.owner.startswith("testbench-synthetic:"):
                    raise HealthError("真实身份不能使用演示档案命名空间")
            except HealthError as exc:
                raise ChatError(503, "健康聊天配置不可用，请检查本机模型与缓存授权配置。") from exc
            if not selected <= context.phone_metrics:
                raise ChatError(403, "所选指标不在当前身份的授权白名单内，请先调整可信配置。")
            if request.persistent_profile:
                try:
                    context.store = self.demo_profiles.store() if request.demo_mode else SQLiteHealthStore.from_env()
                    context.profile()
                except (HealthError, OSError, ValueError) as exc:
                    raise ChatError(503, "健康档案暂不可用，请检查环境加密存储配置；未降级为临时保存。") from exc
            context.thinking_enabled = request.thinking_enabled
            context.allow_phone_values_to_model = request.allow_health_values_to_model
            context.model_phone_metrics = selected
            if selected:
                context.phone_metrics = selected
            token = secrets.token_urlsafe(32)
            label = demo_identity(request.identity_id)["label"] if request.demo_mode else "本人 · 真实数据"
            self.sessions[token] = ChatSession(context, persistent_profile=request.persistent_profile,
                                               identity_id=request.identity_id, identity_label=label)
        return {"session_id": token, "model": "hy4-flash", "ttl_seconds": self.ttl,
                "identity_id": request.identity_id, "identity_label": label, "synthetic": request.demo_mode,
                "thinking_enabled": context.thinking_enabled,
                "phone_cache": request.read_phone_cache, "persistent_profile": request.persistent_profile,
                "health_values_to_model": request.allow_health_values_to_model,
                "health_value_metrics": sorted(selected)}

    def _acquire(self, token: str) -> ChatSession:
        with self.lock:
            self._prune()
            session = self.sessions.get(token)
            if session is None:
                raise ChatError(404, "会话不存在或已过期，请重新开始聊天。")
            if not session.lock.acquire(blocking=False):
                raise ChatError(409, "上一条消息仍在处理，请等待回复。")
            session.touched = time.monotonic()
            return session

    def clear(self, token: str) -> dict:
        session = self._acquire(token)
        try:
            with self.lock:
                session.discard()
                self.sessions.pop(token, None)
            return {"cleared": True}
        finally:
            session.lock.release()

    def turn(self, token: str, body: dict) -> dict:
        request = ChatTurn.model_validate(body)
        if not request.allow_model_data:
            raise ChatError(403, "模型发送授权已关闭，请结束会话；未发起模型请求。")
        if request.action == "message" and not request.message.strip():
            raise ChatError(400, "请输入健康问题。")
        if request.action != "resume" and request.answers:
            raise ChatError(400, "只有补全请求可携带答案。")
        session = self._acquire(token)
        if not self.slots.acquire(blocking=False):
            session.lock.release()
            raise ChatError(429, "聊天服务繁忙，请稍后再试。")
        before_calls = session.context.usage.model_calls
        try:
            if request.allow_health_values_to_model != session.context.allow_phone_values_to_model:
                raise ChatError(403, "健康数值发送授权已变更；请结束并清空旧会话后重新选择，未发起模型请求。")
            if request.action == "message":
                if request.pending_id is not None:
                    raise ChatError(400, "新问题不能携带旧待办引用。")
            else:
                data = session.result.data if session.result else {}
                keys = {"confirm": ("confirmation_id",), "resume": ("resume_token",),
                        "reject": ("confirmation_id", "resume_token")}[request.action]
                current = next((data[key] for key in keys if data.get(key)), None)
                if not current or not request.pending_id or not secrets.compare_digest(request.pending_id, current):
                    raise ChatError(409, "待办已变化或未展示，请重新提问并核对；未执行确认、删除或补全。")
            if session.turns >= 24 or session.model_calls >= 48:
                raise ChatError(429, "本会话已达调用上限，请结束会话后重新开始。")
            if request.thinking_enabled is not None:
                session.context.thinking_enabled = request.thinking_enabled
            session.turns += 1
            return asyncio.run(self._turn(session, request))
        except (HealthError, TimeoutError, ValueError, OSError) as exc:
            ctx = session.context
            ctx.confirmations.clear_owner(ctx.owner)
            ctx.clarifications.clear_owner(ctx.owner)
            session.result = None
            raise ChatError(502, "本轮未完成：请检查模型连接、参数或授权；未记录敏感错误正文。可重新提问。") from exc
        finally:
            session.model_calls += max(0, session.context.usage.model_calls - (
                0 if request.action == "message" else before_calls))
            session.context.accepted_confirmations = frozenset()
            session.touched = time.monotonic()
            self.slots.release()
            session.lock.release()

    async def _turn(self, session: ChatSession, request: ChatTurn) -> dict:
        ctx = session.context
        service = HealthService()
        previous = session.result
        async with asyncio.timeout(80):
            if request.action == "message":
                ctx.confirmations.clear_owner(ctx.owner)
                ctx.clarifications.clear_owner(ctx.owner)
                ctx.continuation_state.clear()
                ctx.accepted_confirmations = frozenset()
                ctx.task_id = secrets.token_urlsafe(16)
                ctx.steps_used = 0
                ctx.usage = Usage()
                ctx.prior_usage = Usage()
                ctx.conversation_history = self._history(session)
                session.goal = request.message.strip()
                result = await service.run_goal(ctx, session.goal)
                session.history.append({"role": "user", "content": session.goal})
            elif request.action == "resume":
                token = previous.data.get("resume_token") if previous else None
                if not token:
                    raise ChatError(409, "当前没有待补充字段，请直接提问。")
                result = await service.resume(ctx, token, request.answers)
                session.history.append({"role": "user", "content": json.dumps(request.answers, ensure_ascii=False)[:4000]})
            elif request.action == "confirm":
                token = previous.data.get("confirmation_id") if previous else None
                if not token:
                    raise ChatError(409, "当前没有待确认内容；模型不能自动确认。")
                pending = ctx.confirmations.peek(token, ctx)
                action = HealthAction.model_validate(pending.action)
                action.arguments["confirmation_id"] = token
                ctx.accepted_confirmations = frozenset({token})
                result = await service.execute(ctx, action)
            else:
                if previous:
                    if token := previous.data.get("confirmation_id"):
                        ctx.confirmations.reject(token, ctx)
                    if token := previous.data.get("resume_token"):
                        ctx.clarifications.discard(token, ctx)
                session.result = None
                return {"reply": (f"【模拟数据 · {session.identity_label}】\n" if ctx.synthetic_data else "")
                        + "已取消待办，未执行未确认操作。你可以继续提问。", "pending": None,
                        "identity_id": session.identity_id, "identity_label": session.identity_label,
                        "synthetic": ctx.synthetic_data, "persistent_profile": session.persistent_profile}
            result.data["profile_storage"] = "persistent" if session.persistent_profile else "session"
            result.data["identity_label"] = session.identity_label
            result.data["synthetic"] = ctx.synthetic_data
            session.result = result
            reply = await service.compose_reply(ctx, session.goal, result)
            if ctx.synthetic_data:
                reply = f"【模拟数据 · {session.identity_label}】\n" + reply
            if not session.persistent_profile and (result.data.get("saved") or result.data.get("deleted")):
                reply += "\n此处为本次会话的临时档案，结束会话后不会保留。"
            session.history.append({"role": "assistant", "content": reply[:4000]})
            session.history = session.history[-12:]
            allowed = ctx.model_phone_metrics if ctx.phone_values_reply_completed else frozenset()
            safe_result = for_external_reply(result.model_dump(mode="json"), allowed)
            if ctx.phone_values_reply_completed:
                safe_result["data"]["external_model_sent"] = True
            safe_result["data"]["phone_values_reply_completed"] = ctx.phone_values_reply_completed
            safe_result["data"]["phone_values_reply_error"] = ctx.phone_values_reply_error
            return {
                "reply": reply,
                "result": safe_result,
                "pending": "confirm" if result.data.get("confirmation_id") else (
                    "resume" if result.data.get("resume_token") else None),
                "pending_id": result.data.get("confirmation_id") or result.data.get("resume_token"),
                "missing_fields": result.data.get("missing_fields", []),
                "usage": ctx.usage.model_dump(mode="json"),
                "persistent_profile": session.persistent_profile,
                "thinking_enabled": ctx.thinking_enabled,
                "identity_id": session.identity_id, "identity_label": session.identity_label,
                "synthetic": ctx.synthetic_data,
            }

    @staticmethod
    def _history(session: ChatSession) -> str:
        parts = []
        size = 0
        for item in reversed(session.history):
            text = item["role"] + ": " + item["content"]
            if size + len(text) > 12000:
                break
            parts.append(text)
            size += len(text)
        return "\n".join(reversed(parts))

    def close(self):
        with self.lock:
            for session in self.sessions.values():
                if session.lock.acquire(blocking=False):
                    try:
                        session.discard()
                    finally:
                        session.lock.release()
            self.sessions.clear()
