"""Long-term memory: one JSON file per owner, written atomically, user can view and delete."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from personal_agent.agents.steward.models import STORED_FIELDS, MemoryDoc, MemoryFact


def default_root() -> Path:
    repo = Path(__file__).resolve().parents[4]
    return repo / "artifacts/memory"


class JsonMemoryStore:
    """artifacts/memory/<owner>.json — gitignored, mode 0600, atomic replace on save."""

    def __init__(self, root: Path | None = None, *, owner: str = "local") -> None:
        self.root = root or default_root()
        self.owner = owner

    @property
    def path(self) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in self.owner) or "local"
        return self.root / f"{safe}.json"

    def load(self) -> MemoryDoc:
        if not self.path.exists():
            return MemoryDoc(owner=self.owner)
        try:
            doc = MemoryDoc.model_validate(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return MemoryDoc(owner=self.owner)  # a corrupt file must not break the turn
        doc.owner = self.owner
        return doc

    def save(self, doc: MemoryDoc) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(doc.model_dump(mode="json"), ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".memory-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # -- operations ------------------------------------------------------

    def remember(self, facts: list[MemoryFact]) -> list[MemoryFact]:
        """Merge facts the user just stated; returns the ones actually stored."""
        doc = self.load()
        stored: list[MemoryFact] = []
        for fact in facts:
            if fact.key not in STORED_FIELDS or fact.key in doc.declined:
                continue
            previous = doc.facts.get(fact.key)
            if previous is not None and previous.value == fact.value:
                continue
            fact.saved_at = date.today().isoformat()
            doc.facts[fact.key] = fact
            stored.append(fact)
        if stored:
            self.save(doc)
        return stored

    def forget(self, key: str) -> bool:
        doc = self.load()
        existed = doc.facts.pop(key, None) is not None
        if key not in doc.declined:
            doc.declined.append(key)  # never offer this value again
        self.save(doc)
        return existed

    def view(self) -> dict[str, Any]:
        return self.load().model_dump(mode="json")

    def set_domain_state(self, domain: str, values: dict[str, Any]) -> None:
        doc = self.load()
        doc.domain_state.setdefault(domain, {}).update(values)
        self.save(doc)
