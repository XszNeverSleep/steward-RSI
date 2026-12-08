"""Admin review: log real conversations, verify them, overrule, then hand goals to the Optimizer."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace

from personal_agent.cli.console.session import ConsoleRuntime, Turn
from personal_agent.cli.conversation_log import ConversationLog
from personal_agent.contracts.agent import AgentResult, AgentStatus
from personal_agent.evaluation import candidate_gate
from personal_agent.evaluation.testbench.admin_review import AdminReview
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


def test_excluded_questions_do_not_reach_the_optimizer(tmp_path, monkeypatch):
    admin, review_id, unit_id = _review(tmp_path, monkeypatch)
    admin.set_unit(review_id, unit_id, {"verdict": "fail", "module": "steward", "include": False})
    try:
        admin.summary_for(review_id)
    except ValueError as exc:
        assert "没有勾选" in str(exc)
    else:
        raise AssertionError("全部排除后不应还能生成规格")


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

    failed_tests = candidate_gate.evaluate(
        guard=GUARD, tests={"regression": {"ok": False}},
        baseline_rows=_rows({"q-1": "fail"}), candidate_rows=_rows({"q-1": "pass"}),
        candidate_summary={}, human_review=True,
    )
    assert not failed_tests["experimental_ok"]
