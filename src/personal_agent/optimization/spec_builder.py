from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.contracts.verification import VerificationReport


def build_spec(reports: list[VerificationReport], scope_config: dict, baseline_version: str) -> OptimizationSpec: ...
