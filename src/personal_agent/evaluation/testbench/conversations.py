"""Stage B (测试/持续改进): user conversations with the Steward, problem episodes, optional
feedback, automatic delivery-failure detection and user batches for the Optimizer.

* Every conversation is bound to the version that was *approved when it started*; a later
  version switch never changes a running conversation (§7.3).
* Each user turn is assigned to a problem episode (rules first, HY4 Verifier second, low
  confidence → ``needs_review``; never silently merged). Changing topic seals the previous one.
* Feedback is optional (可用 / 不可用 / 跳过, reason and improvement may be empty). On sealing:
  feedback given → verified and kept; no feedback + successful delivery → body dropped after the
  feedback window; no feedback + failed delivery → automatic failure, the Verifier analyses it.
* Samples run against isolated in-memory health profile / memory stores, never the real ones.
  Episode files are local (``artifacts/``, gitignored, mode 0600) and purged by TTL.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from personal_agent.evaluation.testbench.adapters import Recorder, path_steps
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.verification.grouping import classify_boundary
from personal_agent.verification.summary import USER_BATCH, summarize_batch
from personal_agent.verification.user_episode import retention, verify_user_episode

SESSION_ID = re.compile(r"^s-[a-f0-9]{16}$")
EPISODE_ID = re.compile(r"^e-[a-f0-9]{12}$")
BATCH_ID = re.compile(r"^u-\d{8}-\d{6}-[a-f0-9]{4}$")
FEEDBACK_WINDOW = timedelta(hours=24)
BATCH_MAX_AGE = timedelta(hours=24)
RATINGS = {"usable", "unusable", "skip"}
MAX_TEXT = 4000


def now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


class ConversationError(ValueError):
    pass


class ConversationManager:
    def __init__(self, repo: Path, *, versions, adapter_for, judge_factory) -> None:
        """adapter_for(version_id) -> adapter with async chat_turn/chat_state/chat_close."""
        self.repo = repo
        self.versions = versions
        self.adapter_for = adapter_for
        self.judge_factory = judge_factory
        self.root = repo / "artifacts" / "testbench" / "conversations"
        (self.root / "episodes").mkdir(parents=True, exist_ok=True)
        (self.root / "sessions").mkdir(parents=True, exist_ok=True)
        (self.root / "batches").mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ storage
    def _write(self, path: Path, payload: dict) -> None:
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        os.replace(tmp, path)

    def _read(self, path: Path) -> dict:
        if not path.is_file():
            raise ConversationError("记录不存在或已按保留策略删除")
        return json.loads(path.read_text(encoding="utf-8"))

    def _session_path(self, session_id: str) -> Path:
        if not SESSION_ID.match(session_id or ""):
            raise ConversationError("非法会话ID")
        return self.root / "sessions" / f"{session_id}.json"

    def _episode_path(self, episode_id: str) -> Path:
        if not EPISODE_ID.match(episode_id or ""):
            raise ConversationError("非法问题ID")
        return self.root / "episodes" / f"{episode_id}.json"

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(session_id, threading.Lock())

    # ------------------------------------------------------------------ sessions
    def create(self) -> dict:
        version_id = self.versions.default_version("approved")
        session = {
            "session_id": f"s-{secrets.token_hex(8)}",
            "version_id": version_id,
            "created_at": iso(now()),
            "episodes": [],
            "closed": False,
        }
        self._write(self._session_path(session["session_id"]), session)
        return session

    def get_session(self, session_id: str) -> dict:
        session = self._read(self._session_path(session_id))
        episodes = []
        for eid in session["episodes"]:
            try:
                episodes.append(self._episode_view(self._read(self._episode_path(eid))))
            except ConversationError:
                episodes.append({"episode_id": eid, "purged": True})
        return session | {"episodes": episodes}

    def list_sessions(self) -> list[dict]:
        out = []
        for path in sorted((self.root / "sessions").glob("s-*.json"), reverse=True)[:100]:
            try:
                session = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({k: session.get(k) for k in ("session_id", "version_id", "created_at", "closed")}
                       | {"episodes": len(session.get("episodes", []))})
        return out

    @staticmethod
    def _episode_view(episode: dict) -> dict:
        verification = episode.get("verification") or {}
        return {k: episode.get(k) for k in (
            "episode_id", "goal_summary", "turns", "sealed", "sealed_at", "feedback", "needs_review",
            "pending_ask", "retention", "boundaries", "version_id")} | {
            "verdict": verification.get("verdict"),
            "attribution": verification.get("primary_attribution"),
            "auto_failed": verification.get("auto_failed", False),
            "cause": verification.get("cause", ""),
            "last_status": ((episode.get("outcomes") or [{}])[-1]).get("status"),
        }

    # ------------------------------------------------------------------ judge
    def _judge(self):
        client, _info = self.judge_factory()
        if client is None:
            return None

        async def call(system: str, user: str) -> str:
            response = await client.complete(ModelRequest(
                role="verifier",
                messages=[Message(role="system", content=system), Message(role="user", content=user)],
                response_format={"type": "json_object"},
                params={"temperature": 0, "max_tokens": 3000, "reasoning_effort": "no_think"},
            ))
            return response.content or ""

        return call

    # ------------------------------------------------------------------ turns
    def turn(self, session_id: str, body: dict) -> dict:
        text = str(body.get("text") or "").strip()[:MAX_TEXT]
        answers = body.get("answers") or None
        if answers is not None:
            if not isinstance(answers, dict) or len(answers) > 30:
                raise ConversationError("answers 必须是不超过 30 项的对象")
            answers = {str(k)[:80]: v if isinstance(v, (int, float)) else str(v)[:1000]
                       for k, v in answers.items()}
        ask_id = str(body.get("ask_id") or "")[:60] or None
        if not text and not answers:
            raise ConversationError("消息为空")
        lock = self._session_lock(session_id)
        if not lock.acquire(blocking=False):
            raise ConversationError("该会话还在处理上一条消息")
        try:
            return asyncio.run(self._turn(session_id, text, answers, ask_id))
        finally:
            lock.release()

    async def _turn(self, session_id: str, text: str, answers, ask_id) -> dict:
        session = self._read(self._session_path(session_id))
        if session.get("closed"):
            raise ConversationError("会话已结束，请新开会话")
        episodes = [self._read(self._episode_path(e)) for e in session["episodes"][-6:]
                    if self._episode_path(e).is_file()]
        judge = self._judge()
        boundary = await classify_boundary(
            {"text": text, "ask_id": ask_id},
            [self._boundary_view(e) for e in episodes],
            judge,
        )
        target = None
        if boundary.action in {"continue", "resume_problem", "uncertain"} and boundary.episode_id:
            target = next((e for e in episodes if e["episode_id"] == boundary.episode_id), None)
        if target is not None and target.get("sealed"):
            target["sealed"] = False  # resumed problem: a new answer revision, history kept
            target["reopened_at"] = iso(now())
        to_seal = []
        if target is None:
            to_seal = [e for e in episodes if not e.get("sealed")]
            target = self._new_episode(session, text, boundary.goal_summary)
            session["episodes"].append(target["episode_id"])
        target.setdefault("boundaries", []).append(
            {"action": boundary.action, "confidence": boundary.confidence, "reason": boundary.reason,
             "method": boundary.method, "at": iso(now())})
        if boundary.action in {"uncertain", "split_message"}:
            target["needs_review"] = True
        adapter = self.adapter_for(session["version_id"])
        recorder = Recorder()
        started = time.perf_counter()
        try:
            outcome = await adapter.chat_turn(session_id, recorder, text=text, answers=answers)
            out = outcome.model_dump()
        except Exception as exc:  # noqa: BLE001 - a failed delivery is data, not a crash
            out = {"status": "fail", "error_kind": "infra", "error": f"{type(exc).__name__}"[:200],
                   "reply": "", "path_steps": path_steps(recorder.snapshot())}
        out["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
        out.pop("state", None)
        target["turns"].append({"role": "user", "text": text, "answers": answers or {}, "at": iso(now())})
        target["turns"].append({"role": "steward", "text": out.get("reply") or "", "status": out.get("status"),
                                "at": iso(now())})
        target.setdefault("outcomes", []).append(out)
        target["pending_ask"] = out.get("ask")
        target["last_activity"] = iso(now())
        self._write(self._episode_path(target["episode_id"]), target)
        self._write(self._session_path(session_id), session)
        for episode in to_seal:
            await self._seal(episode, judge)
        return {
            "episode_id": target["episode_id"],
            "boundary": {"action": boundary.action, "confidence": boundary.confidence,
                         "reason": boundary.reason},
            "reply": out.get("reply") or "",
            "status": out.get("status"),
            "ask": out.get("ask"),
            "error": out.get("error") or "",
            "sealed": [e["episode_id"] for e in to_seal],
        }

    def _boundary_view(self, episode: dict) -> dict:
        return {
            "episode_id": episode["episode_id"],
            "goal_summary": episode.get("goal_summary", ""),
            "pending_ask_id": (episode.get("pending_ask") or {}).get("ask_id"),
            "sealed": bool(episode.get("sealed")),
            "last_turns": [t.get("text", "")[:300] for t in episode.get("turns", [])[-4:]],
        }

    def _new_episode(self, session: dict, text: str, goal: str) -> dict:
        return {
            "episode_id": f"e-{secrets.token_hex(6)}",
            "session_id": session["session_id"],
            "version_id": session["version_id"],
            "goal_summary": (goal or text)[:80],
            "created_at": iso(now()),
            "turns": [],
            "outcomes": [],
            "sealed": False,
            "feedback": None,
        }

    # ------------------------------------------------------------------ sealing / feedback
    async def _seal(self, episode: dict, judge) -> dict:
        if not episode.get("outcomes"):
            return episode
        episode["verification"] = await verify_user_episode(episode, judge)
        episode["sealed"] = True
        episode["sealed_at"] = iso(now())
        episode["retention"] = retention(episode)
        self._write(self._episode_path(episode["episode_id"]), episode)
        return episode

    def end(self, session_id: str) -> dict:
        """Explicit end: seal all open episodes and release the isolated conversation state."""
        session = self._read(self._session_path(session_id))
        judge = self._judge()

        async def run() -> list[str]:
            sealed = []
            for eid in session["episodes"]:
                path = self._episode_path(eid)
                if path.is_file():
                    episode = self._read(path)
                    if not episode.get("sealed"):
                        await self._seal(episode, judge)
                        sealed.append(eid)
            try:
                await self.adapter_for(session["version_id"]).chat_close(session_id)
            except Exception as exc:  # noqa: BLE001 - best effort; the worker may be gone
                session["close_error"] = type(exc).__name__
            return sealed

        sealed = asyncio.run(run())
        session["closed"] = True
        self._write(self._session_path(session_id), session)
        return {"sealed": sealed}

    def feedback(self, episode_id: str, body: dict) -> dict:
        rating = str(body.get("rating") or "")
        if rating not in RATINGS:
            raise ConversationError("评价只能是 可用/不可用/跳过")
        episode = self._read(self._episode_path(episode_id))
        sealed_at = parse_iso(episode.get("sealed_at"))
        if sealed_at and now() - sealed_at > FEEDBACK_WINDOW:
            raise ConversationError("已超过反馈窗口")
        episode["feedback"] = {
            "rating": rating,
            "reason": str(body.get("reason") or "")[:1000],
            "improvement": str(body.get("improvement") or "")[:1000],
            "at": iso(now()),
            "answer_revision": len(episode.get("outcomes") or []),
        }
        if episode.get("sealed"):
            previous = episode.get("verification")
            episode.setdefault("verification_history", []).append(previous)
            episode["verification"] = asyncio.run(verify_user_episode(episode, self._judge()))
            episode["retention"] = retention(episode)
        self._write(self._episode_path(episode_id), episode)
        return self._episode_view(episode)

    def calibrate(self, episode_id: str, body: dict) -> dict:
        """Human boundary calibration: edit goal summary / clear needs_review (audited)."""
        episode = self._read(self._episode_path(episode_id))
        audit = {"at": iso(now()), "before": {"goal_summary": episode.get("goal_summary"),
                                              "needs_review": episode.get("needs_review", False)}}
        if "goal_summary" in body:
            episode["goal_summary"] = str(body["goal_summary"])[:80]
        if body.get("reviewed"):
            episode["needs_review"] = False
        episode.setdefault("calibrations", []).append(audit)
        self._write(self._episode_path(episode_id), episode)
        return self._episode_view(episode)

    # ------------------------------------------------------------------ retention / batches
    def purge(self) -> int:
        """Drop bodies of successful, un-rated episodes after the feedback window."""
        removed = 0
        for path in (self.root / "episodes").glob("e-*.json"):
            try:
                episode = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            sealed_at = parse_iso(episode.get("sealed_at"))
            if not sealed_at or now() - sealed_at <= FEEDBACK_WINDOW:
                continue
            if retention(episode) == "drop":
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def _batchable(self) -> list[dict]:
        out = []
        for path in sorted((self.root / "episodes").glob("e-*.json")):
            episode = json.loads(path.read_text(encoding="utf-8"))
            if episode.get("sealed") and episode.get("retention") == "keep" and not episode.get("batch_id") \
                    and not episode.get("needs_review"):
                out.append(episode)
        return out

    def batch_status(self) -> dict:
        ready = self._batchable()
        oldest = min((parse_iso(e["sealed_at"]) for e in ready), default=None)
        due = len(ready) >= USER_BATCH or bool(oldest and now() - oldest >= BATCH_MAX_AGE)
        review = sum(1 for p in (self.root / "episodes").glob("e-*.json")
                     if json.loads(p.read_text(encoding="utf-8")).get("needs_review"))
        return {"ready": len(ready), "due": due, "batch_size": USER_BATCH, "needs_review": review,
                "batches": sorted(p.stem for p in (self.root / "batches").glob("u-*.json"))[-20:]}

    @staticmethod
    def as_record(episode: dict) -> dict:
        """Shape a user episode like a run record so the Verifier summary code is shared."""
        outcome = dict((episode.get("outcomes") or [{}])[-1])
        outcome["turns"] = [{"role": t["role"], "text": t.get("text", "")[:500]} for t in episode["turns"]]
        first = next((t["text"] for t in episode["turns"] if t["role"] == "user"), "")
        verification = episode.get("verification") or {}
        return {
            "case": {
                "case_id": episode["episode_id"],
                "family_id": episode["episode_id"],
                "ability": outcome.get("sub_function") or "user",
                "case_type": "用户问题",
                "user_input": first[:500],
                "goal_text": episode.get("goal_summary") or first[:200],
                "split": "user",
            },
            "outcome": outcome,
            "verification": verification | {"user_feedback": episode.get("feedback")},
        }

    def make_batch(self, *, force: bool = False) -> dict:
        status = self.batch_status()
        if not status["ready"]:
            raise ConversationError("没有可形成 batch 的用户问题样本")
        if not status["due"] and not force:
            raise ConversationError(f"样本不足（{status['ready']}/{USER_BATCH}）且未满 24 小时；可选择仅诊断")
        episodes = self._batchable()[:USER_BATCH]
        batch_id = f"u-{now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        summary = summarize_batch([self.as_record(e) for e in episodes], batch_id=batch_id, source="user")
        summary["complete"] = True
        summary["low_sample"] = len(episodes) < USER_BATCH
        summary["episodes"] = [e["episode_id"] for e in episodes]
        summary["created_at"] = iso(now())
        self._write(self.root / "batches" / f"{batch_id}.json", summary)
        for episode in episodes:
            episode["batch_id"] = batch_id
            self._write(self._episode_path(episode["episode_id"]), episode)
        return summary

    def load_batch(self, batch_id: str) -> dict:
        if not BATCH_ID.match(batch_id or ""):
            raise ConversationError("非法 batch ID")
        return self._read(self.root / "batches" / f"{batch_id}.json")
