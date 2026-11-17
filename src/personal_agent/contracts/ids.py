"""ID hierarchy (see docs/ARCHITECTURE.md "ID 体系").

run_id          one execution of a RunManifest (a CLI run, or one case inside an eval run)
trace_id        one user task tree; shared by every span of that task
task_id         one (sub)task; child tasks point to parent via parent_task_id
invocation_id   one call of agent.run(); a task may be retried -> several invocations
span_id         one node in the trace tree (agent / model / tool / handoff)
case_id         one benchmark case
candidate_id    one optimizer candidate patch
rsi_iteration_id one RSI round
"""

from typing import NewType

RunId = NewType("RunId", str)
TraceId = NewType("TraceId", str)
TaskId = NewType("TaskId", str)
InvocationId = NewType("InvocationId", str)
SpanId = NewType("SpanId", str)
CaseId = NewType("CaseId", str)
CandidateId = NewType("CandidateId", str)
RsiIterationId = NewType("RsiIterationId", str)
CapabilityId = NewType("CapabilityId", str)
MediaId = NewType("MediaId", str)
