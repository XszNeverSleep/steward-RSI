"""Encrypted JSON records in a local SQLite file, shared by health data and Steward memory.

Records are scoped by `(owner, kind, id)` and written with AES-GCM; the AAD binds the
record identity and version, so rows cannot be moved between owners/kinds. `artifacts/`
and `*.sqlite*` are gitignored; keys come from the environment and are never logged.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Kept unchanged so databases written by the health agent before this extraction still open.
KEY_CHECK_AAD = b"health-store:v1"


class StoreError(Exception):
    """Raised for key/version/config problems; callers map it to their own error type."""


class EncryptedJsonStore:
    def __init__(self, path: Path, key: bytes):
        if len(key) != 32:
            raise StoreError("健康数据加密密钥必须是 32 字节")
        self.path = Path(path).absolute()
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise StoreError("健康数据路径不能包含符号链接")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self._cipher = AESGCM(key)
        self._lock = threading.RLock()
        with self._connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS owners (owner TEXT PRIMARY KEY, generation INT)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS records (owner TEXT, kind TEXT, id TEXT, "
                "version INT, payload BLOB, PRIMARY KEY(owner, kind, id))"
            )
            check = db.execute("SELECT value FROM meta WHERE name = ?", ("key_check",)).fetchone()
            if check:
                self._decrypt(check[0], KEY_CHECK_AAD)
            else:
                if db.execute("SELECT COUNT(*) FROM records").fetchone()[0]:
                    raise StoreError("存储校验信息缺失，拒绝覆盖已有数据")
                db.execute(
                    "INSERT INTO meta VALUES (?, ?)",
                    ("key_check", self._encrypt({"version": 1}, KEY_CHECK_AAD)),
                )

    @classmethod
    def from_env(cls) -> EncryptedJsonStore:
        raw = os.environ.get("HEALTH_ENCRYPTION_KEY", "")
        directory = os.environ.get("HEALTH_DATA_DIR", "")
        if not raw or not directory:
            raise StoreError("请在环境中设置 HEALTH_DATA_DIR 和 HEALTH_ENCRYPTION_KEY")
        return cls(Path(directory) / "health.sqlite3", decode_key(raw))

    @contextmanager
    def _connection(self):
        with self._lock:
            db = sqlite3.connect(self.path, timeout=5)
            try:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA busy_timeout=5000")
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

    def _encrypt(self, payload: dict, aad: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        return nonce + self._cipher.encrypt(nonce, text, aad)

    def _decrypt(self, payload: bytes, aad: bytes) -> dict:
        try:
            plain = self._cipher.decrypt(payload[:12], payload[12:], aad)
            return json.loads(plain)
        except (InvalidTag, ValueError, UnicodeError) as exc:
            raise StoreError("健康数据密钥错误或加密记录已损坏") from exc

    @staticmethod
    def _aad(owner: str, kind: str, record_id: str, version: int) -> bytes:
        return json.dumps([owner, kind, record_id, version], ensure_ascii=False).encode()

    @staticmethod
    def _generation(db, owner: str) -> int:
        row = db.execute("SELECT generation FROM owners WHERE owner = ?", (owner,)).fetchone()
        return row[0] if row else 0

    # -- generic record API ---------------------------------------------

    def generation(self, owner: str) -> int:
        with self._connection() as db:
            return self._generation(db, owner)

    def read(self, owner: str, kind: str, record_id: str = "current") -> tuple[dict | None, int]:
        with self._connection() as db:
            row = db.execute(
                "SELECT version, payload FROM records WHERE owner = ? AND kind = ? AND id = ?",
                (owner, kind, record_id),
            ).fetchone()
            if not row:
                return None, 0
            version, payload = row
            return self._decrypt(payload, self._aad(owner, kind, record_id, version)), version

    def write(
        self,
        owner: str,
        kind: str,
        payload: dict,
        *,
        expected_version: int,
        record_id: str = "current",
    ) -> int:
        with self._connection() as db:
            return self._write(db, owner, kind, record_id, payload, expected_version)

    def mutate(
        self, owner: str, kind: str, fn: Callable[[dict | None], dict | None], record_id: str = "current"
    ) -> int:
        """Read-decrypt, apply `fn`, encrypt-write inside one transaction; None means no write."""
        with self._connection() as db:
            row = db.execute(
                "SELECT version, payload FROM records WHERE owner = ? AND kind = ? AND id = ?",
                (owner, kind, record_id),
            ).fetchone()
            payload, version = (None, 0) if not row else (
                self._decrypt(row[1], self._aad(owner, kind, record_id, row[0])),
                row[0],
            )
            updated = fn(payload)
            if updated is None:
                return version
            return self._write(db, owner, kind, record_id, updated, version)

    def _write(self, db, owner: str, kind: str, record_id: str, payload: dict, expected_version: int) -> int:
        row = db.execute(
            "SELECT version FROM records WHERE owner = ? AND kind = ? AND id = ?",
            (owner, kind, record_id),
        ).fetchone()
        current = row[0] if row else 0
        if current != expected_version:
            raise StoreError("记录版本已变化，请重试")
        version = current + 1
        encrypted = self._encrypt(payload, self._aad(owner, kind, record_id, version))
        db.execute(
            "INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?)",
            (owner, kind, record_id, version, encrypted),
        )
        return version

    def delete_all(
        self, owner: str, expected_generation: int, *, kinds: Iterable[str] | None = None,
        expected_record: tuple[str, str, int] | None = None,
    ) -> None:
        """Check generation and optional record version, then delete selected kinds atomically."""
        with self._connection() as db:
            current = self._generation(db, owner)
            if current != expected_generation:
                raise StoreError("删除请求已失效")
            if expected_record is not None:
                kind, record_id, expected_version = expected_record
                row = db.execute(
                    "SELECT version FROM records WHERE owner = ? AND kind = ? AND id = ?",
                    (owner, kind, record_id),
                ).fetchone()
                version = row[0] if row else 0
                if version != expected_version:
                    raise StoreError("记录在删除预览后已更新，请重新查看并确认删除")
            selected = list(kinds) if kinds is not None else None
            if selected is None:
                db.execute("DELETE FROM records WHERE owner = ?", (owner,))
            else:
                marks = ",".join("?" for _ in selected)
                db.execute(
                    f"DELETE FROM records WHERE owner = ? AND kind IN ({marks})",
                    (owner, *selected),
                )
            db.execute("INSERT OR REPLACE INTO owners VALUES (?, ?)", (owner, current + 1))


def decode_key(raw: str) -> bytes:
    import base64

    try:
        return base64.b64decode(raw, altchars=b"-_", validate=True)
    except ValueError as exc:
        raise StoreError("加密密钥不是有效 base64") from exc
