"""Local invite, credential, and session storage for the shared testbench."""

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
_REGISTRATION_ERROR = "Registration failed; check the username, password, and invitation."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY NOT NULL,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    reviewer INTEGER NOT NULL CHECK (reviewer IN (0, 1)),
    admin INTEGER NOT NULL DEFAULT 0 CHECK (admin IN (0, 1)),
    salt BLOB NOT NULL,
    password_hash BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    token_hash BLOB PRIMARY KEY NOT NULL,
    reviewer INTEGER NOT NULL CHECK (reviewer IN (0, 1)),
    admin INTEGER NOT NULL DEFAULT 0 CHECK (admin IN (0, 1))
);
CREATE TABLE IF NOT EXISTS shared_invite (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    token_hash BLOB NOT NULL,
    admin INTEGER NOT NULL DEFAULT 0 CHECK (admin IN (0, 1))
);
CREATE TABLE IF NOT EXISTS console_invite (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    token_hash BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash BLOB PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_expiry ON sessions (expires_at);
"""


@dataclass(frozen=True, slots=True)
class Account:
    id: str
    username: str
    reviewer: bool
    admin: bool = False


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
    """SQLite-backed accounts with single-use and shared invites, and revocable sessions."""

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
            for table in ("accounts", "invites", "shared_invite"):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                if "admin" not in columns:
                    db.execute(
                        f"ALTER TABLE {table} ADD COLUMN admin INTEGER NOT NULL DEFAULT 0 "
                        "CHECK (admin IN (0, 1))"
                    )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._db_uri, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def create_invite(self, *, reviewer: bool = False, admin: bool = False) -> str:
        token, digest = _new_token()
        with self._connect() as db:
            db.execute(
                "INSERT INTO invites (token_hash, reviewer, admin) VALUES (?, ?, ?)",
                (digest, reviewer, admin),
            )
        return token

    def set_admin(self, username: str, admin: bool = True) -> bool:
        if not _valid_username(username):
            return False
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE accounts SET admin = ? WHERE username = ?", (admin, username)
            )
            return cursor.rowcount > 0

    def rotate_shared_invite(self, *, admin: bool = False, token: str | None = None) -> str:
        if token is None:
            token, digest = _new_token()
        else:
            digest = _token_hash(token)
            if digest is None:
                raise ValueError("邀请码格式无效")
        with self._connect() as db:
            db.execute(
                "INSERT INTO shared_invite (id, token_hash, admin) VALUES (1, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET token_hash = excluded.token_hash, admin = excluded.admin",
                (digest, admin),
            )
            # A code promoted to the reusable shared slot stops being a single-use invite.
            db.execute("DELETE FROM invites WHERE token_hash = ?", (digest,))
        return token

    def revoke_shared_invite(self) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM shared_invite WHERE id = 1")

    def rotate_console_invite(self, *, token: str | None = None) -> str:
        if token is None:
            token, digest = _new_token()
        else:
            digest = _token_hash(token)
            if digest is None:
                raise ValueError("邀请码格式无效")
        with self._connect() as db:
            db.execute(
                "INSERT INTO console_invite (id, token_hash) VALUES (1, ?) "
                "ON CONFLICT (id) DO UPDATE SET token_hash = excluded.token_hash",
                (digest,),
            )
            db.execute("DELETE FROM invites WHERE token_hash = ?", (digest,))
        return token

    def revoke_console_invite(self) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM console_invite WHERE id = 1")

    def register(self, username: str, password: str, invite: str, *, scope: str = "testbench") -> Account:
        """``scope`` picks which reusable invite is accepted: ``testbench`` grants admin,
        ``console`` always creates an ordinary account."""
        if scope not in {"testbench", "console"}:
            raise ValueError("注册范围无效")
        encoded = _password_bytes(password)
        invite_hash = _token_hash(invite)
        if not _valid_username(username) or encoded is None or invite_hash is None:
            raise ValueError(_REGISTRATION_ERROR)
        reusable = "shared_invite" if scope == "testbench" else "console_invite"
        try:
            with self._connect() as db:
                pending = db.execute(
                    "SELECT 1 FROM invites WHERE token_hash = ? "
                    f"UNION ALL SELECT 1 FROM {reusable} WHERE id = 1 AND token_hash = ? LIMIT 1",
                    (invite_hash, invite_hash),
                ).fetchone()
                if pending is None:
                    raise ValueError(_REGISTRATION_ERROR)
                account_id = uuid4().hex
                salt = secrets.token_bytes(_SALT_BYTES)
                password_hash = _password_hash(encoded, salt)
                db.execute("BEGIN IMMEDIATE")
                shared = db.execute(
                    "SELECT admin FROM shared_invite WHERE id = 1 AND token_hash = ?", (invite_hash,)
                ).fetchone() if scope == "testbench" else db.execute(
                    "SELECT 0 AS admin FROM console_invite WHERE id = 1 AND token_hash = ?", (invite_hash,)
                ).fetchone()
                reviewer = False
                admin = False
                if shared is None:
                    cursor = db.execute(
                        "DELETE FROM invites WHERE token_hash = ? RETURNING reviewer, admin",
                        (invite_hash,),
                    )
                    with closing(cursor):
                        row = cursor.fetchone()
                    if row is None:
                        raise ValueError(_REGISTRATION_ERROR)
                    reviewer = bool(row["reviewer"])
                    admin = bool(row["admin"])
                else:
                    admin = bool(shared["admin"])
                account = Account(account_id, username, reviewer, admin)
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
