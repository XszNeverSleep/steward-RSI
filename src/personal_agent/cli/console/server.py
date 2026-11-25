"""Local Steward console: chat + structured answers on the left, live call tree on the right.

Run: uv run agent console --port 8766 --open
Standard library only; no new dependencies.
"""

from __future__ import annotations

import argparse
import asyncio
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

from personal_agent.cli.console.session import ConsoleRuntime, Turn
from personal_agent.cli.wiring import ensure_api_key

STATIC_DIR = Path(__file__).resolve().parent / "static"
PING_S = 15


class ConsoleApp:
    """One background thread and one event queue per turn."""

    def __init__(self, runtime: ConsoleRuntime) -> None:
        self.runtime = runtime
        self.queues: dict[str, queue.Queue[dict[str, Any] | None]] = {}
        self._lock = threading.Lock()

    def start_turn(self, turn: Turn) -> str:
        session = self.runtime.session(turn.session_id)
        with self._lock:
            if session.busy:
                raise RuntimeError("该会话还在处理上一条消息")
            session.busy = True
        request_id = uuid.uuid4().hex[:12]
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.queues[request_id] = events
        threading.Thread(
            target=self._worker, args=(turn, events, session), daemon=True, name=f"turn-{request_id}"
        ).start()
        return request_id

    def _worker(self, turn: Turn, events: queue.Queue[dict[str, Any] | None], session) -> None:
        def emit(item: dict[str, Any]) -> None:
            item.setdefault("ts", time.time())
            events.put(item)

        try:
            result = asyncio.run(self.runtime.run_turn(turn, emit))
            print(
                f"[console] turn done status={result.get('status')} trace={result.get('trace_file', '')}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - surface the failure to the page
            print(f"[console] turn failed {type(exc).__name__}: {exc}", flush=True)
            events.put({"type": "error", "code": type(exc).__name__, "message": f"{type(exc).__name__}: {exc}"})
        finally:
            events.put(None)
            session.busy = False

    def release(self, request_id: str) -> None:
        self.queues.pop(request_id, None)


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
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1024 * 1024:
            raise ValueError("请求体为空或过大")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise TypeError("请求体必须是 JSON 对象")
        return data

    # -- routes ----------------------------------------------------------

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._static()
        if path == "/api/health":
            catalog = [
                {"capability_id": cap.capability_id, "owner_agent": cap.owner_agent, "description": cap.description}
                for cap in self.app.runtime.registry.catalog(exclude={"steward"})
            ]
            return self._send_json(HTTPStatus.OK, {"ok": True, "has_key": bool(ensure_api_key()), "catalog": catalog})
        if path.startswith("/api/events/"):
            return self._stream(path.rsplit("/", 1)[-1])
        if path.startswith("/api/sessions/"):
            session = self.app.runtime.sessions.get(path.rsplit("/", 1)[-1])
            return self._send_json(
                HTTPStatus.OK, session.snapshot() if session else {"messages": [], "has_state": False}
            )
        return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self._read_json()
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 session_id"})
        if path == "/api/reset":
            self.app.runtime.reset(session_id)
            return self._send_json(HTTPStatus.OK, {"ok": True})
        if path == "/api/chat":
            return self._start(Turn(session_id=session_id, text=str(payload.get("text") or "")))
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
                )
            )
        if path == "/api/memory":
            return self._memory(session_id, payload)
        return self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _memory(self, session_id: str, payload: dict[str, Any]) -> None:
        """Memory view/delete runs through the Steward and answers as plain JSON (no chat turn)."""
        turn = Turn(
            session_id=session_id,
            ui_action={
                "action": str(payload.get("action") or "view"),
                "key": payload.get("key"),
                "value": payload.get("value"),
            },
        )
        try:
            result = asyncio.run(self.app.runtime.run_turn(turn, lambda item: None))
        except RuntimeError as exc:
            return self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return self._send_json(
            HTTPStatus.OK,
            {"text": result.get("text", ""), "view": (result.get("memory") or {}).get("view") or {}},
        )

    # -- handlers --------------------------------------------------------

    def _start(self, turn: Turn) -> None:
        try:
            request_id = self.app.start_turn(turn)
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
            pass
        finally:
            self.app.release(request_id)


def make_server(host: str, port: int, runtime: ConsoleRuntime | None = None) -> ThreadingHTTPServer:
    app = ConsoleApp(runtime or ConsoleRuntime())
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer((host, port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Steward local console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--open", action="store_true", help="open the browser after starting")
    parser.add_argument("--no-model-log", action="store_true", help="do not record prompts/responses")
    args = parser.parse_args(argv)

    if not ensure_api_key():
        print("警告：没有找到 TOKENLINK_API_KEY（.env 或环境变量），模型调用会失败。")

    server = make_server(args.host, args.port, ConsoleRuntime(record_models=not args.no_model_log))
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
