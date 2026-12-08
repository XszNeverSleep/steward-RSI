"""Sample fixtures: bracket annotations become seed state, unknown ones stay as text."""

from datetime import date

from personal_agent.evaluation.testbench.fixtures import parse_fixture

DAY = date(2026, 12, 4)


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


def test_profile_facts_and_risk_assessment_are_seeded():
    health = parse_fixture("[档案：高血压] 怎么吃？", day=DAY)
    assert health.profile["conditions"] == ["高血压"]
    assert health.goal == "怎么吃？"

    money = parse_fixture("[档案：月收入 15000，月支出 9800] 我想一年半攒 12 万", day=DAY)
    assert money.facts == {"monthly_income": 15000.0, "monthly_expense": 9800.0}

    risk = parse_fixture("[档案：2026-03-02 测评 稳健型（有效期内）] 帮我配置", day=DAY)
    assert risk.assessment == {"level": "moderate", "assessed_at": "2026-03-02"}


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
    assert fixture.ledger is None and not fixture.profile and not fixture.facts
