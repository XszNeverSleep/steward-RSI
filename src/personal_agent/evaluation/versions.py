"""Version center (P4): immutable Agent-system versions, candidates, gates, approval, rollback.

* A **version** is an immutable git commit of the whole Agent system (three agents, prompts,
  collaboration, memory mechanisms). ``v0`` snapshots the current workspace on first use
  (uncommitted edits included, without touching the user's branch/index).
* Pointers: ``approved`` (default for new conversations / runs), ``experimental``.
  Switching is an atomic pointer write; nothing is overwritten or deleted. Conversations that
  already started keep the version they were bound to.
* A **candidate** is a version produced by the Optimizer; it is only *proposed*: it changes no
  pointer until the user confirms in the testbench (after the automatic evaluation).
* Rollback = confirm a pointer switch to an earlier approved version, with an audit entry.
  The HY4 model and its parameters are never part of a version change.

State lives in ``artifacts/testbench/versions/state.json`` (atomic replace, file lock).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from personal_agent.evaluation.gitops import (
    GitError,
    apply_code_diff,
    ensure_worktree,
    git,
    snapshot_workspace,
    switch_workspace_tree,
    worktree_root,
)

VERSION_ID = re.compile(r"^v\d{1,4}$")
CANDIDATE_ID = re.compile(r"^c-[a-z0-9]{6,12}$")
MODES = {"experimental", "approved"}


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class VersionError(ValueError):
    pass


class VersionCenter:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.root = repo / "artifacts" / "testbench" / "versions"
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ storage
    @contextmanager
    def _locked(self):
        with self._lock, (self.root / ".lock").open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read(self) -> dict:
        if not self.state_path.is_file():
            return {"versions": {}, "candidates": {}, "pointers": {}, "audit": [], "seq": 0}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _write(self, state: dict) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _audit(self, state: dict, action: str, **detail) -> None:
        state["audit"].append({"at": now_iso(), "action": action, "operator": "testbench-local"} | detail)
        state["audit"] = state["audit"][-500:]

    # ------------------------------------------------------------------ versions
    def ensure_baseline(self) -> dict:
        with self._locked():
            state = self._read()
            if state["versions"]:
                return state
            commit = snapshot_workspace(self.repo, "agent-system v0 (workspace snapshot)", "refs/rsi/versions/v0")
            state["versions"]["v0"] = {
                "version_id": "v0",
                "name": "agent-system-v0",
                "commit": commit,
                "parent": None,
                "kind": "approved",
                "origin": "workspace_snapshot",
                "created_at": now_iso(),
                "summary": "初始版本：当前工作区快照（含未提交修改）",
            }
            state["pointers"] = {"approved": "v0", "experimental": None}
            self._audit(state, "baseline", version_id="v0", commit=commit)
            self._write(state)
            return state

    def state(self) -> dict:
        state = self.ensure_baseline()
        return state | {"model_note": "HY4 服务模型及推理参数固定，不随版本变化"}

    def register_workspace(self, summary: str = "") -> dict:
        """Snapshot the current working tree as the new experimental version.

        Used after a human edits prompts/harness code in the workspace: RSI and versioned runs
        otherwise keep testing the last registered commit.
        """
        self.ensure_baseline()
        with self._locked():
            state = self._read()
            parent = state["pointers"].get("experimental") or state["pointers"]["approved"]
            version_id = self._next_version_id(state)
            commit = snapshot_workspace(
                self.repo, f"agent-system {version_id} (workspace snapshot)",
                f"refs/rsi/versions/{version_id}",
            )
            state["versions"][version_id] = {
                "version_id": version_id,
                "name": f"agent-system-{version_id}",
                "commit": commit,
                "parent": parent,
                "kind": "experimental",
                "origin": "workspace_snapshot",
                "created_at": now_iso(),
                "summary": (summary or "当前工作区快照（含未提交修改）")[:400],
            }
            state["pointers"]["experimental"] = version_id
            self._audit(state, "register_workspace", version_id=version_id, parent=parent, commit=commit)
            self._write(state)
            return {"version_id": version_id, "commit": commit, "pointers": state["pointers"]}

    def version(self, version_id: str) -> dict:
        if not VERSION_ID.match(version_id or ""):
            raise VersionError("非法版本ID")
        state = self.ensure_baseline()
        if version_id not in state["versions"]:
            raise VersionError("版本不存在")
        return state["versions"][version_id]

    def default_version(self, mode: str = "approved") -> str:
        pointers = self.ensure_baseline()["pointers"]
        if mode == "experimental" and pointers.get("experimental"):
            return pointers["experimental"]
        return pointers["approved"]

    def code_root(self, version_id: str) -> Path:
        """Worktree of a version commit (created lazily, reused).

        Version IDs are reused after a version-center reset, so the directory carries the commit
        prefix too: a stale ``v2`` checkout from an older state can never be mistaken for the
        current commit behind the same ID.
        """
        info = self.version(version_id)
        root = worktree_root(self.repo) / "versions" / f"{version_id}-{info['commit'][:8]}"
        return ensure_worktree(self.repo, info["commit"], root)

    def _next_version_id(self, state: dict) -> str:
        numbers = [int(v[1:]) for v in state["versions"]]
        return f"v{max(numbers, default=0) + 1}"

    # ------------------------------------------------------------------ candidates
    def new_candidate(self, *, parent: str, task: dict) -> dict:
        parent_info = self.version(parent)
        with self._locked():
            state = self._read()
            candidate_id = f"c-{secrets.token_hex(4)}"
            state["candidates"][candidate_id] = {
                "candidate_id": candidate_id,
                "parent": parent,
                "parent_commit": parent_info["commit"],
                "state": "generating",
                "created_at": now_iso(),
                "task": task,
            }
            self._audit(state, "candidate_created", candidate_id=candidate_id, parent=parent)
            self._write(state)
            return state["candidates"][candidate_id]

    def update_candidate(self, candidate_id: str, **fields) -> dict:
        if not CANDIDATE_ID.match(candidate_id):
            raise VersionError("非法候选ID")
        with self._locked():
            state = self._read()
            if candidate_id not in state["candidates"]:
                raise VersionError("候选不存在")
            state["candidates"][candidate_id].update(fields)
            self._write(state)
            return state["candidates"][candidate_id]

    def candidate(self, candidate_id: str) -> dict:
        if not CANDIDATE_ID.match(candidate_id or ""):
            raise VersionError("非法候选ID")
        state = self.ensure_baseline()
        if candidate_id not in state["candidates"]:
            raise VersionError("候选不存在")
        return state["candidates"][candidate_id]

    def register_candidate_version(self, candidate_id: str, commit: str, summary: str) -> str:
        """Freeze the candidate's commit as an (unapproved) version so it can be evaluated."""
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise VersionError("非法提交")
        with self._locked():
            state = self._read()
            candidate = state["candidates"][candidate_id]
            version_id = self._next_version_id(state)
            git(self.repo, "update-ref", f"refs/rsi/versions/{version_id}", commit)
            state["versions"][version_id] = {
                "version_id": version_id,
                "name": f"agent-system-{version_id}",
                "commit": commit,
                "parent": candidate["parent"],
                "kind": "candidate",
                "origin": candidate_id,
                "created_at": now_iso(),
                "summary": summary[:400],
            }
            candidate["version_id"] = version_id
            self._audit(state, "candidate_version", candidate_id=candidate_id, version_id=version_id)
            self._write(state)
            return version_id

    # ------------------------------------------------------------------ decisions
    def decide(self, candidate_id: str, *, action: str, mode: str = "experimental",
               evaluated_commit: str = "", reason: str = "") -> dict:
        """action: update | keep | discard. ``update`` needs the commit the user actually saw."""
        if action not in {"update", "keep", "discard"}:
            raise VersionError("非法操作")
        if mode not in MODES:
            raise VersionError("非法更新模式")
        with self._locked():
            state = self._read()
            candidate = state["candidates"].get(candidate_id)
            if candidate is None:
                raise VersionError("候选不存在")
            if candidate.get("decision"):
                raise VersionError(f"候选已处理（{candidate['decision']['action']}）")
            if action == "update":
                version_id = candidate.get("version_id")
                if candidate.get("state") != "evaluated" or not version_id:
                    raise VersionError("候选尚未完成自动评测，不能更新")
                info = state["versions"][version_id]
                if evaluated_commit != info["commit"]:
                    raise VersionError("确认的不是被评测的那份 diff，请刷新后重试")
                gate = candidate.get("gate") or {}
                if not gate.get("experimental_ok"):
                    raise VersionError("候选未通过基本安全与非退化检查，不能更新")
                if mode == "approved" and not gate.get("release_ok"):
                    raise VersionError("正式发布门禁未通过，只能作为实验版本更新")
                base_pointer = state["pointers"]["approved"] if mode == "approved" else (
                    state["pointers"].get("experimental") or state["pointers"]["approved"]
                )
                if candidate["parent"] != base_pointer:
                    candidate["state"] = "stale"
                    self._write(state)
                    raise VersionError("当前版本在审批期间已变化，候选已过时，请重新生成/评测")
                previous = state["pointers"].get(mode)
                info["kind"] = mode
                state["pointers"][mode] = version_id
                if mode == "approved":
                    state["pointers"]["experimental"] = None
                self._audit(state, "switch", mode=mode, from_version=previous, to_version=version_id,
                            candidate_id=candidate_id, reason=reason[:200])
            elif action == "discard":
                version_id = candidate.get("version_id")
                if version_id and version_id in state["versions"]:
                    state["versions"][version_id]["kind"] = "rejected"
                self._audit(state, "discard", candidate_id=candidate_id, reason=reason[:200])
            else:
                self._audit(state, "keep_current", candidate_id=candidate_id, reason=reason[:200])
            candidate["decision"] = {"action": action, "mode": mode, "at": now_iso(), "reason": reason[:200]}
            candidate["state"] = {"update": "applied", "discard": "discarded", "keep": "kept"}[action]
            self._write(state)
            return {"pointers": state["pointers"], "candidate": candidate}

    def rollback(self, target: str, *, mode: str = "approved", reason: str = "") -> dict:
        if mode not in MODES:
            raise VersionError("非法模式")
        with self._locked():
            state = self._read()
            info = state["versions"].get(target)
            if info is None:
                raise VersionError("目标版本不存在")
            history = {e.get("to_version") for e in state["audit"] if e["action"] in {"switch", "rollback"}}
            if info["kind"] not in {"approved", "experimental"} and target not in history | {"v0"}:
                raise VersionError("只能回滚到曾经生效过的版本")
            current = state["pointers"].get(mode)
            if current == target:
                raise VersionError("目标即当前版本")
            state["pointers"][mode] = target
            if mode == "approved":
                state["pointers"]["experimental"] = None
            self._audit(state, "rollback", mode=mode, from_version=current, to_version=target,
                        reason=reason[:200])
            self._write(state)
            return {"pointers": state["pointers"]}

    def apply_to_workspace(self, version_id: str) -> dict:
        """Apply this version's code diff (against its parent) onto the current working tree."""
        info = self.version(version_id)
        parent = info.get("parent")
        if not parent:
            raise VersionError("v0 没有父版本，没有可应用的 diff")
        parent_commit = self.version(parent)["commit"]
        try:
            files = apply_code_diff(self.repo, parent_commit, info["commit"])
        except GitError as exc:
            raise VersionError(str(exc)) from exc
        if files:
            self._audit_safe("apply_workspace", version_id=version_id, parent=parent, files=len(files))
        return {"version_id": version_id, "parent": parent, "commit": info["commit"], "files": files}

    def switch_workspace(self, version_id: str) -> dict:
        """Replace the workspace with this version's tree, keeping a backup ref of the old one."""
        info = self.version(version_id)
        try:
            backup_ref, changed = switch_workspace_tree(self.repo, info["commit"])
        except GitError as exc:
            raise VersionError(str(exc)) from exc
        self._audit_safe("switch_workspace", version_id=version_id,
                         commit=info["commit"], backup=backup_ref, files=len(changed))
        return {
            "version_id": version_id,
            "commit": info["commit"],
            "parent": info.get("parent"),
            "files": changed,
            "backup_ref": backup_ref,
        }

    def _audit_safe(self, action: str, **detail) -> None:
        with self._locked():
            state = self._read()
            self._audit(state, action, **detail)
            self._write(state)

    def diff(self, version_id: str) -> str:
        info = self.version(version_id)
        parent = info.get("parent")
        if not parent:
            return ""
        base = self.version(parent)["commit"]
        return git(self.repo, "diff", "--no-color", "--no-ext-diff", base, info["commit"], "--",
                   "src", "configs")

    def tree(self) -> list[dict]:
        state = self.ensure_baseline()
        out = []
        for vid, info in sorted(state["versions"].items(), key=lambda kv: int(kv[0][1:])):
            out.append(
                {k: info.get(k) for k in ("version_id", "name", "parent", "kind", "origin", "created_at",
                                          "summary")}
                | {"commit": info["commit"][:10],
                   "current": [m for m, v in state["pointers"].items() if v == vid]}
            )
        return out


__all__ = ["GitError", "VersionCenter", "VersionError"]
