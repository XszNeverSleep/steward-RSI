"""Authenticated LAN console and opt-in Verifier API."""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
from base64 import b64encode
from http import HTTPStatus as HTTP
from time import monotonic

from personal_agent.agents.health.context import HealthError
from personal_agent.agents.steward.memory import EncryptedMemoryStore
from personal_agent.cli.account_reviews import AccountReviews
from personal_agent.cli.console.account_runtime import (
    HISTORY_ID,
    AccountChat,
    review_evidence,
    validate_answers,
)
from personal_agent.cli.console.server import MAX_REQUEST_BYTES, STATIC_DIR, Handler, health_section
from personal_agent.cli.console.session import Turn
from personal_agent.cli.lan_security import LanRequestPolicy
from personal_agent.runtime.storage.encrypted import StoreError

COOKIE = "__Host-steward_site"
COOKIE_AGE = 12 * 60 * 60
RAM_TTL = 60 * 60
MAX_CHATS = 24


class RequestLimits:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempts: dict[str, tuple[int, float]] = {}
        self.working = threading.BoundedSemaphore(2)

    def allow(self, address: str) -> bool:
        with self.lock:
            now = monotonic()
            self.attempts = {key: value for key, value in self.attempts.items() if value[1] > now}
            if address not in self.attempts and len(self.attempts) >= 256:
                return False
            count, until = self.attempts.get(address, (0, now + 300))
            if count >= 10:
                return False
            self.attempts[address] = count + 1, until
            return True


def account_handler(accounts, store, models, judge, transcript=None, bridge=None,
                    persist_traces: bool = False):
    chats: dict[str, AccountChat] = {}
    lock = threading.Lock()

    def bridged(account_id):
        return bridge if bridge is not None and account_id in bridge["accounts"] else None
    quota = RequestLimits()
    model_slots = threading.BoundedSemaphore(3)
    uploads = threading.BoundedSemaphore(3)
    reviews = AccountReviews(store)

    class AccountHandler(LanRequestPolicy, Handler):
        chat_body_limit = MAX_REQUEST_BYTES
        browser_cookie: str | None = None

        def _error(self, http, text):
            return self._send_json(http, {"error": text})

        def end_headers(self):
            if self.browser_cookie is not None:
                age = COOKIE_AGE if self.browser_cookie else 0
                self.send_header("Set-Cookie", f"{COOKIE}={self.browser_cookie}; Path=/; Max-Age={age}; "
                                 "Secure; HttpOnly; SameSite=Strict")
                self.browser_cookie = None
            super().end_headers()

        def _identity(self):
            cookies = ";".join(self.headers.get_all("Cookie", []))
            options = re.findall(rf"(?:^|;)\s*{COOKIE}=([A-Za-z0-9_-]{{43}})(?=;|$)", cookies)
            self.token = options[0] if len(options) == 1 else ""
            self.account = accounts.session(self.token) if self.token else None
            return self.account is not None

        def _chat(self, create=False):
            now = monotonic()
            with lock:
                for key, chat in list(chats.items()):
                    if chat.lock.acquire(blocking=False):
                        try:
                            if not chat.busy:
                                if chat.app:
                                    chat.app.runtime.expire_evidence()
                                if now - chat.last_seen > RAM_TTL:
                                    del chats[key]
                        finally:
                            chat.lock.release()
                chat = chats.get(self.token)
                if chat is None and create and len(chats) < MAX_CHATS:
                    target = bridged(self.account.id)
                    chat = chats[self.token] = AccountChat(
                        target["owner"] if target else self.account.id,
                        models,
                        target["store"] if target else store,
                        transcript=transcript, label=self.account.username,
                        persist_traces=persist_traces,
                    )
                if chat is not None:
                    chat.last_seen = now
                return chat

        def _page(self, name):
            html = (STATIC_DIR / name).read_text(encoding="utf-8")
            if name == "index.html":
                html = html.replace("<body>", '<body data-account="true">', 1)
            hashes = " ".join(
                f"'sha256-{b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"
                for script in re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
            )
            body = html.encode()
            self.send_response(HTTP.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", f"default-src 'none'; script-src {hashes}; "
                             "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
                             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            authed = self._identity()
            if self.path in {"/", "/index.html"}:
                return self._page("index.html" if authed else "account.html")
            if not authed:
                return self._error(HTTP.UNAUTHORIZED, "请先登录个人账号")
            if self.path == "/api/health":
                return self._send_json(HTTP.OK, {"ok": True, "has_key": True, "catalog": [
                    {"owner_agent": "health"}, {"owner_agent": "financial"},
                ]})
            if self.path == "/api/account/reviews":
                return self._send_json(HTTP.OK, {"reviews": reviews.list(self.account.id),
                                                "aggregate": reviews.aggregate() if self.account.reviewer else None})
            if match := re.fullmatch(r"/api/account/reviews/(r-[0-9a-f]{16})", self.path):
                entry = reviews.get(self.account.id, match[1])
                if entry is None:
                    return self._error(HTTP.NOT_FOUND, "没有这次任务评测记录")
                return self._send_json(HTTP.OK, {"review": entry, "result_url": f"/testbench/#review/{match[1]}"})
            chat = self._chat()
            if self.path == "/api/account/history":
                items = [{key: item[key] for key in ("id", "at", "title", "turns")}
                         for item in reversed(chat.history)] if chat else []
                return self._send_json(HTTP.OK, {"items": items})
            if self.path == "/api/account/me":
                return self._send_json(HTTP.OK, {"username": self.account.username, "reviewer": self.account.reviewer,
                                                "admin": self.account.admin,
                                                "use_saved_context": chat.use_saved if chat else None})
            if re.fullmatch(r"/api/sessions/[A-Za-z0-9_-]+", self.path):
                app = chat.app if chat else None
                return self._send_json(HTTP.OK, app.runtime.session("account").snapshot() if app else {
                    "messages": [], "has_state": False,
                })
            if re.fullmatch(r"/api/events/[0-9a-f]{12}", self.path) and chat and chat.app:
                self.app = chat.app
                self.connection.settimeout(30)
                return super().do_GET()
            return self._error(HTTP.NOT_FOUND, "未开放此操作")

        def _login(self, payload, register):
            if not quota.allow(self.client_address[0]) or not quota.working.acquire(blocking=False):
                return self._error(HTTP.TOO_MANY_REQUESTS, "请求过多，请稍后再试")
            try:
                username, password = payload.get("username"), payload.get("password")
                if register:
                    try:
                        account = accounts.register(username, password, payload.get("invite"), scope="console")
                    except ValueError:
                        return self._error(HTTP.BAD_REQUEST, "注册未完成：请核对用户名、密码和邀请码")
                else:
                    account = accounts.authenticate(username, password)
                    if account is None:
                        return self._error(HTTP.UNAUTHORIZED, "用户名或密码不正确")
                token = accounts.issue_session(account)
                if self._identity():
                    accounts.revoke(self.token)
                    with lock:
                        chats.pop(self.token, None)
                self.browser_cookie = token
                return self._send_json(HTTP.OK, {"username": account.username})
            finally:
                quota.working.release()

        def do_POST(self):
            auth_route = self.path in {"/api/account/login", "/api/account/register"}
            if not auth_route and not self._identity():
                return self._error(HTTP.UNAUTHORIZED, "请先登录个人账号")
            if self.path != "/api/chat":
                return self._post(auth_route)
            if not uploads.acquire(blocking=False):
                return self._error(HTTP.TOO_MANY_REQUESTS, "上传繁忙，请稍后再试")
            try:
                return self._post(auth_route)
            finally:
                uploads.release()

        def _post(self, auth_route):
            try:
                payload = self._read_json()
            except (ValueError, RecursionError, TypeError):
                return self._error(HTTP.BAD_REQUEST, "请求体格式无效")
            path = self.path
            if auth_route:
                return self._login(payload, register=path.endswith("/register"))
            if path == "/api/account/logout":
                accounts.revoke(self.token)
                with lock:
                    chats.pop(self.token, None)
                self.browser_cookie = ""
                return self._send_json(HTTP.OK, {"ok": True})
            if path not in {"/api/chat", "/api/answer", "/api/reset", "/api/memory", "/api/account/discard",
                            "/api/account/review", "/api/account/reviews/delete", "/api/account/history/resume"}:
                return self._error(HTTP.NOT_FOUND, "未开放此操作")
            chat = self._chat(create=True)
            if chat is None:
                return self._error(HTTP.SERVICE_UNAVAILABLE, "当前会话已满，请稍后重试")
            if path == "/api/account/review":
                return self._review(chat)
            try:
                with chat.lock:
                    if chat.busy:
                        return self._error(HTTP.CONFLICT, "请等待当前任务完成")
                    if path in {"/api/chat", "/api/answer"}:
                        return self._chat_turn(chat, payload, continuation=path == "/api/answer")
                    if path == "/api/reset":
                        chat.archive()
                        chat.app = None
                    elif path == "/api/account/history/resume":
                        rid = payload.get("id")
                        if not isinstance(rid, str) or not HISTORY_ID.fullmatch(rid) or not chat.resume(rid):
                            return self._error(HTTP.NOT_FOUND, "没有这个历史对话")
                    elif path == "/api/account/discard" and chat.app is not None:
                        chat.app.runtime.discard()
                    elif path == "/api/account/reviews/delete":
                        if chat.app:
                            chat.app.runtime.discard()
                        reviews.clear(self.account.id)
                    elif path == "/api/memory":
                        return self._memory_account(payload)
            except (TypeError, ValueError) as exc:
                return self._error(HTTP.BAD_REQUEST, str(exc))
            except (HealthError, StoreError):
                return self._error(HTTP.SERVICE_UNAVAILABLE, "加密数据暂时不可用")
            return self._send_json(HTTP.OK, {"ok": True})

        def _chat_turn(self, chat, data, *, continuation):
            text = data.get("text", "")
            if not isinstance(text, str) or len(text) > 4000:
                raise ValueError("请输入不超过 4000 字的消息")
            images = () if continuation else self._read_images(data.get("images"))
            if not continuation and not text.strip() and not images:
                raise ValueError("请输入消息或添加图片")
            flags = {key: data.get(key, False) for key in ("use_saved_context", "evaluate", "thinking_enabled")}
            if any(type(value) is not bool for value in flags.values()):
                raise ValueError("无效的会话选项")
            ask = data.get("ask_id") if continuation else None
            if continuation and (not isinstance(ask, str) or len(ask) > 200):
                raise ValueError("无效的追问标识")
            answers = validate_answers(data.get("answers", {})) if continuation else {}
            if not model_slots.acquire(blocking=False):
                return self._error(HTTP.TOO_MANY_REQUESTS, "服务繁忙，请稍后再试")
            try:
                turn = Turn("account", text=text, ask_id=ask, answers=answers,
                            thinking_enabled=flags["thinking_enabled"], images=images)
                # The bridged account must always use the local encrypted store so daily
                # archival and the memory drawer stay consistent with the local console.
                use_saved = True if bridged(self.account.id) else flags["use_saved_context"]
                request_id = chat.start(turn, use_saved=use_saved, evaluate=flags["evaluate"],
                                        continuation=continuation, on_done=model_slots.release)
            except BaseException:
                model_slots.release()
                raise
            return self._send_json(HTTP.ACCEPTED, {"request_id": request_id})

        def _memory_account(self, payload):
            target = bridged(self.account.id)
            owner = target["owner"] if target else self.account.id
            memory_store = target["store"] if target else store
            memory = EncryptedMemoryStore(memory_store, owner=owner)
            action = payload.get("action", "view")
            if action == "forget":
                key = payload.get("key")
                if not isinstance(key, str) or key not in memory.load().facts:
                    raise ValueError("没有这条记忆")
                memory.forget(key)
            elif action == "forget_health":
                def clear(raw):
                    if raw is not None:
                        raw.get("domain_state", {}).pop("health", None)
                    return raw
                memory_store.mutate(owner, "memory", clear)
            elif action == "forget_risk":
                def clear_risk(raw):
                    if raw is not None:
                        (raw.get("domain_state", {}).get("financial") or {}).pop("risk_assessment", None)
                    return raw
                memory_store.mutate(owner, "memory", clear_risk)
            elif action != "view":
                raise ValueError("未开放此操作")
            doc = memory.view()
            doc.pop("owner", None)
            return self._send_json(
                HTTP.OK, {"view": doc, "health": health_section(memory_store, owner), "text": ""}
            )

        def _review(self, chat):
            if not model_slots.acquire(blocking=False):
                return self._error(HTTP.TOO_MANY_REQUESTS, "服务繁忙，请稍后再试")
            started = False
            try:
                with chat.lock:
                    evidence = chat.take_review()
                    started = True
                report = asyncio.run(review_evidence(judge, evidence))
                if accounts.session(self.token) is None:
                    return self._error(HTTP.UNAUTHORIZED, "登录已失效，未保存评测")
                return self._send_json(HTTP.OK, reviews.add(self.account.id, report))
            except ValueError:
                return self._error(HTTP.BAD_REQUEST, "没有已授权且可评测的任务")
            except (HealthError, StoreError):
                return self._error(HTTP.SERVICE_UNAVAILABLE, "暂时无法保存评测")
            finally:
                if started:
                    with chat.lock:
                        chat.reviewing = False
                model_slots.release()

    return AccountHandler
