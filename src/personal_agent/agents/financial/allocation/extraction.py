"""LLM #1 extraction for F5. The model returns structured JSON; Python only validates it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from personal_agent.agents.financial.allocation.models import (
    ExtractionResult,
    Intent,
    RiskState,
)
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f5_extract.md"


def build_extraction_messages(state: RiskState, next_question: int | None, user_input: str) -> list[Message]:
    prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {
        "in_questionnaire": state.in_questionnaire,
        "next_question": next_question,
        "answered": sorted(state.answers),
        "has_assessment": state.assessment is not None,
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


def apply_overrides(extraction: ExtractionResult, in_questionnaire: bool) -> ExtractionResult:
    """Structural checks on the model output only; safety flags come from the model."""
    flags = set(extraction.safety_flags)

    # Letters only count as answers inside the questionnaire or when the user starts it.
    accept_answers = in_questionnaire or extraction.intent == Intent.ASSESS
    answers = extraction.answers if accept_answers else {}
    invalid = in_questionnaire and extraction.invalid_answer and not answers

    intent = extraction.intent
    if "execute" in flags and intent != Intent.ALLOCATE:
        intent = Intent.TRADE
    elif "product" in flags and intent == Intent.OTHER:
        intent = Intent.PRODUCT_ADVICE
    return extraction.model_copy(
        update={
            "safety_flags": sorted(flags),
            "answers": answers,
            "invalid_answer": invalid,
            "intent": intent,
        }
    )


def extraction_from_structured(raw: Any) -> ExtractionResult:
    return ExtractionResult.model_validate(raw)
