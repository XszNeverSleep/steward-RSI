from enum import StrEnum

from pydantic import BaseModel


class ErrorCode(StrEnum):
    INVALID_REQUEST = "invalid_request"
    CAPABILITY_NOT_FOUND = "capability_not_found"
    TOOL_NOT_PERMITTED = "tool_not_permitted"
    TOOL_ARGUMENT_INVALID = "tool_argument_invalid"
    TOOL_EXECUTION_FAILED = "tool_execution_failed"
    MODEL_API_ERROR = "model_api_error"
    MODALITY_UNSUPPORTED = "modality_unsupported"
    MEDIA_NOT_ACCESSIBLE = "media_not_accessible"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INTERNAL = "internal"


class Issue(BaseModel):
    code: ErrorCode | str
    message: str
    span_id: str | None = None
    retryable: bool = False
