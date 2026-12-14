"""Long-term memory: one encrypted (or plaintext dev) record per owner, viewable and deletable."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from personal_agent.agents.steward.models import STORED_FIELDS, MemoryDoc, MemoryEvent, MemoryFact
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore

MAX_EVENTS = 200


def default_root() -> Path:
    repo = Path(__file__).resolve().parents[4]
    return repo / "artifacts/memory"


@runtime_checkable
class MemoryStore(Protocol):
    owner: str

    def load(self) -> MemoryDoc: ...
    def save(self, doc: MemoryDoc) -> None: ...
    def remember(self, facts: list[MemoryFact]) -> list[MemoryFact]: ...
    def forget(self, key: str) -> bool: ...
    def remember_events(self, events: list[MemoryEvent]) -> list[MemoryEvent]: ...
    def forget_event(self, event_id: str) -> bool: ...
    def view(self) -> dict[str, Any]: ...
    def set_domain_state(self, domain: str, values: dict[str, Any]) -> None: ...


class BaseMemoryStore:
    """Shared fact-merging rules; subclasses only provide load/save primitives."""

    def __init__(self, *, owner: str = "local") -> None:
        self.owner = owner

    # -- backend primitives ---------------------------------------------

    def _load(self) -> MemoryDoc:
        raise NotImplementedError

    def _save(self, doc: MemoryDoc) -> None:
        raise NotImplementedError

    def _update(self, fn: Callable[[MemoryDoc], bool]) -> MemoryDoc:
        doc = self._load()
        if fn(doc):
            self._save(doc)
        return doc

    # -- operations ------------------------------------------------------

    def load(self) -> MemoryDoc:
        return self._load()

    def save(self, doc: MemoryDoc) -> None:
        self._save(doc)

    def remember(self, facts: list[MemoryFact]) -> list[MemoryFact]:
        """Merge facts the user just stated; returns the ones actually stored."""
        stored: list[MemoryFact] = []

        def apply(doc: MemoryDoc) -> bool:
            for fact in facts:
                if fact.key not in STORED_FIELDS or fact.key in doc.declined:
                    continue
                previous = doc.facts.get(fact.key)
                if previous is not None and previous.value == fact.value:
                    continue
                fact.saved_at = date.today().isoformat()
                doc.facts[fact.key] = fact
                stored.append(fact)
            return bool(stored)

        self._update(apply)
        return stored

    def forget(self, key: str) -> bool:
        existed = False

        def apply(doc: MemoryDoc) -> bool:
            nonlocal existed
            existed = doc.facts.pop(key, None) is not None
            if key not in doc.declined:
                doc.declined.append(key)  # never offer this value again
            return True

        self._update(apply)
        return existed

    def remember_events(self, events: list[MemoryEvent]) -> list[MemoryEvent]:
        """Append model-judged events, deduplicating by domain/kind/text and keeping a cap."""
        stored: list[MemoryEvent] = []

        def apply(doc: MemoryDoc) -> bool:
            # A restated/updated event replaces the one the router pointed at, so one commitment
            # never sits in memory twice (it would be deducted twice).
            replaced = {event.replaces for event in events if event.replaces}
            doc.events = [event for event in doc.events if event.id not in replaced]
            seen = {(event.domain, event.kind, event.text.strip()) for event in doc.events}
            for event in events:
                key = (event.domain, event.kind, event.text.strip())
                if not event.text.strip() or key in seen:
                    continue
                event.at = event.at or datetime.now().astimezone().isoformat(timespec="seconds")
                doc.events.append(event)
                stored.append(event)
                seen.add(key)
            if len(doc.events) > MAX_EVENTS:
                doc.events = doc.events[-MAX_EVENTS:]
            return bool(stored)

        self._update(apply)
        return stored

    def forget_event(self, event_id: str) -> bool:
        removed = False

        def apply(doc: MemoryDoc) -> bool:
            nonlocal removed
            before = len(doc.events)
            doc.events = [event for event in doc.events if event.id != event_id]
            removed = len(doc.events) != before
            return removed

        self._update(apply)
        return removed

    def view(self) -> dict[str, Any]:
        return self.load().model_dump(mode="json")

    def set_domain_state(self, domain: str, values: dict[str, Any]) -> None:
        def apply(doc: MemoryDoc) -> bool:
            doc.domain_state.setdefault(domain, {}).update(values)
            return True

        self._update(apply)


class JsonMemoryStore(BaseMemoryStore):
    """artifacts/memory/<owner>.json — gitignored, mode 0600, atomic replace on save.

    Used in tests and as the no-key development fallback; production uses the encrypted store.
    """

    def __init__(self, root: Path | None = None, *, owner: str = "local") -> None:
        super().__init__(owner=owner)
        self.root = root or default_root()
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in self.owner) or "local"
        return self.root / f"{safe}.json"

    def _load(self) -> MemoryDoc:
        with self._lock:
            if not self.path.exists():
                return MemoryDoc(owner=self.owner)
            try:
                doc = MemoryDoc.model_validate(json.loads(self.path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                return MemoryDoc(owner=self.owner)  # a corrupt file must not break the turn
            doc.owner = self.owner
            return doc

    def _save(self, doc: MemoryDoc) -> None:
        with self._lock:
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

    def _update(self, fn: Callable[[MemoryDoc], bool]) -> MemoryDoc:
        with self._lock:
            return super()._update(fn)


class EncryptedMemoryStore(BaseMemoryStore):
    """One AES-GCM record in the shared store: kind="memory", id="current"."""

    kind = "memory"
    record_id = "current"

    def __init__(self, store: EncryptedJsonStore, *, owner: str = "local") -> None:
        super().__init__(owner=owner)
        self.store = store

    def _load(self) -> MemoryDoc:
        raw, _ = self.store.read(self.owner, self.kind, self.record_id)
        return _doc_from(raw, self.owner)

    def _save(self, doc: MemoryDoc) -> None:
        def replace(_payload: dict | None) -> dict:
            doc.owner = self.owner
            return doc.model_dump(mode="json")

        self.store.mutate(self.owner, self.kind, replace, self.record_id)

    def _update(self, fn: Callable[[MemoryDoc], bool]) -> MemoryDoc:
        result: dict[str, MemoryDoc] = {}

        def apply(raw: dict | None) -> dict | None:
            doc = _doc_from(raw, self.owner)
            changed = fn(doc)
            result["doc"] = doc
            return doc.model_dump(mode="json") if changed else None

        self.store.mutate(self.owner, self.kind, apply, self.record_id)
        return result["doc"]

    def migrate_json(self, path: Path) -> bool:
        """Import a plaintext memory file once, verify the encrypted copy, then delete it."""
        if not path.exists():
            return False
        existing, _ = self.store.read(self.owner, self.kind, self.record_id)
        if existing is not None:
            return False
        try:
            doc = MemoryDoc.model_validate(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return False
        doc.owner = self.owner
        expected = doc.model_dump(mode="json")
        self.store.write(self.owner, self.kind, expected, expected_version=0)
        if self.store.read(self.owner, self.kind, self.record_id)[0] != expected:
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return True


def _doc_from(raw: dict | None, owner: str) -> MemoryDoc:
    doc = MemoryDoc.model_validate(raw) if raw is not None else MemoryDoc(owner=owner)
    doc.owner = owner
    return doc


class UnavailableMemoryStore(BaseMemoryStore):
    """Used for one turn when the encrypted record cannot be read: never overwrite it."""

    def load(self) -> MemoryDoc:
        return MemoryDoc(owner=self.owner)

    def save(self, doc: MemoryDoc) -> None:
        return None

    def remember(self, facts: list[MemoryFact]) -> list[MemoryFact]:
        return []

    def forget(self, key: str) -> bool:
        return False

    def remember_events(self, events: list[MemoryEvent]) -> list[MemoryEvent]:
        return []

    def forget_event(self, event_id: str) -> bool:
        return False

    def set_domain_state(self, domain: str, values: dict[str, Any]) -> None:
        return None

