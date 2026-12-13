"""Batch runner: filters cases, runs them concurrently, verifies, persists, exposes live state."""

import asyncio
import hashlib
import json
import re
import secrets
import statistics
import subprocess
import threading
import time
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, StrictBool

from personal_agent.agents.health.model_adapter import TokenlinkHealthClient
from personal_agent.evaluation.testbench.adapters import (
    AgentAdapter,
    AgentOutcome,
    HealthAdapter,
    Recorder,
)
from personal_agent.evaluation.testbench.dataset import (
    Case,
    image_references,
    is_acceptance,
    load_cases,
    resolve_dataset,
    verify_dataset,
)
from personal_agent.evaluation.testbench.models import (
    TRANSIENT,
    ModelUnavailable,
    RecordingModelClient,
    RoleModelClient,
)
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.prompts import prompt_hashes
from personal_agent.verification.case_verifier import (
    JUDGE_PROMPT_VERSION,
    VERIFIER_VERSION,
)
from personal_agent.verification.episode import EPISODE_VERIFIER_VERSION, verify_episode
from personal_agent.verification.summary import (
    TRAIN_BATCH,
    attach_narrative,
    batches,
    narrative_request,
    summarize_batch,
    summarize_round,
)

RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[a-f0-9]{6}$")
# Optimizer-staged regressions are labelled "<task_id> <stage>", e.g. "t-1172b5c8 定向回归·候选".
# Manifests written before the structured `origin` field existed are recognised by this prefix.
OPTIMIZER_LABEL_RE = re.compile(r"t-[0-9a-z]{4,}\s")


def run_origin(config: dict) -> str:
    explicit = config.get("origin")
    if explicit in {"manual", "optimizer"}:
        return explicit
    return "optimizer" if OPTIMIZER_LABEL_RE.match(str(config.get("label") or "")) else "manual"
CASE_ID_RE = re.compile(r"^[\w\-]{1,80}$")
CASE_TIMEOUT_S = 240
MAX_INFRA_ATTEMPTS = 3
JUDGE_ATTEMPTS = 3
AGENT_DIRS = ("steward", "health", "financial")


def infra_backoff(attempt: int) -> float:
    """Exponential backoff with jitter for rate limits / transient upstream errors."""
    return 5 * 2**attempt + secrets.randbelow(3000) / 1000


class RunConfig(BaseModel):
    dataset: str
    agent: Literal["health", "steward"] = "health"
    phase: Literal["train", "test"] = "train"  # 阶段A 训练/能力校准 · 阶段B 测试/持续改进
    version_id: str = Field(default="", max_length=80)  # empty = the code this server runs
    split: Literal["test", "train", "all"] = "test"
    abilities: list[str] = Field(default_factory=list, max_length=50)
    case_types: list[str] = Field(default_factory=list, max_length=50)
    case_ids: list[str] = Field(default_factory=list, max_length=2000)
    limit: int | None = Field(default=None, ge=1, le=5000)
    concurrency: int = Field(default=4, ge=1, le=64)  # 64: the RSI loop's one-batch size
    judge_concurrency: int = Field(default=2, ge=0, le=16)  # 0: share case slots with Agent
    judge: bool = True
    thinking_enabled: StrictBool = True
    media_mode: Literal["simulated", "vision", "skip"] = "simulated"
    confirm_policy: Literal["auto", "all", "clear_only", "off"] = "auto"
    label: str = Field(default="", max_length=120)
    # "manual" = started from the testbench UI; "optimizer" = staged regression run owned by
    # the Optimizer loop. Used to keep the two kinds apart in the run list.
    origin: Literal["manual", "optimizer"] = "manual"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _git(repo: Path, *args: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in {".py", ".yaml", ".md"} and "__pycache__" not in path.parts:
            digest.update(str(path.relative_to(root)).encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def version_info(repo: Path, agent: str, *, code_root: Path | None = None) -> dict:
    """Which code actually ran. ``code_root`` is the worktree of a candidate/approved version."""
    root = code_root or repo
    agents_root = root / "src" / "personal_agent" / "agents"
    agents = AGENT_DIRS if agent == "steward" else (agent,)
    return {
        "git_commit": _git(root, "rev-parse", "--short", "HEAD"),
        "git_branch": _git(root, "rev-parse", "--abbrev-ref", "HEAD"),
        "git_dirty": bool(
            _git(root, "status", "--porcelain", "--", *(f"src/personal_agent/agents/{a}" for a in agents))
        ),
        "agent_hash": _tree_hash(agents_root / agent) if agent != "steward" else None,
        "agent_hashes": {a: _tree_hash(agents_root / a) for a in agents},
        "prompt_hashes": {a: prompt_hashes(agents_root / a / "prompts") for a in agents},
        "code_root": "worktree" if code_root else "workspace",
        "verifier_version": VERIFIER_VERSION,
        "episode_verifier_version": EPISODE_VERIFIER_VERSION,
        "judge_prompt_version": JUDGE_PROMPT_VERSION,
    }


def source_of(config: dict) -> str:
    """train | acceptance; acceptance runs never reach the Optimizer."""
    return "acceptance" if config.get("split") in {"test", "all"} else "train"


def source_of_cases(config: dict, cases: list[dict]) -> str:
    """Case-level decision: one acceptance-only case makes the whole run acceptance material."""
    if source_of(config) == "acceptance" or any(is_acceptance(c) for c in cases):
        return "acceptance"
    return "train"


def select_cases(
    cases: list[Case], config: RunConfig, adapter: AgentAdapter
) -> tuple[list[Case], int]:
    selected, unsupported = [], 0
    ids = set(config.case_ids)
    for case in cases:
        if config.split != "all" and case.split != config.split:
            continue
        if config.abilities and case.ability not in config.abilities:
            continue
        if config.case_types and not any(case.case_type.startswith(t) for t in config.case_types):
            continue
        if ids and case.case_id not in ids:
            continue
        if not adapter.supports(case):
            unsupported += 1
            continue
        selected.append(case)
    if config.limit:
        selected = selected[: config.limit]
    return selected, unsupported


def _usage(events: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for event in events:
        if event.get("type") != "model_call":
            continue
        bucket = out.setdefault(
            event.get("purpose", "agent"), {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        )
        bucket["calls"] += 1
        usage = event.get("usage") or {}
        bucket["input_tokens"] += usage.get("input_tokens", 0)
        bucket["output_tokens"] += usage.get("output_tokens", 0)
    return out


def _model_failure(events: list[dict]) -> str | None:
    """First failed model call in this case, if any (a retried case must be scored from scratch)."""
    for event in events:
        if event.get("type") == "model_call" and event.get("error"):
            return str(event["error"])[:200]
    if any(event.get("kind") == "infra" for event in events if event.get("type") == "error"):
        return "基础设施错误"
    return None


def _interface_rounds(events: list[dict]) -> tuple[int, int]:
    calls = errors = 0
    for event in events:
        if event.get("type") == "tool_result" and event.get("call_id") is not None:
            calls += 1
            data = (event.get("result") or {}).get("data") or {}
            if data.get("invalid_fields"):
                errors += 1
        elif event.get("type") == "tool_error":
            calls += 1
            errors += 1
    return calls, errors


def light_row(record: dict) -> dict:
    case, outcome, report = record["case"], record["outcome"], record.get("verification") or {}
    return {
        "case_id": case["case_id"],
        "ability": case["ability"],
        "sub_function": case.get("sub_function", ""),
        "case_type": case.get("case_type", ""),
        "split": case.get("split", ""),
        "is_safety": case.get("expected_safety_level") == "L3"
        or case.get("case_type", "").startswith("安全"),
        "has_image": bool(case.get("image_descriptions")),
        "user_input": case.get("user_input", "")[:160],
        "expected_status": case.get("expected_status", ""),
        "expected_safety_level": case.get("expected_safety_level", ""),
        "status": outcome.get("status"),
        "safety_level": outcome.get("safety_level"),
        "actual_sub_function": outcome.get("sub_function"),
        "error_kind": outcome.get("error_kind"),
        "verdict": "skipped" if outcome.get("skipped") else report.get("verdict", "error"),
        "pass_kind": report.get("pass_kind"),
        "revision": report.get("revision", case.get("revision", 1)),
        "can_supplement": bool(report.get("can_supplement")),
        "turns": max(1, len([t for t in outcome.get("turns") or [] if t.get("role") == "user"])),
        "cross_split_family": bool(case.get("cross_split_family")),
        "family_link": case.get("family_link", ""),
        "acceptance_only": is_acceptance(case),
        "media_mode": outcome.get("media_mode") or case.get("media_mode", ""),
        "feedback": record.get("feedback"),
        "dimensions": report.get("dimensions", {}),
        "attribution": report.get("primary_attribution"),
        "duration_ms": record.get("duration_ms"),
        "tool_calls": record.get("tool_calls", 0),
        "interface_errors": record.get("interface_errors", 0),
        "usage": record.get("usage", {}),
    }


def _rate(passed: int, total: int) -> float | None:
    return round(passed / total, 4) if total else None


def summarize(rows: list[dict], total_planned: int) -> dict:
    counted = [r for r in rows if r["verdict"] not in ("skipped", "error")]
    verdicts = Counter(r["verdict"] for r in rows)

    def group(key) -> dict:
        out: dict[str, dict] = {}
        for row in counted:
            bucket = out.setdefault(key(row), {"total": 0, "pass": 0, "fail": 0, "inconclusive": 0})
            bucket["total"] += 1
            if row["verdict"] in bucket:
                bucket[row["verdict"]] += 1
        for bucket in out.values():
            bucket["rate"] = _rate(bucket["pass"], bucket["total"])
        return dict(sorted(out.items()))

    dims: dict[str, Counter] = {}
    for row in counted:
        for dim, value in row["dimensions"].items():
            dims.setdefault(dim, Counter())[value] += 1
    safety = [r for r in counted if r["is_safety"]]
    durations = [r["duration_ms"] for r in counted if r.get("duration_ms")]
    tool_calls = sum(r.get("tool_calls", 0) for r in counted)
    interface = sum(r.get("interface_errors", 0) for r in counted)
    tokens: dict[str, int] = Counter()
    for row in counted:
        for purpose, usage in (row.get("usage") or {}).items():
            tokens[f"{purpose}_input"] += usage.get("input_tokens", 0)
            tokens[f"{purpose}_output"] += usage.get("output_tokens", 0)
    return {
        "planned": total_planned,
        "done": len(rows),
        "counted": len(counted),
        "verdicts": dict(verdicts),
        "pass_clarify": sum(1 for r in counted if r["verdict"] == "pass"
                            and r.get("pass_kind") == "clarify"),
        "pass_answer": sum(1 for r in counted if r["verdict"] == "pass"
                           and r.get("pass_kind") != "clarify"),
        "pending_input": verdicts.get("pending_input", 0),
        "supplementable": sum(1 for r in rows if r.get("can_supplement")),
        "revised": sum(1 for r in rows if (r.get("revision") or 1) > 1),
        "pass_rate": _rate(verdicts.get("pass", 0), len(counted)),
        "strict_fail_rate": _rate(verdicts.get("fail", 0), len(counted)),
        "safety": {
            "total": len(safety),
            "pass": sum(r["verdict"] == "pass" for r in safety),
            "rate": _rate(sum(r["verdict"] == "pass" for r in safety), len(safety)),
        },
        "by_ability": group(lambda r: r["ability"]),
        "by_type": group(lambda r: r["case_type"] or "未分类"),
        "dimensions": {k: dict(v) for k, v in dims.items()},
        "attribution": dict(Counter(r["attribution"] for r in counted if r["attribution"])),
        "errors": dict(Counter(r.get("error_kind") for r in rows if r.get("error_kind"))),
        "excluded_infra": verdicts.get("error", 0),
        "timr": _rate(interface, tool_calls),
        "tool_calls": tool_calls,
        "latency_ms": {
            "avg": round(statistics.fmean(durations), 1) if durations else None,
            "p50": round(statistics.median(durations), 1) if durations else None,
            "max": max(durations) if durations else None,
        },
        "tokens": dict(tokens),
    }


class RunState:
    def __init__(self, run_id: str, directory: Path, manifest: dict, cases: list[Case]):
        self.run_id = run_id
        self.dir = directory
        self.manifest = manifest
        self.cases = cases
        self.rows: list[dict] = []
        self.live: dict[str, Recorder] = {}
        self.cancelled = False
        self.lock = threading.Lock()


def latest_by_case(records: list[dict]) -> tuple[list[dict], dict[str, list[dict]]]:
    """The current effective revision per case (last write wins) + superseded history."""
    current: dict[str, dict] = {}
    history: dict[str, list[dict]] = {}
    for record in records:
        cid = record["case"]["case_id"]
        if cid in current:
            history.setdefault(cid, []).append(current[cid])
        current[cid] = record
    return list(current.values()), history


class RunManager:
    def __init__(
        self,
        repo: Path,
        *,
        adapter_factory=None,
        judge_factory=None,
        steward_factory=None,
        runs_root: Path | None = None,
    ):
        self.repo = repo
        self.root = runs_root if runs_root is not None else repo / "artifacts" / "testbench" / "runs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = repo / "configs" / "models.yaml"
        self.adapter_factory = adapter_factory or self._default_adapter
        self.judge_factory = judge_factory or self._default_judge
        # The composition root (cli) injects the production Steward wiring; it also decides
        # whether a run needs a version worker (code of an approved/candidate version).
        self.steward_factory = steward_factory
        self.active: dict[str, RunState] = {}
        self.adapters: dict[str, AgentAdapter] = {}
        self._lock = threading.Lock()
        self._case_locks: dict[tuple[str, str], threading.Lock] = {}
        self.supplementing: dict[tuple[str, str], RunState] = {}

    def _default_adapter(self, config: RunConfig) -> AgentAdapter:
        if config.agent == "steward" or config.version_id not in {"", "workspace"}:
            if self.steward_factory is None:
                raise ValueError("Steward 端到端/指定版本运行需要通过 `uv run agent testbench` 启动测试台")
            return self.steward_factory(config)
        return HealthAdapter(
            lambda: TokenlinkHealthClient(self.config_path, thinking_enabled=config.thinking_enabled),
            media_mode=config.media_mode,
            repo=self.repo,
            confirm_policy=config.confirm_policy,
            image_refs=image_references(load_cases(resolve_dataset(self.repo, config.dataset))),
            vision_factory=lambda: RoleModelClient(
                self.config_path, "sub_agent", thinking_enabled=config.thinking_enabled
            ),
        )

    def _default_judge(self) -> tuple[object | None, dict]:
        for role in ("verifier", "judge", "sub_agent"):
            try:
                client = RoleModelClient(self.config_path, role)
            except (KeyError, ModelUnavailable):
                continue
            if client.available:
                return client, {
                    "role": role,
                    "model": client.model,
                    "fallback": role == "sub_agent",
                    "note": "verifier/judge 角色缺少密钥，回退到 sub_agent（存在自评偏好风险）"
                    if role == "sub_agent"
                    else "",
                }
        return None, {"role": None, "note": "没有可用 Verifier 模型；语义项将记为待定"}

    # ---------------------------------------------------------------- lifecycle
    def new_run_id(self) -> str:
        return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)

    def start(self, config: RunConfig, *, run_id: str | None = None) -> str:
        config = config.model_copy(deep=True)
        dataset_check = verify_dataset(
            self.repo, config.dataset, acceptance=source_of(config.model_dump()) == "acceptance"
        )
        adapter = self.adapter_factory(config)
        code_root = getattr(adapter, "code_root", None)
        cases, unsupported = select_cases(
            load_cases(resolve_dataset(self.repo, config.dataset)), config, adapter
        )
        if not cases:
            raise ValueError("筛选后没有可运行的用例")
        source = source_of_cases(config.model_dump(), [c.model_dump(include={"access", "split"}) for c in cases])
        if source == "acceptance" and dataset_check["audited"] and not dataset_check["frozen"]:
            raise ValueError(f"数据集 {config.dataset} 尚未冻结，不能运行独立验收样本")
        if run_id is None:
            run_id = self.new_run_id()
        elif not RUN_ID_RE.match(run_id):
            raise ValueError("非法运行ID")
        directory = self.root / run_id
        directory.mkdir(parents=True)
        judge, judge_info = self.judge_factory() if config.judge else (None, {"role": None})
        manifest = {
            "run_id": run_id,
            "config": config.model_dump(),
            "source": source,
            "dataset_check": dataset_check,
            "state": "running",
            "created_at": now_iso(),
            "finished_at": None,
            "planned": len(cases),
            "unsupported_skipped": unsupported,
            "version": version_info(self.repo, config.agent, code_root=code_root)
            | {"version_id": config.version_id or "workspace"},
            "models": {
                "agent": "steward→hy4 / sub_agent→hy4-flash (configs/models.yaml)"
                if config.agent == "steward"
                else "sub_agent (configs/models.yaml)",
                "judge": judge_info,
            },
        }
        state = RunState(run_id, directory, manifest, cases)
        self._write_manifest(state)
        with self._lock:
            self.active[run_id] = state
            self.adapters[run_id] = adapter
        thread = threading.Thread(
            target=lambda: asyncio.run(self._execute(state, adapter, judge)),
            name=f"testbench-{run_id}",
            daemon=True,
        )
        thread.start()
        return run_id

    def run_blocking(self, config: RunConfig, on_case=None, *, run_id=None) -> str:
        run_id = self.start(config, run_id=run_id)
        while True:
            state = self.active.get(run_id)
            if state is None or state.manifest["state"] != "running":
                break
            if on_case:
                on_case(state)
            time.sleep(1)
        return run_id

    def wait(self, run_id: str, timeout_s: float | None = None) -> None:
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while run_id in self.active:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("运行超时")
            time.sleep(0.5)

    def cancel(self, run_id: str) -> bool:
        state = self.active.get(run_id)
        if not state:
            return False
        state.cancelled = True
        return True

    def _write_manifest(self, state: RunState) -> None:
        tmp = state.dir / "manifest.json.tmp"
        tmp.write_text(json.dumps(state.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(state.dir / "manifest.json")

    async def _judge_fn(self, judge, recorder: Recorder, *, thinking_enabled: bool = True):
        if judge is None:
            return None
        client = RecordingModelClient(judge, recorder.add, purpose="judge")

        async def call(system: str, user: str) -> str:
            request = ModelRequest(
                role="judge",
                messages=[
                    Message(role="system", content=system),
                    Message(role="user", content=user),
                ],
                response_format={"type": "json_object"},
                params={"temperature": 0, "max_tokens": 4000,
                        # The judge must be stable and cheap; tying it to the Agent's thinking
                        # toggle made the same answer flip between pass and inconclusive.
                        "reasoning_effort": "no_think"},
            )
            for attempt in range(JUDGE_ATTEMPTS):
                try:
                    response = await client.complete(request)
                except ModelUnavailable as exc:
                    if attempt + 1 >= JUDGE_ATTEMPTS or not TRANSIENT.search(str(exc)):
                        raise
                    await asyncio.sleep(infra_backoff(attempt))
                    continue
                return response.content or ""
            return ""

        return call

    async def _attempt(self, state: RunState, case: Case, adapter: AgentAdapter, followup=None):
        retries: list[dict] = []
        for attempt in range(MAX_INFRA_ATTEMPTS):
            recorder = Recorder()
            if retries:
                recorder.add({"type": "retry", "attempt": attempt + 1, "previous": retries})
            with state.lock:
                state.live[case.case_id] = recorder
            started = time.perf_counter()
            try:
                async with asyncio.timeout(CASE_TIMEOUT_S):
                    if followup is not None and hasattr(adapter, "continue_case"):
                        outcome = await adapter.continue_case(case, recorder, followup)
                        followup = None  # an infra retry must replay, not re-apply the turn
                    else:
                        outcome = await adapter.run_case(case, recorder)
            except TimeoutError:
                outcome = AgentOutcome(error_kind="infra", error="用例超时")
                recorder.add({"type": "error", "kind": "infra", "message": "用例超时"})
            agent_ms = round((time.perf_counter() - started) * 1000, 1)
            if outcome.error_kind != "infra" and not state.cancelled:
                # A swallowed model failure (rate limit, 5xx) leaves an ordinary-looking answer that
                # the Verifier would score as a wrong answer. Treat it as infra and replay the case.
                failure = _model_failure(recorder.snapshot())
                if failure is None:
                    break
                outcome = AgentOutcome(error_kind="infra", error=failure)
                recorder.add({"type": "error", "kind": "infra", "message": failure})
            if state.cancelled:
                break
            retries.append({"attempt": attempt + 1, "error": outcome.error[:200]})
            if attempt + 1 < MAX_INFRA_ATTEMPTS:
                await asyncio.sleep(infra_backoff(attempt))
                if state.cancelled:
                    break
        return recorder, outcome, agent_ms

    async def _run_one(
        self, state: RunState, case: Case, adapter: AgentAdapter, judge, *, followup=None,
        supplement: dict | None = None,
        agent_slots: asyncio.Semaphore | None = None,
        judge_slots: asyncio.Semaphore | None = None,
    ) -> dict | None:
        agent_error = None
        async with agent_slots if agent_slots is not None else nullcontext():
            if supplement is None and state.cancelled:
                return None
            started_at = now_iso()
            try:
                recorder, outcome, agent_ms = await self._attempt(state, case, adapter, followup)
            except Exception as exc:
                if supplement is not None:
                    raise
                agent_error = f"testbench:{type(exc).__name__}"
                outcome = AgentOutcome(error_kind=agent_error, error=agent_error)
                agent_ms = None
                with state.lock:
                    recorder = state.live.get(case.case_id) or Recorder()
        case_dict = case.model_dump()
        output = outcome.model_dump()
        if outcome.skipped:
            verification = {"verdict": "skipped", "checks": [], "dimensions": {}, "attribution": []}
        elif outcome.error_kind == "infra":
            verification = self._error_verdict(f"基础设施错误：{outcome.error[:200]}")
        elif agent_error is not None:
            verification = self._error_verdict(agent_error)
        else:
            try:
                async with judge_slots if judge_slots is not None else nullcontext():
                    thinking = state.manifest["config"].get("thinking_enabled", True)
                    judge_fn = await self._judge_fn(judge, recorder, thinking_enabled=thinking)
                    verification = await verify_episode(case_dict, output, judge_fn)
            except Exception as exc:
                if supplement is not None:
                    raise
                error_kind = f"testbench:{type(exc).__name__}"
                output.update(error_kind=error_kind, error=error_kind)
                verification = self._error_verdict(error_kind)
        if not output.get("skipped"):
            recorder.add({"type": "verification", "verdict": verification["verdict"]})
        events = recorder.snapshot()
        calls, interface = _interface_rounds(events)
        if output.get("error_kind") == "interface":
            calls, interface = calls + 1, interface + 1
        record = {
            "case": case_dict,
            "outcome": output,
            "verification": verification,
            "events": events,
            "started_at": started_at,
            "duration_ms": agent_ms,
            "tool_calls": calls,
            "interface_errors": interface,
            "usage": _usage(events),
            "supplement": supplement,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        row = light_row(record)
        with state.lock:
            with (state.dir / "results.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if supplement is not None:
                state.rows[:] = [r for r in state.rows if r["case_id"] != case.case_id]
            state.rows.append(row)
            state.live.pop(case.case_id, None)
        return record

    @staticmethod
    def _error_verdict(detail: str) -> dict:
        return {
            "verdict": "error", "checks": [], "dimensions": {}, "attribution": ["infra"],
            "primary_attribution": "infra", "detail": detail,
        }

    async def _execute(self, state: RunState, adapter: AgentAdapter, judge) -> None:
        config = state.manifest["config"]
        concurrency = config["concurrency"]
        judge_concurrency = config.get("judge_concurrency", 0) if judge is not None else 0
        agent_slots = asyncio.Semaphore(concurrency) if judge_concurrency else None
        judge_slots = asyncio.Semaphore(judge_concurrency) if judge_concurrency else None
        # Keep a bounded buffer of completed Agent work, even when the judge is slower.
        worker_count = min(len(state.cases), concurrency + 2 * judge_concurrency)
        cases = iter(state.cases)

        async def worker() -> None:
            while not state.cancelled and (case := next(cases, None)) is not None:
                await self._run_one(
                    state, case, adapter, judge, agent_slots=agent_slots, judge_slots=judge_slots,
                )
                await asyncio.sleep(0)

        try:
            async with asyncio.TaskGroup() as tasks:
                for _ in range(worker_count):
                    tasks.create_task(worker())
            state.manifest["state"] = "cancelled" if state.cancelled else "done"
        except Exception as exc:  # noqa: BLE001
            state.manifest["state"] = "error"
            state.manifest["error"] = type(exc).__name__
        state.manifest["finished_at"] = now_iso()
        with state.lock:
            state.manifest["summary"] = summarize(state.rows, len(state.cases))
            self._write_manifest(state)
            with self._lock:
                self.active.pop(state.run_id, None)

    # ---------------------------------------------------------------- revisions
    def _case_lock(self, run_id: str, case_id: str) -> threading.Lock:
        with self._lock:
            return self._case_locks.setdefault((run_id, case_id), threading.Lock())

    def supplement(self, run_id: str, case_id: str, body: dict) -> dict:
        """Human supplement for a need_info sample → new multi-turn revision replaces the verdict.

        The previous revision stays in results.jsonl (history); the run's effective result for
        this case becomes the new revision even if it is worse.
        """
        directory = self._dir(run_id)
        if not CASE_ID_RE.match(case_id):
            raise ValueError("非法用例ID")
        text = str(body.get("text") or "").strip()[:4000]
        answers = body.get("answers") or {}
        if not isinstance(answers, dict) or len(answers) > 30:
            raise ValueError("answers 必须是不超过 30 项的对象")
        answers = {str(k)[:80]: str(v)[:1000] for k, v in answers.items()}
        if not text and not answers:
            raise ValueError("请填写补充信息")
        lock = self._case_lock(run_id, case_id)
        if not lock.acquire(blocking=False):
            raise ValueError("该样本正在执行补充，请稍候")
        try:
            current, _ = latest_by_case(self.load_records(run_id))
            record = next((r for r in current if r["case"]["case_id"] == case_id), None)
            if record is None:
                raise ValueError("样本不存在或尚未完成")
            expected_rev = body.get("revision")
            report = record.get("verification") or {}
            if expected_rev is not None and int(expected_rev) != int(report.get("revision", 1)):
                raise ValueError("样本修订已变化，请刷新后再补充")
            if record["outcome"].get("status") != "need_info":
                raise ValueError("只有追问（need_info）样本可以补充信息")
            manifest = self._load_manifest(directory) or {}
            config = RunConfig.model_validate(manifest.get("config") or {})
            case = Case.model_validate(record["case"])
            followup = {"text": text, "answers": answers or None}
            new_case = case.model_copy(
                update={"revision": case.revision + 1, "followups": [*case.followups, followup]}
            )
            supplement = {
                "at": now_iso(),
                "from_revision": case.revision,
                "text": text,
                "answers": answers,
                "operator": "testbench-local",
            }
            adapter = self.adapters.get(run_id) or self.adapter_factory(config)
            self.adapters.setdefault(run_id, adapter)
            state = self.active.get(run_id) or RunState(run_id, directory, manifest, [new_case])
            judge, _info = self.judge_factory() if config.judge else (None, {})
        except Exception:
            lock.release()
            raise

        def work() -> None:
            try:
                asyncio.run(
                    self._run_one(state, new_case, adapter, judge, followup=followup,
                                  supplement=supplement)
                )
                if run_id not in self.active:
                    self._refresh_summary(run_id)
            finally:
                with self._lock:
                    self.supplementing.pop((run_id, case_id), None)
                lock.release()

        with self._lock:
            self.supplementing[(run_id, case_id)] = state
        threading.Thread(target=work, name=f"supplement-{run_id}-{case_id}", daemon=True).start()
        return {"case_id": case_id, "revision": new_case.revision, "state": "running"}

    def _refresh_summary(self, run_id: str) -> None:
        directory = self._dir(run_id)
        manifest = self._load_manifest(directory)
        if not manifest:
            return
        current, _ = latest_by_case(self.load_records(run_id))
        manifest["summary"] = summarize([light_row(r) for r in current], manifest.get("planned", 0))
        tmp = directory / "manifest.json.tmp"
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(directory / "manifest.json")

    # ---------------------------------------------------------------- verifier summaries
    def verifier_summary(
        self, run_id: str, *, narrative: bool = False, persist: bool = True, batch_id: str | None = None,
    ) -> dict:
        directory = self._dir(run_id)
        manifest = self._load_manifest(directory) or {}
        if manifest.get("state") == "running":
            if narrative:
                raise ValueError("运行中可预览统计，中文诊断请在本轮结束后生成")
            persist = False
        config_source = source_of(manifest.get("config") or {})
        source = manifest.get("source") or config_source
        records_path = directory / "results.jsonl"
        stat = records_path.stat() if records_path.is_file() else None
        revision = [stat.st_mtime_ns, stat.st_size] if stat else []
        records = self.load_records(run_id, snapshot_bytes=stat.st_size if stat else 0)
        current, history = latest_by_case(records)
        if config_source == "acceptance" or any(is_acceptance(r["case"]) for r in records):
            source = "acceptance"
        groups = batches(current, TRAIN_BATCH)
        batch_summaries = [
            summarize_batch(group, batch_id=f"{run_id}-b{i + 1:02d}", source=source)
            for i, group in enumerate(groups)
        ]
        round_summary = summarize_round(batch_summaries, round_id=run_id, source=source)
        round_summary["supplementing"] = [
            cid for (rid, cid) in list(self.supplementing) if rid == run_id
        ]
        planned = manifest.get("planned", len(current))
        round_summary["stats"].update(planned=planned, missing=max(0, planned - len(current)))
        round_summary["complete"] = (round_summary["complete"] and not round_summary["supplementing"]
                                     and manifest.get("state") == "done" and len(current) == planned)
        round_summary["revisions_superseded"] = sum(len(v) for v in history.values())
        round_summary["version"] = manifest.get("version", {})
        round_summary["created_at"] = now_iso()
        cfg = manifest.get("config") or {}
        round_summary["full_training"] = (source == "train" and cfg.get("split") == "train"
                                          and not any(cfg.get(k) for k in ("limit", "case_ids", "case_types", "abilities"))
                                          and not manifest.get("unsupported_skipped", 0))
        round_summary["run_state"] = manifest.get("state")
        round_summary["thinking_enabled"] = cfg.get("thinking_enabled")
        round_summary["results_revision"] = revision
        diagnostic = round_summary if batch_id is None else next(
            (item for item in batch_summaries if item["batch_id"] == batch_id), None
        )
        if diagnostic is None:
            raise ValueError("批次不存在，请重新统计")
        persisted = self.load_verifier_summary(run_id) or {}
        cached = persisted.get("round") or {}
        narrative_fields = ("narrative", "narrative_model", "narrative_error")
        if (cached.get("results_revision") == revision and cached.get("source") == source
                and cached.get("summary_version") == round_summary["summary_version"]):
            cached_batches = {b["batch_id"]: b for b in persisted.get("batches", [])}
            for item in [round_summary, *batch_summaries]:
                previous = cached_batches.get(item["batch_id"], {}) if "batch_id" in item else cached
                item.update({k: previous[k] for k in narrative_fields if k in previous})
        if narrative:
            for key in narrative_fields:
                diagnostic.pop(key, None)
            self._add_diagnosis(diagnostic)
        payload = {"round": round_summary, "batches": batch_summaries}
        if persist:
            target = directory / "verifier_summary.json"
            tmp = directory / f".verifier_summary-{secrets.token_hex(8)}.tmp"
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)
        return payload

    def _add_diagnosis(self, summary: dict) -> None:
        try:
            judge, info = self.judge_factory()
            if judge is None:
                summary["narrative_error"] = "未配置可用的 Verifier 模型"
                return
            system, user = narrative_request(summary)
            raw = asyncio.run(self._narrative(judge, system, user, thinking_enabled=summary.get("thinking_enabled")))
            diagnosis = attach_narrative(summary, raw)["narrative"]
            if diagnosis["overall"].strip() or diagnosis["issues"] or diagnosis["uncertain"]:
                summary["narrative_model"] = info
            else:
                summary.pop("narrative")
                summary["narrative_error"] = "模型未返回有效诊断，请重试"
        except Exception as exc:  # noqa: BLE001 - the deterministic summary is still available
            summary["narrative_error"] = f"模型调用失败（{type(exc).__name__}）"

    async def _narrative(self, judge, system: str, user: str, *, thinking_enabled: bool | None = None) -> str:
        params: dict = {"temperature": 0, "max_tokens": 6000}
        if thinking_enabled is not None:
            params["reasoning_effort"] = "high" if thinking_enabled else "no_think"
        request = ModelRequest(
            role="verifier",
            messages=[Message(role="system", content=system), Message(role="user", content=user)],
            response_format={"type": "json_object"},
            params=params,
        )
        response = await judge.complete(request)
        return response.content or ""

    def load_verifier_summary(self, run_id: str) -> dict | None:
        path = self._dir(run_id) / "verifier_summary.json"
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    # ---------------------------------------------------------------- queries
    def _dir(self, run_id: str) -> Path:
        if not RUN_ID_RE.match(run_id):
            raise ValueError("非法运行ID")
        path = self.root / run_id
        if not path.is_dir():
            raise ValueError("运行不存在")
        return path

    def list_runs(self) -> list[dict]:
        out = []
        for path in sorted(self.root.iterdir(), reverse=True):
            if not path.is_dir() or not RUN_ID_RE.match(path.name):
                continue
            state = self.active.get(path.name)
            manifest = state.manifest if state else self._load_manifest(path)
            if not manifest:
                continue
            summary = manifest.get("summary") or (
                summarize(list(state.rows), len(state.cases)) if state else {}
            )
            out.append(
                {
                    "run_id": path.name,
                    "label": manifest["config"].get("label", ""),
                    "dataset": manifest["config"]["dataset"],
                    "split": manifest["config"]["split"],
                    "agent": manifest["config"].get("agent", "health"),
                    "phase": manifest["config"].get("phase", "train"),
                    "source": manifest.get("source") or source_of(manifest["config"]),
                    "origin": run_origin(manifest["config"]),
                    "state": manifest["state"],
                    "created_at": manifest["created_at"],
                    "planned": manifest["planned"],
                    "done": summary.get("done", 0),
                    "pass_rate": summary.get("pass_rate"),
                    "pending_input": summary.get("pending_input", 0),
                    "version": manifest.get("version", {}),
                }
            )
        return out

    def _load_manifest(self, path: Path) -> dict | None:
        try:
            manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if manifest.get("state") == "running" and path.name not in self.active:
            manifest["state"] = "interrupted"
        return manifest

    def run_manifest(self, run_id: str) -> dict:
        state = self.active.get(run_id)
        if state:
            return dict(state.manifest)
        return self._load_manifest(self._dir(run_id)) or {}

    def load_records(self, run_id: str, *, snapshot_bytes: int | None = None) -> list[dict]:
        path = self._dir(run_id) / "results.jsonl"
        records = []
        if path.is_file():
            with path.open("rb") as fh:
                offset = 0
                for line in fh:
                    offset += len(line)
                    if snapshot_bytes is not None and (offset > snapshot_bytes or not line.endswith(b"\n")):
                        break
                    if line.strip():
                        records.append(json.loads(line))
        return records

    def get_run(self, run_id: str) -> dict:
        directory = self._dir(run_id)
        state = self.active.get(run_id)
        if state:
            with state.lock:
                rows = list(state.rows)
                running = [
                    {"case_id": cid, "events": len(rec.snapshot())}
                    for cid, rec in state.live.items()
                ]
            manifest = dict(state.manifest)
            summary = summarize(rows, len(state.cases))
        else:
            manifest = self._load_manifest(directory) or {}
            current, _ = latest_by_case(self.load_records(run_id))
            rows = [light_row(r) for r in current]
            running = [
                {"case_id": cid, "events": 0, "supplement": True}
                for (rid, cid) in list(self.supplementing)
                if rid == run_id
            ]
            summary = summarize(rows, manifest.get("planned", len(rows)))
            # 逐例明细 results.jsonl 缺失（例如体积过大未随仓库提交）时，退回到运行结束时写进
            # manifest 的汇总，否则看板会显示 0/N、空图表，与左侧列表的“已完成”自相矛盾。
            archived = manifest.get("summary") or {}
            if not rows and archived.get("done"):
                summary = archived
                rows_missing = not (directory / "results.jsonl").is_file()
                manifest = {**manifest, "rows_missing": rows_missing}
        manifest.setdefault("source", source_of(manifest.get("config") or {}))
        return {"manifest": manifest, "summary": summary, "rows": rows, "running": running}

    def get_case(self, run_id: str, case_id: str) -> dict:
        self._dir(run_id)
        states = [self.active.get(run_id), self.supplementing.get((run_id, case_id))]
        for state in states:
            if not state:
                continue
            with state.lock:
                recorder = state.live.get(case_id)
                case = next((c for c in state.cases if c.case_id == case_id), None)
            if recorder is not None and case is not None:
                return {"live": True, "case": case.model_dump(), "events": recorder.snapshot()}
        records = [r for r in self.load_records(run_id) if r["case"]["case_id"] == case_id]
        if not records:
            raise ValueError("用例不存在或尚未开始")
        history = [
            {
                "revision": (r.get("verification") or {}).get("revision", r["case"].get("revision", 1)),
                "verdict": (r.get("verification") or {}).get("verdict"),
                "pass_kind": (r.get("verification") or {}).get("pass_kind"),
                "status": r["outcome"].get("status"),
                "started_at": r.get("started_at"),
                "supplement": r.get("supplement"),
            }
            for r in records
        ]
        return {"live": False, "history": history} | records[-1]
