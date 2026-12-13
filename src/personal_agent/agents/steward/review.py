"""S5 acceptance checks and the final composition of a Steward answer."""

from __future__ import annotations

from typing import Any

from personal_agent.contracts.agent import AgentStatus

VALID_STATUS = {"success", "need_info", "safety_confirm", "fail"}
VALID_SAFETY = {"L0", "L1", "L2", "L3"}
RISK_HINTS = ("风险", "医生", "就医", "咨询", "谨慎")
TITLES = {"financial": "【金融】", "health": "【健康】"}
RISK_LINE = "以上属于高影响建议，请结合自身情况谨慎判断。"


def check(result: Any, domain: str) -> tuple[bool, list[str]]:
    """Deterministic acceptance. Returns (retryable, notes)."""
    notes: list[str] = []
    if result.status == AgentStatus.BLOCKED:
        return False, notes  # a policy/budget stop is deterministic: re-running repeats it
    so = result.structured_output or {}
    status = so.get("status")
    safety = so.get("safety_level", "L0")
    if status not in VALID_STATUS or safety not in VALID_SAFETY:
        notes.append(f"{domain}: 返回结构不合法（status={status}, safety={safety}）")
        return True, notes
    if result.status in (AgentStatus.NEEDS_INPUT, AgentStatus.BLOCKED):
        return False, notes  # questions and policy stops are never retried
    if status == "safety_confirm" or safety == "L3":
        return False, notes
    if not (so.get("explanation") or result.summary or "").strip():
        notes.append(f"{domain}: 没有给出任何解释")
        return True, notes
    if result.status == AgentStatus.FAILED and any(issue.retryable for issue in result.issues):
        notes.append(f"{domain}: 可重试的失败")
        return True, notes
    return False, notes


def needs_risk_notice(safety: str, text: str) -> bool:
    return safety == "L2" and not any(hint in text for hint in RISK_HINTS)


def compose(sections: list[dict[str, Any]], coordination: str | None) -> str:
    """Sub-agent text verbatim, one section per domain; an L3 section always comes first."""
    ordered = sorted(sections, key=lambda s: 0 if s.get("safety_level") == "L3" else 1)
    blocks: list[str] = []
    multi = len(ordered) > 1
    for section in ordered:
        text = (section.get("text") or "").strip()
        if not text:
            continue
        if multi:
            blocks.append(f"{TITLES.get(section.get('domain'), '【' + str(section.get('domain')) + '】')}\n{text}")
        else:
            blocks.append(text)
    if coordination:
        blocks.append(coordination.strip())
    return "\n\n".join(blocks)


def append_risk_notice(text: str) -> str:
    return text if RISK_LINE in text else f"{text}\n\n{RISK_LINE}"
