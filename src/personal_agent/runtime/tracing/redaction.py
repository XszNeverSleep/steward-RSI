"""Strip secrets / PII before payload snapshots are persisted. Media is never inlined."""

from typing import Any


def redact(payload: Any) -> Any: ...
