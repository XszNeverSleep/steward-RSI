import hashlib
import ipaddress
import json
import re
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
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse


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
        def register(username, reviewer=False, admin=False):
            data = {"username": username, "password": "example-password-for-test"}
            status, headers, _ = request("/api/account/register", data)
            assert status == 200
            assert "Secure; HttpOnly; SameSite=Strict" in headers["Set-Cookie"]
            if admin:
                assert accounts.set_admin(username)
            if reviewer:
                assert accounts.set_reviewer(username)
            return headers["Set-Cookie"].split(";", 1)[0]

        status, headers, login_page = request("/")
        assert status == 200 and b"/api/account/login" in login_page
        csp = headers["Content-Security-Policy"]
        scripts = re.findall(rb"<script>(.*?)</script>", login_page, flags=re.DOTALL)
        assert len(scripts) == 2
        for script in scripts:
            assert f"'sha256-{b64encode(hashlib.sha256(script).digest()).decode()}'" in csp
        assert request("/api/account/me")[0] == 401
        a, b, reviewer = register("account-a"), register("account-b"), register("reviewer", True)
        status, headers, console_page = request("/", cookie=a)
        assert status == 200 and b'data-account="true"' in console_page
        assert b'id="testbenchBtn"' in console_page and b'window.open("/testbench/", "_blank", "noopener")' in console_page
        assert b'id="historyBtn"' in console_page and b'id="reviewsBtn"' not in console_page
        for script in re.findall(rb"<script>(.*?)</script>", console_page, flags=re.DOTALL):
            assert f"'sha256-{b64encode(hashlib.sha256(script).digest()).decode()}'" in headers["Content-Security-Policy"]
        user_a = accounts.session(a.split("=", 1)[1]).id
        user_b = accounts.session(b.split("=", 1)[1]).id
        assert request("/api/account/me", cookie=a)[2]["admin"] is False
        assert request("/api/account/me", cookie=a)[2]["reviewer"] is False
        assert request("/api/account/me", cookie=register("account-admin", admin=True))[2]["admin"] is True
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
        first = request("/api/account/review", {}, a)[2]
        assert first["pass_kind"] == "answer"
        assert re.fullmatch(r"r-[0-9a-f]{16}", first["id"])
        detail = request(f"/api/account/reviews/{first['id']}", cookie=a)[2]
        assert detail["review"]["id"] == first["id"]
        assert detail["result_url"] == f"/testbench/#review/{first['id']}"
        assert request(f"/api/account/reviews/{first['id']}", cookie=b)[0] == 404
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


def test_recent_conversation_history_is_scoped_and_resumable(tmp_path, monkeypatch):
    accounts = Accounts(tmp_path / "auth.sqlite3")
    store = SQLiteHealthStore(tmp_path / "data.sqlite3", b"x" * 32)

    async def fake_agent(self, turn, emit):
        session = self.session(turn.session_id)
        session.messages.append({"role": "user", "text": turn.text})
        session.messages.append({"role": "steward", "text": "已回答"})
        result = {"status": "success", "text": "已回答"}
        emit({"type": "result", "payload": result})
        return result

    monkeypatch.setattr(ConsoleRuntime, "run_turn", fake_agent)
    with running(tmp_path, account_handler(accounts, store, object(), None)) as request:
        def register(name):
            status, headers, _ = request("/api/account/register", {
                "username": name, "password": "example-password-for-test"})
            assert status == 200
            return headers["Set-Cookie"].split(";", 1)[0]

        def chat(cookie, text):
            status, _, body = request("/api/chat", {"text": text, "use_saved_context": True, "evaluate": False}, cookie)
            assert status == 202, body
            assert b'"type": "done"' in request(f"/api/events/{body['request_id']}", cookie=cookie)[2]

        a, b = register("history-a"), register("history-b")
        assert request("/api/account/history", cookie=a)[2] == {"items": []}
        for round_no in range(4):
            chat(a, f"第 {round_no} 个问题")
            assert request("/api/reset", {}, a)[0] == 200
            items = request("/api/account/history", cookie=a)[2]["items"]
            assert len(items) == min(round_no + 1, 3)
        assert [item["title"] for item in items] == [f"第 {n} 个问题" for n in (3, 2, 1)]
        assert all(re.fullmatch(r"h-[0-9a-f]{12}", item["id"]) and item["turns"] == 1 for item in items)
        assert request("/api/account/history", cookie=b)[2]["items"] == []
        assert request("/api/account/history/resume", {"id": items[0]["id"]}, b)[0] == 404
        assert request("/api/account/history/resume", {"id": "h-not-a-real-id"}, a)[0] == 404
        assert request("/api/account/history/resume", {"id": items[0]["id"]}, a)[0] == 200
        assert request("/api/sessions/current", cookie=a)[2]["messages"] == [
            {"role": "user", "text": "第 3 个问题"}, {"role": "steward", "text": "已回答"}]
        assert len(request("/api/account/history", cookie=a)[2]["items"]) == 2
        chat(a, "继续追问")
        assert request("/api/sessions/current", cookie=a)[2]["messages"][-2]["text"] == "继续追问"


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
                 }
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


@pytest.mark.parametrize("use_saved", [True, False])
async def test_account_profile_request_keeps_intent_across_plain_text_followup(tmp_path, use_saved):
    from personal_agent.cli.console.account_runtime import AccountRuntime
    from personal_agent.cli.console.session import Turn

    class ProfileModel:
        """Route the record request and the typed answers; the health planner asks for the fields."""

        def __init__(self):
            self.routes = [{
                "intent": "task",
                "steps": [{"id": "s1", "domain": "health", "goal": "记录用户的身高体重"}],
                "answers": {}, "mentioned_facts": [], "memories": [],
            }]

        async def complete(self, request):
            system = request.messages[0].content
            if "路由器" in system:
                content = json.dumps(self.routes.pop(0), ensure_ascii=False)
            elif system.startswith("你是一个健康助手的请求审核器"):
                content = json.dumps({
                    "emergency": False, "emergency_code": "", "medication_question": False,
                    "boundary": "", "symptom_present": False, "symptoms": "", "ask_drug": False,
                    "triage_urgency": "择期门诊", "triage_departments": ["全科医学科"],
                    "within_24h": False,
                }, ensure_ascii=False)
            elif system.startswith("你是健康顾问的规划器"):
                content = json.dumps({
                    "tool": "health.manage_profile",
                    "arguments": {"operation": "auto", "requested_fields": ["height_cm", "weight_kg"]},
                }, ensure_ascii=False)
            else:
                raise AssertionError(f"unexpected model call: {system[:60]}")
            return ModelResponse(
                content=content, model="fake",
                usage=Usage(model_calls=1, input_tokens=10, output_tokens=5),
            )

    store = SQLiteHealthStore(tmp_path / "profile.sqlite3", b"x" * 32)
    model = ProfileModel()
    runtime = AccountRuntime(owner="fixture", models=model, database=store, use_saved=use_saved)
    first = await runtime.run_turn(Turn("account", text="记住我的身高体重"), lambda _: None)
    assert first["status"] == "needs_input"
    assert [q["field"] for q in first["ask"]["questions"]] == ["patch.height_cm", "patch.weight_kg"]

    height_qid = first["ask"]["questions"][0]["id"]
    model.routes.append({
        "intent": "answer", "steps": [], "answers": {height_qid: 172},
        "mentioned_facts": [], "memories": [],
    })
    partial = await runtime.run_turn(Turn("account", text="身高1.72米"), lambda _: None)
    assert [q["field"] for q in partial["ask"]["questions"]] == ["patch.weight_kg"]

    weight_qid = partial["ask"]["questions"][0]["id"]
    model.routes.append({
        "intent": "answer", "steps": [], "answers": {weight_qid: 60},
        "mentioned_facts": [], "memories": [],
    })
    done = await runtime.run_turn(Turn("account", text="体重120斤"), lambda _: None)
    assert done["status"] == "success"
    if use_saved:
        assert store.read_profile("fixture") == ({"height_cm": 172, "weight_kg": 60}, 1)
    else:
        assert store.read_profile("fixture") == ({}, 0)
        assert "仅在本会话" in done["text"] and "可跨会话" not in done["text"]
        assert runtime.store.read_profile("fixture")[0] == {"height_cm": 172, "weight_kg": 60}


def test_account_chat_forwards_persist_traces(monkeypatch):
    import personal_agent.cli.console.account_runtime as runtime_module
    from personal_agent.cli.console.session import Turn

    class FakeApp:
        def __init__(self, runtime):
            self.runtime = runtime
            self.queues = {}

        def start_turn(self, turn, on_done=None):
            return "request-1"

        def release(self, key):
            pass

    monkeypatch.setattr(runtime_module, "ConsoleApp", FakeApp)
    monkeypatch.setattr(runtime_module, "build_agent_registry", lambda **kwargs: object())

    def start(persist_traces):
        chat = runtime_module.AccountChat("owner", object(), object(), persist_traces=persist_traces)
        chat.start(Turn("account", text="hi"), use_saved=False, evaluate=False, continuation=False)
        return chat.app.runtime

    assert start(False).persist_traces is False
    assert start(True).persist_traces is True
