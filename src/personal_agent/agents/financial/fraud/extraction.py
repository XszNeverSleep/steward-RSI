"""LLM #1 extraction for F6. The model returns structured JSON; Python only validates it."""

from __future__ import annotations

import json
from pathlib import Path

from personal_agent.agents.financial.fraud.models import ExtractionResult, FraudState, Screenshot
from personal_agent.agents.financial.fraud.rules import render_rules, rules
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f6_extract.md"


def build_extraction_messages(state: FraudState, screenshots: list[Screenshot], user_input: str) -> list[Message]:
    prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8").replace("{rules}", render_rules())
    library = rules()
    payload = {
        "prior": {
            "rules": [{"id": r, "label": library[r].label} for r in state.rules if r in library],
            "risk_label": state.risk_level.label if state.risk_level else None,
            "turns": state.turns,
        },
        "screenshots": [
            {"index": s.index, "readable": s.readable, "content": s.summary} for s in screenshots
        ],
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
    result = ExtractionResult.model_validate(json.loads(text))
    library = rules()
    known = [r for r in dict.fromkeys(result.matched_rules) if r in library]
    return result.model_copy(update={"matched_rules": known})
