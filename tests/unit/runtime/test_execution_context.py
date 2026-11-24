from personal_agent.contracts.agent import AgentRequest, Budget
from personal_agent.runtime.context.budget import BudgetTracker
from personal_agent.runtime.context.execution_context import ExecutionContext


def _request(task_id: str) -> AgentRequest:
    return AgentRequest(task_id=task_id, trace_id="t", invocation_id="i", goal="g", budget=Budget(max_tokens=10))


def _ctx() -> ExecutionContext:
    return ExecutionContext(
        request=_request("parent"),
        models=None,
        tools=None,
        tracer=None,
        budget=BudgetTracker(Budget(max_tokens=100)),
        media=None,
        profiles=None,
        policy="parent-policy",
    )


def test_child_gets_the_new_request_and_a_carved_budget():
    ctx = _ctx()
    child = ctx.child(_request("child"))
    assert child.request.task_id == "child"
    assert child.budget is not ctx.budget
    assert child.budget.budget.max_tokens == 10
    assert child.models is ctx.models  # shared clients are passed by reference


def test_overrides_win_and_parents_are_untouched():
    ctx = _ctx()
    child = ctx.child(_request("child"), policy=None, models="special")
    assert child.policy is None and child.models == "special"
    assert ctx.policy == "parent-policy" and ctx.request.task_id == "parent"
