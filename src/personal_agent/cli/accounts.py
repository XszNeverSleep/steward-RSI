"""Local credential and session storage for the shared testbench and console."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

# Any Unicode letter or digit may start a name (so "徐象华" works), followed by word
# characters, dots and hyphens. Control, spacing and zero-width characters are excluded.
_USERNAME = re.compile(r"[^\W_][\w.\-]{0,63}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_PASSWORD_BYTES = 256
_SALT_BYTES = 16
_HASH_BYTES = 32
_SESSION_SECONDS = 12 * 60 * 60
_DUMMY_SALT = secrets.token_bytes(_SALT_BYTES)
_DUMMY_HASH = secrets.token_bytes(_HASH_BYTES)
_REGISTRATION_ERROR = "Registration failed; check the username and password."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY NOT NULL,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    reviewer INTEGER NOT NULL CHECK (reviewer IN (0, 1)),
    admin INTEGER NOT NULL DEFAULT 0 CHECK (admin IN (0, 1)),
    salt BLOB NOT NULL,
    password_hash BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash BLOB PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_expiry ON sessions (expires_at);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    token_hash BLOB NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    last_seen REAL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS devices_by_account ON devices (account_id);
"""
_DEVICE_SECONDS = 180 * 24 * 60 * 60
_MAX_DEVICES = 10
_DEVICE_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,40}")


@dataclass(frozen=True, slots=True)
class Account:
    id: str
    username: str
    reviewer: bool
    admin: bool = False


@dataclass(frozen=True, slots=True)
class Device:
    """A phone allowed to upload health samples into one account (upload only, no reads)."""

    id: str
    name: str
    created_at: float
    last_seen: float | None
    expires_at: float


def _valid_username(username: str) -> bool:
    return (
        isinstance(username, str)
        and len(username) <= 64
        and _USERNAME.fullmatch(username) is not None
    )


def _password_bytes(password: str) -> bytes | None:
    if not isinstance(password, str) or not password or len(password) > _MAX_PASSWORD_BYTES:
        return None
    try:
        encoded = password.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return encoded if len(encoded) <= _MAX_PASSWORD_BYTES else None


def _password_hash(password: bytes, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password, salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024 * 1024, dklen=_HASH_BYTES
    )


def _token_hash(token: str) -> bytes | None:
    if not isinstance(token, str) or len(token) != 43 or _TOKEN.fullmatch(token) is None:
        return None
    return hashlib.sha256(token.encode("ascii")).digest()


def _new_token() -> tuple[str, bytes]:
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode("ascii")).digest()


class Accounts:
    """SQLite-backed accounts with revocable sessions."""

    def __init__(self, path: str | Path, *, session_scope: str = "") -> None:
        self._session_scope = session_scope
        target = Path(path).expanduser()
        parent = target.parent.resolve()
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = parent / target.name
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(target, flags, 0o600)
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("Account storage must be a regular file.")
            if stat.S_IMODE(mode) != 0o600:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._db_uri = f"{target.as_uri()}?mode=rw"
        with self._connect() as db:
            db.executescript(_SCHEMA)
            # Invite codes are gone; drop their tables rather than keep stale credentials around.
            for table in ("invites", "shared_invite", "console_invite"):
                db.execute(f"DROP TABLE IF EXISTS {table}")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(accounts)")}
            if "admin" not in columns:
                db.execute(
                    "ALTER TABLE accounts ADD COLUMN admin INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (admin IN (0, 1))"
                )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._db_uri, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def set_admin(self, username: str, admin: bool = True) -> bool:
        if not _valid_username(username):
            return False
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE accounts SET admin = ? WHERE username = ?", (admin, username)
            )
            return cursor.rowcount > 0

    def set_reviewer(self, username: str, reviewer: bool = True) -> bool:
        if not _valid_username(username):
            return False
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE accounts SET reviewer = ? WHERE username = ?", (reviewer, username)
            )
            return cursor.rowcount > 0

    def register(self, username: str, password: str) -> Account:
        encoded = _password_bytes(password)
        if not _valid_username(username) or encoded is None:
            raise ValueError(_REGISTRATION_ERROR)
        try:
            with self._connect() as db:
                account_id = uuid4().hex
                salt = secrets.token_bytes(_SALT_BYTES)
                password_hash = _password_hash(encoded, salt)
                account = Account(account_id, username, False, False)
                db.execute(
                    "INSERT INTO accounts (id, username, reviewer, admin, salt, password_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (account.id, account.username, account.reviewer, account.admin, salt, password_hash),
                )
        except sqlite3.IntegrityError:
            raise ValueError(_REGISTRATION_ERROR) from None
        return account

    def authenticate(self, username: str, password: str) -> Account | None:
        encoded = _password_bytes(password)
        if not _valid_username(username) or encoded is None:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT id, username, reviewer, admin, salt, password_hash FROM accounts WHERE username = ?",
                (username,),
            ).fetchone()
        salt = row["salt"] if row is not None else _DUMMY_SALT
        expected = row["password_hash"] if row is not None else _DUMMY_HASH
        matched = hmac.compare_digest(_password_hash(encoded, salt), expected)
        if row is not None and matched:
            return Account(row["id"], row["username"], bool(row["reviewer"]), bool(row["admin"]))
        return None

    def _session_digest(self, token: str) -> bytes | None:
        digest = _token_hash(token)
        if digest is not None and self._session_scope:
            return hashlib.sha256(self._session_scope.encode() + b"\0" + digest).digest()
        return digest

    def issue_session(self, account: Account) -> str:
        token, _ = _new_token()
        digest = self._session_digest(token)
        now = time.time()
        with self._connect() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO sessions (token_hash, account_id, expires_at) VALUES (?, ?, ?)",
                (digest, account.id, now + _SESSION_SECONDS),
            )
        return token

    def session(self, token: str) -> Account | None:
        digest = self._session_digest(token)
        if digest is None:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT a.id, a.username, a.reviewer, a.admin FROM sessions s "
                "JOIN accounts a ON a.id = s.account_id "
                "WHERE s.token_hash = ? AND s.expires_at > ?",
                (digest, time.time()),
            ).fetchone()
        if row is None:
            return None
        return Account(row["id"], row["username"], bool(row["reviewer"]), bool(row["admin"]))

    def revoke(self, token: str) -> None:
        digest = self._session_digest(token)
        if digest is not None:
            with self._connect() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))

    def list_accounts(self) -> list[tuple[Account, int]]:
        """All accounts with their count of unexpired sessions, admins first."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT a.id, a.username, a.reviewer, a.admin, "
                "(SELECT COUNT(*) FROM sessions s WHERE s.account_id = a.id AND s.expires_at > ?) AS live "
                "FROM accounts a ORDER BY a.admin DESC, a.username",
                (time.time(),),
            ).fetchall()
        return [
            (Account(r["id"], r["username"], bool(r["reviewer"]), bool(r["admin"])), int(r["live"]))
            for r in rows
        ]

    def set_password(self, username: str, password: str) -> bool:
        """Replace the password and sign the account out everywhere."""
        encoded = _password_bytes(password)
        if not _valid_username(username) or encoded is None:
            return False
        salt = secrets.token_bytes(_SALT_BYTES)
        password_hash = _password_hash(encoded, salt)
        with self._connect() as db:
            row = db.execute("SELECT id FROM accounts WHERE username = ?", (username,)).fetchone()
            if row is None:
                return False
            db.execute(
                "UPDATE accounts SET salt = ?, password_hash = ? WHERE id = ?",
                (salt, password_hash, row["id"]),
            )
            db.execute("DELETE FROM sessions WHERE account_id = ?", (row["id"],))
        return True

    def remove(self, username: str) -> bool:
        if not _valid_username(username):
            return False
        with self._connect() as db:
            cursor = db.execute("DELETE FROM accounts WHERE username = ?", (username,))
            return cursor.rowcount > 0

    # -- phone upload devices ---------------------------------------------------

    @staticmethod
    def _device_digest(token: str) -> bytes | None:
        digest = _token_hash(token)
        return None if digest is None else hashlib.sha256(b"device\0" + digest).digest()

    def issue_device(self, account: Account, name: str) -> tuple[Device, str]:
        """Create an upload credential; the token is returned once and only its hash is kept."""
        name = (name or "").strip() or "我的手机"
        if _DEVICE_NAME.fullmatch(name) is None:
            raise ValueError("设备名称需为 1–40 个可见字符")
        token, _ = _new_token()
        device = Device(str(uuid4()), name, time.time(), None, time.time() + _DEVICE_SECONDS)
        with self._connect() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM devices WHERE account_id = ? AND expires_at > ?",
                (account.id, time.time()),
            ).fetchone()[0]
            if count >= _MAX_DEVICES:
                raise ValueError(f"每个账号最多 {_MAX_DEVICES} 台设备，请先撤销不用的")
            db.execute("DELETE FROM devices WHERE account_id = ? AND expires_at <= ?", (account.id, time.time()))
            db.execute(
                "INSERT INTO devices (id, account_id, name, token_hash, created_at, last_seen, expires_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, ?)",
                (device.id, account.id, device.name, self._device_digest(token),
                 device.created_at, device.expires_at),
            )
        return device, token

    def device(self, token: str) -> tuple[Account, Device] | None:
        """Resolve an upload token to its account and device, recording when it was last used."""
        digest = self._device_digest(token)
        if digest is None:
            return None
        now = time.time()
        with self._connect() as db:
            row = db.execute(
                "SELECT a.id AS aid, a.username, a.reviewer, a.admin, d.id, d.name, d.created_at, "
                "d.last_seen, d.expires_at FROM devices d JOIN accounts a ON a.id = d.account_id "
                "WHERE d.token_hash = ? AND d.expires_at > ?",
                (digest, now),
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (now, row["id"]))
        account = Account(row["aid"], row["username"], bool(row["reviewer"]), bool(row["admin"]))
        return account, Device(row["id"], row["name"], row["created_at"], now, row["expires_at"])

    def list_devices(self, account_id: str) -> list[Device]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, name, created_at, last_seen, expires_at FROM devices "
                "WHERE account_id = ? AND expires_at > ? ORDER BY created_at DESC",
                (account_id, time.time()),
            ).fetchall()
        return [Device(r["id"], r["name"], r["created_at"], r["last_seen"], r["expires_at"]) for r in rows]

    def revoke_device(self, account_id: str, device_id: str) -> bool:
        with self._connect() as db:
            cursor = db.execute(
                "DELETE FROM devices WHERE id = ? AND account_id = ?", (device_id, account_id)
            )
            return cursor.rowcount > 0
