import os
from pathlib import Path

import pytest

from personal_agent.runtime.storage.encrypted import EncryptedJsonStore, StoreError


def _store(tmp_path: Path, key: bytes | None = None) -> EncryptedJsonStore:
    return EncryptedJsonStore(tmp_path / "store.db", key or os.urandom(32))


def test_roundtrip_and_versions(tmp_path):
    store = _store(tmp_path)
    payload = {"facts": {"monthly_income": 20000}, "note": "海鲜过敏"}

    assert store.read("local", "memory") == (None, 0)
    version = store.write("local", "memory", payload, expected_version=0)
    assert version == 1
    assert store.read("local", "memory") == (payload, 1)
    assert b"monthly_income" not in store.path.read_bytes()

    assert store.write("local", "memory", {"facts": {}}, expected_version=1) == 2
    with pytest.raises(StoreError):
        store.write("local", "memory", {}, expected_version=1)


def test_wrong_key_is_rejected(tmp_path):
    path = tmp_path / "store.db"
    EncryptedJsonStore(path, os.urandom(32)).write("local", "memory", {"x": 1}, expected_version=0)

    with pytest.raises(StoreError):
        EncryptedJsonStore(path, os.urandom(32))


def test_delete_is_kind_scoped_and_bumps_generation(tmp_path):
    store = _store(tmp_path)
    store.write("local", "profile", {"height_cm": 175}, expected_version=0)
    store.write("local", "history", {"old": True}, expected_version=0)
    store.write("local", "memory", {"facts": {"liquid_savings": 100}}, expected_version=0)

    store.delete_all("local", store.generation("local"), kinds=("profile", "history"))

    assert store.read("local", "profile") == (None, 0)
    assert store.read("local", "history") == (None, 0)
    assert store.read("local", "memory")[0] == {"facts": {"liquid_savings": 100}}
    assert store.generation("local") == 1
    with pytest.raises(StoreError):
        store.delete_all("local", 0)


def test_mutate_reads_and_writes_in_one_transaction(tmp_path):
    store = _store(tmp_path)
    store.write("local", "memory", {"count": 1}, expected_version=0)

    def bump(payload):
        return {"count": (payload or {}).get("count", 0) + 1}

    assert store.mutate("local", "memory", bump) == 2
    assert store.mutate("local", "memory", lambda _payload: None) == 2
    assert store.read("local", "memory")[0] == {"count": 2}


def test_symlink_paths_are_refused(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)

    with pytest.raises(StoreError):
        EncryptedJsonStore(link / "store.db", os.urandom(32))


def test_file_and_parent_permissions(tmp_path):
    store = _store(tmp_path)
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.path.parent.stat().st_mode & 0o777 == 0o700
