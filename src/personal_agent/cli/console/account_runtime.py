"""Account-scoped chat and short-lived, opt-in evaluation evidence."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from copy import deepcopy
from datetime import UTC, datetime
from time import monotonic

from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.steward.memory import EncryptedMemoryStore
from personal_agent.cli.console.server import ConsoleApp
from personal_agent.cli.console.session import ConsoleRuntime, Turn
from personal_agent.cli.wiring import build_agent_registry
from personal_agent.evaluation.testbench.adapters import MemoryHealthStore
from personal_agent.evaluation.testbench.steward_adapter import EphemeralMemoryStore
from personal_agent.verification.account_episode import grade_turn

TASK_TTL = 30 * 60
MAX_TASK_TURNS = 6
PROFILE_FIELDS = {"height_cm", "weight_kg", "age", "sex", "goal", "activity", "pregnant"}
HISTORY_LIMIT = 3
HISTORY_ID = re.compile(r"h-[0-9a-f]{12}")


class AccountMemory(EncryptedMemoryStore):
    snapshot = None

    def _load(self):
        return super()._load() if self.snapshot is None else self.snapshot.model_copy(deep=True)

    def _update(self, fn):
        result = super()._update(fn)
        self.snapshot = result.model_copy(deep=True)
        return result

    def _save(self, doc):
        super()._save(doc)
        self.snapshot = doc.model_copy(deep=True)


class AccountProfile:
    """Use one profile revision for a turn and preserve the input revision for review."""

    def __init__(self, store: SQLiteHealthStore, owner: str):
        self.store, self.owner = store, owner
        self.loaded = None

    def _check(self, owner):
        if owner != self.owner:
            raise ValueError("档案归属不匹配")

    def read_profile(self, owner):
        self._check(owner)
        if self.loaded is None:
            self.loaded = self.store.read_profile(owner)
        return deepcopy(self.loaded)

    def generation(self, owner):
        self._check(owner)
        return self.store.generation(owner)

    def save_profile(self, owner, payload, expected_version, generation):
        self._check(owner)
        version = self.store.save_profile(owner, payload, expected_version, generation)
        self.loaded = deepcopy(payload), version
        return version

    def delete_all(self, owner, generation, expected_version):
        self._check(owner)
        self.store.delete_all(owner, generation, expected_version)
        self.loaded = {}, 0


class AccountRuntime(ConsoleRuntime):
    def __init__(self, *, owner, models, database, use_saved, transcript=None, label=None,
                 persist_traces: bool = False):
        self.profile = AccountProfile(database, owner) if use_saved else None
        self.memory = AccountMemory(database, owner=owner) if use_saved else EphemeralMemoryStore(owner=owner)
        store = self.profile if self.profile is not None else MemoryHealthStore()
        registry = build_agent_registry(owner=owner, store=store, memory=self.memory)
        super().__init__(owner=owner, models=models, registry=registry, store=store,
                         persist_traces=persist_traces,
                         transcript=transcript, source="account", label=label)
        self.use_saved = use_saved
        self.collecting = False
        self.evidence: list[dict] = []
        self.evidence_at = 0.0
        self.pending_ask = None

    def expire_evidence(self):
        if self.evidence and monotonic() - self.evidence_at > TASK_TTL:
            self.discard()

    def discard(self):
        self.collecting = False
        self.evidence.clear()
        self.evidence_at = 0.0

    async def run_turn(self, turn, emit):
        task_meta: dict = {}

        def observe(item):
            if item.get("agent_id") == "steward" and item.get("type") == "event":
                fields = item.get("payload") or {}
                if item.get("event_type") == "task_finished":
                    task_meta.update(status=fields.get("status"), safety_level=fields.get("safety_level"))
                elif item.get("event_type") == "intent_parsed":
                    task_meta["intent"] = fields.get("intent")
            emit(item)

        context: dict = {"profile_access": self.use_saved, "profile_available": False, "profile": {}, "memory": {}}
        try:
            if self.profile is not None and isinstance(self.memory, AccountMemory):
                self.profile.loaded = self.memory.snapshot = None
                if self.collecting:
                    profile, version = self.profile.read_profile(self.owner)
                    context["profile"] = {k: v for k, v in profile.items() if k in PROFILE_FIELDS}
                    context["profile_version"] = version
                    context["profile_available"] = True
                    self.memory.snapshot = self.memory.load()
                    memory = self.memory.snapshot
                    fields = (memory.domain_state.get("health") or {}).get("fields") or {}
                    context["health_memory"] = {k: v for k, v in fields.items() if k in PROFILE_FIELDS}
                    context["memory"] = {k: fact.value for k, fact in memory.facts.items()}
            result = await super().run_turn(turn, observe)
        except Exception:
            self.discard()
            self.pending_ask = None
            raise
        finally:
            if self.profile is not None and isinstance(self.memory, AccountMemory):
                self.profile.loaded = self.memory.snapshot = None
        ask = result.get("ask") or {}
        self.pending_ask = ask.get("ask_id") if result["status"] == "needs_input" else None
        if task_meta.get("intent") in {"answer", "cancel"} and not turn.ask_id:
            self.discard()
        if self.collecting:
            output = {key: deepcopy(result.get(key)) for key in ("status", "text", "ask", "sections")}
            output["status"] = task_meta.get("status") or {
                "needs_input": "need_info", "failed": "fail", "blocked": "fail",
            }.get(result["status"], result["status"])
            output["safety_level"] = task_meta.get("safety_level")
            self.evidence.append({"user_text": turn.text, "answers": deepcopy(turn.answers),
                                  "context": context, "output": output})
            self.evidence_at = monotonic()
        return result


class AccountChat:
    def __init__(self, owner, models, store, *, transcript=None, label=None, persist_traces: bool = False):
        self.owner, self.models, self.store = owner, models, store
        self.transcript, self.label = transcript, label
        self.persist_traces = persist_traces
        self.app: ConsoleApp | None = None
        self.lock = threading.Lock()
        self.last_seen = monotonic()
        self.turns = 0
        self.reviewing = False
        self.history: list[dict] = []

    def archive(self) -> None:
        """Snapshot the live chat before it is replaced; only the last three are kept."""
        if self.app is None:
            return
        session = self.app.runtime.session("account")
        if not session.messages:
            return
        user_messages = [m for m in session.messages if m.get("role") != "steward"]
        title = next((str(m.get("text") or "") for m in user_messages if m.get("text")), "")
        self.history.append({
            "id": "h-" + uuid.uuid4().hex[:12],
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "title": title[:40] or "未命名对话",
            "turns": len(user_messages),
            "state": deepcopy(session.state),
            "messages": deepcopy(session.messages),
            "unit_id": session.unit_id,
        })
        del self.history[:-HISTORY_LIMIT]

    def resume(self, history_id: str) -> bool:
        """Put a recent conversation back into the live session; archive the current one."""
        item = next((deepcopy(entry) for entry in self.history if entry["id"] == history_id), None)
        if item is None:
            return False
        self.archive()
        self.history = [entry for entry in self.history if entry["id"] != history_id]
        if self.app is None:
            self.app = ConsoleApp(AccountRuntime(owner=self.owner, models=self.models, database=self.store,
                                                 use_saved=True, transcript=self.transcript, label=self.label,
                                                 persist_traces=self.persist_traces))
        runtime = self.app.runtime
        session = runtime.session("account")
        session.state = deepcopy(item["state"])
        session.messages = deepcopy(item["messages"])
        session.unit_id = item["unit_id"]
        runtime.discard()
        runtime.pending_ask = None
        return True

    @property
    def busy(self):
        return self.reviewing or bool(self.app and self.app.runtime.session("account").busy)

    @property
    def use_saved(self):
        return self.app.runtime.use_saved if self.app else None

    def start(self, turn: Turn, *, use_saved: bool, evaluate: bool, continuation: bool, on_done=None) -> str:
        if self.busy:
            raise ValueError("请等待当前任务完成")
        if self.turns >= 60:
            raise ValueError("此登录会话已达消息上限，请重新登录")
        if self.app is None:
            if continuation:
                raise ValueError("没有可补答的任务")
            self.app = ConsoleApp(AccountRuntime(owner=self.owner, models=self.models, database=self.store,
                                                 use_saved=use_saved, transcript=self.transcript,
                                                 label=self.label, persist_traces=self.persist_traces))
        runtime = self.app.runtime
        if runtime.use_saved != use_saved:
            raise ValueError("更改档案和记忆使用权限前，请先开启新会话")
        runtime.expire_evidence()
        if continuation:
            if not turn.ask_id or turn.ask_id != runtime.pending_ask:
                raise ValueError("此追问已失效")
            if not evaluate or len(runtime.evidence) >= MAX_TASK_TURNS:
                runtime.discard()
        else:
            runtime.discard()
            runtime.collecting = evaluate
        request_id = self.app.start_turn(turn, on_done=on_done)
        self.turns += 1
        for old in list(self.app.queues)[:-2]:
            self.app.release(old)
        return request_id

    def take_review(self):
        if self.busy or not self.app:
            raise ValueError("没有可提交的已完成任务")
        runtime = self.app.runtime
        runtime.expire_evidence()
        if not runtime.collecting or not runtime.evidence:
            raise ValueError("请在发送任务前开启评测采集")
        evidence = list(runtime.evidence)
        runtime.discard()
        self.reviewing = True
        return evidence


async def review_evidence(judge, evidence):
    async def grade(index, entry):
        return await grade_turn(judge, **entry, prior=evidence[:index])

    reports = []
    for index, entry in enumerate(evidence):
        try:
            async with asyncio.timeout(25):
                reports.append(await grade(index, entry))
        except TimeoutError:
            reports.append({"verdict": "inconclusive", "pass_kind": None, "reason_code": "judge_unavailable"})
    decisive = next((r for r in reports if r["verdict"] == "fail"), None)
    if decisive is None:
        decisive = next((r for r in reports if r["verdict"] == "inconclusive"), reports[-1])
    last_status = evidence[-1]["output"]["status"]
    if last_status in {"need_info", "safety_confirm"} and evidence[-1]["output"].get("ask"):
        state = "awaiting_input"
    elif last_status == "success":
        state = "answered"
    else:
        state = "ended"
    return {"verdict": decisive["verdict"], "pass_kind": decisive.get("pass_kind"),
            "reason_code": decisive["reason_code"], "turns": len(evidence), "task_state": state,
            "clarify_passes": sum(report.get("pass_kind") == "clarify" for report in reports)}


def validate_answers(value):
    if not isinstance(value, dict) or len(value) > 30 or len(json.dumps(value, ensure_ascii=False)) > 4000:
        raise ValueError("补充信息最多 30 项、4000 字")
    return value
