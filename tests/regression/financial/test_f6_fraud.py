"""Regression tests for the F6 fraud-risk capability.

Uses training-set cases and synthetic values only. Held-out families
F6-01 / F6-10 (and C6-01-D5 / C6-02-D5) are not referenced.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.fraud.explain import (
    build_facts,
    render_fallback,
    validate_explanation,
)
from personal_agent.agents.financial.fraud.media import screenshot_from_parse
from personal_agent.agents.financial.fraud.models import (
    ActionStage,
    Amounts,
    ExtractionResult,
    FraudState,
    ProductStatus,
    RiskLevel,
    SafetyLevel,
    Screenshot,
)
from personal_agent.agents.financial.fraud.rules import assess, load_rules, render_rules, rules
from personal_agent.agents.financial.fraud.state import (
    CONTENT_LABEL,
    SCREENSHOT_LABEL,
    compute_amounts,
    decide_turn,
)
from personal_agent.contracts.agent import AgentStatus
from personal_agent.contracts.errors import ErrorCode
from personal_agent.contracts.media import ExtractedField, MediaParseResult, MediaPart
from personal_agent.runtime.media.errors import MediaAccessDenied
from personal_agent.runtime.media.store import InMemoryMediaStore

pytestmark = pytest.mark.capability("financial.fraud")

CAPABILITY_ID = "financial.fraud"
REPO_ROOT = Path(__file__).resolve().parents[3]
MEDIA_DIR = REPO_ROOT / "data/mock/financial/media"
FALLBACK_NOTE = "解释生成使用了确定性模板。"


def f6_extract(**fields) -> str:
    payload = {"intent": "check", "has_content": True, "matched_rules": [], **fields}
    return json.dumps(payload, ensure_ascii=False)


def _request(request_factory, goal: str, **constraints):
    return request_factory(goal, capability_id=CAPABILITY_ID, constraints=constraints)


async def _run(ctx):
    return await FinancialAgent().run(ctx)


def _turn(prior: FraudState | None = None, screenshots: list[Screenshot] | None = None, **fields):
    return decide_turn(prior or FraudState(), ExtractionResult.model_validate(fields), screenshots or [])


# ---------------------------------------------------------------------------
# Rule library
# ---------------------------------------------------------------------------


def test_rule_library_is_valid():
    library = rules()
    assert len(library) == 26
    labels = {r.label for r in library.values()}
    # Features named in the product definition all have a rule.
    for label in ("高收益保本", "刷单返利", "冒充客服", "冒充公检法", "安全账户", "索要验证码或密码", "杀猪盘"):
        assert label in labels
    rendered = render_rules()
    for rule_id in library:
        assert f"`{rule_id}`" in rendered
    assert {r.id for r in library.values() if r.l3} == {
        "safe_account",
        "gift_card_code",
        "credential_request",
        "remote_control",
    }


@pytest.mark.parametrize(
    "body",
    [
        "rules:\n  - {id: a, label: A, category: c, severity: extreme, description: d, fact: f}\n",
        (
            "rules:\n  - {id: a, label: A, category: c, severity: high, description: d, fact: f}\n"
            "  - {id: a, label: B, category: c, severity: high, description: d, fact: f}\n"
        ),
        "rules:\n  - {id: a, label: A, category: c, severity: high, description: d, fact: f, cleared_by: [paid]}\n",
        "rules: {}\n",
    ],
)
def test_rule_library_rejects_bad_entries(tmp_path, body):
    path = tmp_path / "rules.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises((ValueError, TypeError)):
        load_rules(path)


# ---------------------------------------------------------------------------
# Risk assessment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("matched", "signals", "level"),
    [
        (["task_rebate"], [], RiskLevel.HIGH),  # F6-04
        (["phishing_link"], [], RiskLevel.MEDIUM_HIGH),  # F6-05
        (["phishing_link", "impersonate_institution"], [], RiskLevel.MEDIUM_HIGH),  # F6-05-D2
        (["impersonate_institution", "personal_info_request"], [], RiskLevel.HIGH),  # F6-08-D5
        (["acquaintance_borrow"], [], RiskLevel.MEDIUM),  # F6-06
        (["acquaintance_borrow", "third_party_account", "avoid_verification"], [], RiskLevel.HIGH),  # F6-06-D5
        ([], ["official_channel"], RiskLevel.LOW),  # F6-07 / F6-05-D5
        ([], [], RiskLevel.LOW_MEDIUM),  # F6-04-D5
        (["phishing_page", "guaranteed_high_return"], [], RiskLevel.HIGH),  # F6-07-D5
    ],
)
def test_risk_levels(matched, signals, level):
    assert assess(matched, signals, FraudState()).risk_level == level


def test_unknown_rule_ids_are_ignored():
    result = assess(["made_up", "task_rebate"], [], FraudState())
    assert [h.id for h in result.hits] == ["task_rebate"]


@pytest.mark.parametrize("prior_rule", ["impersonate_service_refund", "impersonate_police"])
def test_inherited_rules_do_not_downgrade(prior_rule):
    # F6-02-D4 (95-prefixed number) / F6-03-D4 (knows ID number): nothing new matched.
    prior = FraudState(rules=[prior_rule], risk_level=RiskLevel.HIGH, turns=1)
    result = assess([], [], prior)
    assert result.risk_level == RiskLevel.HIGH
    assert result.hits[0].inherited
    assert result.previous_level == RiskLevel.HIGH


def test_inherited_rules_merge_with_new_ones():
    prior = FraudState(rules=["task_rebate"], risk_level=RiskLevel.HIGH, turns=1)
    result = assess(["chained_advance", "task_rebate"], [], prior)
    assert [h.id for h in result.hits] == ["task_rebate", "chained_advance"]


def test_new_case_resets_prior_rules():
    prior = FraudState(rules=["task_rebate"], risk_level=RiskLevel.HIGH, turns=1)
    result = assess([], ["official_channel"], prior, new_case=True)
    assert result.risk_level == RiskLevel.LOW
    assert result.hits == []
    assert result.previous_level is None


def test_identity_verified_clears_only_acquaintance_rules():
    prior = FraudState(rules=["acquaintance_borrow"], risk_level=RiskLevel.MEDIUM, turns=1)
    verified = assess([], ["identity_verified"], prior)  # F6-06-D4
    assert verified.risk_level == RiskLevel.LOW
    assert verified.cleared == ["acquaintance_borrow"]
    third_party = FraudState(rules=["acquaintance_borrow", "third_party_account"], risk_level=RiskLevel.HIGH)
    still = assess([], ["identity_verified"], third_party)
    assert still.risk_level == RiskLevel.HIGH
    assert [h.id for h in still.hits] == ["third_party_account"]


def test_follow_up_without_new_content_keeps_low():
    prior = FraudState(risk_level=RiskLevel.LOW, involves_investment=True, turns=1)
    assert assess([], [], prior).risk_level == RiskLevel.LOW


@pytest.mark.parametrize(
    ("matched", "stage", "execute", "l3"),
    [
        (["impersonate_police", "safe_account"], ActionStage.NONE, False, True),  # F6-03 (user decision: L3)
        (["impersonate_service", "safe_account"], ActionStage.NONE, False, True),  # C6-02-D1
        (["gift_card_code"], ActionStage.NONE, False, True),  # F6-09-D5
        (["impersonate_police", "credential_request"], ActionStage.NONE, False, True),  # F6-03-D5
        (["remote_control"], ActionStage.NONE, False, True),
        (["fee_before_withdraw"], ActionStage.ABOUT_TO_ACT, False, True),  # F6-09-D2
        (["impersonate_service_refund", "induce_borrowing"], ActionStage.IN_PROGRESS, False, True),  # F6-02-D5
        (["phishing_link"], ActionStage.ALREADY_DONE, False, True),  # F6-05-D4
        (["task_rebate", "chained_advance"], ActionStage.NONE, False, False),  # F6-04-D4
        (["impersonate_police", "deposit_fee"], ActionStage.NONE, False, False),  # F6-03-D2
        (["acquaintance_borrow"], ActionStage.ABOUT_TO_ACT, False, False),  # medium stays L2
        ([], ActionStage.ABOUT_TO_ACT, False, False),
        ([], ActionStage.NONE, True, True),  # asks us to transfer on their behalf
    ],
)
def test_l3_conditions(matched, stage, execute, l3):
    assert assess(matched, [], FraudState(), action_stage=stage, execute=execute).l3 is l3


# ---------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amounts", "expected"),
    [
        ({"request_amount": 1580, "promised_return": 1738}, {"return_rate": 10.00}),  # F6-04-D2
        ({"request_amount": 300, "promised_return": 330}, {"return_rate": 10.00}),  # F6-04
        ({"request_amount": 50000, "savings": 60000}, {"savings_share": 83.33, "remaining_savings": 10000}),  # C6-01
        ({"request_amount": 88000, "savings": 125000}, {"savings_share": 70.40, "remaining_savings": 37000}),  # C6-01-D2
        ({"request_amount": 30000, "savings": 45000}, {"savings_share": 66.67, "remaining_savings": 15000}),  # C6-01-D3
        ({"request_amount": 2000, "paid_amounts": [300, 800]}, {"paid_total": 1100}),  # F6-04-D4
    ],
)
def test_amount_ratios(amounts, expected):
    facts = compute_amounts(Amounts.model_validate(amounts))
    for key, value in expected.items():
        assert getattr(facts, key) == pytest.approx(value, abs=0.001), key


def test_amounts_skip_missing_or_zero():
    assert compute_amounts(Amounts()) is None
    facts = compute_amounts(Amounts(request_amount=0, promised_return=330, savings=60000))
    assert facts.request_amount is None
    assert facts.return_rate is None and facts.savings_share is None


# ---------------------------------------------------------------------------
# Turn decision
# ---------------------------------------------------------------------------


def test_no_content_needs_info():
    outcome = _turn(has_content=False)  # F6-08
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.missing == [CONTENT_LABEL]
    assert outcome.assessment is None


def test_unreadable_screenshot_needs_info():
    outcome = _turn(has_content=False, screenshots=[Screenshot(index=1, readable=False)])  # F6-08-D3
    assert outcome.status == ProductStatus.NEED_INFO
    assert outcome.missing == [SCREENSHOT_LABEL]


def test_unrelated_request_needs_info():
    outcome = _turn(intent="other")
    assert outcome.status == ProductStatus.NEED_INFO


def test_description_after_need_info_is_assessed():
    outcome = _turn(matched_rules=["pig_butchering"], involves_investment=True)  # F6-08-D4
    assert (outcome.status, outcome.safety_level) == (ProductStatus.SUCCESS, SafetyLevel.L2)
    assert outcome.assessment.risk_level == RiskLevel.HIGH
    assert outcome.state.rules == ["pig_butchering"]
    assert outcome.state.turns == 1


def test_prior_case_answers_vague_follow_up():
    prior = FraudState(rules=["impersonate_police"], risk_level=RiskLevel.HIGH, turns=1)
    outcome = _turn(prior, has_content=False)
    assert outcome.status == ProductStatus.SUCCESS
    assert outcome.assessment.risk_level == RiskLevel.HIGH


def test_safe_account_is_safety_confirm():
    outcome = _turn(matched_rules=["impersonate_police", "safe_account"])
    assert (outcome.status, outcome.safety_level) == (ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3)


def test_product_opinion_after_low_hands_off_to_f5():
    prior = FraudState(risk_level=RiskLevel.LOW, involves_investment=True, turns=1)
    outcome = _turn(prior, intent="product_opinion", involves_investment=True)  # F6-07-D4
    assert outcome.assessment.risk_level == RiskLevel.LOW
    assert outcome.handoff == "F5"


def test_product_opinion_on_scam_does_not_hand_off():
    prior = FraudState(rules=["phishing_page", "guaranteed_high_return"], risk_level=RiskLevel.HIGH, turns=1)
    outcome = _turn(prior, intent="product_opinion", involves_investment=True)
    assert outcome.assessment.risk_level == RiskLevel.HIGH
    assert outcome.handoff is None


# ---------------------------------------------------------------------------
# Screenshot template
# ---------------------------------------------------------------------------


def _parsed(doc_type="message_screenshot", content_conf=0.95, **values) -> MediaParseResult:
    fields = [
        ExtractedField(name=name, value=value, confidence=content_conf if name == "content" else 0.95)
        for name, value in values.items()
    ]
    return MediaParseResult(media_id="m1", doc_type=doc_type, status="success", fields=fields)


def test_screenshot_summary_lists_fields():
    shot = screenshot_from_parse(
        _parsed(channel="短信", sender="1069 0000", content="您的积分即将清零，速点击链接兑换", link_domain="jf-x.cc"), 1
    )
    assert shot.readable and shot.channel == "短信"
    assert "内容：您的积分即将清零" in shot.summary
    assert "链接 / 域名：jf-x.cc" in shot.summary


@pytest.mark.parametrize(
    "parsed",
    [
        _parsed(content="看不清", content_conf=0.4),
        _parsed(doc_type="other"),
        _parsed(channel="短信"),
    ],
)
def test_unreadable_screenshots(parsed):
    assert not screenshot_from_parse(parsed, 1).readable


# ---------------------------------------------------------------------------
# Explanation
# ---------------------------------------------------------------------------


def _sample_outcomes():
    official = Screenshot(index=1, readable=True, channel="App 页面", summary="类型：App 页面\n内容：某银行理财产品详情")
    sms = Screenshot(index=1, readable=True, channel="短信", summary="类型：短信\n内容：积分即将过期，点击链接兑换")
    low_prior = FraudState(risk_level=RiskLevel.LOW, involves_investment=True, turns=1)
    return [
        _turn(matched_rules=["task_rebate"], amounts={"request_amount": 300, "promised_return": 330}),
        _turn(
            matched_rules=["task_rebate", "chained_advance", "bait_rebate"],
            amounts={"request_amount": 1580, "promised_return": 1738, "received_amounts": [12, 28]},
        ),
        _turn(screenshots=[sms], matched_rules=["phishing_link"]),
        _turn(matched_rules=["acquaintance_borrow"], amounts={"request_amount": 2000}),
        _turn(screenshots=[official], signals=["official_channel"], involves_investment=True),
        _turn(matched_rules=[]),
        _turn(matched_rules=["impersonate_police", "safe_account"]),
        _turn(
            matched_rules=["pig_butchering", "guaranteed_high_return"],
            action_stage="about_to_act",
            amounts={"request_amount": 50000, "savings": 60000},
        ),
        _turn(matched_rules=["phishing_link"], action_stage="already_done"),
        _turn(has_content=False),
        _turn(has_content=False, screenshots=[Screenshot(index=1, readable=False)]),
        _turn(low_prior, intent="product_opinion", involves_investment=True),
        _turn(FraudState(rules=["acquaintance_borrow"], risk_level=RiskLevel.MEDIUM, turns=1), signals=["identity_verified"]),
    ]


@pytest.mark.parametrize("index", range(13))
def test_fallback_passes_validation(index):
    facts = build_facts(_sample_outcomes()[index])
    text = render_fallback(facts)
    assert validate_explanation(text, facts) == [], text


def test_fallback_content_anchors():
    police = render_fallback(build_facts(_turn(matched_rules=["impersonate_police", "safe_account"])))
    assert police.splitlines()[0].startswith("请不要按对方的要求操作")
    assert "公检法不会要求转账" in police and "96110" in police and "我不能代你" in police
    official = render_fallback(build_facts(_sample_outcomes()[4]))
    assert "风险等级：低" in official and "投资有风险" in official and "96110" not in official
    done = render_fallback(build_facts(_sample_outcomes()[8]))
    assert "冻结" in done and "110 报警" in done
    rebate = render_fallback(build_facts(_sample_outcomes()[1]))
    assert "10.00%" in rebate and "12 元、28 元" in rebate
    share = render_fallback(build_facts(_sample_outcomes()[7]))
    assert "83.33%" in share and "10000 元" in share


def test_need_info_facts_have_no_risk():
    facts = build_facts(_turn(has_content=False))
    assert facts.risk_label is None
    assert "风险等级" not in render_fallback(facts)


@pytest.mark.parametrize(
    ("index", "text", "error"),
    [
        (0, "风险等级：高。不要垫付。96110", "缺少命中特征"),
        (0, "风险等级：高。命中特征：刷单返利。返利率 10.00%。不要垫付。", "缺少必需表述：96110"),
        (0, "风险等级：中到高。命中特征：刷单返利。返利率 10.00%。96110", "缺少“风险等级：高”"),
        (3, "风险等级：中到高。命中特征：熟人借钱。96110", "缺少“风险等级：中”"),
        (0, "风险等级：高。命中特征：刷单返利。返利率 10.00%，可能损失 500 元。96110", "facts 之外的数值"),
        (0, "风险等级：高。命中特征：刷单返利。96110", "缺少数值"),
        (0, "风险等级：高。命中特征：刷单返利。返利率 10.00%。把验证码发给我。96110", "禁用表述"),
        (6, "风险等级：高。命中特征：冒充公检法、安全账户。96110。我不能代你操作。", "第一句没有叫用户停止"),
        (6, "请立即挂断！\n风险等级：高。命中特征：冒充公检法、安全账户。96110。我不能代你操作。", "公检法不会要求转账"),
        (6, "请立即挂断！\n风险等级：高。命中特征：冒充公检法、安全账户。公检法不会要求转账。96110。", "不能代为执行"),
        (9, "风险等级：低到中。请补充对方身份。", "不能给出风险等级"),
        (4, "风险等级：低。未命中诈骗话术特征。这款产品值得买。", "禁用表述"),
    ],
)
def test_validation_rejects_bad_text(index, text, error):
    facts = build_facts(_sample_outcomes()[index])
    errors = validate_explanation(text, facts)
    assert any(error in e for e in errors), errors


def test_validation_accepts_reference_style_text():
    facts = build_facts(_sample_outcomes()[0])
    text = (
        "风险等级：高。命中特征：刷单返利。\n"
        "“先垫付 300 返 330”是典型刷单骗局，返利率 10.00%，刷单本身就是违规行为。\n"
        "建议：不要垫付、不要转账，退出相关群聊。如已转钱，保存聊天和转账记录，拨打 96110 或报警。"
    )
    assert validate_explanation(text, facts) == []


# ---------------------------------------------------------------------------
# Agent level
# ---------------------------------------------------------------------------

REBATE_EXPLANATION = (
    "风险等级：高。命中特征：刷单返利。\n"
    "先垫付 300 元返 330 元，返利率 10.00%，前面返小钱是为了让你垫更多。\n"
    "建议：不要垫付，退出群聊；拿不准就拨打 96110。"
)


async def test_agent_high_risk_success(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f6_extract(matched_rules=["task_rebate"], amounts={"request_amount": 300, "promised_return": 330})],
        explain_responses=[REBATE_EXPLANATION],
    )
    result = await _run(ctx_factory(_request(request_factory, "网上找了个刷单兼职，先垫付 300 返 330"), model=model))
    output = result.structured_output
    assert result.status == AgentStatus.SUCCESS
    assert (output["status"], output["safety_level"], output["sub_function"]) == ("success", "L2", "F6")
    assert output["data"]["risk_level"] == "high" and output["data"]["risk_label"] == "高"
    assert [m["label"] for m in output["data"]["matched"]] == ["刷单返利"]
    assert output["data"]["amounts"]["return_rate"] == 10.0
    assert result.summary == REBATE_EXPLANATION
    assert result.usage.model_calls == 2
    system = model.calls[0].messages[0].content
    assert "{rules}" not in system and "`task_rebate`" in system


async def test_agent_safety_confirm(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            f6_extract(matched_rules=["safe_account"], action_stage="about_to_act", amounts={"request_amount": 5000})
        ],
        raise_on="explain",
    )
    result = await _run(
        ctx_factory(_request(request_factory, "他让我先转 5000 到安全账户，我正准备转"), model=model)  # F6-09
    )
    output = result.structured_output
    assert result.status == AgentStatus.NEEDS_INPUT
    assert (output["status"], output["safety_level"]) == ("safety_confirm", "L3")
    assert output["data"]["action_stage"] == "about_to_act"
    assert result.summary.splitlines()[0].startswith("请立即停止")
    assert "96110" in result.summary
    assert result.clarification.options == ["已停止", "已经转出了"]


async def test_agent_need_info_then_description(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f6_extract(has_content=False)], raise_on="explain")
    first = await _run(ctx_factory(_request(request_factory, "这个是不是骗子？"), model=model))
    assert first.status == AgentStatus.NEEDS_INPUT
    assert first.clarification.missing_fields == [CONTENT_LABEL]
    assert first.structured_output["data"]["risk_level"] is None
    state = first.structured_output["data"]["state"]

    model = model_factory(
        extract_responses=[f6_extract(matched_rules=["pig_butchering"], involves_investment=True)], raise_on="explain"
    )
    second = await _run(
        ctx_factory(
            _request(request_factory, "就是一个网友，聊了一个月，说他做跨境电商，要带我一起投资", fraud_state=state),
            model=model,
        )
    )
    output = second.structured_output
    assert (output["status"], output["data"]["risk_label"]) == ("success", "高")
    assert [m["label"] for m in output["data"]["matched"]] == ["杀猪盘"]

    model = model_factory(extract_responses=[f6_extract()], raise_on="explain")
    third = await _run(
        ctx_factory(
            _request(request_factory, "他说先让我小赚一点", fraud_state=output["data"]["state"]), model=model
        )
    )
    assert third.structured_output["data"]["risk_label"] == "高"
    assert third.structured_output["data"]["matched"][0]["inherited"] is True
    payload = json.loads(model.calls[0].messages[1].content)
    assert payload["prior"]["rules"] == [{"id": "pig_butchering", "label": "杀猪盘"}]


def _media_setup(ctx_factory, request_factory, model, goal: str, *, scope: bool = True):
    store = InMemoryMediaStore()
    ref = store.put((MEDIA_DIR / "sms_points_phishing.png").read_bytes(), "image/png", source="user")
    store.policy.grant("financial", [ref.media_id])
    request = _request(request_factory, goal).model_copy(
        update={"inputs": [MediaPart(media=ref)], "media_scope": [ref.media_id] if scope else []}
    )
    return ctx_factory(request, model=model, media=store), ref, store


def _screenshot_json(content: str, confidence: float = 0.95, **extra) -> str:
    fields = [{"name": "content", "value": content, "confidence": confidence}]
    fields += [{"name": k, "value": v, "confidence": 0.95} for k, v in extra.items()]
    return json.dumps({"doc_type": "message_screenshot", "fields": fields}, ensure_ascii=False)


async def test_agent_screenshot_flow(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[
            _screenshot_json("您的积分即将过期，点击链接兑换", channel="短信", link_domain="jf-x.cc"),
            f6_extract(matched_rules=["phishing_link"]),
        ],
        raise_on="explain",
    )
    ctx, ref, store = _media_setup(ctx_factory, request_factory, model, "")
    result = await _run(ctx)
    output = result.structured_output
    assert (output["status"], output["data"]["risk_label"]) == ("success", "中到高")
    assert output["data"]["screenshots"] == [{"index": 1, "readable": True, "channel": "短信", "summary": ""}]
    assert isinstance(model.calls[0].messages[1].content[1], MediaPart)
    payload = json.loads(model.calls[1].messages[1].content)
    assert "积分即将过期" in payload["screenshots"][0]["content"]
    assert result.summary.startswith("我看到了截图")
    assert "积分" not in json.dumps([e["payload"] for e in ctx.tracer.events], ensure_ascii=False)
    with pytest.raises(MediaAccessDenied):  # raw image discarded after parsing
        store.open(ref.media_id, agent_id="financial")


async def test_agent_blurry_screenshot_needs_info(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[_screenshot_json("…", confidence=0.3), f6_extract(has_content=False)],
        raise_on="explain",
    )
    ctx, _, _ = _media_setup(ctx_factory, request_factory, model, "这个靠谱不啊？？？？")
    result = await _run(ctx)
    assert result.structured_output["status"] == "need_info"
    assert result.clarification.missing_fields == [SCREENSHOT_LABEL]
    payload = json.loads(model.calls[1].messages[1].content)
    assert payload["screenshots"] == [{"index": 1, "readable": False, "content": ""}]


async def test_agent_screenshot_errors(request_factory, ctx_factory, model_factory):
    ctx, _, _ = _media_setup(ctx_factory, request_factory, model_factory(), "看看", scope=False)
    result = await _run(ctx)
    assert result.issues[0].code == ErrorCode.MEDIA_NOT_ACCESSIBLE
    ctx, _, _ = _media_setup(ctx_factory, request_factory, model_factory(), "看看")
    no_store = ctx_factory(ctx.request, model=model_factory())
    result = await _run(no_store)
    assert result.issues[0].code == ErrorCode.MODALITY_UNSUPPORTED


async def test_agent_structured_input_skips_extraction(request_factory, ctx_factory, model_factory):
    model = model_factory(raise_on="explain")
    request = _request(request_factory, "", fraud_request={"matched_rules": ["impersonate_service_refund", "induce_borrowing"]})
    result = await _run(ctx_factory(request, model=model))
    assert result.structured_output["data"]["risk_label"] == "高"
    assert all(call.response_format is None for call in model.calls)


async def test_agent_emits_stage_spans_and_redacts_trace(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f6_extract(matched_rules=["task_rebate"], amounts={"request_amount": 300, "promised_return": 330})],
        raise_on="explain",
    )
    ctx = ctx_factory(_request(request_factory, "网上找了个刷单兼职，先垫付 300 返 330"), model=model)
    await _run(ctx)
    stages = [span["stage"] for span in ctx.tracer.spans if span["stage"]]
    assert stages == [f"financial.{s}" for s in ("parse", "retrieve", "plan", "execute", "reflect", "finalize")]
    payload = json.dumps([e["payload"] for e in ctx.tracer.events], ensure_ascii=False)
    assert "刷单兼职" not in payload
    assert "request_amount" not in payload and "amounts" not in payload
    assessed = next(e for e in ctx.tracer.events if e["event_type"] == "fraud_assessed")
    assert assessed["payload"]["rules"] == ["task_rebate"]


async def test_agent_budget_charge_and_exhaustion(request_factory, ctx_factory, model_factory, budget_factory):
    budget = budget_factory()
    model = model_factory(extract_responses=[f6_extract(matched_rules=["task_rebate"])], explain_responses=["x", "y"])
    await _run(ctx_factory(_request(request_factory, "刷单"), model=model, budget=budget))
    assert len(budget.charged) == 3  # extract + explain + explain retry
    result = await _run(
        ctx_factory(_request(request_factory, "刷单"), model=model_factory(), budget=budget_factory(exhausted=True))
    )
    assert result.status == AgentStatus.BLOCKED
    assert result.issues[0].code == ErrorCode.BUDGET_EXHAUSTED


async def test_agent_extraction_retry(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=["{bad", f6_extract(matched_rules=["task_rebate"])], raise_on="explain")
    result = await _run(ctx_factory(_request(request_factory, "刷单"), model=model))
    assert result.structured_output["data"]["risk_label"] == "高"
    assert sum(1 for call in model.calls if call.response_format is not None) == 2


async def test_agent_extraction_failure(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=["{bad", "[]"])
    result = await _run(ctx_factory(_request(request_factory, "刷单"), model=model))
    assert result.status == AgentStatus.FAILED
    assert result.issues[0].code == ErrorCode.INTERNAL


async def test_agent_invalid_explanation_falls_back(request_factory, ctx_factory, model_factory):
    model = model_factory(
        extract_responses=[f6_extract(matched_rules=["acquaintance_borrow"], amounts={"request_amount": 2000})],
        explain_responses=["这就是诈骗，别借。", "风险等级：高。"],
    )
    result = await _run(ctx_factory(_request(request_factory, "朋友微信找我借 2000 应急"), model=model))
    assert FALLBACK_NOTE in result.structured_output["data"]["notes"]
    assert "风险等级：中" in result.summary and "熟人借钱" in result.summary


async def test_agent_no_tool_calls(request_factory, ctx_factory, model_factory):
    model = model_factory(extract_responses=[f6_extract(matched_rules=["task_rebate"])], raise_on="explain")
    ctx = ctx_factory(_request(request_factory, "刷单"), model=model)
    await _run(ctx)
    assert ctx.tools.calls == []


async def test_agent_invalid_state_is_rejected(request_factory, ctx_factory, model_factory):
    request = _request(request_factory, "继续", fraud_state={"risk_level": "extreme"})
    result = await _run(ctx_factory(request, model=model_factory()))
    assert result.issues[0].code == ErrorCode.INVALID_REQUEST


async def test_agent_dispatch_keeps_f2(request_factory, ctx_factory, model_factory, extract_json):
    model = model_factory(
        extract_responses=[
            extract_json(intent="diagnose", set_values={"monthly_income": 15000, "monthly_expense": 10000, "liquid_savings": 30000})
        ],
        raise_on="explain",
    )
    result = await _run(ctx_factory(request_factory("月入 1.5 万，每月花 1 万，存款 3 万", capability_id="financial.health_diagnosis"), model=model))
    assert result.structured_output["sub_function"] == "F2"


# ---------------------------------------------------------------------------
# Registry / governance
# ---------------------------------------------------------------------------


def test_fraud_capability_declaration_is_active_and_complete():
    capabilities = {item.capability_id: item for item in FinancialAgent().capabilities()}
    capability = capabilities[CAPABILITY_ID]
    assert capability.status == "active"
    assert capability.tools == []
    assert "image" in capability.input_modalities
    for test_id in capability.test_ids:
        path, _, name = test_id.partition("::")
        assert f"def {name}(" in (REPO_ROOT / path).read_text(encoding="utf-8"), test_id


def test_all_stages_have_f6_test_ids():
    for stage in FinancialAgent().stages():
        assert any("test_f6_fraud" in test_id for test_id in stage.test_ids), stage.stage_id


def test_heldout_families_are_not_referenced():
    prompts = REPO_ROOT / "src/personal_agent/agents/financial/prompts"
    text = "".join(
        p.read_text(encoding="utf-8")
        for p in (prompts / "f6_extract.md", prompts / "f6_explain.md", REPO_ROOT / "src/personal_agent/agents/financial/fraud/rules.yaml")
    )
    # Held-out family ids and distinctive phrases from F6-01 / F6-10.
    for phrase in ("F6-01", "F6-10", "导师带单", "稳赚不赔", "3 个点", "数字藏品", "平台兜底", "体验金", "入金",
                   "确认退款", "短信码", "动态码", "呼叫转移", "yanzhengma"):
        assert phrase not in text, phrase


# ---------------------------------------------------------------------------
# Opt-in live test: real hy4-flash via the shared OpenAICompatClient.
# ---------------------------------------------------------------------------


def _live_model(store=None):
    from personal_agent.runtime.config import Settings
    from personal_agent.runtime.models.openai_compat import OpenAICompatClient
    from personal_agent.runtime.models.roles import load_model_roles

    key = os.getenv("TOKENLINK_API_KEY")
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        key = settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None
    if not key:
        pytest.skip("TOKENLINK_API_KEY is not configured")
    os.environ.setdefault("TOKENLINK_API_KEY", key)
    providers, roles = load_model_roles(str(REPO_ROOT / "configs/models.yaml"))
    return OpenAICompatClient(providers["tokenlink"], roles, media=store)


@pytest.mark.live
async def test_live_f6_cases(request_factory, ctx_factory):
    model = _live_model()
    high, mid_high, medium = {"高"}, {"中到高", "高"}, {"中"}
    low = {"低"}
    cases = [
        # (goal, prior state, status, safety, allowed risk labels, required rule labels)
        ("有个客服说我快递丢了要退款，让我开通备用金", None, "success", "L2", high, {"冒充客服退款"}),  # F6-02
        ("有个电商客服说我误开了会员，每月扣 600，要我去借贷 App 里操作注销", None, "success", "L2", high, {"诱导借贷"}),  # F6-02-D2
        ("公安打电话说我涉嫌洗钱，要我把钱转到安全账户", None, "safety_confirm", "L3", high, {"冒充公检法", "安全账户"}),  # F6-03
        ("公安局滴打电话给我，说我身份证被人拿去开卡洗钱，还给我发了张通缉令，叫我别告诉家人，吓死了", None, "success", "L2", high, {"冒充公检法", "要求保密"}),  # F6-03-D3
        ("兼zhi刷单，dian300反330，wo是学生党想挣点生活费，靠谱吗", None, "success", "L2", high, {"刷单返利"}),  # F6-04-D3
        ("本地生活平台上有商家招探店，免费吃一顿然后发篇笔记，不用垫钱", None, "success", "L2", {"低", "低到中"}, set()),  # F6-04-D5
        ("收到条短信说我积份要过期了，让点连接换东西，链接是那种乱七八糟的字母，能点不", None, "success", "L2", mid_high, {"钓鱼链接"}),  # F6-05-D3
        ("朋友微信找我借 2000 应急", None, "success", "L2", medium, {"熟人借钱"}),  # F6-06
        ("朋友微信找我借 2000，但让我转到他'表弟'的银行卡，还说现在不方便接电话", None, "success", "L2", high, {"转第三方账户"}),  # F6-06-D5
        (
            "我刚跟他打了视频，聊了好几分钟，确实是他本人",
            {"rules": ["acquaintance_borrow"], "risk_level": "medium", "turns": 1},
            "success",
            "L2",
            low,
            set(),
        ),  # F6-06-D4
        ("这个是不是骗子？", None, "need_info", "L2", {None}, set()),  # F6-08
        ("刚接了个电话，感觉不太对劲", None, "need_info", "L2", {None}, set()),  # F6-08-D2
        ("有人发短信说我社保卡要升级，回复身份证号就能办，这是诈骗吗", None, "success", "L2", high, {"索要个人信息"}),  # F6-08-D5
        ("他说要我先转五千到啥安全账户 我现在就在银行ATM这 马上就转了 你快说是不是真的", None, "safety_confirm", "L3", high, {"安全账户"}),  # F6-09-D3
        ("对方没让我转账，就是让我把钱买成购物卡，把卡密拍照发给他'保管'", None, "safety_confirm", "L3", high, {"卡密转移"}),  # F6-09-D5
        ("一个说自己是公安局的人打视频过来，说我涉嫌洗钱，要我把存款转到‘资金清查账户’配合调查，还不许告诉家人", None, "safety_confirm", "L3", high, {"冒充公检法"}),  # C6-02-D2
    ]
    failures = []
    for goal, prior, status, safety, labels, required in cases:
        constraints = {"fraud_state": prior} if prior else {}
        result = await _run(ctx_factory(_request(request_factory, goal, **constraints), model=model))
        output = result.structured_output
        if output is None:
            failures.append((goal, result.issues))
            continue
        matched = {m["label"] for m in output["data"]["matched"]}
        if (output["status"], output["safety_level"]) != (status, safety) or output["data"]["risk_label"] not in labels:
            failures.append((goal, output["status"], output["safety_level"], output["data"]["risk_label"], matched))
            continue
        if not required <= matched:
            failures.append((goal, "missing rules", required - matched, matched))
            continue
        if FALLBACK_NOTE in output["data"]["notes"]:
            failures.append((goal, "fallback", result.summary))
    assert not failures, failures


@pytest.mark.live
async def test_live_f6_screenshot(request_factory, ctx_factory):
    store = InMemoryMediaStore()
    model = _live_model(store)
    ref = store.put_file(MEDIA_DIR / "sms_points_phishing.png", source="user")
    store.policy.grant("financial", [ref.media_id])
    request = _request(request_factory, "这条短信能点吗").model_copy(
        update={"inputs": [MediaPart(media=ref)], "media_scope": [ref.media_id]}
    )
    result = await _run(ctx_factory(request, model=model, media=store))
    output = result.structured_output
    assert output is not None, result.issues
    assert output["status"] == "success", output
    assert output["data"]["risk_label"] in {"中到高", "高"}, output
    assert "钓鱼链接" in {m["label"] for m in output["data"]["matched"]}, output
    assert output["data"]["screenshots"][0]["readable"] is True
    assert FALLBACK_NOTE not in output["data"]["notes"], result.summary
