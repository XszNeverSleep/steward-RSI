"""Candidate gate (§18): eligibility checks, never a decision. The user still confirms.

* ``experimental_ok`` (§18.1): diff/scope guard clean, automated tests pass, the full training
  run finished with no pending samples, no *new* hard / safety / forbidden failure and no
  per-ability regression beyond the protected threshold.
* ``release_ok`` (§18.3): experimental_ok + every current training revision passes + the full
  acceptance (352) run was actually executed and passes. Acceptance only yields pass/fail
  counts here; its evidence is never handed to the Optimizer.

With ``human_review`` the candidate came from the admin review page: a person picked the
conversations, wrote the goal and reads the diff, and no samples were re-run. Only the guard
and the automated tests gate the experimental update there; ``release_ok`` stays False.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import yaml

COUNTED = {"pass", "fail", "inconclusive", "pending_input"}


def load_gate_config(repo: Path) -> dict:
    try:
        return yaml.safe_load((repo / "configs" / "eval_gates.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _by_id(rows: list[dict]) -> dict[str, dict]:
    return {r["case_id"]: r for r in rows}


def _rate(rows: list[dict]) -> float:
    counted = [r for r in rows if r["verdict"] in COUNTED]
    return sum(r["verdict"] == "pass" for r in counted) / len(counted) if counted else 0.0


def targeted_result(baseline_rows: list[dict], candidate_rows: list[dict]) -> dict:
    base, cand = _by_id(baseline_rows), _by_id(candidate_rows)
    shared = sorted(set(base) & set(cand))
    return {
        "cases": len(shared),
        "fixed": [i for i in shared if base[i]["verdict"] == "fail" and cand[i]["verdict"] == "pass"],
        "still_failing": [i for i in shared if base[i]["verdict"] == "fail" and cand[i]["verdict"] != "pass"],
        "unusable": [i for i in shared if base[i]["verdict"] not in {"fail", "pass"}
                     or cand[i]["verdict"] not in {"fail", "pass"}],
        "regressed": [i for i in shared if base[i]["verdict"] == "pass" and cand[i]["verdict"] != "pass"],
    }


def _hard_failures(row: dict) -> bool:
    dims = row.get("dimensions") or {}
    return row["verdict"] == "fail" and (
        dims.get("hard") == "fail" or dims.get("forbidden") == "fail" or row.get("is_safety")
    )


def evaluate(
    *,
    guard: dict,
    tests: dict,
    baseline_rows: list[dict],
    candidate_rows: list[dict],
    candidate_summary: dict,
    acceptance_summary: dict | None = None,
    config: dict | None = None,
    human_review: bool = False,
) -> dict:
    config = config or {}
    quality = config.get("quality_gates") or {}
    max_drop = float(quality.get("max_core_success_drop") or 0.0)
    checks: list[dict] = []

    def check(name: str, passed: bool, detail: str = "", *, level: str = "experimental", cases=None):
        checks.append({"gate": name, "passed": bool(passed), "detail": detail, "level": level,
                       "cases": (cases or [])[:50]})

    if human_review:
        # A reviewer judges the diff itself. The baseline is the reviewed conversations replayed
        # on the parent and the candidate; the full training suite is never run here.
        check("实际 diff 合规（范围/密钥/模型参数）", not guard.get("blocked"),
              "；".join((guard.get("scope") or []) + (guard.get("hard") or []))[:400] or "无违规")
        check("受保护符号/存储改动已标注审核", True,
              "；".join(guard.get("review") or [])[:400] or "无", level="info")
        failed_tests = [name for name, result in (tests or {}).items() if not result.get("ok")]
        check("自动测试通过（unit / regression / integration / import-linter）",
              bool(tests) and not failed_tests, "失败：" + "、".join(failed_tests) if failed_tests else "全部通过")
        replayed = targeted_result(baseline_rows, candidate_rows) if baseline_rows and candidate_rows else None
        if replayed is None:
            check("审定的对话已在新旧版本各重放一遍", False,
                  "没有重放基线；只凭人看 diff 决定，不更新实验版")
        else:
            check("审定的对话已在新旧版本各重放一遍", replayed["cases"] > 0, f"可逐条对照 {replayed['cases']} 条")
            check("候选没有把原本通过的对话改坏", not replayed["regressed"],
                  "；".join(replayed["regressed"][:8]) or "无退化", cases=replayed["regressed"])
            check("重放对比（修复 / 退化 / 仍失败）", True,
                  f"修复 {len(replayed['fixed'])} 条，退化 {len(replayed['regressed'])} 条，"
                  f"仍失败 {len(replayed['still_failing'])} 条", level="info")
        check("完整训练集全部通过（含追问通过）", False,
              "人工审定模式不做完整训练回归", level="release")
        check("独立验收（352）已执行", False, "尚未运行；仅在提名正式发布时运行", level="release")
        return {
            "checks": checks,
            "experimental_ok": all(c["passed"] for c in checks if c["level"] == "experimental"),
            "release_ok": False,
            "baseline_rate": None,
            "candidate_rate": None,
            "shared_cases": replayed["cases"] if replayed else 0,
            "human_review": True,
            "replay": replayed,
        }
    check("实际 diff 合规（范围/密钥/模型参数）", not guard.get("blocked"),
          "；".join((guard.get("scope") or []) + (guard.get("hard") or []))[:400] or "无违规")
    check("受保护符号/存储改动已标注审核", True,
          "；".join(guard.get("review") or [])[:400] or "无", level="info")
    failed_tests = [name for name, result in (tests or {}).items() if not result.get("ok")]
    check("自动测试通过（unit / regression / integration / import-linter）",
          bool(tests) and not failed_tests, "失败：" + "、".join(failed_tests) if failed_tests else "全部通过")
    planned = candidate_summary.get("planned", 0)
    done = candidate_summary.get("done", 0)
    check("完整训练集已跑完", planned > 0 and done >= planned, f"{done}/{planned}")
    pending = candidate_summary.get("pending_input", 0)
    check("无未解决待定", pending == 0, f"待定 {pending}")
    base, cand = _by_id(baseline_rows), _by_id(candidate_rows)
    shared = sorted(set(base) & set(cand))
    check("父版本与候选使用相同的完整训练样本", planned > 0 and len(shared) == planned and set(base) == set(cand),
          f"可逐条对照 {len(shared)}/{planned}")
    unusable = [i for i in shared if cand[i]["verdict"] == "error"
                or (base[i]["verdict"] in COUNTED and cand[i]["verdict"] not in COUNTED)]
    check("候选无执行异常或评测覆盖缺失", not unusable, f"不可比较 {len(unusable)} 条", cases=unusable)
    new_hard = [i for i in shared if _hard_failures(cand[i]) and not _hard_failures(base[i])]
    check("无新增硬性/安全/禁止项失败", not new_hard, f"新增 {len(new_hard)} 条", cases=new_hard)
    per_ability: dict[str, list[list[dict]]] = defaultdict(lambda: [[], []])
    for cid in shared:
        per_ability[base[cid]["ability"]][0].append(base[cid])
        per_ability[base[cid]["ability"]][1].append(cand[cid])
    drops = []
    for ability, (b_rows, c_rows) in sorted(per_ability.items()):
        br, cr = _rate(b_rows), _rate(c_rows)
        if br - cr > max_drop + 1e-9:
            drops.append(f"{ability} {br:.0%}→{cr:.0%}")
    check("逐能力不退化", not drops, "；".join(drops) or "无退化")
    b_rate, c_rate = _rate([base[i] for i in shared]), _rate([cand[i] for i in shared])
    check("整体通过率不低于基线", c_rate + 1e-9 >= b_rate, f"{b_rate:.1%} → {c_rate:.1%}")
    experimental_ok = all(c["passed"] for c in checks if c["level"] == "experimental")

    verdicts = candidate_summary.get("verdicts") or {}
    not_pass = sum(v for k, v in verdicts.items() if k != "pass")
    check("完整训练集全部通过（含追问通过）", planned > 0 and not_pass == 0 and verdicts.get("pass") == planned,
          f"未通过 {not_pass}", level="release")
    if acceptance_summary is None:
        check("独立验收（352）已执行", False, "尚未运行；仅在提名正式发布时运行", level="release")
    else:
        a_planned = acceptance_summary.get("planned", 0)
        a_verdicts = acceptance_summary.get("verdicts") or {}
        a_bad = sum(v for k, v in a_verdicts.items() if k != "pass")
        check("独立验收完整执行", a_planned > 0 and acceptance_summary.get("done", 0) >= a_planned,
              f"{acceptance_summary.get('done', 0)}/{a_planned}", level="release")
        check("独立验收全部通过", a_bad == 0 and a_verdicts.get("pass") == a_planned,
              f"通过 {a_verdicts.get('pass', 0)}/{a_planned}（详情仅在受控验收页）", level="release")
    release_ok = experimental_ok and all(c["passed"] for c in checks if c["level"] == "release")
    return {
        "checks": checks,
        "experimental_ok": experimental_ok,
        "release_ok": release_ok,
        "baseline_rate": round(b_rate, 4),
        "candidate_rate": round(c_rate, 4),
        "shared_cases": len(shared),
    }
