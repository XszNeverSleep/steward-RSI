"""Local Steward console: chat + structured answers on the left, live call tree on the right.

Run: uv run agent console --port 8766 --open
Standard library only; no new dependencies.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import ipaddress
import json
import os
import queue
import sys
import threading
import time
import uuid
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from personal_agent.agents.health.context import HealthError
from personal_agent.cli.console.session import ConsoleRuntime, Turn
from personal_agent.cli.conversation_log import ConversationLog
from personal_agent.cli.phone_accounts import (
    ACCOUNT_HEADER,
    USER_HEADER,
    identity_from_headers,
    owner_for,
)
from personal_agent.cli.wiring import DEFAULT_OWNER, ensure_api_key, load_local_env
from personal_agent.runtime.media.store import IMAGE_MIME_TYPES
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore, StoreError

STATIC_DIR = Path(__file__).resolve().parent / "static"
PING_S = 15
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # same cap as the financial devtools
MAX_IMAGES_PER_TURN = 4
# Several base64 pictures plus the text of one turn; base64 expands the bytes by a third.
MAX_REQUEST_BYTES = MAX_IMAGES_PER_TURN * MAX_IMAGE_BYTES * 4 // 3 + 1024 * 1024

PROFILE_LABELS = {
    "sex": "性别",
    "age": "年龄",
    "height_cm": "身高",
    "weight_kg": "体重",
    "goal": "目标",
    "activity": "活动量",
    "pregnant": "孕期",
    "allergies": "过敏",
    "conditions": "慢病",
    "medications": "用药",
    "exercise_limits": "运动限制",
}
GOAL_LABELS = {"fat_loss": "减脂", "muscle_gain": "增肌", "maintain": "维持"}
SEX_LABELS = {"male": "男", "female": "女"}
DAILY_METRIC_LABELS = {
    "steps": "步数", "heartRate": "心率", "restingHeartRate": "静息心率",
    "heartRateVariability": "HRV", "respiratoryRate": "呼吸频率",
    "sleepAnalysis": "睡眠分期", "activeEnergyBurned": "活动能量",
    "weight": "体重", "height": "身高", "exerciseTime": "锻炼时长",
}
DAILY_UNIT_LABELS = {"kcal": "kcal", "bpm": "bpm", "min": "分钟", "ms": "ms", "kg": "kg", "cm": "cm"}
MAX_DAILY_ROWS = 7


def _sleep_value(item: dict[str, Any]) -> str:
    """Human-readable sleep duration and stages from the archived per-day aggregates."""
    try:
        minutes = float(item.get("asleep_minutes"))
    except (TypeError, ValueError):
        return ""
    if not 0 < minutes < 1e9:
        return ""
    hours, rest = divmod(round(minutes), 60)
    parts = [f"睡眠 {hours}小时{rest:02d}分"]
    stages = item.get("stage_minutes") or {}
    if isinstance(stages, dict):
        for name, short in (("核心睡眠", "核心"), ("深睡", "深睡"),
                            ("快速眼动睡眠", "快速眼动")):
            value = stages.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                parts.append(f"{short} {_display_number(value).strip()}分钟")
    return " · ".join(parts)


def _daily_value(record: dict[str, Any]) -> str:
    parts = []
    for name in sorted(record.get("metrics") or {}):
        item = record["metrics"][name]
        if not isinstance(item, dict):
            continue
        label = DAILY_METRIC_LABELS.get(name, name)
        count = item.get("count", 0)
        sleep = _sleep_value(item)
        if sleep:
            parts.append(sleep)
        elif item.get("categories"):
            parts.append(f"{label} {count} 条")
        elif item.get("raw_sample_sum") is not None:
            unit = DAILY_UNIT_LABELS.get(item.get("unit"), "")
            parts.append(f"{label} {_display_number(item['raw_sample_sum'])}{unit}".strip())
        elif item.get("average") is not None:
            unit = DAILY_UNIT_LABELS.get(item.get("unit"), "")
            parts.append(f"{label} 均 {_display_number(item['average'])}{unit}".strip())
        elif count:
            parts.append(f"{label} {count} 条")
    return " · ".join(parts) or "已归档"


def _display_number(value: Any) -> str:
    try:
        return f"{float(value):g} "
    except (TypeError, ValueError):
        return ""


def health_section(store: Any, owner: str, *, include_values: bool = True) -> dict[str, Any] | None:
    """Read the health profile for the memory drawer; values are loopback-only."""
    if store is None:
        return None
    storage = "encrypted" if isinstance(store, EncryptedJsonStore) else "ephemeral"
    try:
        profile, version = store.read_profile(owner)
    except HealthError as exc:
        return {"storage": storage, "error": str(exc)[:200]}
    fields: list[dict[str, Any]] = []
    for key, label in PROFILE_LABELS.items():
        value = profile.get(key)
        if value in (None, [], ""):
            continue
        if include_values:
            fields.append({"key": key, "label": label, "value": _display_field(key, value)})
        else:
            fields.append({"key": key, "label": label})
    observations = profile.get("observations") or []
    if observations:
        entry = {"key": "observations", "label": "指标记录", "value": f"{len(observations)} 条"}
        if include_values:
            entry["details"] = [_observation_line(item) for item in observations
                                if isinstance(item, dict)][:200]
        fields.append(entry)
    daily = profile.get("daily_records") or {}
    if isinstance(daily, dict):
        for day in sorted(daily, reverse=True)[:MAX_DAILY_ROWS]:
            record = daily[day]
            if not isinstance(record, dict):
                continue
            entry = {"key": f"daily.{day}", "label": f"健康数据 · {day}"}
            if include_values:
                entry["value"] = _daily_value(record)
            fields.append(entry)
    return {"storage": storage, "version": version, "has_profile": bool(profile), "fields": fields}


def _observation_line(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "指标")
    value = item.get("value")
    if value is None:
        shown = str(item.get("result_text") or "")
    else:
        shown = f"{value:g}" if isinstance(value, int | float) and not isinstance(value, bool) else str(value)
        shown = f"{shown} {item.get('unit') or ''}".strip()
    reference = str(item.get("reference_text") or "")
    if not reference and item.get("lower") is not None and item.get("upper") is not None:
        reference = f"{item['lower']}–{item['upper']}"
    line = f"{name} {shown}".strip()
    if reference:
        line += f"（参考 {reference}）"
    flag = item.get("report_flag")
    if flag in ("↑", "↓"):
        line += f" {flag}"
    return line


def _display_field(key: str, value: Any) -> str:
    if key == "sex":
        return SEX_LABELS.get(str(value), str(value))
    if key == "goal":
        return GOAL_LABELS.get(str(value), str(value))
    if key in {"allergies", "conditions", "medications", "exercise_limits"}:
        return "、".join(str(item) for item in value) if isinstance(value, list) else str(value)
    if key == "height_cm":
        return f"{value} cm"
    if key == "weight_kg":
        return f"{value} kg"
    if key == "age":
        return f"{value} 岁"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in {"localhost", ""}


class ConsoleApp:
    """One background thread and one event queue per turn.

    Behind the gateway every logged-in account gets its own runtime (sessions, memory and
    phone health data bound to that account's owner); a direct loopback caller without the
    gateway's identity headers uses the default runtime.
    """

    def __init__(
        self,
        runtime: ConsoleRuntime,
        *,
        runtime_factory: Callable[[str, str], ConsoleRuntime] | None = None,
    ) -> None:
        self.runtime = runtime
        self.queues: dict[str, queue.Queue[dict[str, Any] | None]] = {}
        self.queue_owners: dict[str, str] = {}
        self._lock = threading.Lock()
        self._factory = runtime_factory
        self._runtimes: dict[str, ConsoleRuntime] = {}
        self._runtime_lock = threading.Lock()

    def runtime_for(self, headers) -> ConsoleRuntime:
        """The caller's runtime; raises PermissionError for a malformed gateway identity."""
        if self._factory is None:
            return self.runtime
        if not headers.get(ACCOUNT_HEADER) and not headers.get(USER_HEADER):
            return self.runtime
        identity = identity_from_headers(headers)
        owner = owner_for(*identity) if identity else None
        if owner is None:
            raise PermissionError("账号身份无效，请重新登录")
        if owner == self.runtime.owner:
            return self.runtime
        with self._runtime_lock:
            runtime = self._runtimes.get(owner)
            if runtime is None:
                runtime = self._factory(owner, identity[1])
                self._runtimes[owner] = runtime
            return runtime

    def any_busy(self) -> bool:
        """Whether any account's conversation is mid-turn."""
        with self._runtime_lock:
            runtimes = [self.runtime, *self._runtimes.values()]
        return any(runtime.any_busy() for runtime in runtimes)

    def start_turn(self, turn: Turn, *, on_done=None, runtime: ConsoleRuntime | None = None) -> str:
        runtime = runtime or self.runtime
        session = runtime.session(turn.session_id)
        with self._lock:
            if session.busy:
                raise RuntimeError("该会话还在处理上一条消息")
            session.busy = True
        request_id = uuid.uuid4().hex[:12]
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.queues[request_id] = events
        self.queue_owners[request_id] = getattr(runtime, "owner", "")
        try:
            threading.Thread(
                target=self._worker, args=(turn, events, session, on_done, runtime), daemon=True,
                name=f"turn-{request_id}",
            ).start()
        except RuntimeError:
            self.release(request_id)
            session.busy = False
            raise
        return request_id

    def _worker(
        self, turn: Turn, events: queue.Queue[dict[str, Any] | None], session, on_done=None, runtime=None
    ) -> None:
        runtime = runtime or self.runtime

        def emit(item: dict[str, Any]) -> None:
            item.setdefault("ts", time.time())
            events.put(item)

        try:
            result = asyncio.run(runtime.run_turn(turn, emit))
            print(
                f"[console] turn done status={result.get('status')} trace={result.get('trace_file', '')}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - surface the failure to the page
            if getattr(runtime, "persist_traces", True):
                message = f"{type(exc).__name__}: {exc}"
                print(f"[console] turn failed {message}", flush=True)
            else:
                message = "体验请求未完成，请稍后重试。"
            events.put({"type": "error", "code": type(exc).__name__, "message": message})
        finally:
            session.busy = False
            if on_done is not None:
                on_done()
            events.put(None)

    def release(self, request_id: str) -> None:
        self.queues.pop(request_id, None)
        self.queue_owners.pop(request_id, None)


class Handler(BaseHTTPRequestHandler):
    app: ConsoleApp
    server_version = "StewardConsole/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[console] {self.command} {self.path} -> {fmt % args}", flush=True)

    # -- helpers ---------------------------------------------------------

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        # Base64 of a phone photo runs to several MB, so the limit must leave room for the
        # pictures a turn may carry (each is also capped on its own in _read_images).
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise ValueError("请求体为空或过大")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise TypeError("请求体必须是 JSON 对象")
        return data

    # -- routes ----------------------------------------------------------

    def _runtime(self) -> ConsoleRuntime | None:
        """The caller's runtime, or None after answering 403 for a malformed identity."""
        try:
            return self.app.runtime_for(self.headers)
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return None

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._static()
        runtime = self._runtime()
        if runtime is None:
            return None
        if path == "/api/health":
            catalog = [
                {"capability_id": cap.capability_id, "owner_agent": cap.owner_agent, "description": cap.description}
                for cap in runtime.registry.catalog(exclude={"steward"})
            ]
            return self._send_json(HTTPStatus.OK, {"ok": True, "has_key": bool(ensure_api_key()), "catalog": catalog})
        if path.startswith("/api/events/"):
            return self._stream(path.rsplit("/", 1)[-1], runtime)
        if path == "/api/sessions":
            return self._send_json(HTTPStatus.OK, {"items": runtime.list_sessions()})
        if path.startswith("/api/sessions/"):
            session_id = path.rsplit("/", 1)[-1]
            return self._send_json(
                HTTPStatus.OK, runtime.session(session_id).snapshot()
            )
        return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/restart":
            return self._restart()
        runtime = self._runtime()
        if runtime is None:
            return None
        try:
            payload = self._read_json()
        except (TypeError, ValueError, RecursionError) as exc:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 session_id"})
        if path == "/api/reset":
            runtime.reset(session_id)
            return self._send_json(HTTPStatus.OK, {"ok": True})
        if path == "/api/sessions/delete":
            if len(session_id) > 128:
                return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "session_id 不合法"})
            try:
                removed = runtime.delete_session(session_id)
            except RuntimeError as exc:
                return self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return self._send_json(HTTPStatus.OK, {"ok": True, "removed": removed})
        thinking_enabled = payload.get("thinking_enabled", False)
        if type(thinking_enabled) is not bool:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "thinking_enabled 必须为布尔值"})
        if path == "/api/chat":
            try:
                images = self._read_images(payload.get("images"))
            except (TypeError, ValueError) as exc:
                return self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return self._start(Turn(session_id=session_id, text=str(payload.get("text") or ""),
                                    thinking_enabled=thinking_enabled, images=images), runtime)
        if path == "/api/answer":
            answers = payload.get("answers") or {}
            if not isinstance(answers, dict):
                return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "answers 必须是对象"})
            return self._start(
                Turn(
                    session_id=session_id,
                    ask_id=str(payload.get("ask_id") or ""),
                    answers=answers,
                    text=str(payload.get("text") or ""),
                    thinking_enabled=thinking_enabled,
                ),
                runtime,
            )
        if path == "/api/memory":
            return self._memory(session_id, payload, runtime)
        return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _restart(self) -> None:
        """Restart this console process in place; called by the testbench's restart button."""
        host = self.headers.get("Host", "")
        if self.headers.get("Origin", "") != f"http://{host}":
            return self._send_json(HTTPStatus.FORBIDDEN, {"error": "仅接受本页面的同源请求"})
        if self.app.any_busy():
            return self._send_json(HTTPStatus.CONFLICT, {"error": "有对话正在进行，完成后再重启"})
        threading.Timer(RESTART_DELAY_S, _reexec_console).start()
        return self._send_json(HTTPStatus.OK, {"restarting": True, "pid": os.getpid()})

    def _read_images(self, items: Any) -> tuple[tuple[str, bytes], ...]:
        """Decode the pictures a chat turn carries: base64 data under a per-image size cap."""
        if items is None:
            return ()
        if not isinstance(items, list):
            raise TypeError("images 必须是数组")
        if len(items) > MAX_IMAGES_PER_TURN:
            raise ValueError(f"一次最多上传 {MAX_IMAGES_PER_TURN} 张图片")
        images: list[tuple[str, bytes]] = []
        for item in items:
            if not isinstance(item, dict):
                raise TypeError("图片信息必须是 JSON 对象")
            mime = item.get("mime")
            if not isinstance(mime, str) or mime not in IMAGE_MIME_TYPES:
                raise ValueError("图片格式只支持 PNG、JPEG、WebP")
            encoded = item.get("data_base64")
            if not isinstance(encoded, str):
                raise TypeError("图片数据必须是 Base64 字符串")
            if len(encoded) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
                raise ValueError("单张图片不能超过 8MB")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("图片数据无法解析") from exc
            if not data:
                raise ValueError("图片数据为空")
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("单张图片不能超过 8MB")
            images.append((mime, data))
        return tuple(images)

    def _memory(self, session_id: str, payload: dict[str, Any], runtime: ConsoleRuntime) -> None:
        """Memory view/delete runs through the Steward and answers as plain JSON (no chat turn)."""
        action = str(payload.get("action") or "view")
        if action in {"forget", "forget_health", "forget_risk", "forget_event"} and runtime.session(session_id).busy:
            return self._send_json(HTTPStatus.CONFLICT, {"error": "正在处理上一条消息，稍后再删除"})
        turn = Turn(
            session_id=session_id,
            thinking_enabled=payload.get("thinking_enabled", False),
            ui_action={
                "action": action,
                "key": payload.get("key"),
                "value": payload.get("value"),
            },
        )
        try:
            result = asyncio.run(runtime.run_turn(turn, lambda item: None))
        except (RuntimeError, ValueError) as exc:
            return self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return self._send_json(
            HTTPStatus.OK,
            {
                "text": result.get("text", ""),
                "view": (result.get("memory") or {}).get("view") or {},
                "health": health_section(
                    getattr(runtime, "store", None),
                    runtime.owner,
                    include_values=_is_loopback(self.client_address[0]),
                ),
            },
        )

    # -- handlers --------------------------------------------------------

    def _start(self, turn: Turn, runtime: ConsoleRuntime | None = None) -> None:
        try:
            request_id = self.app.start_turn(turn, runtime=runtime)
        except (RuntimeError, ValueError) as exc:
            return self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return self._send_json(HTTPStatus.ACCEPTED, {"request_id": request_id})

    def _static(self) -> None:
        body = (STATIC_DIR / "index.html").read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, request_id: str, runtime: ConsoleRuntime | None = None) -> None:
        events = self.app.queues.get(request_id)
        owner = getattr(self.app, "queue_owners", {}).get(request_id)
        if events is None or (runtime is not None and owner and owner != getattr(runtime, "owner", None)):
            return self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知的 request_id"})
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            while True:
                try:
                    item = events.get(timeout=PING_S)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    self.wfile.write(b'data: {"type": "done"}\n\n')
                    self.wfile.flush()
                    break
                self.wfile.write(f"data: {json.dumps(item, ensure_ascii=False, default=str)}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.app.release(request_id)


def make_server(
    host: str,
    port: int,
    runtime: ConsoleRuntime | None = None,
    *,
    runtime_factory: Callable[[str, str], ConsoleRuntime] | None = None,
) -> ThreadingHTTPServer:
    app = ConsoleApp(runtime or ConsoleRuntime(), runtime_factory=runtime_factory)
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer((host, port), handler)


RESTART_DELAY_S = 0.3


def _reexec_console() -> None:
    """Replace this process with a fresh `agent console ...` once the response is flushed."""
    argv = [sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]]
    try:
        os.execv(argv[0], argv)
    except OSError as exc:
        print(f"控制台重启失败：{exc}；请手动重启", file=sys.stderr, flush=True)


def account_runtimes(default: ConsoleRuntime) -> Callable[[str, str], ConsoleRuntime]:
    """Per-account runtimes sharing the default's models, encrypted store and transcript."""

    def build(owner: str, username: str) -> ConsoleRuntime:
        return ConsoleRuntime(
            owner=owner, models=default.models, store=default.store,
            record_models=default.record_models, transcript=default.transcript, label=username,
        )

    return build


def open_transcript() -> ConversationLog | None:
    """The conversation log the testbench's admin review page reads; off without a key."""
    try:
        log = ConversationLog.open_default()
    except StoreError as exc:
        print(f"对话记录未开启：{exc}")
        return None
    print(f"对话记录：加密（{log.path}）" if log else "对话记录未开启：没有配置 HEALTH_ENCRYPTION_KEY")
    return log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Steward local console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--open", action="store_true", help="open the browser after starting")
    parser.add_argument("--no-model-log", action="store_true", help="do not record prompts/responses")
    args = parser.parse_args(argv)

    load_local_env()
    if not ensure_api_key():
        print("警告：没有找到 TOKENLINK_API_KEY（.env 或环境变量），模型调用会失败。")

    try:
        # Match the health CLI / MCP cache principal so the console can decrypt the same samples.
        owner = os.environ.get("HEALTH_USER_ID") or DEFAULT_OWNER
        runtime = ConsoleRuntime(
            owner=owner, record_models=not args.no_model_log, transcript=open_transcript()
        )
    except HealthError as exc:
        print(f"记忆/健康存储配置错误：{exc}")
        return 1
    if isinstance(runtime.store, EncryptedJsonStore):
        print(f"记忆存储：加密（{runtime.store.path}）")
    else:
        print("记忆存储：临时（重启后丢失；配置 HEALTH_DATA_DIR / HEALTH_ENCRYPTION_KEY 可持久化）")

    server = make_server(args.host, args.port, runtime, runtime_factory=account_runtimes(runtime))
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"Steward 测试界面：{url}  （Ctrl+C 退出）")
    if args.open:
        threading.Thread(target=lambda: (time.sleep(0.6), webbrowser.open(url)), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
