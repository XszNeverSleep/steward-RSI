import base64
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from personal_agent.agents.health.context import HealthError


class SQLiteHealthStore:
    def __init__(self, path: Path, key: bytes):
        if len(key) != 32:
            raise HealthError("健康数据加密密钥必须是 32 字节")
        self.path = Path(path).absolute()
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise HealthError("健康数据路径不能包含符号链接")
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
                self._decrypt(check[0], b"health-store:v1")
            else:
                if db.execute("SELECT COUNT(*) FROM records").fetchone()[0]:
                    raise HealthError("存储校验信息缺失，拒绝覆盖已有数据")
                db.execute(
                    "INSERT INTO meta VALUES (?, ?)",
                    ("key_check", self._encrypt({"version": 1}, b"health-store:v1")),
                )

    @classmethod
    def from_env(cls) -> "SQLiteHealthStore":
        raw = os.environ.get("HEALTH_ENCRYPTION_KEY", "")
        directory = os.environ.get("HEALTH_DATA_DIR", "")
        if not raw or not directory:
            raise HealthError("请在环境中设置 HEALTH_DATA_DIR 和 HEALTH_ENCRYPTION_KEY")
        try:
            key = base64.b64decode(raw, altchars=b"-_", validate=True)
        except ValueError as exc:
            raise HealthError("加密密钥不是有效 base64") from exc
        return cls(Path(directory) / "health.sqlite3", key)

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
            raise HealthError("健康数据密钥错误或加密记录已损坏") from exc

    @staticmethod
    def _aad(owner: str, kind: str, record_id: str, version: int) -> bytes:
        return json.dumps([owner, kind, record_id, version], ensure_ascii=False).encode()

    @staticmethod
    def _generation(db, owner: str) -> int:
        row = db.execute("SELECT generation FROM owners WHERE owner = ?", (owner,)).fetchone()
        return row[0] if row else 0

    def generation(self, owner: str) -> int:
        with self._connection() as db:
            return self._generation(db, owner)

    def read_profile(self, owner: str) -> tuple[dict[str, Any], int]:
        with self._connection() as db:
            row = db.execute(
                "SELECT version, payload FROM records WHERE owner = ? AND kind = ? AND id = ?",
                (owner, "profile", "current"),
            ).fetchone()
            if not row:
                return {}, 0
            version, payload = row
            return self._decrypt(payload, self._aad(owner, "profile", "current", version)), version

    def save_profile(
        self, owner: str, payload: dict[str, Any], expected_version: int, generation: int
    ) -> int:
        with self._connection() as db:
            if self._generation(db, owner) != generation:
                raise HealthError("档案已删除，旧确认不能重新写入")
            row = db.execute(
                "SELECT version FROM records WHERE owner = ? AND kind = ? AND id = ?",
                (owner, "profile", "current"),
            ).fetchone()
            current = row[0] if row else 0
            if current != expected_version:
                raise HealthError("档案版本已变化，请重新核对差异")
            version = current + 1
            encrypted = self._encrypt(payload, self._aad(owner, "profile", "current", version))
            db.execute(
                "INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?)",
                (owner, "profile", "current", version, encrypted),
            )
            history_id = secrets.token_urlsafe(16)
            db.execute(
                "INSERT INTO records VALUES (?, ?, ?, ?, ?)",
                (
                    owner,
                    "history",
                    history_id,
                    version,
                    self._encrypt(payload, self._aad(owner, "history", history_id, version)),
                ),
            )
            return version

    def delete_all(self, owner: str, generation: int) -> None:
        with self._connection() as db:
            current = self._generation(db, owner)
            if current != generation:
                raise HealthError("删除请求已失效")
            db.execute("DELETE FROM records WHERE owner = ?", (owner,))
            db.execute("INSERT OR REPLACE INTO owners VALUES (?, ?)", (owner, current + 1))
