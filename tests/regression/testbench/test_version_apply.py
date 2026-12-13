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
