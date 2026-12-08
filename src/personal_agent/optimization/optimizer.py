"""Optimizer loop (P3): Verifier summary → spec → isolated worktree → tclaude (HY4) edits → guards →
automated tests → targeted + full training regression → gate → change report → user decision.

Nothing here switches a version: the result is a *candidate* waiting in the testbench. Only
optimizer-visible material (training / user samples) is used; acceptance summaries are refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

from personal_agent.contracts.optimization import (
    GateStatus,
    OptimizationSpec,
    PatchEvaluation,
    ReviewStatus,
)
from personal_agent.evaluation import candidate_gate
from personal_agent.evaluation.gitops import git
from personal_agent.evaluation.testbench.dataset import preferred_dataset
from personal_agent.evaluation.testbench.models import TRANSIENT, ModelUnavailable
from personal_agent.evaluation.testbench.runner import RunConfig, RunManager
from personal_agent.evaluation.versions import VersionCenter
from personal_agent.optimization.backends.base import CodingBackend
from personal_agent.optimization.backends.tclaude import TClaudeBackend
from personal_agent.optimization.guards import check_diff
from personal_agent.optimization.report import consistency, file_changes, flowcharts, summary_text
from personal_agent.optimization.spec_builder import (
    context_files,
    evidence_pack,
    spec_from_clusters,
)
from personal_agent.optimization.triage import full_training_clusters, select_clusters
from personal_agent.optimization.workspace import CandidateWorkspace

TASK_ID = re.compile(r"^t-[a-z0-9]{8}$")
TEST_SUITES = {
    "unit": ["tests/unit"],
    "regression": ["tests/regression"],
    "integration": ["tests/integration"],
}
TEST_TIMEOUT_S = 1800
RUN_TIMEOUT_S = 6 * 3600


class ProposalError(RuntimeError):
    """This problem cluster produced no usable patch (model budget, transport or invalid output)."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def scrubbed_env(code_root: Path) -> dict[str, str]:
    """Tests in a candidate worktree never see model keys or the real health store."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("TOKENLINK", "HEALTH_", "PA_HELDOUT", "OPENAI", "ANTHROPIC"))}
    env["PYTHONPATH"] = str(code_root / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PA_MODEL_LOG"] = "0"
    return env


def run_checks(code_root: Path) -> dict:
    results: dict[str, dict] = {}
    for name, paths in TEST_SUITES.items():
        existing = [p for p in paths if (code_root / p).exists()]
        if not existing:
            continue
        cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-m", "not live",
               *existing]
        results[name] = _run(cmd, code_root)
    lint = shutil.which("lint-imports", path=str(Path(sys.executable).parent))
    if lint:
        results["import_linter"] = _run([lint, "--no-cache"], code_root)
    return results


def _run(cmd: list[str], cwd: Path) -> dict:
    started = time.perf_counter()
    try:
        out = subprocess.run(
            cmd, cwd=str(cwd), env=scrubbed_env(cwd), capture_output=True, text=True,
            timeout=TEST_TIMEOUT_S, check=False,
        )
        tail = (out.stdout or "")[-1500:] + (out.stderr or "")[-500:]
        ok = out.returncode == 0
    except subprocess.TimeoutExpired:
        ok, tail = False, "超时"
    return {"ok": ok, "seconds": round(time.perf_counter() - started, 1), "tail": tail}


class OptimizerService:
    """Owns optimization tasks; one at a time (budgets are per task)."""

    def __init__(
        self,
        repo: Path,
        manager: RunManager,
        versions: VersionCenter,
        *,
        backend_factory: Callable[[], CodingBackend] | None = TClaudeBackend,
        checks: Callable[[Path], dict] = run_checks,
        user_batch_loader: Callable[[str], dict] | None = None,
        review_loader: Callable[[str], dict] | None = None,
        review_replay: Callable[[str, str], list[dict]] | None = None,
        default_dataset: str | None = None,
    ) -> None:
        self.repo = repo
        self.manager = manager
        self.versions = versions
        self.backend_factory = backend_factory
        self.checks = checks
        self.user_batch_loader = user_batch_loader
        self.review_loader = review_loader
        # (review_id, version_id) -> judged rows: the same conversations re-run on one version.
        self.review_replay = review_replay
        self.default_dataset = default_dataset
        self.root = repo / "artifacts" / "testbench" / "optimizer"
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.running: str | None = None

    # ------------------------------------------------------------------ persistence
    def _path(self, task_id: str) -> Path:
        if not TASK_ID.match(task_id or ""):
            raise ValueError("非法任务ID")
        return self.root / f"{task_id}.json"

    def save(self, task: dict) -> None:
        path = self._path(task["task_id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(task, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        tmp.replace(path)

    def get(self, task_id: str) -> dict:
        path = self._path(task_id)
        if not path.is_file():
            raise ValueError("任务不存在")
        task = json.loads(path.read_text(encoding="utf-8"))
        if task.get("state") in {"queued", "running"} and self.running != task_id:
            task["state"] = "interrupted"
        return task

    def list(self) -> list[dict]:
        out = []
        for path in sorted(self.root.glob("t-*.json"), reverse=True):
            try:
                task = self.get(path.stem)
            except (ValueError, OSError):
                continue
            out.append({k: task.get(k) for k in ("task_id", "state", "stage", "created_at", "source_run",
                                                  "parent_version", "candidate_id", "summary_title")})
        return out

    # ------------------------------------------------------------------ start
    def preview(self, body: dict) -> dict:
        """Exactly what ``start`` would send to tclaude, without creating a task."""
        task, _spec, clusters, evidence, _scope = self._prepare(body, task_id="t-preview0")
        return {
            "summary_title": task["summary_title"], "human_review": task["human_review"],
            "source": task["source"], "clusters": [
                {k: c[k] for k in ("cluster_id", "module_label", "dimension", "ability", "count", "severity")}
                for c in clusters],
            "spec": task["spec"], "evidence": evidence,
        }

    def start(self, body: dict) -> dict:
        if self.backend_factory is None:
            raise ValueError("Optimizer 不可用：找不到 tclaude（需要已登录的 tclaude，模型固定 HY4）")
        task_id = f"t-{secrets.token_hex(4)}"
        task, spec, clusters, evidence, scope = self._prepare(body, task_id=task_id)
        with self._lock:
            if self.running:
                raise ValueError(f"已有优化任务在执行：{self.running}")
            self.running = task_id
            try:
                self.save(task)
                threading.Thread(
                    target=lambda: self._guarded(task, spec, clusters, evidence, scope),
                    name=f"optimizer-{task_id}", daemon=True,
                ).start()
            except Exception:
                self.running = None
                raise
        return {"task_id": task_id}

    def _prepare(self, body: dict, *, task_id: str):
        """Resolve the summary, pick clusters, and build the task, spec and evidence pack."""
        # A human-reviewed set of real conversations (admin page): the reviewer already picked the
        # clusters and goals, and no regression runs, so no dataset is needed.
        review_id = str(body.get("review_id") or "")
        batch_id = review_id or str(body.get("user_batch") or "")
        if batch_id:
            loader = self.review_loader if review_id else self.user_batch_loader
            if loader is None:
                raise ValueError("人工审定不可用" if review_id else "用户样本 batch 不可用")
            round_summary = loader(batch_id)
            run_id = ""
            dataset = str(body.get("dataset") or self.default_dataset or preferred_dataset(self.repo) or "")
            if not dataset and not review_id:
                raise ValueError("没有已审计冻结的数据集，无法做完整训练回归")
            agent = "steward"
        else:
            run_id = str(body.get("run_id") or "")
            report = self.manager.verifier_summary(run_id, persist=False)
            round_summary = report["round"]
            batch_issues = [issue | {"batch_id": b["batch_id"]} for b in report["batches"]
                            for issue in (b.get("narrative") or {}).get("issues", [])]
            if batch_issues:
                narrative = round_summary.get("narrative") or {}
                round_summary["narrative"] = narrative | {"issues": narrative.get("issues", []) + batch_issues}
            manifest = self.manager.run_manifest(run_id)
            dataset = manifest["config"]["dataset"]
            agent = manifest["config"].get("agent", "steward")
        if not round_summary.get("optimizer_visible"):
            raise ValueError("验收运行的结果不能交给 Optimizer（仅训练集与用户样本）")
        if not round_summary.get("complete") or (round_summary.get("coverage") or {}).get("uncovered"):
            raise ValueError("本轮未完整执行、仍有待补充样本或失败未归因，不能提交优化")
        full_plan = not batch_id and not any(key in body for key in ("clusters", "max_clusters"))
        if full_plan:
            cfg = manifest["config"]
            if (cfg.get("split") != "train" or any(cfg.get(k) for k in ("limit", "case_ids", "case_types", "abilities"))
                    or manifest.get("unsupported_skipped", 0)):
                raise ValueError("全轮优化需要未筛选、完整执行的训练集；不能使用抽样或定向回归结果")
            clusters = full_training_clusters(round_summary)
        elif review_id:
            clusters = select_clusters(round_summary, max_clusters=len(round_summary["clusters"]) or 1)
        else:
            clusters = select_clusters(round_summary, max_clusters=int(body.get("max_clusters", 1)),
                                       wanted=body.get("clusters"))
        if not clusters:
            raise ValueError("没有可交给 Optimizer 的问题簇（基础设施/数据/判分不确定已转人工）")
        parent = str(body.get("parent_version") or self.versions.default_version(
            "experimental" if body.get("from_experimental") else "approved"))
        baseline = self.versions.version(parent)["commit"]
        scope = yaml.safe_load((self.repo / "configs" / "optimization_scope.yaml").read_text(encoding="utf-8"))
        source_ref = run_id or (f"review:{review_id}" if review_id else f"user:{batch_id}")
        spec = spec_from_clusters(clusters, run_id=source_ref, scope_config=scope,
                                  baseline_version=baseline, task_id=task_id)
        if review_id and round_summary.get("problem_statement"):
            # The reviewer's own wording wins over the generated one-liner.
            spec = spec.model_copy(update={"problem_statement": str(round_summary["problem_statement"])[:2000]})
        task = {
            "task_id": task_id,
            "state": "queued",
            "stage": "queued",
            "created_at": now_iso(),
            "source_run": run_id,
            "user_batch": batch_id or None,
            "review_id": review_id or None,
            # Human review verifies by reading the diff, not by running regressions.
            "human_review": bool(review_id),
            "source": round_summary.get("source"),
            "dataset": dataset,
            "agent": agent,
            "parent_version": parent,
            "summary_title": f"人工审定 · {len(clusters)} 个问题簇" if review_id else
                             f"全轮优化 · {len(clusters)} 个问题簇" if full_plan else
                             clusters[0]["module_label"] + " / " + clusters[0]["dimension"],
            "clusters": [c["cluster_id"] for c in clusters],
            "target_cases": [] if batch_id or full_plan else sorted({cid for c in clusters for cid in c["failed_case_ids"]}),
            "source_config": {} if batch_id else manifest["config"],
            "spec": spec.model_dump(),
            "full_regression": False if review_id else (
                full_plan or bool(body.get("full_regression", True)) or bool(batch_id)),
            "full_plan": full_plan,
            "plan": [
                {k: c[k] for k in ("cluster_id", "module_label", "dimension", "ability", "batch_ids")}
                | {"target_count": len(c["failed_case_ids"]), "state": "pending"} for c in clusters
            ] if full_plan else [],
            "plan_batches": len(report["batches"]) if full_plan else 0,
            "review_only_count": len(round_summary["clusters"]) - len(clusters) if full_plan else 0,
            "attempts": [],
            "log": [],
        }
        evidence = evidence_pack(clusters, round_summary)
        if review_id and body.get("feedback"):
            # A rejected candidate retried with the reviewer's own words.
            evidence["reviewer_feedback"] = str(body["feedback"])[:4000]
        return task, spec, clusters, evidence, scope

    def _guarded(self, task, spec, clusters, evidence, scope) -> None:
        try:
            self._execute(task, spec, clusters, evidence, scope)
        except Exception as exc:  # noqa: BLE001 - surface in UI, never crash the server
            task["state"] = "error"
            task["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            if task.get("candidate_id"):
                self.versions.update_candidate(task["candidate_id"], state="failed", reason=task["error"])
            self.save(task)
        finally:
            with self._lock:
                self.running = None

    def _stage(self, task: dict, stage: str, message: str = "") -> None:
        task["stage"] = stage
        task["state"] = "running"
        task["log"].append({"at": now_iso(), "stage": stage, "message": message[:300]})
        self.save(task)

    async def _propose(self, task, backend, spec, root, evidence, files, limits, deadline):
        cap = int(limits.get("max_model_input_bytes", 48_000))
        for call in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or task["model_calls"] >= int(limits.get("max_model_calls", 12)):
                raise ProposalError("Optimizer 调用次数或生成时间预算已耗尽")
            if call:
                self._stage(task, "patch", "tclaude 出现瞬时故障，还原工作区后重试一次")
                await asyncio.sleep(min(2, remaining / 2))
            error = None
            try:
                timeout = min(float(limits.get("model_call_timeout_s", 120)), deadline - time.monotonic())
                async with asyncio.timeout(timeout):
                    return await backend.apply(spec, root, evidence=evidence, files=files, max_input_bytes=cap)
            except (TimeoutError, httpx.TransportError, ModelUnavailable) as exc:
                error = type(exc).__name__
                transient = not isinstance(exc, ModelUnavailable) or TRANSIENT.search(str(exc))
                if call or not transient:
                    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                        raise ProposalError("tclaude（HY4）生成修改超时；没有应用变更，可检查模型服务后重新提交") from None
                    raise ProposalError(f"tclaude（HY4）生成修改失败（{error}）；没有应用变更") from None
            finally:
                meta = {k: backend.last.get(k) for k in ("request_bytes", "seconds", "model_called")}
                task["model_calls"] += int(bool(meta["model_called"]))
                task["model_requests"].append(meta | {"error": error})
                self.save(task)
        raise ProposalError("tclaude 未返回修改")

    def _generate(self, task, spec, clusters, evidence, scope, backend, checkpoint, deadline, *, index=None,
                  original=None, combined_scope=None):
        limits = scope.get("limits") or {}
        max_attempts = int(limits.get("max_iterations", 3))
        feedback: dict = {}
        reason = "未产生合规修改"
        for attempt in range(1, max_attempts + 1):
            if time.monotonic() >= deadline or task["model_calls"] >= int(limits.get("max_model_calls", 12)):
                break
            suffix = f"-p{index}-a{attempt}" if index is not None else f"-a{attempt}"
            workspace = CandidateWorkspace(self.repo, checkpoint, f"{task['candidate_id'][2:]}{suffix}",
                                           iteration=task["task_id"][2:])
            try:
                self._stage(task, "workspace", f"第 {attempt} 次尝试：创建隔离工作区")
                root = workspace.create(detached=index is not None)
                files = context_files(root, clusters)
                self._stage(task, "patch", "tclaude（HY4）根据证据修改代码" if not feedback else "tclaude（HY4）根据上次拒绝原因修正修改")
                run = asyncio.run(self._propose(task, backend, spec, root, evidence | feedback, files, limits, deadline))
                proposal = dict(backend.last)
                changed = workspace.changed_paths()
                diff = workspace.diff() if changed else ""
                guard = check_diff(diff, changed, scope)
                if len(diff.encode()) > int(limits.get("max_patch_bytes", 200000)):
                    guard.hard.append("补丁过大")
                if original and changed and not guard.blocked:
                    combined = git(root, "diff", "--cached", "--no-color", "--no-ext-diff", original)
                    paths = git(root, "diff", "--cached", "--name-only", "-z", original).strip("\0").split("\0")
                    net_guard = check_diff(combined, [p for p in paths if p], combined_scope)
                    if len(combined.encode()) > int(combined_scope["limits"]["max_patch_bytes"]):
                        net_guard.hard.append("全轮累计补丁超过预算")
                    guard.hard.extend(net_guard.hard)
                    guard.scope.extend(net_guard.scope)
                task["attempts"].append({"attempt": attempt, "plan_index": index, "ok": run.ok,
                                         "context_files": proposal.get("files", []), "proposal": proposal,
                                         "changed_paths": changed, "guard": guard.as_dict()})
                self.save(task)
                if run.ok and changed and not guard.blocked:
                    commit = workspace.commit(f"rsi {task['task_id']}: {proposal.get('hypothesis', '')[:60]}")
                    return (commit, diff, changed, guard, proposal), ""
                reasons = (proposal.get("errors") or []) + guard.hard + guard.scope
                reason = "；".join(reasons[:3]) or "未生成有效修改"
                if not proposal.get("model_called"):
                    break
                feedback = {"previous_rejection": [str(x)[:200] for x in (reasons or [reason])[:8]]}
            finally:
                if workspace.path.exists():
                    workspace.discard()
        return None, reason

    def _generate_full_plan(self, task, clusters, summary, scope, backend, parent_commit):
        limits = scope.get("limits") or {}
        deadline = time.monotonic() + float(limits.get("full_plan_wall_s", 43200))
        combined_scope = scope | {"limits": limits | {
            "max_changed_files": int(limits.get("full_plan_max_changed_files", 40)),
            "max_patch_bytes": int(limits.get("full_plan_max_patch_bytes", 800000)),
        }}
        checkpoint = parent_commit
        claimed = []
        memory = []
        model_errors = []
        for index, (item, cluster) in enumerate(zip(task["plan"], clusters, strict=True), start=1):
            if time.monotonic() >= deadline:
                for remaining in task["plan"][index - 1:]:
                    remaining.update(state="not_attempted", reason="达到全轮生成时间预算")
                break
            item["state"] = "generating"
            self._stage(task, "plan", f"处理问题簇 {index}/{len(clusters)}：{item['module_label']} / {item['dimension']} / {item['ability']}")
            spec = spec_from_clusters([cluster], run_id=task["source_run"], scope_config=scope,
                                      baseline_version=checkpoint, task_id=task["task_id"])
            local_scope = scope | {"limits": limits | {
                "max_model_calls": task["model_calls"] + int(limits.get("max_model_calls", 12)),
            }}
            try:
                result, reason = self._generate(task, spec, [cluster], evidence_pack([cluster], summary),
                                                local_scope, backend, checkpoint, deadline, index=index,
                                                original=parent_commit, combined_scope=combined_scope)
            except ProposalError as exc:
                result, reason = None, str(exc)
                model_errors.append(reason)
            if result is None:
                item.update(state="no_patch", reason=reason[:300])
            else:
                checkpoint, _, paths, _, proposal = result
                item.update(state="proposed", changed_paths=paths)
                claimed.extend(proposal.get("claimed_edits") or [])
                if proposal.get("memory_policy_change"):
                    memory.append(proposal["memory_policy_change"])
            self.save(task)
        if checkpoint == parent_commit:
            if model_errors:
                task["state"] = "error"
                task["error"] = model_errors[0]
            return None
        diff = git(self.repo, "diff", "--no-color", "--no-ext-diff", parent_commit, checkpoint)
        changed = [p for p in git(self.repo, "diff", "--name-only", "-z", parent_commit, checkpoint).split("\0") if p]
        if not changed:
            return None
        guard = check_diff(diff, changed, combined_scope)
        if len(diff.encode()) > combined_scope["limits"]["max_patch_bytes"]:
            guard.hard.append("全轮累计补丁超过预算")
        if guard.blocked:
            return None
        proposal = {"hypothesis": f"按全轮清单逐簇生成：{sum(i['state'] == 'proposed' for i in task['plan'])}/{len(clusters)} 簇有修改",
                    "claimed_edits": claimed, "memory_policy_change": "；".join(memory)[:600]}
        return checkpoint, diff, changed, guard, proposal

    def _execute(self, task, spec: OptimizationSpec, clusters, evidence, scope) -> None:
        limits = scope.get("limits") or {}
        parent_commit = spec.baseline_version
        backend = self.backend_factory()
        candidate = self.versions.new_candidate(parent=task["parent_version"], task={
            "task_id": task["task_id"], "source_run": task["source_run"], "clusters": task["clusters"]})
        task.update(candidate_id=candidate["candidate_id"], model_calls=0, model_requests=[],
                    regression_timeout_s=float(limits.get("regression_timeout_s", RUN_TIMEOUT_S)))
        if task["full_plan"]:
            self._stage(task, "plan", f"按 {task['plan_batches']} 批的全轮清单处理 {len(clusters)} 个问题簇")
            accepted = self._generate_full_plan(task, clusters, evidence, scope, backend, parent_commit)
        else:
            self._stage(task, "plan", f"从批次诊断选出 {len(clusters)} 个问题簇，确定目标与修改范围")
            deadline = time.monotonic() + float(limits.get("max_wall_s", 3600))
            try:
                accepted, reason = self._generate(task, spec, clusters, evidence, scope, backend, parent_commit, deadline)
            except ProposalError as exc:
                accepted, reason = None, str(exc)
                task["state"] = "error"
            if accepted is None:
                task["error"] = reason
        if accepted is None:
            self.versions.update_candidate(task["candidate_id"], state="failed",
                                           reason="未产生合规修改")
            task["state"] = task["state"] if task.get("state") == "error" else "no_candidate"
            task["stage"] = "done"
            self.save(task)
            return
        commit, diff, changed, guard, proposal = accepted
        version_id = self.versions.register_candidate_version(
            task["candidate_id"], commit, proposal.get("hypothesis", ""))
        (self.root / f"{task['task_id']}.diff").write_text(diff, encoding="utf-8")
        task["candidate_version"] = version_id
        self.versions.update_candidate(task["candidate_id"], state="evaluating", version_id=version_id)

        self._stage(task, "tests", "自动测试（unit / regression / integration / import-linter）")
        code_root = self.versions.code_root(version_id)
        tests = self.checks(code_root)
        task["tests"] = tests
        self.save(task)

        evaluation: dict = {"tests": tests}
        targeted = None
        cand_full = base_full = None
        replay = None
        if task.get("human_review"):
            # No dataset regression here. The baseline is the reviewed conversations themselves,
            # replayed on the parent and on the candidate so fixed / regressed can be compared.
            if tests and all(t.get("ok") for t in tests.values()) and self.review_replay is not None:
                self._stage(task, "targeted", "在父版本与候选版本上重放本次审定的对话，建立对比基线")
                try:
                    base_replay = self.review_replay(task["review_id"], task["parent_version"])
                    cand_replay = self.review_replay(task["review_id"], version_id)
                    replay = candidate_gate.targeted_result(base_replay, cand_replay)
                    replay.update(planned=len(base_replay), parent_version=task["parent_version"],
                                  candidate_version=version_id,
                                  baseline_rows=base_replay, candidate_rows=cand_replay)
                except Exception as exc:  # noqa: BLE001 - a failed replay must not lose the candidate
                    replay = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
                evaluation["replay"] = replay
                task["replay"] = replay
                self.save(task)
            else:
                task["log"].append({"at": now_iso(), "stage": "tests",
                                    "message": "人工审定模式：自动测试未通过或无重放通道，未建立对比基线"})
                self.save(task)
        if tests and all(t.get("ok") for t in tests.values()) and not task.get("human_review"):
            proceed = True
            if task["target_cases"]:
                self._stage(task, "targeted", "用同样样本验证父版能复现、候选能修复")
                cases = task["target_cases"]
                parent_run = self._run(task, task["parent_version"], case_ids=cases, label="定向回归·父版本")
                targeted_run = self._run(task, version_id, case_ids=cases, label="定向回归·候选")
                base_rows = self.manager.get_run(parent_run)["rows"]
                targeted = candidate_gate.targeted_result(base_rows, self.manager.get_run(targeted_run)["rows"])
                targeted.update(run_id=targeted_run, baseline_run=parent_run, planned=len(cases))
                evaluation["targeted"] = targeted
                task["targeted"] = targeted
                self.save(task)
                proceed = (bool(targeted["fixed"]) and targeted["cases"] == len(cases)
                           and not targeted["regressed"] and not targeted["unusable"])
            if task["full_regression"] and proceed:
                self._stage(task, "full_train", "完整训练回归（候选与父版本）")
                cand_full = self._run(task, version_id, case_ids=[], label="完整训练回归·候选")
                base_full = self._baseline_full(task, cand_full)
                evaluation["full_train"] = {"candidate_run": cand_full, "baseline_run": base_full}
        cand_rows = self.manager.get_run(cand_full)["rows"] if cand_full else (
            self.manager.get_run(targeted["run_id"])["rows"] if targeted else [])
        if base_full:
            base_rows = self.manager.get_run(base_full)["rows"]
        elif targeted:
            base_rows = self.manager.get_run(targeted["baseline_run"])["rows"]
        elif replay and not replay.get("error"):
            # Human review compares the replayed conversations, not a dataset run.
            base_rows = replay.get("baseline_rows") or []
            cand_rows = replay.get("candidate_rows") or []
        else:
            base_rows = []
        cand_summary = self.manager.get_run(cand_full)["summary"] if cand_full else {"planned": 0, "done": 0}
        if task["full_plan"]:
            after = {r["case_id"]: r["verdict"] for r in cand_rows}
            before = {r["case_id"]: r["verdict"] for r in base_rows}
            for item, cluster in zip(task["plan"], clusters, strict=True):
                ids = sorted(set(cluster["failed_case_ids"]))
                fixed = sum(1 for cid in ids if before.get(cid) == "fail" and after.get(cid) == "pass")
                left = sum(1 for cid in ids if after.get(cid) != "pass")
                item.update(target_count=len(ids), fixed=fixed, still_failing=left,
                            state="fixed" if ids and not left else "partially_fixed" if fixed else "unresolved")
            self.save(task)
        gate = candidate_gate.evaluate(
            guard=guard.as_dict(), tests=tests, baseline_rows=base_rows, candidate_rows=cand_rows,
            candidate_summary=cand_summary, config=candidate_gate.load_gate_config(self.repo),
            human_review=bool(task.get("human_review")),
        )
        changes = file_changes(diff)
        report = {
            "changes": changes,
            "consistency": consistency(proposal.get("claimed_edits") or [], changed),
            "flowcharts": flowcharts(changes, proposal.get("memory_policy_change", "")),
            "summary": summary_text(changes, evaluation, proposal),
            "proposal": {k: proposal.get(k) for k in ("hypothesis", "expected_effect", "risks",
                                                       "memory_policy_change", "errors")},
        }
        if not report["consistency"]["consistent"]:
            gate["experimental_ok"] = False
            gate["release_ok"] = False
            gate["checks"].append({"gate": "修改清单与实际 diff 一致", "passed": False, "level": "experimental",
                                   "detail": "存在未声明的修改", "cases": []})
        evaluation_model = PatchEvaluation(
            candidate_id=task["candidate_id"], candidate_version=commit, baseline_version=task["parent_version"],
            changed_paths=changed, scope_violations=guard.scope, test_results=tests,
            baseline_comparison={"targeted": targeted, "gate": gate},
            gate_status=GateStatus.PASSED if gate["experimental_ok"] else GateStatus.FAILED,
            review_status=ReviewStatus.PENDING,
            artifact_refs=[f"artifacts/testbench/optimizer/{task['task_id']}.diff"],
        )
        self.versions.update_candidate(
            task["candidate_id"], state="evaluated", gate=gate, report=report,
            evaluation=evaluation_model.model_dump(mode="json"), commit=commit,
            task_id=task["task_id"], notified=False,
        )
        task.update({"state": "evaluated", "stage": "awaiting_user", "gate": gate, "report": report,
                     "evaluation": evaluation})
        self.save(task)

    def _run_config(self, task: dict, version_id: str, *, case_ids: list[str], label: str, split="train") -> RunConfig:
        source = task.get("source_config") or {}
        return RunConfig(
            dataset=task["dataset"], agent=task.get("agent", "steward"),
            phase=source.get("phase", "train"),
            version_id=version_id, split=split, case_ids=case_ids,
            concurrency=source.get("concurrency", 4), judge_concurrency=source.get("judge_concurrency", 2), judge=True,
            thinking_enabled=source.get("thinking_enabled", True), confirm_policy=source.get("confirm_policy", "auto"),
            media_mode=source.get("media_mode", "simulated"), label=f"{task['task_id']} {label}",
            origin="optimizer",
        )

    def _wait_for_run(self, task: dict, run_id: str) -> None:
        try:
            self.manager.wait(run_id, task.get("regression_timeout_s", RUN_TIMEOUT_S))
        except TimeoutError:
            self.manager.cancel(run_id)
            raise TimeoutError(f"回归运行 {run_id} 超时，已请求停止；结果未用于门禁") from None
        manifest = self.manager.run_manifest(run_id)
        if manifest.get("state") != "done" or manifest.get("unsupported_skipped", 0):
            raise ValueError(f"回归运行 {run_id} 未完整结束或有不支持的用例，结果未用于门禁")

    def _run(self, task: dict, version_id: str, *, case_ids: list[str], label: str) -> str:
        run_id = self.manager.start(self._run_config(task, version_id, case_ids=case_ids, label=label))
        self._stage(task, task["stage"], f"{label}：{run_id}")
        self._wait_for_run(task, run_id)
        return run_id

    def _baseline_full(self, task: dict, cand_run: str) -> str:
        candidate = self.manager.run_manifest(cand_run)
        match_fields = ("dataset", "agent", "phase", "split", "judge", "thinking_enabled", "media_mode",
                        "confirm_policy", "case_ids", "case_types", "abilities", "limit")
        hashes = ("sha256",)
        version_fields = ("verifier_version", "episode_verifier_version", "judge_prompt_version")
        for item in self.manager.list_runs():
            if (item["state"], item.get("source"), item.get("dataset"), (item.get("version") or {}).get("version_id")) != (
                "done", "train", task["dataset"], task["parent_version"]
            ):
                continue
            base = self.manager.run_manifest(item["run_id"])
            if (all(base["config"].get(k) == candidate["config"].get(k) for k in match_fields)
                    and all(base["dataset_check"].get(k) == candidate["dataset_check"].get(k) for k in hashes)
                    and all(base["version"].get(k) == candidate["version"].get(k) for k in version_fields)
                    and base.get("models") == candidate.get("models")
                    and base.get("planned") == candidate.get("planned")):
                return item["run_id"]
        return self._run(task, task["parent_version"], case_ids=[], label="完整训练回归·父版本")

    # ------------------------------------------------------------------ release
    def nominate_release(self, candidate_id: str) -> dict:
        """Run the full acceptance set on the candidate; only aggregate counts reach the gate."""
        with self._lock:
            candidate = self.versions.candidate(candidate_id)
            if candidate.get("state") != "evaluated":
                raise ValueError("候选尚未完成训练评测")
            if not (candidate.get("gate") or {}).get("experimental_ok"):
                raise ValueError("候选未通过训练门禁，不能申请正式验收")
            prior = candidate.get("acceptance_run")
            if prior and not candidate.get("acceptance_error"):
                return {"acceptance_run": prior}
            task = self.get(candidate["task_id"])
            config = self._run_config(task, candidate["version_id"], case_ids=[], label="独立验收", split="test")
            run_id = self.manager.start(config)
            self.versions.update_candidate(candidate_id, acceptance_run=run_id, acceptance_error=None)

        def finish() -> None:
            try:
                self._wait_for_run(task, run_id)
            except (TimeoutError, ValueError) as exc:
                self.versions.update_candidate(candidate_id, acceptance_error=str(exc), notified=False)
                return
            summary = self.manager.get_run(run_id)["summary"]
            acceptance = {k: summary.get(k) for k in ("planned", "done", "verdicts")}
            task_now = self.get(candidate["task_id"])
            cand_run = (task_now.get("evaluation") or {}).get("full_train", {}).get("candidate_run")
            base_run = (task_now.get("evaluation") or {}).get("full_train", {}).get("baseline_run")
            new_gate = candidate_gate.evaluate(
                guard=task_now["attempts"][-1]["guard"], tests=task_now.get("tests") or {},
                baseline_rows=self.manager.get_run(base_run)["rows"] if base_run else [],
                candidate_rows=self.manager.get_run(cand_run)["rows"] if cand_run else [],
                candidate_summary=self.manager.get_run(cand_run)["summary"] if cand_run else {},
                acceptance_summary=acceptance, config=candidate_gate.load_gate_config(self.repo),
            )
            self.versions.update_candidate(candidate_id, gate=new_gate, acceptance_run=run_id,
                                           acceptance=acceptance, notified=False)

        threading.Thread(target=finish, daemon=True, name=f"acceptance-{candidate_id}").start()
        return {"acceptance_run": run_id}
