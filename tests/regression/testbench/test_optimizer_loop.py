"""Optimizer guards, HY4 patch backend, change report, gate and version center (real git)."""

import asyncio
import json
import subprocess
import time

import httpx
import pytest
import yaml

from personal_agent.contracts.agent import Usage
from personal_agent.evaluation import candidate_gate
from personal_agent.evaluation.testbench.adapters import AgentOutcome
from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.versions import VersionCenter, VersionError
from personal_agent.optimization.backends.hy4_patch import HY4PatchBackend, apply_edits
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
from personal_agent.runtime.models.client import ModelResponse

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


def test_apply_edits_requires_unique_search_and_scope(tmp_path):
    target = tmp_path / "src/personal_agent/agents/health/prompts"
    target.mkdir(parents=True)
    (target / "plan.md").write_text("健康规划器\n规则A\n规则A\n", encoding="utf-8")
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/models.yaml").write_text("x", encoding="utf-8")
    spec = spec_from_clusters([], run_id="r", scope_config=SCOPE, baseline_version="abc", task_id="t-00000000")
    applied, errors = apply_edits(tmp_path, [
        {"path": "src/personal_agent/agents/health/prompts/plan.md", "search": "规则A", "replace": "规则B"},
        {"path": "src/personal_agent/agents/health/prompts/plan.md", "search": "健康规划器\n", "replace": "健康规划器（改）\n"},
        {"path": "configs/models.yaml", "search": "x", "replace": "y"},
        "garbage",
    ], spec)
    assert len(applied) == 1 and len(errors) == 3
    assert (tmp_path / "configs/models.yaml").read_text() == "x"
    assert "健康规划器（改）" in (target / "plan.md").read_text()


class FakeOptimizerModel:
    def __init__(self, payload):
        self.payload = payload
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(content=json.dumps(self.payload), model="hy4", usage=Usage(model_calls=1))


def test_hy4_backend_sends_only_spec_evidence_files(tmp_path):
    path = tmp_path / "src/personal_agent/agents/steward/prompts"
    path.mkdir(parents=True)
    (path / "route.md").write_text("路由规则\n", encoding="utf-8")
    model = FakeOptimizerModel({"hypothesis": "补充路由规则", "edits": [
        {"path": "src/personal_agent/agents/steward/prompts/route.md", "search": "路由规则\n", "replace": "路由规则\n新增规则\n", "reason": "r"}]})
    spec = spec_from_clusters([], run_id="r", scope_config=SCOPE, baseline_version="abc", task_id="t-00000001")
    backend = HY4PatchBackend(model)
    run = asyncio.run(backend.apply(spec, tmp_path, evidence={"clusters": []},
                                    files=["src/personal_agent/agents/steward/prompts/route.md"]))
    assert run.ok and backend.last["applied"]
    assert model.requests[0].role == "optimizer"
    sent = model.requests[0].messages[1].content
    assert "路由规则" in sent and "reference_answer" not in sent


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
    assert ok["experimental_ok"] and not ok["release_ok"]
    released = candidate_gate.evaluate(guard={"blocked": False}, tests={"unit": {"ok": True}}, baseline_rows=base,
                                       candidate_rows=cand, candidate_summary=summary,
                                       acceptance_summary={"planned": 3, "done": 3, "verdicts": {"pass": 3}})
    assert released["release_ok"]
    worse = candidate_gate.evaluate(guard={"blocked": False}, tests={"unit": {"ok": True}}, baseline_rows=base,
                                    candidate_rows=[_row("a", "fail", hard=True), _row("b", "pass")],
                                    candidate_summary=summary)
    assert not worse["experimental_ok"]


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

    class Model(FakeOptimizerModel):
        async def complete(self, request):
            if not self.requests or not recover:
                self.requests.append(request)
                raise httpx.ReadTimeout("simulated")
            if len(self.requests) == 1:
                assert len(request.model_dump_json().encode()) < 32_001
                self.requests.append(request)
                return ModelResponse(content='{"edits":[]}', model="hy4", usage=Usage(model_calls=1))
            assert "previous_rejection" in request.messages[-1].content
            return await super().complete(request)

    model = Model({"hypothesis": "mock hypothesis", "edits": [
        {"path": rel, "search": "X = 2  # uncommitted", "replace": "X = 3", "reason": "mock"},
    ]})
    manager = RunManager(repo, adapter_factory=Adapter, judge_factory=lambda: (None, {}))
    source_run = manager.run_blocking(RunConfig(dataset="demo", agent="health", split="train", version_id="v0"))
    summary = manager.verifier_summary(source_run)
    assert len(summary["batches"]) == 2 and summary["round"]["stats"]["verdicts"] == {"fail": 1, "pass": 50}

    service = OptimizerService(repo, manager, versions, model_factory=lambda: model,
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
    first, retry = task["model_requests"][:2]
    assert first["error"] == "ReadTimeout"
    assert retry["request_bytes"] <= 32_000 < first["request_bytes"] <= 48_000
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
    assert task["gate"]["experimental_ok"] and not task["gate"]["release_ok"]
    assert "+X = 3" in versions.diff(task["candidate_version"])
    assert len(manager.list_runs()) == 2  # the source run is reused as the comparable parent baseline

    acceptance_id = service.nominate_release(candidate["candidate_id"])["acceptance_run"]
    manager.wait(acceptance_id, 10)
    start = time.monotonic()
    while not versions.candidate(candidate["candidate_id"]).get("acceptance") and time.monotonic() - start < 10:
        time.sleep(0.02)
    accepted = versions.candidate(candidate["candidate_id"])
    assert accepted["acceptance"] == {"planned": 1, "done": 1, "verdicts": {"pass": 1}}
    assert accepted["gate"]["release_ok"]
    with pytest.raises(ValueError, match="验收"):
        service.start({"run_id": acceptance_id})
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

    class Model:
        def __init__(self):
            self.targets = []

        async def complete(self, request):
            evidence = json.loads(request.messages[-1].content)["evidence"]
            module = evidence["clusters"][0]["module_label"]
            self.targets.append(module)
            path, old, new = ((health, "X = 2  # uncommitted", "X = 3") if module == "Health Agent"
                              else (financial, "Y = 2", "Y = 3"))
            payload = {"hypothesis": f"fix {module}", "claimed_edits": [{"path": path}],
                       "edits": [{"path": path, "search": old, "replace": new}]}
            return ModelResponse(content=json.dumps(payload), model="hy4", usage=Usage(model_calls=1))

    model = Model()
    manager = RunManager(repo, adapter_factory=Adapter, judge_factory=lambda: (None, {}))
    source_run = manager.run_blocking(RunConfig(dataset="demo", agent="health", split="train", version_id="v0"))
    summary = manager.get_run(source_run)["summary"]
    assert (summary["planned"], summary["done"], summary["verdicts"]) == (4, 4, {"fail": 2, "pass": 2})

    service = OptimizerService(repo, manager, versions, model_factory=lambda: model,
                               checks=lambda root: {"unit": {"ok": True}})
    task_id = service.start({"run_id": source_run})["task_id"]
    deadline = time.monotonic() + 30
    while service.running and time.monotonic() < deadline:
        time.sleep(0.02)
    task = service.get(task_id)
    assert task["full_plan"] is True and task["summary_title"].endswith("2 个问题簇")
    assert sorted(item["module_label"] for item in task["plan"]) == ["Financial Agent", "Health Agent"]
    assert sorted(model.targets) == ["Financial Agent", "Health Agent"]
    assert {item["state"] for item in task["plan"]} == {"fixed"}
    assert sorted(item["fixed"] for item in task["plan"]) == [1, 1]
    diff = versions.diff(task["candidate_version"])
    assert "+X = 3" in diff and "+Y = 3" in diff
    assert task["gate"]["experimental_ok"]
