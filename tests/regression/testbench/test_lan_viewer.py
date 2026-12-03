import ipaddress
import json
import threading
from http.client import HTTPConnection

from personal_agent.cli.lan_viewer import ViewerTransport, viewer_handler
from personal_agent.evaluation.testbench.adapters import AgentOutcome
from personal_agent.evaluation.testbench.dataset import Case, file_sha256
from personal_agent.evaluation.testbench.runner import RunManager

RUN = "20261202-151032-b33df2"
OTHER = "20261202-111334-aca075"


def test_viewer_shares_complete_readonly_ui_without_private_data(tmp_path):
    case = Case(case_id="H2-01", ability="H2", split="train", access="optimizer_visible", user_input="合成输入")
    data_dir = tmp_path / "benchmarks" / "datasets"
    data_dir.mkdir(parents=True)
    dataset = data_dir / "cases_v4.jsonl"
    dataset.write_text(case.model_dump_json() + "\n", encoding="utf-8")
    digest = file_sha256(dataset)
    dataset.with_suffix(".audit.json").write_text(json.dumps({"frozen": True, "hashes": {"target_sha256": digest}}))
    runs_dir = tmp_path / "artifacts" / "testbench" / "runs"
    private = "PRIVATE-VALUE"
    for run_id, source in ((RUN, "train"), (OTHER, "acceptance"), ("20261202-120000-a1b2c3", "train"),
                           ("20261202-130000-a1b2c3", "train")):
        directory = runs_dir / run_id
        directory.mkdir(parents=True)
        manifest = {"run_id": run_id, "source": source, "state": "done", "planned": 1,
                    "dataset_check": {"frozen": True, "sha256": "wrong" if "130000" in run_id else digest},
                    "config": {"dataset": "cases_v4", "agent": "steward", "split": "train", "label": private},
                    "models": {"key": private}, "version": {"code_root": private}}
        (directory / "manifest.json").write_text(json.dumps(manifest))
    records = runs_dir / RUN / "results.jsonl"
    record = {"case": case.model_dump(), "outcome": {"status": "fail", "reply": private,
              "state": {"before": private}, "state_diff": {"profile_changed": True}},
              "verification": {"verdict": "fail", "checks": [{"dimension": "hard", "item": private,
                               "detail": private, "method": "judge", "passed": False}]},
              "events": [{"type": "input", "goal": private}, {"type": "model_call", "request": {"key": private},
                          "response": {"content": private}, "t_ms": 34.5, "latency_ms": 12.3}],
              "duration_ms": 56.7, "feedback": private}
    acceptance = record | {"case": case.model_dump() | {"access": "acceptance_only"}}
    records.write_text(json.dumps(record) + "\n" + json.dumps(acceptance) + "\n" + "{", encoding="utf-8")
    handler = viewer_handler([RUN, OTHER, "20261202-130000-a1b2c3"], repo=tmp_path)
    network = ipaddress.ip_network("127.0.0.0/24")
    additional = ipaddress.ip_network("127.0.1.0/24")
    with ViewerTransport("127.0.0.1", 0, handler, networks=(network, additional)) as server:
        assert server.allowed_client("127.0.1.50")
        assert not server.allowed_client("127.0.2.50")
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def request(path, *, method="GET", host=server.authority):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                headers = {"Host": host}
                if method == "POST":
                    headers |= {"Content-Type": "application/json", "Origin": f"http://{host}"}
                conn.request(method, path, "{}" if method == "POST" else None, headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        try:
            status, headers, page = request("/")
            assert status == 200 and b'data-viewer="true"' in page and b'/static/app.js' in page
            assert "script-src 'self'" in headers["Content-Security-Policy"] and "Set-Cookie" not in headers
            assert request("/static/rsi.js")[0] == 200
            assert request("/static/chat.js")[0] == 404

            def shared(path):
                status, _, body = request(path)
                assert status == 200 and private.encode() not in body
                return json.loads(body)

            assert [row["run_id"] for row in shared("/api/runs")] == [RUN]
            assert shared("/api/runs")[0]["origin"] == "manual"  # legacy manifest without origin
            assert shared(f"/api/runs/{RUN}")["summary"]["done"] == 1
            url = f"/api/runs/{RUN}/cases/{case.case_id}"
            detail = shared(url)
            assert detail["case"]["user_input"] == case.user_input
            assert detail["verification"]["checks"][0]["passed"] is False
            assert detail["state_diff"] == {"profile_changed": True}
            assert detail["events"][1]["redacted"] is True
            assert detail["events"][1]["t_ms"] == 34.5 and detail["events"][1]["latency_ms"] == 12.3
            assert detail["duration_ms"] == 56.7
            summary = shared(f"/api/runs/{RUN}/verifier-summary")
            assert len(summary["batches"]) == 1 and summary["round"]["stats"]["verdicts"] == {"fail": 1}
            assert not (records.parent / "verifier_summary.json").exists()
            revised = record | {"case": case.model_dump() | {"revision": 2}, "supplement": {"text": private}}
            with records.open("a", encoding="utf-8") as output:
                output.write(json.dumps(revised)[1:] + "\n")
            detail = shared(url)
            assert detail["events"] == [] and len(detail["history"]) == 2
            assert request("/api/runs", host="invalid.example")[0] == 403
            server.allowed_networks = (additional,)
            status, _, body = request("/api/runs")
            assert status == 403 and "当前设备的网段未开放".encode() in body
            server.allowed_networks = (network, additional)
            assert request("/api/runs", method="POST")[0] == 405
            assert request(f"/api/runs/{RUN}/verifier-summary", method="POST")[0] == 405
            for path in (f"/api/runs/{OTHER}", "/api/account/me", "/api/chat", "/api/state/real", "/api/versions"):
                assert request(path)[0] == 404
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_anonymous_operations_only_control_shared_training(tmp_path):
    import asyncio

    train = Case(case_id="H2-01", ability="H2", split="train", access="optimizer_visible", user_input="合成输入")
    restricted = train.model_copy(update={"case_id": "H2-02", "access": "acceptance_only"})
    data_dir = tmp_path / "benchmarks" / "datasets"
    data_dir.mkdir(parents=True)
    dataset = data_dir / "cases_v4.jsonl"
    dataset.write_text(train.model_dump_json() + "\n" + restricted.model_dump_json() + "\n", encoding="utf-8")
    dataset.with_suffix(".audit.json").write_text(
        json.dumps({"frozen": True, "hashes": {"target_sha256": file_sha256(dataset)}})
    )
    started = threading.Event()
    finish = threading.Event()
    observed = []

    class Adapter:
        def supports(self, case):
            return True

        async def run_case(self, case, recorder):
            observed.append(case.case_id)
            started.set()
            await asyncio.to_thread(finish.wait, 10)
            return AgentOutcome(status="success", reply="UNSHARED_REPLY")

    manager = RunManager(tmp_path, runs_root=tmp_path / "shared", adapter_factory=lambda config: Adapter())
    handler = viewer_handler([RUN], repo=tmp_path, manager=manager)
    with ViewerTransport("127.0.0.1", 0, handler, networks=(ipaddress.ip_network("127.0.0.0/24"),)) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"http://{server.authority}"

        def call(path, data=None, *, source=origin, request_header=True, raw=False):
            with_connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {"Host": server.authority}
            if data is not None:
                headers.update({"Content-Type": "application/json", "Origin": source})
                if request_header:
                    headers["X-Testbench"] = "1"
            try:
                with_connection.request("GET" if data is None else "POST", path,
                                        None if data is None else json.dumps(data), headers)
                reply = with_connection.getresponse()
                body = reply.read()
                return reply.status, body if raw or reply.status >= 400 else json.loads(body)
            finally:
                with_connection.close()

        cfg = {"dataset": "cases_v4", "agent": "steward", "split": "train", "phase": "train",
               "judge": False, "concurrency": 1, "label": "UNSHARED_LABEL"}
        try:
            assert b'data-lan-operations="true"' in call("/", raw=True)[1]
            assert call("/api/datasets")[1][0]["total"] == 1
            assert call("/api/datasets/cases_v4/facets")[1]["abilities"] == {"H2": 1}
            # data isolation stays enforced for members / anonymous callers
            assert call("/api/runs", cfg, source="http://other.invalid")[0] == 403
            assert call("/api/runs", cfg, request_header=False)[0] == 403
            for bad in ({"case_ids": [restricted.case_id]}, {"split": "test"}, {"version_id": "candidate"},
                        {"media_mode": "vision"}):
                assert call("/api/runs", cfg | bad)[0] == 400
            assert call("/api/datasets/import", {})[0] == 404
            assert call(f"/api/runs/{RUN}/cancel", {})[0] == 404
            # local run parameters apply: no 150-count / concurrency / single-task caps
            created, response = call("/api/runs", cfg | {"limit": 151, "judge_concurrency": 3})
            assert created == 201 and started.wait(5)
            again, other = call("/api/runs", cfg)
            assert again == 201 and other["run_id"] != response["run_id"]
            url = f"/api/runs/{response['run_id']}"
            assert call(url)[1]["manifest"]["can_cancel"]
            assert call(url + "/cancel", {})[1] == {"cancelled": True}
            assert not call(url)[1]["manifest"]["can_cancel"]
            manager.cancel(other["run_id"])
            finish.set()
            manager.wait(response["run_id"], timeout_s=8)
            manager.wait(other["run_id"], timeout_s=8)
            code, body = call(url, raw=True)
            assert code == 200 and b"UNSHARED_LABEL" not in body
            assert json.loads(body)["manifest"]["state"] == "cancelled"
            assert observed and set(observed) == {train.case_id}
            code, body = call(url + f"/cases/{train.case_id}", raw=True)
            assert code == 200 and b"UNSHARED_REPLY" not in body
            assert len(call(url + "/verifier-summary")[1]["batches"]) == 1
        finally:
            finish.set()
            server.shutdown()
            worker.join(timeout=5)


def test_admin_login_proxies_full_engine_while_members_stay_desensitised(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from personal_agent.cli.accounts import Accounts

    case = Case(case_id="H2-01", ability="H2", split="train", access="optimizer_visible", user_input="合成输入")
    data_dir = tmp_path / "benchmarks" / "datasets"
    data_dir.mkdir(parents=True)
    dataset = data_dir / "cases_v4.jsonl"
    dataset.write_text(case.model_dump_json() + "\n", encoding="utf-8")
    dataset.with_suffix(".audit.json").write_text(
        json.dumps({"frozen": True, "hashes": {"target_sha256": file_sha256(dataset)}})
    )
    accounts = Accounts(tmp_path / "accounts.sqlite3")
    admin = accounts.register("boss", "a strong passphrase", accounts.create_invite(admin=True))
    assert admin.admin and not admin.reviewer
    accounts.register("mate", "a strong passphrase", accounts.rotate_shared_invite())

    seen = []

    class Backend(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def _reply(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            seen.append((self.command, self.path, dict(self.headers)))
            body = b'{"ok": "ENGINE"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _reply
        do_POST = _reply

    engine = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    engine_worker = threading.Thread(target=engine.serve_forever, daemon=True)
    engine_worker.start()
    backend_port = engine.server_port

    handler = viewer_handler([RUN], repo=tmp_path, accounts=accounts, backend=("127.0.0.1", backend_port))
    with ViewerTransport("127.0.0.1", 0, handler, networks=(ipaddress.ip_network("127.0.0.0/24"),)) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        authority = server.authority

        def call(path, *, method="GET", cookie=None, body=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {"Host": authority}
            if cookie:
                headers["Cookie"] = cookie
            if body is not None:
                headers |= {"Content-Type": "application/json", "Origin": f"http://{authority}"}
            try:
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        def login(user):
            status, headers, raw = call("/api/account/login", method="POST",
                                        body=json.dumps({"username": user, "password": "a strong passphrase"}))
            assert status == 200, raw
            return headers["Set-Cookie"].split(";")[0]

        try:
            admin_cookie = login("boss")
            member_cookie = login("mate")
            # admin requests are forwarded to the local engine with the engine's own origin/host
            status, _, body = call("/api/versions", cookie=admin_cookie)
            assert status == 200 and body == b'{"ok": "ENGINE"}'
            method, routed, forwarded = seen[-1]
            assert method == "GET" and routed == "/api/versions"
            assert forwarded.get("X-Testbench") == "1"
            assert forwarded.get("Host") == f"127.0.0.1:{backend_port}"
            assert forwarded.get("Origin") == f"http://127.0.0.1:{backend_port}"
            before = len(seen)
            assert call("/api/optimizer/start", method="POST", cookie=admin_cookie, body="{}")[0] == 200
            assert len(seen) == before + 1 and seen[-1][0] == "POST"
            # members and anonymous callers never reach the engine
            before = len(seen)
            assert call("/api/versions", cookie=member_cookie)[0] == 404
            assert call("/api/state/real", cookie=member_cookie)[0] == 404
            assert call("/api/versions")[0] == 404
            assert len(seen) == before
            assert json.loads(call("/api/viewer/me", cookie=admin_cookie)[2])["role"] == "admin"
            assert json.loads(call("/api/viewer/me", cookie=member_cookie)[2])["role"] == "member"
            assert json.loads(call("/api/viewer/me")[2])["role"] == "anonymous"
            # logging out revokes the session: the same cookie can no longer proxy
            assert call("/api/account/logout", method="POST", cookie=admin_cookie, body="{}")[0] == 200
            before = len(seen)
            assert call("/api/versions", cookie=admin_cookie)[0] == 404
            assert len(seen) == before
        finally:
            server.shutdown()
            worker.join(timeout=5)
            engine.shutdown()
            engine_worker.join(timeout=5)
