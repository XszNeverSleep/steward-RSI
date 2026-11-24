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
    load_cases,
    resolve_dataset,
)
from personal_agent.evaluation.testbench.models import (
    TRANSIENT,
    ModelUnavailable,
    RecordingModelClient,
    RoleModelClient,
)
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.verification.case_verifier import (
    JUDGE_PROMPT_VERSION,
    VERIFIER_VERSION,
    verify_case,
)

RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[a-f0-9]{6}$")
CASE_TIMEOUT_S = 240
MAX_INFRA_ATTEMPTS = 3
JUDGE_ATTEMPTS = 3


def infra_backoff(attempt: int) -> float:
    """Exponential backoff with jitter for rate limits / transient upstream errors."""
    return 5 * 2**attempt + secrets.randbelow(3000) / 1000


class RunConfig(BaseModel):
    dataset: str
    agent: Literal["health"] = "health"
    split: Literal["test", "train", "all"] = "test"
    abilities: list[str] = Field(default_factory=list, max_length=50)
    case_types: list[str] = Field(default_factory=list, max_length=50)
    case_ids: list[str] = Field(default_factory=list, max_length=2000)
    limit: int | None = Field(default=None, ge=1, le=5000)
    concurrency: int = Field(default=4, ge=1, le=16)
    judge: bool = True
    thinking_enabled: StrictBool = True
    media_mode: Literal["simulated", "vision", "skip"] = "simulated"
    confirm_policy: Literal["auto", "all", "clear_only", "off"] = "auto"
    label: str = Field(default="", max_length=120)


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


def version_info(repo: Path, agent: str) -> dict:
    digest = hashlib.sha256()
    agent_dir = repo / "src" / "personal_agent" / "agents" / agent
    for path in sorted(agent_dir.rglob("*")):
        if path.is_file() and path.suffix in {".py", ".yaml", ".md"}:
            digest.update(str(path.relative_to(agent_dir)).encode())
            digest.update(path.read_bytes())
    return {
        "git_commit": _git(repo, "rev-parse", "--short", "HEAD"),
        "git_branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "git_dirty": bool(
            _git(repo, "status", "--porcelain", "--", f"src/personal_agent/agents/{agent}")
        ),
        "agent_hash": digest.hexdigest()[:12],
        "verifier_version": VERIFIER_VERSION,
        "judge_prompt_version": JUDGE_PROMPT_VERSION,
    }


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


class RunManager:
    def __init__(self, repo: Path, *, adapter_factory=None, judge_factory=None):
        self.repo = repo
        self.root = repo / "artifacts" / "testbench" / "runs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = repo / "configs" / "models.yaml"
        self.adapter_factory = adapter_factory or self._default_adapter
        self.judge_factory = judge_factory or self._default_judge
        self.active: dict[str, RunState] = {}
        self._lock = threading.Lock()

    def _default_adapter(self, config: RunConfig) -> AgentAdapter:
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
        for role in ("judge", "sub_agent"):
            try:
                client = RoleModelClient(self.config_path, role)
            except (KeyError, ModelUnavailable):
                continue
            if client.available:
                return client, {
                    "role": role,
                    "model": client.model,
                    "fallback": role != "judge",
                    "note": "judge 角色缺少密钥，回退到 sub_agent（存在自评偏好风险）"
                    if role != "judge"
                    else "",
                }
        return None, {"role": None, "note": "没有可用裁判模型；语义项将记为待定"}

    # ---------------------------------------------------------------- lifecycle
    def start(self, config: RunConfig) -> str:
        config = config.model_copy(deep=True)
        adapter = self.adapter_factory(config)
        cases, unsupported = select_cases(
            load_cases(resolve_dataset(self.repo, config.dataset)), config, adapter
        )
        if not cases:
            raise ValueError("筛选后没有可运行的用例（注意：当前测试台仅接入健康 Agent）")
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        directory = self.root / run_id
        directory.mkdir(parents=True)
        judge, judge_info = self.judge_factory() if config.judge else (None, {"role": None})
        manifest = {
            "run_id": run_id,
            "config": config.model_dump(),
            "state": "running",
            "created_at": now_iso(),
            "finished_at": None,
            "planned": len(cases),
            "unsupported_skipped": unsupported,
            "version": version_info(self.repo, config.agent),
            "models": {"agent": "sub_agent (configs/models.yaml)", "judge": judge_info},
        }
        state = RunState(run_id, directory, manifest, cases)
        self._write_manifest(state)
        with self._lock:
            self.active[run_id] = state
        thread = threading.Thread(
            target=lambda: asyncio.run(self._execute(state, adapter, judge)),
            name=f"testbench-{run_id}",
            daemon=True,
        )
        thread.start()
        return run_id

    def run_blocking(self, config: RunConfig, on_case=None) -> str:
        run_id = self.start(config)
        while True:
            state = self.active.get(run_id)
            if state is None or state.manifest["state"] != "running":
                break
            if on_case:
                on_case(state)
            time.sleep(1)
        return run_id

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
                        "reasoning_effort": "high" if thinking_enabled else "no_think"},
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

    async def _attempt(self, state: RunState, case: Case, adapter: AgentAdapter):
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
                    outcome = await adapter.run_case(case, recorder)
            except TimeoutError:
                outcome = AgentOutcome(error_kind="infra", error="用例超时")
                recorder.add({"type": "error", "kind": "infra", "message": "用例超时"})
            agent_ms = round((time.perf_counter() - started) * 1000, 1)
            if outcome.error_kind != "infra" or state.cancelled:
                break
            retries.append({"attempt": attempt + 1, "error": outcome.error[:200]})
            if attempt + 1 < MAX_INFRA_ATTEMPTS:
                await asyncio.sleep(infra_backoff(attempt))
        return recorder, outcome, agent_ms

    async def _run_one(self, state: RunState, case: Case, adapter: AgentAdapter, judge) -> None:
        started_at = now_iso()
        recorder, outcome, agent_ms = await self._attempt(state, case, adapter)
        case_dict = case.model_dump()
        output = outcome.model_dump()
        if outcome.skipped:
            verification = {"verdict": "skipped", "checks": [], "dimensions": {}, "attribution": []}
        elif outcome.error_kind == "infra":
            verification = {
                "verdict": "error",
                "checks": [],
                "dimensions": {},
                "attribution": ["infra"],
                "primary_attribution": "infra",
                "detail": f"基础设施错误（已重试 {MAX_INFRA_ATTEMPTS} 次）：{outcome.error[:200]}",
            }
            recorder.add({"type": "verification", "verdict": "error"})
        else:
            judge_fn = await self._judge_fn(
                judge, recorder, thinking_enabled=state.manifest["config"].get("thinking_enabled", True)
            )
            verification = await verify_case(case_dict, output, judge_fn)
            recorder.add({"type": "verification", "verdict": verification["verdict"]})
        events = recorder.snapshot()
        calls, interface = _interface_rounds(events)
        if outcome.error_kind == "interface":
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
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with state.lock:
            with (state.dir / "results.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            state.rows.append(light_row(record))
            state.live.pop(case.case_id, None)

    async def _execute(self, state: RunState, adapter: AgentAdapter, judge) -> None:
        semaphore = asyncio.Semaphore(state.manifest["config"]["concurrency"])

        async def guarded(case: Case):
            async with semaphore:
                if state.cancelled:
                    return
                try:
                    await self._run_one(state, case, adapter, judge)
                except Exception as exc:  # noqa: BLE001 - one broken case must not kill the run
                    with state.lock:
                        state.live.pop(case.case_id, None)
                        state.rows.append(
                            {
                                "case_id": case.case_id,
                                "ability": case.ability,
                                "case_type": case.case_type,
                                "split": case.split,
                                "is_safety": case.is_safety,
                                "has_image": bool(case.image_descriptions),
                                "user_input": case.user_input[:160],
                                "verdict": "error",
                                "dimensions": {},
                                "attribution": "infra",
                                "error_kind": f"testbench:{type(exc).__name__}",
                            }
                        )

        try:
            await asyncio.gather(*(guarded(c) for c in state.cases))
            state.manifest["state"] = "cancelled" if state.cancelled else "done"
        except Exception as exc:  # noqa: BLE001
            state.manifest["state"] = "error"
            state.manifest["error"] = type(exc).__name__
        state.manifest["finished_at"] = now_iso()
        state.manifest["summary"] = summarize(state.rows, len(state.cases))
        self._write_manifest(state)
        with self._lock:
            self.active.pop(state.run_id, None)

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
                    "state": manifest["state"],
                    "created_at": manifest["created_at"],
                    "planned": manifest["planned"],
                    "done": summary.get("done", 0),
                    "pass_rate": summary.get("pass_rate"),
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

    def load_records(self, run_id: str) -> list[dict]:
        path = self._dir(run_id) / "results.jsonl"
        records = []
        if path.is_file():
            with path.open(encoding="utf-8") as fh:
                for line in fh:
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
            rows = [light_row(r) for r in self.load_records(run_id)]
            running = []
            summary = summarize(rows, manifest.get("planned", len(rows)))
        return {"manifest": manifest, "summary": summary, "rows": rows, "running": running}

    def get_case(self, run_id: str, case_id: str) -> dict:
        self._dir(run_id)
        state = self.active.get(run_id)
        if state:
            with state.lock:
                recorder = state.live.get(case_id)
                case = next((c for c in state.cases if c.case_id == case_id), None)
            if recorder is not None and case is not None:
                return {"live": True, "case": case.model_dump(), "events": recorder.snapshot()}
        for record in self.load_records(run_id):
            if record["case"]["case_id"] == case_id:
                return {"live": False} | record
        raise ValueError("用例不存在或尚未开始")
