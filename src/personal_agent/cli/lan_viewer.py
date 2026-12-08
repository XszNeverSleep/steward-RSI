"""LAN testbench and login-only public training summaries behind an HTTPS proxy."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import threading
from collections import Counter
from http import HTTPStatus as HTTP
from http.server import BaseHTTPRequestHandler
from ipaddress import IPv4Address, IPv4Network, ip_address
from pathlib import Path
from time import monotonic
from typing import cast

from pydantic import ValidationError

from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.cli.account_console import KEY_ENV
from personal_agent.cli.account_reviews import AccountReviews
from personal_agent.cli.accounts import Account, Accounts
from personal_agent.cli.lan_security import (
    PRIVATE_NETWORKS,
    LanRequestPolicy,
    LanTransport,
    lan_binding,
    tls_context,
)
from personal_agent.cli.lan_viewer_data import SharedRun
from personal_agent.cli.testbench_wiring import steward_adapter
from personal_agent.cli.wiring import ensure_api_key
from personal_agent.evaluation.testbench.dataset import load_cases, resolve_dataset, verify_dataset
from personal_agent.evaluation.testbench.models import load_env_file
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager, summarize
from personal_agent.runtime.storage.encrypted import decode_key

RUN_ID = r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}"
RUN_ROUTE = re.compile(rf"/api/runs/({RUN_ID})(?:/(verifier-summary)|/cases/([A-Za-z0-9_-]{{1,100}}))?")
CANCEL_ROUTE = re.compile(rf"/api/runs/({RUN_ID})/cancel")
ROOT = Path(__file__).resolve().parents[3]
STATIC = Path(__file__).parent.parent / "evaluation" / "testbench" / "static"
ASSETS = {f"/static/{name}.{ext}": (f"{name}.{ext}", mime)
          for name in ("app", "rsi") for ext, mime in (("css", "text/css"), ("js", "text/javascript"))}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# The admin page is the full local UI (served by the 8765 engine); it needs inline-free
# data: images and same-origin assets, matching the local testbench's own policy.
PROXY_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
             "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
COOKIE = "__Host-steward_site"
PUBLIC_COOKIE = COOKIE
COOKIE_AGE = 12 * 60 * 60
PUBLIC_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>登录 · 大内总管测试台</title>
  <link rel="stylesheet" href="/static/app.css">
  <script src="/static/viewer-login.js" defer></script>
</head>
<body class="viewer-login">
  <main class="viewer-login-card">
    <h1>大内总管 · 测试台</h1>
    <p>请使用已有的用户名和密码登录。</p>
    <form id="viewer-login" method="post">
      <label for="username">用户名</label>
      <input id="username" autocomplete="username" maxlength="64" required>
      <label for="password">密码</label>
      <input id="password" type="password" autocomplete="current-password" maxlength="256" required>
      <button class="btn primary" type="submit" disabled>登录</button>
      <p id="login-status" role="status"></p>
    </form>
    <noscript>请启用 JavaScript 后再登录。</noscript>
  </main>
</body>
</html>
""".encode()
# The proxied full UI is the engine's index.html, so PUBLIC_VIEWER is false and app.js does
# not insert the console link itself. Give admin sessions a way home and a way to log out.
PROXY_LINKS = ('<a href="/" class="btn ghost" id="lan-console-home">控制台</a>'
               '<a href="/__logout" class="btn ghost" id="lan-admin-logout">退出管理员</a>').encode()


class ViewerTransport(LanTransport):
    def __init__(self, host, port, handler, *, networks: tuple[IPv4Network, ...], context=None):
        self.allowed_networks = networks
        super().__init__(host, port, handler, network=networks[0], context=context)

    def verify_request(self, request, client_address):
        return True

    def allowed_client(self, address: str) -> bool:
        return any(IPv4Address(address) in network for network in self.allowed_networks)


def unified_review_bridge(data_path: Path):
    from dotenv import dotenv_values

    raw_key = os.getenv(KEY_ENV)
    if raw_key is None:
        env_file = ROOT / ".env.personal-console"
        if env_file.is_symlink() or (env_file.exists() and env_file.stat().st_mode & 0o077):
            raise ValueError("个人控制台的环境文件不能是链接，且须只允许文件所有者访问")
        if env_file.is_file():
            raw_key = dotenv_values(env_file, interpolate=False).get(KEY_ENV)
    if not raw_key or len(key := decode_key(raw_key)) != 32:
        raise ValueError(f"请在环境中设置 {KEY_ENV}（32 字节随机密钥的 base64 编码）")
    reviews = AccountReviews(SQLiteHealthStore(data_path, key))
    return reviews.get


class LoginThrottle:
    """Per-address throttle for credential checks; bounded to avoid unbounded memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts: dict[str, tuple[int, float]] = {}

    def allow(self, address: str) -> bool:
        with self._lock:
            now = monotonic()
            self._attempts = {key: value for key, value in self._attempts.items() if value[1] > now}
            if address not in self._attempts and len(self._attempts) >= 256:
                return False
            count, until = self._attempts.get(address, (0, now + 300))
            if count >= 10:
                return False
            self._attempts[address] = (count + 1, until)
            return True


class PublicViewerTransport(ViewerTransport):
    def __init__(self, port, handler, *, hostname: str):
        if len(hostname) > 253 or not PUBLIC_HOST.fullmatch(hostname):
            raise ValueError("公网入口须指定 HTTPS 域名，不含协议、路径及端口")
        super().__init__("127.0.0.1", port, handler, networks=(IPv4Network("127.0.0.1/32"),))
        self.authority = hostname
        self.scheme = "https"


def viewer_handler(selected: list[str], *, repo: Path = ROOT, manager: RunManager | None = None,
                   accounts: Accounts | None = None, backend: tuple[str, int] = ("127.0.0.1", 8765),
                   public: bool = False, review_bridge=None):
    if public and (accounts is None or manager is not None or review_bridge is None):
        raise ValueError("网站入口必须启用登录和本人评测结果服务；仅管理员可代理本机测试台引擎")
    cookie_name = PUBLIC_COOKIE if public else COOKIE
    if (not selected and manager is None) or any(not re.fullmatch(RUN_ID, run_id) for run_id in selected):
        raise ValueError("请指定有效的共享运行 ID")
    check = verify_dataset(repo, "cases_v4", acceptance=True)
    if not (check["audited"] and check["frozen"]):
        raise ValueError("只允许分享经过审计冻结的训练集")
    cases = {case.case_id: case.model_dump() for case in load_cases(resolve_dataset(repo, "cases_v4"))
             if case.split == "train" and case.access == "optimizer_visible"}
    runs_root = repo / "artifacts" / "testbench" / "runs"
    runs = {rid: SharedRun(runs_root / rid, cases, check["sha256"]) for rid in selected}
    operations = threading.Lock()
    throttle = LoginThrottle()
    backend_host, backend_port = backend
    backend_authority = f"{backend_host}:{backend_port}"
    if not cases:
        raise ValueError("没有可共享的训练用例")
    abilities = Counter(c["ability"] for c in cases.values())
    types = Counter(c["case_type"] for c in cases.values() if c["case_type"])
    if manager is not None:
        runs.update({p.name: SharedRun(p, cases, check["sha256"]) for p in manager.root.iterdir()
                     if re.fullmatch(RUN_ID, p.name) and p.is_dir() and not p.is_symlink() and p.name not in runs})
    page_flags = '<body data-viewer="true" data-lan-operations="true">' if manager is not None else '<body data-viewer="true">'
    if public:
        page_flags = '<body data-viewer="true" data-public-viewer="true">'
    page = (STATIC / "index.html").read_text(encoding="utf-8").replace("<body>", page_flags, 1)
    page = page.replace('  <script src="/static/chat.js"></script>\n', '').replace(
        '  <link rel="stylesheet" href="/static/chat.css">\n', '')
    page = re.sub(r'  <section id="chat-panel".*?</section>\n', '', page, flags=re.DOTALL)
    if public:
        page = page.replace('  <script src="/static/admin.js"></script>\n', '').replace(
            '  <link rel="stylesheet" href="/static/admin.css">\n', '')
    page = page.encode()
    auth_slots = threading.BoundedSemaphore(2)

    class Viewer(LanRequestPolicy, BaseHTTPRequestHandler):
        browser_cookie: str | None = None
        token: str = ""
        account: Account | None = None

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if cast(ViewerTransport, self.server).allowed_client(self.client_address[0]):
                if public and self.headers.get_all("X-Forwarded-Proto", []) != ["https"]:
                    if self.command == "GET" and self.headers.get_all("X-Forwarded-Proto", []) == ["http"]:
                        self.send_response(HTTP.PERMANENT_REDIRECT)
                        self.send_header("Location", f"https://{self.server.authority}{self.path}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self.send_error(HTTP.FORBIDDEN)
                    return False
                return True
            self._body(
                "text/plain",
                "连接已到达测试台，但当前设备的网段未开放。即使 Wi-Fi 名称相同，设备也可能在不同网段。请联系分享人。".encode(),
                HTTP.FORBIDDEN,
            )
            return False

        # ------------------------------------------------------------ framing
        def end_headers(self):
            if self.browser_cookie is not None:
                age = COOKIE_AGE if self.browser_cookie else 0
                self.send_header("Set-Cookie", f"{cookie_name}={self.browser_cookie}; Path=/; Max-Age={age}; "
                                 "Secure; HttpOnly; SameSite=Strict")
                self.browser_cookie = None
            if public:
                self.send_header("Strict-Transport-Security", "max-age=86400")
                self.send_header("X-Robots-Tag", "noindex, nofollow")
            super().end_headers()

        def _raw(self, mime, content, status=HTTP.OK, *, csp=CSP):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Content-Security-Policy", csp)
            self.end_headers()
            self.wfile.write(content)

        def _body(self, mime, content, status=HTTP.OK):
            self._raw(mime + "; charset=utf-8", content, status)

        def _json(self, result, status=HTTP.OK):
            self._body("application/json", json.dumps(result, ensure_ascii=False, allow_nan=False).encode(), status)

        # ------------------------------------------------------------ identity
        def _identity(self):
            cookies = ";".join(self.headers.get_all("Cookie", []))
            options = re.findall(rf"(?:^|;)\s*{cookie_name}=([A-Za-z0-9_-]{{43}})(?=;|$)", cookies)
            self.token = options[0] if len(options) == 1 else ""
            self.account = accounts.session(self.token) if (accounts and self.token) else None
            return self.account

        @property
        def _is_admin(self) -> bool:
            return self.account is not None and self.account.admin

        def _logout_redirect(self):
            if accounts and self.token:
                accounts.revoke(self.token)
            self.browser_cookie = ""
            self.send_response(HTTP.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _auth(self, *, register: bool):
            if accounts is None or (public and register):
                return self._json({"error": "此入口未开放该操作"}, HTTP.NOT_FOUND)
            client = self.client_address[0]
            if public:
                forwarded = self.headers.get_all("CF-Connecting-IP", [])
                if len(forwarded) == 1:
                    try:
                        client = str(ip_address(forwarded[0].split("%", 1)[0]))
                    except ValueError:
                        pass
            if not throttle.allow(client):
                return self._json({"error": "请求过多，请稍后再试"}, HTTP.TOO_MANY_REQUESTS)
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, RecursionError):
                return self._json({"error": "请求体格式无效"}, HTTP.BAD_REQUEST)
            if not isinstance(payload, dict):
                return self._json({"error": "请求体格式无效"}, HTTP.BAD_REQUEST)
            username = payload.get("username") or ""
            password = payload.get("password") or ""
            if register:
                try:
                    account = accounts.register(username, password, payload.get("invite") or "",
                                                scope="testbench")
                except ValueError:
                    return self._json({"error": "注册未完成：请核对用户名、密码和邀请码"}, HTTP.BAD_REQUEST)
            else:
                if public and not auth_slots.acquire(blocking=False):
                    return self._json({"error": "登录繁忙，请稍后再试"}, HTTP.TOO_MANY_REQUESTS)
                try:
                    account = accounts.authenticate(username, password)
                finally:
                    if public:
                        auth_slots.release()
                if account is None:
                    return self._json({"error": "用户名或密码不正确"}, HTTP.UNAUTHORIZED)
            if self._identity() is not None:
                accounts.revoke(self.token)
            self.browser_cookie = accounts.issue_session(account)
            return self._json({"username": account.username, "admin": account.admin})

        # ------------------------------------------------------------ admin gateway
        def _proxy(self, method: str):
            body = b""
            if method == "POST":
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            headers = {"Host": backend_authority, "Accept": self.headers.get("Accept", "*/*"),
                       "Accept-Encoding": "identity", "X-Testbench": "1",
                       "Origin": f"http://{backend_authority}"}
            if (ctype := self.headers.get("Content-Type")):
                headers["Content-Type"] = ctype
            if (chat_session := self.headers.get("X-Chat-Session")):
                headers["X-Chat-Session"] = chat_session
            if method == "POST":
                headers["Content-Length"] = str(len(body))
            conn = http.client.HTTPConnection(backend_host, backend_port, timeout=180)
            try:
                conn.request(method, self.path, body=body if method == "POST" else None, headers=headers)
                response = conn.getresponse()
                data = response.read()
                status, mime = response.status, response.getheader("Content-Type", "application/octet-stream")
            except OSError:
                return self._json({"error": f"本机测试台引擎（127.0.0.1:{backend_port}）未运行，无法提供管理员全功能"},
                                  HTTP.BAD_GATEWAY)
            finally:
                conn.close()
            if "text/html" in mime:
                nav = b'<nav class="top-actions">'
                data = (data.replace(nav, nav + PROXY_LINKS, 1) if nav in data
                        else data.replace(b"</body>", PROXY_LINKS + b"</body>", 1))
            self._raw(mime, data, HTTP(status), csp=PROXY_CSP)

        # ------------------------------------------------------------ dispatch
        def do_GET(self):
            try:
                self._identity()
                if self.path == "/__logout":
                    return self._logout_redirect()
                if public:
                    if self.path == "/static/viewer-login.js":
                        return self._body("text/javascript", (STATIC / "viewer-login.js").read_bytes())
                    if self.account is None:
                        if self.path == "/":
                            return self._raw("text/html; charset=utf-8", LOGIN_PAGE)
                        if self.path != "/static/app.css":
                            return self._json({"error": "请先登录"}, HTTP.UNAUTHORIZED)
                if self.path == "/api/viewer/me":
                    return self._member_identity()
                if public and (match := re.fullmatch(r"/api/account/reviews/(r-[0-9a-f]{16})", self.path)):
                    entry = review_bridge(self.account.id, match[1]) if self.account else None
                    if entry is None:
                        return self._json({"error": "请先登录或检查评测记录"}, HTTP.NOT_FOUND)
                    return self._json({"review": entry})
                if self._is_admin:
                    return self._proxy("GET")
                if self.path == "/":
                    self._raw("text/html; charset=utf-8", page)
                elif self.path in ASSETS:
                    name, mime = ASSETS[self.path]
                    self._body(mime, (STATIC / name).read_bytes())
                elif manager is not None and self.path == "/api/datasets":
                    self._json([{"name": "cases_v4", "total": len(cases), "by_split": {"train": len(cases)},
                                 "audited": True, "frozen": True}])
                elif manager is not None and self.path == "/api/datasets/cases_v4/facets":
                    self._json({"abilities": abilities, "types": types})
                elif self.path == "/api/runs":
                    self._run_list()
                elif ((match := RUN_ROUTE.fullmatch(self.path)) and (run := runs.get(match[1]))
                      and not (public and (match[2] or match[3]))):
                    self._run_detail(run, match)
                else:
                    self._json({"error": "此入口不开放该操作"}, HTTP.NOT_FOUND)
            except (BrokenPipeError, ConnectionResetError):
                return
            except (OSError, TypeError, AttributeError, KeyError, ValueError, RecursionError):
                self._json({"error": "暂时无法读取共享评测，请刷新重试"}, HTTP.SERVICE_UNAVAILABLE)

        def _member_identity(self):
            if self.account is None:
                self._json({"role": "anonymous", "operations": manager is not None})
            else:
                self._json({"role": "admin" if self.account.admin else "member",
                            "username": self.account.username, "operations": manager is not None})

        def _run_list(self):
            with operations:
                snapshot = [runs[rid] for rid in sorted(runs, reverse=True)]
            entries = []
            for run in snapshot:
                with run.lock:
                    if manifest := self._manifest(run):
                        run.update()
                        summary = summarize(run.rows(), manifest["planned"])
                        entries.append({"run_id": manifest["run_id"], "state": manifest["state"],
                                        "dataset": "cases_v4", "split": "train", "agent": "steward",
                                        "origin": manifest["config"]["origin"],
                                        **{k: summary[k] for k in ("planned", "done", "pass_rate", "pending_input")}})
            self._json(entries)

        def _run_detail(self, run, match):
            status = HTTP.OK
            with run.lock:
                manifest = self._manifest(run)
                if not manifest:
                    data = None
                else:
                    run.update()
                    if public:
                        summary = summarize(run.rows(), manifest["planned"])
                        keys = ("planned", "done", "counted", "verdicts", "pass_clarify", "pass_answer",
                                "revised", "pass_rate", "safety", "timr", "tool_calls", "latency_ms", "tokens")
                        data = {"manifest": manifest, "summary": {key: summary[key] for key in keys},
                                "rows": [], "running": []}
                    elif match[2] and manifest["state"] == "running":
                        status, data = HTTP.CONFLICT, {"error": "运行尚未结束，完成后可查看批次总结"}
                    elif match[2]:
                        data = run.verifier_summary()
                    elif match[3]:
                        data = run.case(match[3])
                    else:
                        data = run.detail(manifest)
            if data is None:
                self._json({"error": "没有可共享的记录"}, HTTP.NOT_FOUND)
            else:
                self._json(data, status)

        def _manifest(self, run):
            manifest = run.manifest()
            if manifest and manager is not None and run.path.parent == manager.root:
                active = manager.active.get(run.path.name)
                if manifest["state"] == "running" and active is None:
                    manifest = run.manifest() or manifest
                    if manifest["state"] == "running":
                        manifest["state"] = "interrupted"
                manifest["can_cancel"] = manifest["state"] == "running" and active is not None and not active.cancelled
            return manifest

        def do_POST(self):
            try:
                self._identity()
                if self.path == "/api/account/login":
                    return self._auth(register=False)
                if self.path == "/api/account/register":
                    return self._auth(register=True)
                if self.path == "/api/account/logout":
                    if accounts and self.token:
                        accounts.revoke(self.token)
                    self.browser_cookie = ""
                    return self._json({"ok": True})
                if public and not self._is_admin:
                    status = HTTP.UNAUTHORIZED if self.account is None else HTTP.METHOD_NOT_ALLOWED
                    return self._json({"error": "请先登录" if self.account is None else "仅管理员可操作测试台"}, status)
                if self._is_admin:
                    return self._proxy("POST")
                if manager is None:
                    return self._json({"error": "共享入口未开启评测，请联系管理员"}, HTTP.METHOD_NOT_ALLOWED)
                if self.headers.get_all("X-Testbench", []) != ["1"]:
                    return self._json({"error": "缺少测试台请求头"}, HTTP.FORBIDDEN)
                if self.path == "/api/runs":
                    config = RunConfig.model_validate_json(self.rfile.read(int(self.headers["Content-Length"])))
                    with operations:
                        run_id, status, error = self._start_run(manager, config)
                        if run_id:
                            runs[run_id] = SharedRun(manager.root / run_id, cases, check["sha256"])
                    return self._json({"run_id": run_id} if run_id else {"error": error}, status)
                if match := CANCEL_ROUTE.fullmatch(self.path):
                    run_id = match[1]
                    with operations:
                        run = runs.get(run_id)
                        if run is None or run.path.parent != manager.root:
                            return self._json({"error": "此运行不属于共享操作台"}, HTTP.NOT_FOUND)
                        cancelled = manager.cancel(run_id)
                    if not cancelled:
                        return self._json({"error": "此运行已经停止"}, HTTP.CONFLICT)
                    return self._json({"cancelled": True})
                return self._json({"error": "共享入口不开放此操作"}, HTTP.NOT_FOUND)
            except (BrokenPipeError, ConnectionResetError):
                return
            except ValidationError:
                return self._json({"error": "评测配置无效"}, HTTP.BAD_REQUEST)
            except ValueError:
                return self._json({"error": "没有可运行的用例，或冻结数据集已改变"}, HTTP.BAD_REQUEST)
            except OSError:
                return self._json({"error": "暂时无法操作评测"}, HTTP.SERVICE_UNAVAILABLE)

        def _start_run(self, manager: RunManager, config: RunConfig) -> tuple[str | None, HTTP, str | None]:
            # Members share the local run parameters (no extra count/concurrency/single-task caps),
            # but stay inside the desensitised training projection for isolation.
            if ((config.dataset, config.split, config.agent, config.phase) != ("cases_v4", "train", "steward", "train")
                or config.version_id not in {"", "workspace"} or config.media_mode != "simulated"
                or not set(config.case_ids) <= cases.keys() or not set(config.abilities) <= abilities.keys()
                or not set(config.case_types) <= types.keys()):
                return None, HTTP.BAD_REQUEST, "共享入口只允许指定训练集、当前工作区和文本模拟图片"
            if (not (current := verify_dataset(repo, "cases_v4", acceptance=True))["frozen"]
                or current["sha256"] != check["sha256"]):
                return None, HTTP.CONFLICT, "冻结数据集已改变，请联系管理员"
            chosen = [cid for cid, case in cases.items()
                      if (not config.case_ids or cid in config.case_ids)
                      and (not config.abilities or case["ability"] in config.abilities)
                      and (not config.case_types or any(case["case_type"].startswith(t) for t in config.case_types))]
            config.case_ids = chosen[:config.limit] if config.limit else chosen
            if not config.case_ids:
                return None, HTTP.BAD_REQUEST, "筛选后没有可运行的共享用例"
            config.limit = len(config.case_ids)
            return manager.start(config), HTTP.CREATED, None

    return Viewer


def main(argv=None):
    parser = argparse.ArgumentParser(description="启动局域网测试台或公网登录摘要入口")
    parser.add_argument("--host", help="局域网监听地址")
    parser.add_argument("--subnet", help="本机所在私有网段")
    parser.add_argument("--allow-subnet", action="append", default=[], help="额外允许的已确认私有网段，可重复指定")
    parser.add_argument("--public-host", help="公网 HTTPS 域名；Cloudflare 隧道转发至 127.0.0.1:8895，保留 Host")
    parser.add_argument("--port", type=int, help="监听端口（局域网默认 8885，公网源站默认 8895）")
    parser.add_argument("--backend-port", type=int, help="本机测试台引擎端口，默认 8765（仅局域网）")
    parser.add_argument("--run", action="append", default=[], help="允许查看的本机训练运行 ID，可重复指定")
    parser.add_argument("--enable-runs", action="store_true", help="允许网段内发起和取消隔离训练评测")
    args = parser.parse_args(argv)
    public = args.public_host is not None
    port = args.port if args.port is not None else (8895 if public else 8885)
    backend_port = args.backend_port if args.backend_port is not None else 8765
    account_path = ROOT / "artifacts" / "personal-console" / "accounts.sqlite3"
    try:
        if not 1024 <= port <= 65535 or not 1 <= backend_port <= 65535:
            raise ValueError("端口须在有效范围内")
        if public:
            if any((args.host, args.subnet, args.allow_subnet, args.enable_runs)) or args.backend_port is not None:
                parser.error("--public-host 不能与局域网选项、--enable-runs 或 --backend-port 同用")
            if not account_path.is_file():
                raise ValueError("未找到现有账号库，请先在局域网创建账号")
            accounts = Accounts(account_path, session_scope="site")
            review_data = ROOT / "artifacts" / "personal-console" / "data.sqlite3"
            bridge = unified_review_bridge(review_data) if review_data.is_file() else None
            if bridge is None:
                raise ValueError("未找到已配置的个人评测数据；请先配置网站加密存储")
            handler = viewer_handler(args.run, accounts=accounts, public=True, review_bridge=bridge)
            with PublicViewerTransport(port, handler, hostname=args.public_host) as server:
                print(f"统一网站源站已监听 127.0.0.1:{server.server_port}，预期地址 https://{server.authority}/", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0
        if not args.host or not args.subnet:
            parser.error("局域网模式必须指定 --host 和 --subnet")
        address, network = lan_binding(args.host, args.subnet)
        extra = tuple(IPv4Network(value) for value in args.allow_subnet)
        if any(not any(isinstance(private, IPv4Network) and item.subnet_of(private) for private in PRIVATE_NETWORKS)
               for item in extra):
            raise ValueError("额外允许的网段必须是私有 IPv4 网段")
        root = ROOT / "artifacts" / "lan-viewer"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink():
            raise ValueError("共享测试台数据目录不能是符号链接")
        accounts = Accounts(account_path, session_scope="site")
        manager = None
        if args.enable_runs:
            load_env_file(ROOT / ".env")
            if not ensure_api_key():
                raise ValueError("本机未配置评测所需的模型密钥")
            # Same shared public quote cache as the other entries (see cli/lan.py).
            os.environ["PA_MARKET_CACHE_DIR"] = str(ROOT / "artifacts" / "market_cache")
            manager = RunManager(ROOT, runs_root=root / "runs", steward_factory=lambda config: steward_adapter(
                thinking_enabled=config.thinking_enabled, media_mode=config.media_mode,
                dataset=config.dataset,
            ))
        cert_path = root / "certificate.pem"
        context, fingerprint = tls_context(address, cert_path)
        handler = viewer_handler(args.run, manager=manager, accounts=accounts,
                                 backend=("127.0.0.1", backend_port))
        with ViewerTransport(address, port, handler, networks=(network, *extra), context=context) as server:
            mode = "可发起评测" if args.enable_runs else "只读"
            print(f"局域网共享测试台（{mode}）：https://{server.authority}/", flush=True)
            print(f"管理员登录后经 127.0.0.1:{backend_port} 获得本机全功能", flush=True)
            print(f"公开证书：{cert_path}\nSHA-256：{fingerprint}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    except (OSError, ValueError) as exc:
        mode = "公网登录摘要源站" if public else "局域网测试台"
        parser.exit(1, f"未启动{mode}：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
