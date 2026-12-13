"""Minimal, shell-free git helpers shared by the version center and the Optimizer workspace."""

from __future__ import annotations

import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

GIT_TIMEOUT_S = 120
SNAPSHOT_PATHS = ("src", "configs", "tests", "pyproject.toml", ".importlinter")


class GitError(RuntimeError):
    pass


def git(
    repo: Path, *args: str, input_text: str | None = None, check: bool = True,
    env_extra: dict[str, str] | None = None,
) -> str:
    # Never hand model keys / health keys to git (hooks, filters) running in a worktree.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENLINK", "HEALTH_"))}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(env_extra or {})
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git {args[0]} 失败：{type(exc).__name__}") from exc
    if check and out.returncode != 0:
        raise GitError(f"git {args[0]} 失败：{out.stderr.strip()[:300]}")
    return out.stdout


def apply_code_diff(repo: Path, parent: str, version: str) -> list[str]:
    """Apply the code diff between two commits to the working tree.

    Checks first, so a conflict leaves every file untouched. Only the same paths the version
    snapshot covers are touched; artifacts, docs and .env stay out of it.
    """
    paths = [p for p in SNAPSHOT_PATHS if (repo / p).exists()]
    if not paths:
        return []
    patch = git(repo, "diff", "--binary", parent, version, "--", *paths)
    if not patch.strip():
        return []
    files = sorted({
        line.split(" b/", 1)[1]
        for line in patch.splitlines()
        if line.startswith("diff --git ") and " b/" in line
    })
    try:
        git(repo, "apply", "--check", "-", input_text=patch)
    except GitError as exc:
        raise GitError(f"补丁与当前工作区冲突，未修改任何文件：{exc}") from exc
    git(repo, "apply", "-", input_text=patch)
    return files


def switch_workspace_tree(repo: Path, commit: str) -> tuple[str, list[str]]:
    """Replace the code paths with the version's tree, backing up the current workspace first.

    Returns (backup_ref, files that differ between the backup and the target version). The backup
    ref keeps the uncommitted work recoverable; the index is staged to mirror the target tree.
    """
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise GitError("非法提交")
    ref = f"refs/rsi/workspace-backup/{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"
    backup = snapshot_workspace(repo, f"workspace backup before switching to {commit[:8]}", ref)
    version_roots = set(git(repo, "ls-tree", "--name-only", commit).splitlines()) & set(SNAPSHOT_PATHS)
    paths = [path for path in SNAPSHOT_PATHS if (repo / path).exists() or path in version_roots]
    if not paths:
        return ref, []
    version_files = set(git(repo, "ls-tree", "-r", "--name-only", commit, "--", *paths).splitlines())
    current_files = set(git(repo, "ls-files", "--", *paths).splitlines())
    removed = sorted(current_files - version_files)
    checkout_roots = [path for path in paths if path in version_roots]
    if checkout_roots:
        git(repo, "checkout", commit, "--", *checkout_roots)
    for path in removed:
        target = repo / path
        if target.is_file() or target.is_symlink():
            target.unlink()
    git(repo, "add", "-A", "--", *paths)
    changed = sorted(set(
        git(repo, "diff", "--name-only", backup, commit, "--", *paths).splitlines()
    ))
    return ref, changed


def worktree_root(repo: Path) -> Path:
    raw = os.environ.get("PA_WORKTREE_DIR", "").strip()
    root = Path(raw).expanduser() if raw else repo.resolve().parent / ".steward-rsi-worktrees"
    root = root.resolve()
    if root == repo.resolve() or repo.resolve() in root.parents:
        raise GitError("PA_WORKTREE_DIR 不能位于仓库内部")
    return root


def snapshot_workspace(repo: Path, message: str, ref: str) -> str:
    """Commit the *current working tree* (incl. uncommitted edits) without touching the user's
    branch, index or files: temporary index → write-tree → commit-tree → private ref."""
    if not re.fullmatch(r"refs/rsi/[\w./\-]{1,100}", ref) or ".." in ref:
        raise GitError("非法版本引用")
    git_dir = Path(git(repo, "rev-parse", "--absolute-git-dir").strip())
    index = git_dir / f"rsi-snapshot-{os.getpid()}-{os.urandom(4).hex()}.index"
    extra = {"GIT_INDEX_FILE": str(index)}
    try:
        git(repo, "read-tree", "HEAD", env_extra=extra)
        git(repo, "add", "-A", "--", *[p for p in SNAPSHOT_PATHS if (repo / p).exists()],
            env_extra=extra)
        tree = git(repo, "write-tree", env_extra=extra).strip()
    finally:
        index.unlink(missing_ok=True)
    commit = git(
        repo,
        "-c", "user.name=steward-rsi-version-center",
        "-c", "user.email=version-center@localhost",
        "commit-tree", tree, "-p", "HEAD", "-m", message,
    ).strip()
    git(repo, "update-ref", ref, commit)
    return commit


def ensure_worktree(repo: Path, commit: str, path: Path) -> Path:
    """Detached worktree for an immutable version commit (idempotent)."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise GitError("非法提交")
    if path.exists() and (path / ".git").exists():
        head = git(path, "rev-parse", "HEAD", check=False).strip()
        if head.startswith(commit) or commit.startswith(head[:7]):
            return path
        raise GitError(f"版本工作区 {path.name} 与提交不一致")
    path.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--quiet", "--detach", str(path), commit)
    return path
