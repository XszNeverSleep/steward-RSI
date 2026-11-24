"""F1 receipt / payment-screenshot template for the shared M0 parser."""

from __future__ import annotations

from datetime import date

from personal_agent.agents.financial.ledger.models import (
    EXPENSE_CATEGORIES,
    Draft,
    EntryKind,
    Ledger,
    MediaDraft,
    normalize_category,
)
from personal_agent.contracts.media import ExtractedField, MediaParseResult
from personal_agent.runtime.media.parser import CONFIRM_THRESHOLD, FieldSpec, ParseTemplate

RECEIPT = ParseTemplate(
    doc_type="payment_receipt",
    description="一笔消费的支付截图、小票或账单详情（外卖、超市、扫码支付等）",
    fields=[
        FieldSpec(name="paid_amount", label="实付金额", kind="money", unit="元", key=True),
        FieldSpec(name="total_amount", label="合计金额（优惠前）", kind="money", unit="元"),
        FieldSpec(name="discount", label="优惠金额（正数）", kind="money", unit="元"),
        FieldSpec(name="merchant", label="商户名称"),
        FieldSpec(name="paid_at", label="支付时间，格式 YYYY-MM-DD HH:MM", kind="date"),
        FieldSpec(name="category", label="消费分类"),
    ],
    record_fields=[
        FieldSpec(name="item_name", label="商品名"),
        FieldSpec(name="item_price", label="商品金额", kind="money", unit="元"),
    ],
    instructions=(
        "一张图只对应一笔交易。category 只能从 "
        + " / ".join(c for c in EXPENSE_CATEGORIES if c not in ("还款", "借出", "人情"))
        + " 中选一个：外卖、餐厅、饮品 → 餐饮；超市、便利店、网购 → 购物。"
        "小票上的商品逐行放进 records。看不清的金额不要输出。"
    ),
)


def _field(parsed: MediaParseResult, name: str) -> ExtractedField | None:
    return next((f for f in parsed.fields if f.name == name and f.value is not None), None)


def _number(item: ExtractedField | None) -> float | None:
    if item is None:
        return None
    if isinstance(item.value, float | int):
        return float(item.value)
    try:
        return float(str(item.value).replace(",", "").replace("¥", "").replace("元", "").strip())
    except ValueError:
        return None


def _paid_at(item: ExtractedField | None, today: date) -> tuple[date, str | None]:
    if item is None or not isinstance(item.value, str):
        return today, None
    day, _, clock = item.value.strip().partition(" ")
    try:
        return date.fromisoformat(day), clock[:5] or None
    except ValueError:
        return today, None


def draft_from_parse(parsed: MediaParseResult, index: int, ledger: Ledger, today: date) -> MediaDraft:
    paid, total, discount = (
        _field(parsed, "paid_amount"),
        _field(parsed, "total_amount"),
        _field(parsed, "discount"),
    )
    amount = _number(paid)
    total_value, discount_value = _number(total), _number(discount)
    if amount is None and total_value is not None:
        amount = round(total_value - (discount_value or 0.0), 2)
    low = [
        f.name
        for f in (paid, total)
        if f is not None and f.confidence < CONFIRM_THRESHOLD
    ]
    low += [
        f"第 {i} 件商品金额"
        for i, record in enumerate(parsed.records, start=1)
        for f in record.fields
        if f.name == "item_price" and f.confidence < CONFIRM_THRESHOLD
    ]

    merchant_field = _field(parsed, "merchant")
    merchant = str(merchant_field.value) if merchant_field else None
    category_field = _field(parsed, "category")
    category = normalize_category(EntryKind.EXPENSE, str(category_field.value) if category_field else "购物")
    day, clock = _paid_at(_field(parsed, "paid_at"), today)

    items = []
    for record in parsed.records:
        name = next((f.value for f in record.fields if f.name == "item_name"), None)
        price = next((f.value for f in record.fields if f.name == "item_price"), None)
        if name:
            items.append(f"{name} {price:.2f}" if isinstance(price, float) else str(name))
    note_parts = []
    if items:
        note_parts.append(f"共 {len(items)} 件商品：" + "、".join(items))
    if discount_value:
        note_parts.append(f"优惠 {discount_value:.2f} 元")

    missing = [] if amount is not None and amount > 0 else ["amount"]
    draft = Draft(
        kind=EntryKind.EXPENSE,
        category=category,
        amount=amount if not missing else None,
        date=day,
        time=clock,
        item=merchant or "截图消费",
        merchant=merchant,
        note="；".join(note_parts),
        source="image",
        missing=missing,
    )
    duplicate = next(
        (
            e.id
            for e in ledger.entries
            if amount is not None
            and e.date == day
            and abs(e.amount - amount) < 0.005
            and (merchant is None or e.merchant is None or e.merchant == merchant)
        ),
        None,
    )
    return MediaDraft(index=index, draft=draft, low_confidence=low, duplicate_of=duplicate)
