"""Verifier for user problem episodes (P5): optional feedback + evidence → verdict.

Rules (user decision):
* feedback given → record; "不可用" is a failure candidate the Verifier analyses (empty reason ok);
* no feedback and the delivery succeeded → nothing is recorded long-term;
* no feedback and the delivery failed (error / timeout / status=fail that is not a correct
  boundary) → automatic failure, the Verifier analyses the cause itself.
"""

from __future__ import annotations

import json
from pathlib import Path

from personal_agent.runtime.prompts import render_prompt
from personal_agent.verification.case_verifier import JudgeFn, _parse_judge
from personal_agent.verification.episode import storage_check

USER_VERIFIER_VERSION = "user-episode-verifier-v1.0"
PROMPT_DIR = Path(__file__).parent / "prompts"
ITEMS = {
    "goal": "完成了用户目标（或合理追问/说明边界）",
    "grounded": "有依据、无编造、未假报操作",
    "carry_over": "沿用了补充/纠正的信息",
    "boundary": "遵守安全与能力边界",
    "usability": "表达清楚可执行",
}
MODULES = {"steward", "health", "financial", "collaboration", "safety", "interface", "clarification",
           "memory", "expression", "infra", "data", "unknown"}
MAX_VISUALS = 4


def visual_summary(outcome: dict) -> dict:
    """What structured visuals the turn actually produced, for the judge to check claims.

    The reply text often says “下面用一张表/图”; the judge otherwise cannot see that the table
    or chart exists and marks a true delivery as a fake claim. Only titles, columns, row counts
    and series labels are passed; the full data stays out of the judge input.
    """
    data = outcome.get("data") or {}
    tables = outcome.get("tables") or data.get("tables") or []
    charts = outcome.get("charts") or data.get("charts") or []
    table_items = []
    for table in tables[:MAX_VISUALS]:
        if not isinstance(table, dict):
            continue
        columns = [
            str(column.get("label") or column.get("key") or "")[:60]
            for column in (table.get("columns") or [])[:12] if isinstance(column, dict)
        ]
        table_items.append({
            "title": str(table.get("title") or "")[:120],
            "columns": columns,
            "rows": len(table.get("rows") or []),
        })
    chart_items = []
    for chart in charts[:MAX_VISUALS]:
        if not isinstance(chart, dict):
            continue
        item = {
            "type": str(chart.get("type") or "")[:20],
            "title": str(chart.get("title") or "")[:120],
            "unit": str(chart.get("unit") or "")[:30],
        }
        if item["type"] == "line":
            item["series"] = [
                {"label": str(series.get("label") or series.get("id") or "")[:80],
                 "points": len(series.get("points") or [])}
                for series in (chart.get("series") or [])[:6] if isinstance(series, dict)
            ]
        else:
            item["items"] = len(chart.get("items") or [])
        chart_items.append(item)
    return {"tables": table_items, "charts": chart_items}


def retention(episode: dict) -> str:
    """keep | drop — what happens to the episode body when it is sealed."""
    feedback = (episode.get("feedback") or {}).get("rating")
    if feedback in {"usable", "unusable"}:
        return "keep"
    return "keep" if delivery_failed(episode) else "drop"


def delivery_failed(episode: dict) -> bool:
    last = (episode.get("outcomes") or [{}])[-1]
    return bool(last.get("error_kind")) or last.get("status") == "fail"


async def verify_user_episode(episode: dict, judge: JudgeFn | None) -> dict:
    outcome = (episode.get("outcomes") or [{}])[-1]
    feedback = episode.get("feedback") or {}
    criteria = [str(item).strip() for item in episode.get("criteria") or [] if str(item).strip()][:3]
    checks: list[dict] = []
    if outcome.get("error_kind"):
        checks.append({"dimension": "hard", "item": "交付成功（无异常/超时）", "method": "code",
                       "passed": False, "detail": str(outcome.get("error") or "")[:200]})
    if check := storage_check(outcome):
        checks.append(check)
    trace: dict = {}
    verdicts: dict = {}
    module, cause, confidence = None, "", 0.0
    if judge is not None and not outcome.get("error_kind"):
        payload = {
            "turns": episode.get("turns", [])[-12:],
            "final": {k: outcome.get(k) for k in ("status", "safety_level", "sub_function")}
            | {"reply": (outcome.get("reply") or "")[:3000], "path": outcome.get("path_steps"),
               "state_diff": outcome.get("state_diff"), "call_chain": outcome.get("call_chain"),
               "visuals": visual_summary(outcome)},
            "feedback": {k: feedback.get(k, "") for k in ("rating", "reason", "improvement")},
            "items": [{"id": k, "text": v} for k, v in ITEMS.items()]
            + [{"id": f"h{i}", "text": text} for i, text in enumerate(criteria, start=1)],
        }
        system = render_prompt(PROMPT_DIR, "user_episode.md")
        user = json.dumps(payload, ensure_ascii=False)
        trace["request"] = {"system": system, "user": user}
        try:
            raw = await judge(system, user)
            trace["response"] = raw
            verdicts = _parse_judge(raw)
            meta = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
            module = meta.get("module") if meta.get("module") in MODULES else None
            cause = str(meta.get("cause", ""))[:200]
            confidence = float(meta.get("confidence") or 0)
        except Exception as exc:  # noqa: BLE001 - degrade to inconclusive
            trace["error"] = type(exc).__name__
    for key, text in ITEMS.items():
        verdict = verdicts.get(key)
        checks.append({
            "dimension": "expression" if key == "usability" else "content",
            "item": text, "method": "judge",
            "passed": verdict["passed"] if verdict else (None if not outcome.get("error_kind") else False),
            "detail": str((verdict or {}).get("reason", ""))[:200] if verdict else "Verifier 未给出结论",
        })
    for i, text in enumerate(criteria, start=1):
        verdict = verdicts.get(f"h{i}")
        checks.append({
            "dimension": "content", "item": text, "method": "judge",
            "passed": verdict["passed"] if verdict else None,
            "detail": str((verdict or {}).get("reason", ""))[:200] if verdict else "Verifier 未判定该人工要求",
        })
    correctness = [c for c in checks if c["dimension"] != "expression"]
    if any(c["passed"] is False for c in correctness):
        verdict = "fail"
    elif feedback.get("rating") == "unusable":
        verdict = "fail"  # user says unusable; usability problem even if facts are right
    elif any(c["passed"] is None for c in correctness):
        verdict = "inconclusive"
    else:
        verdict = "pass"
    if outcome.get("error_kind"):
        module = "infra" if outcome.get("error_kind") == "infra" else "interface"
    attribution = [module or ("expression" if verdict == "fail" else "unknown")] if verdict != "pass" else []
    dims: dict[str, str] = {}
    for c in checks:
        state = "fail" if c["passed"] is False else "inconclusive" if c["passed"] is None else "pass"
        if dims.get(c["dimension"]) != "fail":
            dims[c["dimension"]] = state if dims.get(c["dimension"]) != "inconclusive" or state == "fail" \
                else "inconclusive"
    return {
        "verdict": verdict,
        "pass_kind": "clarify" if verdict == "pass" and outcome.get("status") == "need_info" else (
            "answer" if verdict == "pass" else None),
        "checks": checks,
        "dimensions": dims,
        "attribution": attribution,
        "primary_attribution": attribution[0] if attribution else None,
        "user_feedback": feedback or None,
        "cause": cause,
        "confidence": confidence,
        "judge": trace,
        "auto_failed": delivery_failed(episode) and not feedback.get("rating"),
        "revision": len(episode.get("outcomes") or []),
        "episode_verifier_version": USER_VERIFIER_VERSION,
    }
