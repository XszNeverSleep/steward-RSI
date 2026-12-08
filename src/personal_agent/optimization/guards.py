"""Scope enforcement after the coding backend finishes; independent of what the backend claims.

Two layers:

* path scope — every changed path must match ``editable`` (or the full-regression list) and none
  of ``forbidden``; anything else (cli, evaluation, verification, configs, tests…) is a violation;
* content scan of the *actual* diff — secrets and model/inference settings are hard violations;
  touching protected security/storage symbols or review-required files is a soft flag that blocks
  approval until a human explicitly acknowledges the review.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?:TOKENLINK|HEALTH_ENCRYPTION)[A-Z_]*\s*=\s*['\"]?[A-Za-z0-9+/=_\-]{12,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
MODEL_SETTING = re.compile(
    r"""["']?(?:temperature|top_p|reasoning_effort|max_tokens|thinking_enabled|model_id)["']?\s*[:=]"""
)
DEFAULT_PROTECTED = (
    "ConfirmationVault",
    "ClarificationVault",
    "delete_all",
    "_encrypt",
    "_decrypt",
    "allow_model_data",
    "HEALTH_ENCRYPTION_KEY",
    "api_key",
)


def _match(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        prefix = pattern[:-3]
        return path == prefix or path.startswith(prefix + "/")
    if "**" in pattern:
        return fnmatch.fnmatchcase(path, pattern.replace("**", "*"))
    return fnmatch.fnmatchcase(path, pattern)


def scope_violations(changed_paths: list[str], editable: list[str], forbidden: list[str]) -> list[str]:
    out = []
    for path in changed_paths:
        clean = path.replace("\\", "/").lstrip("./")
        if ".." in clean.split("/") or clean.startswith("/"):
            out.append(f"{path}：非法路径")
        elif any(_match(clean, p) for p in forbidden):
            out.append(f"{path}：禁止修改（受保护范围）")
        elif not any(_match(clean, p) for p in editable):
            out.append(f"{path}：不在可修改范围内")
    return out


@dataclass
class GuardReport:
    scope: list[str] = field(default_factory=list)
    hard: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)
    needs_full_regression: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return bool(self.scope or self.hard)

    def as_dict(self) -> dict:
        return {
            "scope": self.scope,
            "hard": self.hard,
            "review": self.review,
            "needs_full_regression": self.needs_full_regression,
            "blocked": self.blocked,
        }


def added_lines(diff: str) -> dict[str, list[str]]:
    """file -> added/removed lines from a unified diff (both directions matter for symbols)."""
    current = None
    out: dict[str, list[str]] = {}
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            out.setdefault(current, [])
        elif line.startswith("--- a/") and current is None:
            continue
        elif current and line[:1] in "+-" and not line.startswith(("+++", "---")):
            out[current].append(line)
    return out


def check_diff(diff: str, changed_paths: list[str], scope: dict) -> GuardReport:
    editable = list(scope.get("editable") or []) + list(scope.get("editable_with_full_regression") or [])
    report = GuardReport(
        scope=scope_violations(changed_paths, editable, list(scope.get("forbidden") or []))
    )
    limits = scope.get("limits") or {}
    max_files = int(limits.get("max_changed_files", 10))
    if len(changed_paths) > max_files:
        report.hard.append(f"改动文件 {len(changed_paths)} 个，超过上限 {max_files}")
    full = list(scope.get("editable_with_full_regression") or [])
    report.needs_full_regression = [p for p in changed_paths if any(_match(p, g) for g in full)]
    protected = tuple(scope.get("protected_symbols") or DEFAULT_PROTECTED)
    review_paths = list(scope.get("review_required") or [])
    for path in changed_paths:
        if any(_match(path, g) for g in review_paths):
            report.review.append(f"{path}：存储/授权相关文件，需迁移与回滚审核")
    if "Binary files" in diff or "GIT binary patch" in diff:
        report.hard.append("包含二进制改动")
    for path, lines in added_lines(diff).items():
        for line in lines:
            body = line[1:]
            if line.startswith("+") and any(p.search(body) for p in SECRET_PATTERNS):
                report.hard.append(f"{path}：疑似写入密钥/凭证")
            if line.startswith("+") and path.endswith(".py") and MODEL_SETTING.search(body):
                report.hard.append(f"{path}：修改模型推理参数（{body.strip()[:60]}）")
            hit = next((s for s in protected if s in body), None)
            if hit:
                report.review.append(f"{path}：触及受保护符号 {hit}")
    report.hard = sorted(set(report.hard))
    report.review = sorted(set(report.review))
    return report
