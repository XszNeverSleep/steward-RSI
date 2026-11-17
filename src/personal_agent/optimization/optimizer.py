from personal_agent.contracts.optimization import OptimizationSpec, PatchEvaluation


class Optimizer:
    async def run_iteration(self, spec: OptimizationSpec) -> PatchEvaluation:
        """workspace -> backend patch -> guards -> EvaluationRunner -> PatchEvaluation (review pending)."""
        raise NotImplementedError
