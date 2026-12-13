import subprocess
from pathlib import Path

import pytest

from personal_agent.evaluation.gitops import GitError, apply_code_diff


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return repo


def test_apply_code_diff_updates_the_working_tree(tmp_path):
    repo = _repo(tmp_path)
    parent = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "a.py").write_text("X = 2\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "version")
    version = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", parent)
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "X = 1\n"

    files = apply_code_diff(repo, parent, version)
    assert files == ["src/a.py"]
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "X = 2\n"


def test_apply_code_diff_refuses_a_conflict_without_touching_files(tmp_path):
    repo = _repo(tmp_path)
    parent = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "a.py").write_text("X = 2\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "version")
    version = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", parent)
    (repo / "src" / "a.py").write_text("X = 9  # local edit\n", encoding="utf-8")

    with pytest.raises(GitError, match="冲突"):
        apply_code_diff(repo, parent, version)
    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "X = 9  # local edit\n"


def test_switch_workspace_tree_replaces_code_and_backs_up_uncommitted_work(tmp_path):
    from personal_agent.evaluation.gitops import switch_workspace_tree

    repo = _repo(tmp_path)
    (repo / "src" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "target")
    target = _git(repo, "rev-parse", "HEAD").strip()

    # The workspace moves on after the version: one tracked change, one new tracked file.
    (repo / "src" / "a.py").write_text("X = 9\n", encoding="utf-8")
    (repo / "src" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "newer")
    (repo / "src" / "local.py").write_text("LOCAL = 1\n", encoding="utf-8")

    backup_ref, changed = switch_workspace_tree(repo, target)

    assert (repo / "src" / "a.py").read_text(encoding="utf-8") == "X = 1\n"
    assert (repo / "src" / "old.py").exists()
    assert not (repo / "src" / "extra.py").exists()  # tracked but absent from the target version
    assert (repo / "src" / "local.py").exists()  # untracked work stays on disk
    assert {"src/a.py", "src/extra.py"} <= set(changed)
    # the backup ref holds the pre-switch workspace, including uncommitted work
    assert _git(repo, "show", f"{backup_ref}:src/a.py").strip() == "X = 9"
    assert _git(repo, "show", f"{backup_ref}:src/local.py").strip() == "LOCAL = 1"
