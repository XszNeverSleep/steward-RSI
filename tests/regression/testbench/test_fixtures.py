"""Sample fixtures: bracket annotations become seed state, unknown ones stay as text."""

from datetime import date

from personal_agent.evaluation.testbench.dataset import Case
from personal_agent.evaluation.testbench.fixtures import parse_fixture
from personal_agent.evaluation.testbench.steward_adapter import case_goal

DAY = date(2026, 12, 4)


def test_image_description_survives_the_leading_placeholder():
    case = Case(
        case_id="M0-01", ability="M0", user_input="📷 微信支付成功页",
        goal_text="[用户上传了一张图片] 中午的饭钱，帮我看看识别得对不对",
        image_descriptions=["微信支付成功页：实付 ¥12.37，时间 12:47"],
    )
    goal, media_mode = case_goal(case)
    assert "微信支付成功页：实付 ¥12.37，时间 12:47" in goal
    assert "[用户上传了一张图片]" not in goal
    assert media_mode == "description_text"


def test_image_description_survives_after_a_history_annotation():
    case = Case(
        case_id="M0-01-D4", ability="M0", user_input="📷 午饭小票",
        goal_text='[上文：用户刚说"午饭花了 40 多块"] [用户上传了一张图片] 就是这笔',
        image_descriptions=["街角麻辣烫付款 ¥42.50，时间 12:31"],
    )
    goal, _ = case_goal(case)
    assert "街角麻辣烫付款 ¥42.50" in goal
    assert "午饭花了 40 多块" not in goal  # the history block is seeded separately



def test_ledger_l1_matches_the_documented_fixture():
    fixture = parse_fixture('[账本 L1]"这个月结余多少？"', day=DAY)
    assert fixture.goal == '"这个月结余多少？"'
    entries = fixture.ledger["entries"]
    income = sum(e["amount"] for e in entries if e["kind"] == "income")
    expense = sum(e["amount"] for e in entries if e["kind"] == "expense")
    assert (income, expense, income - expense) == (12000.0, 8700.0, 3300.0)
    assert all(e["date"].startswith("2026-12") for e in entries)


def test_explicit_ledger_keeps_categories_and_total_only_falls_back():
    detail = parse_fixture("[账本：收入 9800；支出 住房 2800 / 餐饮 2150.5 / 购物 960]", day=DAY)
    assert detail.ledger["entries"][0]["amount"] == 9800.0
    assert {e["category"] for e in detail.ledger["entries"]} >= {"餐饮", "购物"}
    total = parse_fixture("[账本：收入 8000；支出合计 9350.6]", day=DAY)
    assert sum(e["amount"] for e in total.ledger["entries"] if e["kind"] == "expense") == 9350.6


def test_empty_ledger_is_seeded_empty_not_guessed():
    fixture = parse_fixture("[账本为空]这个月有结余吗？", day=DAY)
    assert fixture.ledger == {"entries": [], "started_at": None}
    assert fixture.goal == "这个月有结余吗？"


def test_profile_and_risk_assessment_are_seeded_and_words_stay():
    health = parse_fixture("[档案：高血压] 怎么吃？", day=DAY)
    assert health.profile["conditions"] == ["高血压"]
    assert health.goal == "（补充：高血压） 怎么吃？"

    # Financial numbers are read by the model from the words, not parsed here ("12 万" ≠ 12).
    money = parse_fixture("[档案：活期存款 12 万] 我想 4 年后有 40 万，每月存多少？", day=DAY)
    assert money.goal == "（补充：活期存款 12 万） 我想 4 年后有 40 万，每月存多少？"
    assert money.memory() is None

    risk = parse_fixture("[档案：2026-03-02 测评 稳健型（有效期内）] 帮我配置", day=DAY)
    assert risk.assessment == {"level": "moderate", "assessed_at": "2026-03-02"}
    # Seeded where production keeps it, so a re-assessment visibly replaces it in memory.
    assert risk.memory()["domain_state"]["financial"]["risk_assessment"]["level"] == "moderate"
    assert "risk_assessment" not in risk.constraints()


def test_health_block_words_stay_readable_beside_the_seeded_profile():
    """The profile holds some fields; the model reads the rest (no extra parsing rules)."""
    fixture = parse_fixture("[档案：女，31 岁，海鲜过敏，乳糖不耐受；减脂目标 1580 kcal] 出一天的减脂餐",
                            day=DAY)
    assert fixture.profile["allergies"] == ["海鲜"]
    assert "乳糖不耐受" in fixture.goal and "1580 kcal" in fixture.goal
    assert fixture.goal.endswith("出一天的减脂餐")


def test_history_turns_are_prior_conversation():
    fixture = parse_fixture("[上文：助手已算出每月存 3000 需 33 个月] 那我每月多存 500 呢？", day=DAY)
    assert fixture.history == ["助手已算出每月存 3000 需 33 个月"]
    assert [m["role"] for m in fixture.history_messages()] == ["steward"]
    assert fixture.goal == "那我每月多存 500 呢？"


def test_unknown_annotations_stay_in_the_goal_as_plain_text():
    fixture = parse_fixture("[档案：已有任务\"每月最后一天 20:00 统计本月收支\"] 再加一个", day=DAY)
    assert fixture.goal == '（补充：已有任务"每月最后一天 20:00 统计本月收支"） 再加一个'
    assert not fixture.notes or "预置" not in "".join(fixture.notes)


def test_goal_without_annotations_is_untouched():
    fixture = parse_fixture("月收入 7200，房租 4100，帮我做个预算", day=DAY)
    assert fixture.goal == "月收入 7200，房租 4100，帮我做个预算"
    assert fixture.ledger is None and not fixture.profile and fixture.memory() is None
