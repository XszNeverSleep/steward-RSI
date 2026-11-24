import time

from personal_agent.contracts.agent import Budget, Usage
from personal_agent.runtime.context.budget import BudgetTracker


def test_charge_accumulates_and_remaining_shrinks():
    tracker = BudgetTracker(Budget(max_tokens=100, max_cost_usd=1.0))
    tracker.charge(Usage(input_tokens=30, output_tokens=10, cost_usd=0.25))
    left = tracker.remaining()
    assert left.max_tokens == 60
    assert left.max_cost_usd == 0.75
    assert not tracker.exhausted()


def test_exhausted_on_tokens_cost_and_deadline():
    tracker = BudgetTracker(Budget(max_tokens=10))
    tracker.charge(Usage(input_tokens=10))
    assert tracker.exhausted()

    cost = BudgetTracker(Budget(max_cost_usd=0.1))
    cost.charge(Usage(cost_usd=0.1))
    assert cost.exhausted()

    slow = BudgetTracker(Budget(timeout_s=0.01))
    time.sleep(0.02)
    assert slow.exhausted()


def test_carve_is_capped_by_what_is_left_and_charges_flow_to_the_parent():
    parent = BudgetTracker(Budget(max_tokens=100, max_cost_usd=2.0))
    parent.charge(Usage(input_tokens=80))
    child = parent.carve(Budget(max_tokens=50, max_cost_usd=5.0))
    assert child.budget.max_tokens == 20  # only 20 tokens are left for the child
    assert child.budget.max_cost_usd == 2.0

    child.charge(Usage(input_tokens=20))
    assert child.exhausted()
    assert parent.used.input_tokens == 100  # delegated work counts against the delegator
    assert parent.exhausted()
