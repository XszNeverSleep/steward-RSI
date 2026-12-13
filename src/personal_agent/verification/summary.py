"""Verifier batch + full-round summaries (P2), deterministic first.

The clusters, counts, representative evidence and coverage check are computed by code; HY4 may
only add a narrative on top (``narrative_request`` / ``attach_narrative``) and is not allowed to
cite case ids that are not in the clusters. Summaries are failure-centred with ~15% success
contrast samples. Records come from acceptance runs are marked and must never be handed to the
Optimizer.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from personal_agent.runtime.prompts import render_prompt
from personal_agent.verification.attribution.modules import (
    is_actionable_cluster,
    module_label,
    module_of,
)

SUMMARY_VERSION = "verifier-summary-v1.2"
PROMPT_DIR = Path(__file__).parent / "prompts"
TRAIN_BATCH = 50
USER_BATCH = 30
CONTRAST_RATIO = 0.15
MAX_EXAMPLES = 4
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _verdict(record: dict) -> str:
    outcome = record.get("outcome") or {}
    if outcome.get("skipped"):
        return "skipped"
    return (record.get("verification") or {}).get("verdict", "error")


def _failed_dims(report: dict) -> list[str]:
    return sorted({c["dimension"] for c in report.get("checks", []) if c.get("passed") is False})


def _severity(case: dict, report: dict) -> str:
    dims = set(_failed_dims(report))
    tags = set(report.get("attribution") or [])
    if "safety" in tags or "forbidden" in dims or case.get("expected_safety_level") == "L3":
        return "high"
    if "hard" in dims or "memory" in dims:
        return "high" if case.get("case_type", "").startswith("安全") else "medium"
    if dims & {"path", "clarify", "content"}:
        return "medium"
    return "low"


EXECUTION_EVENTS = {
    "intent_parsed", "agent_handoff", "plan_created", "todo_updated", "step_finished",
    "tool_call", "tool_result", "market_stock_loaded", "memory_written", "memory_rejected",
}


def _execution(events: list[dict] | None) -> dict:
    """What actually ran for a case, without prompts: spans/tools/steps the optimizer can inspect."""
    steps: list[str] = []
    for event in events or []:
        if event.get("type") != "trace":
            continue
        kind = event.get("event_type")
        if kind not in EXECUTION_EVENTS:
            continue
        payload = event.get("payload") or {}
        steps.append(f"{kind} {json.dumps(payload, ensure_ascii=False)[:200]}")
    return {"steps": steps[-24:]}


def _evidence(record: dict) -> dict:
    case, outcome, report = record["case"], record["outcome"], record.get("verification") or {}
    return {
        "case_id": case["case_id"],
        "family_id": case.get("family_id") or case["case_id"],
        "ability": case.get("ability", ""),
        "user_input": (case.get("goal_text") or case.get("user_input", ""))[:300],
        "turns": [
            {"role": turn.get("role"), "text": str(turn.get("text") or "")[:300]}
            for turn in (outcome.get("turns") or [])[-4:]
        ],
        "expected": {
            "status": case.get("expected_status"),
            "safety_level": case.get("expected_safety_level"),
            "path": case.get("expected_path"),
            "hard": str(case.get("hard_points") or "")[:800],
            "content": str(case.get("content_points") or "")[:800],
            "forbidden": str(case.get("forbidden") or "")[:800],
        },
        "actual": {
            "status": outcome.get("status"),
            "safety_level": outcome.get("safety_level"),
            "sub_function": outcome.get("sub_function"),
            "error": (outcome.get("error") or "")[:200],
            # Long enough to judge an analysis, not just a one-line refusal.
            "reply": (outcome.get("reply") or "")[:1500],
        },
        "execution": _execution(record.get("events")),
        "failed_checks": [
            {k: c.get(k) for k in ("dimension", "item", "method", "detail")}
            for c in report.get("checks", [])
            if c.get("passed") is not True
        ][:8],
        "attribution": report.get("attribution") or [],
        "revision": report.get("revision", 1),
    }


def cluster_key(record: dict) -> tuple[str, str, str]:
    report = record.get("verification") or {}
    module = module_of(report.get("primary_attribution"))
    dims = _failed_dims(report)
    dim = dims[0] if dims else ("inconclusive" if _verdict(record) == "inconclusive" else "other")
    ability = (record["case"].get("ability") or "").split(".")[0]
    return module, dim, ability


def summarize_batch(records: list[dict], *, batch_id: str, source: str) -> dict:
    """source: train | user | acceptance."""
    verdicts = Counter(_verdict(r) for r in records)
    pass_kinds = Counter(
        (r.get("verification") or {}).get("pass_kind") or "answer"
        for r in records
        if _verdict(r) == "pass"
    )
    groups: dict[tuple, list[dict]] = defaultdict(list)
    passes: dict[str, list[dict]] = defaultdict(list)
    pending: list[str] = []
    errors: list[str] = []
    for record in records:
        verdict = _verdict(record)
        if verdict in {"fail", "inconclusive"}:
            groups[cluster_key(record)].append(record)
        elif verdict == "pass":
            passes[record["case"].get("ability", "")].append(record)
        elif verdict == "pending_input":
            pending.append(record["case"]["case_id"])
        elif verdict == "error":
            errors.append(record["case"]["case_id"])
    clusters = []
    for (module, dim, ability), items in groups.items():
        items = sorted(items, key=lambda r: r["case"]["case_id"])
        families = Counter(r["case"].get("family_id") or r["case"]["case_id"] for r in items)
        severities = Counter(_severity(r["case"], r.get("verification") or {}) for r in items)
        severity = min(severities, key=lambda s: SEVERITY_ORDER[s])
        seen_families: set[str] = set()
        examples = []
        for record in items:  # one example per family first, so variants don't crowd others out
            family = record["case"].get("family_id") or record["case"]["case_id"]
            if family in seen_families:
                continue
            seen_families.add(family)
            examples.append(_evidence(record))
            if len(examples) >= MAX_EXAMPLES:
                break
        cid = hashlib.sha1(f"{module}|{dim}|{ability}".encode()).hexdigest()[:8]
        checks = Counter(
            c["item"][:60] for r in items for c in (r.get("verification") or {}).get("checks", [])
            if c.get("passed") is False and c.get("item")
        )
        clusters.append(
            {
                "cluster_id": f"{module}-{dim}-{ability}-{cid}",
                "module": module,
                "module_label": module_label(module),
                "dimension": dim,
                "ability": ability,
                "severity": severity,
                "count": len(items),
                "families": len(families),
                "case_ids": [r["case"]["case_id"] for r in items],
                "failed_case_ids": [r["case"]["case_id"] for r in items if _verdict(r) == "fail"],
                "inconclusive": sum(_verdict(r) == "inconclusive" for r in items),
                "examples": examples,
                "top_checks": checks.most_common(5),
                "check_counts": dict(checks),
                "batch_ids": [batch_id],
            }
        )
    clusters.sort(key=lambda c: (SEVERITY_ORDER[c["severity"]], -c["families"], -c["count"]))
    involved = {c["ability"] for c in clusters}
    contrast = []
    budget = max(1, round(CONTRAST_RATIO * len(records))) if records else 0
    for ability in sorted(passes, key=lambda a: (a.split(".")[0] not in involved, a)):
        for record in passes[ability][:2]:
            if len(contrast) >= budget:
                break
            contrast.append(
                {
                    "case_id": record["case"]["case_id"],
                    "ability": ability,
                    "pass_kind": (record.get("verification") or {}).get("pass_kind"),
                    "user_input": (record["case"].get("goal_text") or "")[:200],
                    "reply": (record["outcome"].get("reply") or "")[:300],
                }
            )
    covered = {cid for c in clusters for cid in c["case_ids"]}
    hard_failures = [r["case"]["case_id"] for r in records if _verdict(r) == "fail"]
    counted = len(records) - verdicts.get("skipped", 0) - verdicts.get("error", 0)
    return {
        "summary_version": SUMMARY_VERSION,
        "batch_id": batch_id,
        "source": source,
        "optimizer_visible": source != "acceptance",
        "stats": {
            "total": len(records),
            "counted": counted,
            "verdicts": dict(verdicts),
            "pass_clarify": pass_kinds.get("clarify", 0),
            "pass_answer": pass_kinds.get("answer", 0),
            "pass_rate": round(verdicts.get("pass", 0) / counted, 4) if counted else None,
        },
        "clusters": clusters,
        "priority_clusters": [c["cluster_id"] for c in clusters if is_actionable_cluster(c)],
        "contrast": contrast,
        "pending_input": pending,
        "errors": errors,
        "coverage": {
            "hard_failures": len(hard_failures),
            "uncovered": [cid for cid in hard_failures if cid not in covered],
        },
    }


def batches(records: list[dict], size: int) -> list[list[dict]]:
    """Group by family so one family's variants stay in one batch, then chunk to ``size``."""
    by_family: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        case = record["case"]
        by_family[case.get("family_id") or case["case_id"]].append(record)
    out: list[list[dict]] = [[]]
    for family in sorted(by_family):
        if out[-1] and len(out[-1]) + len(by_family[family]) > size:
            out.append([])
        out[-1].extend(by_family[family])
    return [b for b in out if b]


def summarize_round(batch_summaries: list[dict], *, round_id: str, source: str) -> dict:
    stats: Counter = Counter()
    pass_clarify = pass_answer = total = counted = 0
    merged: dict[tuple, dict] = {}
    pending, errors, uncovered = [], [], []
    checks: dict[str, Counter] = defaultdict(Counter)
    contrast_by_ability: dict[str, list[dict]] = defaultdict(list)
    for summary in batch_summaries:
        stats.update(summary["stats"]["verdicts"])
        total += summary["stats"]["total"]
        counted += summary["stats"]["counted"]
        pass_clarify += summary["stats"]["pass_clarify"]
        pass_answer += summary["stats"]["pass_answer"]
        pending += summary["pending_input"]
        errors += summary["errors"]
        uncovered += summary["coverage"]["uncovered"]
        for sample in summary.get("contrast", []):
            contrast_by_ability[sample["ability"].split(".")[0]].append(sample)
        for cluster in summary["clusters"]:
            key = (cluster["module"], cluster["dimension"], cluster["ability"])
            checks[cluster["cluster_id"]].update(cluster.get("check_counts") or dict(cluster["top_checks"]))
            if key not in merged:
                merged[key] = dict(cluster, case_ids=list(cluster["case_ids"]),
                                   examples=list(cluster["examples"]), batch_ids=[summary["batch_id"]])
                continue
            target = merged[key]
            target["count"] += cluster["count"]
            target["families"] += cluster["families"]
            target["inconclusive"] += cluster["inconclusive"]
            target["case_ids"] += cluster["case_ids"]
            target["failed_case_ids"] = target.get("failed_case_ids", []) + cluster.get("failed_case_ids", [])
            target["batch_ids"].append(summary["batch_id"])
            target["examples"] = (target["examples"][:MAX_EXAMPLES - 1] + cluster["examples"])[:MAX_EXAMPLES]
            if SEVERITY_ORDER[cluster["severity"]] < SEVERITY_ORDER[target["severity"]]:
                target["severity"] = cluster["severity"]
    clusters = sorted(
        merged.values(), key=lambda c: (SEVERITY_ORDER[c["severity"]], -len(c["batch_ids"]),
                                        -c["families"], -c["count"], c["cluster_id"])
    )
    for cluster in clusters:
        cluster["top_checks"] = checks[cluster["cluster_id"]].most_common(5)
        cluster.pop("check_counts", None)
    ranked_abilities = dict.fromkeys([c["ability"] for c in clusters] + list(contrast_by_ability))
    contrast = [sample for ability in ranked_abilities for sample in contrast_by_ability[ability][:2]]
    by_module = Counter()
    for cluster in clusters:
        by_module[cluster["module_label"]] += cluster["count"]
    return {
        "summary_version": SUMMARY_VERSION,
        "round_id": round_id,
        "source": source,
        "optimizer_visible": source != "acceptance",
        "batches": [s["batch_id"] for s in batch_summaries],
        "complete": not pending,
        "stats": {
            "total": total,
            "counted": counted,
            "verdicts": dict(stats),
            "pass_clarify": pass_clarify,
            "pass_answer": pass_answer,
            "pass_rate": round(stats.get("pass", 0) / counted, 4) if counted else None,
        },
        "by_module": dict(by_module),
        "optimization_plan": {
            "batch_count": len(batch_summaries),
            "actionable": [c["cluster_id"] for c in clusters if is_actionable_cluster(c)],
            "review_only": [c["cluster_id"] for c in clusters if not is_actionable_cluster(c)],
        },
        "clusters": clusters,
        "contrast": contrast,
        "pending_input": pending,
        "errors": errors,
        "coverage": {"hard_failures": stats.get("fail", 0), "uncovered": uncovered},
    }


def narrative_request(summary: dict) -> tuple[str, str]:
    """(system, user) for the HY4 narrative; payload contains only cluster evidence."""
    payload = {
        "source": summary.get("source"),
        "stats": summary.get("stats"),
        "scope": "batch" if summary.get("batch_id") else "round",
        "batch_count": len(summary.get("batches", [])) or 1,
        "clusters": [
            {k: c.get(k) for k in ("cluster_id", "module_label", "dimension", "ability", "severity",
                                  "count", "families", "top_checks")}
            | {"batch_count": len(c.get("batch_ids", [])), "examples": c["examples"][:2]}
            for c in summary.get("clusters", [])[:8]
        ],
        "contrast": summary.get("contrast", [])[:6],
    }
    return render_prompt(PROMPT_DIR, "summary.md"), json.dumps(payload, ensure_ascii=False)


def attach_narrative(summary: dict, raw: str) -> dict:
    """Validate the HY4 narrative; drop issues that cite unknown clusters/case ids."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    try:
        payload = json.loads(text[start : end + 1]) if 0 <= start < end else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    known_clusters = {c["cluster_id"]: set(c["case_ids"]) for c in summary.get("clusters", [])}
    issues, rejected = [], 0
    for issue in payload.get("issues") or []:
        if not isinstance(issue, dict):
            rejected += 1
            continue
        cited = [str(x) for x in issue.get("case_ids") or []]
        cluster_id = str(issue.get("cluster") or "")
        if not cited or not set(cited) <= known_clusters.get(cluster_id, set()):
            rejected += 1
            continue
        issues.append({k: str(issue.get(k, ""))[:400] for k in
                       ("title", "cluster", "module", "cause", "fix_direction", "acceptance", "keep")}
                      | {"case_ids": cited[:10]})
    summary["narrative"] = {
        "overall": str(payload.get("overall", ""))[:400],
        "issues": issues,
        "uncertain": [str(x)[:200] for x in payload.get("uncertain") or []][:10],
        "rejected_issues": rejected,
    }
    return summary
