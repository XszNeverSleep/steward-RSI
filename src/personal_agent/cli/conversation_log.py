"""Encrypted log of real console conversations, one record per question.

The testbench's admin review page reads it to verify questions and hand them to the Optimizer.
A question is one user message plus the follow-up answers the user gave to the assistant's
clarification (an ask card or a typed answer), so a clarification and its answer are judged
together. Each turn also keeps a step-level call chain built from the same events the console's
call-chain panel shows; full prompts and model output are never stored here.
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from personal_agent.cli.wiring import REPO_ROOT, load_local_env
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore, StoreError, decode_key

LOG_PATH = REPO_ROOT / "artifacts/conversation-log/log.sqlite3"
UNIT = "unit"
SESSION = "session"
CHAIN_LIMIT = 80
TEXT_LIMIT = 200
# The judge checks the reply's numbers against the domain results; a derivation usually sits in
# the "依据" part near the end, so a short cut makes a correct number look unsourced.
SECTION_LIMIT = 2000
REPLY_LIMIT = 4000
# Steward intents that answer or withdraw the pending question instead of asking a new one.
CONTINUING_INTENTS = {"answer", "cancel"}
RISK_LEVEL_KEYS = {
    "保守型": "conservative", "稳健型": "moderate", "平衡型": "balanced",
    "成长型": "growth", "进取型": "aggressive",
}
RISK_LINE = re.compile(
    r"风险测评：(.+?)（(\d{4}-\d{2}-\d{2})，有效期至 (\d{4}-\d{2}-\d{2})）"
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ConversationLog(EncryptedJsonStore):
    """The health store's encrypted table, plus listing by kind (the base store reads by id only)."""

    @classmethod
    def open_default(cls, path: Path = LOG_PATH) -> ConversationLog | None:
        """The shared log, keyed by HEALTH_ENCRYPTION_KEY; None when no key is configured."""
        load_local_env()
        raw = os.environ.get("HEALTH_ENCRYPTION_KEY", "")
        if not raw:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(path, decode_key(raw))

    def list_ids(self, kind: str) -> list[tuple[str, str]]:
        with self._connection() as db:
            return [tuple(row) for row in db.execute(
                "SELECT owner, id FROM records WHERE kind = ? ORDER BY id", (kind,)
            ).fetchall()]

    def count_units(self) -> int:
        """Row count without decrypting: the sidebar badge asks for this every few seconds."""
        return len(self.list_ids(UNIT))

    def save_session(self, owner: str, record: dict) -> None:
        """Persist one console conversation so the sidebar survives a restart."""
        self.mutate(owner, SESSION, lambda _old: record, record_id=str(record["session_id"]))

    def session(self, owner: str, session_id: str) -> dict | None:
        return self.read(owner, SESSION, session_id)[0]

    def delete_session(self, owner: str, session_id: str) -> bool:
        """Remove one sidebar conversation of ``owner``; the reviewed question units are kept."""
        with self._connection() as db:
            cursor = db.execute(
                "DELETE FROM records WHERE owner = ? AND kind = ? AND id = ?", (owner, SESSION, session_id)
            )
            return cursor.rowcount > 0

    def sessions(self, owner: str) -> list[dict]:
        out = []
        for found_owner, session_id in self.list_ids(SESSION):
            if found_owner != owner:
                continue
            record, _version = self.read(owner, SESSION, session_id)
            if record is not None:
                out.append(record)
        return out

    def units(self) -> list[dict]:
        out = []
        for owner, unit_id in self.list_ids(UNIT):
            record, _ = self.read(owner, UNIT, unit_id)
            if record is not None:
                out.append(record)
        return out

    def unit(self, unit_id: str) -> dict | None:
        for owner, found in self.list_ids(UNIT):
            if found == unit_id:
                return self.read(owner, UNIT, unit_id)[0]
        return None

    def delete_units(self, unit_ids: list[str]) -> int:
        """Permanently remove question units by id (any owner); returns how many rows went."""
        return self.delete_records(UNIT, unit_ids)

    def delete_records(self, kind: str, record_ids: list[str]) -> int:
        """Permanently remove records of one kind by id (any owner); returns how many rows went."""
        if not record_ids:
            return 0
        with self._connection() as db:
            return sum(
                db.execute("DELETE FROM records WHERE kind = ? AND id = ?", (kind, record_id)).rowcount
                for record_id in record_ids
            )

    def memory_before(self, unit: dict) -> dict | None:
        """Long-term memory as it stood *before* this question, from the previous logged turn.

        Console memory is per owner and survives across sessions, so the baseline is the latest
        unit of the same owner that finished before this one started. Units recorded before the
        memory snapshot was added have no snapshot; the caller may fall back to the live store.
        """
        owner = str(unit.get("owner") or "")
        started = str(unit.get("started_at") or "")
        if not owner or not started:
            return None
        previous = [
            other for other in self.units()
            if other.get("owner") == owner and other.get("unit_id") != unit.get("unit_id")
            and str(other.get("updated_at") or "") <= started
        ]
        if not previous:
            return None
        previous.sort(key=lambda other: str(other.get("updated_at") or ""))
        outcome = (previous[-1].get("outcomes") or [{}])[-1]
        memory = outcome.get("memory") or {}
        return memory.get("view") or None

    def replay_memory(self, unit: dict) -> tuple[dict | None, str | None]:
        """Memory to seed a replay: prior snapshot, or a minimal view visible in this turn.

        Old units predate the full ``memory`` snapshot. Their call chain still carries the
        Steward's compact memory view, including the risk-assessment line, which is enough to
        restore the user's level for an advice replay.
        """
        memory = self.memory_before(unit)
        if memory:
            return memory, "prior"
        for outcome in reversed(unit.get("outcomes") or []):
            for step in outcome.get("call_chain") or []:
                if step.get("kind") != "memory":
                    continue
                line = str(step.get("risk_assessment") or "")
                view = _risk_view_from_line(line, str(unit.get("owner") or "local"))
                if view:
                    return view, "turn"
        return None, None

    def record_turn(
        self, *, owner: str, label: str, source: str, session_id: str, unit_id: str | None,
        user_text: str, answers: dict[str, Any], outcome: dict[str, Any],
    ) -> str:
        """Append one user turn and its outcome; a new question when ``unit_id`` is None."""
        unit_id = unit_id or f"q-{secrets.token_hex(6)}"
        at = _now()

        def append(record: dict | None) -> dict:
            record = record or {
                "unit_id": unit_id, "owner": owner, "label": label, "source": source,
                "session_id": session_id, "started_at": at, "turns": [], "outcomes": [],
            }
            user = {"role": "user", "text": user_text, "at": at}
            if answers:
                user["answers"] = answers
            record["turns"] += [user, {"role": "steward", "text": outcome.get("reply", ""),
                                       "status": outcome.get("status"), "at": at}]
            record["outcomes"].append(outcome)
            record["updated_at"] = at
            return record

        self.mutate(owner, UNIT, append, record_id=unit_id)
        return unit_id


class ChainCollector:
    """Wraps the console's emit: forwards every item and keeps a compact step-level chain."""

    def __init__(self, emit):
        self.emit = emit
        self.items: list[dict] = []
        self.intent: str | None = None

    def __call__(self, item: dict) -> None:
        kind = item.get("type")
        if kind == "span" and item.get("phase") == "end":
            self.items.append({
                "kind": "span", "name": item.get("name"), "agent": item.get("agent_id"),
                "capability": item.get("capability_id"), "stage": item.get("stage"),
                "ms": item.get("latency_ms"),
            })
        elif kind == "event":
            payload = item.get("payload") or {}
            if item.get("agent_id") == "steward" and item.get("event_type") == "intent_parsed":
                self.intent = payload.get("intent")
            self.items.append({
                "kind": "event", "agent": item.get("agent_id"), "event": item.get("event_type"),
                "status": item.get("status"), "detail": compact(payload),
            })
        self.emit(item)

    def chain(self, output: dict[str, Any]) -> list[dict]:
        """The collected steps, then each domain's result and the memory view after the turn."""
        chain = list(self.items)
        for section in output.get("sections") or []:
            chain.append({
                "kind": "section", "domain": section.get("domain"), "status": section.get("status"),
                "safety_level": section.get("safety_level"),
                "text": str(section.get("text") or "")[:SECTION_LIMIT],
            })
        if output.get("memory"):
            chain.append({"kind": "memory", "view": compact(output["memory"])})
        if len(chain) > CHAIN_LIMIT:
            dropped = len(chain) - CHAIN_LIMIT + 1
            chain = chain[: CHAIN_LIMIT - 1] + [{"kind": "truncated", "dropped": dropped}]
        return chain


def compact(value: Any, depth: int = 0) -> Any:
    """Bounded copy of an event payload: short strings, a few list items, two levels deep."""
    if isinstance(value, str):
        return value[:TEXT_LIMIT]
    if isinstance(value, dict):
        if depth >= 2:
            return f"{{{len(value)} 项}}"
        return {str(k): compact(v, depth + 1) for k, v in list(value.items())[:12]}
    if isinstance(value, (list, tuple)):
        if depth >= 2:
            return f"[{len(value)} 项]"
        items = [compact(v, depth + 1) for v in value[:5]]
        return items + ([f"…共 {len(value)} 项"] if len(value) > 5 else [])
    return value


def table_view(output: dict[str, Any]) -> list[dict]:
    """Keep the reply's tables small enough to encrypt with the turn and show in the review page."""
    out = []
    for table in (output.get("tables") or [])[:4]:
        columns = [{"key": str(c.get("key") or "")[:40], "label": str(c.get("label") or c.get("key") or "")[:60]}
                   for c in (table.get("columns") or [])[:12]]
        rows = [
            {key: str(value if value is not None else "—")[:120] for key, value in row.items()}
            for row in (table.get("rows") or [])[:120]
        ]
        out.append({"title": str(table.get("title") or "")[:120], "columns": columns, "rows": rows})
    return out


def outcome_of(output: dict[str, Any], status: str, chain: list[dict], trace_id: str) -> dict[str, Any]:
    """One turn's result in the fields ``verify_user_episode`` reads, plus the call chain."""
    return {
        "status": output.get("status") or status,
        "safety_level": output.get("safety_level"),
        "sub_function": output.get("sub_function"),
        "reply": str(output.get("explanation") or "")[:REPLY_LIMIT],
        "domains": [s.get("domain") for s in output.get("sections") or [] if s.get("domain")],
        "tables": table_view(output),
        "charts": output.get("charts") or [],
        "trace_id": trace_id,
        "call_chain": chain,
        # Full memory view after the turn, so an admin replay can start from the same long-term
        # memory instead of an empty store. The call chain keeps only a compact display copy.
        "memory": output.get("memory"),
    }


def _risk_view_from_line(line: str, owner: str) -> dict | None:
    """Rebuild the minimal memory doc from the Steward's risk line (old units only)."""
    match = RISK_LINE.search(line or "")
    if not match:
        return None
    level_cn, assessed_at, expires_on = match.groups()
    level = RISK_LEVEL_KEYS.get(level_cn)
    if not level:
        return None
    return {
        "version": 1, "owner": owner, "facts": {}, "preferences": [], "declined": [],
        "domain_state": {"financial": {"risk_assessment": {
            "level": level, "level_cn": level_cn,
            "assessed_at": assessed_at, "expires_on": expires_on,
        }}},
    }


def safe_record(log: ConversationLog, **fields) -> str | None:
    """Write without ever breaking the chat: a failed write is reported and skipped."""
    try:
        return log.record_turn(**fields)
    except (StoreError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"对话记录写入失败：{type(exc).__name__}", file=sys.stderr)
        return None
