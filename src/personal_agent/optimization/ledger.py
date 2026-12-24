"""Persistent cross-round failure ledger for RSI clusters: negative memory, cooldown and escalation.

Records why each problem cluster failed in previous RSI / Optimizer rounds so future attempts do
not repeat the same dead-end hypothesis. When a cluster fails repeatedly (or repeatedly hits
forbidden/protected scope), it is escalated for human intervention and excluded from automatic
cluster selection until reset.

State lives in ``artifacts/testbench/rsi/failure_ledger.json`` (atomic replace + file lock).
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_ESCALATION_THRESHOLD = 3
DEFAULT_SCOPE_ESCALATION_THRESHOLD = 2
MAX_ATTEMPTS_PER_CLUSTER = 12
FAILURE_KINDS = frozenset({"guard_scope", "test_fail", "no_patch", "no_effect", "regression", "infra"})


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _escalation_reason(kind_history: list[str], *, scope_triggered: bool) -> str:
    if scope_triggered:
        return "多次触及受保护范围，疑似根因在可修改范围之外，需人工架构介入"
    dominant = Counter(kind_history).most_common(1)[0][0] if kind_history else ""
    if dominant == "no_effect":
        return "连续多次修改未修复目标样本，疑似归因/上下文偏差、样本标注歧义或产品能力缺失，建议人工排查"
    if dominant == "regression":
        return "连续多次修复伴随退化（拆东墙补西墙），建议人工设计结构性方案"
    if dominant == "test_fail":
        return "连续多次触发自动测试失败，疑似与既有不变量冲突，需人工确认测试预期或边界"
    if dominant == "guard_scope":
        return "多次触及受保护范围，疑似根因在可修改范围之外，需人工架构介入"
    return "连续多次自动优化未产生有效提升，已暂停自动尝试并升级转人工"


class FailureLedger:
    """Thread- and process-safe failure memory keyed by Verifier ``cluster_id``."""

    def __init__(
        self,
        repo: Path,
        *,
        path: Path | None = None,
        escalation_threshold: int = DEFAULT_ESCALATION_THRESHOLD,
        scope_escalation_threshold: int = DEFAULT_SCOPE_ESCALATION_THRESHOLD,
    ) -> None:
        self.repo = repo
        self.path = path if path is not None else repo / "artifacts" / "testbench" / "rsi" / "failure_ledger.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.escalation_threshold = max(1, int(escalation_threshold))
        self.scope_escalation_threshold = max(1, int(scope_escalation_threshold))
        self._lock = threading.RLock()

    @contextmanager
    def _locked(self):
        with self._lock, (self.path.parent / ".failure_ledger.lock").open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read(self) -> dict:
        if not self.path.is_file():
            return {"version": 1, "clusters": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "clusters": {}}
        if not isinstance(data, dict) or not isinstance(data.get("clusters"), dict):
            return {"version": 1, "clusters": {}}
        return data

    def _write(self, state: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self.path)

    def _entry(self, state: dict, cluster: dict) -> dict:
        cid = str(cluster["cluster_id"])
        entry = state["clusters"].setdefault(
            cid,
            {
                "cluster_id": cid,
                "module": cluster.get("module", ""),
                "module_label": cluster.get("module_label", ""),
                "dimension": cluster.get("dimension", ""),
                "ability": cluster.get("ability", ""),
                "consecutive_failures": 0,
                "total_failures": 0,
                "total_infra_failures": 0,
                "total_successes": 0,
                "escalated": False,
                "escalation_reason": "",
                "last_outcome": "",
                "updated_at": now_iso(),
                "attempts": [],
            },
        )
        for field in ("module", "module_label", "dimension", "ability"):
            if cluster.get(field):
                entry[field] = cluster[field]
        return entry

    def record_failure(
        self,
        cluster: dict,
        *,
        source: str,
        ref_id: str,
        parent_version: str,
        kind: str,
        hypothesis: str = "",
        changed_paths: list[str] | None = None,
        reason: str = "",
        fixed_targets: list[str] | None = None,
        regressed: list[str] | None = None,
    ) -> dict:
        clean_kind = kind if kind in FAILURE_KINDS else "no_patch"
        attempt = {
            "at": now_iso(),
            "outcome": "failure",
            "source": source,
            "ref_id": ref_id,
            "parent_version": parent_version,
            "kind": clean_kind,
            "hypothesis": (hypothesis or "")[:300],
            "changed_paths": list(changed_paths or [])[:10],
            "reason": (reason or "")[:300],
            "fixed_targets": list(fixed_targets or [])[:8],
            "regressed": list(regressed or [])[:8],
        }
        with self._locked():
            state = self._read()
            entry = self._entry(state, cluster)
            entry["attempts"] = (entry.get("attempts") or [])[-(MAX_ATTEMPTS_PER_CLUSTER - 1):] + [attempt]
            entry["last_outcome"] = clean_kind
            entry["updated_at"] = attempt["at"]
            if clean_kind == "infra":
                entry["total_infra_failures"] = int(entry.get("total_infra_failures", 0)) + 1
            else:
                entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0)) + 1
                entry["total_failures"] = int(entry.get("total_failures", 0)) + 1
                recent_non_infra = [
                    a["kind"]
                    for a in entry["attempts"]
                    if a.get("outcome") == "failure" and a.get("kind") != "infra"
                ]
                trailing_scope = 0
                for k in reversed(recent_non_infra):
                    if k == "guard_scope":
                        trailing_scope += 1
                    else:
                        break
                scope_triggered = trailing_scope >= self.scope_escalation_threshold
                if scope_triggered or entry["consecutive_failures"] >= self.escalation_threshold:
                    entry["escalated"] = True
                    entry["escalation_reason"] = _escalation_reason(
                        recent_non_infra[-entry["consecutive_failures"]:],
                        scope_triggered=scope_triggered,
                    )
            self._write(state)
            return dict(entry)

    def record_success(
        self,
        cluster: dict,
        *,
        source: str,
        ref_id: str,
        parent_version: str,
        commit: str = "",
        hypothesis: str = "",
    ) -> dict:
        event = {
            "at": now_iso(),
            "outcome": "success",
            "source": source,
            "ref_id": ref_id,
            "parent_version": parent_version,
            "commit": (commit or "")[:12],
            "hypothesis": (hypothesis or "")[:300],
        }
        with self._locked():
            state = self._read()
            entry = self._entry(state, cluster)
            entry["attempts"] = (entry.get("attempts") or [])[-(MAX_ATTEMPTS_PER_CLUSTER - 1):] + [event]
            entry["consecutive_failures"] = 0
            entry["total_successes"] = int(entry.get("total_successes", 0)) + 1
            entry["escalated"] = False
            entry["escalation_reason"] = ""
            entry["last_outcome"] = "success"
            entry["updated_at"] = event["at"]
            self._write(state)
            return dict(entry)

    def get(self, cluster_id: str) -> dict | None:
        with self._locked():
            entry = self._read()["clusters"].get(cluster_id)
            return dict(entry) if entry else None

    def escalated_ids(self) -> set[str]:
        with self._locked():
            clusters = self._read()["clusters"]
            return {cid for cid, entry in clusters.items() if entry.get("escalated")}

    def escalations(self) -> list[dict]:
        with self._locked():
            clusters = self._read()["clusters"]
            out = [
                {
                    "cluster_id": cid,
                    "module_label": entry.get("module_label", ""),
                    "dimension": entry.get("dimension", ""),
                    "ability": entry.get("ability", ""),
                    "consecutive_failures": entry.get("consecutive_failures", 0),
                    "last_outcome": entry.get("last_outcome", ""),
                    "escalation_reason": entry.get("escalation_reason", ""),
                    "updated_at": entry.get("updated_at", ""),
                }
                for cid, entry in clusters.items()
                if entry.get("escalated")
            ]
        return sorted(out, key=lambda item: item.get("updated_at") or "", reverse=True)

    def prior_failures_for(self, cluster_ids: list[str], *, limit_per_cluster: int = 3) -> list[dict]:
        """Compact history of recent non-infra failed attempts to inject into Optimizer evidence."""
        with self._locked():
            clusters = self._read()["clusters"]
        out: list[dict] = []
        for cid in cluster_ids:
            entry = clusters.get(cid)
            if not entry:
                continue
            failed = [
                a for a in entry.get("attempts") or []
                if a.get("outcome") == "failure" and a.get("kind") != "infra"
            ][-limit_per_cluster:]
            for item in failed:
                out.append(
                    {
                        "cluster_id": cid,
                        "kind": item.get("kind", ""),
                        "hypothesis": item.get("hypothesis", ""),
                        "changed_paths": item.get("changed_paths", [])[:6],
                        "reason": item.get("reason", ""),
                        "regressed": item.get("regressed", [])[:5],
                    }
                )
        return out

    def reset_cluster(self, cluster_id: str) -> bool:
        with self._locked():
            state = self._read()
            entry = state["clusters"].get(cluster_id)
            if not entry:
                return False
            entry["consecutive_failures"] = 0
            entry["escalated"] = False
            entry["escalation_reason"] = ""
            entry["updated_at"] = now_iso()
            self._write(state)
            return True
