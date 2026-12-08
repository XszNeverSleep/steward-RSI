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


@pytest.mark.parametrize("profile_present,expected_version,expected_generation,success", [
    (True, 1, 0, True),
    (True, 0, 0, False),
    (True, 2, 0, False),
    (True, 1, 1, False),
    (False, 0, 0, True),
    (False, 1, 0, False),
])
def test_conditional_delete_is_atomic_and_kind_scoped(
    tmp_path, profile_present, expected_version, expected_generation, success
):
    store = _store(tmp_path)
    if profile_present:
        store.write("local", "profile", {"height_cm": 175}, expected_version=0)
    store.write("local", "profile", {"draft": True}, expected_version=0, record_id="draft")
    store.write("local", "history", {"old": True}, expected_version=0)
    store.write("local", "memory", {"note": "synthetic-memory"}, expected_version=0)
    store.write("other", "profile", {"height_cm": 162}, expected_version=0)
    before = {kind: store.read("local", kind) for kind in ("profile", "history", "memory")}
    other_before = store.read("other", "profile")

    def delete():
        store.delete_all("local", expected_generation, kinds=("profile", "history"),
                         expected_record=("profile", "current", expected_version))

    if success:
        delete()
        assert store.read("local", "profile") == (None, 0)
        assert store.read("local", "profile", "draft") == (None, 0)
        assert store.read("local", "history") == (None, 0)
        assert store.generation("local") == 1
    else:
        with pytest.raises(StoreError):
            delete()
        assert {kind: store.read("local", kind) for kind in before} == before
        assert store.read("local", "profile", "draft") == ({"draft": True}, 1)
        assert store.generation("local") == 0
    assert store.read("local", "memory") == before["memory"]
    assert store.read("other", "profile") == other_before
    assert store.generation("other") == 0


def test_conditional_delete_checks_requested_record_id(tmp_path):
    store = _store(tmp_path)
    store.write("local", "profile", {"current": True}, expected_version=0)
    store.write("local", "profile", {"draft": True}, expected_version=0, record_id="draft")
    store.write("local", "profile", {"draft": "new"}, expected_version=1, record_id="draft")
    with pytest.raises(StoreError):
        store.delete_all("local", 0, kinds=("profile",), expected_record=("profile", "draft", 1))
    assert store.read("local", "profile") == ({"current": True}, 1)
    assert store.read("local", "profile", "draft") == ({"draft": "new"}, 2)
    assert store.generation("local") == 0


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
