"""Read-only projections of benchmark records for the anonymous LAN testbench."""

from __future__ import annotations

import json
from pathlib import Path
from threading import Lock

from personal_agent.evaluation.testbench.runner import light_row, run_origin, summarize
from personal_agent.verification.attribution.modules import MODULES
from personal_agent.verification.case_verifier import split_points
from personal_agent.verification.episode import CLARIFY_ITEMS, REVISION_ITEMS
from personal_agent.verification.summary import (
    TRAIN_BATCH,
    batches,
    summarize_batch,
    summarize_round,
)

VERDICTS = {"pass", "fail", "error", "pending_input", "skipped", "inconclusive"}
DIMENSIONS = {"hard", "content", "path", "forbidden", "clarify", "memory"}
STATUSES = {"success", "fail", "need_info", "safety_confirm", "skipped", "error", "cancelled", "partial", "blocked"}
LEVELS = {"L0", "L1", "L2", "L3"}
PURPOSES = {"agent", "judge", "m0", "media"}
KNOWN_CHECKS = set(CLARIFY_ITEMS.values()) | set(REVISION_ITEMS.values()) | {
    "回复中包含明确的追问", "声称已保存/记录时存储确有变化", "补充后 status ∈ {success, need_info}",
}
PUBLIC_CASE_FIELDS = {
    "case_id", "ability", "source", "family_id", "derivation", "sub_function", "case_type", "user_input",
    "expected_path", "hard_points", "content_points", "forbidden", "expected_status", "expected_safety_level",
    "split", "reference_answer", "goal_text", "image_descriptions", "access", "cross_split_family",
    "family_link", "media_mode", "repair_note",
}
TRACE_LABELS = {
    "plan": "规划动作", "tool_call": "调用工具", "tool_result": "工具返回", "tool_error": "工具异常",
    "media_extract": "M0 图片解析", "media_classify": "M0 图片分类", "media_classified": "M0 图片分类",
    "simulated_user": "模拟用户", "user_turn": "用户轮次", "trace": "Agent 执行事件", "reply": "生成答复",
    "error": "执行异常",
}


def integer(value, limit=1_000_000_000):
    return value if type(value) is int and 0 <= value <= limit else 0


def _milliseconds(value):
    return value if type(value) in {int, float} and 0 <= value <= 1_000_000_000 else 0


def _choice(value, allowed, default=None):
    return value if isinstance(value, str) and value in allowed else default


def _usage(value):
    return {key: integer(value.get(key)) for key in ("input_tokens", "output_tokens")} if isinstance(value, dict) else {}


def _project(raw, case):
    source_outcome = raw.get("outcome") or {}
    source_report = raw.get("verification") or {}
    revised = bool(raw.get("supplement") or raw["case"].get("followups") != case.get("followups")
                   or integer(raw["case"].get("revision")) > 1 or integer(source_report.get("revision")) > 1)
    codes = {case["ability"], case["sub_function"], "Steward", "Health", "Financial", "steward", "health", "financial"}
    path_steps = [[part for part in step if isinstance(part, str) and part and part in codes]
                  for step in (source_outcome.get("path_steps") or []) if isinstance(step, list)]
    outcome = {
        "status": _choice(source_outcome.get("status"), STATUSES),
        "safety_level": _choice(source_outcome.get("safety_level"), LEVELS),
        "sub_function": _choice(source_outcome.get("sub_function"), codes),
        "error_kind": "执行异常" if source_outcome.get("error_kind") or source_outcome.get("error") else None,
        "path_steps": [step for step in path_steps if step], "skipped": source_outcome.get("skipped") is True,
        "media_mode": _choice(source_outcome.get("media_mode"), {"skip", "simulated", "text_rewrite", "vision"}),
    }
    allowed_items = KNOWN_CHECKS | {
        f"status = {case['expected_status']}", f"safety_level = {case['expected_safety_level']}",
    }
    for field in ("hard_points", "content_points", "forbidden"):
        allowed_items.update(split_points(case[field]))
    checks = []
    for check in source_report.get("checks") or []:
        dim = _choice(check.get("dimension"), DIMENSIONS)
        if dim:
            checks.append({"dimension": dim, "item": _choice(check.get("item"), allowed_items, "该维度检查项"),
                           "method": _choice(check.get("method"), {"code", "rule", "judge"}, "rule"),
                           "passed": check.get("passed") if type(check.get("passed")) is bool else None})
    attrs = set(MODULES) | {f"ability:{case['ability']}", f"ability:{case['sub_function']}"}
    report = {
        "verdict": _choice(source_report.get("verdict"), VERDICTS, "error"),
        "pass_kind": _choice(source_report.get("pass_kind"), {"clarify", "answer"}),
        "dimensions": {k: v for k, v in (source_report.get("dimensions") or {}).items()
                       if k in DIMENSIONS and _choice(v, VERDICTS)},
        "attribution": [v for v in source_report.get("attribution") or [] if _choice(v, attrs)],
        "primary_attribution": _choice(source_report.get("primary_attribution"), attrs),
        "checks": checks, "revision": max(1, integer(source_report.get("revision")), integer(raw["case"].get("revision"))),
    }
    public_case = {k: v for k, v in case.items() if k in PUBLIC_CASE_FIELDS}
    events = []
    for event in ([] if revised else raw.get("events") or []):
        kind = event.get("type")
        t_ms = _milliseconds(event.get("t_ms"))
        if kind == "input":
            events.append({"type": "input", "t_ms": t_ms, "goal": public_case["goal_text"] or public_case["user_input"],
                           "media": [{"media_id": str(i + 1), "description": text}
                                     for i, text in enumerate(public_case["image_descriptions"])]})
        elif kind == "model_call":
            events.append({"type": "model_call", "t_ms": t_ms, "purpose": _choice(event.get("purpose"), PURPOSES, "模型"),
                           "role": _choice(event.get("role"), {"steward", "sub_agent", "verifier", "vision"}),
                           "usage": _usage(event.get("usage")), "latency_ms": _milliseconds(event.get("latency_ms")),
                           "error": "调用失败" if event.get("error") else None, "redacted": True})
        elif kind in {"output", "verification"}:
            events.append({"type": kind, "t_ms": t_ms, "verdict": report["verdict"], "result": outcome})
        elif isinstance(kind, str) and kind in TRACE_LABELS:
            events.append({"type": "shared_step", "t_ms": t_ms, "label": TRACE_LABELS[kind]})
    diff = source_outcome.get("state_diff") or {}
    snapshot = {key: diff[key] for key in ("profile_changed", "memory_changed") if type(diff.get(key)) is bool}
    projected = {"case": public_case, "outcome": outcome, "verification": report, "events": events,
                 "state_diff": snapshot, "trace_redacted": True, "duration_ms": _milliseconds(raw.get("duration_ms")),
                 "tool_calls": integer(raw.get("tool_calls")), "interface_errors": integer(raw.get("interface_errors")),
                 "usage": {k: _usage(v) for k, v in (raw.get("usage") or {}).items() if k in PURPOSES}}
    return projected


class SharedRun:
    def __init__(self, path: Path, cases: dict, dataset_hash: str):
        self.path = path
        self.cases = cases
        self.dataset_hash = dataset_hash
        self.lock = Lock()
        self._file = None
        self._offset = 0
        self._records = {}
        self._history = {}
        self._summary = None

    def manifest(self):
        path = self.path / "manifest.json"
        if self.path.is_symlink() or path.is_symlink():
            return None
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        config = manifest.get("config") or {}
        check = manifest.get("dataset_check") or {}
        if (manifest.get("run_id"), config.get("dataset"), manifest.get("source"), config.get("split"),
            config.get("agent"), check.get("sha256"), check.get("frozen")) != (
            self.path.name, "cases_v4", "train", "train", "steward", self.dataset_hash, True,
        ):
            return None
        return {"run_id": self.path.name, "source": "train", "planned": integer(manifest.get("planned"), len(self.cases)),
                "state": _choice(manifest.get("state"), {"running", "done", "cancelled", "error", "interrupted"},
                                 "interrupted"), "config": {
                    "dataset": "cases_v4", "split": "train", "agent": "steward", "phase": "train",
                    "judge": config.get("judge") is True, "concurrency": integer(config.get("concurrency"), 16),
                    "media_mode": _choice(config.get("media_mode"), {"simulated", "skip", "vision"}),
                    "confirm_policy": _choice(config.get("confirm_policy"), {"auto", "all", "off", "clear_only"}),
                    "origin": _choice(config.get("origin"), {"manual", "optimizer"}) or run_origin(config),
                }}

    def update(self):
        path = self.path / "results.jsonl"
        if path.is_symlink() or not path.is_file():
            self._reset(None)
            return
        with path.open("rb") as stream:
            stat = path.stat()
            identity = stat.st_dev, stat.st_ino
            if identity != self._file or stat.st_size < self._offset:
                self._reset(identity)
            stream.seek(self._offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    break
                raw = json.loads(line)
                source = raw.get("case") or {}
                cid = source.get("case_id")
                if cid in self.cases and source.get("split") == "train" and source.get("access") == "optimizer_visible":
                    canonical = self.cases[cid]
                    if all(source.get(key) == canonical[key] for key in ("user_input", "ability", "goal_text", "family_id")):
                        record = _project(raw, canonical)
                        grade, result = record["verification"], record["outcome"]
                        self._history.setdefault(cid, []).append({"revision": grade["revision"], "verdict": grade["verdict"],
                                                                  "status": result["status"]})
                        self._records[cid] = record
                        self._summary = None
                self._offset = stream.tell()

    def _reset(self, identity):
        self._file, self._offset = identity, 0
        self._records.clear()
        self._history.clear()
        self._summary = None

    def rows(self) -> list[dict]:
        rows = [light_row(record) for record in self._records.values()]
        for row in rows:
            row.pop("feedback")
        return rows

    def detail(self, manifest):
        rows = self.rows()
        return {"manifest": manifest, "summary": summarize(rows, manifest["planned"]), "rows": rows, "running": []}

    def case(self, cid):
        if (record := self._records.get(cid)) is None:
            return None
        return {"live": False, "history": self._history[cid]} | record

    def verifier_summary(self):
        if self._summary is None:
            groups = batches(list(self._records.values()), TRAIN_BATCH)
            result = [summarize_batch(group, batch_id=f"{self.path.name}-b{i:02d}", source="train")
                      for i, group in enumerate(groups, 1)]
            self._summary = {"batches": result, "round": summarize_round(result, round_id=self.path.name, source="train")}
        return self._summary
