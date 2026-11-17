from typing import Protocol

from pydantic import BaseModel

from personal_agent.contracts.agent import AgentRequest, AgentResult
from personal_agent.contracts.trace import TraceEvent
from personal_agent.contracts.verification import VerificationReport


class ExecutionRecord(BaseModel):
    run_id: str
    request: AgentRequest
    result: AgentResult
    events: list[TraceEvent]
    manifest_id: str
    case_id: str | None = None


class Verifier(Protocol):
    async def verify(self, record: ExecutionRecord, case_spec: dict | None = None) -> VerificationReport: ...
