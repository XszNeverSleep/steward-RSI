"""Steward end-to-end testbench: real Steward→Health path, supplement revisions, user conversations."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.health.agent import HealthAgent
from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward.agent import StewardAgent
from personal_agent.contracts.agent import Usage
from personal_agent.evaluation.testbench import runner as runner_module
from personal_agent.evaluation.testbench.adapters import Recorder
from personal_agent.evaluation.testbench.conversations import ConversationManager
from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.testbench.steward_adapter import StewardAdapter
from personal_agent.runtime.context.budget import BudgetTracker
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.models.client import ModelResponse

ROUTE_BMI = {"intent": "task", "steps": [{"id": "s1", "domain": "health", "goal": "算一下我的 BMI"}]}


class Scripted:
    """Steward router / health planner / Verifier judge, keyed by the system prompt."""

    def __init__(self):
        self.calls = []

    async def complete(self, request):
        system = str(request.messages[0].content)
        first = system.splitlines()[0]
        if system.startswith("你是一个健康助手的请求审核器"):
            # Free-text health requests are screened first; this scenario is a plain BMI question.
            content = json.dumps({
                "emergency": False, "emergency_code": "", "medication_question": False, "boundary": "",
                "symptom_present": False, "symptoms": "", "ask_drug": False,
            })
        elif "路由器" in first:
            user = str(request.messages[-1].content)
            payload = {"intent": "answer", "answers": {}} if "ask_" in user and "answers" in user else ROUTE_BMI
            if "我想理财" in user:
                payload = {"intent": "chat", "reply": "好的，我们聊聊理财。"}
            content = json.dumps(payload, ensure_ascii=False)
        elif "健康" in first and "规划器" in first:
            content = json.dumps({"tool": "health.calculate_body_metrics", "arguments": {"metrics": ["bmi"]}})
        else:
            content = "BMI 结果已给出。"
        self.calls.append(first[:20])
        return ModelResponse(content=content, model="hy4", usage=Usage(model_calls=1, input_tokens=5, output_tokens=5))


def registry_factory(health_store, memory_store):
    registry = AgentRegistry()
    registry.register(FinancialAgent())
    registry.register(HealthAgent(owner="tester", store=health_store, allow_model_data=True),
                      bindings={"policy": None})
    registry.register(StewardAgent(registry, memory=memory_store))
    return registry


def context_factory(request, *, models, tracer):
    return ExecutionContext(request=request, models=models, tools=None, tracer=tracer,
                            budget=BudgetTracker(request.budget), media=None, profiles=None, policy=None)


def make_adapter():
    return StewardAdapter(registry_factory=registry_factory, models_factory=Scripted, context_factory=context_factory)


class FakeJudge:
    async def complete(self, request):
        user = json.loads(request.messages[-1].content)
        items = user.get("items") or []
        return ModelResponse(content=json.dumps({"items": [{"id": i["id"], "passed": True, "reason": "ok"} for i in items],
                                                 "module": "health", "confidence": 0.9}),
                             model="hy4", usage=Usage(model_calls=1))


@pytest.mark.asyncio
async def test_steward_adapter_runs_real_path_with_isolated_state():
    adapter = make_adapter()
    case = Case(case_id="H2-01", ability="H2", user_input="算一下我的 BMI", goal_text="算一下我的 BMI",
                expected_status="need_info", split="train")
    recorder = Recorder()
    outcome = await adapter.run_case(case, recorder)
    assert outcome.status == "need_info", outcome.error
    assert outcome.ask and outcome.ask["questions"]
    assert outcome.path_steps and outcome.path_steps[0]
    assert outcome.state_diff == {"memory_changed": False, "profile_changed": False}
    assert "H2-01" in adapter.live

    answers = {q["id"]: {"weight_kg": 70, "height_cm": 175}.get(q["field"], "male") for q in outcome.ask["questions"]}
    second = await adapter.continue_case(case.model_copy(update={"revision": 2}), Recorder(), {"answers": answers})
    assert second.continued == "live"
    assert len([t for t in second.turns if t["role"] == "user"]) == 2


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "benchmarks/datasets").mkdir(parents=True)
    (tmp_path / "configs").mkdir()
    case = Case(case_id="H2-01", ability="H2", user_input="算一下我的 BMI", goal_text="算一下我的 BMI",
                expected_status="need_info", expected_safety_level="L0", split="train", family_id="H2-01")
    (tmp_path / "benchmarks/datasets/demo.jsonl").write_text(case.model_dump_json() + "\n", encoding="utf-8")
    return tmp_path


def test_supplement_creates_revision_and_summary_completes(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "infra_backoff", lambda attempt: 0)
    repo = _repo(tmp_path)
    adapter = make_adapter()
    manager = RunManager(repo, adapter_factory=lambda c: adapter, judge_factory=lambda: (FakeJudge(), {"role": "verifier"}))
    run_id = manager.run_blocking(RunConfig(dataset="demo", split="train", agent="steward"))
    row = manager.get_run(run_id)["rows"][0]
    assert row["verdict"] == "pass" and row["pass_kind"] == "clarify" and row["can_supplement"]
    assert manager.get_run(run_id)["manifest"]["source"] == "train"

    record = manager.get_case(run_id, "H2-01")
    questions = record["outcome"]["ask"]["questions"]
    answers = {q["id"]: {"weight_kg": "70", "height_cm": "175"}.get(q["field"], "male") for q in questions}
    with pytest.raises(ValueError):
        manager.supplement(run_id, "H2-01", {"answers": answers, "revision": 5})
    manager.supplement(run_id, "H2-01", {"answers": answers, "revision": 1})
    for _ in range(100):
        if not manager.supplementing:
            break
        time.sleep(0.05)
    detail = manager.get_case(run_id, "H2-01")
    assert detail["verification"]["revision"] == 2
    assert [h["revision"] for h in detail["history"]] == [1, 2]
    assert manager.get_run(run_id)["summary"]["revised"] == 1

    summary = manager.verifier_summary(run_id)
    assert summary["round"]["optimizer_visible"] is True
    assert summary["round"]["revisions_superseded"] == 1


class FakeVersions:
    def default_version(self, mode="approved"):
        return "v0"


def test_conversation_grouping_feedback_and_batch(tmp_path):
    adapter = make_adapter()

    async def no_judge_call(*a, **k):  # pragma: no cover
        raise AssertionError

    conv = ConversationManager(tmp_path, versions=FakeVersions(), adapter_for=lambda v: adapter,
                               judge_factory=lambda: (None, {}))
    session = conv.create()
    sid = session["session_id"]
    first = conv.turn(sid, {"text": "算一下我的 BMI"})
    assert first["status"] == "need_info" and first["boundary"]["action"] == "new_problem"
    ask = first["ask"]
    answers = {q["id"]: {"weight_kg": 70, "height_cm": 175}.get(q["field"], "male") for q in ask["questions"]}
    second = conv.turn(sid, {"answers": answers, "ask_id": ask["ask_id"]})
    assert second["episode_id"] == first["episode_id"]  # answering the card continues the same problem

    third = conv.turn(sid, {"text": "另外，我想理财"})
    assert third["episode_id"] != first["episode_id"]
    assert first["episode_id"] in third["sealed"]

    view = conv.get_session(sid)
    assert view["version_id"] == "v0"
    fb = conv.feedback(first["episode_id"], {"rating": "unusable", "reason": ""})
    assert fb["verdict"] == "fail"
    conv.end(sid)
    status = conv.batch_status()
    assert status["ready"] >= 1
    batch = conv.make_batch(force=True)
    assert batch["source"] == "user" and batch["optimizer_visible"] and batch["low_sample"]
    with pytest.raises(ValueError):
        conv.feedback(first["episode_id"], {"rating": "great"})
