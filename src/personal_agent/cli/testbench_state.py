"""“记忆与健康档案” for the testbench: view + controlled calibration (§15).

Three clearly separated sources, never mixed:

* ``real``         — the user's real encrypted health profile and Steward long-term memory
                     (read-only by default; calibration goes through the same validated store
                     APIs with version/generation checks, never raw DB writes);
* ``conversation`` — the isolated, in-memory state of one testbench user conversation;
* ``sample``       — the before/after snapshot of an evaluation sample (in its run record).

Lives in ``cli`` (composition root) because it knows the concrete stores. The audit log stores
field names, reasons and value *hashes* only — health values are never written in plaintext.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.health.context import HealthError
from personal_agent.agents.health.schemas import ProfilePatch
from personal_agent.agents.steward.models import HEALTH_MEMORY_FIELDS, STORED_FIELDS, MemoryFact
from personal_agent.cli.console.server import PROFILE_LABELS, health_section
from personal_agent.cli.wiring import DEFAULT_OWNER, build_health_store, build_memory_store

LIST_FIELDS = {"allergies", "conditions", "medications", "exercise_limits"}


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def _memory_rows(view: dict) -> dict:
    """Financial facts live in ``facts``; Steward health form fields in domain_state.health."""
    facts = []
    for key, fact in sorted((view.get("facts") or {}).items()):
        facts.append({"key": key, "label": STORED_FIELDS.get(key, (key,))[0], "kind": "fact"} | {
            k: fact.get(k) for k in ("value", "unit", "domain", "source", "quote", "saved_at")})
    health = (view.get("domain_state") or {}).get("health") or {}
    for key, value in sorted((health.get("fields") or {}).items()):
        label, unit = HEALTH_MEMORY_FIELDS.get(key, (key, None))
        facts.append({"key": key, "label": label, "kind": "health_field", "value": value, "unit": unit,
                      "domain": "health", "source": "steward_form", "quote": "",
                      "saved_at": health.get("updated_at", "")})
    return {
        "facts": facts,
        "preferences": view.get("preferences") or [],
        "declined": view.get("declined") or [],
        "domain_state": {k: sorted(v) if isinstance(v, dict) else v
                         for k, v in (view.get("domain_state") or {}).items()},
    }


class StateInspector:
    def __init__(self, repo: Path, *, owner: str = DEFAULT_OWNER) -> None:
        self.repo = repo
        self.owner = owner
        self.audit_path = repo / "artifacts" / "testbench" / "calibration_audit.jsonl"
        self._store = None
        self._store_error = ""

    def _stores(self):
        if self._store is None and not self._store_error:
            try:
                self._store = build_health_store()
            except HealthError as exc:
                self._store_error = str(exc)[:200]
        if self._store is None:
            return None, None
        return self._store, build_memory_store(self._store, owner=self.owner)

    # ------------------------------------------------------------------ view
    def real(self) -> dict:
        store, memory = self._stores()
        if store is None:
            return {"source": "real", "error": self._store_error or "健康档案存储不可用"}
        storage = type(store).__name__
        health = health_section(store, self.owner, include_values=True)
        try:
            profile, _ = store.read_profile(self.owner)
            observations = profile.get("observations") or []
        except HealthError:
            observations = []
        return {
            "source": "real",
            "storage": storage,
            "persistent": storage != "MemoryHealthStore",
            "owner": self.owner,
            "health": health,
            "observations": observations[-50:],
            "memory": _memory_rows(memory.view()),
            "editable_fields": {k: v for k, v in PROFILE_LABELS.items()},
            "audit": self.audit_tail(),
        }

    @staticmethod
    def snapshot(state: dict | None) -> dict:
        """Render an isolated sample / conversation snapshot in the same shape as ``real``."""
        state = state or {}
        profile = state.get("health_profile") or {}
        fields = [{"key": k, "label": v, "value": profile.get(k)}
                  for k, v in PROFILE_LABELS.items() if profile.get(k) not in (None, [], "")]
        return {
            "health": {"storage": "isolated", "fields": fields, "has_profile": bool(profile)},
            "observations": (profile.get("observations") or [])[-50:],
            "memory": _memory_rows(state.get("memory") or {}),
            "pending_ask": state.get("pending_ask"),
        }

    def audit_tail(self, n: int = 30) -> list[dict]:
        if not self.audit_path.is_file():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()[-n:]
        return [json.loads(line) for line in reversed(lines) if line.strip()]

    def _audit(self, entry: dict) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry | {"at": datetime.now(UTC).isoformat(timespec="seconds"),
                                         "operator": "testbench-local"}, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ calibration
    def calibrate(self, body: dict) -> dict:
        """target: health_field | memory_fact; action: correct | remove. Needs a reason and the
        version the user saw (optimistic concurrency)."""
        if body.get("confirm") is not True:
            raise ValueError("校准需要在弹窗中确认")
        reason = str(body.get("reason") or "").strip()[:300]
        if not reason:
            raise ValueError("请填写校准理由（用户依据）")
        target, action, key = str(body.get("target")), str(body.get("action")), str(body.get("key") or "")
        store, memory = self._stores()
        if store is None:
            raise ValueError(self._store_error or "存储不可用")
        if target == "health_field":
            return self._calibrate_health(store, action, key, body, reason)
        if target == "memory_fact":
            return self._calibrate_memory(memory, action, key, body, reason)
        raise ValueError("非法校准对象")

    def _calibrate_health(self, store, action: str, key: str, body: dict, reason: str) -> dict:
        if key not in PROFILE_LABELS:
            raise ValueError("非法档案字段")
        profile, version = store.read_profile(self.owner)
        if int(body.get("expected_version", -1)) != version:
            raise ValueError("档案已变化，请刷新后再校准")
        before = profile.get(key)
        updated = dict(profile)
        if action == "remove":
            updated.pop(key, None)
        elif action == "correct":
            value = body.get("value")
            if key in LIST_FIELDS and isinstance(value, str):
                value = [x.strip() for x in value.replace("，", ",").replace("、", ",").split(",") if x.strip()]
            try:
                patch = ProfilePatch.model_validate({key: value})
            except ValidationError as exc:
                raise ValueError("字段值不合法：" + "; ".join(e["msg"] for e in exc.errors()[:3])) from exc
            updated[key] = getattr(patch, key)
        else:
            raise ValueError("非法操作")
        new_version = store.save_profile(self.owner, updated, version, store.generation(self.owner))
        self._audit({"target": "health_field", "action": action, "key": key, "reason": reason,
                     "before_hash": _digest(before), "after_hash": _digest(updated.get(key)),
                     "from_version": version, "to_version": new_version})
        return self.real()

    def _calibrate_memory(self, memory, action: str, key: str, body: dict, reason: str) -> dict:
        if action not in {"correct", "remove"}:
            raise ValueError("非法操作")
        raw = body.get("value")
        if action == "correct" and raw in ("", None):
            raise ValueError("请填写纠正后的值")
        if key in HEALTH_MEMORY_FIELDS:
            doc = memory.load()
            health = dict(doc.domain_state.get("health") or {})
            fields = dict(health.get("fields") or {})
            before = fields.get(key)
            if action == "remove":
                if key not in fields:
                    raise ValueError("记忆中没有该字段")
                fields.pop(key)
            else:
                try:
                    patch = ProfilePatch.model_validate({key: raw})
                except ValidationError as exc:
                    raise ValueError("字段值不合法：" + "; ".join(e["msg"] for e in exc.errors()[:3])) from exc
                fields[key] = getattr(patch, key)
            health.update({"fields": fields, "updated_at": datetime.now(UTC).date().isoformat()})
            doc.domain_state["health"] = health
            memory.save(doc)
        elif key in STORED_FIELDS:
            facts = memory.view().get("facts") or {}
            before = (facts.get(key) or {}).get("value")
            if action == "remove":
                if key not in facts:
                    raise ValueError("记忆中没有该事实")
                memory.forget(key)  # also blocks re-learning it from old conversations
            else:
                try:
                    value = float(raw)
                except (TypeError, ValueError) as exc:
                    raise ValueError("金额必须是数字") from exc
                doc = memory.load()
                if key in doc.declined:
                    doc.declined.remove(key)  # explicit user correction re-allows this field
                    memory.save(doc)
                memory.remember([MemoryFact(key=key, value=value, unit=STORED_FIELDS[key][1],
                                            domain="financial", source="user_calibration",
                                            quote=reason[:120])])
        else:
            raise ValueError("该字段不属于长期记忆")
        self._audit({"target": "memory_fact", "action": action, "key": key, "reason": reason,
                     "before_hash": _digest(before),
                     "after_hash": _digest(raw if action == "correct" else None)})
        return self.real()
