"""Local-only daily archive of phone HealthKit data into the encrypted H1 profile.

The phone cache remains the source of truth for individual samples. The profile keeps
bounded per-day aggregates so the console memory drawer can show which days were stored.
Nothing here sends values to a model: service._plan_and_run excludes `daily_records`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import DailyHealthRecord, DailyMetricSummary, ProfilePatch

MAX_ARCHIVE_DAYS = 366
SUMMARY_KEYS = (
    "count", "unit", "raw_sample_sum", "average", "minimum", "maximum", "categories",
    "asleep_minutes", "stage_minutes",
)


def build_daily_records(
    responses: dict[str, dict], *, stale: bool, complete: bool
) -> dict[str, dict]:
    """Merge per-metric `byDay` aggregates into per-day records of plain JSON."""
    merged: dict[str, dict[str, Any]] = {}
    for metric, payload in responses.items():
        # byDay is derived from every cache file, not from the capped `samples` list,
        # so it stays complete even when the sample response was truncated. The record's
        # `complete` flag still marks that the returned samples were bounded by `limit`.
        by_day = payload.get("byDay")
        if not isinstance(by_day, dict):
            continue
        for day, summary in by_day.items():
            if not isinstance(day, str) or not isinstance(summary, dict) or not summary.get("count"):
                continue
            try:
                item = DailyMetricSummary.model_validate(
                    {key: summary[key] for key in SUMMARY_KEYS if summary.get(key) is not None}
                )
            except ValidationError:
                continue
            merged.setdefault(day, {})[metric] = item.model_dump(mode="json")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    return {
        day: DailyHealthRecord(
            day=day, archived_at=now, stale=stale, complete=complete, metrics=metrics
        ).model_dump(mode="json")
        for day, metrics in merged.items()
    }


def archive_daily_phone_data(
    ctx: HealthContext, responses: dict[str, dict], *, stale: bool, complete: bool
) -> tuple[list[str], str | None]:
    """Write the queried days into the encrypted profile; returns (days, error)."""
    if not ctx.auto_archive_daily:
        return [], None
    if ctx.store is None:
        return [], "未配置加密档案存储，未归档"
    days = build_daily_records(responses, stale=stale, complete=complete)
    if not days:
        return [], "缓存覆盖不足或没有按天摘要，未归档"
    try:
        current, version = ctx.profile()
        records = dict(current.get("daily_records") or {})
        # Merge per metric, not per day: a later query for exerciseTime must not wipe
        # the sleepAnalysis summary archived by an earlier query on the same day.
        for day, record in days.items():
            existing = records.get(day)
            if isinstance(existing, dict):
                metrics = dict(existing.get("metrics") or {})
                metrics.update(record.get("metrics") or {})
                records[day] = {**existing, **record, "metrics": metrics}
            else:
                records[day] = record
        if len(records) > MAX_ARCHIVE_DAYS:
            records = dict(sorted(records.items())[-MAX_ARCHIVE_DAYS:])
        payload = ProfilePatch.model_validate(
            current | {"daily_records": records}
        ).model_dump(exclude_none=True, mode="json")
        ctx.store.save_profile(ctx.owner, payload, version, ctx.generation())
    except (ValidationError, HealthError, ValueError, TypeError) as exc:
        return [], f"档案写入失败，未归档：{type(exc).__name__}"
    return sorted(days), None
