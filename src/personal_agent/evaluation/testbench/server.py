"""Local-only testbench web UI + JSON API (stdlib http.server, no extra dependencies)."""

import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import ValidationError

from personal_agent.evaluation.testbench.audit import audit_view, repair_dataset
from personal_agent.evaluation.testbench.chat import ChatError, ChatManager
from personal_agent.evaluation.testbench.dataset import (
    import_xlsx,
    list_datasets,
    load_cases,
    media_path,
    resolve_dataset,
)
from personal_agent.evaluation.testbench.gates import build_rsi_brief, compare_runs
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager

STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/rsi.js": ("rsi.js", "text/javascript; charset=utf-8"),
    "/static/rsi.css": ("rsi.css", "text/css; charset=utf-8"),
    "/static/admin.js": ("admin.js", "text/javascript; charset=utf-8"),
    "/static/admin.css": ("admin.css", "text/css; charset=utf-8"),
}
MAX_BODY = 1024 * 1024
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
# State-changing routes (versions, code candidates, real profile/memory, user conversations)
SENSITIVE = ("/api/versions", "/api/candidates", "/api/optimizer", "/api/state", "/api/conversations",
             "/api/user-batches", "/api/datasets/repair", "/api/admin", "/api/restart", "/api/workspace")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; "
    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def make_handler(
    manager: RunManager, port: int, chat_manager: ChatManager | None = None, extension=None,
    *, enable_chat: bool = True, restart=None,
):
    """``extension`` (injected by the cli composition root) serves version center, Optimizer,
    user conversations and memory/profile routes: ``get(route, query)`` / ``post(route, body)``
    return a payload, or ``None`` when the route is not theirs."""
    repo = manager.repo
    chat = (chat_manager or ChatManager(repo)) if enable_chat else None
    allowed_hosts = {f"{h}:{port}" for h in ("127.0.0.1", "localhost", "[::1]")}

    class Handler(BaseHTTPRequestHandler):
        server_version = "Testbench/1.0"

        def log_message(self, format, *args):
            return

        # ------------------------------------------------------------ helpers
        def _headers(self, status: int, content_type: str, length: int) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            for key, value in SECURITY_HEADERS.items():
                self.send_header(key, value)
            self.end_headers()

        def _json(self, payload, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self._headers(status, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def _check_host(self) -> None:
            if self.headers.get("Host", "") not in allowed_hosts:
                raise ApiError(HTTPStatus.FORBIDDEN, "仅允许本机访问")

        def _body(self) -> dict:
            if self.headers.get("X-Testbench") != "1":
                raise ApiError(HTTPStatus.FORBIDDEN, "缺少测试台请求头")
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "需要 JSON 请求")
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0:
                raise ApiError(HTTPStatus.BAD_REQUEST, "请求长度无效")
            limit = 40000 if self.path.startswith("/api/chat/") else MAX_BODY
            if length > limit:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求过大")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, "请求体必须是对象")
            return data

        def _dispatch(self, method: str) -> None:
            try:
                self._check_host()
                url = urlsplit(self.path)
                route = unquote(url.path)
                if (route.startswith("/api/chat/") or (method == "POST" and route.startswith(SENSITIVE))) \
                        and self.headers.get("Origin") != ("http://" + self.headers.get("Host", "")):
                    raise ApiError(HTTPStatus.FORBIDDEN, "仅接受本页面的同源请求")
                if method == "GET":
                    self._get(route, parse_qs(url.query))
                else:
                    self._post(route, self._body())
            except (ApiError, ChatError) as exc:
                self._json({"error": exc.message}, exc.status)
            except (ValueError, ValidationError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "参数不合法"
                if isinstance(exc, ValidationError):
                    message = "参数不合法：" + "; ".join(
                        ".".join(str(p) for p in e["loc"]) for e in exc.errors()[:5]
                    )
                self._json({"error": message[:300]}, HTTPStatus.BAD_REQUEST)
            except Exception:  # noqa: BLE001 - never leak internals to the browser
                self._json({"error": "服务器内部错误"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        # ------------------------------------------------------------ routes
        def _get(self, route: str, query: dict) -> None:
            if route in STATIC_FILES:
                name, content_type = STATIC_FILES[route]
                body = (STATIC_DIR / name).read_bytes()
                self._headers(200, content_type, len(body))
                self.wfile.write(body)
                return
            if route.startswith("/media/"):
                path = media_path(repo, route.removeprefix("/media/"))
                if path is None:
                    raise ApiError(HTTPStatus.NOT_FOUND, "图片不存在")
                body = path.read_bytes()
                kind = "image/png" if path.suffix == ".png" else "image/jpeg"
                if path.suffix == ".webp":
                    kind = "image/webp"
                self._headers(200, kind, len(body))
                self.wfile.write(body)
                return
            if route == "/api/status":
                _judge, info = manager.judge_factory()
                status = {
                    "agent_key": bool(os.environ.get("TOKENLINK_hy4_flash_API_KEY")),
                    "steward_key": bool(os.environ.get("TOKENLINK_API_KEY")),
                    "judge": info,
                    "repo": str(repo),
                    "steward_enabled": manager.steward_factory is not None,
                    "extension": extension is not None,
                }
                if extension is not None:
                    status |= extension.status()
                self._json(status)
                return
            if route == "/api/datasets":
                self._json([d.model_dump() for d in list_datasets(repo)])
                return
            if m := re.fullmatch(r"/api/datasets/([A-Za-z0-9_\-]+)/audit", route):
                view = audit_view(repo, m.group(1))
                if view is None:
                    raise ApiError(HTTPStatus.NOT_FOUND, "该数据集没有审计清单（未经过 P0 审计修复）")
                self._json(view)
                return
            if m := re.fullmatch(r"/api/datasets/([A-Za-z0-9_\-]+)/facets", route):
                cases = load_cases(resolve_dataset(repo, m.group(1)))
                facets: dict[str, dict] = {"abilities": {}, "types": {}}
                for case in cases:
                    facets["abilities"][case.ability] = facets["abilities"].get(case.ability, 0) + 1
                    kind = case.case_type or "未分类"
                    facets["types"][kind] = facets["types"].get(kind, 0) + 1
                self._json(facets)
                return
            if route == "/api/runs":
                self._json(manager.list_runs())
                return
            if m := re.fullmatch(r"/api/runs/([\w\-]+)", route):
                self._json(manager.get_run(m.group(1)))
                return
            if m := re.fullmatch(r"/api/runs/([\w\-]+)/cases/([\w\-]+)", route):
                self._json(manager.get_case(m.group(1), m.group(2)))
                return
            if m := re.fullmatch(r"/api/runs/([\w\-]+)/verifier-summary", route):
                self._json(manager.load_verifier_summary(m.group(1)) or {})
                return
            if extension is not None:
                payload = extension.get(route, query)
                if payload is not None:
                    self._json(payload)
                    return
            raise ApiError(HTTPStatus.NOT_FOUND, "未找到")

        def _post(self, route: str, body: dict) -> None:
            if chat is None and route.startswith("/api/chat/"):
                raise ApiError(HTTPStatus.NOT_FOUND, "聊天未开放")
            if route == "/api/chat/identities":
                if body:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "身份目录不接受查询参数")
                self._json(chat.identities())
                return
            if route == "/api/chat/demo-data":
                self._json(chat.preview_demo(body))
                return
            if route == "/api/chat/create":
                self._json(chat.create(body), HTTPStatus.CREATED)
                return
            if route in {"/api/chat/message", "/api/chat/clear"}:
                token = self.headers.get("X-Chat-Session", "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", token):
                    raise ApiError(HTTPStatus.FORBIDDEN, "缺少有效聊天会话凭据")
                self._json(chat.clear(token) if route.endswith("/clear") else chat.turn(token, body))
                return
            if route == "/api/restart":
                if restart is None:
                    raise ApiError(HTTPStatus.NOT_FOUND, "当前入口不支持重启服务")
                self._json(restart(body))
                return
            if route == "/api/runs":
                run_id = manager.start(RunConfig.model_validate(body))
                self._json({"run_id": run_id}, HTTPStatus.CREATED)
                return
            if m := re.fullmatch(r"/api/runs/([\w\-]+)/cancel", route):
                self._json({"cancelled": manager.cancel(m.group(1))})
                return
            if m := re.fullmatch(r"/api/runs/([\w\-]+)/cases/([\w\-]+)/supplement", route):
                self._json(manager.supplement(m.group(1), m.group(2), body), HTTPStatus.ACCEPTED)
                return
            if m := re.fullmatch(r"/api/runs/([\w\-]+)/verifier-summary", route):
                batch_id = body.get("batch_id")
                if batch_id is not None and not isinstance(batch_id, str):
                    raise ValueError("非法批次 ID")
                self._json(manager.verifier_summary(m.group(1), narrative=bool(body.get("narrative")), batch_id=batch_id))
                return
            if route == "/api/datasets/repair":
                report = repair_dataset(repo, str(body.get("source", "")), str(body.get("target", "")),
                                        dry_run=bool(body.get("dry_run", True)))
                report.pop("id_map", None)
                self._json(report, HTTPStatus.OK if report.get("dry_run") else HTTPStatus.CREATED)
                return
            if route == "/api/datasets/import":
                xlsx = Path(str(body.get("xlsx_path", ""))).expanduser()
                media = body.get("media_zip")
                media_zip = Path(str(media)).expanduser() if media else None
                if xlsx.suffix.lower() != ".xlsx" or not xlsx.is_file():
                    raise ValueError("请提供存在的 .xlsx 文件路径")
                if media_zip and (media_zip.suffix.lower() != ".zip" or not media_zip.is_file()):
                    raise ValueError("图片包必须是存在的 .zip 文件")
                info = import_xlsx(xlsx, repo, name=str(body.get("name", "")), media_zip=media_zip)
                self._json(info.model_dump(), HTTPStatus.CREATED)
                return
            if route == "/api/compare":
                self._json(
                    compare_runs(manager, str(body.get("baseline")), str(body.get("candidate")))
                )
                return
            if route == "/api/rsi/brief":
                self._json(build_rsi_brief(manager, str(body.get("run_id"))))
                return
            if extension is not None:
                payload = extension.post(route, body)
                if payload is not None:
                    self._json(payload)
                    return
            raise ApiError(HTTPStatus.NOT_FOUND, "未找到")

    return Handler


def serve(manager: RunManager, host: str = "127.0.0.1", port: int = 8765, extension=None,
          restart=None) -> None:
    if host not in LOOPBACK:
        raise ValueError("测试台只允许绑定本机回环地址")
    server = ThreadingHTTPServer((host, port), make_handler(
        manager, port, extension=extension, enable_chat=False, restart=restart))
    print(f"测试台已启动：http://127.0.0.1:{port}  （Ctrl+C 退出）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if extension is not None:
            extension.close()
        server.server_close()
