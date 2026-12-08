import ipaddress
import json
import secrets
import ssl
import stat
import threading
from base64 import b64encode
from contextlib import contextmanager
from datetime import UTC, datetime
from http.client import HTTPSConnection
from types import SimpleNamespace

from cryptography import x509

from personal_agent.cli import lan
from personal_agent.cli.console.session import ConsoleRuntime
from personal_agent.cli.lan_security import LanServer, tls_context
from personal_agent.evaluation.testbench.dataset import Case, file_sha256
from personal_agent.evaluation.testbench.runner import RunManager


def test_certificate_persists_so_trust_survives_restarts(tmp_path):
    certificate = tmp_path / "certificate.pem"
    key = tmp_path / "key.pem"
    address = ipaddress.IPv4Address("10.2.39.106")
    _, first = tls_context(address, certificate)
    _, second = tls_context(address, certificate)
    assert first == second
    assert key.is_file() and stat.S_IMODE(key.stat().st_mode) == 0o600
    parsed = x509.load_pem_x509_certificate(certificate.read_bytes())
    assert (parsed.not_valid_after_utc - datetime.now(UTC)).days > 3000
    # a different address no longer matches the SAN, so a fresh pair is generated
    _, other = tls_context(ipaddress.IPv4Address("10.2.39.107"), certificate)
    assert other != first


@contextmanager
def serving(handler, tmp_path):
    certificate = tmp_path / "cert.pem"
    context, _ = tls_context(ipaddress.IPv4Address("127.0.0.1"), certificate)
    password = secrets.token_urlsafe(24)
    with LanServer("127.0.0.1", 0, handler, network=ipaddress.ip_network("127.0.0.0/8"),
                   password=password, context=context) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def request(path, *, data=None, auth=True, cookie=None, origin="same", host=None):
            ctx = ssl.create_default_context(cafile=str(certificate))
            with_connection = HTTPSConnection("127.0.0.1", server.server_port, timeout=5, context=ctx)
            headers = {"Host": host or server.authority}
            if auth:
                headers["Authorization"] = "Basic " + b64encode(f"steward:{password}".encode()).decode()
            if cookie:
                headers["Cookie"] = cookie
            if data is not None:
                headers.update({"Content-Type": "application/json", "X-Testbench": "1"})
                if origin is not None:
                    headers["Origin"] = f"https://{server.authority}" if origin == "same" else origin
            try:
                with_connection.request("GET" if data is None else "POST", path,
                                        None if data is None else json.dumps(data), headers)
                response = with_connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                with_connection.close()

        try:
            yield request
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_shared_bench_only_allows_isolated_training_runs(tmp_path, monkeypatch):
    dataset_dir = tmp_path / "benchmarks" / "datasets"
    dataset_dir.mkdir(parents=True)
    data_path = dataset_dir / "cases_v4.jsonl"
    cases = [Case(case_id="train", ability="H2", user_input="train", split="train"),
             Case(case_id="acceptance", ability="F1", user_input="test", split="test")]
    data_path.write_text("\n".join(case.model_dump_json() for case in cases), encoding="utf-8")
    data_path.with_suffix(".audit.json").write_text(json.dumps({
        "frozen": True, "hashes": {"target_sha256": file_sha256(data_path)},
    }), encoding="utf-8")
    local = RunManager(tmp_path)
    (local.root / "20261202-151032-b33df2").mkdir()
    online = RunManager(tmp_path, runs_root=tmp_path / "lan-runs")
    seen = []

    def start(config):
        seen.append(config)
        return "20261202-120000-abcdef"

    monkeypatch.setattr(online, "start", start)
    handler = lan.bench_handler(online)
    with serving(handler, tmp_path) as request:
        assert request("/", auth=False)[0] == 401
        assert request("/", host="other.test")[0] == 403
        assert b'data-lan="true"' in request("/")[2]
        assert request("/api/state/real")[0] == 404
        assert request("/api/datasets/import", data={})[0] == 404
        assert request("/api/versions/apply", data={})[0] == 403
        assert request("/api/runs/20261202-151032-b33df2")[0] == 400
        assert json.loads(request("/api/datasets")[2])[0]["by_split"] == {"train": 1}
        assert json.loads(request("/api/datasets/cases_v4/facets")[2])["abilities"] == {"H2": 1}
        config = {"dataset": "cases_v4", "split": "train", "agent": "steward", "concurrency": 2}
        assert request("/api/runs", data=config, origin=None)[0] == 403
        assert request("/api/runs", data=config, origin="https://other.test")[0] == 403
        assert request("/api/runs", data=config | {"split": "test"})[0] == 400
        assert request("/api/runs", data=config | {"version_id": "candidate"})[0] == 400
        assert request("/api/runs", data=config | {"limit": 151})[0] == 400
        assert request("/api/runs", data=config | {"concurrency": 3})[0] == 400
        assert request("/api/runs", data=config | {"judge_concurrency": 1})[0] == 400
        assert request("/api/runs", data=config)[0] == 201
        assert seen[0].limit == 20
        assert seen[0].judge_concurrency == 0


def test_shared_console_does_not_share_sessions_or_events(tmp_path):
    class Runtime:
        def __init__(self):
            self.value = []
            self.busy = False
            self.registry = SimpleNamespace(catalog=lambda **_: [])

        def session(self, name):
            assert name == "demo"
            return self

        def snapshot(self):
            return {"messages": self.value}

        async def run_turn(self, turn, emit):
            assert turn.session_id == "demo"
            assert turn.images == (("image/png", b"synthetic" * 5000),)
            self.value.append(turn.text)
            emit({"type": "result"})
            return {}

    with serving(lan.console_handler(Runtime), tmp_path) as request:
        assert request("/", auth=False)[0] == 401
        code, headers, _ = request("/")
        assert code == 200 and "sha256-" in headers["Content-Security-Policy"]
        assert "Secure; HttpOnly; SameSite=Strict" in headers["Set-Cookie"]
        first = headers["Set-Cookie"].split(";")[0]
        second = request("/")[1]["Set-Cookie"].split(";")[0]
        assert first != second
        assert request("/api/sessions/demo")[0] == 403
        body = {"session_id": "other-session", "text": "sample chat",
                "images": [{"mime": "image/png", "data_base64": b64encode(b"synthetic" * 5000).decode()}]}
        assert request("/api/chat", data=body, cookie=first, origin="null")[0] == 403
        assert request("/api/chat", data=body, cookie=first, auth=False)[0] == 401
        assert request("/api/answer", data=body, cookie=first)[0] == 413
        code, _, data = request("/api/chat", data=body, cookie=first)
        assert code == 202
        events = "/api/events/" + json.loads(data)["request_id"]
        assert request(events, cookie=second)[0] == 404
        assert b'"type": "done"' in request(events, cookie=first)[2]
        assert json.loads(request("/api/sessions/demo", cookie=first)[2])["messages"] == ["sample chat"]
        assert json.loads(request("/api/sessions/demo", cookie=second)[2])["messages"] == []
        assert request("/api/reset", data={}, cookie=first)[0] == 200
        assert request("/api/sessions/demo", cookie=first)[0] == 403


def test_demo_runtime_wires_only_ephemeral_stores(monkeypatch):
    model = object()
    monkeypatch.setattr(lan, "build_models", lambda: model)
    first = lan.isolated_runtime()
    second = lan.isolated_runtime()
    assert isinstance(first, ConsoleRuntime)
    assert first.owner != second.owner
    assert not first.persist_traces and not first.record_models
    assert first.store is not second.store
    assert first.registry.get("health").store is first.store
    assert first.registry.get("health").health_data is None
    assert first.registry.get("steward").memory is not second.registry.get("steward").memory
