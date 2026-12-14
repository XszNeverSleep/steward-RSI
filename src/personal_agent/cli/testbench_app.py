"""Testbench composition root: Steward wiring, version workers, version center, Optimizer,
user conversations and memory/profile inspection, exposed to the stdlib testbench server.

Run with ``uv run agent testbench [--port 8765]``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from personal_agent.cli.conversation_log import ConversationLog
from personal_agent.cli.testbench_state import StateInspector
from personal_agent.cli.testbench_wiring import steward_adapter
from personal_agent.cli.wiring import (
    REPO_ROOT,
    build_health_store,
    build_memory_store,
    ensure_api_key,
    load_local_env,
)
from personal_agent.evaluation.gitops import GitError
from personal_agent.evaluation.testbench.admin_review import AdminReview
from personal_agent.evaluation.testbench.conversations import ConversationManager
from personal_agent.evaluation.testbench.models import load_env_file
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.testbench.version_worker import WorkerPool
from personal_agent.evaluation.versions import VersionCenter
from personal_agent.optimization.backends.tclaude import TClaudeBackend
from personal_agent.optimization.optimizer import OptimizerService

FLOW = """flowchart LR
    A["训练集 1458（含与验收同族 199）/ 用户问题样本"] --> B["Steward 端到端运行（指定版本）"]
    B --> C["HY4 Verifier：逐样本判分\\n追问通过 / 回答通过 / 失败 / 待定"]
    C -->|need_info| D["测试台弹窗补充信息"]
    D -->|多轮修订替代旧结论| C
    C --> E["batch / 全轮总结（无待定后完成）"]
    E --> F["Optimizer：tclaude（HY4）在隔离 worktree 里改代码"]
    F --> G["范围/密钥/参数守卫"]
    G --> H["自动测试 + 定向回归 + 完整训练回归"]
    H --> I["Gate 检查清单"]
    I --> J{"用户弹窗确认"}
    J -->|实验更新 / 正式更新| K["切换版本指针（新会话生效）"]
    J -->|保持 / 丢弃| L["当前版本不变"]
    K --> M["版本中心：可确认回滚"]"""


class TestbenchExtension:
    def __init__(self, repo: Path = REPO_ROOT) -> None:
        self.repo = repo
        self.versions = VersionCenter(repo)
        self.pool = WorkerPool(self.versions.code_root)
        self.manager = RunManager(repo, steward_factory=self._adapter_for_run)
        self.inspector = StateInspector(repo)
        self.conversations = ConversationManager(
            repo, versions=self.versions, adapter_for=self._chat_adapter,
            judge_factory=self.manager.judge_factory,
        )
        self.transcript = ConversationLog.open_default()
        self.admin = AdminReview(
            repo, self.transcript, self.manager.judge_factory, self._chat_adapter,
            memory_loader=self._owner_memory,
        ) if self.transcript is not None else None
        if self.admin is not None:
            self.admin.recover()  # a restart must not leave a review stuck at "judging"
        self.optimizer = OptimizerService(
            repo, self.manager, self.versions, backend_factory=self._optimizer_backend(),
            user_batch_loader=self.conversations.load_batch,
            review_loader=self.admin.summary_for if self.admin else None,
            review_replay=self.admin.replay if self.admin else None,
        )
        if self.admin is not None:
            # A review the Optimizer is working on must not be deleted under it.
            self.admin.optimizer_running = lambda: self.optimizer.running

    # ------------------------------------------------------------------ adapters
    def _options(self, config: RunConfig) -> dict:
        return {
            "thinking_enabled": config.thinking_enabled,
            "media_mode": config.media_mode,
            "confirm_policy": config.confirm_policy,
            "dataset": config.dataset,
            "media_repo": str(self.repo),
        }

    def _adapter_for_run(self, config: RunConfig):
        """workspace code in-process; any named version runs in that version's worker."""
        if not config.version_id or config.version_id == "workspace":
            return steward_adapter(thinking_enabled=config.thinking_enabled,
                                   media_mode=config.media_mode, dataset=config.dataset)
        self.versions.version(config.version_id)
        return self.pool.adapter(config.version_id, agent=config.agent, options=self._options(config))

    def _chat_adapter(self, version_id: str):
        return self.pool.adapter(version_id, agent="steward",
                                 options={"thinking_enabled": True, "media_mode": "simulated"})

    def _owner_memory(self, owner: str) -> dict | None:
        """Current long-term memory for an owner, for units logged before memory snapshots."""
        try:
            if getattr(self, "_health_store", None) is None:
                self._health_store = build_health_store()
            view = build_memory_store(self._health_store, owner=owner).view()
        except Exception:  # noqa: BLE001 - replay must still run without long-term memory
            return None
        return view if (view.get("facts") or view.get("domain_state")) else None

    def _optimizer_backend(self):
        # PA_OPTIMIZER_COMMAND 可指向不在 PATH 里的 tclaude（例如 ~/.local/bin/tclaude）。
        configured = os.environ.get("PA_OPTIMIZER_COMMAND", "").strip()
        command = shutil.which(os.path.expanduser(configured) if configured else "tclaude")
        return (lambda: TClaudeBackend(command=command)) if command else None

    # ------------------------------------------------------------------ server hooks
    def status(self) -> dict:
        state = self.versions.state()
        pending = [c for c in state["candidates"].values()
                   if c.get("state") == "evaluated" and not c.get("decision")]
        return {
            "pointers": state["pointers"],
            "optimizer_model": self.optimizer.backend_factory is not None,
            "optimizer_running": self.optimizer.running,
            "pending_candidates": [
                {"candidate_id": c["candidate_id"], "version_id": c.get("version_id"),
                 "parent": c["parent"], "experimental_ok": (c.get("gate") or {}).get("experimental_ok"),
                 "release_ok": (c.get("gate") or {}).get("release_ok")}
                for c in pending
            ],
            "user_batch": self.conversations.batch_status(),
        }

    def get(self, route: str, query: dict):
        try:
            return self._get(route, query)
        except GitError as exc:
            raise ValueError(str(exc)) from exc

    def post(self, route: str, body: dict):
        try:
            return self._post(route, body)
        except GitError as exc:
            raise ValueError(str(exc)) from exc

    def _get(self, route: str, query: dict):
        if route == "/api/versions":
            state = self.versions.state()
            return {"pointers": state["pointers"], "tree": self.versions.tree(),
                    "audit": state["audit"][-50:][::-1], "model_note": state["model_note"]}
        if m := re.fullmatch(r"/api/versions/(v\d+)/diff", route):
            return {"diff": self.versions.diff(m.group(1))[:400_000]}
        if route == "/api/candidates":
            state = self.versions.state()
            return sorted(state["candidates"].values(), key=lambda c: c["created_at"], reverse=True)[:50]
        if m := re.fullmatch(r"/api/candidates/(c-[a-z0-9]+)", route):
            candidate = self.versions.candidate(m.group(1))
            diff = ""
            if candidate.get("version_id"):
                diff = self.versions.diff(candidate["version_id"])[:400_000]
            extra = {}
            if candidate.get("task_id"):
                try:
                    task = self.optimizer.get(candidate["task_id"])
                except (ValueError, OSError):
                    task = {}
                # The decision page shows the replay comparison and links back to the review.
                extra = {k: task[k] for k in ("replay", "review_id") if task.get(k)}
            return candidate | {"diff": diff} | extra
        if route == "/api/optimizer/tasks":
            return self.optimizer.list()
        if m := re.fullmatch(r"/api/optimizer/tasks/(t-[a-z0-9]+)", route):
            return self.optimizer.get(m.group(1))
        if route == "/api/flow":
            return {"mermaid": FLOW}
        if route == "/api/state/real":
            return self.inspector.real()
        if m := re.fullmatch(r"/api/state/sample/([\w\-]+)/([\w\-]+)", route):
            record = self.manager.get_case(m.group(1), m.group(2))
            state = (record.get("outcome") or {}).get("state") or {}
            return {"before": self.inspector.snapshot(state.get("before")),
                    "after": self.inspector.snapshot(state.get("after")),
                    "diff": (record.get("outcome") or {}).get("state_diff") or {}}
        if m := re.fullmatch(r"/api/state/conversation/(s-[a-f0-9]+)", route):
            session = self.conversations.get_session(m.group(1))
            adapter = self._chat_adapter(session["version_id"])
            state = asyncio.run(adapter.chat_state(m.group(1)))
            return self.inspector.snapshot(state) | {"version_id": session["version_id"]}
        if route == "/api/conversations":
            return {"sessions": self.conversations.list_sessions(),
                    "batch": self.conversations.batch_status()}
        if m := re.fullmatch(r"/api/conversations/(s-[a-f0-9]+)", route):
            return self.conversations.get_session(m.group(1))
        if m := re.fullmatch(r"/api/user-batches/(u-[\w\-]+)", route):
            return self.conversations.load_batch(m.group(1))
        if route == "/api/admin/conversations":
            return {"people": self._admin().conversations(),
                    "reviews": self._admin().list(),
                    "pointers": self.versions.state()["pointers"]}
        if route == "/api/admin/count":
            return self._admin().count()
        if m := re.fullmatch(r"/api/admin/units/(q-[a-f0-9]+)", route):
            return self._admin().unit(m.group(1))
        if route == "/api/admin/reviews":
            return self._admin().list(include_archived=query.get("archived") == ["1"])
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)", route):
            return self._admin().readable(m.group(1))
        return None

    def _admin(self) -> AdminReview:
        if self.admin is None:
            raise ValueError("对话记录未开启：需要配置 HEALTH_ENCRYPTION_KEY 后重启控制台与测试台")
        return self.admin

    def _post(self, route: str, body: dict):
        if route == "/api/optimizer/start":
            return self.optimizer.start(body)
        if m := re.fullmatch(r"/api/candidates/(c-[a-z0-9]+)/decide", route):
            if body.get("confirm") is not True:
                raise ValueError("版本切换需要在弹窗中确认")
            return self.versions.decide(
                m.group(1), action=str(body.get("action")), mode=str(body.get("mode") or "experimental"),
                evaluated_commit=str(body.get("evaluated_commit") or ""), reason=str(body.get("reason") or ""),
            )
        if m := re.fullmatch(r"/api/candidates/(c-[a-z0-9]+)/seen", route):
            return self.versions.update_candidate(m.group(1), notified=True)
        if route == "/api/versions/rollback":
            if body.get("confirm") is not True:
                raise ValueError("回滚需要在弹窗中确认")
            return self.versions.rollback(str(body.get("target")), mode=str(body.get("mode") or "approved"),
                                          reason=str(body.get("reason") or ""))
        if m := re.fullmatch(r"/api/versions/(v\d+)/apply", route):
            if body.get("confirm") is not True:
                raise ValueError("应用版本到工作区需要在弹窗中确认")
            if self.manager.active:
                raise ValueError(f"还有 {len(self.manager.active)} 个评测在运行，完成或取消后再应用")
            if self.optimizer.running:
                raise ValueError("Optimizer 任务正在执行，完成后再应用")
            return self.versions.apply_to_workspace(m.group(1))
        if route == "/api/workspace/switch":
            if body.get("confirm") is not True:
                raise ValueError("切换工作区版本需要在弹窗中确认")
            if self.manager.active:
                raise ValueError(f"还有 {len(self.manager.active)} 个评测在运行，完成或取消后再切换")
            if self.optimizer.running:
                raise ValueError("Optimizer 任务正在执行，完成后再切换")
            return self.versions.switch_workspace(str(body.get("version_id") or ""))
        if route == "/api/workspace/register":
            if body.get("confirm") is not True:
                raise ValueError("登记工作区版本需要在弹窗中确认")
            if self.manager.active:
                raise ValueError(f"还有 {len(self.manager.active)} 个评测在运行，完成或取消后再登记")
            if self.optimizer.running:
                raise ValueError("Optimizer 任务正在执行，完成后再登记")
            return self.versions.register_workspace(str(body.get("summary") or ""))
        if route == "/api/state/calibrate":
            return self.inspector.calibrate(body)
        if route == "/api/conversations":
            return self.conversations.create()
        if m := re.fullmatch(r"/api/conversations/(s-[a-f0-9]+)/turn", route):
            return self.conversations.turn(m.group(1), body)
        if m := re.fullmatch(r"/api/conversations/(s-[a-f0-9]+)/end", route):
            return self.conversations.end(m.group(1))
        if m := re.fullmatch(r"/api/conversations/episodes/(e-[a-f0-9]+)/feedback", route):
            return self.conversations.feedback(m.group(1), body)
        if m := re.fullmatch(r"/api/conversations/episodes/(e-[a-f0-9]+)/calibrate", route):
            return self.conversations.calibrate(m.group(1), body)
        if route == "/api/user-batches":
            self.conversations.purge()
            return self.conversations.make_batch(force=bool(body.get("force")))
        if route == "/api/admin/reviews":
            return self._admin().create(body.get("unit_ids") or [])
        if route == "/api/admin/units/delete":
            if body.get("confirm") is not True:
                raise ValueError("删除对话记录需要在弹窗中确认")
            return self._admin().delete_units(body.get("unit_ids") or [],
                                              with_reviews=body.get("with_reviews") is True)
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)/units/(q-[a-f0-9]+)", route):
            return self._admin().set_unit(m.group(1), m.group(2), body)
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)/target", route):
            return self._admin().target(m.group(1), body)
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)/archive", route):
            if body.get("confirm") is not True:
                raise ValueError("归档审定单需要确认")
            return self._admin().archive(m.group(1), archived=body.get("archived") is not False)
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)/diagnose", route):
            return self._admin().diagnose(m.group(1))
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)/preview", route):
            return self.optimizer.preview(body | {"review_id": m.group(1), "from_experimental": True})
        if m := re.fullmatch(r"/api/admin/reviews/(r-[a-f0-9]+)/optimize", route):
            review_id = m.group(1)
            if "diagnosis_fingerprint" in body:
                diagnosis = self._admin().readable(review_id).get("diagnosis") or {}
                if diagnosis.get("state") != "done" or diagnosis.get("fingerprint") != body["diagnosis_fingerprint"]:
                    raise ValueError("审定内容已变更或 Verifier 总结未完成，请返回上一步重新总结")
            started = self.optimizer.start(body | {"review_id": review_id, "from_experimental": True})
            self._admin().mark_task(review_id, started["task_id"])
            return started
        return None

    def close(self) -> None:
        self.pool.close()


RESTART_DELAY_S = 0.4
CONSOLE_URL = "http://127.0.0.1:8766"


def _restart_console() -> str:
    """Ask the local console to restart in place; it re-execs itself just like the testbench."""
    base = (os.environ.get("PA_CONSOLE_URL", "").strip() or CONSOLE_URL).rstrip("/")
    request = urllib.request.Request(
        base + "/api/restart",
        data=json.dumps({"confirm": True}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": base, "X-Testbench": "1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            payload = json.loads(response.read() or b"{}")
            return "restarting" if response.status == 200 and payload.get("restarting") else "unknown"
    except urllib.error.HTTPError as exc:
        return "busy" if exc.code == 409 else f"HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return f"unavailable ({type(exc).__name__})"


def restart_handler(extension: TestbenchExtension, schedule=None, restart_console=None):
    """POST /api/restart: confirm, refuse while busy, restart the console too, then re-exec."""
    schedule = schedule or (lambda fn: threading.Timer(RESTART_DELAY_S, fn).start())
    console_restart = restart_console or _restart_console

    def restart(body: dict) -> dict:
        if body.get("confirm") is not True:
            raise ValueError("重启服务需要在弹窗中确认")
        if extension.manager.active:
            raise ValueError(f"还有 {len(extension.manager.active)} 个评测在运行，完成或取消后再重启")
        if extension.optimizer.running:
            raise ValueError("Optimizer 任务正在执行，完成后再重启")
        console = console_restart()
        schedule(lambda: _reexec(extension))
        return {"restarting": True, "pid": os.getpid(), "console": console}

    return restart


def _reexec(extension: TestbenchExtension) -> None:
    """Replace this process with a fresh `agent testbench ...` once the response is flushed."""
    try:
        extension.close()
    except Exception as exc:  # noqa: BLE001 - a half-closed pool must not block the restart
        print(f"关闭 worker 失败：{exc}", file=sys.stderr, flush=True)
    argv = [sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]]
    try:
        os.execv(argv[0], argv)
    except OSError as exc:
        print(f"重启失败：{exc}；请手动重启测试台", file=sys.stderr, flush=True)


def serve(port: int = 8765) -> None:
    from personal_agent.evaluation.testbench.server import serve as serve_http

    load_local_env()
    load_env_file(REPO_ROOT / ".env")  # model keys only (TOKENLINK_*); never overrides, never logged
    ensure_api_key()
    extension = TestbenchExtension()
    extension.versions.ensure_baseline()
    serve_http(extension.manager, port=port, extension=extension,
               restart=restart_handler(extension))
