import os
import sqlite3
import threading

import pytest

from personal_agent.agents.steward.memory import (
    EncryptedMemoryStore,
    JsonMemoryStore,
    UnavailableMemoryStore,
)
from personal_agent.agents.steward.models import MemoryFact
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore, StoreError


def _encrypted(tmp_path, *, owner="local"):
    backend = EncryptedJsonStore(tmp_path / "store.db", os.urandom(32))
    return EncryptedMemoryStore(backend, owner=owner)


def test_encrypted_memory_roundtrip(tmp_path):
    store = _encrypted(tmp_path)

    stored = store.remember([MemoryFact(key="monthly_income", value=20000, quote="月收入 2 万")])
    assert [f.key for f in stored] == ["monthly_income"]
    assert store.load().facts["monthly_income"].value == 20000
    assert store.load().facts["monthly_income"].source == "user_said"

    store.set_domain_state("financial", {"last_diagnosis": {"at": "2026-11-25"}})
    assert store.view()["domain_state"]["financial"]["last_diagnosis"]["at"] == "2026-11-25"

    assert store.forget("monthly_income") is True
    assert store.load().facts == {}
    assert store.remember([MemoryFact(key="monthly_income", value=20000)]) == []


def test_encrypted_memory_is_per_owner(tmp_path):
    backend = EncryptedJsonStore(tmp_path / "store.db", os.urandom(32))
    alice = EncryptedMemoryStore(backend, owner="alice")
    bob = EncryptedMemoryStore(backend, owner="bob")

    alice.remember([MemoryFact(key="liquid_savings", value=100)])
    assert bob.load().facts == {}


def test_concurrent_updates_do_not_lose_facts(tmp_path):
    store = _encrypted(tmp_path)
    facts = [
        MemoryFact(key="monthly_income", value=20000),
        MemoryFact(key="monthly_expense", value=8000),
        MemoryFact(key="liquid_savings", value=50000),
        MemoryFact(key="total_debt", value=12000),
    ]

    threads = [threading.Thread(target=store.remember, args=([fact],)) for fact in facts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(store.load().facts) == {fact.key for fact in facts}


def test_health_delete_and_memory_update_from_separate_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from personal_agent.agents.health.storage import SQLiteHealthStore

    key = os.urandom(32)
    path = tmp_path / "shared.db"
    health = SQLiteHealthStore(path, key)
    backend = EncryptedJsonStore(path, key)
    memory = EncryptedMemoryStore(backend, owner="local")
    health.save_profile("local", {"weight_kg": 70}, 0, 0)
    memory.remember([MemoryFact(key="monthly_income", value=20000)])
    barrier = threading.Barrier(2)

    def delete():
        barrier.wait(timeout=5)
        health.delete_all("local", 0, 1)

    def update():
        barrier.wait(timeout=5)
        memory.remember([MemoryFact(key="monthly_expense", value=8000)])

    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [executor.submit(delete), executor.submit(update)]
        for job in jobs:
            job.result(timeout=10)
    assert health.read_profile("local") == ({}, 0)
    assert health.generation("local") == 1
    assert set(memory.load().facts) == {"monthly_income", "monthly_expense"}
    assert backend.read("local", "memory")[1] == 2


def test_migrate_json_then_remove_plaintext(tmp_path):
    legacy = JsonMemoryStore(tmp_path / "legacy", owner="local")
    legacy.remember([MemoryFact(key="monthly_income", value=30000, quote="月入 3 万")])
    legacy_path = legacy.path
    assert legacy_path.exists()

    store = _encrypted(tmp_path)
    assert store.migrate_json(legacy_path) is True
    assert store.load().facts["monthly_income"].value == 30000
    assert not legacy_path.exists()
    assert store.migrate_json(legacy_path) is False


def test_corrupt_record_is_not_treated_as_empty(tmp_path):
    store = _encrypted(tmp_path)
    store.remember([MemoryFact(key="monthly_income", value=20000)])

    with sqlite3.connect(store.store.path) as db:
        db.execute(
            "UPDATE records SET payload = ? WHERE kind = 'memory'",
            (b"\x00" * 40,),
        )

    with pytest.raises(StoreError):
        store.load()


def test_unavailable_store_never_writes(tmp_path):
    store = UnavailableMemoryStore(owner="local")
    assert store.load().facts == {}
    assert store.remember([MemoryFact(key="monthly_income", value=1)]) == []
    assert store.view()["facts"] == {}
