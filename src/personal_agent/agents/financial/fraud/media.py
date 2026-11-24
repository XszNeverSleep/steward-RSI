"""F6 chat / SMS / web-page screenshot template for the shared M0 parser."""

from __future__ import annotations

from personal_agent.agents.financial.fraud.models import Screenshot
from personal_agent.contracts.media import ExtractedField, MediaParseResult
from personal_agent.runtime.media.parser import CONFIRM_THRESHOLD, FieldSpec, ParseTemplate

MESSAGE_SCREENSHOT = ParseTemplate(
    doc_type="message_screenshot",
    description="聊天记录、群聊、短信、网页或 App 页面的截图",
    fields=[
        FieldSpec(name="channel", label="截图类型：聊天 / 群聊 / 短信 / 网页 / App 页面"),
        FieldSpec(name="sender", label="发送方名称或号码，页面则写所属机构或 App 名称"),
        FieldSpec(name="content", label="图中主要文字，按原文抄写，多条消息用换行分开"),
        FieldSpec(name="link_domain", label="图中出现的链接或地址栏域名"),
        FieldSpec(name="official_marks", label="能看到的官方标识，如官方 App 界面、官方服务号码、产品风险评级"),
    ],
    instructions=(
        "只抄写图中能看清的文字，不要补全、不要判断真假。content 看不清时 confidence 必须低于 0.85。"
        "图片与聊天、短信、网页、App 页面都无关时 doc_type 为 other。"
    ),
)


def _value(parsed: MediaParseResult, name: str) -> ExtractedField | None:
    return next((f for f in parsed.fields if f.name == name and f.value not in (None, "")), None)


def screenshot_from_parse(parsed: MediaParseResult, index: int) -> Screenshot:
    content = _value(parsed, "content")
    if (
        parsed.doc_type != MESSAGE_SCREENSHOT.doc_type
        or content is None
        or content.confidence < CONFIRM_THRESHOLD
    ):
        return Screenshot(index=index, readable=False)
    channel = _value(parsed, "channel")
    lines = []
    for name, label in (
        ("channel", "类型"),
        ("sender", "来源"),
        ("content", "内容"),
        ("link_domain", "链接 / 域名"),
        ("official_marks", "官方标识"),
    ):
        item = _value(parsed, name)
        if item is not None:
            lines.append(f"{label}：{item.value}")
    return Screenshot(
        index=index,
        readable=True,
        channel=str(channel.value) if channel else None,
        summary="\n".join(lines),
    )
