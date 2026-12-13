"""Automatic RSI round: sample 64 training cases → Verifier → tclaude (HY4) edits → compare → commit.

One round runs the baseline version and, when the Optimizer produced a compliant candidate, the
candidate on the *same* sampled cases. A candidate is accepted only if it passes strictly more
cases, its automatic tests pass and the diff guards stay clean; acceptance fast-forwards the
``rsi/auto-<date>`` branch and moves the experimental pointer. ``approved`` still needs a human.
Every round appends one JSON line to ``artifacts/testbench/rsi/loop/<loop_id>.jsonl``.
"""

from __future__ import annotations

import asyncio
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
from personal_agent.optimization.optimizer import run_checks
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


def compact_evidence(clusters: list[dict], summary: dict, budget: int) -> dict:
    """Evidence the tclaude brief can afford: trim examples last, never to zero first."""
    pack = evidence_pack(clusters, summary)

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
    # Last resort: keep one example only on the first cluster, then drop the narrative fields.
    for index, cluster in enumerate(pack["clusters"]):
        if index:
            cluster["examples"] = []
        cluster["top_checks"] = (cluster.get("top_checks") or [])[:3]
    if size() <= budget:
        return pack
    for cluster in pack["clusters"]:
        cluster["examples"] = []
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


class RSILoop:
    def __init__(
        self,
        repo: Path,
        manager: RunManager,
        versions: VersionCenter,
        *,
        backend_factory: Callable[[], CodingBackend] | None,
        checks: Callable[[Path], dict] = run_checks,
    ) -> None:
        self.repo = repo
        self.manager = manager
        self.versions = versions
        self.backend_factory = backend_factory
        self.checks = checks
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
        record: dict = {
            "loop_id": loop_id, "round": round_no, "at": now_iso(), "seed": seed,
            "branch": branch, "parent_version": parent, "case_ids": cases, "decision": "rejected",
        }

        progress(f"第 {round_no} 轮：{len(cases)} 条训练样本（seed={seed}），基线版本 {parent}")
        base_run = self._run(dataset, parent, cases, f"rsi {loop_id} r{round_no} 基线")
        base_pass, base_verdicts = pass_counts(self.manager.get_run(base_run)["rows"])
        record.update(base_run=base_run, base_pass=base_pass)
        progress(f"基线：{base_pass}/{len(cases)} 通过")

        summary = self.manager.verifier_summary(base_run, persist=True)["round"]
        clusters = top_clusters([c for c in summary.get("clusters") or [] if is_actionable_cluster(c)])
        record["clusters"] = [c["cluster_id"] for c in clusters]
        if not clusters:
            record["decision"] = "no_clusters"
            return self._finish(record, progress)

        spec = spec_from_clusters(clusters, run_id=base_run, scope_config=scope,
                                  baseline_version=base_commit, task_id=loop_id)
        candidate = self.versions.new_candidate(parent=parent, task={
            "loop_id": loop_id, "round": round_no, "source_run": base_run, "clusters": record["clusters"]})
        budget = int((scope.get("limits") or {}).get("max_model_input_bytes", 48_000))
        evidence = compact_evidence(clusters, summary, budget)
        attempt = self._propose(candidate["candidate_id"], loop_id, round_no, spec, clusters,
                                evidence, scope, base_commit, record, progress)
        if attempt is None:
            self.versions.update_candidate(candidate["candidate_id"], state="failed", reason="未产生合规修改")
            record["reason"] = "未产生通过守卫和自动测试的修改"
            return self._finish(record, progress)
        commit, diff, changed, proposal = attempt
        record.update(hypothesis=proposal.get("hypothesis", ""), changed_paths=changed,
                      diff_path=str(self._write_diff(loop_id, round_no, diff)),
                      optimizer=proposal.get("optimizer") or {})
        version_id = self.versions.register_candidate_version(candidate["candidate_id"], commit,
                                                              proposal.get("hypothesis", ""))
        record.update(candidate_id=candidate["candidate_id"], candidate_version=version_id)

        cand_run = self._run(dataset, version_id, cases, f"rsi {loop_id} r{round_no} 候选")
        _, cand_verdicts = pass_counts(self.manager.get_run(cand_run)["rows"])
        result = compare(base_verdicts, cand_verdicts)
        base_pass, cand_pass = result["base_pass"], result["candidate_pass"]
        target_ids = {cid for cluster in clusters for cid in (cluster.get("failed_case_ids") or [])}
        fixed_targets = [cid for cid in result["fixed"] if cid in target_ids]
        gate_checks = [
            {"gate": "目标问题簇至少修复一条", "passed": bool(fixed_targets),
             "detail": f"目标 {len(target_ids)} 条，修复 {len(fixed_targets)} 条", "cases": fixed_targets[:50]},
            {"gate": "同批样本没有退化", "passed": not result["regressed"],
             "detail": f"退化 {len(result['regressed'])} 条", "cases": result["regressed"][:50]},
        ]
        record.update(candidate_run=cand_run, candidate_pass=cand_pass, compared=len(result["shared"]),
                      excluded=result["excluded"], fixed=result["fixed"], regressed=result["regressed"],
                      fixed_targets=fixed_targets)
        progress(f"候选：{cand_pass}/{len(result['shared'])} 通过（修复 {len(result['fixed'])}，"
                 f"目标簇修复 {len(fixed_targets)}，退化 {len(result['regressed'])}，"
                 f"排除 {len(result['excluded'])} 条无有效判定）")
        if not result["shared"]:
            self.versions.update_candidate(candidate["candidate_id"], state="failed", reason="两边都没有有效判定")
            record.update(decision="no_data", reason="两边都没有有效判定（模型调用持续失败）")
            return self._finish(record, progress)

        improved = cand_pass > base_pass and bool(fixed_targets) and not result["regressed"]
        if improved:
            self.versions.update_candidate(
                candidate["candidate_id"], state="evaluated", commit=commit, version_id=version_id,
                gate={"experimental_ok": True, "release_ok": False, "checks": gate_checks})
            self.versions.decide(candidate["candidate_id"], action="update", mode="experimental",
                                 evaluated_commit=commit,
                                 reason=f"{base_pass}→{cand_pass}，目标簇修复 {len(fixed_targets)}")
            git(self.repo, "update-ref", f"refs/heads/{branch}", commit)
            record.update(decision="committed", commit=commit, base_pass=base_pass)
            progress(f"提升 {base_pass}→{cand_pass}（目标簇修复 {len(fixed_targets)}），"
                     f"已提交到 {branch}：{commit[:10]}")
        else:
            if result["regressed"]:
                reason = f"弄坏了原本通过的样本：{', '.join(result['regressed'][:5])}"
            elif not fixed_targets:
                reason = "通过数变化不来自目标问题簇"
            else:
                reason = f"通过数没有增加（{base_pass}→{cand_pass}）"
            self.versions.update_candidate(candidate["candidate_id"], state="evaluated", commit=commit,
                                           version_id=version_id,
                                           gate={"experimental_ok": False, "release_ok": False,
                                                 "checks": gate_checks})
            self.versions.decide(candidate["candidate_id"], action="discard", reason=reason[:300])
            record["reason"] = reason
            progress(f"不提交：{reason}")
        return self._finish(record, progress)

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

    def _propose(self, candidate_id: str, loop_id: str, round_no: int, spec: OptimizationSpec,
                 clusters: list[dict], evidence: dict, scope: dict, base_commit: str,
                 record: dict, progress: Callable[[str], None]) -> tuple[str, str, list[str], dict] | None:
        limits = scope.get("limits") or {}
        deadline = time.monotonic() + float(limits.get("max_wall_s", 3600))
        feedback: dict = {}
        for attempt in range(1, int(limits.get("max_iterations", 3)) + 1):
            if time.monotonic() >= deadline:
                record["reason"] = "生成阶段超时"
                return None
            workspace = CandidateWorkspace(self.repo, base_commit, f"{candidate_id[2:]}-a{attempt}",
                                           iteration=f"r{round_no}x{loop_id}")
            try:
                root = workspace.create()
                backend = self.backend_factory()
                progress(f"第 {attempt} 次尝试：tclaude（HY4）在 {root.name} 里改代码")
                timeout = float(limits.get("model_call_timeout_s", 1800))
                log = self.root / f"{loop_id}-r{round_no}-a{attempt}.tclaude.log"
                coro = backend.apply(spec, root, evidence=evidence | feedback,
                                     files=context_files(root, clusters), log=log)

                async def bounded(call=coro, limit=timeout):
                    async with asyncio.timeout(limit):
                        return await call

                try:
                    run = asyncio.run(bounded())
                except TimeoutError:
                    errors = [f"tclaude 单次修改超过 {int(timeout)} 秒，已中止"]
                    record.setdefault("attempts", []).append({"attempt": attempt, "ok": False,
                                                              "errors": errors, "changed_paths": []})
                    feedback = {"previous_rejection": errors}
                    continue
                proposal = dict(backend.last)
                changed = workspace.changed_paths()
                diff = workspace.diff() if changed else ""
                guard = check_diff(diff, changed, scope)
                record.setdefault("attempts", []).append({
                    "attempt": attempt, "ok": run.ok, "changed_paths": changed,
                    "guard": guard.as_dict(), "hypothesis": proposal.get("hypothesis", ""),
                    "optimizer": proposal.get("usage") or {},
                    "errors": proposal.get("errors") or ([run.summary] if run.summary else [])})
                if not (run.ok and changed and not guard.blocked):
                    feedback = {"previous_rejection": (proposal.get("errors") or []) + guard.hard + guard.scope}
                    continue
                tests = self.checks(root)
                record["tests"] = tests
                if not tests or not all(t.get("ok") for t in tests.values()):
                    feedback = {"previous_rejection": ["自动测试未通过"]}
                    continue
                commit = workspace.commit(f"rsi {loop_id} r{round_no}: {proposal.get('hypothesis', '')[:60]}")
                return commit, diff, changed, proposal
            finally:
                if workspace.path.exists():
                    workspace.discard()
        return None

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
