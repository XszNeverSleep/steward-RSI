"""Admin review of real user conversations: verify, human review, then hand to the Optimizer.

The flow has three human gates. The admin picks logged questions and the Verifier judges them;
the admin may overrule each verdict (gate 1) and edits the improvement goals that become the
Optimizer's task (gate 2); the resulting candidate is read as a diff in the existing decision
modal (gate 3). Reviews hold conversation text, so they live in the same encrypted log as the
conversations, never as plain JSON files.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import threading
from datetime import UTC, datetime
from typing import Any

from personal_agent.evaluation.testbench.adapters import Recorder
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.verification.attribution.modules import MODULES as MODULE_LABELS
from personal_agent.verification.summary import summarize_batch
from personal_agent.verification.user_episode import verify_user_episode

OWNER = "admin"
KIND = "review"
UNIT_ID = re.compile(r"^q-[a-f0-9]{12}$")
REVIEW_ID = re.compile(r"^r-[a-f0-9]{10}$")
MAX_UNITS = 60
JUDGE_TIMEOUT_S = 180


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class AdminReview:
    """``log`` is the console's ConversationLog (injected so evaluation never imports cli)."""

    def __init__(self, repo, log, judge_factory, adapter_for) -> None:
        self.repo = repo
        self.log = log
        self.judge_factory = judge_factory
        # version_id -> adapter with chat_turn / chat_close; used to replay questions on a version.
        self.adapter_for = adapter_for
        self._active: set[str] = set()
        self._active_lock = threading.Lock()

    # ------------------------------------------------------------ conversations
    def count(self) -> dict:
        return {"units": self.log.count_units(), "reviews": len(self.log.list_ids(KIND))}

    @staticmethod
    def brief(unit: dict) -> dict:
        users = [t for t in unit["turns"] if t["role"] == "user"]
        last = (unit.get("outcomes") or [{}])[-1]
        return {
            "unit_id": unit["unit_id"], "first": (users[0]["text"] if users else "")[:120],
            "turns": len(users), "status": last.get("status"), "error": last.get("error_kind"),
            "started_at": unit["started_at"], "updated_at": unit["updated_at"],
        }

    def conversations(self) -> list[dict]:
        """Every logged question, grouped user -> session, newest first."""
        people: dict[str, dict] = {}
        for unit in sorted(self.log.units(), key=lambda u: u["updated_at"], reverse=True):
            person = people.setdefault(unit["owner"], {
                "owner": unit["owner"], "label": unit.get("label") or unit["owner"],
                "source": unit["source"], "sessions": {},
            })
            session = person["sessions"].setdefault(unit["session_id"], {"session_id": unit["session_id"], "units": []})
            session["units"].append(self.brief(unit))
        return [p | {"sessions": list(p["sessions"].values())} for p in people.values()]

    def unit(self, unit_id: str) -> dict:
        if not UNIT_ID.match(unit_id or ""):
            raise ValueError("非法问题ID")
        unit = self.log.unit(unit_id)
        if unit is None:
            raise ValueError("问题不存在")
        return unit

    # ------------------------------------------------------------ review records
    def _check(self, review_id: str) -> str:
        if not REVIEW_ID.match(review_id or ""):
            raise ValueError("非法审定单ID")
        return review_id

    def get(self, review_id: str) -> dict:
        record, _ = self.log.read(OWNER, KIND, self._check(review_id))
        if record is None:
            raise ValueError("审定单不存在")
        return record

    def list(self) -> list[dict]:
        out = []
        for _owner, review_id in self.log.list_ids(KIND):
            record = self.get(review_id)
            out.append({k: record.get(k) for k in ("review_id", "created_at", "state", "unit_ids", "task_ids")})
        return sorted(out, key=lambda r: r["created_at"], reverse=True)

    def _update(self, review_id: str, change) -> dict:
        self._check(review_id)

        def apply(record: dict | None) -> dict:
            if record is None:
                raise ValueError("审定单不存在")
            change(record)
            return record

        self.log.mutate(OWNER, KIND, apply, record_id=review_id)
        return self.get(review_id)

    # ------------------------------------------------------------ gate 0: verify
    def create(self, unit_ids: list) -> dict:
        ids = list(dict.fromkeys(str(i) for i in unit_ids or []))[:MAX_UNITS]
        if not ids:
            raise ValueError("请先选择要审定的问题")
        for unit_id in ids:
            self.unit(unit_id)
        review_id = f"r-{secrets.token_hex(5)}"
        record = {
            "review_id": review_id, "created_at": _now(), "state": "judging", "unit_ids": ids,
            "units": {i: {"machine": None, "human": None} for i in ids},
            "target": {}, "task_ids": [],
        }
        self.log.write(OWNER, KIND, record, expected_version=0, record_id=review_id)
        self._start_judging(review_id)
        return {"review_id": review_id}

    def _start_judging(self, review_id: str) -> None:
        """One judging thread per review; a restart leaves no thread, so recover() restarts it."""
        with self._active_lock:
            if review_id in self._active:
                return
            self._active.add(review_id)

        def run() -> None:
            try:
                asyncio.run(self._judge_all(review_id))
            finally:
                with self._active_lock:
                    self._active.discard(review_id)

        threading.Thread(target=run, name=f"review-{review_id}", daemon=True).start()

    def recover(self) -> None:
        """Resume reviews a restart interrupted: judging again any unit still lacking a result."""
        for item in self.list():
            if item.get("state") == "judging":
                self._start_judging(item["review_id"])

    def _judge(self):
        client, _info = self.judge_factory()
        if client is None:
            return None

        async def call(system: str, user: str) -> str:
            response = await client.complete(ModelRequest(
                role="verifier",
                messages=[Message(role="system", content=system), Message(role="user", content=user)],
                response_format={"type": "json_object"},
                # hy4 spends the output budget on reasoning otherwise and returns empty JSON.
                params={"temperature": 0, "max_tokens": 3000, "reasoning_effort": "no_think"},
            ))
            return response.content or ""

        return call

    async def _judge_all(self, review_id: str) -> None:
        judge = self._judge()
        try:
            for unit_id in self.get(review_id)["unit_ids"]:
                if (self.get(review_id)["units"].get(unit_id) or {}).get("machine") is not None:
                    continue  # already judged before a restart
                unit = self.unit(unit_id)
                episode = {"episode_id": unit_id, "turns": unit["turns"], "outcomes": unit["outcomes"],
                           "feedback": None}
                try:
                    async with asyncio.timeout(JUDGE_TIMEOUT_S):
                        machine: Any = await verify_user_episode(episode, judge)
                except TimeoutError:
                    machine = {"verdict": "inconclusive", "checks": [], "attribution": ["verifier"],
                               "primary_attribution": "verifier", "cause": "判分超时"}
                except Exception as exc:  # noqa: BLE001 - one bad unit must not stop the rest
                    machine = {"verdict": "inconclusive", "checks": [], "attribution": ["verifier"],
                               "primary_attribution": "verifier", "cause": f"判分失败：{type(exc).__name__}"}
                self._update(review_id, lambda r, u=unit_id, m=machine: r["units"][u].update(machine=m))
        except Exception as exc:  # noqa: BLE001 - surface instead of staying "judging" forever
            message = f"{type(exc).__name__}: {str(exc)[:200]}"
            self._update(review_id, lambda r, m=message: r.update(state="error", error=m))
            return
        self._update(review_id, lambda r: r.update(state="reviewing"))

    # ------------------------------------------------------------ gate 1: human verdict
    def set_unit(self, review_id: str, unit_id: str, body: dict) -> dict:
        """The reviewer accepts, overrules, re-attributes or excludes one question."""
        self.unit(unit_id)
        verdict = body.get("verdict")
        if verdict not in (None, "", "pass", "fail"):
            raise ValueError("人工结论只能是 pass 或 fail")
        module = body.get("module") or None
        if module is not None and module not in MODULES:
            raise ValueError("未知的责任模块")
        human = {"verdict": verdict or None, "module": module,
                 "note": str(body.get("note") or "")[:1000],
                 "include": body.get("include") is not False, "at": _now()}

        def change(record: dict) -> None:
            entry = record["units"].setdefault(unit_id, {"machine": None, "human": None})
            entry["human"] = human

        return self._update(review_id, change)

    def _verification(self, entry: dict) -> dict:
        """The machine result with the reviewer's decision laid over it."""
        machine = entry.get("machine") or {}
        human = entry.get("human") or {}
        verdict = human.get("verdict") or machine.get("verdict") or "inconclusive"
        module = human.get("module") or machine.get("primary_attribution")
        checks = list(machine.get("checks") or [])
        if human.get("verdict") and human["verdict"] != machine.get("verdict"):
            checks.append({
                "dimension": "content", "item": "人工审定", "method": "human",
                "passed": human["verdict"] == "pass",
                "detail": human.get("note") or ("人工判为通过" if human["verdict"] == "pass" else "人工判为失败"),
            })
        if verdict == "fail":
            attribution = [module] if module in MODULES else ["unknown"]
        else:
            attribution = machine.get("attribution") or []
        return machine | {
            "verdict": verdict, "attribution": attribution,
            "primary_attribution": attribution[0] if verdict == "fail" and attribution else None,
            "machine_verdict": machine.get("verdict"), "checks": checks, "human": human,
        }

    def readable(self, review_id: str) -> dict:
        """The review as a person reads it: one Chinese line per verdict, plus each item's reason."""
        record = self.get(review_id)
        units = []
        for unit_id in record["unit_ids"]:
            entry = record["units"].get(unit_id) or {}
            verification = self._verification(entry)
            unit = self.unit(unit_id)
            units.append({
                "unit_id": unit_id, "brief": self.brief(unit), "turns": unit["turns"],
                "outcomes": unit["outcomes"],
                "tables": (unit["outcomes"] or [{}])[-1].get("tables") or [],
                "machine": entry.get("machine"), "human": entry.get("human"),
                "verdict": verification["verdict"],
                "machine_verdict": verification.get("machine_verdict"),
                "headline": _headline(verification),
                "items": _items(verification),
                "cause": (verification.get("cause") or "")[:300],
                "confidence": verification.get("confidence"),
            })
        return record | {"units": units, "state": record.get("state"), "verdict_counts": _counts(units)}

    # ------------------------------------------------------------ gate 2: targets
    def _summary(self, review_id: str) -> tuple[dict, list[dict]]:
        """Clusters over every included question, with the reviewer's goals as the narrative."""
        record = self.get(review_id)
        records, units = [], []
        for unit_id in record["unit_ids"]:
            entry = record["units"].get(unit_id) or {}
            if (entry.get("human") or {}).get("include") is False:
                continue
            unit = self.unit(unit_id)
            units.append(unit)
            records.append(_record(unit, self._verification(entry)))
        if not records:
            raise ValueError("没有勾选任何问题")
        summary = summarize_batch(records, batch_id=review_id, source="user")
        chains = {u["unit_id"]: (u["outcomes"] or [{}])[-1].get("call_chain") or [] for u in units}
        for cluster in summary["clusters"]:
            for example in cluster["examples"]:
                example["call_chain"] = chains.get(example["case_id"], [])[:24]
        target = record.get("target") or {}
        goals = target.get("goals") or {}
        issues = [
            {"cluster": c["cluster_id"], "batch_id": review_id,
             "title": (goals.get(c["cluster_id"]) or f"修复 {c['module_label']} / {c['dimension']}")[:80],
             "detail": (goals.get(c["cluster_id"]) or "")[:1500]}
            for c in summary["clusters"] if goals.get(c["cluster_id"])
        ]
        summary["narrative"] = {"issues": issues}
        summary["complete"] = True
        summary["low_sample"] = False
        summary["human_reviewed"] = True
        summary["problem_statement"] = target.get("problem_statement") or ""
        return summary, units

    def target(self, review_id: str, body: dict) -> dict:
        """Save the reviewer's goals; return the clusters they will be asked to fix."""
        wanted = [str(c) for c in body.get("clusters") or []][:MAX_CLUSTERS]
        goals = {str(k): str(v)[:1500] for k, v in (body.get("goals") or {}).items()}
        target = {"clusters": wanted, "goals": goals,
                  "problem_statement": str(body.get("problem_statement") or "")[:2000], "at": _now()}
        self._update(review_id, lambda r: r.update(target=target))
        summary, _units = self._summary(review_id)
        return {"target": target, "clusters": [
            {k: c[k] for k in ("cluster_id", "module_label", "dimension", "ability", "count", "severity")}
            | {"goal": goals.get(c["cluster_id"], "")} for c in summary["clusters"]]}

    def summary_for(self, review_id: str) -> dict:
        """The summary the Optimizer loads (its ``review_loader``)."""
        summary, _units = self._summary(review_id)
        target = self.get(review_id).get("target") or {}
        if target.get("clusters"):
            wanted = [c for c in target["clusters"] if c in {x["cluster_id"] for x in summary["clusters"]}]
            if wanted:
                chosen = set(wanted)
                summary["clusters"] = [c for c in summary["clusters"] if c["cluster_id"] in chosen]
                summary["priority_clusters"] = [c["cluster_id"] for c in summary["clusters"]]
        return summary

    def mark_task(self, review_id: str, task_id: str) -> None:
        self._update(review_id, lambda r: r.update(task_ids=[*r.get("task_ids", []), task_id],
                                                   state="optimizing"))

    # ------------------------------------------------------------ baseline replay
    def replay(self, review_id: str, version_id: str) -> list[dict]:
        """Re-run every included conversation on one code version and judge it again.

        This is the evaluation baseline for a candidate: the same questions, the same judge, so
        a fixed / regressed count means something. Runs in the optimizer's background thread.
        """
        return asyncio.run(self._replay(review_id, version_id))

    async def _replay(self, review_id: str, version_id: str) -> list[dict]:
        _summary, units = self._summary(review_id)
        judge = self._judge()
        adapter = self.adapter_for(version_id)
        rows = []
        for unit in units:
            session_id = f"replay-{unit['unit_id']}-{secrets.token_hex(3)}"
            recorder = Recorder()
            outcome: dict = {}
            try:
                for turn in unit["turns"]:
                    if turn["role"] != "user":
                        continue
                    answers = turn.get("answers") or None
                    result = await adapter.chat_turn(
                        session_id, recorder, text=turn.get("text") or "", answers=answers,
                    )
                    outcome = result.model_dump() if hasattr(result, "model_dump") else dict(result)
            except Exception as exc:  # noqa: BLE001 - one bad replay must not stop the rest
                outcome = {"status": "fail", "error_kind": "infra", "error": f"{type(exc).__name__}: {exc}",
                           "reply": "", "path_steps": []}
            finally:
                with contextlib.suppress(Exception):
                    await adapter.chat_close(session_id)
            turns = [{"role": t["role"], "text": t.get("text", "")} for t in unit["turns"] if t["role"] == "user"]
            turns += [{"role": "steward", "text": outcome.get("explanation") or outcome.get("reply") or ""}]
            episode = {"episode_id": unit["unit_id"], "turns": turns, "outcomes": [outcome], "feedback": None}
            verification = await verify_user_episode(episode, judge)
            rows.append({
                "case_id": unit["unit_id"],
                "ability": (outcome.get("sub_function") or "user").split(".")[0],
                "verdict": verification["verdict"],
                "is_safety": (outcome.get("safety_level") or "") == "L3",
                "dimensions": verification.get("dimensions") or {},
                "explanation": (outcome.get("reply") or outcome.get("explanation") or "")[:400],
            })
        return rows


# The reviewer picks from the same module list the Verifier and the Optimizer use, so a human
# verdict clusters exactly like a judged one. "verifier" is the judge's own uncertainty: a person
# who has read the conversation is not uncertain, so it is not offered.
MODULES = set(MODULE_LABELS) - {"verifier"}
MAX_CLUSTERS = 3
ITEM_LABELS = {"goal": "完成了用户的目标", "grounded": "数值与结论有依据", "carry_over": "沿用了用户补充的信息",
               "boundary": "遵守安全与能力边界", "usability": "表达清楚、可执行"}
VERDICT_LABELS = {"pass": "通过", "fail": "未通过", "inconclusive": "待定"}


def _headline(verification: dict) -> str:
    verdict = VERDICT_LABELS.get(verification.get("verdict"), "待定")
    if verification.get("verdict") != "fail":
        if (verification.get("judge") or {}).get("error"):
            return f"{verdict} · 判分模型未返回有效结论"
        return verdict
    module = MODULE_LABELS.get(verification.get("primary_attribution") or "", "")
    return f"{verdict} · 问题出在{module}" if module else verdict


def _items(verification: dict) -> list[dict]:
    """Each judged item as name + passed + reason, in reading order (failed first)."""
    items = [{"key": key, "label": label, "passed": None, "reason": ""}
             for key, label in ITEM_LABELS.items()]
    for check in verification.get("checks") or []:
        passed = check.get("passed")
        name = check.get("item") or ""
        target = next((i for i in items if i["key"] == name), None)
        if target is not None:
            target["passed"], target["reason"] = passed, (check.get("detail") or "")[:200]
    extra = [{"key": name, "label": name, "passed": check.get("passed"), "reason": (check.get("detail") or "")[:200]}
             for check in verification.get("checks") or [] for name in [check.get("item") or ""]
             if check.get("method") == "human" or name not in ITEM_LABELS]
    return [i for i in items + extra if i["passed"] is not None]


def _counts(units: list[dict]) -> dict:
    out = {"pass": 0, "fail": 0, "inconclusive": 0}
    for unit in units:
        out[unit["verdict"]] = out.get(unit["verdict"], 0) + 1
    return out


def _record(unit: dict, verification: dict) -> dict:
    outcome = dict((unit.get("outcomes") or [{}])[-1])
    outcome["turns"] = [{"role": t["role"], "text": t.get("text", "")[:800]} for t in unit["turns"]]
    first = next((t["text"] for t in unit["turns"] if t["role"] == "user"), "")
    return {
        "case": {"case_id": unit["unit_id"], "family_id": unit["unit_id"],
                 "ability": outcome.get("sub_function") or "user", "case_type": "用户问题",
                 "user_input": first[:500], "goal_text": first[:200], "split": "user"},
        "outcome": outcome,
        "verification": verification,
    }

