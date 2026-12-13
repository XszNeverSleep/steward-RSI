"""Behind the gateway each logged-in account gets its own console runtime."""

import uuid
from types import SimpleNamespace

import pytest

from personal_agent.cli import phone_accounts
from personal_agent.cli.console.server import ConsoleApp


def test_runtime_per_account(monkeypatch):
    monkeypatch.setenv("HEALTH_USER_ID", "finhe-local")
    monkeypatch.setenv(phone_accounts.LEGACY_ENV, "finhe")
    default = SimpleNamespace(owner="finhe-local")
    built = []

    def factory(owner, username):
        built.append((owner, username))
        return SimpleNamespace(owner=owner)

    app = ConsoleApp(default, runtime_factory=factory)
    alice, legacy = uuid.uuid4().hex, uuid.uuid4().hex

    assert app.runtime_for({}) is default  # direct loopback caller
    assert app.runtime_for({"X-Steward-Account": legacy, "X-Steward-User": "finhe"}) is default
    first = app.runtime_for({"X-Steward-Account": alice, "X-Steward-User": "alice"})
    again = app.runtime_for({"X-Steward-Account": alice, "X-Steward-User": "alice"})
    assert first is again and first.owner == f"acct-{alice}"
    assert built == [(f"acct-{alice}", "alice")]
    # A gateway identity that is present but malformed never falls back to the default owner.
    with pytest.raises(PermissionError):
        app.runtime_for({"X-Steward-User": "alice"})
    with pytest.raises(PermissionError):
        app.runtime_for({"X-Steward-Account": "nope", "X-Steward-User": "alice"})


def test_without_factory_everyone_shares_the_runtime():
    default = SimpleNamespace(owner="local")
    app = ConsoleApp(default)
    assert app.runtime_for({"X-Steward-Account": uuid.uuid4().hex, "X-Steward-User": "a"}) is default
