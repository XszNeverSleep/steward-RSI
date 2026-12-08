"""Isolated candidate workspaces: one git worktree per candidate, outside the repository.

``PA_WORKTREE_DIR`` (default ``<repo>/../.steward-rsi-worktrees``) holds
``candidates/<candidate_id>/`` on branch ``rsi/<iteration>/<candidate>``. The baseline is an
*approved version* commit, so a candidate always shows which version it was derived from.
Git worktree is not a security sandbox: the coding backend never executes code here, it only
returns structured edits that are written as plain files and then checked by the guards.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from personal_agent.evaluation.gitops import GitError, git, worktree_root

SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9\-]{2,60}$")
WorkspaceError = GitError


class CandidateWorkspace:
    """git worktree under PA_WORKTREE_DIR on branch rsi/<iter>/<candidate>, from an approved ref."""

    def __init__(self, repo: Path, baseline_ref: str, candidate_id: str, *, iteration: str = "") -> None:
        if not SAFE_ID.match(candidate_id) or (iteration and not SAFE_ID.match(iteration)):
            raise WorkspaceError("非法候选 ID")
        if not re.fullmatch(r"[0-9a-f]{7,40}", baseline_ref):
            raise WorkspaceError("基线必须是版本提交哈希")
        self.repo = repo
        self.baseline_ref = baseline_ref
        self.candidate_id = candidate_id
        self.branch = f"rsi/{iteration or 'adhoc'}/{candidate_id}"
        self.path = worktree_root(repo) / "candidates" / candidate_id

    def create(self, *, detached: bool = False) -> Path:
        if self.path.exists():
            raise WorkspaceError("候选工作区已存在")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        ref_args = ("--detach",) if detached else ("-b", self.branch)
        git(self.repo, "worktree", "add", "--quiet", *ref_args, str(self.path), self.baseline_ref)
        return self.path

    def changed_paths(self) -> list[str]:
        out = git(self.path, "status", "--porcelain", "--untracked-files=all")
        paths = []
        for line in out.splitlines():
            entry = line[3:]
            if " -> " in entry:
                old, entry = entry.split(" -> ", 1)
                paths.append(old.strip('"'))
            paths.append(entry.strip('"'))
        return sorted(set(paths))

    def diff(self) -> str:
        git(self.path, "add", "-A")
        return git(self.path, "diff", "--cached", "--no-color", "--no-ext-diff", self.baseline_ref)

    def commit(self, message: str) -> str:
        git(self.path, "add", "-A")
        git(
            self.path,
            "-c", "user.name=steward-rsi-optimizer",
            "-c", "user.email=optimizer@localhost",
            "commit", "--quiet", "-m", message,
        )
        return git(self.path, "rev-parse", "HEAD").strip()

    def discard(self) -> None:
        if self.path.exists():
            git(self.repo, "worktree", "remove", "--force", str(self.path), check=False)
            if self.path.exists():
                shutil.rmtree(self.path, ignore_errors=True)
        git(self.repo, "worktree", "prune", check=False)
