"""Budget tracking shared by agents and delegated sub-tasks."""

from __future__ import annotations

import time

from personal_agent.contracts.agent import Budget, Usage


class BudgetExhausted(Exception):
    """Raised by runtime helpers that refuse to call a model on an exhausted budget -> AgentStatus.BLOCKED."""


def _add(total: Usage, usage: Usage) -> Usage:
    return Usage(
        input_tokens=total.input_tokens + usage.input_tokens,
        output_tokens=total.output_tokens + usage.output_tokens,
        cost_usd=total.cost_usd + usage.cost_usd,
        model_calls=total.model_calls + usage.model_calls,
        tool_calls=total.tool_calls + usage.tool_calls,
        latency_s=total.latency_s + usage.latency_s,
    )


def _min_opt(a: float | None, b: float | None) -> float | None:
    known = [x for x in (a, b) if x is not None]
    return min(known) if known else None


class BudgetTracker:
    """Child budgets are carved out of the parent; exhaustion -> AgentStatus.BLOCKED."""

    def __init__(self, budget: Budget, *, parent: BudgetTracker | None = None) -> None:
        self.budget = budget
        self.used = Usage()
        self._parent = parent
        self._deadline = time.monotonic() + budget.timeout_s if budget.timeout_s is not None else None

    def charge(self, usage: Usage) -> None:
        self.used = _add(self.used, usage)
        if self._parent is not None:
            self._parent.charge(usage)  # delegated work also counts against whoever delegated it

    def remaining(self) -> Budget:
        tokens = None
        if self.budget.max_tokens is not None:
            tokens = max(0, self.budget.max_tokens - self.used.input_tokens - self.used.output_tokens)
        cost = None
        if self.budget.max_cost_usd is not None:
            cost = max(0.0, self.budget.max_cost_usd - self.used.cost_usd)
        timeout = None
        if self._deadline is not None:
            timeout = max(0.0, self._deadline - time.monotonic())
        return Budget(max_steps=self.budget.max_steps, max_tokens=tokens, max_cost_usd=cost, timeout_s=timeout)

    def carve(self, child: Budget) -> BudgetTracker:
        """A tracker for a delegated task, capped by what this one has left."""
        left = self.remaining()
        carved = Budget(
            max_steps=child.max_steps,
            max_tokens=_min_opt(child.max_tokens, left.max_tokens),
            max_cost_usd=_min_opt(child.max_cost_usd, left.max_cost_usd),
            timeout_s=_min_opt(child.timeout_s, left.timeout_s),
        )
        return BudgetTracker(carved, parent=self)

    def exhausted(self) -> bool:
        if (
            self.budget.max_tokens is not None
            and self.used.input_tokens + self.used.output_tokens >= self.budget.max_tokens
        ):
            return True
        if self.budget.max_cost_usd is not None and self.used.cost_usd >= self.budget.max_cost_usd:
            return True
        return self._deadline is not None and time.monotonic() >= self._deadline
