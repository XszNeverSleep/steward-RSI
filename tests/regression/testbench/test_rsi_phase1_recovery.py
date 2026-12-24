"""Phase-1 RSI recovery mechanisms: Repair / Pivot inner loop, flipped-case retest denoising,
test_feedback propagation in RSILoop, and cross-round FailureLedger cooldown & escalation."""

from __future__ import annotations

import json
import subprocess
import time

import yaml

from personal_agent.evaluation.testbench.adapters import AgentOutcome
from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.versions import VersionCenter
from personal_agent.optimization.backends.base import BackendRun
from personal_agent.optimization.backends.tclaude import HY4_MODEL, TClaudeBackend
from personal_agent.optimization.ledger import FailureLedger
from personal_agent.optimization.optimizer import OptimizerService
from personal_agent.optimization.recovery import majority_verdict, retest_regressed
from personal_agent.optimization.rsi_loop import RSILoop

REL = "src/personal_agent/agents/health/a.py"
BASE_SCOPE = {
    "editable": ["src/personal_agent/agents/**"],
    "forbidden": ["configs/**", "tests/**", "benchmarks/**"],
    "limits": {
        "max_iterations": 2,
        "max_repair_rounds": 1,
        "max_pivot_rounds": 1,
        "max_repair_regressed": 5,
        "max_retest_cases": 8,
    },
}


def _quiet(_msg: str) -> None:
    return None


def _make_repo(tmp_path, monkeypatch, *, scope: dict | None = None, case_count: int = 3):
    root = tmp_path / "repo"
    (root / "src/personal_agent/agents/health").mkdir(parents=True)
    (root / REL).write_text('MODE = "base"\n', encoding="utf-8")
    (root / "configs").mkdir()
    (root / "configs" / "optimization_scope.yaml").write_text(
        yaml.safe_dump(scope or BASE_SCOPE), encoding="utf-8"
    )
    (root / "configs" / "eval_gates.yaml").write_text(
        yaml.safe_dump({"live_eval": {"repeats": 3}}), encoding="utf-8"
    )
    datasets = root / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    rows = [
        Case(
            case_id=f"H2-{i:03d}",
            ability="H2",
            family_id=f"fam-{i:03d}",
            user_input=f"mock-{i}",
            expected_status="success",
            split="train",
        ).model_dump_json()
        for i in range(case_count)
    ]
    (datasets / "demo.jsonl").write_text("\n".join(rows), encoding="utf-8")
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    monkeypatch.setenv("PA_WORKTREE_DIR", str(tmp_path / "wt"))
    return root


# ---------------------------------------------------------------------- unit: FailureLedger
def test_failure_ledger_escalates_ignores_infra_and_resets_on_success(tmp_path):
    ledger = FailureLedger(tmp_path, escalation_threshold=3, scope_escalation_threshold=2)
    cluster = {"cluster_id": "health-content-H2-abc", "module": "health",
               "module_label": "Health Agent", "dimension": "content", "ability": "H2"}

    # Infra failures never count toward escalation.
    for i in range(5):
        entry = ledger.record_failure(
            cluster, source="rsi_loop", ref_id=f"r{i}", parent_version="v0",
            kind="infra", reason="HTTP 429",
        )
    assert entry["consecutive_failures"] == 0
    assert entry["total_infra_failures"] == 5
    assert not entry["escalated"]
    assert ledger.prior_failures_for([cluster["cluster_id"]]) == []

    # Three consecutive non-infra failures escalate the cluster.
    for i in range(2):
        entry = ledger.record_failure(
            cluster, source="rsi_loop", ref_id=f"f{i}", parent_version="v0",
            kind="no_effect", hypothesis=f"hyp-{i}", changed_paths=[REL], reason="未修复",
        )
        assert not entry["escalated"]
    entry = ledger.record_failure(
        cluster, source="rsi_loop", ref_id="f2", parent_version="v0",
        kind="no_effect", hypothesis="hyp-2", changed_paths=[REL], reason="未修复",
    )
    assert entry["escalated"] and entry["consecutive_failures"] == 3
    assert "未修复目标样本" in entry["escalation_reason"]
    assert cluster["cluster_id"] in ledger.escalated_ids()
    assert len(ledger.prior_failures_for([cluster["cluster_id"]])) == 3

    # Scope violations escalate faster (at 2).
    scope_cluster = {"cluster_id": "steward-hard-S1-xyz", "module": "steward",
                     "module_label": "Steward", "dimension": "hard", "ability": "S1"}
    ledger.record_failure(scope_cluster, source="optimizer", ref_id="t1", parent_version="v0",
                          kind="guard_scope", reason="forbidden")
    assert scope_cluster["cluster_id"] not in ledger.escalated_ids()
    s_entry = ledger.record_failure(scope_cluster, source="optimizer", ref_id="t2", parent_version="v0",
                                    kind="guard_scope", reason="forbidden")
    assert s_entry["escalated"] and "受保护范围" in s_entry["escalation_reason"]

    # Success clears consecutive failures and escalation.
    ok = ledger.record_success(cluster, source="rsi_loop", ref_id="ok1", parent_version="v0",
                               commit="abcdef123456", hypothesis="fixed")
    assert not ok["escalated"] and ok["consecutive_failures"] == 0
    assert cluster["cluster_id"] not in ledger.escalated_ids()

    # Manual reset clears escalated scope cluster.
    assert ledger.reset_cluster(scope_cluster["cluster_id"]) is True
    assert scope_cluster["cluster_id"] not in ledger.escalated_ids()


# ---------------------------------------------------------------------- unit: retest denoising
def test_retest_regressed_clears_flaky_candidate_and_early_stops_real_regression():
    assert majority_verdict(["fail", "pass", "pass"]) == "pass"
    assert majority_verdict(["pass", "fail", "fail"]) == "fail"
    assert majority_verdict(["error", "pass"]) == "pass"

    # Case A: candidate had a 1-time fluke fail, passes on retest #2 and #3 -> cleared noise.
    # Case B: genuine regression (cand fails again on #2, base passes again on #2) -> early-stops!
    calls: list[tuple[str, list[str]]] = []
    cand_seq = {"A": ["pass", "pass"], "B": ["fail", "fail"]}
    base_seq = {"A": ["pass", "pass"], "B": ["pass", "pass"]}

    def run_cases(side: str, case_ids: list[str], _label: str) -> dict[str, str]:
        calls.append((side, list(case_ids)))
        seq = cand_seq if side == "cand" else base_seq
        return {cid: seq[cid].pop(0) for cid in case_ids}

    out = retest_regressed(
        ["A", "B"],
        base_verdicts={"A": "pass", "B": "pass", "T": "fail"},
        cand_verdicts={"A": "fail", "B": "fail", "T": "pass"},
        run_cases=run_cases,
        repeats=3,
        max_cases=8,
    )
    assert out["ran"] is True
    assert out["cleared_noise"] == ["A"]
    assert out["confirmed_regressed"] == ["B"]
    assert out["cand_verdicts"]["A"] == "pass"
    assert out["cand_verdicts"]["B"] == "fail"
    # On round #3, B was already decided (2 fails vs 2 passes), so only A ran on candidate!
    assert calls[-1] == ("cand", ["A"])


# ---------------------------------------------------------------------- e2e RSILoop tests
def test_rsi_loop_retest_clears_flaky_regression_and_commits(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch, case_count=3)
    versions = VersionCenter(repo)
    versions.ensure_baseline()
    flaky_hits = {"H2-001": 0}

    class FlakyAdapter:
        def build(self, config: RunConfig):
            root = versions.code_root(config.version_id)
            fixed = 'MODE = "fixed"' in (root / REL).read_text(encoding="utf-8")

            class _A:
                code_root = root

                def supports(self, case):
                    return True

                async def run_case(self, case, recorder):
                    if not fixed:
                        # Baseline: H2-000 fails, H2-001 and H2-002 pass.
                        return AgentOutcome(status="fail" if case.case_id == "H2-000" else "success")
                    if case.case_id == "H2-001":
                        flaky_hits["H2-001"] += 1
                        # Fail once on the first candidate run, pass on subsequent retests.
                        return AgentOutcome(status="fail" if flaky_hits["H2-001"] == 1 else "success")
                    return AgentOutcome(status="success")

            return _A()

    class FixBackend:
        def __init__(self):
            self.last = {}

        async def apply(self, spec, workdir, *, evidence=None, files=None, max_input_bytes=0, log=None):
            (workdir / REL).write_text('MODE = "fixed"\n', encoding="utf-8")
            self.last = {"hypothesis": "fix target", "claimed_edits": [{"path": REL}], "errors": []}
            return BackendRun(ok=True, summary="fix target")

    manager = RunManager(repo, adapter_factory=FlakyAdapter().build, judge_factory=lambda: (None, {}))
    loop = RSILoop(repo, manager, versions, backend_factory=FixBackend,
                   checks=lambda root: {"unit": {"ok": True}}, retest_repeats=3)
    record = loop.iterate("l-flaky", round_no=1, seed=1, batch=3, dataset="demo", progress=_quiet)

    assert record["decision"] == "committed", record
    assert record["retest"]["ran"] is True
    assert record["retest"]["cleared_noise"] == ["H2-001"]
    assert record["regressed"] == []
    assert versions.default_version("experimental") == record["candidate_version"]


def test_rsi_loop_repair_pass_preserves_fix_and_eliminates_regression(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch, case_count=3)
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class Adapter:
        def build(self, config: RunConfig):
            root = versions.code_root(config.version_id)
            text = (root / REL).read_text(encoding="utf-8")

            class _A:
                code_root = root

                def supports(self, case):
                    return True

                async def run_case(self, case, recorder):
                    if 'MODE = "base"' in text:
                        return AgentOutcome(status="fail" if case.case_id == "H2-000" else "success")
                    if 'MODE = "broken_other"' in text:
                        # Fixes H2-000, genuinely regresses H2-001.
                        return AgentOutcome(status="fail" if case.case_id == "H2-001" else "success")
                    if 'MODE = "repaired"' in text:
                        return AgentOutcome(status="success")
                    return AgentOutcome(status="fail")

            return _A()

    seen_calls: list[dict] = []

    class RepairBackend:
        def __init__(self):
            self.last = {}

        async def apply(self, spec, workdir, *, evidence=None, files=None, max_input_bytes=0, log=None):
            current = (workdir / REL).read_text(encoding="utf-8")
            seen_calls.append({"current": current, "evidence": evidence})
            if (evidence or {}).get("repair_feedback"):
                assert 'MODE = "broken_other"' in current, "Repair 必须基于候选 commit 继续改，不能回退到基线"
                assert "H2-001" in evidence["repair_feedback"]["regressed_case_ids"]
                (workdir / REL).write_text('MODE = "repaired"\n', encoding="utf-8")
                self.last = {"hypothesis": "消除 H2-001 退化", "claimed_edits": [{"path": REL}], "errors": []}
            else:
                (workdir / REL).write_text('MODE = "broken_other"\n', encoding="utf-8")
                self.last = {"hypothesis": "修复 H2-000", "claimed_edits": [{"path": REL}], "errors": []}
            return BackendRun(ok=True, summary=self.last["hypothesis"])

    manager = RunManager(repo, adapter_factory=Adapter().build, judge_factory=lambda: (None, {}))
    loop = RSILoop(repo, manager, versions, backend_factory=RepairBackend,
                   checks=lambda root: {"unit": {"ok": True}}, retest_repeats=1)
    record = loop.iterate("l-repair", round_no=1, seed=2, batch=3, dataset="demo", progress=_quiet)

    assert record["decision"] == "committed", record
    assert len(seen_calls) == 2
    assert [step["phase"] for step in record["recovery"]] == ["initial", "repair-1"]
    assert record["recovery"][0]["outcome"] == "rejected"
    assert record["recovery"][1]["outcome"] == "committed"
    assert versions.default_version("experimental") == record["candidate_version"]


def test_rsi_loop_pivot_pass_resets_to_baseline_with_failed_attempts(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch, case_count=3)
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class Adapter:
        def build(self, config: RunConfig):
            root = versions.code_root(config.version_id)
            text = (root / REL).read_text(encoding="utf-8")

            class _A:
                code_root = root

                def supports(self, case):
                    return True

                async def run_case(self, case, recorder):
                    if 'MODE = "pivoted_fix"' in text:
                        return AgentOutcome(status="success")
                    # Both base and ineffective fail H2-000.
                    return AgentOutcome(status="fail" if case.case_id == "H2-000" else "success")

            return _A()

    seen_calls: list[dict] = []

    class PivotBackend:
        def __init__(self):
            self.last = {}

        async def apply(self, spec, workdir, *, evidence=None, files=None, max_input_bytes=0, log=None):
            current = (workdir / REL).read_text(encoding="utf-8")
            seen_calls.append({"current": current, "evidence": evidence})
            if (evidence or {}).get("pivot_feedback"):
                assert 'MODE = "base"' in current, "Pivot 必须回退到基线重新改"
                failed = evidence["pivot_feedback"]["failed_attempts"]
                assert failed and failed[0]["hypothesis"] == "无效尝试"
                (workdir / REL).write_text('MODE = "pivoted_fix"\n', encoding="utf-8")
                self.last = {"hypothesis": "换方向修复", "claimed_edits": [{"path": REL}], "errors": []}
            else:
                (workdir / REL).write_text('MODE = "ineffective"\n', encoding="utf-8")
                self.last = {"hypothesis": "无效尝试", "claimed_edits": [{"path": REL}], "errors": []}
            return BackendRun(ok=True, summary=self.last["hypothesis"])

    manager = RunManager(repo, adapter_factory=Adapter().build, judge_factory=lambda: (None, {}))
    loop = RSILoop(repo, manager, versions, backend_factory=PivotBackend,
                   checks=lambda root: {"unit": {"ok": True}}, retest_repeats=1)
    record = loop.iterate("l-pivot", round_no=1, seed=3, batch=3, dataset="demo", progress=_quiet)

    assert record["decision"] == "committed", record
    assert len(seen_calls) == 2
    assert [step["phase"] for step in record["recovery"]] == ["initial", "pivot-1"]


def test_rsi_loop_passes_test_feedback_on_unit_test_failure(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch, case_count=2)
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class Adapter:
        def build(self, config: RunConfig):
            root = versions.code_root(config.version_id)
            ok = 'MODE = "passes_tests"' in (root / REL).read_text(encoding="utf-8")

            class _A:
                code_root = root

                def supports(self, case):
                    return True

                async def run_case(self, case, recorder):
                    return AgentOutcome(status="success" if ok else "fail")

            return _A()

    class TestAwareBackend:
        def __init__(self):
            self.last = {}

        async def apply(self, spec, workdir, *, evidence=None, files=None, max_input_bytes=0, log=None):
            tf = (evidence or {}).get("test_feedback")
            if tf:
                assert tf[0]["suite"] == "unit" and "AssertionError" in tf[0]["tail"]
                (workdir / REL).write_text('MODE = "passes_tests"\n', encoding="utf-8")
            else:
                (workdir / REL).write_text('MODE = "breaks_tests"\n', encoding="utf-8")
            self.last = {"hypothesis": "fix", "claimed_edits": [{"path": REL}], "errors": []}
            return BackendRun(ok=True, summary="fix")

    def checks(root):
        ok = 'MODE = "passes_tests"' in (root / REL).read_text(encoding="utf-8")
        return {"unit": {"ok": ok, "seconds": 0.1, "tail": "" if ok else "AssertionError: bad value"}}

    manager = RunManager(repo, adapter_factory=Adapter().build, judge_factory=lambda: (None, {}))
    loop = RSILoop(repo, manager, versions, backend_factory=TestAwareBackend, checks=checks, retest_repeats=1)
    record = loop.iterate("l-tf", round_no=1, seed=1, batch=2, dataset="demo", progress=_quiet)

    assert record["decision"] == "committed", record
    assert len(record["attempts"]) == 2
    assert record["attempts"][0]["tests"][0]["suite"] == "unit"


def test_rsi_loop_ledger_injects_prior_failures_and_escalates(tmp_path, monkeypatch):
    scope = dict(BASE_SCOPE, limits={"max_iterations": 1, "max_repair_rounds": 0, "max_pivot_rounds": 0})
    repo = _make_repo(tmp_path, monkeypatch, scope=scope, case_count=2)
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class AlwaysFailAdapter:
        def build(self, config: RunConfig):
            root = versions.code_root(config.version_id)

            class _A:
                code_root = root

                def supports(self, case):
                    return True

                async def run_case(self, case, recorder):
                    return AgentOutcome(status="fail")

            return _A()

    seen_prior: list[list[dict]] = []

    class NoEffectBackend:
        def __init__(self):
            self.last = {}

        async def apply(self, spec, workdir, *, evidence=None, files=None, max_input_bytes=0, log=None):
            seen_prior.append(list((evidence or {}).get("prior_failures") or []))
            (workdir / REL).write_text(f'MODE = "try-{len(seen_prior)}"\n', encoding="utf-8")
            self.last = {"hypothesis": f"尝试-{len(seen_prior)}", "claimed_edits": [{"path": REL}], "errors": []}
            return BackendRun(ok=True, summary=self.last["hypothesis"])

    ledger = FailureLedger(repo, escalation_threshold=2)
    manager = RunManager(repo, adapter_factory=AlwaysFailAdapter().build, judge_factory=lambda: (None, {}))
    loop = RSILoop(repo, manager, versions, backend_factory=NoEffectBackend,
                   checks=lambda root: {"unit": {"ok": True}}, ledger=ledger, retest_repeats=1)

    r1 = loop.iterate("l-esc", round_no=1, seed=1, batch=2, dataset="demo", progress=_quiet)
    assert r1["decision"] == "rejected" and not r1.get("escalated_now")
    assert seen_prior[0] == []

    r2 = loop.iterate("l-esc", round_no=2, seed=1, batch=2, dataset="demo", progress=_quiet)
    assert r2["decision"] == "rejected"
    assert len(seen_prior[1]) == 1 and seen_prior[1][0]["hypothesis"] == "尝试-1"
    assert r2.get("escalated_now") and len(r2["escalated_now"]) == 1

    # Round 3: all actionable clusters are escalated -> stops early without invoking backend!
    r3 = loop.iterate("l-esc", round_no=3, seed=1, batch=2, dataset="demo", progress=_quiet)
    assert r3["decision"] == "escalated"
    assert len(seen_prior) == 2
    assert r3["escalations"]


# ---------------------------------------------------------------------- e2e OptimizerService test
def _tclaude_json(payload: dict) -> str:
    return json.dumps({
        "type": "result",
        "is_error": False,
        "result": json.dumps(payload, ensure_ascii=False),
        "num_turns": 2,
        "total_cost_usd": 0.01,
        "permission_denials": [],
        "modelUsage": {HY4_MODEL: {"inputTokens": 1, "outputTokens": 1}},
    })


def test_optimizer_targeted_repair_recovers_and_passes_gate(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch, case_count=3)
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class Adapter:
        def __init__(self, config: RunConfig):
            self.code_root = versions.code_root(config.version_id)
            self.text = (self.code_root / REL).read_text(encoding="utf-8")

        def supports(self, case):
            return True

        async def run_case(self, case, recorder):
            if 'MODE = "base"' in self.text:
                # H2-000 & H2-001 fail on baseline? Make H2-000 fail, H2-001 & H2-002 pass,
                # except wait: targeted cases are failed_case_ids of the cluster.
                # To have a regression inside targeted cases, make H2-000 fail (so H2-000 is in cluster),
                # and make H2-001 inconclusive in baseline? No, even cleaner: test pivot inside targeted!
                return AgentOutcome(status="fail" if case.case_id == "H2-000" else "success")
            if 'MODE = "ineffective"' in self.text:
                return AgentOutcome(status="fail" if case.case_id == "H2-000" else "success")
            if 'MODE = "fixed_all"' in self.text:
                return AgentOutcome(status="success")
            return AgentOutcome(status="fail")

    calls: list[dict] = []

    async def fake_tclaude(cmd, stdin, cwd, env):
        data = json.loads(stdin.split("任务数据（JSON）：\n", 1)[1])
        calls.append(data)
        if (data.get("evidence") or {}).get("pivot_feedback"):
            (cwd / REL).write_text('MODE = "fixed_all"\n', encoding="utf-8")
            return 0, _tclaude_json({"hypothesis": "pivot 修复", "claimed_edits": [{"path": REL}]}), ""
        (cwd / REL).write_text('MODE = "ineffective"\n', encoding="utf-8")
        return 0, _tclaude_json({"hypothesis": "初版无效", "claimed_edits": [{"path": REL}]}), ""

    manager = RunManager(repo, adapter_factory=Adapter, judge_factory=lambda: (None, {}))
    source_run = manager.run_blocking(RunConfig(dataset="demo", agent="health", split="train", version_id="v0"))
    summary = manager.verifier_summary(source_run)["round"]
    cid = summary["clusters"][0]["cluster_id"]

    ledger = FailureLedger(repo)
    service = OptimizerService(
        repo, manager, versions,
        backend_factory=lambda: TClaudeBackend(runner=fake_tclaude),
        checks=lambda root: {"unit": {"ok": True}},
        ledger=ledger,
        retest_repeats=1,
    )
    task_id = service.start({"run_id": source_run, "clusters": [cid]})["task_id"]
    deadline = time.monotonic() + 30
    while service.running and time.monotonic() < deadline:
        time.sleep(0.02)

    task = service.get(task_id)
    assert task["state"] == "evaluated", task.get("error")
    assert len(calls) == 2
    assert calls[1]["evidence"]["pivot_feedback"]["failed_attempts"][0]["hypothesis"] == "初版无效"
    assert task["recovery"][0]["mode"] == "pivot-1"
    assert task["gate"]["experimental_ok"] and task["gate"]["release_ok"]
    assert ledger.get(cid)["total_successes"] == 1


def test_optimizer_full_train_retest_clears_flaky_regression(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path, monkeypatch, case_count=3)
    versions = VersionCenter(repo)
    versions.ensure_baseline()
    flaky_hits = {"H2-001": 0}

    class FlakyFullAdapter:
        def __init__(self, config: RunConfig):
            self.code_root = versions.code_root(config.version_id)
            self.fixed = 'MODE = "fixed_all"' in (self.code_root / REL).read_text(encoding="utf-8")

        def supports(self, case):
            return True

        async def run_case(self, case, recorder):
            if not self.fixed:
                return AgentOutcome(status="fail" if case.case_id == "H2-000" else "success")
            if case.case_id == "H2-001":
                flaky_hits["H2-001"] += 1
                return AgentOutcome(status="fail" if flaky_hits["H2-001"] == 1 else "success")
            return AgentOutcome(status="success")

    async def fake_tclaude(cmd, stdin, cwd, env):
        (cwd / REL).write_text('MODE = "fixed_all"\n', encoding="utf-8")
        return 0, _tclaude_json({"hypothesis": "fix target", "claimed_edits": [{"path": REL}]}), ""

    manager = RunManager(repo, adapter_factory=FlakyFullAdapter, judge_factory=lambda: (None, {}))
    source_run = manager.run_blocking(RunConfig(dataset="demo", agent="health", split="train", version_id="v0"))
    summary = manager.verifier_summary(source_run)["round"]
    cid = summary["clusters"][0]["cluster_id"]

    service = OptimizerService(
        repo, manager, versions,
        backend_factory=lambda: TClaudeBackend(runner=fake_tclaude),
        checks=lambda root: {"unit": {"ok": True}},
        retest_repeats=3,
    )
    task_id = service.start({"run_id": source_run, "clusters": [cid]})["task_id"]
    deadline = time.monotonic() + 30
    while service.running and time.monotonic() < deadline:
        time.sleep(0.02)

    task = service.get(task_id)
    assert task["state"] == "evaluated", task.get("error")
    assert task["evaluation"]["retest"]["ran"] is True
    assert task["evaluation"]["retest"]["cleared_noise"] == ["H2-001"]
    assert task["gate"]["experimental_ok"] and task["gate"]["release_ok"]

