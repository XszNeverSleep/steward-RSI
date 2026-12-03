"""Persist allowlisted review scores, never the underlying conversation or evidence."""

from __future__ import annotations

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
    def _recent(raw: dict | None) -> list[dict]:
        cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        return [entry for entry in (raw or {}).get("reviews", []) if entry["created_at"] >= cutoff]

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
        entry = {"verdict": verdict, "pass_kind": kind, "reason_code": reason, "turns": turns,
                 "task_state": state, "clarify_passes": clarify_passes,
                 "created_at": datetime.now(UTC).isoformat()}
        self.store.mutate(owner, KIND, lambda raw: {"reviews": [entry, *self._recent(raw)][:50]})
        return entry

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
