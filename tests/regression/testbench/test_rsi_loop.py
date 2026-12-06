"""Automatic RSI round: sampling, baseline/candidate comparison, and commit-on-improvement."""

import json
import subprocess

import yaml

from personal_agent.evaluation.testbench.adapters import AgentOutcome
from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.versions import VersionCenter
from personal_agent.optimization.backends.base import BackendRun
from personal_agent.optimization.rsi_loop import (
    CONCURRENCY,
    JUDGE_CONCURRENCY,
    RSILoop,
    compare,
    pass_counts,
    sample_cases,
)

SCOPE = {
    "editable": ["src/personal_agent/agents/**"],
    "forbidden": ["configs/**", "tests/**", "benchmarks/**"],
    "limits": {"max_iterations": 1},
}
REL = "src/personal_agent/agents/health/a.py"


def test_sampling_is_reproducible_and_never_takes_acceptance_cases(tmp_path):
    rows = [Case(case_id=f"H2-{i:03d}", ability="H2", family_id=f"f{i}", user_input="m",
                 split="train" if i < 20 else "test",
                 access="optimizer_visible" if i < 20 else "acceptance_only").model_dump_json()
            for i in range(30)]
    datasets = tmp_path / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    (datasets / "demo.jsonl").write_text("\n".join(rows), encoding="utf-8")

    first = sample_cases(tmp_path, "demo", 5, seed=7)
    assert first == sample_cases(tmp_path, "demo", 5, seed=7)
    assert first != sample_cases(tmp_path, "demo", 5, seed=8)
    assert len(first) == 5 and all(int(cid[3:]) < 20 for cid in first)


def test_sampling_never_takes_unimplemented_abilities(tmp_path):
    rows = [Case(case_id=f"R1-{i:03d}", ability="R1", family_id=f"r{i}", user_input="m",
                 split="train").model_dump_json() for i in range(20)]
    rows += [Case(case_id=f"H2-{i:03d}", ability="H2", family_id=f"h{i}", user_input="m",
                  split="train").model_dump_json() for i in range(20)]
    datasets = tmp_path / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    (datasets / "demo.jsonl").write_text("\n".join(rows), encoding="utf-8")

    picked = sample_cases(tmp_path, "demo", 5, seed=1)
    assert len(picked) == 5 and not any(cid.startswith("R1") for cid in picked)


def test_pass_counts_reads_verdicts_and_ignores_infra_errors():
    rows = [{"case_id": "a", "verdict": "pass"}, {"case_id": "b", "verdict": "fail"},
            {"case_id": "c", "verdict": "pass"}, {"case_id": "d", "verdict": "error"}]
    assert pass_counts(rows) == (2, {"a": "pass", "b": "fail", "c": "pass", "d": "error"})


def test_compare_uses_only_cases_with_a_verdict_on_both_sides():
    base = {"a": "pass", "b": "fail", "c": "fail", "d": "pass", "x": "error"}
    cand = {"a": "pass", "b": "pass", "c": "fail", "d": "error", "y": "pass"}
    result = compare(base, cand)
    assert result["shared"] == ["a", "b", "c"]
    assert (result["base_pass"], result["candidate_pass"]) == (1, 2)
    assert result["fixed"] == ["b"] and result["regressed"] == []
    assert result["excluded"] == ["d", "x", "y"]  # errors and one-sided cases never decide a round


def _repo(tmp_path, monkeypatch, cases: int = 3):
    root = tmp_path / "repo"
    (root / "src/personal_agent/agents/health").mkdir(parents=True)
    (root / REL).write_text("X = 1\n", encoding="utf-8")
    (root / "configs").mkdir()
    (root / "configs" / "optimization_scope.yaml").write_text(yaml.safe_dump(SCOPE), encoding="utf-8")
    datasets = root / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    rows = [Case(case_id=f"H2-{i:03d}", ability="H2", family_id=f"fam-{i:03d}", user_input="mock",
                 expected_status="success", split="train").model_dump_json() for i in range(cases)]
    (datasets / "demo.jsonl").write_text("\n".join(rows), encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    monkeypatch.setenv("PA_WORKTREE_DIR", str(tmp_path / "wt"))
    return root


class Adapter:
    """The mocked agent: every sampled case fails until the candidate code is applied."""

    def __init__(self, versions: VersionCenter):
        self.versions = versions

    def build(self, config: RunConfig):
        root = self.versions.code_root(config.version_id)
        fixed = (root / REL).read_text(encoding="utf-8") == "X = 2\n\n"

        class _A:
            code_root = root

            def supports(self, case):
                return True

            async def run_case(self, case, recorder):
                return AgentOutcome(status="success" if fixed else "fail")

        return _A()


class FakeBackend:
    def __init__(self, write_fix: bool = True):
        self.write_fix = write_fix
        self.last = {}

    async def apply(self, spec, workdir, *, evidence=None, files=None, max_input_bytes=0, log=None):
        if self.write_fix:
            (workdir / REL).write_text("X = 2\n\n", encoding="utf-8")
        self.last = {"hypothesis": "修复", "usage": {"cost_usd": 0.01}, "errors": [],
                     "claimed_edits": [{"path": REL}]}
        return BackendRun(ok=True, summary="修复")


def _loop(repo, *, backend, checks=lambda root: {"unit": {"ok": True}}):
    versions = VersionCenter(repo)
    versions.ensure_baseline()
    manager = RunManager(repo, adapter_factory=Adapter(versions).build, judge_factory=lambda: (None, {}))
    return RSILoop(repo, manager, versions, backend_factory=lambda: backend, checks=checks), versions


def _quiet(_message):
    return None


def test_round_commits_only_when_more_cases_pass(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    loop, versions = _loop(repo, backend=FakeBackend())
    record = loop.iterate("l-test", round_no=1, seed=3, batch=3, dataset="demo", progress=_quiet)

    assert record["decision"] == "committed", record
    assert record["candidate_pass"] > record["base_pass"]
    assert record["fixed"] and not record["regressed"]
    branch = subprocess.run(["git", "-C", str(repo), "rev-parse", "refs/heads/rsi/auto-l-test"],
                            capture_output=True, text=True, check=True).stdout.strip()
    assert branch == record["commit"]
    assert versions.default_version("experimental") == record["candidate_version"]

    base = json.loads((repo / "artifacts/testbench/runs" / record["base_run"] / "manifest.json").read_text())
    cand = json.loads((repo / "artifacts/testbench/runs" / record["candidate_run"] / "manifest.json").read_text())
    for manifest in (base, cand):
        assert manifest["config"]["thinking_enabled"] is False
        assert manifest["config"]["concurrency"] == CONCURRENCY == 8
        assert manifest["config"]["judge_concurrency"] == JUDGE_CONCURRENCY == 2
        assert manifest["config"]["case_ids"] == record["case_ids"]
    assert not list((tmp_path / "wt" / "candidates").iterdir())
    log = (repo / "artifacts/testbench/rsi/loop/l-test.jsonl").read_text().splitlines()
    assert len(log) == 1 and json.loads(log[0])["decision"] == "committed"


def test_round_without_improvement_leaves_the_branch_untouched(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    loop, versions = _loop(repo, backend=FakeBackend(write_fix=False))
    record = loop.iterate("l-test", round_no=1, seed=3, batch=3, dataset="demo", progress=_quiet)

    # No file change means no compliant candidate, so the round stops before the baseline is judged.
    assert record["decision"] == "rejected" and record["reason"]
    assert "candidate_pass" not in record
    assert versions.default_version("experimental") == versions.default_version("approved")
    branch = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "refs/heads/rsi/auto-l-test"],
                            capture_output=True, check=False)
    assert branch.returncode != 0


def test_each_sample_starts_with_empty_memory(tmp_path, monkeypatch):
    from personal_agent.evaluation.testbench.steward_adapter import StewardHarness

    seen = []
    harness = StewardHarness(lambda h, m: _Registry(h, m, seen), lambda request, models, tracer: None)
    assert harness.memory.view()["facts"] == {} and harness.health.profile == {}
    assert seen and seen[0][0] == {} and seen[0][1] == {}


class _Registry:
    def __init__(self, health, memory, seen):
        seen.append((dict(health.profile), dict(memory.view().get("facts") or {})))

    def has(self, agent_id):
        return False


def test_failing_tests_block_the_commit(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch)
    loop, versions = _loop(repo, backend=FakeBackend(), checks=lambda root: {"unit": {"ok": False}})
    record = loop.iterate("l-test", round_no=1, seed=3, batch=3, dataset="demo", progress=_quiet)

    assert record["decision"] == "rejected"
    assert versions.default_version("experimental") == versions.default_version("approved")
