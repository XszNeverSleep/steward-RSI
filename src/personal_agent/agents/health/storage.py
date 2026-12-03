import base64
import os
import secrets
from pathlib import Path
from typing import Any

from personal_agent.agents.health.context import HealthError
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore, StoreError


class SQLiteHealthStore(EncryptedJsonStore):
    """Health profile records on top of the shared encrypted store.

    Health rows use kind="profile"/"history"; deleting health data must not touch the
    Steward's kind="memory" row that lives in the same file under the same owner.
    """

    def __init__(self, path: Path, key: bytes):
        try:
            super().__init__(path, key)
        except StoreError as exc:
            raise HealthError(str(exc)) from exc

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

    def generation(self, owner: str) -> int:
        try:
            return super().generation(owner)
        except StoreError as exc:
            raise HealthError(str(exc)) from exc

    def read_profile(self, owner: str) -> tuple[dict[str, Any], int]:
        try:
            payload, version = self.read(owner, "profile", "current")
        except StoreError as exc:
            raise HealthError(str(exc)) from exc
        return payload or {}, version

    def save_profile(
        self, owner: str, payload: dict[str, Any], expected_version: int, generation: int
    ) -> int:
        try:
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
        except StoreError as exc:
            raise HealthError(str(exc)) from exc

    def delete_all(self, owner: str, generation: int, expected_version: int) -> None:
        try:
            super().delete_all(
                owner, generation, kinds=("profile", "history"),
                expected_record=("profile", "current", expected_version),
            )
        except StoreError as exc:
            raise HealthError(str(exc)) from exc
