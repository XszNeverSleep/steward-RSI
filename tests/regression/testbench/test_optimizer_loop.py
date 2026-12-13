"""Optimizer guards, tclaude (HY4) backend, change report, gate and version center (real git)."""

import asyncio
import json
import os
import subprocess
import time

import pytest
import yaml

from personal_agent.evaluation import candidate_gate
from personal_agent.evaluation.testbench.adapters import AgentOutcome
from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.versions import VersionCenter, VersionError
from personal_agent.optimization.backends.tclaude import HY4_MODEL, TClaudeBackend
from personal_agent.optimization.guards import check_diff, scope_violations
from personal_agent.optimization.optimizer import OptimizerService


def test_optimizer_regressions_are_tagged_apart_from_manual_training_runs():
    from personal_agent.evaluation.testbench.runner import run_origin

    assert RunConfig(dataset="cases_v4").origin == "manual"
    service = object.__new__(OptimizerService)
    task = {"task_id": "t-abc123", "dataset": "cases_v4", "agent": "steward"}
    for label in ("定向回归·父版本", "定向回归·候选", "完整训练回归"):
        config = service._run_config(task, "v1", case_ids=["H2-01"], label=label)
        assert config.origin == "optimizer"
        assert config.label == f"t-abc123 {label}"

    # Manifests written before `origin` existed are classified by label, not lumped into training.
    assert run_origin({"label": "t-1172b5c8 定向回归·候选"}) == "optimizer"
    assert run_origin({"label": "t-1172b5c8 完整训练回归"}) == "optimizer"
    assert run_origin({"label": "Steward 端到端 · 全量训练集 · 开启裁判"}) == "manual"
    assert run_origin({}) == "manual"
    assert run_origin({"origin": "manual", "label": "t-1172b5c8 定向回归·候选"}) == "manual"
from personal_agent.optimization.report import consistency, file_changes, flowcharts
from personal_agent.optimization.spec_builder import (
    MAX_CONTEXT_FILES,
    context_files,
    spec_from_clusters,
)
from personal_agent.optimization.triage import select_clusters
from personal_agent.optimization.workspace import CandidateWorkspace

SCOPE = {
    "editable": ["src/personal_agent/agents/**"],
    "editable_with_full_regression": ["src/personal_agent/runtime/tools/**"],
    "forbidden": ["src/personal_agent/verification/**", "configs/**", "tests/**"],
    "review_required": ["src/personal_agent/agents/steward/memory.py"],
    "limits": {"max_changed_files": 3},
}


def test_scope_violations():
    assert scope_violations(["src/personal_agent/agents/health/x.py"], SCOPE["editable"], SCOPE["forbidden"]) == []
    bad = scope_violations(["configs/models.yaml", "src/personal_agent/cli/x.py", "../etc"],
                           SCOPE["editable"], SCOPE["forbidden"])
    assert len(bad) == 3


def test_guard_blocks_secrets_and_model_params_and_flags_review():
    lines = [
        "diff --git a/src/personal_agent/agents/health/a.py b/src/personal_agent/agents/health/a.py",
        "--- a/src/personal_agent/agents/health/a.py",
        "+++ b/src/personal_agent/agents/health/a.py",
        "@@ -1 +1,2 @@ def plan",
        '+params = {"temperature": 0.9}',
        "+key = 'sk-abcdefghijklmnopqrstuvwxyz'",
        "--- a/src/personal_agent/agents/steward/memory.py",
        "+++ b/src/personal_agent/agents/steward/memory.py",
        "@@ -1 +1 @@",
        "+    ConfirmationVault()",
    ]
    diff = "\n".join(lines)
    report = check_diff(diff, ["src/personal_agent/agents/health/a.py", "src/personal_agent/agents/steward/memory.py"], SCOPE)
    assert report.blocked
    assert any("密钥" in h for h in report.hard) and any("推理参数" in h for h in report.hard)
    assert any("ConfirmationVault" in r for r in report.review)
    assert any("memory.py" in r for r in report.review)


def test_run_process_streams_stdout_to_the_log(tmp_path):
    """A prior version unpacked gather() in the wrong order and crashed on every real run."""
    import sys

    from personal_agent.optimization.backends.tclaude import last_result, run_process

    script = tmp_path / "emit.py"
    script.write_text(
        "import json, sys\nsys.stdin.read()\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': []}}))\n"
        "print(json.dumps({'type': 'result', 'is_error': False, 'result': '{}'}))\n"
        "print('warn', file=sys.stderr)\n", encoding="utf-8")
    log = tmp_path / "run.log"
    code, out, err = asyncio.run(run_process([sys.executable, str(script)], "brief", tmp_path, {}, log=log))

    assert code == 0 and err.strip() == "warn"
    assert last_result(out) == {"type": "result", "is_error": False, "result": "{}"}
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


def test_run_process_kills_the_whole_group_on_cancel(tmp_path):
    """tclaude is a wrapper: killing only the direct child leaves the CLI holding stdout."""
    import signal

    from personal_agent.optimization.backends.tclaude import run_process

    script = tmp_path / "wrap.sh"
    child = tmp_path / "child.pid"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {child}\nwait\n", encoding="utf-8")
    script.chmod(0o755)

    async def main():
        task = asyncio.create_task(run_process([str(script)], "", tmp_path, {}))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if child.exists() and child.read_text().strip():
                break
        pid = int(child.read_text().strip())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        return pid

    pid = asyncio.run(main())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, signal.SIG_DFL)  # the grandchild is gone, not orphaned


def tclaude_result(payload: dict, *, model: str = HY4_MODEL) -> str:
    return json.dumps({"type": "result", "is_error": False, "result": json.dumps(payload, ensure_ascii=False),
                       "num_turns": 3, "total_cost_usd": 0.01, "permission_denials": [],
                       "modelUsage": {model: {"inputTokens": 1, "outputTokens": 1}}})


class FakeTClaude:
    """Stands in for the `tclaude -p` process: edits files in cwd, prints the result JSON."""

    def __init__(self, act):
        self.act = act
        self.calls = []

    async def __call__(self, cmd, stdin, cwd, env):
        self.calls.append({"cmd": cmd, "brief": stdin, "cwd": cwd, "env": env})
        data = json.loads(stdin.split("任务数据（JSON）：\n", 1)[1])
        return 0, self.act(cwd, data), ""


def _init_git(root):
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_tclaude_backend_runs_hy4_headless_with_scoped_permissions(tmp_path, monkeypatch):
    route = "src/personal_agent/agents/steward/prompts/route.md"
    (tmp_path / route).parent.mkdir(parents=True)
    (tmp_path / route).write_text("路由规则\n", encoding="utf-8")
    _init_git(tmp_path)
    monkeypatch.setenv("TOKENLINK_API_KEY", "secret")

    def act(cwd, data):
        assert data["suggested_files"] == [route]
        (cwd / route).write_text("路由规则\n新增规则\n", encoding="utf-8")
        return tclaude_result({"hypothesis": "补充路由规则", "claimed_edits": [{"path": route}]})

    runner = FakeTClaude(act)
    spec = spec_from_clusters([], run_id="r", scope_config=SCOPE, baseline_version="abc", task_id="t-00000001")
    backend = TClaudeBackend(runner=runner)
    run = asyncio.run(backend.apply(spec, tmp_path, evidence={"clusters": []}, files=[route]))
    assert run.ok and backend.last["applied"] == [{"path": route}]
    call = runner.calls[0]
    cmd = call["cmd"]
    assert cmd[cmd.index("--model") + 1] == HY4_MODEL
    allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
    assert "Bash" not in allowed and "Bash" in cmd[cmd.index("--disallowedTools"):]
    deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
    assert "Read(./benchmarks/**)" in deny and "Edit(./configs/**)" in deny
    assert "TOKENLINK_API_KEY" not in call["env"]
    assert "reference_answer" not in call["brief"]


def test_tclaude_backend_rejects_a_run_that_used_another_model(tmp_path):
    rel = "src/personal_agent/agents/health/a.py"
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text("X = 1\n", encoding="utf-8")
    _init_git(tmp_path)

    def act(cwd, data):
        (cwd / rel).write_text("X = 2\n", encoding="utf-8")
        return tclaude_result({"hypothesis": "h"}, model="claude-opus-5-5[1m]")

    spec = spec_from_clusters([], run_id="r", scope_config=SCOPE, baseline_version="abc", task_id="t-00000002")
    backend = TClaudeBackend(runner=FakeTClaude(act))
    run = asyncio.run(backend.apply(spec, tmp_path, files=[]))
    assert not run.ok and "HY4" in backend.last["errors"][0]


def test_context_files_keep_ability_prompts_of_the_cluster(tmp_path):
    prompts = tmp_path / "src/personal_agent/agents/financial/prompts"
    prompts.mkdir(parents=True)
    for name in ("f1_explain", "f1_extract", "f2_explain", "f2_extract",
                 "f3_explain", "f3_extract", "f4_explain", "f4_extract"):
        (prompts / f"{name}.md").write_text(f"{name}\n", encoding="utf-8")
    base = tmp_path / "src/personal_agent/agents/financial"
    (base / "agent.py").write_text("x = 1\n", encoding="utf-8")
    (base / "questions.py").write_text("y = 2\n", encoding="utf-8")

    files = context_files(tmp_path, [{"module": "financial", "ability": "F4"}])
    assert "src/personal_agent/agents/financial/prompts/f4_explain.md" in files
    assert "src/personal_agent/agents/financial/prompts/f4_extract.md" in files
    assert len(files) <= MAX_CONTEXT_FILES

    # 具体能力目录优先于整个 financial 根目录：F7 的实现文件必须进上下文。
    market = base / "market"
    market.mkdir()
    (market / "service.py").write_text("z = 3\n", encoding="utf-8")
    f7 = context_files(tmp_path, [{"module": "financial", "ability": "F7"}])
    assert "src/personal_agent/agents/financial/market/service.py" in f7
    assert len(f7) <= MAX_CONTEXT_FILES

    # 其他能力簇仍按自己的能力取模板，不会互相挤占。
    other = context_files(tmp_path, [{"module": "financial", "ability": "F2"}])
    assert "src/personal_agent/agents/financial/prompts/f2_extract.md" in other
    assert "src/personal_agent/agents/financial/prompts/f4_explain.md" not in other[:2]


def test_triage_refuses_acceptance_and_skips_infra():
    with pytest.raises(ValueError):
        select_clusters({"optimizer_visible": False, "clusters": []})
    picked = select_clusters({"optimizer_visible": True, "clusters": [
        {"module": "infra", "count": 3, "inconclusive": 0},
        {"module": "verifier", "count": 2, "inconclusive": 2},
        {"module": "health", "count": 2, "inconclusive": 0}]})
    assert [c["module"] for c in picked] == ["health"]


def test_report_from_real_diff():
    diff = ("--- a/src/personal_agent/agents/health/prompts/plan.md\n+++ b/src/personal_agent/agents/health/prompts/plan.md\n"
            "@@ -1 +1,2 @@ 健康规划器\n+新规则\n")
    changes = file_changes(diff)
    assert changes[0]["kind"] == "提示词模板" and changes[0]["added"] == 1
    assert "changed" in flowcharts(changes)["after"]
    assert consistency([], ["a.py"])["consistent"] is False


def _row(cid, verdict, ability="H2", hard=False):
    return {"case_id": cid, "verdict": verdict, "ability": ability, "dimensions": {"hard": "fail"} if hard else {}}


def test_gate_experimental_and_release():
    base = [_row("a", "pass"), _row("b", "fail")]
    cand = [_row("a", "pass"), _row("b", "pass")]
    summary = {"planned": 2, "done": 2, "pending_input": 0, "verdicts": {"pass": 2}}
    ok = candidate_gate.evaluate(guard={"blocked": False}, tests={"unit": {"ok": True}}, baseline_rows=base,
                                 candidate_rows=cand, candidate_summary=summary)
    assert ok["experimental_ok"] and ok["release_ok"]
    not_released = candidate_gate.evaluate(
        guard={"blocked": False}, tests={"unit": {"ok": True}}, baseline_rows=base, candidate_rows=cand,
        candidate_summary=summary | {"verdicts": {"pass": 1, "fail": 1}},
    )
    assert not_released["experimental_ok"] and not not_released["release_ok"]
    worse = candidate_gate.evaluate(guard={"blocked": False}, tests={"unit": {"ok": True}}, baseline_rows=base,
                                    candidate_rows=[_row("a", "fail", hard=True), _row("b", "pass")],
                                    candidate_summary=summary)
    assert not worse["experimental_ok"]


def test_replay_baseline_uses_the_human_verdict_when_present():
    base = [
        {"case_id": "a", "verdict": "pass", "human_verdict": "fail", "ability": "H2", "dimensions": {}},
        {"case_id": "b", "verdict": "pass", "human_verdict": "pass", "ability": "H2", "dimensions": {}},
        {"case_id": "c", "verdict": "fail", "ability": "H2", "dimensions": {}},
        {"case_id": "d", "verdict": "pass", "human_verdict": "fail", "ability": "H2", "dimensions": {}},
    ]
    cand = [
        {"case_id": "a", "verdict": "pass", "ability": "H2", "dimensions": {}},
        {"case_id": "b", "verdict": "fail", "ability": "H2", "dimensions": {}},
        {"case_id": "c", "verdict": "pass", "ability": "H2", "dimensions": {}},
        {"case_id": "d", "verdict": "fail", "ability": "H2", "dimensions": {}},
    ]
    result = candidate_gate.targeted_result(base, cand)
    # A machine-pass the human failed is a real baseline failure: fixing it counts, not fixing it stays failing.
    assert result["fixed"] == ["a", "c"]
    assert result["regressed"] == ["b"]
    assert result["still_failing"] == ["d"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "src/personal_agent/agents/health").mkdir(parents=True)
    (root / "src/personal_agent/agents/health/a.py").write_text("X = 1\n", encoding="utf-8")
    (root / "configs").mkdir()
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / "src/personal_agent/agents/health/a.py").write_text("X = 2  # uncommitted\n", encoding="utf-8")
    monkeypatch.setenv("PA_WORKTREE_DIR", str(tmp_path / "wt"))
    return root


def test_version_center_snapshot_candidate_decide_rollback(repo):
    vc = VersionCenter(repo)
    state = vc.ensure_baseline()
    v0 = state["versions"]["v0"]
    status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
    assert "a.py" in status  # user's working tree / index untouched
    assert (vc.code_root("v0") / "src/personal_agent/agents/health/a.py").read_text().startswith("X = 2")

    cand = vc.new_candidate(parent="v0", task={"task_id": "t-1"})
    ws = CandidateWorkspace(repo, v0["commit"], cand["candidate_id"][2:] + "-a1", iteration="abc123")
    root = ws.create()
    (root / "src/personal_agent/agents/health/a.py").write_text("X = 3\n", encoding="utf-8")
    assert ws.changed_paths() == ["src/personal_agent/agents/health/a.py"]
    commit = ws.commit("rsi test")
    ws.discard()
    vid = vc.register_candidate_version(cand["candidate_id"], commit, "h")
    assert "X = 3" in vc.diff(vid)

    with pytest.raises(VersionError):  # not evaluated yet
        vc.decide(cand["candidate_id"], action="update", evaluated_commit=commit)
    vc.update_candidate(cand["candidate_id"], state="evaluated", gate={"experimental_ok": True, "release_ok": False})
    with pytest.raises(VersionError):  # wrong diff confirmed
        vc.decide(cand["candidate_id"], action="update", evaluated_commit="0" * 40)
    with pytest.raises(VersionError):  # release gate not met
        vc.decide(cand["candidate_id"], action="update", mode="approved", evaluated_commit=commit)
    res = vc.decide(cand["candidate_id"], action="update", mode="experimental", evaluated_commit=commit)
    assert res["pointers"]["experimental"] == vid and res["pointers"]["approved"] == "v0"
    with pytest.raises(VersionError):
        vc.decide(cand["candidate_id"], action="discard")

    vc.update_candidate(cand["candidate_id"], gate={"experimental_ok": True, "release_ok": True})
    state = vc.state()
    state["candidates"][cand["candidate_id"]].pop("decision")
    state["candidates"][cand["candidate_id"]]["state"] = "evaluated"
    state["pointers"]["experimental"] = None
    vc._write({k: v for k, v in state.items() if k != "model_note"})
    vc.decide(cand["candidate_id"], action="update", mode="approved", evaluated_commit=commit)
    assert vc.default_version() == vid
    vc.rollback("v0", reason="回归")
    assert vc.default_version() == "v0"
    assert [a["action"] for a in vc.state()["audit"]][-1] == "rollback"


@pytest.mark.parametrize("recover", [True, False])
def test_batch_to_candidate_and_review_via_real_worktrees(repo, monkeypatch, recover):
    rel = "src/personal_agent/agents/health/a.py"
    (repo / "configs" / "optimization_scope.yaml").write_text(yaml.safe_dump(SCOPE), encoding="utf-8")
    datasets = repo / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    cases = [Case(case_id=f"H2-{i:03d}", ability="H2", family_id=f"fam-{i:03d}", user_input="mock",
                  expected_status="success", split="train" if i < 51 else "test") for i in range(52)]
    (datasets / "demo.jsonl").write_text("\n".join(c.model_dump_json() for c in cases), encoding="utf-8")
    (repo / "src/personal_agent/agents/health/extra.py").write_text("# " + "a" * 34_000, encoding="utf-8")
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class Adapter:
        def __init__(self, config):
            self.code_root = versions.code_root(config.version_id)
            self.fixed = "X = 3" in (self.code_root / rel).read_text(encoding="utf-8")

        def supports(self, case):
            return True

        async def run_case(self, case, recorder):
            return AgentOutcome(status="success" if self.fixed or case.case_id != "H2-000" else "fail")

    calls = []

    async def tclaude(cmd, stdin, cwd, env):
        calls.append(stdin)
        if len(calls) == 1 or not recover:
            (cwd / rel).write_text("half-written\n", encoding="utf-8")  # cancelled mid-edit
            raise TimeoutError
        if len(calls) == 2:
            assert (cwd / rel).read_text(encoding="utf-8") == "X = 2  # uncommitted\n"  # reset before retry
            return 0, tclaude_result({"hypothesis": "nothing to change"}), ""
        assert "previous_rejection" in stdin
        (cwd / rel).write_text("X = 3\n", encoding="utf-8")
        return 0, tclaude_result({"hypothesis": "mock hypothesis", "claimed_edits": [{"path": rel}]}), ""
    manager = RunManager(repo, adapter_factory=Adapter, judge_factory=lambda: (None, {}))
    source_run = manager.run_blocking(RunConfig(dataset="demo", agent="health", split="train", version_id="v0"))
    summary = manager.verifier_summary(source_run)
    assert len(summary["batches"]) == 2 and summary["round"]["stats"]["verdicts"] == {"fail": 1, "pass": 50}

    service = OptimizerService(repo, manager, versions, backend_factory=lambda: TClaudeBackend(runner=tclaude),
                               checks=lambda root: {"unit": {"ok": "X = 3" in (root / rel).read_text(encoding="utf-8")}})
    with pytest.raises(ValueError, match="问题簇"):
        service.start({"run_id": source_run, "clusters": ["invalid"]})
    task_id = service.start({"run_id": source_run})["task_id"]
    started = time.monotonic()
    while service.running and time.monotonic() - started < 20:
        time.sleep(0.02)
    assert service.running is None
    task = service.get(task_id)
    candidate = versions.candidate(task["candidate_id"])
    first = task["model_requests"][0]
    assert first["error"] == "TimeoutError" and first["model_called"]
    assert versions.default_version() == "v0"
    assert (repo / rel).read_text(encoding="utf-8") == "X = 2  # uncommitted\n"
    assert not list((repo.parent / "wt" / "candidates").iterdir())
    if not recover:
        assert task["state"] == "error" and "超时" in task["error"]
        assert task["model_calls"] == 2 and candidate["state"] == "failed"
        assert "candidate_version" not in task
        return
    assert task["state"] == "evaluated", task.get("error")
    assert task["stage"] == "awaiting_user" and task["model_calls"] == 3
    assert task["full_plan"] is True and len(task["plan"]) == 1
    assert task["plan"][0]["state"] == "fixed" and task["plan"][0]["fixed"] == 1
    assert "targeted" not in task  # full training regression already covers every cluster
    assert task["gate"]["experimental_ok"] and task["gate"]["release_ok"]
    assert "+X = 3" in versions.diff(task["candidate_version"])
    assert len(manager.list_runs()) == 2  # the source run is reused as the comparable parent baseline

    result = versions.decide(candidate["candidate_id"], action="update", mode="approved", evaluated_commit=candidate["commit"])
    assert result["pointers"]["approved"] == task["candidate_version"]


def test_full_plan_covers_every_cluster_in_one_task(repo, monkeypatch):
    health = "src/personal_agent/agents/health/a.py"
    financial = "src/personal_agent/agents/financial/b.py"
    (repo / "configs" / "optimization_scope.yaml").write_text(yaml.safe_dump(SCOPE), encoding="utf-8")
    (repo / "src/personal_agent/agents/financial").mkdir(parents=True)
    (repo / "src/personal_agent/agents/financial/b.py").write_text("Y = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "financial"], check=True, capture_output=True)
    (repo / "src/personal_agent/agents/financial/b.py").write_text("Y = 2\n", encoding="utf-8")
    datasets = repo / "benchmarks" / "datasets"
    datasets.mkdir(parents=True)
    cases = [Case(case_id="H2-000", ability="H2", family_id="f-h", user_input="mock", expected_status="success", split="train"),
             Case(case_id="F1-000", ability="F1", family_id="f-f", user_input="mock", expected_status="success", split="train"),
             Case(case_id="H2-001", ability="H2", family_id="f-h", user_input="mock", expected_status="success", split="train"),
             Case(case_id="F1-001", ability="F1", family_id="f-f", user_input="mock", expected_status="success", split="train")]
    (datasets / "demo.jsonl").write_text("\n".join(c.model_dump_json() for c in cases), encoding="utf-8")
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    class Adapter:
        def __init__(self, config):
            root = versions.code_root(config.version_id)
            self.fixed = "X = 3" in (root / health).read_text() and "Y = 3" in (root / financial).read_text()

        def supports(self, case):
            return True

        async def run_case(self, case, recorder):
            broken = case.case_id in {"H2-000", "F1-000"} and not self.fixed
            return AgentOutcome(status="fail" if broken else "success")

    targets = []

    def act(cwd, data):
        module = data["evidence"]["clusters"][0]["module_label"]
        targets.append(module)
        path, new = (health, "X = 3\n") if module == "Health Agent" else (financial, "Y = 3\n")
        (cwd / path).write_text(new, encoding="utf-8")
        return tclaude_result({"hypothesis": f"fix {module}", "claimed_edits": [{"path": path}]})

    runner = FakeTClaude(act)
    manager = RunManager(repo, adapter_factory=Adapter, judge_factory=lambda: (None, {}))
    source_run = manager.run_blocking(RunConfig(dataset="demo", agent="health", split="train", version_id="v0"))
    summary = manager.get_run(source_run)["summary"]
    assert (summary["planned"], summary["done"], summary["verdicts"]) == (4, 4, {"fail": 2, "pass": 2})

    service = OptimizerService(repo, manager, versions, backend_factory=lambda: TClaudeBackend(runner=runner),
                               checks=lambda root: {"unit": {"ok": True}})
    task_id = service.start({"run_id": source_run})["task_id"]
    deadline = time.monotonic() + 30
    while service.running and time.monotonic() < deadline:
        time.sleep(0.02)
    task = service.get(task_id)
    assert task["full_plan"] is True and task["summary_title"].endswith("2 个问题簇")
    assert sorted(item["module_label"] for item in task["plan"]) == ["Financial Agent", "Health Agent"]
    assert sorted(targets) == ["Financial Agent", "Health Agent"]
    assert {item["state"] for item in task["plan"]} == {"fixed"}
    assert sorted(item["fixed"] for item in task["plan"]) == [1, 1]
    diff = versions.diff(task["candidate_version"])
    assert "+X = 3" in diff and "+Y = 3" in diff
    assert task["gate"]["experimental_ok"]


def test_human_review_compares_the_replayed_conversations(repo, monkeypatch):
    rel = "src/personal_agent/agents/health/a.py"
    (repo / "configs" / "optimization_scope.yaml").write_text(yaml.safe_dump(SCOPE), encoding="utf-8")
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    def review_loader(review_id):
        from personal_agent.verification.summary import summarize_batch

        record = {
            "case": {"case_id": "q-1", "family_id": "q-1", "ability": "H2", "case_type": "用户问题",
                     "user_input": "我这个月结余多少", "goal_text": "我这个月结余多少", "split": "user"},
            "outcome": {"status": "success", "reply": "结余 1000 元", "sub_function": "H2"},
            "verification": {"verdict": "fail", "primary_attribution": "health",
                             "dimensions": {"content": "fail"},
                             "checks": [{"dimension": "content", "item": "完成了用户的目标",
                                         "method": "judge", "passed": False, "detail": "算错了"}]},
        }
        summary = summarize_batch([record], batch_id=review_id, source="user")
        summary.update(complete=True, low_sample=False, optimizer_visible=True,
                       problem_statement="结余算错", narrative={"issues": []})
        return summary

    replayed_on = []

    def review_replay(review_id, version_id):
        replayed_on.append(version_id)
        return [{"case_id": "q-1", "ability": "H2", "verdict": "fail" if version_id == "v0" else "pass",
                 "dimensions": {}}]

    def act(cwd, data):
        (cwd / rel).write_text("X = 3\n", encoding="utf-8")
        return tclaude_result({"hypothesis": "按用户补充计算", "claimed_edits": [{"path": rel}]})

    service = OptimizerService(repo, None, versions, backend_factory=lambda: TClaudeBackend(runner=FakeTClaude(act)),
                               review_loader=review_loader, review_replay=review_replay,
                               checks=lambda root: {"unit": {"ok": True}})
    task_id = service.start({"review_id": "r-test"})["task_id"]
    deadline = time.monotonic() + 30
    while service.running and time.monotonic() < deadline:
        time.sleep(0.02)
    task = service.get(task_id)
    assert task["state"] == "evaluated", task.get("error")
    assert replayed_on == ["v0", task["candidate_version"]]
    assert task["replay"]["fixed"] == ["q-1"]
    assert task["gate"]["replay"]["fixed"] == ["q-1"], "门禁要拿到重放的对比行，而不是判成没有基线"
    assert task["gate"]["experimental_ok"] and not task["gate"]["release_ok"]


def test_failing_tests_are_fed_back_to_tclaude_for_a_retry(repo, monkeypatch):
    rel = "src/personal_agent/agents/health/a.py"
    (repo / "configs" / "optimization_scope.yaml").write_text(yaml.safe_dump(SCOPE), encoding="utf-8")
    versions = VersionCenter(repo)
    versions.ensure_baseline()

    def review_loader(review_id):
        from personal_agent.verification.summary import summarize_batch

        record = {
            "case": {"case_id": "q-1", "family_id": "q-1", "ability": "H2", "case_type": "用户问题",
                     "user_input": "我这个月结余多少", "goal_text": "我这个月结余多少", "split": "user"},
            "outcome": {"status": "success", "reply": "结余 1000 元", "sub_function": "H2"},
            "verification": {"verdict": "fail", "primary_attribution": "health",
                             "dimensions": {"content": "fail"},
                             "checks": [{"dimension": "content", "item": "完成了用户的目标",
                                         "method": "judge", "passed": False, "detail": "算错了"}]},
        }
        summary = summarize_batch([record], batch_id=review_id, source="user")
        summary.update(complete=True, low_sample=False, optimizer_visible=True,
                       problem_statement="结余算错", narrative={"issues": []})
        return summary

    def review_replay(review_id, version_id):
        return [{"case_id": "q-1", "ability": "H2",
                 "verdict": "fail" if version_id == "v0" else "pass", "dimensions": {}}]

    def act(cwd, data):
        if (data.get("evidence") or {}).get("test_feedback"):
            (cwd / rel).write_text("X = 4\n", encoding="utf-8")
            return tclaude_result({"hypothesis": "按测试失败修正", "claimed_edits": [{"path": rel}]})
        (cwd / rel).write_text("X = 3\n", encoding="utf-8")
        return tclaude_result({"hypothesis": "第一次尝试", "claimed_edits": [{"path": rel}]})

    runner = FakeTClaude(act)
    service = OptimizerService(
        repo, None, versions, backend_factory=lambda: TClaudeBackend(runner=runner),
        review_loader=review_loader, review_replay=review_replay,
        checks=lambda root: {"unit": {"ok": "X = 4" in (root / rel).read_text(encoding="utf-8")}},
    )
    task_id = service.start({"review_id": "r-test"})["task_id"]
    deadline = time.monotonic() + 30
    while service.running and time.monotonic() < deadline:
        time.sleep(0.02)
    task = service.get(task_id)
    assert task["state"] == "evaluated", task.get("error")
    assert len(task["attempts"]) == 2
    assert task["attempts"][0]["tests"][0]["suite"] == "unit"
    assert "test_feedback" in runner.calls[1]["brief"]
    assert "+X = 4" in versions.diff(task["candidate_version"])
