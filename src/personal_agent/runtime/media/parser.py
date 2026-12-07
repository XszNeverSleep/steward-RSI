"""M0 multimodal parsing: image -> structured fields with confidence.

Runtime owns the mechanism; each agent defines its own ParseTemplates in its own
directory and passes them in. Downstream code consumes MediaParseResult only.
"""

import json
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from personal_agent.contracts.media import (
    ExtractedField,
    MediaParseResult,
    MediaPart,
    MediaRef,
    ParsedRecord,
    TextPart,
)
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.context.budget import BudgetExhausted
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.errors import MediaAccessDenied, ModalityUnsupportedError
from personal_agent.runtime.models.client import Message, ModelRequest
from personal_agent.runtime.tracing.redaction import mask_pii

CONFIRM_THRESHOLD = 0.85
# parents[4]: media -> runtime -> personal_agent -> src -> repo root
_BUDGETS_PATH = Path(__file__).resolve().parents[4] / "configs" / "budgets.yaml"


@cache
def _default_max_image_pixels() -> int | None:
    """The pixel limit from configs/budgets.yaml; none only if the file cannot be read."""
    try:
        limits = yaml.safe_load(_BUDGETS_PATH.read_text(encoding="utf-8"))["default"]
        return int(limits["max_image_pixels"])
    except (OSError, KeyError, TypeError, ValueError):
        return None
OTHER_DOC_TYPE = "other"


class FieldSpec(BaseModel):
    name: str
    label: str
    kind: Literal["number", "percent", "money", "string", "date"] = "string"
    unit: str | None = None
    key: bool = False  # key numbers always require user confirmation
    sensitive: bool = False  # always masked, whatever the format


class ParseTemplate(BaseModel):
    doc_type: str
    description: str
    fields: list[FieldSpec] = Field(default_factory=list)
    record_fields: list[FieldSpec] = Field(default_factory=list)  # per-row fields for list images
    instructions: str = ""


_SYSTEM_PROMPT = """你是图片信息抽取器。只做识别和抽取，不做计算、不回答问题、不给建议。
步骤：
1. 判断图片属于下面哪个 doc_type；都不是则 doc_type 为 "other"，fields 和 records 为空。
2. 按该 doc_type 的字段清单抽取。只输出图中清晰可见的内容；看不到的字段不要输出，不得编造。
3. 每个字段给 confidence（0–1）：字迹模糊、反光、遮挡、小数点或单位不确定时必须低于 0.85。
4. 数值字段 value 输出数字（百分比输出百分数，如 3.9 表示 3.9%），其余输出原文字符串。
5. 列表类图片每一行输出为 records 中的一项，不要合并多行。
只输出 JSON：
{"doc_type": "...", "fields": [{"name": "...", "value": ..., "unit": "...", "confidence": 0.0}],
 "records": [{"fields": [{"name": "...", "value": ..., "unit": "...", "confidence": 0.0}]}]}"""


def _field_lines(specs: list[FieldSpec]) -> list[str]:
    return [
        f"    - {s.name}（{s.label}，类型 {s.kind}{'，单位 ' + s.unit if s.unit else ''}）"
        for s in specs
    ]


def _template_text(templates: list[ParseTemplate]) -> str:
    lines = ["候选 doc_type："]
    for t in templates:
        lines.append(f"- {t.doc_type}：{t.description}")
        if t.fields:
            lines.append("  fields：")
            lines.extend(_field_lines(t.fields))
        if t.record_fields:
            lines.append("  records 每行字段：")
            lines.extend(_field_lines(t.record_fields))
        if t.instructions:
            lines.append(f"  说明：{t.instructions}")
    return "\n".join(lines)


def _clean_fields(
    raw_fields: Any, specs: list[FieldSpec], threshold: float
) -> list[ExtractedField]:
    by_name = {s.name: s for s in specs}
    cleaned: list[ExtractedField] = []
    seen: set[str] = set()
    for raw in raw_fields if isinstance(raw_fields, list) else []:
        if not isinstance(raw, dict):
            continue
        spec = by_name.get(raw.get("name"))
        if spec is None or spec.name in seen:
            continue
        seen.add(spec.name)
        value = raw.get("value")
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            value = None if value is None else str(value)
        elif isinstance(value, int):
            value = float(value)
        try:
            confidence = min(max(float(raw.get("confidence", 0.0)), 0.0), 1.0)
        except (TypeError, ValueError):
            confidence = 0.0
        redacted = False
        if isinstance(value, str):
            value, redacted = mask_pii(value)
            if spec.sensitive and value and not redacted:
                value, redacted = "*" * len(value), True
        cleaned.append(
            ExtractedField(
                name=spec.name,
                value=value,
                unit=raw.get("unit") or spec.unit,
                confidence=confidence,
                needs_confirmation=confidence < threshold or spec.key,
                redacted=redacted,
            )
        )
    return cleaned


def _build_result(
    raw: dict, ref: MediaRef, templates: list[ParseTemplate], threshold: float
) -> MediaParseResult:
    template = next((t for t in templates if t.doc_type == raw.get("doc_type")), None)
    if template is None:
        return MediaParseResult(
            media_id=ref.media_id,
            doc_type=OTHER_DOC_TYPE,
            status="fail",
            warnings=["未识别到可处理的内容"],
        )
    fields = _clean_fields(raw.get("fields"), template.fields, threshold)
    records = [
        ParsedRecord(fields=row_fields)
        for row in (raw.get("records") if isinstance(raw.get("records"), list) else [])
        if isinstance(row, dict)
        and (row_fields := _clean_fields(row.get("fields"), template.record_fields, threshold))
    ]
    all_fields = fields + [f for r in records for f in r.fields]
    if not all_fields:
        status = "fail"
    elif any(f.needs_confirmation for f in all_fields):
        status = "need_confirm"
    else:
        status = "success"
    return MediaParseResult(
        media_id=ref.media_id,
        doc_type=template.doc_type,
        status=status,
        fields=fields,
        records=records,
        warnings=[] if all_fields else ["未识别到可处理的内容"],
    )


async def parse_media(
    ctx: ExecutionContext,
    ref: MediaRef,
    *,
    templates: list[ParseTemplate],
    agent_id: str,
    threshold: float = CONFIRM_THRESHOLD,
    model_role: str = "sub_agent",
) -> MediaParseResult:
    """Parse one image. Raw bytes are discarded afterwards whatever the outcome."""
    if ref.media_id not in ctx.request.media_scope:
        raise MediaAccessDenied(f"{ref.media_id} is not in request media_scope")
    ctx.media.open(ref.media_id, agent_id=agent_id)  # enforces MediaAccessPolicy
    width, height = ref.meta.get("width"), ref.meta.get("height")
    # A context may carry no policy at all (the console and the testbench leave it empty: the
    # health agent refuses model calls under the policy's cost cap). The pixel limit still
    # applies, taken from configs/budgets.yaml, so an oversized image is rejected either way.
    max_pixels = ctx.policy.max_image_pixels if ctx.policy is not None else _default_max_image_pixels()
    if max_pixels and width and height and width * height > max_pixels:
        raise ModalityUnsupportedError(f"image exceeds {max_pixels} pixels")

    messages = [
        Message(role="system", content=_SYSTEM_PROMPT),
        Message(
            role="user",
            content=[TextPart(text=_template_text(templates)), MediaPart(media=ref)],
        ),
    ]
    raw: dict | None = None
    try:
        for _ in range(2):
            if ctx.budget.exhausted():
                raise BudgetExhausted("budget exhausted before media parsing")
            response = await ctx.models.complete(
                ModelRequest(
                    role=model_role,
                    messages=messages,
                    response_format={"type": "json_object"},
                    params={"temperature": 0},
                )
            )
            ctx.budget.charge(response.usage)
            try:
                parsed = json.loads(response.content or "")
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                raw = parsed
                break
            messages = [
                *messages,
                Message(role="assistant", content=response.content or ""),
                Message(role="user", content="上一次输出不是合法 JSON 对象，请只输出要求的 JSON。"),
            ]
    finally:
        ctx.media.discard(ref.media_id)

    if raw is None:
        result = MediaParseResult(
            media_id=ref.media_id,
            doc_type=OTHER_DOC_TYPE,
            status="fail",
            warnings=["图片解析结果不是合法 JSON"],
        )
    else:
        result = _build_result(raw, ref, templates, threshold)

    all_fields = result.fields + [f for r in result.records for f in r.fields]
    ctx.tracer.emit(
        EventType.MEDIA_PARSED,
        {
            "media_id": ref.media_id,
            "doc_type": result.doc_type,
            "status": result.status,
            "field_names": sorted({f.name for f in all_fields}),
            "confirm_fields": sorted({f.name for f in all_fields if f.needs_confirmation}),
            "record_count": len(result.records),
        },
        media_ids=[ref.media_id],
    )
    return result
