from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from threading import Barrier
from uuid import UUID

import pytest

from personal_agent.cli import accounts
from personal_agent.cli.accounts import Accounts

_PASSWORD = "an example passphrase"


def test_register_authenticate_and_reuse_account_store(tmp_path):
    path = tmp_path / "state" / "accounts #?.sqlite3"
    store = Accounts(path)
    first = store.register("Account.One", "界")
    second = store.register("徐象华", _PASSWORD)

    assert first.id == UUID(first.id).hex
    assert first.username == "Account.One"
    assert not first.reviewer and not first.admin
    assert second.username == "徐象华"
    assert first.id != second.id
    assert path.stat().st_mode & 0o777 == 0o600

    reopened = Accounts(path)
    assert reopened.authenticate("account.one", "界") == first
    assert reopened.authenticate("account.one", "") is None
    assert reopened.authenticate("徐象华", _PASSWORD) == second
    assert reopened.authenticate("Account.One", "incorrect password") is None
    assert reopened.authenticate("missing_user", _PASSWORD) is None
    with pytest.raises(ValueError):
        reopened.register("account.one", _PASSWORD)
    with closing(accounts.sqlite3.connect(path)) as db:
        stored = db.execute("SELECT salt, password_hash FROM accounts").fetchall()
    assert len({salt for salt, _ in stored}) == 2
    assert len({digest for _, digest in stored}) == 2
    assert all(len(salt) == 16 and len(digest) == 32 for salt, digest in stored)


def test_registration_failure_keeps_the_store_clean(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    store.register("first", _PASSWORD)
    failures = [
        ("FIRST", _PASSWORD),
        ("bad username", _PASSWORD),
        ("second", ""),
        ("second", "界" * 86),
        ("second", "\ud800" * 12),
    ]
    messages = set()
    for username, password in failures:
        with pytest.raises(ValueError) as raised:
            store.register(username, password)
        messages.add(str(raised.value))
    assert len(messages) == 1
    assert store.register("second", _PASSWORD).username == "second"
    assert store.authenticate("FIRST", _PASSWORD) is not None


def test_concurrent_registration_of_the_same_name_creates_one_account(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    start = Barrier(2)

    def register(attempt):
        start.wait(timeout=5)
        try:
            return store.register("same", _PASSWORD)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(register, ("first", "second")))
    assert sum(account is not None for account in results) == 1


def test_accounts_are_ordinary_until_set_admin_and_sessions_carry_the_role(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    ordinary = store.register("mate", _PASSWORD)
    assert not ordinary.admin and not ordinary.reviewer

    assert store.set_admin("MATE") and store.authenticate("mate", _PASSWORD).admin
    assert store.set_admin("missing-user") is False
    token = store.issue_session(store.authenticate("mate", _PASSWORD))
    assert store.session(token).admin
    assert store.set_admin("mate", admin=False)
    assert not store.authenticate("mate", _PASSWORD).admin
    assert not store.session(token).admin


def test_usernames_accept_chinese_but_reject_unsafe_names(tmp_path):
    path = tmp_path / "accounts.sqlite3"
    store = Accounts(path)
    account = store.register("徐象华", _PASSWORD)
    assert account.username == "徐象华"
    assert Accounts(path).authenticate("徐象华", _PASSWORD) == account
    assert store.register("li.si-2024", _PASSWORD).username == "li.si-2024"
    for bad in (" 空格开头", "a b", ".dot", "-dash", "a\nb", "a\tb", "徐\u200b华", "x" * 65, ""):
        with pytest.raises(ValueError):
            store.register(bad, _PASSWORD)


def test_authenticate_performs_same_password_work_for_unknown_user(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "accounts.sqlite3")
    store.register("first", _PASSWORD)
    calls = []

    def observe(password, salt):
        calls.append((password, len(salt)))
        return b"\0" * 32

    monkeypatch.setattr(accounts, "_password_hash", observe)
    for username in ("first", "unknown"):
        assert store.authenticate(username, _PASSWORD) is None
    assert calls == [(_PASSWORD.encode("utf-8"), 16)] * 2


def test_session_hashes_expiry_and_revocation(tmp_path, monkeypatch):
    path = tmp_path / "accounts.sqlite3"
    store = Accounts(path)
    account = store.register("first", _PASSWORD)
    now = [100_000.0]
    monkeypatch.setattr(accounts.time, "time", lambda: now[0])
    token = store.issue_session(account)
    other_token = store.issue_session(account)
    assert token != other_token
    assert store.session(token) == account
    assert store.session("invalid token") is None
    assert store.session("a" * 43) is None

    with closing(accounts.sqlite3.connect(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        sessions = db.execute("SELECT token_hash FROM sessions").fetchall()
    assert not tables & {"invites", "shared_invite", "console_invite"}
    assert {value for (value,) in sessions} == {
        sha256(raw.encode("ascii")).digest() for raw in (token, other_token)
    }

    store.revoke(token)
    store.revoke(token)
    assert store.session(token) is None
    now[0] += 12 * 60 * 60 - 1
    assert store.session(other_token) == account
    now[0] += 1
    assert store.session(other_token) is None


def test_list_reset_password_and_remove(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3", session_scope="gateway")
    boss = store.register("boss", _PASSWORD)
    member = store.register("member", _PASSWORD)
    store.set_admin("boss")
    token = store.issue_session(member)

    listed = store.list_accounts()
    assert [(a.username, a.admin, live) for a, live in listed] == [("boss", True, 0), ("member", False, 1)]

    assert store.set_password("MEMBER", "a brand new passphrase")
    assert store.session(token) is None
    assert store.authenticate("member", _PASSWORD) is None
    assert store.authenticate("member", "a brand new passphrase") == member
    assert not store.set_password("missing", "a brand new passphrase")
    assert not store.set_password("member", "")

    assert store.remove("member")
    assert not store.remove("member")
    assert [a.username for a, _ in store.list_accounts()] == [boss.username]
