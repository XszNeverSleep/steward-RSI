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
    ordinary_invite = store.create_invite()
    reviewer_invite = store.create_invite(reviewer=True)
    ordinary = store.register("Account.One", "界", ordinary_invite)
    reviewer = store.register("reviewer", _PASSWORD, reviewer_invite)

    assert ordinary.id == UUID(ordinary.id).hex
    assert ordinary.username == "Account.One"
    assert not ordinary.reviewer
    assert reviewer.reviewer
    assert ordinary.id != reviewer.id
    assert path.stat().st_mode & 0o777 == 0o600

    reopened = Accounts(path)
    assert reopened.authenticate("account.one", "界") == ordinary
    assert reopened.authenticate("account.one", "") is None
    assert reopened.authenticate("REVIEWER", _PASSWORD) == reviewer
    assert reopened.authenticate("Account.One", "incorrect password") is None
    assert reopened.authenticate("missing_user", _PASSWORD) is None
    with pytest.raises(ValueError):
        reopened.register("someone-else", _PASSWORD, ordinary_invite)
    with closing(accounts.sqlite3.connect(path)) as db:
        stored = db.execute("SELECT salt, password_hash FROM accounts").fetchall()
    assert len({salt for salt, _ in stored}) == 2
    assert len({digest for _, digest in stored}) == 2
    assert all(len(salt) == 16 and len(digest) == 32 for salt, digest in stored)


def test_registration_failure_does_not_consume_an_invite(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    store.register("first", _PASSWORD, store.create_invite())
    invite = store.create_invite(reviewer=True)
    failures = [
        ("FIRST", _PASSWORD, invite),
        ("bad username", _PASSWORD, invite),
        ("second", "", invite),
        ("second", "界" * 86, invite),
        ("second", "\ud800" * 12, invite),
        ("second", _PASSWORD, "wrong"),
    ]
    messages = set()
    for fields in failures:
        with pytest.raises(ValueError) as raised:
            store.register(*fields)
        messages.add(str(raised.value))
    assert len(messages) == 1
    assert store.register("second", _PASSWORD, invite).reviewer


def test_invite_can_only_be_used_once_during_concurrent_registration(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    invite = store.create_invite()
    start = Barrier(2)

    def register(username):
        start.wait(timeout=5)
        try:
            return store.register(username, _PASSWORD, invite)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(register, ("first", "second")))
    assert sum(account is not None for account in results) == 1


def test_shared_invite_multiple_registrations_rotation_and_revoke(tmp_path):
    path = tmp_path / "accounts.sqlite3"
    store = Accounts(path)
    code = store.rotate_shared_invite()
    reviewer_code = store.create_invite(reviewer=True)
    reopened = Accounts(path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        members = list(pool.map(lambda name: reopened.register(name, _PASSWORD, code), ("member1", "member2")))
    assert len({member.id for member in members}) == 2
    assert not any(member.reviewer for member in members)
    assert reopened.register("reviewer", _PASSWORD, reviewer_code).reviewer
    with closing(accounts.sqlite3.connect(path)) as db:
        assert db.execute("SELECT token_hash FROM shared_invite").fetchall() == [(sha256(code.encode()).digest(),)]

    replacement = store.rotate_shared_invite()
    with pytest.raises(ValueError):
        reopened.register("member3", _PASSWORD, code)
    assert not reopened.register("member3", _PASSWORD, replacement).reviewer
    store.revoke_shared_invite()
    with pytest.raises(ValueError):
        reopened.register("member4", _PASSWORD, replacement)
    assert reopened.authenticate("member1", _PASSWORD) == members[0]


def test_admin_invite_set_admin_and_session_carry_role(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    admin = store.register("boss", _PASSWORD, store.create_invite(admin=True))
    assert admin.admin and not admin.reviewer
    reviewer = store.register("auditor", _PASSWORD, store.create_invite(reviewer=True))
    assert reviewer.reviewer and not reviewer.admin
    ordinary = store.register("mate", _PASSWORD, store.rotate_shared_invite())
    assert not ordinary.admin and not ordinary.reviewer

    assert store.set_admin("MATE") and store.authenticate("mate", _PASSWORD).admin
    assert store.set_admin("missing-user") is False
    token = store.issue_session(store.authenticate("mate", _PASSWORD))
    assert store.session(token).admin
    assert store.set_admin("mate", admin=False)
    assert not store.authenticate("mate", _PASSWORD).admin
    assert not store.session(token).admin


def test_shared_admin_invite_is_reusable_and_can_adopt_existing_code(tmp_path):
    path = tmp_path / "accounts.sqlite3"
    store = Accounts(path)
    one_time = store.create_invite(admin=True)
    # Promote an existing one-time code into the reusable shared slot; the code string is unchanged.
    assert store.rotate_shared_invite(admin=True, token=one_time) == one_time
    first = store.register("boss1", _PASSWORD, one_time)
    second = store.register("boss2", _PASSWORD, one_time)
    assert first.admin and second.admin
    assert not first.reviewer and not second.reviewer
    with closing(accounts.sqlite3.connect(path)) as db:
        assert db.execute("SELECT admin FROM shared_invite").fetchall() == [(1,)]
    with pytest.raises(ValueError):
        store.rotate_shared_invite(admin=True, token="not-a-valid-token")
    store.revoke_shared_invite()
    with pytest.raises(ValueError):
        store.register("boss3", _PASSWORD, one_time)


def test_testbench_and_console_invites_are_separate_scopes(tmp_path):
    store = Accounts(tmp_path / "accounts.sqlite3")
    console_code = store.rotate_console_invite()
    bench_code = store.rotate_shared_invite(admin=True)

    member = store.register("console-user", _PASSWORD, console_code, scope="console")
    assert not member.admin and not member.reviewer
    again = store.register("console-user2", _PASSWORD, console_code, scope="console")
    assert not again.admin
    admin = store.register("bench-admin", _PASSWORD, bench_code, scope="testbench")
    assert admin.admin

    # cross-scope use must fail: a console code cannot mint a testbench admin, and vice versa.
    with pytest.raises(ValueError):
        store.register("sneaky", _PASSWORD, console_code, scope="testbench")
    with pytest.raises(ValueError):
        store.register("sneaky2", _PASSWORD, bench_code, scope="console")
    with pytest.raises(ValueError):
        store.register("sneaky3", _PASSWORD, console_code, scope="other")
    store.revoke_console_invite()
    with pytest.raises(ValueError):
        store.register("late", _PASSWORD, console_code, scope="console")
    assert store.authenticate("console-user", _PASSWORD).admin is False


def test_usernames_accept_chinese_but_reject_unsafe_names(tmp_path):
    path = tmp_path / "accounts.sqlite3"
    store = Accounts(path)
    code = store.rotate_shared_invite()
    account = store.register("徐象华", _PASSWORD, code)
    assert account.username == "徐象华"
    assert Accounts(path).authenticate("徐象华", _PASSWORD) == account
    assert store.register("li.si-2024", _PASSWORD, code).username == "li.si-2024"
    for bad in (" 空格开头", "a b", ".dot", "-dash", "a\nb", "a\tb", "徐\u200b华", "x" * 65, ""):
        with pytest.raises(ValueError):
            store.register(bad, _PASSWORD, code)


def test_authenticate_performs_same_password_work_for_unknown_user(tmp_path, monkeypatch):
    store = Accounts(tmp_path / "accounts.sqlite3")
    store.register("first", _PASSWORD, store.create_invite())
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
    account = store.register("first", _PASSWORD, store.create_invite())
    invite = store.create_invite()
    now = [100_000.0]
    monkeypatch.setattr(accounts.time, "time", lambda: now[0])
    token = store.issue_session(account)
    other_token = store.issue_session(account)
    assert token != other_token
    assert store.session(token) == account
    assert store.session("invalid token") is None
    assert store.session(invite) is None

    with closing(accounts.sqlite3.connect(path)) as db:
        invites = db.execute("SELECT token_hash FROM invites").fetchall()
        sessions = db.execute("SELECT token_hash FROM sessions").fetchall()
    assert invites == [(sha256(invite.encode("ascii")).digest(),)]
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
