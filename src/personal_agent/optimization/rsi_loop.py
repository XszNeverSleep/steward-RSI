"""Automatic RSI round: sample 64 training cases → Verifier → tclaude (HY4) edits → compare → commit.

One round runs the baseline version and, when the Optimizer produced a compliant candidate, the
candidate on the *same* sampled cases. Phase-1 recovery mechanisms harden the loop:

* **flipped-case retest denoising**: small regression sets are re-run with early-stop majority vote
  (``eval_gates.yaml: live_eval.repeats``) so LLM/Judge noise does not kill a valid patch;
* **Repair / Pivot inner loop**: a candidate that fixes target(s) with limited regressions enters a
  *Repair* pass directly on top of the candidate commit; a candidate with zero target fixes resets
  to baseline and enters a *Pivot* pass with failed-attempt feedback;
* **cross-round FailureLedger**: records non-infra failures per cluster, injects prior failed
  hypotheses into future briefs, and escalates/cools down clusters that repeatedly fail or hit
  protected scope.

A candidate is accepted only if it passes strictly more cases, fixes at least one target cluster
case with zero confirmed regressions, its automatic tests pass and diff guards stay clean;
acceptance fast-forwards ``rsi/auto-<loop_id>`` and moves the ``experimental`` pointer.
``approved`` still requires a human.
Every round appends one JSON line to ``artifacts/testbench/rsi/loop/<loop_id>.jsonl``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import random
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import yaml

from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.evaluation.gitops import git
from personal_agent.evaluation.testbench.dataset import load_cases, resolve_dataset
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.versions import VersionCenter
from personal_agent.optimization.backends.base import CodingBackend
from personal_agent.optimization.guards import check_diff
from personal_agent.optimization.ledger import FailureLedger
from personal_agent.optimization.optimizer import _test_summary, run_checks
from personal_agent.optimization.recovery import (
    DEFAULT_MAX_REPAIR_REGRESSED,
    DEFAULT_MAX_RETEST_CASES,
    build_pivot_feedback,
    build_repair_feedback,
    case_evidence,
    classify_failure,
    retest_regressed,
    retest_repeats_from_config,
)
from personal_agent.optimization.spec_builder import (
    context_files,
    evidence_pack,
    spec_from_clusters,
)
from personal_agent.optimization.workspace import CandidateWorkspace
from personal_agent.verification.attribution.modules import is_actionable_cluster

BATCH = 64
CONCURRENCY = 8  # tokenlink returned HTTP 429 for 16-22 of 64 samples at 16; 8 leaves headroom
JUDGE_CONCURRENCY = 2
RUN_TIMEOUT_S = 6 * 3600
# One tclaude run should target one or two clusters; six at once dilutes the edit and makes
# regressions more likely. The remaining clusters stay in the summary for the next round.
MAX_CLUSTERS = 2
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
# Abilities the product does not implement, so no code change can pass their cases. Sampling them
# wastes a batch slot and teaches the Optimizer nothing (R1 = 定时触发/提醒).
EXCLUDED_ABILITIES = frozenset({"R1"})


def top_clusters(clusters: list[dict], limit: int = MAX_CLUSTERS) -> list[dict]:
    """Most severe / widest failure clusters first, not merely the largest raw count."""
    return sorted(
        clusters,
        key=lambda c: (SEVERITY_ORDER.get(str(c.get("severity")), 9),
                       -int(c.get("families") or 0), -int(c.get("count") or 0), c["cluster_id"]),
    )[:limit]


def compact_evidence(
    clusters: list[dict],
    summary: dict,
    budget: int,
    *,
    extra: dict | None = None,
) -> dict:
    """Evidence the tclaude brief can afford: trim examples last, never to zero first."""
    pack = evidence_pack(clusters, summary)
    if extra:
        pack |= copy.deepcopy(extra)

    def size() -> int:
        return len(json.dumps(pack, ensure_ascii=False).encode())

    if size() <= budget:
        return pack
    for cluster in pack["clusters"]:
        cluster["examples"] = cluster.get("examples", [])[:1]
    if size() <= budget:
        return pack
    pack["narrative"] = []
    if size() <= budget:
        return pack
    pack["contrast"] = []
    if size() <= budget:
        return pack
    # Trim bulky diff excerpts inside recovery feedback before dropping cluster examples.
    if isinstance(pack.get("repair_feedback"), dict):
        rf = pack["repair_feedback"]
        rf["previous_diff"] = str(rf.get("previous_diff") or "")[:2000]
        rf["regressed_cases"] = (rf.get("regressed_cases") or [])[:2]
    if isinstance(pack.get("pivot_feedback"), dict):
        pf = pack["pivot_feedback"]
        for item in pf.get("failed_attempts") or []:
            item["diff_excerpt"] = str(item.get("diff_excerpt") or "")[:1500]
        pf["still_failing_targets"] = (pf.get("still_failing_targets") or [])[:2]
    if isinstance(pack.get("prior_failures"), list):
        pack["prior_failures"] = pack["prior_failures"][:3]
    if size() <= budget:
        return pack
    # Last resort: keep one example only on the first cluster, then drop the narrative fields.
    for index, cluster in enumerate(pack["clusters"]):
        if index:
            cluster["examples"] = []
        cluster["top_checks"] = (cluster.get("top_checks") or [])[:3]
    if size() <= budget:
        return pack
    for cluster in pack["clusters"]:
        cluster["examples"] = []
    if size() <= budget:
        return pack
    if isinstance(pack.get("repair_feedback"), dict):
        pack["repair_feedback"]["previous_diff"] = ""
    if isinstance(pack.get("pivot_feedback"), dict):
        for item in pack["pivot_feedback"].get("failed_attempts") or []:
            item["diff_excerpt"] = ""
    if size() <= budget:
        return pack
    pack.pop("prior_failures", None)
    return pack


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sample_cases(repo: Path, dataset: str, batch: int, seed: int) -> list[str]:
    """Random training samples, reproducible per seed.

    Acceptance cases are never included, and neither are abilities the product does not
    implement (``EXCLUDED_ABILITIES``): those cases cannot pass and cannot be fixed by code."""
    pool = sorted(
        case.case_id for case in load_cases(resolve_dataset(repo, dataset))
        if case.split == "train" and case.access != "acceptance_only"
        and case.ability not in EXCLUDED_ABILITIES
    )
    if len(pool) < batch:
        raise ValueError(f"训练集只有 {len(pool)} 条，不够抽 {batch} 条")
    return sorted(random.Random(seed).sample(pool, batch))


def pass_counts(rows: list[dict]) -> tuple[int, dict[str, str]]:
    """Pass count over one side's rows; ``error`` rows are not a verdict and never count."""
    verdicts = {row["case_id"]: row["verdict"] for row in rows}
    return sum(verdict == "pass" for verdict in verdicts.values() if verdict != "error"), verdicts


def compare(base: dict[str, str], cand: dict[str, str]) -> dict:
    """Compare only on cases that produced a verdict on both sides; infra errors are excluded."""
    shared = sorted(cid for cid in base if cid in cand and "error" not in (base[cid], cand[cid]))
    base_pass = sum(base[cid] == "pass" for cid in shared)
    cand_pass = sum(cand[cid] == "pass" for cid in shared)
    return {
        "shared": shared,
        "excluded": sorted(cid for cid in set(base) | set(cand)
                           if cid not in shared),
        "base_pass": base_pass,
        "candidate_pass": cand_pass,
        "fixed": [cid for cid in shared if base[cid] != "pass" and cand[cid] == "pass"],
        "regressed": [cid for cid in shared if base[cid] == "pass" and cand[cid] != "pass"],
    }


def _retest_audit(retest: dict) -> dict:
    return {
        k: retest.get(k)
        for k in ("ran", "repeats", "checked", "cleared_noise", "confirmed_regressed", "votes")
    }


class RSILoop:
    def __init__(
        self,
        repo: Path,
        manager: RunManager,
        versions: VersionCenter,
        *,
        backend_factory: Callable[[], CodingBackend] | None,
        checks: Callable[[Path], dict] = run_checks,
        ledger: FailureLedger | None = None,
        retest_repeats: int | None = None,
    ) -> None:
        self.repo = repo
        self.manager = manager
        self.versions = versions
        self.backend_factory = backend_factory
        self.checks = checks
        self.ledger = ledger if ledger is not None else FailureLedger(repo)
        self.retest_repeats = (
            retest_repeats if retest_repeats is not None else retest_repeats_from_config(repo)
        )
        self.root = repo / "artifacts" / "testbench" / "rsi" / "loop"
        self.root.mkdir(parents=True, exist_ok=True)

    def new_loop_id(self) -> str:
        return f"l-{datetime.now(UTC):%Y%m%d}-{secrets.token_hex(2)}"

    def iterate(self, loop_id: str, *, round_no: int, seed: int, batch: int = BATCH,
                dataset: str = "cases_v5", progress: Callable[[str], None] = print) -> dict:
        if self.backend_factory is None:
            raise ValueError("Optimizer 不可用：找不到 tclaude（需要已登录的 tclaude，模型固定 HY4）")
        branch = f"rsi/auto-{loop_id}"
        parent = self.versions.default_version("experimental")
        base_commit = self.versions.version(parent)["commit"]
        git(self.repo, "rev-parse", "--verify", base_commit)
        cases = sample_cases(self.repo, dataset, batch, seed)
        scope = yaml.safe_load((self.repo / "configs" / "optimization_scope.yaml").read_text(encoding="utf-8"))
        limits = scope.get("limits") or {}
        record: dict = {
            "loop_id": loop_id, "round": round_no, "at": now_iso(), "seed": seed,
            "branch": branch, "parent_version": parent, "case_ids": cases, "decision": "rejected",
            "recovery": [],
        }

        progress(f"第 {round_no} 轮：{len(cases)} 条训练样本（seed={seed}），基线版本 {parent}")
        base_run = self._run(dataset, parent, cases, f"rsi {loop_id} r{round_no} 基线")
        base_pass, base_verdicts = pass_counts(self.manager.get_run(base_run)["rows"])
        record.update(base_run=base_run, base_pass=base_pass)
        progress(f"基线：{base_pass}/{len(cases)} 通过")

        summary = self.manager.verifier_summary(base_run, persist=True)["round"]
        actionable = [c for c in summary.get("clusters") or [] if is_actionable_cluster(c)]
        if not actionable:
            record["clusters"] = []
            record["decision"] = "no_clusters"
            return self._finish(record, progress)

        escalated_ids = self.ledger.escalated_ids()
        eligible = [c for c in actionable if c["cluster_id"] not in escalated_ids]
        skipped_escalated = [c["cluster_id"] for c in actionable if c["cluster_id"] in escalated_ids]
        if skipped_escalated:
            record["skipped_escalated_clusters"] = skipped_escalated
            progress(f"跳过已冷却/升级转人工的问题簇：{', '.join(skipped_escalated)}")
        if not eligible:
            record["clusters"] = []
            record["decision"] = "escalated"
            record["reason"] = "所有可优化问题簇均已达到连续失败上限并升级转人工"
            record["escalations"] = self.ledger.escalations()
            progress(f"停止本轮：{record['reason']}")
            return self._finish(record, progress)

        clusters = top_clusters(eligible)
        cluster_ids = [c["cluster_id"] for c in clusters]
        record["clusters"] = cluster_ids
        prior_failures = self.ledger.prior_failures_for(cluster_ids)
        if prior_failures:
            record["prior_failures_injected"] = len(prior_failures)

        spec = spec_from_clusters(clusters, run_id=base_run, scope_config=scope,
                                  baseline_version=base_commit, task_id=loop_id)
        budget = int(limits.get("max_model_input_bytes", 48_000))
        max_repair_rounds = int(limits.get("max_repair_rounds", 1))
        max_pivot_rounds = int(limits.get("max_pivot_rounds", 1))
        max_repair_regressed = int(limits.get("max_repair_regressed", DEFAULT_MAX_REPAIR_REGRESSED))
        max_retest_cases = int(limits.get("max_retest_cases", DEFAULT_MAX_RETEST_CASES))
        target_ids = {cid for cluster in clusters for cid in (cluster.get("failed_case_ids") or [])}

        phase = "initial"
        start_commit = base_commit
        extra_feedback: dict = {}
        repairs_done = 0
        pivots_done = 0
        failed_attempts: list[dict] = []
        last_failure_meta: dict = {
            "kind": "no_patch", "hypothesis": "", "changed_paths": [],
            "reason": "未产生通过守卫和自动测试的修改", "fixed_targets": [], "regressed": [],
        }

        while True:
            candidate = self.versions.new_candidate(parent=parent, task={
                "loop_id": loop_id, "round": round_no, "source_run": base_run,
                "clusters": cluster_ids, "phase": phase})
            extra = dict(extra_feedback)
            if prior_failures:
                extra["prior_failures"] = prior_failures
            evidence = compact_evidence(clusters, summary, budget, extra=extra or None)
            attempt, fail_info = self._propose(
                candidate["candidate_id"], loop_id, round_no, spec, clusters,
                evidence, scope, start_commit, record, progress,
                original_commit=base_commit if start_commit != base_commit else None,
                phase=phase,
            )
            if attempt is None:
                reason = fail_info.get("reason") or "未产生通过守卫和自动测试的修改"
                self.versions.update_candidate(candidate["candidate_id"], state="failed", reason=reason[:300])
                record["recovery"].append({"phase": phase, "outcome": "no_candidate", "reason": reason})
                if phase == "initial":
                    last_failure_meta = {
                        "kind": fail_info.get("kind", "no_patch"),
                        "hypothesis": fail_info.get("hypothesis", ""),
                        "changed_paths": fail_info.get("changed_paths", []),
                        "reason": reason,
                        "fixed_targets": [],
                        "regressed": [],
                    }
                    record["reason"] = reason
                    break
                # Repair / Pivot failed to generate a compliant patch: keep previous regression reason
                progress(f"{phase} 阶段未产生合规修改（{reason}），结束本轮")
                break

            commit, diff, changed, proposal = attempt
            record.update(
                hypothesis=proposal.get("hypothesis", ""), changed_paths=changed,
                diff_path=str(self._write_diff(loop_id, round_no, diff)),
                optimizer=proposal.get("optimizer") or {},
                candidate_id=candidate["candidate_id"],
            )
            version_id = self.versions.register_candidate_version(
                candidate["candidate_id"], commit, proposal.get("hypothesis", "")
            )
            record["candidate_version"] = version_id

            cand_run = self._run(dataset, version_id, cases, f"rsi {loop_id} r{round_no} {phase}候选")
            _, cand_verdicts = pass_counts(self.manager.get_run(cand_run)["rows"])
            eff_base_verdicts = dict(base_verdicts)
            eff_cand_verdicts = dict(cand_verdicts)
            result = compare(eff_base_verdicts, eff_cand_verdicts)
            fixed_targets = [cid for cid in result["fixed"] if cid in target_ids]

            # Flipped-case retest denoising when target(s) were fixed but a few cases regressed.
            retest_info: dict | None = None
            if (
                fixed_targets
                and 0 < len(result["regressed"]) <= max_retest_cases
                and self.retest_repeats > 1
            ):
                progress(
                    f"检测到 {len(result['regressed'])} 条退化样本，启动 {self.retest_repeats} 局多数决去噪复测"
                )

                def _run_subset(side: str, subset: list[str], label: str, vid: str = version_id) -> dict[str, str]:
                    target_ver = parent if side == "base" else vid
                    rid = self._run(dataset, target_ver, subset, f"rsi {loop_id} r{round_no} {label}")
                    return pass_counts(self.manager.get_run(rid)["rows"])[1]

                retest = retest_regressed(
                    result["regressed"],
                    base_verdicts=eff_base_verdicts,
                    cand_verdicts=eff_cand_verdicts,
                    run_cases=_run_subset,
                    repeats=self.retest_repeats,
                    max_cases=max_retest_cases,
                )
                retest_info = _retest_audit(retest)
                record["retest"] = retest_info
                if retest["ran"]:
                    eff_base_verdicts = retest["base_verdicts"]
                    eff_cand_verdicts = retest["cand_verdicts"]
                    result = compare(eff_base_verdicts, eff_cand_verdicts)
                    fixed_targets = [cid for cid in result["fixed"] if cid in target_ids]
                    progress(
                        f"去噪复测完成：排除假退化 {len(retest['cleared_noise'])} 条，"
                        f"确认真实退化 {len(retest['confirmed_regressed'])} 条"
                    )

            cur_base_pass, cand_pass = result["base_pass"], result["candidate_pass"]
            gate_checks = [
                {"gate": "目标问题簇至少修复一条", "passed": bool(fixed_targets),
                 "detail": f"目标 {len(target_ids)} 条，修复 {len(fixed_targets)} 条", "cases": fixed_targets[:50]},
                {"gate": "同批样本没有退化", "passed": not result["regressed"],
                 "detail": f"退化 {len(result['regressed'])} 条", "cases": result["regressed"][:50]},
            ]
            record.update(
                candidate_run=cand_run, candidate_pass=cand_pass, compared=len(result["shared"]),
                excluded=result["excluded"], fixed=result["fixed"], regressed=result["regressed"],
                fixed_targets=fixed_targets,
            )
            progress(f"[{phase}] 候选：{cand_pass}/{len(result['shared'])} 通过（修复 {len(result['fixed'])}，"
                     f"目标簇修复 {len(fixed_targets)}，退化 {len(result['regressed'])}，"
                     f"排除 {len(result['excluded'])} 条无有效判定）")

            if not result["shared"]:
                self.versions.update_candidate(candidate["candidate_id"], state="failed", reason="两边都没有有效判定")
                record.update(decision="no_data", reason="两边都没有有效判定（模型调用持续失败）")
                self._record_ledger_failure(
                    clusters, ref_id=f"{loop_id}-r{round_no}", parent=parent,
                    kind="infra", hypothesis=proposal.get("hypothesis", ""),
                    changed_paths=changed, reason=record["reason"],
                )
                return self._finish(record, progress)

            improved = cand_pass > cur_base_pass and bool(fixed_targets) and not result["regressed"]
            if improved:
                self.versions.update_candidate(
                    candidate["candidate_id"], state="evaluated", commit=commit, version_id=version_id,
                    gate={"experimental_ok": True, "release_ok": False, "checks": gate_checks})
                self.versions.decide(candidate["candidate_id"], action="update", mode="experimental",
                                     evaluated_commit=commit,
                                     reason=f"{cur_base_pass}→{cand_pass}，目标簇修复 {len(fixed_targets)}")
                git(self.repo, "update-ref", f"refs/heads/{branch}", commit)
                record["recovery"].append({
                    "phase": phase, "outcome": "committed", "candidate_id": candidate["candidate_id"],
                    "fixed_targets": fixed_targets, "regressed": [], "retest": retest_info,
                })
                record.update(decision="committed", commit=commit, base_pass=cur_base_pass)
                for cluster in clusters:
                    self.ledger.record_success(
                        cluster, source="rsi_loop", ref_id=f"{loop_id}-r{round_no}",
                        parent_version=parent, commit=commit, hypothesis=proposal.get("hypothesis", ""),
                    )
                progress(f"提升 {cur_base_pass}→{cand_pass}（目标簇修复 {len(fixed_targets)}），"
                         f"已提交到 {branch}：{commit[:10]}")
                return self._finish(record, progress)

            if result["regressed"]:
                reason = f"弄坏了原本通过的样本：{', '.join(result['regressed'][:5])}"
            elif not fixed_targets:
                reason = "通过数变化不来自目标问题簇"
            else:
                reason = f"通过数没有增加（{cur_base_pass}→{cand_pass}）"

            self.versions.update_candidate(
                candidate["candidate_id"], state="evaluated", commit=commit, version_id=version_id,
                gate={"experimental_ok": False, "release_ok": False, "checks": gate_checks})
            self.versions.decide(candidate["candidate_id"], action="discard", reason=reason[:300])
            record["reason"] = reason
            last_failure_meta = {
                "kind": classify_failure(fixed_targets=fixed_targets, regressed=result["regressed"]),
                "hypothesis": proposal.get("hypothesis", ""),
                "changed_paths": changed,
                "reason": reason,
                "fixed_targets": fixed_targets,
                "regressed": result["regressed"],
            }
            record["recovery"].append({
                "phase": phase, "outcome": "rejected", "candidate_id": candidate["candidate_id"],
                "fixed_targets": fixed_targets, "regressed": result["regressed"],
                "reason": reason, "retest": retest_info,
            })
            failed_attempts.append({
                "hypothesis": proposal.get("hypothesis", ""),
                "changed_paths": changed,
                "reason": reason,
                "diff": diff,
            })

            # Decide next recovery step: Repair (on top of candidate) vs Pivot (back to baseline).
            if (
                fixed_targets
                and 0 < len(result["regressed"]) <= max_repair_regressed
                and repairs_done < max_repair_rounds
            ):
                repairs_done += 1
                phase = f"repair-{repairs_done}"
                start_commit = commit
                reg_ev = case_evidence(self.manager, cand_run, result["regressed"])
                extra_feedback = build_repair_feedback(
                    hypothesis=proposal.get("hypothesis", ""),
                    diff=diff,
                    changed_paths=changed,
                    fixed_targets=fixed_targets,
                    regressed_ids=result["regressed"],
                    regressed_evidence=reg_ev,
                )
                progress(f"进入 {phase}：保留已修复的 {len(fixed_targets)} 条目标，针对性消除 {len(result['regressed'])} 条退化")
                continue

            if pivots_done < max_pivot_rounds:
                pivots_done += 1
                phase = f"pivot-{pivots_done}"
                start_commit = base_commit
                still_failing = sorted(target_ids - set(fixed_targets))
                target_ev = case_evidence(self.manager, cand_run, still_failing)
                extra_feedback = build_pivot_feedback(
                    failed_attempts=failed_attempts,
                    still_failing_evidence=target_ev,
                )
                progress(f"进入 {phase}：回退到基线，携带失败记录更换根因假设重试")
                continue

            progress(f"不提交：{reason}")
            break

        escalated_now = self._record_ledger_failure(
            clusters,
            ref_id=f"{loop_id}-r{round_no}",
            parent=parent,
            kind=last_failure_meta["kind"],
            hypothesis=last_failure_meta["hypothesis"],
            changed_paths=last_failure_meta["changed_paths"],
            reason=last_failure_meta["reason"],
            fixed_targets=last_failure_meta["fixed_targets"],
            regressed=last_failure_meta["regressed"],
        )
        if escalated_now:
            record["escalated_now"] = escalated_now
            progress(
                "以下问题簇已触发冷却并升级转人工："
                + "；".join(f"{e['cluster_id']}（{e['escalation_reason']}）" for e in escalated_now)
            )
        return self._finish(record, progress)

    def _record_ledger_failure(
        self,
        clusters: list[dict],
        *,
        ref_id: str,
        parent: str,
        kind: str,
        hypothesis: str = "",
        changed_paths: list[str] | None = None,
        reason: str = "",
        fixed_targets: list[str] | None = None,
        regressed: list[str] | None = None,
    ) -> list[dict]:
        newly_escalated: list[dict] = []
        for cluster in clusters:
            was_escalated = bool((self.ledger.get(cluster["cluster_id"]) or {}).get("escalated"))
            entry = self.ledger.record_failure(
                cluster,
                source="rsi_loop",
                ref_id=ref_id,
                parent_version=parent,
                kind=kind,
                hypothesis=hypothesis,
                changed_paths=changed_paths,
                reason=reason,
                fixed_targets=fixed_targets,
                regressed=regressed,
            )
            if entry.get("escalated") and not was_escalated:
                newly_escalated.append(
                    {
                        "cluster_id": entry["cluster_id"],
                        "consecutive_failures": entry["consecutive_failures"],
                        "escalation_reason": entry["escalation_reason"],
                    }
                )
        return newly_escalated

    # ------------------------------------------------------------------ steps
    def _run(self, dataset: str, version_id: str, cases: list[str], label: str) -> str:
        config = RunConfig(
            dataset=dataset, agent="steward", split="train", version_id=version_id, case_ids=cases,
            concurrency=CONCURRENCY, judge_concurrency=JUDGE_CONCURRENCY, judge=True,
            thinking_enabled=False, label=label, origin="optimizer",
        )
        run_id = self.manager.start(config)
        self.manager.wait(run_id, RUN_TIMEOUT_S)
        manifest = self.manager.run_manifest(run_id)
        if manifest.get("state") != "done":
            raise ValueError(f"运行 {run_id} 未正常结束（{manifest.get('state')}）")
        return run_id

    def _propose(
        self,
        candidate_id: str,
        loop_id: str,
        round_no: int,
        spec: OptimizationSpec,
        clusters: list[dict],
        evidence: dict,
        scope: dict,
        start_commit: str,
        record: dict,
        progress: Callable[[str], None],
        *,
        original_commit: str | None = None,
        phase: str = "initial",
    ) -> tuple[tuple[str, str, list[str], dict] | None, dict]:
        limits = scope.get("limits") or {}
        deadline = time.monotonic() + float(limits.get("max_wall_s", 3600))
        feedback: dict = {}
        last_fail: dict = {"kind": "no_patch", "reason": "未产生通过守卫和自动测试的修改",
                           "hypothesis": "", "changed_paths": []}
        for attempt in range(1, int(limits.get("max_iterations", 3)) + 1):
            if time.monotonic() >= deadline:
                last_fail["reason"] = "生成阶段超时"
                record["reason"] = last_fail["reason"]
                return None, last_fail
            workspace = CandidateWorkspace(self.repo, start_commit, f"{candidate_id[2:]}-a{attempt}",
                                           iteration=f"r{round_no}x{loop_id}")
            try:
                root = workspace.create(detached=original_commit is not None)
                backend = self.backend_factory()
                progress(f"[{phase}] 第 {attempt} 次尝试：tclaude（HY4）在 {root.name} 里改代码")
                timeout = float(limits.get("model_call_timeout_s", 1800))
                log = self.root / f"{loop_id}-r{round_no}-{phase}-a{attempt}.tclaude.log"
                coro = backend.apply(spec, root, evidence=evidence | feedback,
                                     files=context_files(root, clusters), log=log)

                async def bounded(call=coro, limit=timeout):
                    async with asyncio.timeout(limit):
                        return await call

                try:
                    run = asyncio.run(bounded())
                except TimeoutError:
                    errors = [f"tclaude 单次修改超过 {int(timeout)} 秒，已中止"]
                    record.setdefault("attempts", []).append({"attempt": attempt, "phase": phase, "ok": False,
                                                              "errors": errors, "changed_paths": []})
                    last_fail = {"kind": "no_patch", "reason": errors[0], "hypothesis": "", "changed_paths": []}
                    feedback = {"previous_rejection": errors}
                    continue
                proposal = dict(backend.last)
                changed = workspace.changed_paths()
                diff = workspace.diff() if changed else ""
                guard = check_diff(diff, changed, scope)
                if len(diff.encode()) > int(limits.get("max_patch_bytes", 200000)):
                    guard.hard.append("补丁过大")
                net_diff, net_changed = diff, changed
                if original_commit and changed and not guard.blocked:
                    net_diff = git(root, "diff", "--cached", "--no-color", "--no-ext-diff", original_commit)
                    net_paths = git(root, "diff", "--cached", "--name-only", "-z", original_commit).strip("\0").split("\0")
                    net_changed = [p for p in net_paths if p]
                    net_guard = check_diff(net_diff, net_changed, scope)
                    if len(net_diff.encode()) > int(limits.get("max_patch_bytes", 200000)):
                        net_guard.hard.append("累计补丁过大")
                    guard.hard.extend(net_guard.hard)
                    guard.scope.extend(net_guard.scope)
                record.setdefault("attempts", []).append({
                    "attempt": attempt, "phase": phase, "ok": run.ok, "changed_paths": net_changed,
                    "guard": guard.as_dict(), "hypothesis": proposal.get("hypothesis", ""),
                    "optimizer": proposal.get("usage") or {},
                    "errors": proposal.get("errors") or ([run.summary] if run.summary else [])})
                if not (run.ok and changed and not guard.blocked):
                    reasons = (proposal.get("errors") or []) + guard.hard + guard.scope
                    last_fail = {
                        "kind": classify_failure(guard_scope=guard.scope, no_patch=True),
                        "reason": "；".join(reasons[:3]) or "未产生合规修改",
                        "hypothesis": proposal.get("hypothesis", ""),
                        "changed_paths": net_changed,
                    }
                    feedback = {"previous_rejection": reasons or [last_fail["reason"]]}
                    continue
                tests = self.checks(root)
                record["tests"] = tests
                if not tests or not all(t.get("ok") for t in tests.values()):
                    failing = _test_summary(tests)
                    record["attempts"][-1]["tests"] = failing
                    last_fail = {
                        "kind": "test_fail",
                        "reason": "自动测试未通过：" + "、".join(item["suite"] for item in failing) if failing else "自动测试未通过",
                        "hypothesis": proposal.get("hypothesis", ""),
                        "changed_paths": net_changed,
                    }
                    feedback = {
                        "previous_rejection": [
                            f"自动测试 {item['suite']} 未通过" for item in failing
                        ][:4] or ["自动测试未通过"],
                        "test_feedback": failing,
                    }
                    continue
                commit = workspace.commit(f"rsi {loop_id} r{round_no} ({phase}): {proposal.get('hypothesis', '')[:50]}")
                return (commit, net_diff, net_changed, proposal), {}
            finally:
                if workspace.path.exists():
                    workspace.discard()
        return None, last_fail

    def _write_diff(self, loop_id: str, round_no: int, diff: str) -> Path:
        path = self.root / f"{loop_id}-r{round_no}.diff"
        path.write_text(diff, encoding="utf-8")
        return path

    def _finish(self, record: dict, progress: Callable[[str], None]) -> dict:
        path = self.root / f"{record['loop_id']}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        record["log"] = str(path)
        progress(f"记录：{path}")
        return record
