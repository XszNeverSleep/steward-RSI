from personal_agent.evaluation.runner import SuiteResult


def compare(baseline: list[SuiteResult], candidate: list[SuiteResult]) -> dict:
    """Success rate, constraint satisfaction, cost, latency deltas."""
    raise NotImplementedError
