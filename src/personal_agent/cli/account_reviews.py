"""Persist allowlisted review scores, never the underlying conversation or evidence."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections import Counter
from datetime import UTC, datetime, timedelta

from personal_agent.runtime.storage.encrypted import EncryptedJsonStore

KIND = "account_review"
REASONS = {
    "pass": {"clarification_passed", "answer_passed"},
    "fail": {"delivery_error", "bmi_mismatch", "clarification_failed", "answer_failed", "unnecessary_clarification"},
    "inconclusive": {"insufficient_evidence", "judge_unavailable", "judge_error"},
}


class AccountReviews:
    def __init__(self, store: EncryptedJsonStore):
        self.store = store

    @staticmethod
    def _with_id(entry: dict) -> dict:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and re.fullmatch(r"r-[0-9a-f]{16}", entry["id"]):
            return entry
        stamp = entry.get("created_at", "") if isinstance(entry, dict) else ""
        seed = f"{stamp}|{entry.get('verdict', '')}|{entry.get('reason_code', '')}|{entry.get('turns', '')}"
        return dict(entry, id="r-" + hashlib.sha256(seed.encode()).hexdigest()[:16])

    @staticmethod
    def _recent(raw: dict | None) -> list[dict]:
        cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        rows = (raw or {}).get("reviews", [])
        return [AccountReviews._with_id(entry) for entry in rows
                if isinstance(entry, dict) and isinstance(entry.get("created_at"), str)
                and entry["created_at"] >= cutoff]

    def add(self, owner: str, report: dict) -> dict:
        verdict, kind, reason, turns = (report.get(k) for k in ("verdict", "pass_kind", "reason_code", "turns"))
        if verdict not in REASONS or reason not in REASONS[verdict] or type(turns) is not int or not 1 <= turns <= 6:
            raise ValueError("无效的评测结论")
        if (verdict == "pass" and kind != ("clarify" if reason == "clarification_passed" else "answer")) or (
            verdict != "pass" and kind is not None
        ):
            raise ValueError("无效的通过类型")
        state = report.get("task_state")
        clarify_passes = report.get("clarify_passes")
        if state not in {"awaiting_input", "answered", "ended"} or type(clarify_passes) is not int or not 0 <= clarify_passes <= turns:
            raise ValueError("无效的任务进度")
        entry = {"id": "r-" + secrets.token_hex(8), "verdict": verdict, "pass_kind": kind,
                 "reason_code": reason, "turns": turns, "task_state": state,
                 "clarify_passes": clarify_passes, "created_at": datetime.now(UTC).isoformat()}
        self.store.mutate(owner, KIND, lambda raw: {"reviews": [entry, *self._recent(raw)][:50]})
        return entry

    def get(self, owner: str, review_id: str) -> dict | None:
        raw, _ = self.store.read(owner, KIND)
        return next((entry for entry in self._recent(raw) if entry["id"] == review_id), None)

    def list(self, owner: str) -> list[dict]:
        raw, _ = self.store.read(owner, KIND)
        return self._recent(raw)

    def clear(self, owner: str) -> None:
        with self.store._connection() as db:
            db.execute("DELETE FROM records WHERE owner = ? AND kind = ?", (owner, KIND))

    def aggregate(self) -> dict | None:
        results: list[dict] = []
        users = 0
        with self.store._connection() as db:
            rows = db.execute("SELECT owner, id, version, payload FROM records WHERE kind = ?", (KIND,))
            for owner, record_id, version, payload in rows:
                batch = self._recent(self.store._decrypt(payload, self.store._aad(owner, KIND, record_id, version)))
                if batch:
                    users += 1
                    results.extend(batch)
        if users < 2:
            return None
        return {"users": users, "total": len(results), "verdicts": dict(Counter(r["verdict"] for r in results)),
                "pass_clarify": sum(r["pass_kind"] == "clarify" for r in results),
                "pass_answer": sum(r["pass_kind"] == "answer" for r in results)}
