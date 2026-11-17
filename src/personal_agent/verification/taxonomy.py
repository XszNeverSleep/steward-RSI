from enum import StrEnum


class FailureTag(StrEnum):
    INTENT_ERROR = "intent_error"
    DECOMPOSITION_ERROR = "decomposition_error"
    ROUTING_ERROR = "routing_error"
    HANDOFF_CONTEXT_LOSS = "handoff_context_loss"
    CLARIFICATION_ERROR = "clarification_error"  # asked when unnecessary / failed to ask
    DOMAIN_PLANNING_ERROR = "domain_planning_error"
    TOOL_SELECTION_ERROR = "tool_selection_error"
    TOOL_ARGUMENT_ERROR = "tool_argument_error"
    TOOL_EXECUTION_ERROR = "tool_execution_error"
    PERCEPTION_ERROR = "perception_error"  # wrong reading/extraction from image/PDF
    MEDIA_ACCESS_ERROR = "media_access_error"  # media missing / not granted
    REFLECTION_ERROR = "reflection_error"
    SYNTHESIS_ERROR = "synthesis_error"
    BUDGET_EXHAUSTED = "budget_exhausted"
    INFRA_OR_API_ERROR = "infra_or_api_error"
    EVALUATION_UNCERTAIN = "evaluation_uncertain"
