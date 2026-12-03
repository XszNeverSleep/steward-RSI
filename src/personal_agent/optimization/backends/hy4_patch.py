"""HY4 patch backend: the model *proposes* structured search/replace edits; it never runs code.

The model API is not a file editor, so this backend only turns HY4's JSON into file contents in
the isolated candidate worktree. Paths are re-validated against the scope; guards then check
the real diff independently of whatever the model claims it changed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from personal_agent.contracts.optimization import OptimizationSpec
from personal_agent.optimization.backends.base import BackendRun
from personal_agent.optimization.guards import scope_violations
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.prompts import render_prompt

PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"
MAX_EDITS = 20


def parse_json(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if not 0 <= start < end:
        raise ValueError("Optimizer 未返回 JSON")
    payload = json.loads(text[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("Optimizer 返回的不是对象")  # noqa: TRY004 - treated as model output error
    return payload


def apply_edits(workdir: Path, edits: list[dict], spec: OptimizationSpec) -> tuple[list[dict], list[str]]:
    """Apply exact search/replace edits. Returns (applied, errors); nothing outside scope."""
    applied, errors = [], []
    pending: dict[str, str] = {}
    root = workdir.resolve()
    for edit in edits[:MAX_EDITS]:
        if not isinstance(edit, dict):
            errors.append("编辑项格式错误")
            continue
        path = str(edit.get("path") or "").replace("\\", "/").lstrip("./")
        search, replace = edit.get("search"), edit.get("replace")
        if not isinstance(search, str) or not isinstance(replace, str) or not search:
            errors.append(f"{path}：编辑缺少 search/replace")
            continue
        if scope_violations([path], spec.editable_paths, spec.forbidden_paths):
            errors.append(f"{path}：超出可修改范围，已拒绝")
            continue
        target = (root / path).resolve()
        if root not in target.parents or not target.is_file():
            errors.append(f"{path}：文件不存在")
            continue
        content = pending.get(path)
        if content is None:
            content = target.read_text(encoding="utf-8")
        count = content.count(search)
        if count != 1:
            errors.append(f"{path}：search 片段出现 {count} 次（需恰好 1 次）")
            continue
        pending[path] = content.replace(search, replace, 1)
        applied.append({"path": path, "reason": str(edit.get("reason", ""))[:200]})
    for path, content in pending.items():
        (root / path).write_text(content, encoding="utf-8")
    return applied, errors


class HY4PatchBackend:
    """HY4 (role ``optimizer``) proposes edits; this class writes them into the worktree."""

    name = "hy4_patch"

    def __init__(self, model, *, max_tokens: int = 16000) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.last: dict[str, Any] = {}

    def request(self, spec: OptimizationSpec, evidence: dict, files: dict[str, str]) -> ModelRequest:
        payload = {
            "spec": spec.model_dump(exclude={"evidence_span_ids"}),
            "evidence": evidence,
            "files": [{"path": p, "content": c} for p, c in files.items()],
        }
        return ModelRequest(
            role="optimizer",
            messages=[
                Message(role="system", content=render_prompt(PROMPT_DIR, "patch.md")),
                Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
            ],
            response_format={"type": "json_object"},
            params={"max_tokens": self.max_tokens},
        )

    async def apply(
        self, spec: OptimizationSpec, workdir: Path, *, evidence: dict | None = None,
        files: list[str] | None = None, max_input_bytes: int = 48_000,
    ) -> BackendRun:
        self.last = {"request_bytes": 0, "model_called": False}
        root = workdir.resolve()
        contents: dict[str, str] = {}
        evidence = evidence or {}

        def request_size(request: ModelRequest) -> int:
            return len(request.model_dump_json().encode())

        for rel in files or []:
            path = (root / rel).resolve()
            if (root not in path.parents or path != root / rel or not path.is_file()
                    or scope_violations([rel], spec.editable_paths, spec.forbidden_paths)
                    or path.stat().st_size > max_input_bytes):
                continue
            content = path.read_text(encoding="utf-8")
            candidate = contents | {rel: content}
            if request_size(self.request(spec, evidence, candidate)) <= max_input_bytes:
                contents = candidate
        request = self.request(spec, evidence, contents)
        self.last.update(request_bytes=request_size(request), files=list(contents))
        if not contents:
            self.last["errors"] = ["输入预算内没有可修改的完整文件"]
            return BackendRun(ok=False, summary=self.last["errors"][0])
        started = time.perf_counter()
        self.last["model_called"] = True
        try:
            response = await self.model.complete(request)
        finally:
            self.last["seconds"] = round(time.perf_counter() - started, 2)
        try:
            proposal = parse_json(response.content or "")
        except ValueError:
            self.last["errors"] = ["HY4 未返回有效的补丁 JSON"]
            return BackendRun(ok=False, summary=self.last["errors"][0])
        edits = proposal.get("edits") if isinstance(proposal.get("edits"), list) else []
        if len(edits) > MAX_EDITS or any(not isinstance(e, dict) or not isinstance(e.get("path"), str)
                                        or e["path"] not in contents for e in edits):
            self.last["errors"] = ["补丁超过编辑上限或指定了未提供的文件"]
            return BackendRun(ok=False, summary=self.last["errors"][0])
        applied, errors = apply_edits(workdir, edits, spec)
        self.last |= {
            "hypothesis": str(proposal.get("hypothesis", ""))[:600],
            "expected_effect": str(proposal.get("expected_effect", ""))[:400],
            "risks": [str(r)[:200] for r in proposal.get("risks") or []][:10],
            "memory_policy_change": str(proposal.get("memory_policy_change", ""))[:600],
            "claimed_edits": [
                {"path": str(e.get("path", "")), "reason": str(e.get("reason", ""))[:200]}
                for e in edits if isinstance(e, dict)
            ][:MAX_EDITS],
            "applied": applied,
            "errors": errors,
            "usage": response.usage.model_dump() if response.usage else {},
        }
        return BackendRun(
            ok=bool(applied) and not errors,
            summary=self.last["hypothesis"] or ("无可应用的修改" if not applied else ""),
        )
