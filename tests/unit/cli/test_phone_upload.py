"""Phone health uploads: device tokens, shortcut parsing and the per-account encrypted cache."""

import base64
import importlib
import json
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path

import pytest

from personal_agent.cli import phone_accounts
from personal_agent.cli.accounts import Accounts
from personal_agent.cli.phone_upload import (
    PhoneCache,
    UploadError,
    make_server,
    parse_shortcut,
)

MCP_DIR = Path(__file__).resolve().parents[3] / "integrations/health/ai-health-sync-ios/mcp-server"
KEY = b"k" * 32
METRICS = frozenset({"steps", "heartRate", "sleepAnalysis", "heartRateVariability", "height"})
CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _iso(hour: int, day: int = 11) -> str:
    return datetime(2026, 12, day, hour, 0, tzinfo=CST).isoformat()


# ----------------------------------------------------------------- device tokens


def test_device_token_is_upload_credential_for_its_account(tmp_path):
    accounts = Accounts(tmp_path / "a.sqlite3")
    alice = accounts.register("alice", "password-123")
    bob = accounts.register("bob", "password-123")
    device, token = accounts.issue_device(alice, "我的 iPhone")
    found = accounts.device(token)
    assert found is not None and found[0].id == alice.id and found[1].id == device.id
    assert found[1].last_seen is not None
    # A device token is not a browser session and vice versa.
    assert accounts.session(token) is None
    assert accounts.device(accounts.issue_session(alice)) is None
    # Only the owning account can revoke it.
    assert accounts.revoke_device(bob.id, device.id) is False
    assert [d.id for d in accounts.list_devices(alice.id)] == [device.id]
    assert accounts.revoke_device(alice.id, device.id) is True
    assert accounts.device(token) is None
    with pytest.raises(ValueError):
        accounts.issue_device(alice, "bad\nname")


def test_device_tokens_die_with_the_account(tmp_path):
    accounts = Accounts(tmp_path / "a.sqlite3")
    alice = accounts.register("alice", "password-123")
    _, token = accounts.issue_device(alice, "")
    assert accounts.remove("alice")
    assert accounts.device(token) is None


# ----------------------------------------------------------------- owners and directories


def test_owner_mapping_keeps_legacy_data_with_its_account(tmp_path, monkeypatch):
    monkeypatch.setenv("HEALTH_USER_ID", "finhe-local")
    monkeypatch.setenv("HEALTHSYNC_OWNER_ID", "finhe-local")
    monkeypatch.setenv("HEALTHSYNC_DATA_DIR", str(tmp_path / "legacy"))
    monkeypatch.setenv(phone_accounts.ACCOUNTS_DIR_ENV, str(tmp_path / "accounts"))
    monkeypatch.setenv(phone_accounts.LEGACY_ENV, "Finhe")
    account_id = uuid.uuid4().hex
    assert phone_accounts.owner_for(account_id, "finhe") == "finhe-local"
    assert phone_accounts.phone_dir_for("finhe-local") == tmp_path / "legacy"
    assert phone_accounts.owner_for(account_id, "other") == f"acct-{account_id}"
    assert phone_accounts.phone_dir_for(f"acct-{account_id}") == tmp_path / "accounts" / account_id
    assert phone_accounts.owner_for("../etc", "other") is None
    assert phone_accounts.phone_dir_for("acct-../../x") is None


# ----------------------------------------------------------------- shortcut parsing


def test_shortcut_lines_are_grouped_by_local_day():
    lines = "\n".join([
        f"1,234,{_iso(9)},{_iso(10)}",
        f"300,{_iso(23, 10)},{_iso(23, 10).replace('23:00', '23:59')}",
        "",
    ])
    metric, by_day = parse_shortcut({"type": "步数", "lines": lines}, METRICS, NOW)
    assert metric == "steps"
    assert {day: [s["value"] for s in rows] for day, rows in by_day.items()} == {
        "2026-12-11": [1234.0], "2026-12-10": [300.0],
    }
    sample = by_day["2026-12-11"][0]
    assert sample["unit"] == "count" and sample["sourceName"] == "快捷指令"
    uuid.UUID(sample["id"])


def test_shortcut_converts_display_units_and_sleep_stages():
    _, hrv = parse_shortcut({"type": "heartRateVariability", "lines": f"45,{_iso(8)},{_iso(8)}"}, METRICS, NOW)
    assert hrv["2026-12-11"][0]["value"] == pytest.approx(0.045)
    _, height = parse_shortcut(
        {"type": "height", "unit": "cm", "samples": [{"value": 175, "start": _iso(8), "end": _iso(8)}]},
        METRICS, NOW,
    )
    assert height["2026-12-11"][0]["value"] == pytest.approx(1.75)
    lines = "\n".join(f"{stage},{_iso(h)},{_iso(h + 1)},Apple Watch" for h, stage in (
        (1, "核心睡眠"), (2, "深度睡眠"), (3, "快速眼动睡眠"), (4, "清醒"), (5, "卧床"), (6, "AsleepUnspecified"),
    ))
    _, sleep = parse_shortcut({"type": "睡眠分析", "lines": lines}, METRICS, NOW)
    rows = sleep["2026-12-11"]
    assert [s["value"] for s in sorted(rows, key=lambda s: s["startDate"])] == [3, 4, 5, 2, 0, 1]
    assert {s["sourceName"] for s in rows} == {"Apple Watch"}


@pytest.mark.parametrize("body", [
    {"type": "weight", "lines": f"60,{_iso(8)},{_iso(8)}"},          # not authorised
    {"type": "steps", "lines": "12,yesterday,today"},                  # no ISO dates
    {"type": "steps", "lines": f"12,{_iso(8)}"},                       # missing end
    {"type": "steps", "lines": "12,2026-11-01T08:00:00+08:00,2026-11-01T09:00:00+08:00"},  # > 31 days
    {"type": "steps", "lines": f"12,{_iso(21)},{_iso(22)}"},           # in the future
    {"type": "steps", "lines": f"-5,{_iso(8)},{_iso(9)}"},             # negative
    {"type": "steps", "lines": ""},                                    # nothing found
    {"type": "steps", "lines": "x", "extra": 1},                       # unknown field
])
def test_shortcut_rejects_bad_input(body):
    with pytest.raises(UploadError):
        parse_shortcut(body, METRICS, NOW)


# ----------------------------------------------------------------- encrypted cache


def _read_with_healthsync(monkeypatch, owner: str, path: Path) -> dict:
    """Decrypt with the real HealthSync reader the Health agent uses."""
    monkeypatch.syspath_prepend(str(MCP_DIR))
    monkeypatch.setenv("HEALTHSYNC_CACHE_CONSENT", "yes")
    monkeypatch.setenv("HEALTHSYNC_OWNER_ID", owner)
    monkeypatch.setenv("HEALTHSYNC_ENCRYPTION_KEY", base64.urlsafe_b64encode(KEY).decode())
    cache_security = importlib.import_module("cache_security")
    return cache_security.read_file(path)


def test_shortcut_upload_is_readable_by_healthsync_and_bound_to_owner(tmp_path, monkeypatch):
    cache = PhoneCache(KEY, METRICS)
    body = {"type": "steps", "lines": f"100,{_iso(9)},{_iso(10)}\n200,{_iso(10)},{_iso(11)}"}
    result = cache.store_shortcut("acct-a", tmp_path / "a", body, NOW)
    assert result["received"] == 2 and result["stored"] == {"2026-12-11": 2}
    path = tmp_path / "a" / "2026-12-11-steps.json"
    obj = _read_with_healthsync(monkeypatch, "acct-a", path)
    assert obj["mode"] == "phone-shortcut" and obj["day"] == "2026-12-11" and obj["type"] == "steps"
    assert [s["value"] for s in obj["samples"]] == [100.0, 200.0]
    # Another owner cannot decrypt (or overwrite) it even with the same key.
    monkeypatch.setenv("HEALTHSYNC_OWNER_ID", "acct-b")
    with pytest.raises(ValueError):
        sys.modules["cache_security"].read_file(path)
    with pytest.raises(UploadError):
        cache.store_shortcut("acct-b", tmp_path / "a", body, NOW)


def test_hourly_totals_replace_and_app_snapshot_wins(tmp_path):
    cache = PhoneCache(KEY, METRICS)
    folder = tmp_path / "a"
    cache.store_shortcut("acct-a", folder, {"type": "steps", "lines": f"100,{_iso(9)},{_iso(10)}"}, NOW)
    cache.store_shortcut("acct-a", folder, {"type": "steps", "lines": f"150,{_iso(9)},{_iso(10)}"}, NOW)
    obj = cache.read("acct-a", folder / "2026-12-11-steps.json")
    assert [s["value"] for s in obj["samples"]] == [150.0]

    exported = NOW.isoformat()
    app = {
        "version": 1, "deviceID": "iphone", "day": "2026-12-11", "type": "steps",
        "rangeStart": _iso(0), "rangeEnd": datetime(2026, 12, 12, tzinfo=CST).isoformat(),
        "exportedAt": exported,
        "samples": [{"id": str(uuid.uuid4()), "type": "steps", "value": 900, "unit": "count",
                     "startDate": _iso(9), "endDate": _iso(10), "sourceName": "iPhone"}],
    }
    assert cache.store_app("acct-a", folder, app, NOW)["samplesStored"] == 1
    later = cache.store_shortcut("acct-a", folder, {"type": "steps", "lines": f"50,{_iso(11)},{_iso(12)}"}, NOW)
    assert later["keptAppDays"] == ["2026-12-11"] and later["stored"] == {}
    obj = cache.read("acct-a", folder / "2026-12-11-steps.json")
    assert obj["mode"] == "phone-push" and [s["value"] for s in obj["samples"]] == [900]
    # An App snapshot older than the stored one is refused.
    older = dict(app, exportedAt=(NOW - timedelta(seconds=60)).isoformat())
    with pytest.raises(UploadError):
        cache.store_app("acct-a", folder, older, NOW)

    status = cache.status("acct-a", folder, NOW.date())
    assert status["items"] == [{"day": "2026-12-11", "type": "steps", "label": "步数", "samples": 1,
                                "mode": "phone-push", "exportedAt": exported}]


# ----------------------------------------------------------------- HTTP receiver


def test_receiver_requires_gateway_identity_and_device(tmp_path, monkeypatch):
    monkeypatch.setenv(phone_accounts.ACCOUNTS_DIR_ENV, str(tmp_path / "accounts"))
    monkeypatch.delenv(phone_accounts.LEGACY_ENV, raising=False)
    server = make_server("127.0.0.1", 0, PhoneCache(KEY, METRICS))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    account_id = uuid.uuid4().hex
    now = datetime.now(UTC).astimezone(CST).replace(microsecond=0)
    body = json.dumps({"type": "steps", "lines": f"42,{(now - timedelta(hours=1)).isoformat()},{now.isoformat()}"})

    def post(headers):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            connection.request("POST", "/api/v1/shortcut", body=body,
                               headers={"Content-Type": "application/json", **headers})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    try:
        assert post({})[0] == 401
        assert post({"X-Steward-Account": account_id, "X-Steward-User": "bob"})[0] == 401
        status, payload = post({"X-Steward-Account": account_id, "X-Steward-User": "bob",
                                "X-Steward-Device": "d1"})
        assert status == 200 and payload["received"] == 1, payload
        assert list((tmp_path / "accounts" / account_id).glob("*-steps.json"))
    finally:
        server.shutdown()
        server.server_close()
