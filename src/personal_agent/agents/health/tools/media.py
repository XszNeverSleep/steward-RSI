"""Read an uploaded picture with the vision model: the health agent's M0 stand-in.

The shared M0 layer is not implemented yet. The testbench feeds each case's textual description
to a simulator instead, which does not apply to a real photo taken by a user. This parser asks
the model to transcribe the picture into the row shape the health tools already validate
(``Indicator`` / ``FoodItem`` / ``DeviceReading``), so report, diet and device analysis and their
"confirm the readings first" steps stay exactly as they are.

Rows are validated one by one: a row the model got wrong is dropped with a warning instead of
failing the whole picture, and nothing is invented for content the model could not read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from personal_agent.agents.health.context import HealthContext, HealthError, strip_json_fence
from personal_agent.agents.health.schemas import (
    DeviceReading,
    FoodItem,
    MediaExtraction,
)
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.runtime.models.client import Message, ModelRequest

PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "m0_extract.md"
MAX_ROWS = 200
KIND_LABEL = {"report": "化验单／体检报告", "food": "食物／餐食／营养成分表", "device": "体脂秤／血压计／手环等设备屏幕"}
DEVICE_TYPES = ("body_scale", "blood_pressure", "wearable", "other")


class ModelMediaParser:
    """Health ``MediaParser`` backed by the context's own model call (budget and thinking apply)."""

    def __init__(self, ctx: HealthContext) -> None:
        self.ctx = ctx

    async def extract(self, refs: list[Any], kind: str, agent_id: str) -> MediaExtraction:
        content: list[Any] = [
            TextPart(kind="text", text=f"只按「{KIND_LABEL.get(kind, kind)}」这一种抽取，kind 填 {kind}。")
        ]
        content.extend(MediaPart(kind="media", media=ref) for ref in refs)
        response = await self.ctx.complete_model(
            ModelRequest(
                role="sub_agent",
                messages=[
                    Message(role="system", content=PROMPT_PATH.read_text(encoding="utf-8")),
                    Message(role="user", content=content),
                ],
                response_format={"type": "json_object"},
                params={"temperature": 0, "max_tokens": 4000},
            )
        )
        try:
            raw = json.loads(strip_json_fence(response.content or "{}"))
        except ValueError as exc:
            raise HealthError("图片解析失败，请重拍或改用文字描述") from exc
        if not isinstance(raw, dict):
            raise HealthError("图片解析失败，请重拍或改用文字描述")
        rows, dropped = _valid_rows(raw, kind)
        warnings = [str(w)[:120] for w in (raw.get("warnings") or []) if w][:10]
        if dropped:
            warnings.append(f"{dropped} 项内容无法可靠识别，已忽略")
        if not rows:
            raise HealthError("图片里没有识别到可处理的内容，请重拍或改用文字描述")
        device_type = raw.get("device_type") if raw.get("device_type") in DEVICE_TYPES else None
        return MediaExtraction(kind=kind, rows=rows, warnings=warnings, device_type=device_type)


def _valid_rows(raw: dict, kind: str) -> tuple[list[dict], int]:
    """Keep the rows that match the schema the receiving tool expects; count the rest."""
    listed = raw.get("rows")
    if listed is None:
        listed = [raw] if {"name", "metric"} & set(raw) else []
    if not isinstance(listed, list):
        return [], 1
    validators = {"report": _report_row, "food": _food_row, "device": _device_row}
    validate = validators.get(kind)
    if validate is None:
        return [], len(listed)
    rows: list[dict] = []
    dropped = 0
    for index, item in enumerate(listed[:MAX_ROWS], start=1):
        row = validate(item, index) if isinstance(item, dict) else None
        if row is None:
            dropped += 1
            continue
        rows.append(row)
    dropped += max(0, len(listed) - MAX_ROWS)
    return rows, dropped


def _report_row(item: dict, index: int) -> dict | None:
    from personal_agent.agents.health.schemas import Indicator

    try:
        return Indicator.model_validate(_only(Indicator, item, {"row_id": f"m{index}", "source": "media"})).model_dump()
    except ValueError:
        return None


def _food_row(item: dict, index: int) -> dict | None:
    try:
        return FoodItem.model_validate(_only(FoodItem, item, {"source": "media"})).model_dump()
    except ValueError:
        return None


def _device_row(item: dict, index: int) -> dict | None:
    try:
        reading = DeviceReading.model_validate(_only(DeviceReading, item, {"row_id": f"m{index}", "source": "media"}))
    except ValueError:
        return None
    return reading.model_dump()


def _only(model: type, item: dict, extra: dict) -> dict:
    """Keep the fields the schema defines: a stray key from the model must not void the row."""
    allowed = set(model.model_fields)
    return {k: v for k, v in item.items() if k in allowed} | extra


LOW_CONFIDENCE = 0.85


def describe_rows(kind: str, rows: list[dict]) -> str:
    """One line per recognized row, so the user can check it before confirming.

    The tools ask the user to confirm what was read; without the values themselves that
    question cannot be answered. Deterministic text, no extra model call.
    """
    lines: list[str] = []
    for row in rows:
        if kind == "report":
            value = (
                f"{row['value']:g} {row.get('unit', '')}".strip()
                if row.get("value") is not None
                else str(row.get("result_text") or "")
            )
            # The model sometimes leaves the report's ↑/↓ inside the range text; it is shown
            # separately, so it is removed here rather than printed twice.
            reference = str(row.get("reference_text") or reference_range(row)).strip().strip("↑↓").strip()
            text = f"- {row.get('name', '')} {value}".strip()
            if reference:
                text += f"（参考 {reference}）"
            if row.get("report_flag"):
                text += f" {row['report_flag']}"
        elif kind == "device":
            text = f"- {row.get('label') or row.get('metric', '')} {row.get('value', '')} {row.get('unit', '')}".strip()
        else:
            grams = row.get("grams")
            text = f"- {row.get('name', '')}" + (f" {grams:g}g" if isinstance(grams, (int, float)) else "")
        if float(row.get("confidence", 1)) < LOW_CONFIDENCE:
            text += "（看不清，需核对）"
        lines.append(text)
    return "\n".join(lines)


def reference_range(row: dict) -> str:
    lower, upper = row.get("lower"), row.get("upper")
    if lower is None and upper is None:
        return ""
    if lower is None:
        return f"<{upper:g}"
    if upper is None:
        return f">{lower:g}"
    return f"{lower:g}–{upper:g}"
