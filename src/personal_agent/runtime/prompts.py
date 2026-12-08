"""Shared prompt-template loader used by agents (Health first; Steward/Financial compatible).

Templates are plain files next to the agent code (``agents/<agent>/prompts/*.md``) so they are
versioned, hashed and reviewable like code. Placeholders use ``{{name}}``. Rendering is strict:
a missing or unexpected variable raises instead of silently sending a half-filled prompt.

``join_lines=True`` concatenates the template's lines without separators. It lets a long
single-paragraph system prompt be stored one clause per line while rendering byte-for-byte
identical to the former inline Python string concatenation.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
SAFE_TEMPLATE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,80}\.md$")


class PromptError(ValueError):
    pass


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    text: str
    sha256: str
    variables: frozenset[str]

    def render(self, **values: str) -> str:
        missing = self.variables - set(values)
        extra = set(values) - self.variables
        if missing or extra:
            raise PromptError(
                f"提示词 {self.name} 变量不匹配：缺少 {sorted(missing)}，多余 {sorted(extra)}"
            )
        return PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), self.text)


def load_prompt(directory: Path, name: str, *, join_lines: bool = False) -> PromptTemplate:
    if not SAFE_TEMPLATE.match(name):
        raise PromptError(f"非法提示词文件名：{name}")
    path = Path(directory) / name
    raw = path.read_text(encoding="utf-8")
    text = "".join(raw.splitlines()) if join_lines else raw
    return PromptTemplate(
        name=name,
        text=text,
        sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        variables=frozenset(PLACEHOLDER.findall(text)),
    )


def render_prompt(directory: Path, name: str, *, join_lines: bool = False, **values: str) -> str:
    return load_prompt(directory, name, join_lines=join_lines).render(**values)


def prompt_hashes(directory: Path) -> dict[str, str]:
    """name -> sha256 for every template in a prompts directory (for run manifests)."""
    out: dict[str, str] = {}
    root = Path(directory)
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        out[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    return out
