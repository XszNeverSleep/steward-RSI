"""Budget tracker for the dev console: enforces token and cost ceilings."""

from __future__ import annotations

from personal_agent.contracts.agent import Budget, Usage


def _add(total: Usage, usage: Usage) -> Usage:
    return Usage(
        input_tokens=total.input_tokens + usage.input_tokens,
        output_tokens=total.output_tokens + usage.output_tokens,
        cost_usd=total.cost_usd + usage.cost_usd,
        model_calls=total.model_calls + usage.model_calls,
        tool_calls=total.tool_calls + usage.tool_calls,
        latency_s=total.latency_s + usage.latency_s,
    )


class SimpleBudget:
    """Implements the runtime BudgetTracker protocol."""

    def __init__(self, budget: Budget) -> None:
        self.budget = budget
        self.used = Usage()

    def charge(self, usage: Usage) -> None:
        self.used = _add(self.used, usage)

    def remaining(self) -> Budget:
        tokens = None
        if self.budget.max_tokens is not None:
            tokens = max(0, self.budget.max_tokens - self.used.input_tokens - self.used.output_tokens)
        cost = None
        if self.budget.max_cost_usd is not None:
            cost = max(0.0, self.budget.max_cost_usd - self.used.cost_usd)
        return Budget(max_tokens=tokens, max_cost_usd=cost, timeout_s=self.budget.timeout_s)

    def carve(self, child: Budget) -> SimpleBudget:
        return SimpleBudget(child)

    def exhausted(self) -> bool:
        tokens_over = (
            self.budget.max_tokens is not None
            and self.used.input_tokens + self.used.output_tokens >= self.budget.max_tokens
        )
        cost_over = self.budget.max_cost_usd is not None and self.used.cost_usd >= self.budget.max_cost_usd
        return tokens_over or cost_over
