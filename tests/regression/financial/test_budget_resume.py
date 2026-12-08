from datetime import date

import pytest
from test_financial_agent import RoutingModel, _ctx, _orchestrate, plan, product, reflect

from personal_agent.agents.financial.budget.models import BudgetState
from personal_agent.agents.financial.budget.models import ExtractionResult as BudgetExtraction
from personal_agent.agents.financial.budget.state import decide_turn as budget_turn
from personal_agent.agents.financial.ledger.models import (
    Draft,
    Entry,
    ExtractionResult,
    Ledger,
    LedgerState,
    MediaDraft,
    PendingAction,
    QueryRequest,
)
from personal_agent.agents.financial.ledger.state import decide_turn as ledger_turn
from personal_agent.agents.financial.orchestrator import handoff
from personal_agent.contracts.agent import AgentStatus

TODAY = date(2026, 11, 28)


def test_explicit_budget_preserves_fixed_total_and_target_with_sparse_history():
    ledger = Ledger(entries=[Entry(id="e1", kind="expense", category="餐饮", amount=30, date=TODAY, item="午饭")])
    first = budget_turn(BudgetState(), BudgetExtraction(income=15000, fixed_total=9000, savings_amount=2000),
                        ledger=None, financial=None, today=TODAY)
    second = budget_turn(first.state, BudgetExtraction(use_history=True, category_overrides={"餐饮": 300},
                         fixed_items=[{"label": "房租", "amount": 5000, "kind": "rent"}]),
                         ledger=ledger, financial=None, today=TODAY)
    assert second.status == "success"
    assert second.state.inputs.fixed_total == 9000 and second.state.inputs.savings_amount == 2000
    assert second.budget.fixed_total == 9000
    assert second.budget.group("savings").amount == 2000
    needs = second.budget.group("needs")
    assert needs.amount >= 9000
    assert sum(i.amount for i in needs.items) == needs.amount
    assert sum(g.amount for g in second.budget.groups) == 15000
    assert second.budget.history is None
    assert any("近期流水仅作参考" in note for note in second.notes)
    assert len(ledger.entries) == 1


def test_fixed_breakdown_cannot_be_added_on_top_of_declared_total():
    result = budget_turn(BudgetState(), BudgetExtraction(income=15000, fixed_total=9000, savings_amount=2000,
                         fixed_items=[{"label": "房租", "amount": 5000}, {"label": "水电", "amount": 200},
                                      {"label": "固定支出", "amount": 9000}]),
                         ledger=None, financial=None, today=TODAY)
    assert result.budget.fixed_total == 9000
    assert result.budget.group("savings").amount == 2000
    conflict = budget_turn(result.state, BudgetExtraction(fixed_items=[{"label": "房租", "amount": 10000}]),
                           ledger=None, financial=None, today=TODAY)
    assert conflict.status == "need_info" and conflict.budget is None
    assert "总额组成" in conflict.questions[0]


def test_sparse_ledger_is_not_complete_month_history():
    ledger = Ledger(entries=[Entry(id="e1", kind="expense", category="餐饮", amount=30, date=TODAY, item="午饭")])
    result = budget_turn(BudgetState(), BudgetExtraction(income=15000, use_history=True),
                         ledger=ledger, financial=None, today=TODAY)
    assert result.status == "need_info" and result.budget is None
    assert "单笔午饭不等于整月消费" in result.questions[0]
    assert result.state.inputs.history_complete is False


@pytest.mark.parametrize("operation", [
    {"entries": [{"kind": "expense", "category": "住房", "amount": 5000, "item": "房租"}]},
    {"fill_pending": [{"index": 1, "amount": 5000}]},
    {"action_reply": {"confirm": True}},
    {"media_reply": {"confirm_all": True}},
    {"undo": True},
    {"modify": {"match_item": "午饭", "new_amount": 5000}},
])
def test_read_only_ledger_cannot_mutate_any_write_path(operation):
    ledger = Ledger(entries=[Entry(id="e1", kind="expense", category="餐饮", amount=30, date=TODAY, item="午饭")])
    media = MediaDraft(index=1, draft=Draft(kind="expense", category="住房", amount=5000, date=TODAY, source="image"))
    state = LedgerState(pending=[Draft(kind="expense", category="住房", item="房租", date=TODAY,
                                      missing=["amount"])], media_pending=[media],
                        pending_action=PendingAction(kind="delete", candidates=["e1"]), session_ids=["e1"])
    before_ledger, before_state = ledger.model_dump(), state.model_dump()
    result = ledger_turn(ledger, state, ExtractionResult.model_validate({"intent": "record", **operation}),
                         [media], TODAY, write_allowed=False)
    assert result.ledger.model_dump() == before_ledger
    assert result.state.model_dump() == before_state
    assert not result.changes
    assert ledger.model_dump() == before_ledger and state.model_dump() == before_state
    assert any("未入账" in note for note in result.notes)


def test_read_only_query_rejects_extracted_entries_without_losing_statistics():
    ledger = Ledger(entries=[Entry(id="e1", kind="expense", category="餐饮", amount=30, date=TODAY, item="午饭")])
    extraction = ExtractionResult(intent="query", entries=[{"kind": "expense", "category": "住房", "amount": 5000}],
                                  query=QueryRequest(period={"kind": "month"}))
    result = ledger_turn(ledger, LedgerState(), extraction, [], TODAY, write_allowed=False)
    assert result.stats.expense == 30 and not result.changes
    assert len(result.ledger.entries) == 1


async def test_budget_answer_semantics_survive_planner_omissions(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[plan(("F3", "根据回答做下月预算", True))],
                         f3_extract=[{"intent": "budget", "use_history": True}])
    request = request_factory("下月到手15000，固定支出9000，储蓄目标2000", capability_id="financial.orchestrator",
        constraints={"today": TODAY.isoformat()}).model_copy(update={"clarification_answers": {
            "monthly_income": 15000, "budget_fixed_total": 9000, "budget_savings_amount": 2000}})
    result = await _orchestrate(ctx_factory(request, model=model))
    assert result.status == AgentStatus.SUCCESS
    data = result.structured_output["data"]
    budget = data["steps"][0]["data"]["budget"]
    assert budget["fixed_total"] == 9000
    assert next(g["amount"] for g in budget["groups"] if g["key"] == "savings") == 2000
    financials = data["state"]["context"]["financial_state"]
    assert financials == {"monthly_income": 15000}
    assert data["state"]["context"]["budget_user_inputs"] == {"fixed_total": 9000, "savings_amount": 2000}


@pytest.mark.parametrize("partial_typed", [False, True])
async def test_multi_task_answers_are_routed_not_broadcast(ctx_factory, request_factory, partial_typed):
    from test_financial_agent import FakeRunner

    question = lambda label: {"question": label, "missing_fields": [label], "options": []}
    f1 = FakeRunner(product("F1", "账本缺资料", status="need_info", clarification=question("账本记录")),
                    product("F1", "只读取已有账本", data={"changes": []}))
    f3 = FakeRunner(product("F3", "预算缺资料", status="need_info", clarification=question("账本授权或近期各类支出")),
                    product("F3", "预算完成", data={"budget": {"income": 15000}}))
    model = RoutingModel(orchestrator_plan=[plan(("F1", "查账本", False), ("F3", "做预算", True)), plan(mode="resume")],
                         orchestrator_reflect=[reflect("continue")])
    first = await _orchestrate(_ctx(ctx_factory, request_factory, "查账本并做预算", model), {"F1": f1, "F3": f3})
    state = first.structured_output["data"]["state"]
    routes = state["question_routes"]
    answers = {qid: "午饭30" if route["todo_id"] == 1 else "近期房租5000、水电200、吃饭300" for qid, route in routes.items()}
    if partial_typed:
        answers = {qid: value for qid, value in answers.items() if routes[qid]["todo_id"] == 1}
        model.queues["orchestrator_plan"] = [{**plan(mode="resume"), "resume_answers": {
            "1": "错误的旧午饭99", "2": "近期房租5000、水电200、吃饭300"}}]
    request = request_factory("补齐两题", capability_id="financial.orchestrator", constraints={"orchestrator_state": state}
                              ).model_copy(update={"clarification_answers": {"question_answers": answers}})
    second = await _orchestrate(ctx_factory(request, model=model), {"F1": f1, "F3": f3})
    assert second.status == AgentStatus.SUCCESS
    assert "午饭30" in f1.requests[1].goal and "房租5000" not in f1.requests[1].goal
    assert "房租5000" in f3.requests[1].goal and "午饭30" not in f3.requests[1].goal
    assert f1.requests[1].constraints["ledger_write_allowed"] is False
    assert not f1.requests[1].clarification_answers and not f3.requests[1].clarification_answers


def test_budget_task_values_are_not_profile_or_savings_balance():
    context = {}
    handoff.merge_budget_answers(context, {"budget_fixed_total": 9000, "budget_savings_amount": 2000})
    assert context == {"budget_user_inputs": {"fixed_total": 9000, "savings_amount": 2000}}
    handoff.merge_budget_answers(context, {"budget_savings_percent": 10})
    assert context["budget_user_inputs"] == {"fixed_total": 9000, "savings_percent": 10}


@pytest.mark.parametrize("supplied,expected", [({"savings_percent": 20}, 3000), ({"savings_amount": 2000}, 2000)])
async def test_explicit_savings_kind_clears_stale_extraction(ctx_factory, request_factory, supplied, expected):
    model = RoutingModel(f3_extract=[{"intent": "adjust", "income": 15000,
                         "savings_amount": 9999, "savings_percent": 50}])
    request = request_factory("按明确的新目标调整", capability_id="financial.budget",
                              constraints={"budget_user_inputs": supplied})
    from personal_agent.agents.financial.agent import FinancialAgent

    result = await FinancialAgent().run(ctx_factory(request, model=model))
    budget = result.structured_output["data"]["budget"]
    assert next(g["amount"] for g in budget["groups"] if g["key"] == "savings") == expected


async def test_unanswered_task_keeps_original_question_without_rerun(ctx_factory, request_factory):
    from test_financial_agent import FakeRunner

    f1 = FakeRunner(product("F1", "缺账本", status="need_info", clarification={"question": "缺账本", "missing_fields": ["账本记录"]}),
                    product("F1", "账本已查"))
    f3 = FakeRunner(product("F3", "缺预算资料", status="need_info", clarification={"question": "缺预算资料", "missing_fields": ["月收入"]}))
    model = RoutingModel(orchestrator_plan=[plan(("F1", "查账本", False), ("F3", "做预算", True)), plan(mode="resume")],
                         orchestrator_reflect=[reflect("continue")])
    first = await _orchestrate(_ctx(ctx_factory, request_factory, "查账本并做预算", model), {"F1": f1, "F3": f3})
    state = first.structured_output["data"]["state"]
    qid = next(qid for qid, route in state["question_routes"].items() if route["todo_id"] == 1)
    request = request_factory("只答账本题", capability_id="financial.orchestrator", constraints={"orchestrator_state": state}
                              ).model_copy(update={"clarification_answers": {"question_answers": {qid: "午饭30"}}})
    result = await _orchestrate(ctx_factory(request, model=model), {"F1": f1, "F3": f3})
    assert result.status == AgentStatus.NEEDS_INPUT
    assert len(f1.requests) == 2 and len(f3.requests) == 1
    assert "月收入" in result.clarification.missing_fields
    assert result.structured_output["data"]["state"]["question_routes"]


async def test_user_explicit_ledger_write_still_records_today(ctx_factory, request_factory):
    model = RoutingModel(orchestrator_plan=[{"mode": "new", "todos": [{"capability": "F1", "goal": "记午饭30",
                         "core": True, "ledger_access": "write"}]}],
                         f1_extract=[{"intent": "record", "entries": [{"kind": "expense", "category": "餐饮", "amount": 30,
                                        "item": "午饭"}]}])
    result = await _orchestrate(_ctx(ctx_factory, request_factory, "记午饭30", model))
    entries = result.structured_output["data"]["steps"][0]["data"]["ledger"]["entries"]
    assert len(entries) == 1 and entries[0]["amount"] == 30
