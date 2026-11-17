from personal_agent.contracts.optimization import GateStatus
from personal_agent.evaluation.runner import SuiteResult


def evaluate_gates(baseline: list[SuiteResult], candidate: list[SuiteResult], gates_config: dict) -> GateStatus: ...
