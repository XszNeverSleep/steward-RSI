"""LLM #1 extraction for F3. The model returns structured JSON; Python only validates it."""

from __future__ import annotations

import json
from pathlib import Path

from personal_agent.agents.financial.budget.models import BudgetState, ExtractionResult
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f3_extract.md"


def build_extraction_messages(
    state: BudgetState, user_input: str, *, has_ledger: bool, financial: dict | None
) -> list[Message]:
    prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8")
    payload = {
        "prior_inputs": state.inputs.model_dump(mode="json"),
        "has_previous_budget": state.last_budget is not None,
        "has_ledger": has_ledger,
        "financial_context": financial or {},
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
