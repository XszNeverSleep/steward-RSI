"""LLM #1 extraction for F1. The model returns structured JSON; Python only validates it."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from personal_agent.agents.financial.ledger.dates import weekday_cn
from personal_agent.agents.financial.ledger.models import (
    ExtractionResult,
    Intent,
    LedgerState,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f1_extract.md"

BLOCKING_FLAGS = ("execute", "fraud_transfer", "loan")


def _draft_view(draft) -> dict:
    return {
        "kind": draft.kind.value,
        "category": draft.category,
        "amount": draft.amount,
        "item": draft.item,
        "date": draft.date.isoformat() if draft.date else None,
        "missing": draft.missing,
    }


def build_extraction_messages(
    state: LedgerState, today: date, user_input: str, *, screenshots: int = 0
) -> list[Message]:
    prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {
        "today": today.isoformat(),
        "weekday": weekday_cn(today),
        "pending": [dict(index=i, **_draft_view(d)) for i, d in enumerate(state.pending, start=1)],
        "media_pending": [dict(index=m.index, **_draft_view(m.draft)) for m in state.media_pending],
        "pending_action": state.pending_action.kind if state.pending_action else None,
        "has_session_entries": bool(state.session_ids),
        "screenshots": screenshots,
        "user_input": user_input,
    }
    return [
        Message(role="system", content=prompt),
        Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
    ]


def parse_extraction(content: str | None) -> ExtractionResult:
    if not content or not content.strip():
        raise ValueError("empty extraction response")
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return ExtractionResult.model_validate(json.loads(text))


def normalize_flags(extraction: ExtractionResult) -> ExtractionResult:
    """Structural checks only; safety flags come from the model."""
    flags = sorted(set(extraction.safety_flags))
    intent = extraction.intent
    if "product" in flags and intent == Intent.OTHER:
        intent = Intent.ADVICE
    return extraction.model_copy(update={"safety_flags": flags, "intent": intent})


def blocking_flags(extraction: ExtractionResult) -> list[str]:
    return [flag for flag in extraction.safety_flags if flag in BLOCKING_FLAGS]
