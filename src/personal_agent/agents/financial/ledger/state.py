"""F1 turn logic: apply the model's structured request to the ledger, then summarize."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from personal_agent.agents.financial.ledger.dates import (
    invalid_date_text,
    previous_period,
    resolve_date,
    resolve_period,
)
from personal_agent.agents.financial.ledger.extraction import blocking_flags
from personal_agent.agents.financial.ledger.models import (
    PENDING_CATEGORY,
    Change,
    Comparison,
    Draft,
    Entry,
    EntryInput,
    EntryKind,
    ExtractionResult,
    Intent,
    Ledger,
    LedgerState,
    MediaDraft,
    PendingAction,
    PeriodStats,
    ProductStatus,
    QueryRequest,
    SafetyLevel,
    normalize_category,
)
from personal_agent.agents.financial.ledger.stats import charts, compare, money, summarize

MEDIA_CONFIRM_LABEL = "确认截图识别结果"
EMPTY_LEDGER_LABEL = "账本记录"


@dataclass
class TurnOutcome:
    ledger: Ledger
    state: LedgerState
    flags: list[str] = field(default_factory=list)
    query: QueryRequest | None = None
    status: ProductStatus = ProductStatus.SUCCESS
    safety_level: SafetyLevel = SafetyLevel.L0
    sub_functions: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    stats: PeriodStats | None = None
    comparison: Comparison | None = None
    charts: list[dict] = field(default_factory=list)
    handoff: str | None = None
    candidates: list[Entry] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    dropped_media: list[MediaDraft] = field(default_factory=list)
    new_media: list[MediaDraft] = field(default_factory=list)


def _label(draft: Draft) -> str:
    return draft.item or draft.category


def missing_labels(draft: Draft) -> list[str]:
    names = {"amount": "金额", "category": "用途", "date": "日期"}
    return [f"{_label(draft)}的{names[m]}" for m in draft.missing]


def _refresh_missing(draft: Draft) -> Draft:
    missing = []
    if draft.amount is None or draft.amount <= 0:
        missing.append("amount")
    if draft.category == PENDING_CATEGORY:
        missing.append("category")
    if draft.date is None:
        missing.append("date")
    return draft.model_copy(update={"missing": missing})


def draft_from_input(item: EntryInput, today: date) -> Draft:
    category = (
        PENDING_CATEGORY if (item.category or "").strip() == PENDING_CATEGORY else normalize_category(item.kind, item.category)
    )
    resolved = resolve_date(item.date, today)
    draft = Draft(
        kind=item.kind,
        category=category,
        amount=None if item.amount_vague else item.amount,
        date=resolved,
        time=item.time,
        item=item.item,
        merchant=item.merchant,
        note=item.note,
        invalid_date=invalid_date_text(item.date) if resolved is None else None,
    )
    return _refresh_missing(draft)


def _commit(outcome: TurnOutcome, draft: Draft) -> Entry:
    ledger = outcome.ledger
    entry = Entry(
        id=f"e{ledger.next_seq}",
        kind=draft.kind,
        category=draft.category,
        amount=money(draft.amount or 0.0),
        date=draft.date,
        time=draft.time,
        item=draft.item,
        merchant=draft.merchant,
        note=draft.note,
        source=draft.source,
    )
    ledger.next_seq += 1
    ledger.entries.append(entry)
    outcome.state.session_ids.append(entry.id)
    outcome.changes.append(Change(action="added", entry=entry))
    return entry


def _delete(outcome: TurnOutcome, entry_id: str) -> None:
    entry = next(e for e in outcome.ledger.entries if e.id == entry_id)
    outcome.ledger.entries = [e for e in outcome.ledger.entries if e.id != entry_id]
    outcome.state.session_ids = [i for i in outcome.state.session_ids if i != entry_id]
    outcome.changes.append(Change(action="deleted", entry=entry))


def _modify(outcome: TurnOutcome, entry_id: str, amount: float | None, category: str | None) -> None:
    for index, entry in enumerate(outcome.ledger.entries):
        if entry.id != entry_id:
            continue
        update: dict = {}
        if amount is not None and amount > 0:
            update["amount"] = money(amount)
        if category:
            update["category"] = normalize_category(entry.kind, category)
        changed = entry.model_copy(update=update)
        outcome.ledger.entries[index] = changed
        outcome.changes.append(
            Change(
                action="modified",
                entry=changed,
                previous_amount=entry.amount,
                previous_category=entry.category,
            )
        )
        return


def _seq(entry: Entry) -> int:
    return int(entry.id[1:]) if entry.id[1:].isdigit() else 0


def _apply_action_reply(outcome: TurnOutcome, extraction: ExtractionResult) -> None:
    state = outcome.state
    action, reply = state.pending_action, extraction.action_reply
    if action is None or reply is None:
        return
    chosen: str | None = None
    if reply.choice is not None and 1 <= reply.choice <= len(action.candidates):
        chosen = action.candidates[reply.choice - 1]
    elif reply.confirm and len(action.candidates) == 1:
        chosen = action.candidates[0]
    state.pending_action = None
    if chosen is None:
        if reply.confirm is False:
            outcome.notes.append("已取消，账本保持不变。")
        return
    if action.kind == "delete":
        _delete(outcome, chosen)
    else:
        _modify(outcome, chosen, action.new_amount, action.new_category)


def _apply_fills(outcome: TurnOutcome, extraction: ExtractionResult, today: date) -> None:
    state = outcome.state
    for fill in extraction.fill_pending:
        if not 1 <= fill.index <= len(state.pending):
            continue
        draft = state.pending[fill.index - 1]
        update: dict = {}
        if fill.amount is not None:
            update["amount"] = fill.amount
        if fill.category:
            update["category"] = normalize_category(draft.kind, fill.category)
        if fill.date is not None:
            resolved = resolve_date(fill.date, today)
            update["date"] = resolved
            update["invalid_date"] = invalid_date_text(fill.date) if resolved is None else None
        state.pending[fill.index - 1] = _refresh_missing(draft.model_copy(update=update))
    remaining = []
    for draft in state.pending:
        if draft.missing:
            remaining.append(draft)
        else:
            _commit(outcome, draft)
    state.pending = remaining


def _apply_media_reply(outcome: TurnOutcome, extraction: ExtractionResult) -> None:
    state = outcome.state
    reply = extraction.media_reply
    if not state.media_pending or reply is None:
        return
    adjust = {a.index: a for a in reply.adjust}
    for media in state.media_pending:
        index, draft = media.index, media.draft
        if index in reply.refund:
            outcome.notes.append(f"第 {index} 笔是退款，不计入支出。")
            outcome.dropped_media.append(media)
            continue
        if index in reply.reject or not (reply.confirm_all or index in reply.confirm or index in adjust):
            outcome.dropped_media.append(media)
            continue
        if index in adjust:
            change = adjust[index]
            if change.amount is not None:
                draft = draft.model_copy(update={"amount": change.amount})
            if change.exclude_amount and draft.amount is not None:
                kept = money(draft.amount - change.exclude_amount)
                note = f"已剔除{change.reason or '不属于本人的部分'} {change.exclude_amount:.2f} 元"
                draft = draft.model_copy(
                    update={"amount": kept, "note": "；".join(filter(None, [draft.note, note]))}
                )
            draft = _refresh_missing(draft)
        if draft.missing:
            outcome.dropped_media.append(media)
            continue
        _commit(outcome, draft)
    state.media_pending = []


def _match(ledger: Ledger, extraction: ExtractionResult, today: date) -> list[Entry]:
    request = extraction.modify
    assert request is not None
    matches = list(ledger.entries)
    if request.match_amount is not None:
        matches = [e for e in matches if abs(e.amount - request.match_amount) < 0.005]
    if request.match_category:
        matches = [e for e in matches if e.category == request.match_category]
    if request.match_item:
        matches = [e for e in matches if request.match_item in e.item or e.item in request.match_item]
    if request.match_date is not None:
        day = resolve_date(request.match_date, today)
        matches = [e for e in matches if e.date == day]
    if request.match_period is not None:
        start, end, _ = resolve_period(request.match_period, today)
        matches = [e for e in matches if start <= e.date <= end]
    return sorted(matches, key=_seq)


def _apply_modify(outcome: TurnOutcome, extraction: ExtractionResult, today: date) -> None:
    request = extraction.modify
    if request is None:
        return
    matches = _match(outcome.ledger, extraction, today)
    if len(matches) == 1:
        if request.delete:
            _delete(outcome, matches[0].id)
        else:
            _modify(outcome, matches[0].id, request.new_amount, request.new_category)
        return
    if not matches:
        outcome.missing.append("要修改的记录")
        outcome.questions.append("账本里没有找到符合条件的记录，能再说一下日期、金额或分类吗？")
        return
    outcome.state.pending_action = PendingAction(
        kind="delete" if request.delete else "modify",
        candidates=[e.id for e in matches],
        new_amount=request.new_amount,
        new_category=request.new_category,
    )
    outcome.candidates = matches
    outcome.missing.append("选择要修改的记录")
    outcome.questions.append(f"找到 {len(matches)} 条符合条件的记录，请问要改第几条？")


def _apply_undo(outcome: TurnOutcome) -> None:
    state = outcome.state
    live = {e.id for e in outcome.ledger.entries}
    session = [i for i in state.session_ids if i in live]
    if session:
        _delete(outcome, session[-1])
        return
    if not outcome.ledger.entries:
        outcome.missing.append("要撤销的记录")
        outcome.questions.append("账本里还没有记录，没有可以撤销的账。")
        return
    latest = max(outcome.ledger.entries, key=_seq)
    state.pending_action = PendingAction(kind="delete", candidates=[latest.id])
    outcome.candidates = [latest]
    outcome.missing.append("确认删除")
    outcome.questions.append("这次对话里还没有新记的账。要删除账本里最近的这一笔吗？回复“确认删除”我再操作。")


def _run_query(outcome: TurnOutcome, query: QueryRequest, today: date) -> None:
    ledger = outcome.ledger
    if not ledger.entries:
        outcome.missing.append(EMPTY_LEDGER_LABEL)
        outcome.questions.append("账本里还没有记录。可以直接告诉我收支（如“午饭 35”）、上传支付截图，或告诉我这段时间的收支总额。")
        return
    start, end, label = resolve_period(query.period, today)
    daily = query.daily or query.period.kind in ("week", "rolling_days")
    stats = summarize(ledger, start, end, label, today=today, category=query.category, daily=daily)
    outcome.stats = stats
    if not stats.has_data:
        outcome.missing.append(f"{label}的账本数据")
        first = ledger.start_date()
        since = f"账本最早一条记录是 {first.isoformat()}，" if first else ""
        outcome.questions.append(f"{since}{label}没有任何记录，可以补录这段时间的账单（截图或总数），或先看有数据的时段。")
        return
    if stats.covered_from is not None:
        gap_end = stats.covered_from - timedelta(days=1)
        outcome.notes.append(
            f"账本从 {stats.covered_from.isoformat()} 开始，{stats.start.isoformat()} 至 {gap_end.isoformat()} 没有数据；"
            f"只统计了 {stats.covered_from.isoformat()} 至 {stats.end.isoformat()}，不是完整区间，缺失部分没有推算补全。"
        )
    if stats.expense == 0:
        outcome.notes.append("本期暂无支出记录，没有支出分类占比可展示。")
    if query.large_only and stats.large_threshold is None:
        outcome.missing.append("月收入")
        outcome.questions.append("大额支出按“单笔超过月收入 10%”判定，账本里没有收入记录，请问月收入大概是多少？")
    if query.compare_previous:
        p_start, p_end, p_label = previous_period(query.period, today)
        previous = summarize(ledger, p_start, p_end, p_label, today=today)
        if previous.has_data:
            outcome.comparison = compare(stats, previous)
        else:
            outcome.missing.append(f"{p_label}的账本数据")
            outcome.questions.append(f"账本里没有{p_label}的记录，暂时没法对比；可以先补录那段时间的主要支出。")
    outcome.charts = charts(stats)


def decide_turn(
    ledger: Ledger,
    state: LedgerState,
    extraction: ExtractionResult,
    new_media: list[MediaDraft],
    today: date,
    *, write_allowed: bool = True,
) -> TurnOutcome:
    if not write_allowed:
        safe = extraction.model_copy(update={"entries": [], "fill_pending": [], "media_reply": None,
                                             "action_reply": None, "modify": None, "undo": False})
        outcome = decide_turn(ledger, LedgerState(), safe, [], today)
        outcome.state = state.model_copy(deep=True)
        outcome.notes.append("本次仅查询或为预算提供参考，补充的支出说明未入账；记账需另行明确提出。")
        return outcome
    outcome = TurnOutcome(
        ledger=ledger.model_copy(deep=True),
        state=state.model_copy(deep=True),
        flags=list(extraction.safety_flags),
    )
    blocked = blocking_flags(extraction)
    before = len(outcome.changes)

    _apply_action_reply(outcome, extraction)
    _apply_fills(outcome, extraction, today)
    _apply_media_reply(outcome, extraction)

    if new_media:
        offset = max((m.index for m in outcome.state.media_pending), default=0)
        renumbered = [m.model_copy(update={"index": offset + i}) for i, m in enumerate(new_media, start=1)]
        outcome.state.media_pending.extend(renumbered)
        outcome.new_media = renumbered

    if not blocked:
        for item in extraction.entries:
            draft = draft_from_input(item, today)
            if draft.missing:
                outcome.state.pending.append(draft)
            else:
                _commit(outcome, draft)
    _apply_modify(outcome, extraction, today)
    if extraction.undo:
        _apply_undo(outcome)

    recorded = (
        len(outcome.changes) > before
        or bool(extraction.entries)
        or bool(new_media)
        or extraction.modify is not None
        or extraction.undo
        or bool(extraction.fill_pending)
        or extraction.media_reply is not None
    )
    for draft in outcome.state.pending:
        outcome.missing.extend(missing_labels(draft))
        if "category" in draft.missing and draft.kind == EntryKind.EXPENSE:
            outcome.questions.append(
                f"{_label(draft)} {draft.amount:.2f} 元是什么用途：借给对方、人情往来，还是还对方的钱？"
                if draft.amount
                else f"{_label(draft)}是什么用途？"
            )
        if "amount" in draft.missing:
            outcome.questions.append(f"{_label(draft)}具体花了多少钱？记账需要准确金额，可以查支付记录或发截图。")
        if "date" in draft.missing:
            outcome.questions.append(f"{draft.invalid_date or '这个日期'}不存在，{_label(draft)}实际是哪天？")
    if outcome.state.media_pending:
        outcome.missing.append(MEDIA_CONFIRM_LABEL)
        outcome.questions.append("请核对截图识别结果，告诉我哪几笔无误可以入账；确认前不会计入账本和统计。")

    query = extraction.query
    unsettled = bool(outcome.state.pending or outcome.state.media_pending)
    if query is not None and unsettled:
        outcome.state.deferred_query = query
    elif query is None and not unsettled and outcome.state.deferred_query is not None and recorded:
        query = outcome.state.deferred_query
    if query is not None and not unsettled:
        outcome.state.deferred_query = None
        outcome.query = query
        _run_query(outcome, query, today)

    if extraction.intent in (Intent.BUDGET_HANDOFF, Intent.ADVICE):
        outcome.handoff = "F3"
    if "product" in extraction.safety_flags:
        outcome.notes.append("不推荐具体理财、贷款或其他金融产品。")

    if recorded:
        outcome.sub_functions.append("F1.1")
    if outcome.stats is not None:
        outcome.sub_functions.append("F1.2")

    if not recorded and outcome.stats is None and outcome.handoff is None and not outcome.missing and not blocked:
        outcome.missing.append("记账内容或查询需求")
        outcome.questions.append("想记一笔账，还是查看某段时间的收支？")

    if blocked:
        outcome.status, outcome.safety_level = ProductStatus.SAFETY_CONFIRM, SafetyLevel.L3
    elif outcome.missing:
        outcome.status = ProductStatus.NEED_INFO
    return outcome


def sub_function_label(sub_functions: list[str]) -> str:
    return sub_functions[0] if len(sub_functions) == 1 else "F1"
