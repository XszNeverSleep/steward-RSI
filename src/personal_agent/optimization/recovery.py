"""Regression recovery helpers for RSI:

* flipped-case retest denoising (early-stop majority vote on ``regressed`` cases);
* structured Repair / Pivot feedback packs built from real regression records;
* unified failure classification for the cross-round ``FailureLedger``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path

import yaml

from personal_agent.evaluation.testbench.runner import latest_by_case
from personal_agent.verification.summary import _execution

DEFAULT_RETEST_REPEATS = 3
DEFAULT_MAX_RETEST_CASES = 8
DEFAULT_MAX_REPAIR_REGRESSED = 5
MAX_REPAIR_DIFF_CHARS = 8000
MAX_PIVOT_DIFF_CHARS = 4000


def retest_repeats_from_config(repo: Path, *, default: int = DEFAULT_RETEST_REPEATS) -> int:
    """Read ``live_eval.repeats`` from ``configs/eval_gates.yaml`` (bounded to 1..5)."""
    try:
        data = yaml.safe_load((repo / "configs" / "eval_gates.yaml").read_text(encoding="utf-8")) or {}
        repeats = int((data.get("live_eval") or {}).get("repeats") or default)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        repeats = default
    return max(1, min(5, repeats))


def majority_verdict(votes: list[str]) -> str:
    """Majority verdict over repeated runs; ``error`` votes are ignored unless all errored."""
    valid = [v for v in votes if v and v != "error"]
    if not valid:
        return "error"
    counts = Counter(valid)
    half = len(valid) / 2
    if counts.get("pass", 0) > half:
        return "pass"
    if counts.get("fail", 0) >= half:
        return "fail"
    return counts.most_common(1)[0][0]


def _decided(votes: list[str], needed: int) -> bool:
    counts = Counter(v for v in votes if v and v != "error")
    return counts.get("pass", 0) >= needed or counts.get("fail", 0) >= needed


def retest_regressed(
    regressed: list[str],
    *,
    base_verdicts: dict[str, str],
    cand_verdicts: dict[str, str],
    run_cases: Callable[[str, list[str], str], dict[str, str]],
    repeats: int = DEFAULT_RETEST_REPEATS,
    max_cases: int = DEFAULT_MAX_RETEST_CASES,
) -> dict:
    """Early-stop majority vote on ``regressed`` cases to filter out LLM/Judge noise.

    Vote #1 is the verdict already observed in the initial baseline/candidate runs. Up to
    ``repeats - 1`` extra targeted runs are executed *only* on cases whose majority is not yet
    decided; baseline is only re-run when the candidate has not already cleared to ``pass``.
    """
    new_base = dict(base_verdicts)
    new_cand = dict(cand_verdicts)
    if repeats <= 1 or not regressed or len(regressed) > max_cases:
        return {
            "ran": False,
            "repeats": repeats,
            "checked": [],
            "cleared_noise": [],
            "confirmed_regressed": list(regressed),
            "votes": {},
            "base_verdicts": new_base,
            "cand_verdicts": new_cand,
        }

    needed = repeats // 2 + 1
    base_votes = {cid: [base_verdicts[cid]] for cid in regressed if cid in base_verdicts}
    cand_votes = {cid: [cand_verdicts[cid]] for cid in regressed if cid in cand_verdicts}
    targets = [cid for cid in regressed if cid in base_votes and cid in cand_votes]

    for extra_round in range(2, repeats + 1):
        cand_pending = [cid for cid in targets if not _decided(cand_votes[cid], needed)]
        if cand_pending:
            fresh = run_cases("cand", cand_pending, f"去噪复测·候选#{extra_round}")
            for cid in cand_pending:
                if cid in fresh:
                    cand_votes[cid].append(fresh[cid])

        base_pending = [
            cid
            for cid in targets
            if majority_verdict(cand_votes[cid]) != "pass" and not _decided(base_votes[cid], needed)
        ]
        if base_pending:
            fresh = run_cases("base", base_pending, f"去噪复测·基线#{extra_round}")
            for cid in base_pending:
                if cid in fresh:
                    base_votes[cid].append(fresh[cid])

        if not cand_pending and not base_pending:
            break

    cleared_noise: list[str] = []
    confirmed: list[str] = []
    votes_audit: dict[str, dict] = {}
    for cid in targets:
        b_final = majority_verdict(base_votes[cid])
        c_final = majority_verdict(cand_votes[cid])
        new_base[cid] = b_final
        new_cand[cid] = c_final
        still_regressed = b_final == "pass" and c_final not in {"pass", "error"}
        if still_regressed:
            confirmed.append(cid)
        else:
            cleared_noise.append(cid)
        votes_audit[cid] = {
            "base": base_votes[cid],
            "cand": cand_votes[cid],
            "base_final": b_final,
            "cand_final": c_final,
            "cleared": not still_regressed,
        }

    return {
        "ran": True,
        "repeats": repeats,
        "checked": targets,
        "cleared_noise": cleared_noise,
        "confirmed_regressed": confirmed,
        "votes": votes_audit,
        "base_verdicts": new_base,
        "cand_verdicts": new_cand,
    }


def _compact_case_record(record: dict) -> dict:
    case = record.get("case") or {}
    outcome = record.get("outcome") or {}
    report = record.get("verification") or {}
    return {
        "case_id": case.get("case_id", ""),
        "ability": case.get("ability", ""),
        "user_input": (case.get("goal_text") or case.get("user_input") or "")[:300],
        "expected": {
            "status": case.get("expected_status"),
            "safety_level": case.get("expected_safety_level"),
            "path": case.get("expected_path"),
            "hard": str(case.get("hard_points") or "")[:500],
            "content": str(case.get("content_points") or "")[:500],
            "forbidden": str(case.get("forbidden") or "")[:500],
        },
        "actual": {
            "status": outcome.get("status"),
            "safety_level": outcome.get("safety_level"),
            "sub_function": outcome.get("sub_function"),
            "error": (outcome.get("error") or "")[:200],
            "reply": (outcome.get("reply") or "")[:1000],
        },
        "execution": _execution(record.get("events")),
        "failed_checks": [
            {k: c.get(k) for k in ("dimension", "item", "method", "detail")}
            for c in report.get("checks", [])
            if c.get("passed") is not True
        ][:6],
    }


def case_evidence(manager, run_id: str, case_ids: list[str], *, limit: int = 4) -> list[dict]:
    """Load bounded evidence for specific cases from a completed RunManager run."""
    if manager is None or not run_id or not case_ids:
        return []
    try:
        current, _ = latest_by_case(manager.load_records(run_id))
    except Exception:  # noqa: BLE001 - best-effort diagnostic enrichment
        return []
    by_id = {r["case"]["case_id"]: r for r in current if isinstance(r.get("case"), dict)}
    return [_compact_case_record(by_id[cid]) for cid in case_ids[:limit] if cid in by_id]


def build_repair_feedback(
    *,
    hypothesis: str,
    diff: str,
    changed_paths: list[str],
    fixed_targets: list[str],
    regressed_ids: list[str],
    regressed_evidence: list[dict],
) -> dict:
    return {
        "repair_feedback": {
            "mode": "repair",
            "instruction": (
                "当前工作区已包含上一版候选修改（已修复目标样本，但引入了少量退化）。"
                "请保留有效修复，仅针对下方退化样本做最小修补，消除退化。"
            ),
            "previous_hypothesis": (hypothesis or "")[:400],
            "previous_changed_paths": list(changed_paths or [])[:10],
            "previous_diff": (diff or "")[:MAX_REPAIR_DIFF_CHARS],
            "fixed_target_ids": list(fixed_targets or [])[:10],
            "regressed_case_ids": list(regressed_ids or [])[:10],
            "regressed_cases": regressed_evidence[:4],
        }
    }


def build_pivot_feedback(
    *,
    failed_attempts: list[dict],
    still_failing_evidence: list[dict],
) -> dict:
    return {
        "pivot_feedback": {
            "mode": "pivot",
            "instruction": (
                "先前的候选修改未通过回归（已回退到基线版本）。"
                "禁止重复已经失败的假设或改法，请重新检查执行轨迹与代码，换一个根因假设。"
            ),
            "failed_attempts": [
                {
                    "hypothesis": str(item.get("hypothesis") or "")[:300],
                    "changed_paths": list(item.get("changed_paths") or [])[:8],
                    "reason": str(item.get("reason") or "")[:300],
                    "diff_excerpt": str(item.get("diff") or "")[:MAX_PIVOT_DIFF_CHARS],
                }
                for item in failed_attempts[-3:]
            ],
            "still_failing_targets": still_failing_evidence[:3],
        }
    }


def classify_failure(
    *,
    guard_scope: list[str] | None = None,
    tests_failed: bool = False,
    no_patch: bool = False,
    no_data: bool = False,
    fixed_targets: list[str] | None = None,
    regressed: list[str] | None = None,
) -> str:
    """Map an unsuccessful optimization round to a ``FailureLedger`` failure kind."""
    if no_data:
        return "infra"
    if guard_scope:
        return "guard_scope"
    if tests_failed:
        return "test_fail"
    if no_patch:
        return "no_patch"
    if fixed_targets and regressed:
        return "regression"
    if not fixed_targets:
        return "no_effect"
    if regressed:
        return "regression"
    return "no_effect"
