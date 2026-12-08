"""Account allowlist bridge to the local encrypted health profile/phone cache."""

import ipaddress
import json
import ssl
import threading
from contextlib import contextmanager
from datetime import date
from http.client import HTTPSConnection

import pytest

from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.cli.account_console import local_bridge
from personal_agent.cli.accounts import Accounts
from personal_agent.cli.console.account_server import account_handler
from personal_agent.cli.console.session import ConsoleRuntime
from personal_agent.cli.lan_security import LanTransport, tls_context

LOCAL_OWNER = "finhe-local"
DAY = date.today().isoformat()
ACCOUNT_ID = r"[0-9a-f]{32}"


@contextmanager
def running(tmp_path, handler):
    certificate = tmp_path / "server.pem"
    context, _ = tls_context(ipaddress.IPv4Address("127.0.0.1"), certificate)
    client_context = ssl.create_default_context(cafile=str(certificate))
    with LanTransport("127.0.0.1", 0, handler, network=ipaddress.ip_network("127.0.0.0/8"),
                      context=context) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, data=None, cookie=None):
            connection = HTTPSConnection("127.0.0.1", server.server_port, context=client_context, timeout=10)
            headers = {"Host": server.authority}
            if cookie:
                headers["Cookie"] = cookie
            if data is not None:
                headers["Content-Type"] = "application/json"
                headers["Origin"] = f"https://{server.authority}"
            try:
                connection.request("GET" if data is None else "POST", path,
                                   None if data is None else json.dumps(data), headers)
                response = connection.getresponse()
                body = response.read()
                if response.getheader("Content-Type", "").startswith("application/json"):
                    body = json.loads(body)
                return response.status, response.headers, body
            finally:
                connection.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


async def judge(_system, _user):
    return json.dumps({"items": []})


def test_local_bridge_requires_explicit_valid_ids(monkeypatch):
    # An empty override keeps the real .env.personal-console out of this test.
    monkeypatch.setenv("STEWARD_LOCAL_BRIDGE_ACCOUNT_IDS", "")
    monkeypatch.setenv("HEALTH_USER_ID", "finhe-local")
    monkeypatch.setenv("HEALTHSYNC_OWNER_ID", LOCAL_OWNER)
    assert local_bridge() is None
    monkeypatch.setenv("STEWARD_LOCAL_BRIDGE_ACCOUNT_IDS", "not-an-id,5d3a7431e1b54e4caf314996324176a7xyz")
    assert local_bridge() is None
    monkeypatch.setenv("STEWARD_LOCAL_BRIDGE_ACCOUNT_IDS", "5d3a7431e1b54e4caf314996324176a7")
    monkeypatch.setenv("HEALTH_USER_ID", "someone-else")
    monkeypatch.setenv("HEALTHSYNC_OWNER_ID", LOCAL_OWNER)
    with pytest.raises(ValueError, match="不一致"):
        local_bridge()


def test_bridge_is_scoped_to_the_allowlisted_account(tmp_path, monkeypatch):
    accounts = Accounts(tmp_path / "auth.sqlite3")
    account_store = SQLiteHealthStore(tmp_path / "data.sqlite3", b"x" * 32)
    local_store = SQLiteHealthStore(tmp_path / "local.sqlite3", b"y" * 32)
    local_store.save_profile(LOCAL_OWNER, {
        "height_cm": 175,
        "daily_records": {
            DAY: {"day": DAY, "source": "paired_iphone_healthkit_cache", "archived_at": "",
                  "stale": False, "complete": True,
                  "metrics": {"steps": {"count": 3, "unit": "count", "raw_sample_sum": 2294.0,
                                        "average": None, "minimum": None, "maximum": None,
                                        "categories": {}}}},
        },
    }, 0, 0)
    bridge = {"accounts": frozenset(), "owner": LOCAL_OWNER, "store": local_store}
    seen = []

    async def fake_agent(self, turn, emit):
        profile, _ = self.store.read_profile(self.owner)
        seen.append((self.owner, sorted(profile)))
        emit({"type": "result", "payload": {"status": "success", "text": "ok"}})
        return {"status": "success", "text": "ok"}

    monkeypatch.setattr(ConsoleRuntime, "run_turn", fake_agent)
    handler = account_handler(accounts, account_store, object(), judge, bridge=bridge)
    with running(tmp_path, handler) as request:
        def register(username):
            data = {"username": username, "password": "example-password-for-test",
                    "invite": accounts.create_invite(), "reviewer": True}
            status, headers, _ = request("/api/account/register", data)
            assert status == 200
            return headers["Set-Cookie"].split(";", 1)[0]

        a, b = register("account-a"), register("account-b")
        user_a = accounts.session(a.split("=", 1)[1]).id
        user_b = accounts.session(b.split("=", 1)[1]).id
        account_store.save_profile(user_b, {"height_cm": 160}, 0, 0)
        bridge["accounts"] = frozenset({user_a})

        memory_a = request("/api/memory", {}, a)[2]["health"]
        labels = {item["label"] for item in memory_a["fields"]}
        assert memory_a["has_profile"] is True
        assert "身高" in labels and f"健康数据 · {DAY}" in labels

        memory_b = request("/api/memory", {}, b)[2]["health"]
        assert {item["label"] for item in memory_b["fields"]} == {"身高"}
        assert f"健康数据 · {DAY}" not in {item["label"] for item in memory_b["fields"]}

        # Even with the front-end archival switch off, the bridged account uses the local store.
        assert request("/api/chat", {"text": "我昨天睡得好吗", "use_saved_context": False}, a)[0] == 202
        assert request("/api/chat", {"text": "我昨天睡得好吗", "use_saved_context": False}, b)[0] == 202
        for _ in range(50):
            if len(seen) >= 2:
                break
            threading.Event().wait(0.05)
        assert (LOCAL_OWNER, ["daily_records", "height_cm"]) in seen
        # B is not bridged: with the archived-context switch off it keeps an ephemeral store.
        assert (user_b, []) in seen
