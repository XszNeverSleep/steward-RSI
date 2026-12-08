"""Opt-in, authenticated LAN copies of the testbench and Steward console."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
from base64 import b64encode
from collections import Counter
from contextlib import ExitStack
from http import HTTPStatus
from time import monotonic

from personal_agent.cli.console.server import MAX_REQUEST_BYTES, ConsoleApp, Handler
from personal_agent.cli.console.server import STATIC_DIR as CONSOLE_STATIC
from personal_agent.cli.console.session import ConsoleRuntime
from personal_agent.cli.lan_security import (
    PASSWORD_ENV,
    LanRequest,
    LanServer,
    lan_binding,
    tls_context,
)
from personal_agent.cli.testbench_wiring import steward_adapter
from personal_agent.cli.wiring import REPO_ROOT, build_agent_registry, build_models
from personal_agent.evaluation.testbench.adapters import MemoryHealthStore
from personal_agent.evaluation.testbench.dataset import load_cases, resolve_dataset, verify_dataset
from personal_agent.evaluation.testbench.models import load_env_file
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.testbench.server import (
    STATIC_DIR,
    STATIC_FILES,
    ApiError,
    make_handler,
)
from personal_agent.evaluation.testbench.steward_adapter import EphemeralMemoryStore

DATASET = "cases_v4"
RUN = r"/api/runs/(\d{8}-\d{6}-[0-9a-f]{6})"
RUN_READ = re.compile(RUN + r"(?:/cases/[A-Za-z0-9_-]+|/verifier-summary)?")
MAX_CASES = 150
MAX_CASES_PER_LAUNCH = 600
MAX_VISITORS = 24
MAX_TURNS = 30
MAX_TURNS_PER_LAUNCH = 120
COOKIE = "__Host-steward_lan_console"
VISITOR_TTL = 3600


def bench_handler(manager: RunManager, *, dataset: str = DATASET):
    check = verify_dataset(manager.repo, dataset, acceptance=True)
    if not check["frozen"]:
        raise ValueError("共享测试台数据集必须通过审计冻结")
    cases = [case for case in load_cases(resolve_dataset(manager.repo, dataset)) if case.split == "train"]
    if not cases or any(case.acceptance_only for case in cases):
        raise ValueError("共享数据集必须包含训练样本，且训练划分不得包含独立验收样本")
    facets = {"abilities": dict(Counter(c.ability for c in cases)),
              "types": dict(Counter(c.case_type or "未分类" for c in cases))}
    base = make_handler(manager, 0, enable_chat=False)
    start_lock = threading.Lock()
    remaining = MAX_CASES_PER_LAUNCH

    class Bench(LanRequest, base):
        def _check_host(self):
            if self.headers.get("Host") != self.server.authority:
                raise ApiError(HTTPStatus.FORBIDDEN, "非法局域网入口")

        def _get(self, route, query):
            if route == "/":
                html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
                body = (html.replace("<body>", '<body data-lan="true">', 1)
                        .replace('  <script src="/static/chat.js"></script>', "")).encode()
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
            elif route == "/api/status":
                _, judge = manager.judge_factory()
                self._json({"agent_key": bool(os.getenv("TOKENLINK_API_KEY")), "judge": judge,
                            "steward_enabled": True, "lan": True})
            elif route == "/api/datasets":
                self._json([{"name": dataset, "total": len(cases), "by_split": {"train": len(cases)},
                             "audited": True, "frozen": True}])
            elif route == f"/api/datasets/{dataset}/facets":
                self._json(facets)
            elif route == "/api/runs" or RUN_READ.fullmatch(route) or (
                route in STATIC_FILES and route != "/static/chat.js"
            ):
                super()._get(route, query)
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "共享测试台未开放此操作")

        def _post(self, route, body):
            nonlocal remaining
            if route == "/api/runs":
                config = RunConfig.model_validate({"judge_concurrency": 0, **body})
                if (
                    (config.dataset, config.split, config.phase, config.agent) != (dataset, "train", "train", "steward")
                    or config.version_id not in {"", "workspace"}
                    or config.media_mode != "simulated"
                ):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "只允许用当前工作区的 Steward 运行指定训练集（文本模拟图片）")
                config.limit = config.limit or 20
                if config.limit > MAX_CASES or config.concurrency > 2 or config.judge_concurrency:
                    raise ApiError(HTTPStatus.BAD_REQUEST, f"每次最多 {MAX_CASES} 条、Agent 和裁判共用最多 2 个并发槽")
                with start_lock:
                    if manager.active:
                        raise ApiError(HTTPStatus.CONFLICT, "已有共享评测正在运行")
                    if config.limit > remaining:
                        raise ApiError(HTTPStatus.TOO_MANY_REQUESTS, f"本次开放还可启动 {remaining} 条评测")
                    run_id = manager.start(config)
                    remaining -= config.limit
                self._json({"run_id": run_id}, HTTPStatus.CREATED)
            elif match := re.fullmatch(RUN + r"/(cancel|verifier-summary)", route):
                run_id, action = match.groups()
                if action == "cancel":
                    self._json({"cancelled": manager.cancel(run_id)})
                else:
                    with start_lock:
                        self._json(manager.verifier_summary(run_id, narrative=False))
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "共享测试台未开放此操作")

    return Bench


def isolated_runtime() -> ConsoleRuntime:
    owner = f"lan-demo-{secrets.token_hex(12)}"
    store = MemoryHealthStore()
    models = build_models()
    memory = EphemeralMemoryStore(owner=owner)
    registry = build_agent_registry(owner=owner, store=store, memory=memory)
    return ConsoleRuntime(owner=owner, models=models, registry=registry, store=store, persist_traces=False)


def console_handler(runtime_factory=isolated_runtime):
    visitors: dict[str, tuple[ConsoleApp, float]] = {}
    lock = threading.Lock()
    turns: dict[str, int] = {}
    total_turns = 0
    uploads = threading.BoundedSemaphore(2)

    class Console(LanRequest, Handler):
        chat_body_limit = MAX_REQUEST_BYTES
        visitor: str = ""
        issue_cookie = False
        clear_cookie = False

        def _visitor(self, create: bool = False) -> bool:
            cookies = ";".join(self.headers.get_all("Cookie", []))
            supplied = re.findall(rf"(?:^|;)\s*{COOKIE}=([A-Za-z0-9_-]{{43}})(?=;|$)", cookies)
            token = supplied[0] if len(supplied) == 1 else ""
            with lock:
                now = monotonic()
                for key, (app, seen) in list(visitors.items()):
                    if now - seen > VISITOR_TTL and not app.runtime.session("demo").busy:
                        visitors.pop(key)
                        turns.pop(key)
                if token in visitors:
                    self.visitor = token
                    self.app = visitors[token][0]
                    visitors[token] = self.app, now
                elif create and len(visitors) < MAX_VISITORS:
                    self.visitor = secrets.token_urlsafe(32)
                    self.app = ConsoleApp(runtime_factory())
                    visitors[self.visitor] = self.app, now
                    turns[self.visitor] = 0
                    self.issue_cookie = True
                else:
                    return False
            return True

        def end_headers(self):
            if self.issue_cookie or self.clear_cookie:
                value = "" if self.clear_cookie else self.visitor
                age = "; Max-Age=0" if self.clear_cookie else ""
                self.send_header("Set-Cookie", f"{COOKIE}={value}; Path=/; Secure; HttpOnly; SameSite=Strict{age}")
            super().end_headers()

        def do_GET(self):
            path = self.path
            if path in {"/", "/index.html"}:
                if self._visitor(create=True):
                    return self._static()
                return self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "体验会话已满"})
            if not self._visitor():
                return self._send_json(HTTPStatus.FORBIDDEN, {"error": "请从体验控制台首页进入"})
            if path == "/api/health":
                return super().do_GET()
            if re.fullmatch(r"/api/sessions/[A-Za-z0-9_-]+", path):
                return self._send_json(HTTPStatus.OK, self.app.runtime.session("demo").snapshot())
            if re.fullmatch(r"/api/events/[0-9a-f]{12}", path):
                self.connection.settimeout(30)
                return super().do_GET()
            return self._send_json(HTTPStatus.NOT_FOUND, {"error": "未开放此操作"})

        def _read_json(self):
            return super()._read_json() | {"session_id": "demo"}

        def do_POST(self):
            if self.path not in {"/api/chat", "/api/answer", "/api/memory", "/api/reset"}:
                return self._send_json(HTTPStatus.NOT_FOUND, {"error": "未开放此操作"})
            if not self._visitor():
                return self._send_json(HTTPStatus.FORBIDDEN, {"error": "请从体验控制台首页进入"})
            if self.path == "/api/reset":
                with lock:
                    if self.app.runtime.session("demo").busy:
                        return self._send_json(HTTPStatus.CONFLICT, {"error": "请等待当前消息完成"})
                    visitors.pop(self.visitor, None)
                    turns.pop(self.visitor, None)
                    self.clear_cookie = True
                return self._send_json(HTTPStatus.OK, {"ok": True})
            if self.path != "/api/chat":
                return super().do_POST()
            if not uploads.acquire(blocking=False):
                return self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "上传繁忙，请稍后再试"})
            try:
                return super().do_POST()
            finally:
                uploads.release()

        def _start(self, turn):
            nonlocal total_turns
            if len(turn.text) > 4000 or len(json.dumps(turn.answers, ensure_ascii=False)) > 4000:
                return self._send_json(HTTPStatus.BAD_REQUEST, {"error": "每条消息或补充最多 4000 字"})
            with lock:
                if total_turns >= MAX_TURNS_PER_LAUNCH:
                    return self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "本次共享已达体验消息上限"})
                if self.visitor not in turns or turns[self.visitor] >= MAX_TURNS:
                    return self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "本体验会话已达消息上限"})
                if self.app.runtime.session("demo").busy:
                    return self._send_json(HTTPStatus.CONFLICT, {"error": "请等待当前消息完成"})
                if sum(app.runtime.session("demo").busy for app, _ in visitors.values()) >= 2:
                    return self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "体验控制台繁忙，请稍后重试"})
                try:
                    request_id = self.app.start_turn(turn)
                except (RuntimeError, ValueError):
                    return self._send_json(HTTPStatus.CONFLICT, {"error": "暂时无法开始体验"})
                turns[self.visitor] += 1
                total_turns += 1
                request_ids = list(self.app.queues)
                for stale_id in request_ids[:-2]:
                    self.app.release(stale_id)
            return self._send_json(HTTPStatus.ACCEPTED, {"request_id": request_id})

        def _static(self):
            html = (CONSOLE_STATIC / "index.html").read_text(encoding="utf-8").replace(
                "一个入口，安排金融与健康", "局域网体验 · 仅用示例数据，输入会发送给模型，请勿填入真实资料"
            )
            body = html.encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", console_csp(html))
            self.end_headers()
            self.wfile.write(body)

    return Console


def console_csp(page: str) -> str:
    """Hash every inline script in the page (the theme bootstrap and the app script)."""
    hashes = " ".join(
        f"'sha256-{b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"
        for script in re.findall(r"<script>(.*?)</script>", page, flags=re.DOTALL)
    )
    return (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动与本机应用隔离的局域网评测台和体验控制台")
    parser.add_argument("--host", required=True, help="本机局域网 IPv4 地址")
    parser.add_argument("--subnet", required=True, help="允许访问的本地网段，如 192.168.1.0/24")
    parser.add_argument("--testbench-port", type=int, default=8875)
    parser.add_argument("--console-port", type=int, default=8876)
    args = parser.parse_args(argv)
    try:
        address, network = lan_binding(args.host, args.subnet)
        password = os.environ.pop(PASSWORD_ENV, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", password):
            raise ValueError(f"请通过环境变量 {PASSWORD_ENV} 设置随机登录口令")
        for port in (args.testbench_port, args.console_port):
            if not 1024 <= port <= 65535:
                raise ValueError("端口须在 1024–65535 之间")
        if args.testbench_port == args.console_port:
            raise ValueError("两个入口应使用不同端口")
        return serve(address, network, args.testbench_port, args.console_port, password)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"未启动局域网入口：{exc}\n")


def serve(address: ipaddress.IPv4Address, network, bench_port: int, console_port: int, password: str) -> int:
    load_env_file(REPO_ROOT / ".env")
    if not os.getenv("TOKENLINK_API_KEY"):
        raise ValueError("本机未设置评测与体验所需的模型密钥")
    root = REPO_ROOT / "artifacts" / "lan"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The demo data dir has no quote cache of its own; keep F7's live fallback pointed at the
    # shared public cache so an unreachable AKShare still resolves every instrument.
    os.environ["PA_MARKET_CACHE_DIR"] = str(REPO_ROOT / "artifacts" / "market_cache")
    manager = RunManager(REPO_ROOT, runs_root=root / "runs", steward_factory=lambda config: steward_adapter(
        thinking_enabled=config.thinking_enabled, media_mode=config.media_mode,
        dataset=config.dataset,
    ))
    bench = bench_handler(manager)
    with ExitStack() as stack:
        cert_path = root / "certificate.pem"
        context, fingerprint = tls_context(address, cert_path)
        testbench = stack.enter_context(LanServer(address, bench_port, bench, network=network,
                                                  password=password, context=context))
        console = stack.enter_context(LanServer(address, console_port, console_handler(), network=network,
                                                password=password, context=context))
        threading.Thread(target=testbench.serve_forever, daemon=True).start()
        stack.callback(testbench.shutdown)
        print(f"局域网测试台：https://{testbench.authority}/", flush=True)
        print(f"局域网体验控制台：https://{console.authority}/", flush=True)
        print(f"公开证书：{cert_path}\nSHA-256：{fingerprint}", flush=True)
        try:
            console.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
