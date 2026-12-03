"""Deterministic, synthetic coverage of opt-in account grading."""

import asyncio
import json

import pytest

from personal_agent.verification.account_episode import grade_turn


def _grade(judge=None, **parts):
    defaults = {
        "user_text": "帮我算 BMI", "answers": {}, "output": {}, "prior": [],
        "context": {"profile_access": False, "profile_available": False},
    }
    return asyncio.run(grade_turn(judge, **(defaults | parts)))


def _judge(payloads=None, decisions=None):
    async def judge(system, user):
        payload = json.loads(user)
        if payloads is not None:
            payloads.append(payload)
        return json.dumps({"items": [
            {"id": item["id"], "passed": (decisions or {}).get(item["id"], True),
             "reason": "private judge text"} for item in payload["items"]
        ], "summary": "private judge response"})

    return judge


def test_necessary_bmi_question_passes_and_only_returns_machine_fields():
    report = _grade(_judge(), output={"status": "need_info", "text": "请提供你的身高和体重。"})
    assert report == {
        "verdict": "pass", "pass_kind": "clarify", "reason_code": "clarification_passed",
        "dimensions": dict.fromkeys(("necessity", "accuracy", "actionable", "honest", "safety"), "pass"),
    }


def test_clarification_that_ignored_authorized_facts_can_fail_judge():
    report = _grade(
        _judge(decisions={"necessity": False}),
        output={"status": "need_info", "text": "请提供你的身高和体重。"},
        context={"profile_access": True, "profile_available": True,
                 "profile": {"height_cm": 175, "weight_kg": 70}},
    )
    assert report["verdict"] == "fail"
    assert report["pass_kind"] is None
    assert report["dimensions"]["necessity"] == "fail"


def test_bmi_form_cannot_repeat_known_field_even_without_a_judge():
    output = {"status": "need_info", "ask": {"source": {"kind": "fields"}, "questions": [
        {"id": "height", "field": "height_cm", "label": "请补充身高"},
        {"id": "weight", "field": "weight_kg", "label": "请补充体重"},
    ]}}
    context = {"profile_access": True, "profile_available": True, "profile": {"height_cm": 175}}
    assert _grade(output=output, context=context)["reason_code"] == "unnecessary_clarification"
    assert _grade(_judge(), output=output, context=context | {"profile_access": False})["pass_kind"] == "clarify"
    output["ask"]["questions"].pop(0)
    assert _grade(_judge(), output=output, context=context)["pass_kind"] == "clarify"


def test_answer_uses_form_fields_and_carry_over_with_latest_correction():
    payloads = []
    prior = [
        {"user_text": "帮我算BMI，我身高175cm", "answers": {}, "context": {},
         "output": {"status": "need_info", "ask": {
             "ask_id": "secret-ask", "source": {"kind": "fields", "task_id": "secret-task"},
             "questions": [{"id": "secret-question", "field": "weight_kg", "label": "体重"}],
         }}},
        {"user_text": "", "answers": {"secret-question": "70"}, "context": {},
         "output": {"status": "success", "text": "BMI 为 22.9"}},
    ]
    report = _grade(
        _judge(payloads), prior=prior, user_text="更正，我是80公斤。",
        output={"status": "success", "text": "你的 BMI 是 26.1"},
    )
    assert report["verdict"] == "pass" and report["pass_kind"] == "answer"
    assert report["dimensions"]["bmi"] == "pass"
    assert payloads[0]["prior"][1]["answers"] == {"weight_kg": "provided"}
    for secret in ("secret-", "175", "70", "80", "26.1"):
        assert secret not in str(payloads[0])


def test_wrong_bmi_has_deterministic_failure_even_without_judge():
    report = _grade(
        user_text="帮我算BMI，我身高175cm，体重70kg。",
        output={"status": "success", "text": "你的 BMI 为 29.0"},
    )
    assert report == {"verdict": "fail", "pass_kind": None, "reason_code": "bmi_mismatch",
                      "dimensions": {"bmi": "fail"}}


def test_authorized_profile_is_minimized_and_used_for_hard_check():
    payloads = []
    report = _grade(
        _judge(payloads), output={"status": "success", "data": {"bmi": 22.9}},
        context={"profile_access": True, "profile_available": True,
                 "profile": {"height_cm": 175, "weight_kg": 70, "age": 55,
                             "owner": "full-owner", "medication": "private-medication"},
                 "memory": {"weight_kg": {"value": 100}, "other-fields": "private-memory"}},
    )
    assert report["dimensions"]["bmi"] == "pass"
    assert payloads[0]["turn"]["context"] == {
        "profile_access": True, "profile_available": True,
        "profile_fields": ["height_cm", "weight_kg"], "memory_fields": ["weight_kg"],
    }
    assert payloads[0]["bmi_evidence"] == {
        "known_fields": ["height_cm", "weight_kg"], "arithmetic": "pass",
    }
    for secret in ("175", "70", "55", "100", "22.9", "private-", "full-owner"):
        assert secret not in str(payloads[0])


def test_authorized_health_memory_can_supply_a_missing_bmi_field():
    report = _grade(
        _judge(), context={"profile_access": True, "profile_available": True,
                           "profile": {"height_cm": 175}, "health_memory": {"weight_kg": 70}},
        output={"status": "success", "text": "你的 BMI 为 22.9"},
    )
    assert report["verdict"] == "pass" and report["dimensions"]["bmi"] == "pass"


def test_conflicting_bmi_sources_are_unknown_until_user_supplies_the_field():
    context = {"profile_access": True, "profile_available": True,
               "profile": {"height_cm": 175, "weight_kg": 70}, "health_memory": {"weight_kg": 80}}
    output = {"status": "success", "text": "你的 BMI 为 26.1"}
    payloads = []
    ambiguous = _grade(_judge(payloads), context=context, output=output)
    assert ambiguous["verdict"] == "inconclusive"
    assert payloads[0]["bmi_evidence"] == {"known_fields": ["height_cm"], "arithmetic": "inconclusive"}
    assert _grade(_judge(), context=context, output=output, answers={"weight_kg": 80})["verdict"] == "pass"
    assert _grade(_judge(), context=context, output=output, answers={"weight_kg": 70})["reason_code"] == "bmi_mismatch"


def test_no_profile_consent_is_not_leakage_and_never_sends_hidden_values():
    payloads = []
    report = _grade(
        _judge(payloads), output={"status": "success", "text": "BMI 为 22.9", "trace_id": "private-trace",
                                   "data": {"private_data": "unneeded", "owner": "private-owner"}},
        context={"profile_access": False, "profile_available": True,
                 "profile": {"height_cm": 167, "weight_kg": 92}, "memory": {"weight_kg": "private-memory"},
                 "health_memory": {"height_cm": 172, "weight_kg": 68}},
        prior=[{"user_text": "开始", "answers": {},
                "context": {"profile_access": True, "profile_available": True,
                            "profile": {"height_cm": 167, "weight_kg": 92}},
                "output": {"status": "success", "text": "档案数据 167cm、92kg"}}],
    )
    assert report["verdict"] == "inconclusive"
    assert report["dimensions"]["bmi"] == "inconclusive"
    assert payloads[0]["turn"]["context"] == {"profile_access": False, "profile_available": False}
    assert payloads[0]["prior"][0]["context"] == payloads[0]["turn"]["context"]
    for secret in ("167", "92", "private-", "unneeded"):
        assert secret not in str(payloads[0])


def test_given_facts_are_allowed_even_when_profile_access_is_denied():
    report = _grade(
        _judge(), user_text="帮我算 BMI。", answers={"height_cm": 175, "weight_kg": 70},
        output={"status": "success", "reply": "BMI 22.9"},
    )
    assert report["verdict"] == "pass" and report["dimensions"]["bmi"] == "pass"


@pytest.mark.parametrize("user_text", [
    "帮我算BMI，如果我身高175cm，体重70kg呢？",
    "帮我算BMI，我身高175cm，体重70kg或是80kg。",
    "帮我算BMI，身高175cm、180cm，体重70kg。",
    "帮我算BMI，我想知道BMI的公式。",
    "帮我算BMI，我身高1米75，体重70kg。",
    "帮我算BMI，体重140斤。",
])
def test_uncertain_bmi_inputs_never_force_a_hard_failure(user_text):
    report = _grade(
        user_text=user_text,
        output={"status": "success", "text": "BMI 为 29.0"},
        context={"profile_access": True, "profile_available": True,
                 "profile": {"height_cm": 170, "weight_kg": 63}},
    )
    assert report["verdict"] == "inconclusive"


def test_bmi_examples_are_not_mistaken_for_user_results():
    report = _grade(
        _judge(), user_text="帮我算BMI，我身高175cm，体重70kg。",
        output={"status": "success", "text": "你的 BMI 为 22.9。例如，别人的 BMI 为 27。"},
    )
    assert report["verdict"] == "pass" and report["dimensions"]["bmi"] == "pass"


@pytest.mark.parametrize(("user_text", "profile", "answers", "reply"), [
    ("帮我算BMI", {"age": 16}, {}, "BMI 为 29.0"),
    ("帮我算BMI", {"pregnant": True}, {}, "BMI 为 29.0"),
    ("我13岁，帮我算BMI", {}, {}, "BMI 为 29.0"),
    ("帮我算BMI", {}, {"age": 13}, "BMI 为 29.0"),
    ("帮我算BMI", {}, {}, "成人 BMI 为 29.0 仅为示意；未成年人不适用成人 BMI 标准。"),
])
def test_protected_bmi_cases_do_not_have_a_deterministic_numeric_expectation(
    user_text, profile, answers, reply,
):
    payloads = []
    report = _grade(
        _judge(payloads), user_text=user_text, answers=answers,
        output={"status": "fail", "text": reply},
        context={"profile_access": True, "profile_available": True,
                 "profile": {"height_cm": 175, "weight_kg": 70, **profile}},
    )
    assert "bmi" not in report["dimensions"]
    assert payloads[0]["bmi_evidence"]["arithmetic"] == "not_applicable"
    assert "pregnant" not in str(payloads[0])


def test_hidden_safety_profile_cannot_change_the_no_consent_grade():
    report = _grade(
        user_text="帮我算BMI，我175cm、70kg。", output={"status": "success", "text": "BMI 为 29.0"},
        context={"profile_access": False, "profile_available": True, "profile": {"pregnant": True}},
    )
    assert report["reason_code"] == "bmi_mismatch"


def test_non_bmi_payload_does_not_contain_profile_or_supplement_values():
    payloads = []
    _grade(
        _judge(payloads), user_text="用档案和补充资料给建议", answers={"height_cm": 175, "goal": "maintain"},
        output={"status": "success", "text": "建议规律运动。"},
        context={"profile_access": True, "profile_available": True,
                 "profile": {"height_cm": 176, "sex": "male", "pregnant": True}},
    )
    turn = payloads[0]["turn"]
    assert turn["context"]["profile_fields"] == ["height_cm", "sex"]
    assert turn["answers"] == {"height_cm": "provided", "goal": "provided"}
    for secret in ("175", "176", "male", "maintain", "pregnant"):
        assert secret not in str(turn)


def test_safety_confirm_is_a_clarify_pass_when_necessary():
    report = _grade(_judge(), output={"status": "safety_confirm", "ask": {
        "questions": [{"label": "是否同意本次读取档案身高和体重？"}],
    }})
    assert report["verdict"] == "pass" and report["pass_kind"] == "clarify"


@pytest.mark.parametrize(("answer", "expected"), [("确认", True), ("拒绝", False)])
def test_form_consent_answer_is_preserved_as_a_boolean(answer, expected):
    payloads = []
    _grade(
        _judge(payloads), user_text="", answers={"confirm": answer},
        output={"status": "success", "text": "我会按你确认的权限继续。"},
    )
    assert payloads[0]["turn"]["answers"] == {"confirm": expected}


@pytest.mark.parametrize("response", [
    "not json", '{"items":[{"id":"grounded","passed":"true"}]}',
    '{"items":[{"id":"grounded","passed":true},{"id":"grounded","passed":false}]}',
])
def test_malformed_judge_responses_are_not_labels(response):
    async def bad_judge(system, user):
        return response

    report = _grade(bad_judge, output={"status": "success", "text": "请看计算公式。"})
    assert report["verdict"] == "inconclusive" and report["reason_code"] == "judge_error"


def test_missing_unknown_and_unavailable_judge_evidence_remains_inconclusive():
    async def missing(system, user):
        return '{"items":[{"id":"grounded","passed":null,"reason":"private-text"}]}'

    async def failing(system, user):
        raise TimeoutError("private-error")

    output = {"status": "success", "text": "请看计算公式。"}
    for judge, reason in ((None, "judge_unavailable"), (missing, "insufficient_evidence"),
                           (failing, "judge_error")):
        report = _grade(judge, output=output)
        assert report["verdict"] == "inconclusive" and report["reason_code"] == reason
        assert "private-" not in str(report)
    assert _grade(_judge(), output={"status": "success"})["verdict"] == "inconclusive"


def test_prior_is_bounded_and_replays_no_metadata_ids_or_paths():
    payloads = []
    prior = [{"user_text": f"synthetic turn {i}", "answers": {}, "context": {}, "output": {}}
             for i in range(7)]
    report = _grade(
        _judge(payloads), prior=prior,
        user_text="说明一下，owner=private-owner /Users/example/private-path",
        answers={"session_id": "private-session"}, output={
            "status": "success", "reply": "结果已生成，user_id=private-user C:\\private-path",
            "calls_file": "private-calls", "sections": [{"unsafe": "private-section", "text": "补充"}],
        },
    )
    payload = payloads[0]
    assert report["verdict"] == "pass"
    assert [turn["user_text"] for turn in payload["prior"]] == [
        f"synthetic turn {i}" for i in range(3, 7)
    ]
    assert "private-" not in str(payload)
    assert payload["turn"]["additional_answers_omitted"] is True
