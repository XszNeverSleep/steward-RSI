"""Local dev console for the financial agent: chat on the left, live trace on the right.

Run: uv run python -m personal_agent.agents.financial.devtools.server --port 8765 --open
Standard library only; no new dependencies.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import queue
import threading
import time
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from personal_agent.agents.financial.devtools.runtime import (
    TRACE_DIR,
    ChatTurn,
    DevRuntime,
    DevSession,
    ensure_api_key,
)
from personal_agent.runtime.media.errors import ModalityUnsupportedError

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
PING_S = 15


class DevApp:
    """Request registry: one background thread and one event queue per turn."""

    def __init__(self, runtime: DevRuntime) -> None:
        self.runtime = runtime
        self.queues: dict[str, queue.Queue[dict[str, Any] | None]] = {}
        self.busy_sessions: set[str] = set()
        self._lock = threading.Lock()

    def start_turn(self, turn: ChatTurn) -> str:
        session = self.runtime.session(turn.session_id)
        with self._lock:
            if turn.session_id in self.busy_sessions:
                raise RuntimeError("该会话还在处理上一条消息")
            self.busy_sessions.add(turn.session_id)
        request_id = uuid.uuid4().hex[:12]
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.queues[request_id] = events
        threading.Thread(
            target=self._worker, args=(turn, request_id, events, session), daemon=True, name=f"turn-{request_id}"
        ).start()
        return request_id

    def _worker(
        self, turn: ChatTurn, request_id: str, events: queue.Queue[dict[str, Any] | None], session: DevSession
    ) -> None:
        log: list[dict[str, Any]] = []

        def emit(item: dict[str, Any]) -> None:
            log.append(item)
            events.put(item)
            if item.get("type") == "event" and item.get("event_type") == "step_finished":
                events.put({"type": "step", **item.get("payload", {}), "ts": item.get("ts")})

        try:
            asyncio.run(self.runtime.run_turn(turn, emit))
        except ModalityUnsupportedError as exc:
            events.put(
                {"type": "error", "code": "modality_unsupported", "message": f"不支持的图片格式：{exc}"}
            )
        except Exception as exc:  # noqa: BLE001 - surface the failure to the page
            events.put({"type": "error", "code": type(exc).__name__, "message": f"{type(exc).__name__}: {exc}"})
        finally:
            self._write_trace(request_id, log)
            events.put(None)
            with self._lock:
                self.busy_sessions.discard(turn.session_id)

    def _write_trace(self, request_id: str, log: list[dict[str, Any]]) -> None:
        try:
            TRACE_DIR.mkdir(parents=True, exist_ok=True)
            path = TRACE_DIR / f"{request_id}.jsonl"
            path.write_text("".join(json.dumps(item, ensure_ascii=False, default=str) + "\n" for item in log), "utf-8")
        except OSError:
            pass  # tracing to disk is best effort

    def release(self, request_id: str) -> None:
        self.queues.pop(request_id, None)


class Handler(BaseHTTPRequestHandler):
    app: DevApp
    server_version = "FinancialDevConsole/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the console readable
        print(f"[dev] {self.command} {self.path} -> {fmt % args}")

    # -- helpers ---------------------------------------------------------

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 64 * 1024 * 1024:
            raise ValueError("请求体为空或过大")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise TypeError("请求体必须是 JSON 对象")
        return data

    # -- routes ----------------------------------------------------------

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._static()
        if path == "/api/health":
            tools = self.app.runtime.tools
            return self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "has_key": bool(ensure_api_key()),
                    "capabilities": self._capability_list(),
                    "tool_attempts": tools.max_attempts,
                    "max_tool_calls": tools.max_calls,
                },
            )
        if path.startswith("/api/events/"):
            return self._stream(path.rsplit("/", 1)[-1])
        if path.startswith("/api/sessions/"):
            session = self.app.runtime.sessions.get(path.rsplit("/", 1)[-1])
            return self._send_json(HTTPStatus.OK, session.snapshot() if session else {"messages": [], "has_state": False})
        return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self._read_json()
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        if path == "/api/chat":
            return self._chat(payload)
        if path == "/api/reset":
            session_id = str(payload.get("session_id") or "")
            if not session_id:
                return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 session_id"})
            self.app.runtime.reset(session_id)
            return self._send_json(HTTPStatus.OK, {"ok": True})
        return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    # -- handlers --------------------------------------------------------

    def _static(self) -> None:
        body = (STATIC_DIR / "index.html").read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _capability_list(self) -> list[dict[str, str]]:
        return [{"capability_id": cap.capability_id, "code": cap.code, "name": cap.name} for cap in _atomics()]

    def _chat(self, payload: dict[str, Any]) -> None:
        session_id = str(payload.get("session_id") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not session_id:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 session_id"})
        images: list[tuple[str, bytes]] = []
        try:
            for item in payload.get("images") or []:
                data = base64.b64decode(str(item.get("data_base64") or ""), validate=False)
                if len(data) > MAX_IMAGE_BYTES:
                    return self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "单张图片超过 8MB"})
                images.append((str(item.get("mime") or "image/png"), data))
        except (ValueError, TypeError, KeyError) as exc:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"图片解析失败：{exc}"})
        if not text and not images:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "消息为空"})
        capability_id = str(payload.get("capability_id") or "").strip() or None
        today = str(payload.get("today") or "").strip() or None
        turn = ChatTurn(
            session_id=session_id,
            text=text,
            images=images,
            capability_id=capability_id,
            today=today,
            seed_ledger=bool(payload.get("seed_ledger")),
        )
        try:
            request_id = self.app.start_turn(turn)
        except RuntimeError as exc:
            return self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return self._send_json(HTTPStatus.ACCEPTED, {"request_id": request_id})

    def _stream(self, request_id: str) -> None:
        events = self.app.queues.get(request_id)
        if events is None:
            return self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知的 request_id"})
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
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
            pass  # the page was closed or refreshed mid-turn
        finally:
            self.app.release(request_id)


def _atomics() -> list[Any]:
    from personal_agent.agents.financial.orchestrator.registry import ATOMIC

    return list(ATOMIC.values())


def make_server(host: str, port: int, runtime: DevRuntime | None = None) -> ThreadingHTTPServer:
    app = DevApp(runtime or DevRuntime())
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer((host, port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Financial agent local dev console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="open the browser after starting")
    parser.add_argument("--tool-retries", type=int, default=3, help="max attempts per tool call (default 3)")
    parser.add_argument("--max-tool-calls", type=int, default=40, help="max tool calls per turn (default 40)")
    args = parser.parse_args(argv)

    key = ensure_api_key()
    if not key:
        print("警告：没有找到 TOKENLINK_API_KEY（.env 或环境变量），模型调用会失败。")

    runtime = DevRuntime(tool_attempts=args.tool_retries, max_tool_calls=args.max_tool_calls)
    server = make_server(args.host, args.port, runtime)
    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(
        f"金融 Agent 测试界面：{url}  （工具每次最多 {args.tool_retries} 次尝试、每轮最多 "
        f"{args.max_tool_calls} 次调用；Ctrl+C 退出，trace 写入 {TRACE_DIR}）"
    )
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

