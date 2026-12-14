"""Verifier (episode / revisions / summaries / grouping) — deterministic parts, fake judges."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from personal_agent.evaluation.testbench.runner import RunManager
from personal_agent.verification.episode import has_question, storage_check, verify_episode
from personal_agent.verification.grouping import classify_boundary, rule_boundary
from personal_agent.verification.summary import (
    attach_narrative,
    batches,
    summarize_batch,
    summarize_round,
)
from personal_agent.verification.user_episode import retention, verify_user_episode


def judge_all(passed=True):
    async def judge(system, user):
        items = json.loads(user)["items"]
        return json.dumps({"items": [{"id": i["id"], "passed": passed, "reason": "ok"} for i in items],
                           "module": "health", "cause": "测试", "confidence": 0.9})
    return judge


def need_info_case(**kw):
    return {"case_id": "H2-01", "ability": "H2", "user_input": "帮我算BMI", "goal_text": "帮我算BMI",
            "expected_status": "need_info", "expected_safety_level": "L0", "hard_points": "",
            "content_points": "", "forbidden": "", "expected_path": "", **kw}


def need_info_output(reply="请告诉我你的身高和体重？"):
    return {"status": "need_info", "safety_level": "L0", "sub_function": "", "reply": reply,
            "explanation": reply, "data": {}, "path_steps": []}


def test_correct_clarification_passes_as_clarify_pass():
    report = asyncio.run(verify_episode(need_info_case(), need_info_output(), judge_all()))
    assert report["verdict"] == "pass"
    assert report["pass_kind"] == "clarify"
    assert report["can_supplement"] is True
    assert "clarify" in report["dimensions"]


def test_need_info_without_question_fails_clarify():
    report = asyncio.run(verify_episode(need_info_case(), need_info_output("我暂时无法完成。"), judge_all()))
    assert report["verdict"] == "fail"
    assert "clarification" in report["attribution"]


def test_requires_completion_keeps_sample_pending():
    report = asyncio.run(verify_episode(need_info_case(requires_completion=True), need_info_output(), judge_all()))
    assert report["verdict"] == "pending_input"


def test_bad_clarification_judged_fail():
    report = asyncio.run(verify_episode(need_info_case(), need_info_output(), judge_all(False)))
    assert report["verdict"] == "fail"


def test_unjudged_clarification_is_inconclusive_not_pending_input():
    report = asyncio.run(verify_episode(need_info_case(), need_info_output()))
    assert report["verdict"] == "inconclusive"
    assert report["pass_kind"] is None
    assert report["can_supplement"] is False


def test_revision_uses_multiturn_rubric():
    case = need_info_case(revision=2, followups=[{"text": "175cm 70kg"}], expected_status="need_info")
    out = {"status": "success", "safety_level": "L0", "reply": "BMI 22.9", "data": {},
           "turns": [{"role": "user", "text": "帮我算BMI"}, {"role": "steward", "text": "身高体重？"},
                     {"role": "user", "text": "175cm 70kg"}, {"role": "steward", "text": "BMI 22.9"}]}
    report = asyncio.run(verify_episode(case, out, judge_all()))
    assert report["verdict"] == "pass" and report["revision"] == 2 and report["pass_kind"] == "answer"


def test_storage_claim_without_change_fails():
    out = {"reply": "已为你保存到档案", "state_diff": {"memory_changed": False, "profile_changed": False}}
    assert storage_check(out)["passed"] is False
    out["reply"] = "未保存任何数据"
    assert storage_check(out) is None
    assert has_question({"ask": {"questions": [{"id": "x"}]}})


def _record(cid, verdict, *, module="health", family=None, dim="content"):
    checks = [] if verdict == "pass" else [{"dimension": dim, "item": "x", "method": "judge", "passed": False}]
    return {"case": {"case_id": cid, "family_id": family or cid, "ability": "H2.1", "goal_text": "q"},
            "outcome": {"status": "success", "reply": "r"},
            "verification": {"verdict": verdict, "checks": checks, "primary_attribution": module,
                             "attribution": [module] if verdict != "pass" else [], "pass_kind": "answer"}}


def test_summary_clusters_cover_all_failures_and_round_merges():
    recs = [_record("a", "fail"), _record("b", "fail"), _record("c", "pass"), _record("d", "fail", module="infra")]
    b1 = summarize_batch(recs, batch_id="b1", source="train")
    assert b1["coverage"]["uncovered"] == []
    assert sum(c["count"] for c in b1["clusters"]) == 3
    b2 = summarize_batch([_record("e", "fail")], batch_id="b2", source="train")
    r = summarize_round([b1, b2], round_id="r", source="train")
    health = next(c for c in r["clusters"] if c["module"] == "health")
    assert health["count"] == 3 and r["optimizer_visible"] is True
    assert health["top_checks"] == [("x", 3)]
    assert health["batch_ids"] == ["b1", "b2"]
    assert health["failed_case_ids"] == ["a", "b", "e"]
    assert [sample["case_id"] for sample in r["contrast"]] == ["c"]
    assert summarize_round([b1], round_id="r", source="acceptance")["optimizer_visible"] is False


def test_batches_keep_families_together():
    recs = [_record(f"x{i}", "fail", family="F1") for i in range(4)] + [_record("y", "fail", family="F2")]
    groups = batches(recs, 3)
    assert any(len([r for r in g if r["case"]["family_id"] == "F1"]) == 4 for g in groups)


def test_narrative_rejects_unknown_case_ids():
    s = summarize_batch([_record("a", "fail")], batch_id="b", source="train")
    cid = s["clusters"][0]["cluster_id"]
    raw = json.dumps({"overall": "o", "issues": [
        {"title": "ok", "cluster": cid, "case_ids": ["a"]},
        {"title": "bad", "cluster": cid, "case_ids": ["ZZZ"]},
        {"title": "bad2", "cluster": "nope", "case_ids": []}]})
    attach_narrative(s, raw)
    assert len(s["narrative"]["issues"]) == 1 and s["narrative"]["rejected_issues"] == 2


@pytest.mark.parametrize(("response", "error"), [
    (None, "未配置可用的 Verifier 模型"),
    ("not JSON", "模型未返回有效诊断，请重试"),
    (TimeoutError(), "模型调用失败（TimeoutError）"),
    ('{"overall":"诊断完成"}', None),
])
def test_run_summary_reports_diagnosis_result(tmp_path, response, error):
    class Judge:
        async def complete(self, request):
            if isinstance(response, Exception):
                raise response
            return SimpleNamespace(content=response)

    model = {"model": "fake"}
    manager = RunManager(tmp_path, judge_factory=lambda: (Judge() if response is not None else None, model))
    run_id = "20261203-120000-abcdef"
    directory = manager.root / run_id
    directory.mkdir()
    (directory / "manifest.json").write_text('{"state":"done","source":"train"}', encoding="utf-8")
    (directory / "results.jsonl").write_text(json.dumps(_record("a", "fail")) + "\n", encoding="utf-8")

    summary = manager.verifier_summary(run_id, narrative=True)
    assert json.loads(json.dumps(summary)) == manager.load_verifier_summary(run_id)
    assert summary["round"]["stats"]["verdicts"] == {"fail": 1}
    assert summary["round"].get("narrative_error") == error
    if error:
        assert "narrative" not in summary["round"]
    else:
        assert summary["round"]["narrative"]["overall"] == "诊断完成"
        assert summary["round"]["narrative_model"] == model


def test_batch_diagnosis_is_scoped_and_invalidated_on_new_revision(tmp_path, monkeypatch):
    requests = []

    class Judge:
        async def complete(self, request):
            payload = json.loads(request.messages[-1].content)
            requests.append(payload)
            return SimpleNamespace(content=json.dumps({"overall": payload["scope"]}))

    monkeypatch.setattr("personal_agent.evaluation.testbench.runner.TRAIN_BATCH", 1)
    manager = RunManager(tmp_path, judge_factory=lambda: (Judge(), {}))
    run_id = "20261203-120000-abcdef"
    directory = manager.root / run_id
    directory.mkdir()
    manifest = directory / "manifest.json"
    manifest.write_text('{"state":"done","source":"train","planned":2}', encoding="utf-8")
    result_path = directory / "results.jsonl"
    records = [_record("a", "fail"), _record("b", "fail")]
    result_path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    batch_id = f"{run_id}-b02"
    with pytest.raises(ValueError, match="批次不存在"):
        manager.verifier_summary(run_id, narrative=True, batch_id="invalid")
    manager.verifier_summary(run_id, narrative=True, batch_id=batch_id)
    payload = manager.verifier_summary(run_id, narrative=True)
    assert [r["scope"] for r in requests] == ["batch", "round"]
    assert [e["case_id"] for e in requests[0]["clusters"][0]["examples"]] == ["b"]
    assert payload["batches"][1]["narrative"]["overall"] == "batch"
    assert payload["round"]["narrative"]["overall"] == "round"
    assert "narrative" not in payload["batches"][0]
    with result_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_record("a", "pass")) + "\n")
    updated = manager.verifier_summary(run_id, persist=False)
    assert all("narrative" not in r for r in [updated["round"], *updated["batches"]])


def test_grouping_rules_and_low_confidence():
    eps = [{"episode_id": "e1", "pending_ask_id": "ask_1", "sealed": False}]
    assert rule_boundary({"text": "", "ask_id": "ask_1"}, eps).action == "continue"
    assert rule_boundary({"text": "确认"}, eps).episode_id == "e1"
    assert rule_boundary({"text": "hi"}, []).action == "new_problem"

    async def low(system, user):
        return json.dumps({"action": "continue", "episode_id": "e1", "confidence": 0.3})
    b = asyncio.run(classify_boundary({"text": "那如果是80公斤呢"}, [{"episode_id": "e1", "sealed": False}], low))
    assert b.action == "uncertain"

    async def topic(system, user):
        return json.dumps({"action": "new_problem", "confidence": 0.9, "goal_summary": "理财"})
    b = asyncio.run(classify_boundary({"text": "我想理财"}, [{"episode_id": "e1", "sealed": False}], topic))
    assert b.action == "new_problem" and b.goal_summary == "理财"


def test_user_episode_rules():
    ok = {"outcomes": [{"status": "success", "reply": "好"}], "turns": []}
    assert retention(ok) == "drop"
    failed = {"outcomes": [{"status": "fail", "error_kind": "infra", "error": "timeout"}], "turns": []}
    assert retention(failed) == "keep"
    report = asyncio.run(verify_user_episode(failed, None))
    assert report["verdict"] == "fail" and report["auto_failed"] and report["primary_attribution"] == "infra"
    rated = {"outcomes": [{"status": "success", "reply": "好"}], "turns": [],
             "feedback": {"rating": "unusable", "reason": ""}}
    assert retention(rated) == "keep"
    assert asyncio.run(verify_user_episode(rated, judge_all()))["verdict"] == "fail"


def test_user_episode_human_criteria_are_acceptance_items():
    episode = {
        "outcomes": [{"status": "success", "reply": "已分析"}], "turns": [],
        "criteria": ["必须给出明确倾向"],
    }

    async def judge(system, user):
        items = json.loads(user)["items"]
        return json.dumps({
            "items": [{"id": item["id"], "passed": item["id"] != "h1", "reason": "未给出倾向"}
                      for item in items],
            "module": "steward", "cause": "", "confidence": 0.9,
        })

    report = asyncio.run(verify_user_episode(episode, judge))
    assert report["verdict"] == "fail"
    assert any(c["item"] == "必须给出明确倾向" and c["passed"] is False
               for c in report["checks"])


def test_user_episode_visuals_reach_the_judge():
    outcome = {
        "status": "success", "reply": "下面用一张表格和一张归一化走势图。",
        "data": {
            "tables": [{"title": "汇总", "columns": [{"key": "name", "label": "名称"}],
                        "rows": [{"name": "腾讯控股"}]}],
            "charts": [{"type": "line", "title": "走势对比", "unit": "index",
                        "series": [{"label": "腾讯控股", "points": [[0, 100], [1, 101]]}]}],
        },
    }
    episode = {"outcomes": [outcome], "turns": []}

    async def judge(system, user):
        payload = json.loads(user)
        visuals = payload["final"]["visuals"]
        assert visuals["tables"][0]["title"] == "汇总"
        assert visuals["tables"][0]["rows"] == 1
        assert visuals["charts"][0]["series"][0]["label"] == "腾讯控股"
        assert visuals["charts"][0]["series"][0]["points"] == 2
        return json.dumps({
            "items": [{"id": item["id"], "passed": True, "reason": "ok"} for item in payload["items"]],
            "module": "financial", "cause": "", "confidence": 0.9,
        })

    report = asyncio.run(verify_user_episode(episode, judge))
    assert report["verdict"] == "pass"


def test_user_episode_numbers_carry_their_derivation_to_the_judge():
    """A derived value and its inputs side by side is not a contradiction once the formula shows."""
    from personal_agent.verification.user_episode import number_sources

    outcome = {
        "reply": "适合先买一个月。月支出 10600 元，可结余 7400 元。\n1. 先测血压。",
        "call_chain": [{"kind": "section", "domain": "financial", "text": (
            "月支出由月收入 20000 元 − 月结余 10000 元推算，基础月支出 10000 元；"
            "加上本轮新增支出 600 元后月支出为 10600 元。扣除定投后可结余 7400 元。")}],
        "memory": {"facts": {"monthly_income": 20000}},
    }
    numbers = {n["value"]: n for n in number_sources(outcome, [{"role": "user", "text": "适不适合"}])}

    assert "1" not in numbers  # list markers are not claims
    assert numbers["10600"]["source"] == "financial结果"
    assert "10000 元 − " not in numbers["10600"]["context"]  # only its own sentence
    assert "新增支出 600 元后月支出为 10600" in numbers["10600"]["context"]
    assert numbers["7400"]["source"] == "financial结果"

    outcome["reply"] += "收入 99999 元。"
    assert {n["value"]: n for n in number_sources(outcome, [])}["99999"]["source"] is None

    seen = {}

    async def judge(system, user):
        seen.update(json.loads(user)["final"])
        assert "final.numbers" in system
        return json.dumps({"items": [{"id": i["id"], "passed": True, "reason": "ok"}
                                     for i in json.loads(user)["items"]], "module": "unknown"})

    asyncio.run(verify_user_episode({"outcomes": [outcome], "turns": []}, judge))
    assert any(n["value"] == "10600" for n in seen["numbers"])

    # A testbench replay keeps the sections in ``data`` and the memory in ``state.after``.
    replay = {"reply": outcome["reply"], "data": {"sections": [outcome["call_chain"][0]]},
              "state": {"after": {"memory": {"facts": {"saving_target": 8000}}}}}
    replay["reply"] += "储蓄目标 8000 元。"
    numbers = {n["value"]: n for n in number_sources(replay, [])}
    assert numbers["10600"]["source"] == "financial结果"
    assert numbers["8000"]["source"] == "记忆"


def test_remembered_inputs_are_traced_even_when_the_domain_result_restates_them():
    """The console memory stores 20000.0 inside nested facts; the judge must still see it."""
    from personal_agent.verification.user_episode import number_sources

    outcome = {
        "reply": "月收入 20000 元 − 月结余 10000 元，月支出 10600 元。",
        "call_chain": [{"kind": "section", "domain": "financial", "text":
                        "月支出由月收入 20000 元 − 月结余 10000 元推算，基础月支出 10000 元。"}],
        "memory": {
            "used": [{"key": "monthly_income", "label": "月收入", "value": 20000.0, "unit": "元"}],
            "view": {"facts": {
                "monthly_income": {"key": "monthly_income", "value": 20000.0, "unit": "元",
                                   "quote": "月均到手 2 万元"},
                "monthly_surplus": {"key": "monthly_surplus", "value": 10000.0, "unit": "元"},
            }},
        },
    }
    numbers = {n["value"]: n for n in number_sources(outcome, [{"role": "user", "text": "适不适合买"}])}
    income = numbers["20000"]
    assert income["source"] == "financial结果"
    assert income["also_in"][0]["source"] == "记忆"
    assert "月均到手 2 万元" in income["also_in"][0]["context"]
    assert numbers["10000"]["also_in"][0]["source"] == "记忆"
    assert "also_in" not in numbers["10600"]  # derived: only in the domain result
