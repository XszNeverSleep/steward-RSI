"""Strip secrets / PII before payload snapshots are persisted. Media is never inlined."""

import re
from typing import Any

# ID card first: 18-digit ID numbers would otherwise match the bank-card range.
_ID_CARD = re.compile(r"(?<![\dA-Za-z])(\d{3})\d{11}(\d{3}[\dXx])(?![\dA-Za-z])")
_BANK_CARD = re.compile(r"(?<!\d)(\d{4})(?:[ -]?\d){8,11}[ -]?(\d{4})(?!\d)")
_PHONE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")


def mask_pii(text: str) -> tuple[str, bool]:
    """Mask ID card, bank card and mobile numbers. Returns (masked_text, changed)."""
    masked = _ID_CARD.sub(lambda m: f"{m.group(1)}{'*' * 11}{m.group(2)}", text)
    masked = _BANK_CARD.sub(r"\1 **** **** \2", masked)
    masked = _PHONE.sub(r"\1****\2", masked)
    return masked, masked != text


def redact(payload: Any) -> Any:
    if isinstance(payload, str):
        return mask_pii(payload)[0]
    if isinstance(payload, dict):
        return {key: redact(value) for key, value in payload.items()}
    if isinstance(payload, list | tuple):
        return [redact(item) for item in payload]
    return payload
