from personal_agent.contracts.agent import Budget, Usage


class BudgetExhausted(Exception):
    """Raised by runtime helpers that refuse to call a model on an exhausted budget -> AgentStatus.BLOCKED."""



class BudgetTracker:
    """Child budgets are carved out of the parent; exhaustion -> AgentStatus.BLOCKED."""

    def __init__(self, budget: Budget) -> None: ...

    def charge(self, usage: Usage) -> None: ...

    def remaining(self) -> Budget: ...

    def carve(self, child: Budget) -> "BudgetTracker": ...

    def exhausted(self) -> bool: ...
