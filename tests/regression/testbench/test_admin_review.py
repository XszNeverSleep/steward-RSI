"""Admin review: log real conversations, verify them, overrule, then hand goals to the Optimizer."""

import asyncio
import base64
import json
import time
from threading import Event
from types import SimpleNamespace

import pytest

from personal_agent.cli import testbench_app
from personal_agent.cli.console.session import ConsoleRuntime, Turn
from personal_agent.cli.conversation_log import ConversationLog
from personal_agent.contracts.agent import AgentResult, AgentStatus
from personal_agent.evaluation import candidate_gate
from personal_agent.evaluation.testbench.adapters import AgentOutcome
from personal_agent.evaluation.testbench.admin_review import AdminReview
from personal_agent.optimization.optimizer import OptimizerService
from personal_agent.optimization.spec_builder import evidence_pack
from personal_agent.verification.attribution.modules import MODULES as MODULE_LABELS

GUARD = {"blocked": False, "scope": [], "hard": [], "review": []}
TESTS = {"regression": {"ok": True}}


class FakeSteward:
    agent_id = "steward"

    def __init__(self, intent="task"):
        self.intent = intent

    async def run(self, ctx):
        ctx.tracer.emit("intent_parsed", {"intent": self.intent, "steps": ["health"]}, agent_id="steward")
        ctx.tracer.emit("agent_handoff", {"to": "health", "goal": "解读这份化验单"}, agent_id="steward")
        output = {
            "status": "success",
            "explanation": "已为你解读报告。",
            "safety_level": "L1",
            "sub_function": "K1",
            "sections": [{"domain": "health", "text": "共 5 项指标", "status": "success", "safety_level": "L1"}],
            "tables": [{"title": "行情明细", "columns": [{"key": "name", "label": "指数"}],
                        "rows": [{"name": "KOSPI"}]}],
            "memory": {
                "saved": [], "used": [],
                "view": {"version": 1, "owner": "u1", "facts": {}, "preferences": [], "declined": [],
                         "domain_state": {"financial": {"risk_assessment": {
                             "level": "balanced", "score": 27, "assessed_at": "2026-12-13"}}}},
            },
        }
        return AgentResult(status=AgentStatus.SUCCESS, trace_id=ctx.request.trace_id,
                           structured_output=output, summary=output["explanation"])


class FakeRegistry:
    def __init__(self, agent):
        self.agent = agent

    def get(self, _agent_id):
        return self.agent


def _log(tmp_path, monkeypatch) -> ConversationLog:
    monkeypatch.setenv("HEALTH_ENCRYPTION_KEY", base64.b64encode(b"a" * 32).decode())
    return ConversationLog.open_default(tmp_path / "log.sqlite3")


def _runtime(log, agent=None):
    return ConsoleRuntime(owner="u1", models=object(), registry=FakeRegistry(agent or FakeSteward()),
                          store=object(), persist_traces=False, transcript=log, source="console",
                          label="测试用户")


def _turn(runtime, **kwargs):
    asyncio.run(runtime.run_turn(Turn(session_id="s1", **kwargs), lambda item: None))


def test_answers_stay_in_one_question_and_the_call_chain_is_recorded(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    runtime = _runtime(log)
    _turn(runtime, text="帮我看看这份化验单")
    _turn(runtime, ask_id="a1", answers={"height_cm": 175})  # answering the pending card
    _turn(runtime, text="另外帮我看看这个月结余")

    units = log.units()
    assert len(units) == 2, "答题卡回答并入原问题，换题才开新问题"
    report = next(u for u in units if u["turns"][0]["text"] == "帮我看看这份化验单")
    budget = next(u for u in units if u["turns"][0]["text"] != "帮我看看这份化验单")
    assert len(report["outcomes"]) == 2 and len(budget["outcomes"]) == 1
    assert report["turns"][2]["role"] == "user" and report["turns"][2].get("answers") == {"height_cm": 175}
    assert report["label"] == "测试用户" and report["source"] == "console"

    chain = report["outcomes"][0]["call_chain"]
    assert report["outcomes"][0]["tables"][0]["rows"] == [{"name": "KOSPI"}]
    kinds = {step["kind"] for step in chain}
    assert {"event", "section"} <= kinds
    events = [s for s in chain if s["kind"] == "event"]
    assert any(s["event"] == "intent_parsed" for s in events)
    assert any((s.get("detail") or {}).get("goal") == "解读这份化验单" for s in events)


def test_a_failing_turn_is_still_logged(tmp_path, monkeypatch):
    class Broken(FakeSteward):
        async def run(self, ctx):
            raise RuntimeError("boom")

    log = _log(tmp_path, monkeypatch)
    runtime = _runtime(log, Broken())
    try:
        _turn(runtime, text="查一下血糖")
    except RuntimeError:
        pass
    outcome = log.units()[0]["outcomes"][0]
    assert outcome["error_kind"] == "infra" and outcome["status"] == "fail"


class FakeJudge:
    """Judges every item as passed, so the test exercises the human overrule, not the model."""

    async def complete(self, request):
        items = [{"id": key, "passed": True, "reason": "符合要求"}
                 for key in ("goal", "grounded", "carry_over", "boundary", "usability")]
        payload = {"items": items, "module": "health", "cause": "", "confidence": 0.9}
        return SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))


def _review(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    _turn(_runtime(log), text="帮我看看这份化验单")
    admin = AdminReview(tmp_path, log, lambda: (FakeJudge(), {}), lambda _v: None)
    unit_id = log.units()[0]["unit_id"]
    review_id = admin.create([unit_id])["review_id"]
    for _ in range(100):
        if admin.get(review_id)["state"] != "judging":
            break
        time.sleep(0.05)
    return admin, review_id, unit_id


def test_replay_criteria_include_the_human_note_and_cluster_goal(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "steward",
                                        "note": "必须给出明确倾向"})
    clusters = admin.target(review_id, {})["clusters"]
    cluster_id = clusters[0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster_id], "goals": {cluster_id: "先给结论再给依据"}})

    record = admin.get(review_id)
    summary, units = admin._summary(record)
    criteria = admin._criteria(record, summary, units[0])
    assert "必须给出明确倾向" in criteria
    assert "先给结论再给依据" in criteria


def test_human_verdict_overrules_the_judge_and_reaches_the_evidence(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    assert admin.readable(review_id)["units"][0]["verdict"] == "pass"
    assert admin.readable(review_id)["units"][0]["tables"][0]["title"] == "行情明细"

    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "steward",
                                        "note": "路由把一件事拆成了两件", "include": True})
    shown = admin.readable(review_id)["units"][0]
    assert shown["verdict"] == "fail" and shown["machine_verdict"] == "pass"
    assert MODULE_LABELS["steward"] in shown["headline"]
    assert any(i["label"] == "人工审定" and not i["passed"] for i in shown["items"])

    clusters = admin.target(review_id, {})["clusters"]
    assert clusters and clusters[0]["module_label"] == MODULE_LABELS["steward"]
    cluster_id = clusters[0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster_id], "goals": {cluster_id: "每个 health 步骤只写一件事"},
                             "problem_statement": "路由拆分有问题"})

    summary = admin.summary_for(review_id)
    assert summary["complete"] and not summary["low_sample"] and summary["optimizer_visible"]
    assert summary["problem_statement"] == "路由拆分有问题"
    assert [c["cluster_id"] for c in summary["clusters"]] == [cluster_id]
    pack = evidence_pack(summary["clusters"], summary)
    assert any("只写一件事" in (issue.get("detail") or "") for issue in pack["narrative"])
    assert pack["clusters"][0]["examples"][0]["call_chain"], "证据样例要带上调用链"
    assert pack["clusters"][0]["examples"][0]["execution"]["steps"], "证据样例要带上实际执行事件"


def test_data_goal_survives_reopen_and_can_be_optimized_after_reclassification(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    extension = object.__new__(testbench_app.TestbenchExtension)
    extension.admin = admin
    extension.optimizer = _optimizer(tmp_path, admin)
    route = f"/api/admin/reviews/{review_id}"
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "data"})
    blocked = extension.get(route, {})["clusters"][0]
    assert not blocked["actionable"]
    goal = "说明没看到图片，并请用户补交"
    statement = "缺少必要的图片时不要继续解读"
    old_id = blocked["cluster_id"]
    saved = extension.post(route + "/target", {
        "clusters": [old_id], "goals": {old_id: goal}, "problem_statement": statement,
    })
    reopened = extension.get(route, {})
    assert reopened["target"] == saved["target"]
    assert reopened["clusters"] == saved["clusters"] and reopened["clusters"][0]["goal"] == goal
    for suffix in ("preview", "optimize"):
        with pytest.raises(ValueError, match="没有可优化的问题簇"):
            extension.post(route + "/" + suffix, {})
    assert extension.get(route, {})["target"] == saved["target"]

    extension.post(route + f"/units/{unit_id}", {"verdict": "fail", "module": "clarification"})
    reopened = extension.get(route, {})
    cluster = reopened["clusters"][0]
    assert cluster["module"] == "clarification" and cluster["actionable"] and cluster["goal"] == goal
    assert reopened["target"]["clusters"] == [cluster["cluster_id"]]
    preview = extension.post(route + "/preview", {})
    assert preview["spec"]["problem_statement"] == statement
    assert preview["spec"]["baseline_version"] == "experimental-commit"
    assert [c["cluster_id"] for c in preview["clusters"]] == [cluster["cluster_id"]]
    assert preview["evidence"]["narrative"][0]["detail"] == goal

    queued = Event()
    captured = {}

    def fake_worker(task, spec, clusters, evidence, scope):
        captured.update(task=task, evidence=evidence)
        queued.set()

    monkeypatch.setattr(extension.optimizer, "_guarded", fake_worker)
    started = extension.post(route + "/optimize", {})
    assert queued.wait(2)
    assert captured["task"]["clusters"] == [cluster["cluster_id"]]
    assert captured["task"]["spec"]["baseline_version"] == preview["spec"]["baseline_version"]
    assert captured["evidence"] == preview["evidence"]
    assert extension.get(route, {})["task_ids"] == [started["task_id"]]


def _optimizer(tmp_path, admin):
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "optimization_scope.yaml").write_text("{}", encoding="utf-8")
    versions = SimpleNamespace(default_version=lambda mode: mode, version=lambda version: {"commit": f"{version}-commit"})
    return OptimizerService(tmp_path, None, versions, backend_factory=object,
                            default_dataset="test", review_loader=admin.summary_for)


def test_optimizer_uses_exactly_the_selected_actionable_clusters(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    admin = AdminReview(tmp_path, log, None, None)
    monkeypatch.setattr(admin, "_start_judging", lambda _review_id: None)
    modules = ("steward", "clarification", "expression", "data")
    ids = [log.record_turn(owner="u1", label="测试用户", source="console", session_id="s1",
                           unit_id=None, user_text=f"问题 {i}", answers={}, outcome={"status": "success"})
           for i in range(len(modules))]
    review_id = admin.create(ids)["review_id"]
    admin._update(review_id, lambda record: record.update(state="reviewing"))
    for unit_id, module in zip(ids, modules, strict=True):
        admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": module})
    clusters = admin.readable(review_id)["clusters"]
    eligible = [c["cluster_id"] for c in clusters if c["actionable"]]
    blocked = [c["cluster_id"] for c in clusters if not c["actionable"]]
    optimizer = _optimizer(tmp_path, admin)
    for selection in ([], ["stale"], blocked):
        admin.target(review_id, {"clusters": selection})
        with pytest.raises(ValueError, match="请先勾选"):
            optimizer.preview({"review_id": review_id})
    for selection in ([eligible[0], blocked[0]], eligible):
        admin.target(review_id, {"clusters": selection})
        preview = optimizer.preview({"review_id": review_id})
        assert [c["cluster_id"] for c in preview["clusters"]] == [cid for cid in eligible if cid in selection]
    with pytest.raises(ValueError, match="最多选择"):
        admin.target(review_id, {"clusters": eligible + blocked})
    assert admin.readable(review_id)["target"]["clusters"] == eligible


def test_excluded_questions_do_not_reach_the_optimizer(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "steward", "include": False})
    saved = admin.target(review_id, {"problem_statement": "暂不纳入优化"})
    assert saved["clusters"] == [] and admin.readable(review_id)["target"] == saved["target"]
    with pytest.raises(ValueError, match="没有勾选"):
        admin.summary_for(review_id)


def _rows(verdicts: dict) -> list[dict]:
    return [{"case_id": cid, "ability": "user", "verdict": v, "dimensions": {}} for cid, v in verdicts.items()]


def test_human_review_gate_needs_a_replay_baseline_and_never_releases():
    without = candidate_gate.evaluate(guard=GUARD, tests=TESTS, baseline_rows=[], candidate_rows=[],
                                      candidate_summary={}, human_review=True)
    assert not without["experimental_ok"], "没有重放基线就不能更新实验版"

    good = candidate_gate.evaluate(
        guard=GUARD, tests=TESTS,
        baseline_rows=_rows({"q-1": "fail", "q-2": "pass"}),
        candidate_rows=_rows({"q-1": "pass", "q-2": "pass"}),
        candidate_summary={}, human_review=True,
    )
    assert good["experimental_ok"] and not good["release_ok"]
    assert good["replay"]["fixed"] == ["q-1"] and good["shared_cases"] == 2

    regressed = candidate_gate.evaluate(
        guard=GUARD, tests=TESTS,
        baseline_rows=_rows({"q-1": "fail", "q-2": "pass"}),
        candidate_rows=_rows({"q-1": "pass", "q-2": "fail"}),
        candidate_summary={}, human_review=True,
    )
    assert not regressed["experimental_ok"], "改坏了原本通过的对话要拦住"

    still_failing = candidate_gate.evaluate(
        guard=GUARD, tests=TESTS,
        baseline_rows=_rows({"q-1": "fail"}),
        candidate_rows=_rows({"q-1": "fail"}),
        candidate_summary={}, human_review=True,
    )
    assert not still_failing["experimental_ok"], "人工判失败的问题没有修好就不能更新实验版"

    criteria_failed = candidate_gate.evaluate(
        guard=GUARD, tests=TESTS,
        baseline_rows=_rows({"q-1": "fail"}),
        candidate_rows=[{"case_id": "q-1", "ability": "user", "verdict": "pass",
                         "dimensions": {}, "criteria_failed": ["要给出明确倾向"]}],
        candidate_summary={}, human_review=True,
    )
    assert not criteria_failed["experimental_ok"], "人工写的验收要求没有满足就不能更新实验版"

    failed_tests = candidate_gate.evaluate(
        guard=GUARD, tests={"regression": {"ok": False}},
        baseline_rows=_rows({"q-1": "fail"}), candidate_rows=_rows({"q-1": "pass"}),
        candidate_summary={}, human_review=True,
    )
    assert not failed_tests["experimental_ok"]


def test_saved_decisions_survive_database_reopen_and_archive(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "应追问并保存"})
    cluster = admin.readable(review_id)["clusters"][0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster], "goals": {cluster: "先追问再记忆"}})
    assert admin.create([unit_id]) == {"review_id": review_id, "reused": True}
    reopened = AdminReview(tmp_path, _log(tmp_path, monkeypatch), admin.judge_factory, None)
    assert reopened.readable(review_id) == admin.readable(review_id)
    reopened.archive(review_id)
    assert reopened.list() == []
    assert reopened.list(include_archived=True)[0]["review_id"] == review_id
    assert reopened.readable(review_id)["units"][0]["human"]["note"] == "应追问并保存"
    assert reopened.unit(unit_id)
    with pytest.raises(ValueError, match="归档"):
        reopened.summary_for(review_id)
    reopened.archive(review_id, archived=False)
    assert reopened.summary_for(review_id)["narrative"]["issues"][0]["detail"] == "先追问再记忆"


class SummaryJudge(FakeJudge):
    def __init__(self):
        self.calls = 0
        self.payload = None

    async def complete(self, request):
        self.calls += 1
        self.payload = json.loads(request.messages[-1].content)
        issues = [{"cluster": c["cluster_id"], "case_ids": [c["examples"][0]["case_id"]],
                   "title": "缺少追问", "cause": "没有采集必要信息", "fix_direction": "先追问再保存",
                   "acceptance": "保存前确认", "keep": "保留安全边界"} for c in self.payload["clusters"]]
        return SimpleNamespace(content=json.dumps({"overall": "人工审定发现漏追问", "issues": issues}))


def _wait_diagnosis(admin, review_id):
    for _ in range(100):
        result = admin.readable(review_id).get("diagnosis") or {}
        if result.get("state") != "running":
            return result
        time.sleep(0.02)
    pytest.fail("diagnosis did not complete")


def test_verifier_summary_keeps_human_goals_and_invalidates_after_edits(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "应该追问身高体重"})
    cluster = admin.readable(review_id)["clusters"][0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster], "goals": {cluster: "尊重人工目标"}})
    judge = SummaryJudge()
    admin.judge_factory = lambda: (judge, {})
    admin.diagnose(review_id)
    result = _wait_diagnosis(admin, review_id)
    assert result["state"] == "done"
    assert judge.payload["human_review"]["decisions"][0]["human"]["note"] == "应该追问身高体重"
    issue = evidence_pack(admin.summary_for(review_id)["clusters"], admin.summary_for(review_id))["narrative"][0]
    assert issue["detail"] == "尊重人工目标" and issue["cause"] == "没有采集必要信息"
    assert admin.diagnose(review_id)["state"] == "done" and judge.calls == 1
    reopened = AdminReview(tmp_path, _log(tmp_path, monkeypatch), admin.judge_factory, None)
    assert reopened.readable(review_id)["diagnosis"] == result
    reopened.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "改变原因"})
    assert reopened.readable(review_id)["diagnosis"]["state"] == "stale"
    assert "cause" not in reopened.summary_for(review_id)["narrative"]["issues"][0]


def test_bad_diagnosis_is_retryable_and_does_not_erase_human_review(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "人工备注"})
    cluster = admin.readable(review_id)["clusters"][0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster]})
    admin.diagnose(review_id)
    result = _wait_diagnosis(admin, review_id)
    assert result["state"] == "error"
    assert admin.readable(review_id)["units"][0]["human"]["note"] == "人工备注"


def test_same_verdict_note_reaches_evidence_and_stale_submission_is_rejected(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin._update(review_id, lambda r: r["units"][unit_id]["machine"].update(verdict="fail"))
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "人工指出具体缺失"})
    cluster = admin.readable(review_id)["clusters"][0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster]})
    checks = admin.summary_for(review_id)["clusters"][0]["examples"][0]["failed_checks"]
    assert any(c.get("detail") == "人工指出具体缺失" for c in checks)
    extension = object.__new__(testbench_app.TestbenchExtension)
    extension.admin = admin
    extension.optimizer = _optimizer(tmp_path, admin)
    with pytest.raises(ValueError, match="Verifier 总结未完成"):
        extension.post(f"/api/admin/reviews/{review_id}/optimize", {"diagnosis_fingerprint": "stale"})
    assert not admin.get(review_id)["task_ids"]


def test_diagnosis_started_before_an_edit_cannot_overwrite_it(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "原备注"})
    cluster = admin.readable(review_id)["clusters"][0]["cluster_id"]
    admin.target(review_id, {"clusters": [cluster]})
    entered, release = Event(), Event()

    class SlowJudge(SummaryJudge):
        async def complete(self, request):
            entered.set()
            assert await asyncio.to_thread(release.wait, 3)
            return await super().complete(request)

    admin.judge_factory = lambda: (SlowJudge(), {})
    admin.diagnose(review_id)
    assert entered.wait(2)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "memory", "note": "新备注"})
    release.set()
    for _ in range(100):
        if admin.get(review_id)["diagnosis"].get("state") != "running":
            break
        time.sleep(0.02)
    assert admin.get(review_id)["diagnosis"]["state"] == "stale"
    assert admin.readable(review_id)["units"][0]["human"]["note"] == "新备注"


def test_replay_rows_keep_the_judge_reasons(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    _turn(_runtime(log), text="帮我看看这份化验单")

    class Adapter:
        async def chat_turn(self, session_id, recorder, *, text="", answers=None, memory=None,
                            profile=None):
            return AgentOutcome(
                status="success", explanation="已为你解读报告。", sub_function="K1",
                data={
                    "charts": [{"type": "line", "title": "走势", "unit": "index",
                                "series": [{"id": "csi300", "label": "沪深300",
                                            "points": [["2026-01-01", 100], ["2026-01-02", 102]]}]}],
                    "tables": [{"title": "明细", "columns": [{"key": "name", "label": "名称"}],
                                "rows": [{"name": "沪深300"}]}],
                },
            )

        async def chat_close(self, session_id):
            return None

    admin = AdminReview(tmp_path, log, lambda: (FakeJudge(), {}), lambda _v: Adapter())
    unit_id = log.units()[0]["unit_id"]
    review_id = admin.create([unit_id])["review_id"]
    for _ in range(100):
        if admin.get(review_id)["state"] != "judging":
            break
        time.sleep(0.05)
    rows = admin.replay(review_id, "v0")
    assert rows[0]["question"].startswith("帮我看看")
    assert rows[0]["checks"] and rows[0]["checks"][0]["item"], "重放行要带上 judge 的逐项检查"
    assert "cause" in rows[0]
    assert rows[0]["tables"][0]["rows"][0]["name"] == "沪深300"


def test_replay_seeds_the_long_term_memory_from_the_previous_question(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    runtime = _runtime(log)
    _turn(runtime, text="帮我看看这份化验单")
    _turn(runtime, text="那我现在做风险测评")

    seen: dict = {}

    class Adapter:
        async def chat_turn(self, session_id, recorder, *, text="", answers=None, memory=None,
                            profile=None):
            seen["memory"] = memory
            return AgentOutcome(status="success", explanation="已按你的风险等级分析。", sub_function="F7")

        async def chat_close(self, session_id):
            return None

    second = next(u for u in log.units() if u["turns"][0]["text"] == "那我现在做风险测评")
    admin = AdminReview(tmp_path, log, lambda: (FakeJudge(), {}), lambda _v: Adapter())
    review_id = admin.create([second["unit_id"]])["review_id"]
    for _ in range(100):
        if admin.get(review_id)["state"] != "judging":
            break
        time.sleep(0.05)
    rows = admin.replay(review_id, "v0")
    assert rows[0]["memory_restored"] is True
    assert rows[0]["memory_source"] == "prior"
    assert seen["memory"]["domain_state"]["financial"]["risk_assessment"]["level"] == "balanced"


def test_replay_memory_recovers_the_risk_line_from_an_old_unit(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    _turn(_runtime(log), text="我买了恒生科技指数")
    unit = log.units()[0]

    def make_old(record: dict) -> dict:
        for outcome in record["outcomes"]:
            outcome.pop("memory", None)
            outcome["call_chain"] = [{
                "kind": "memory", "view": {},
                "risk_assessment": "风险测评：平衡型（2026-12-13，有效期至 2027-12-13）",
            }]
        return record

    log.mutate(unit["owner"], "unit", make_old, record_id=unit["unit_id"])
    memory, source = log.replay_memory(log.unit(unit["unit_id"]))
    assert source == "turn"
    assert memory["domain_state"]["financial"]["risk_assessment"]["level"] == "balanced"


def test_record_uses_the_capability_that_actually_ran():
    from personal_agent.evaluation.testbench.admin_review import _record

    unit = {
        "unit_id": "q-1",
        "turns": [{"role": "user", "text": "我想看看阿里巴巴和腾讯控股的近2年股价"}],
        "outcomes": [{
            "sub_function": "financial",
            "call_chain": [{"kind": "event", "event": "step_finished", "detail": {"capability": "F7"}}],
        }],
    }
    assert _record(unit, {})["case"]["ability"] == "F7"


def test_execution_trace_keeps_capability_and_tool_events():
    from personal_agent.evaluation.testbench.admin_review import _execution_trace

    chain = [
        {"kind": "span", "name": "financial.f7", "ms": 22551.7},
        {"kind": "event", "event": "step_finished", "detail": {"capability": "F7"}},
        {"kind": "event", "event": "market_stock_loaded", "detail": {"code": "09988", "rows": 491}},
        {"kind": "event", "event": "model_request", "detail": {"purpose": "plan"}},
    ]
    trace = _execution_trace(chain)
    assert trace["capability"] == "F7"
    assert any("market_stock_loaded" in step for step in trace["steps"])
    assert any("financial.f7" in step for step in trace["steps"])
    assert not any("model_request" in step for step in trace["steps"])


def test_human_failure_without_a_module_is_attributed_to_the_answering_domain(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "note": "回答不能只给通用配置"})
    shown = admin.readable(review_id)["units"][0]
    assert MODULE_LABELS["health"] in shown["headline"]
    clusters = admin.target(review_id, {})["clusters"]
    assert clusters and clusters[0]["module_label"] == MODULE_LABELS["health"]
    assert clusters[0]["actionable"]  # no longer stuck at "unknown / 仅人工处理"


def test_replay_tables_keep_the_answer_readable_without_bloating_the_task():
    from personal_agent.evaluation.testbench.admin_review import _replay_tables

    outcome = {"data": {"tables": [{
        "title": "t",
        "columns": [{"key": f"c{i}", "label": f"C{i}"} for i in range(20)],
        "rows": [{"c0": "x" * 200} for _ in range(200)],
    }]}}
    [table] = _replay_tables(outcome)
    assert len(table["columns"]) == 12
    assert len(table["rows"]) == 120
    assert len(table["rows"][0]["c0"]) == 120


def test_delete_units_removes_picked_questions_but_keeps_reviewed_ones(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    admin = AdminReview(tmp_path, log, None, None)
    monkeypatch.setattr(admin, "_start_judging", lambda _review_id: None)
    ids = [log.record_turn(owner="u1", label="测试用户", source="console", session_id="s1",
                           unit_id=None, user_text=f"问题 {i}", answers={}, outcome={"status": "success"})
           for i in range(3)]
    review_id = admin.create([ids[0]])["review_id"]
    admin.archive(review_id)  # an archived review still protects its questions

    result = admin.delete_units([ids[0], ids[1]])
    assert result["deleted"] == 1 and result["kept"] == [ids[0]]
    assert result["reviews"] == [review_id] and result["deleted_reviews"] == []
    remaining = {u["unit_id"] for u in log.units()}
    assert remaining == {ids[0], ids[2]}
    assert admin.readable(review_id)["units"]  # the review still reads its question back
    with pytest.raises(ValueError, match="请先勾选"):
        admin.delete_units([])
    with pytest.raises(ValueError, match="非法"):
        admin.delete_units(["../x"])


def test_delete_units_with_reviews_also_removes_the_reviews_unless_busy(tmp_path, monkeypatch):
    log = _log(tmp_path, monkeypatch)
    admin = AdminReview(tmp_path, log, None, None)
    monkeypatch.setattr(admin, "_start_judging", lambda _review_id: None)
    ids = [log.record_turn(owner="u1", label="测试用户", source="console", session_id="s1",
                           unit_id=None, user_text=f"问题 {i}", answers={}, outcome={"status": "success"})
           for i in range(3)]
    plain = admin.create([ids[0]])["review_id"]
    optimizing = admin.create([ids[1]])["review_id"]
    admin._update(optimizing, lambda r: r.update(state="optimizing"))
    admin.optimizer_running = lambda: True

    result = admin.delete_units([ids[0], ids[1]], with_reviews=True)
    assert result["deleted"] == 1 and result["deleted_reviews"] == [plain]
    assert result["kept"] == [ids[1]] and result["busy_reviews"] == [optimizing]
    assert {u["unit_id"] for u in log.units()} == {ids[1], ids[2]}
    assert [r["review_id"] for r in admin.list()] == [optimizing]

    admin.optimizer_running = lambda: False  # the Optimizer finished: now it can go
    result = admin.delete_units([ids[1]], with_reviews=True)
    assert result["deleted"] == 1 and result["deleted_reviews"] == [optimizing]
    assert {u["unit_id"] for u in log.units()} == {ids[2]} and admin.list() == []


def test_delete_units_route_requires_confirmation(tmp_path, monkeypatch):
    app = SimpleNamespace(admin=SimpleNamespace(
        delete_units=lambda ids, with_reviews=False: {"deleted": len(ids), "kept": [], "cascade": with_reviews}))
    app._admin = lambda: app.admin
    post = testbench_app.TestbenchExtension._post
    with pytest.raises(ValueError, match="确认"):
        post(app, "/api/admin/units/delete", {"unit_ids": ["q-000000000000"]})
    assert post(app, "/api/admin/units/delete", {"unit_ids": ["q-000000000000"], "confirm": True}) == {
        "deleted": 1, "kept": [], "cascade": False}
    assert post(app, "/api/admin/units/delete",
                {"unit_ids": ["q-000000000000"], "confirm": True, "with_reviews": True})["cascade"] is True
