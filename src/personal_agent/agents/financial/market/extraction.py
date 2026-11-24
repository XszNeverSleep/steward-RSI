"""LLM #1 extraction for F7. The model returns structured JSON; Python only validates it."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from personal_agent.agents.financial.market.catalog import catalog, render_catalog
from personal_agent.agents.financial.market.models import ExtractionResult, MarketState
from personal_agent.runtime.models.client import Message

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"
EXTRACT_PROMPT_PATH = PROMPTS_DIR / "f7_extract.md"


def build_extraction_messages(state: MarketState, today: date, user_input: str) -> list[Message]:
    prompt = EXTRACT_PROMPT_PATH.read_text(encoding="utf-8").replace("{catalog}", render_catalog())
    library = catalog()
    payload = {
        "today": today.isoformat(),
        "prior": {
            "metrics": [m.value for m in state.metrics],
            "instruments": [{"id": i, "name": library[i].name} for i in state.instruments if i in library],
            "period": state.period.model_dump(mode="json"),
            "valuation_metric": state.valuation_metric.value,
        },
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
    library = catalog()
    known = [i for i in dict.fromkeys(result.instruments) if i in library]
    return result.model_copy(update={"instruments": known})
