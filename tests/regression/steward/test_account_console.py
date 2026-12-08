import ipaddress
import json
import ssl
import struct
import threading
import zlib
from base64 import b64encode
from contextlib import contextmanager
from http.client import HTTPSConnection

import httpx
import pytest

from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.steward.memory import EncryptedMemoryStore
from personal_agent.agents.steward.models import MemoryFact
from personal_agent.cli.accounts import Accounts
from personal_agent.cli.console.account_server import account_handler
from personal_agent.cli.console.session import ConsoleRuntime
from personal_agent.cli.lan_security import LanTransport, tls_context


@contextmanager
def running(tmp_path, handler):
    certificate = tmp_path / "server.pem"
    context, _ = tls_context(ipaddress.IPv4Address("127.0.0.1"), certificate)
    client_context = ssl.create_default_context(cafile=str(certificate))
    with LanTransport("127.0.0.1", 0, handler, network=ipaddress.ip_network("127.0.0.0/8"), context=context) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, data=None, cookie=None, verify_origin=True):
            connection = HTTPSConnection("127.0.0.1", server.server_port, context=client_context, timeout=10)
            headers = {"Host": server.authority}
            if cookie:
                headers["Cookie"] = cookie
            if data is not None:
                headers["Content-Type"] = "application/json"
                headers["Origin"] = f"https://{server.authority}" if verify_origin else "https://other.invalid"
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


def test_account_identity_and_three_contexts(tmp_path, monkeypatch):
    accounts = Accounts(tmp_path / "auth.sqlite3")
    store = SQLiteHealthStore(tmp_path / "data.sqlite3", b"x" * 32)
    judged = []
    ask = {"ask_id": "test-ask", "questions": [{"id": "w", "field": "weight_kg", "label": "体重"}]}

    async def fake_agent(self, turn, emit):
        assert self.owner != "spoofed"
        profile, _ = self.store.read_profile(self.owner)
        weight = turn.answers.get("w") or profile.get("weight_kg")
        if weight:
            result = {"status": "success", "text": f"BMI 为 {weight / 1.75 ** 2:.1f}"}
        else:
            result = {"status": "needs_input", "text": "请提供身高和体重" if not profile else "请提供体重", "ask": ask}
        self.session(turn.session_id).messages.append({"text": turn.text or "已补答"})
        emit({"type": "result", "payload": result})
        return result

    async def judge(_system, user):
        payload = json.loads(user)
        judged.append(payload)
        return json.dumps({"items": [{"id": item["id"], "passed": True} for item in payload["items"]]})

    monkeypatch.setattr(ConsoleRuntime, "run_turn", fake_agent)
    handler = account_handler(accounts, store, object(), judge)
    with running(tmp_path, handler) as request:
        def register(username, reviewer=False):
            data = {"username": username, "password": "example-password-for-test", "invite": accounts.create_invite(
                reviewer=reviewer
            ), "reviewer": True}
            status, headers, _ = request("/api/account/register", data)
            assert status == 200
            assert "Secure; HttpOnly; SameSite=Strict" in headers["Set-Cookie"]
            return headers["Set-Cookie"].split(";", 1)[0]

        assert b"/api/account/login" in request("/")[2]
        assert request("/api/account/me")[0] == 401
        a, b, reviewer = register("account-a"), register("account-b"), register("reviewer", True)
        assert b'data-account="true"' in request("/", cookie=a)[2]
        user_a = accounts.session(a.split("=", 1)[1]).id
        user_b = accounts.session(b.split("=", 1)[1]).id
        assert request("/api/account/me", cookie=a)[2]["reviewer"] is False
        store.save_profile(user_a, {"height_cm": 175, "weight_kg": 70}, 0, 0)
        store.save_profile(user_b, {"height_cm": 175}, 0, 0)
        EncryptedMemoryStore(store, owner=user_a).remember([MemoryFact(key="monthly_income", value=11111)])
        EncryptedMemoryStore(store, owner=user_b).remember([MemoryFact(key="monthly_income", value=22222)])
        data_a = request("/api/memory", {"owner": user_b}, a)[2]
        assert data_a["view"]["facts"]["monthly_income"]["value"] == 11111
        assert any(f["key"] == "weight_kg" for f in data_a["health"]["fields"])
        data_b = request("/api/memory", {}, b)[2]
        assert data_b["view"]["facts"]["monthly_income"]["value"] == 22222
        assert not any(f["key"] == "weight_kg" for f in data_b["health"]["fields"])
        assert request("/api/chat", {}, a, verify_origin=False)[0] == 403

        def run(cookie, path="/api/chat", *, saved=True, evaluate=True, **data):
            status, _, body = request(path, {"session_id": "spoofed", "owner": "spoofed", "text": "帮我算 BMI",
                                            "use_saved_context": saved, "evaluate": evaluate, **data}, cookie)
            assert status == 202, body
            event = f"/api/events/{body['request_id']}"
            stranger = b if cookie == a else a
            assert request(event, cookie=stranger)[0] == 404
            assert b'"type": "done"' in request(event, cookie=cookie)[2]

        run(a)
        store.save_profile(user_a, {"height_cm": 175, "weight_kg": 80}, 1, 0)
        assert request("/api/account/review", {}, a)[2]["pass_kind"] == "answer"
        assert judged[-1]["bmi_evidence"]["arithmetic"] == "pass"
        assert judged[-1]["turn"]["context"]["profile_fields"] == ["height_cm", "weight_kg"]
        assert request("/api/sessions/current", cookie=b)[2]["messages"] == []
        run(b)
        run(b, "/api/answer", ask_id="test-ask", answers={"w": 68}, text="")
        assert request("/api/account/review", {}, b)[2]["pass_kind"] == "answer"
        assert judged[-1]["turn"]["context"]["profile_fields"] == ["height_cm"]
        assert judged[-1]["turn"]["answers"]["weight_kg"] == "provided"
        assert judged[-1]["bmi_evidence"]["arithmetic"] == "pass"
        assert request("/api/reset", {}, a)[0] == 200
        run(a, saved=False)
        assert request("/api/account/review", {}, a)[2]["pass_kind"] == "clarify"
        assert judged[-1]["turn"]["context"]["profile_access"] is False
        assert "profile" not in judged[-1]["turn"]["context"]
        assert request("/api/account/reviews", cookie=a)[2]["aggregate"] is None
        summary = request("/api/account/reviews", cookie=reviewer)[2]
        assert summary["reviews"] == []
        assert summary["aggregate"]["users"] == 2 and summary["aggregate"]["total"] == 3
        run(a, saved=False, evaluate=False)
        assert request("/api/account/review", {}, a)[0] == 400
        run(a, saved=False)
        assert request("/api/account/discard", {}, a)[0] == 200
        assert request("/api/account/review", {}, a)[0] == 400
        assert request("/api/account/reviews/delete", {"owner": user_b}, a)[0] == 200
        assert len(request("/api/account/reviews", cookie=b)[2]["reviews"]) == 1
        assert request("/api/account/logout", {}, a)[0] == 200
        assert request("/api/account/me", cookie=a)[0] == 401
        status, headers, _ = request("/api/account/login", {"username": "account-a", "password": "example-password-for-test"})
        assert status == 200
        new_a = headers["Set-Cookie"].split(";", 1)[0]
        assert request("/api/memory", {}, new_a)[2]["view"]["facts"]["monthly_income"]["value"] == 11111


def red_png() -> bytes:
    def chunk(kind, data):
        content = kind + data
        return struct.pack(">I", len(data)) + content + struct.pack(">I", zlib.crc32(content))

    width = height = 120
    row = b"\x00" + b"\xff\x00\x00" * width
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height, level=0)) + chunk(b"IEND", b""))


@pytest.mark.parametrize("question", ["图中是什么颜色？", ""])
def test_account_image_reaches_vision_model(tmp_path, monkeypatch, question):
    from personal_agent.runtime.models.roles import ModelRoleConfig, ProviderConfig
    from personal_agent.runtime.models.routing import RoleRoutedClient

    accounts = Accounts(tmp_path / "auth.sqlite3")
    store = SQLiteHealthStore(tmp_path / "data.sqlite3", b"x" * 32)
    provider = ProviderConfig(name="test", kind="openai_compat", base_url="https://example.test/v1",
                              api_key_env="CONSOLE_TEST_KEY")
    role = ModelRoleConfig(role="steward", provider="test", model="hy4", modalities=["text", "image"])
    monkeypatch.setenv("CONSOLE_TEST_KEY", "synthetic")
    encoded = b64encode(red_png()).decode("ascii")
    assert len(encoded) > 32 * 1024
    seen = []

    def complete(request):
        payload = json.loads(request.content)
        assert payload["model"] == "hy4"
        assert payload["messages"][-1]["content"][1] == {
            "type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"},
        }
        is_route = "response_format" in payload
        seen.append(is_route)
        answer = json.dumps({"intent": "chitchat"}) if is_route else "图中是红色。"
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    models = RoleRoutedClient({"test": provider}, {"steward": role}, transport=httpx.MockTransport(complete))
    payload = {"text": question, "images": [{"mime": "image/png", "data_base64": encoded}]}
    with running(tmp_path, account_handler(accounts, store, models, None)) as request:
        assert request("/api/chat", payload)[0] == 401
        login = {"username": "tester", "password": "example-password-for-test",
                 "invite": accounts.create_invite()}
        status, headers, _ = request("/api/account/register", login)
        assert status == 200
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        assert request("/api/chat", {"images": [123]}, cookie)[0] == 400
        assert request("/api/chat", {"images": [{"mime": "image/png", "data_base64": "!!"}]}, cookie)[0] == 400
        assert request("/api/reset", payload, cookie)[0] == 413
        assert not seen
        status, _, body = request("/api/chat", payload, cookie)
        assert status == 202, body
        status, _, events = request(f"/api/events/{body['request_id']}", cookie=cookie)
        assert status == 200 and "图中是红色。" in events.decode()
        assert seen == [True, False]


@pytest.mark.parametrize("use_saved, confirmed", [(True, True), (True, False), (False, True)])
async def test_account_profile_request_keeps_intent_across_plain_text_followup(tmp_path, use_saved, confirmed):
    from personal_agent.cli.console.account_runtime import AccountRuntime
    from personal_agent.cli.console.session import Turn

    class UnexpectedModel:
        async def complete(self, request):
            pytest.fail("A plain profile request and its matching data must not need model routing")

    store = SQLiteHealthStore(tmp_path / "profile.sqlite3", b"x" * 32)
    runtime = AccountRuntime(owner="fixture", models=UnexpectedModel(), database=store, use_saved=use_saved)
    first = await runtime.run_turn(Turn("account", text="记住我的身高体重"), lambda _: None)
    assert first["status"] == "needs_input"
    assert [q["field"] for q in first["ask"]["questions"]] == ["patch.height_cm", "patch.weight_kg"]
    if not confirmed:
        partial = await runtime.run_turn(Turn("account", text="身高1.72米"), lambda _: None)
        assert [q["field"] for q in partial["ask"]["questions"]] == ["patch.weight_kg"]
        answer = "体重120斤"
    else:
        answer = "身高172cm，体重60公斤"
    draft = await runtime.run_turn(Turn("account", text=answer), lambda _: None)
    assert draft["status"] == "needs_input" and draft["ask"]["source"]["kind"] == "consent"
    assert "172 cm" in draft["text"] and "60 kg" in draft["text"] and "BMI" not in draft["text"]
    assert store.read_profile("fixture") == ({}, 0)

    turn = Turn("account", ask_id=draft["ask"]["ask_id"], answers={"confirm": "确认" if confirmed else "拒绝"})
    done = await runtime.run_turn(turn, lambda _: None)
    assert done["status"] == "success"
    if use_saved and confirmed:
        assert store.read_profile("fixture") == ({"height_cm": 172, "weight_kg": 60}, 1)
    else:
        assert store.read_profile("fixture") == ({}, 0)
    if confirmed and not use_saved:
        assert "仅在本会话" in done["text"] and "可跨会话" not in done["text"]
        assert runtime.store.read_profile("fixture")[0] == {"height_cm": 172, "weight_kg": 60}
