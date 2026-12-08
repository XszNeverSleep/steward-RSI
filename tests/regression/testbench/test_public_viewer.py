import json
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from personal_agent.cli.accounts import Accounts
from personal_agent.cli.lan_viewer import PUBLIC_COOKIE, PublicViewerTransport, viewer_handler
from personal_agent.evaluation.testbench.dataset import Case, file_sha256


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.command == "GET" and self.path == "/":
            payload = b'<html><body><nav class="top-actions"></nav>admin console</body></html>'
            mime = "text/html; charset=utf-8"
        else:
            payload = json.dumps({"method": self.command, "path": self.path,
                                  "host": self.headers.get("Host"), "origin": self.headers.get("Origin"),
                                  "testbench": self.headers.get("X-Testbench"), "body": body.decode()}).encode()
            mime = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply


def test_public_viewer_requires_existing_login_and_only_shares_aggregate_results(tmp_path):
    run_id = "20261202-151032-b33df2"
    hostname = "testbench.example.com"
    case = Case(case_id="H2-01", ability="H2", split="train", access="optimizer_visible",
                user_input="PRIVATE-CASE-TEXT")
    dataset = tmp_path / "benchmarks" / "datasets" / "cases_v4.jsonl"
    dataset.parent.mkdir(parents=True)
    dataset.write_text(case.model_dump_json() + "\n", encoding="utf-8")
    digest = file_sha256(dataset)
    dataset.with_suffix(".audit.json").write_text(json.dumps({"frozen": True, "hashes": {"target_sha256": digest}}))
    run = tmp_path / "artifacts" / "testbench" / "runs" / run_id
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"run_id": run_id, "source": "train", "state": "done", "planned": 1,
        "dataset_check": {"frozen": True, "sha256": digest},
        "config": {"dataset": "cases_v4", "agent": "steward", "split": "train", "label": "PRIVATE-LABEL"}}))
    (run / "results.jsonl").write_text(json.dumps({"case": case.model_dump(),
        "outcome": {"status": "success", "reply": "PRIVATE-REPLY"}, "verification": {"verdict": "pass"}}) + "\n")
    account_path = tmp_path / "accounts.sqlite3"
    lan = Accounts(account_path)
    password = "a synthetic test passphrase"
    admin = lan.register("boss", password, lan.create_invite(admin=True))
    lan.register("guest", password, lan.create_invite())
    old_invite = lan.rotate_shared_invite(admin=True)
    lan_token = lan.issue_session(admin)
    public = Accounts(account_path, session_scope="site")
    mine = {"id": "r-0123456789abcdef", "verdict": "pass", "created_at": "2026-12-08T00:00:00+00:00"}
    backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    backend_thread = threading.Thread(target=backend.serve_forever, daemon=True)
    backend_thread.start()
    handler = viewer_handler([run_id], repo=tmp_path, accounts=public, public=True,
                             backend=("127.0.0.1", backend.server_port),
                             review_bridge=lambda owner, rid: mine if owner == admin.id and rid == mine["id"] else None)

    with PublicViewerTransport(0, handler, hostname=hostname) as server:
        assert server.server_address[0] == "127.0.0.1"
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def request(path, data=None, *, cookie=None, host=hostname, origin=f"https://{hostname}", extra=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {"Host": host, "X-Forwarded-Proto": "https", **(extra or {})}
            if cookie:
                headers["Cookie"] = cookie
            if data is not None:
                headers.update({"Content-Type": "application/json", "Origin": origin})
            try:
                conn.request("GET" if data is None else "POST", path,
                             None if data is None else json.dumps(data), headers)
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        def login(username):
            status, headers, raw = request("/api/account/login", {"username": username, "password": password})
            assert status == 200, raw
            cookie = headers["Set-Cookie"]
            assert cookie.startswith(f"{PUBLIC_COOKIE}=")
            assert all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Strict"))
            token = cookie.split(";", 1)[0]
            assert lan.session(token.partition("=")[2]) is None
            return token

        try:
            status, headers, page = request("/")
            assert status == 200 and b'id="viewer-login"' in page and b'id="run-list"' not in page
            assert headers["Cache-Control"] == "no-store" and headers["Strict-Transport-Security"]
            assert request("/static/viewer-login.js")[0] == 200
            assert request("/static/app.css")[0] == 200
            assert request("/api/runs")[0] == 401
            assert request("/api/runs", {})[0] == 401
            assert request("/api/runs", cookie=f"{PUBLIC_COOKIE}={lan_token}")[0] == 401
            assert request(f"/api/account/reviews/{mine['id']}")[0] == 401
            assert request("/api/runs", host="wrong.example", extra={"X-Forwarded-Host": hostname})[0] == 403
            assert request("/api/account/login", {}, origin="https://wrong.example")[0] == 403
            status, headers, _ = request("/", extra={"X-Forwarded-Proto": "http"})
            assert status == 308 and headers["Location"] == f"https://{hostname}/"
            assert request("/api/account/login", {}, extra={"X-Forwarded-Proto": "http"})[0] == 403
            assert request("/api/account/login", {"username": "guest", "password": "wrong"})[0] == 401
            assert request("/api/account/register", {"username": "new", "password": password, "invite": old_invite})[0] == 404
            for username, role in (("guest", "member"), ("boss", "admin")):
                cookie = login(username)
                page = request("/", cookie=cookie)[2]
                assert json.loads(request("/api/viewer/me", cookie=cookie)[2])["role"] == role
                if role == "admin":
                    assert b'data-public-viewer="true"' not in page and b"lan-admin-logout" in page
                    assert b'<nav class="top-actions"><a href="/"' in page and b'id="lan-console-home"' in page
                    assert json.loads(request(f"/api/account/reviews/{mine['id']}", cookie=cookie)[2])["review"] == mine
                    assert request("/api/account/reviews/r-ffffffffffffffff", cookie=cookie)[0] == 404
                    proxied = json.loads(request("/api/versions", cookie=cookie)[2])
                    assert proxied["host"] == f"127.0.0.1:{backend.server_port}"
                    assert proxied["origin"] == f"http://127.0.0.1:{backend.server_port}"
                    assert proxied["testbench"] == "1"
                    assert json.loads(request("/api/admin/reviews?archived=1", cookie=cookie)[2])["path"] == "/api/admin/reviews?archived=1"
                    assert json.loads(request("/api/runs", {"agent": "steward"}, cookie=cookie)[2])["method"] == "POST"
                else:
                    assert b'data-public-viewer="true"' in page
                    assert [row["run_id"] for row in json.loads(request("/api/runs", cookie=cookie)[2])] == [run_id]
                    status, _, raw = request(f"/api/runs/{run_id}", cookie=cookie)
                    assert status == 200 and b"PRIVATE-" not in raw
                    data = json.loads(raw)
                    assert data["summary"]["pass_rate"] == 1 and data["rows"] == []
                    assert request(f"/api/account/reviews/{mine['id']}", cookie=cookie)[0] == 404
                    for path in (f"/api/runs/{run_id}/cases/H2-01", f"/api/runs/{run_id}/verifier-summary",
                                 "/api/state/real", "/api/versions", "/api/chat"):
                        assert request(path, cookie=cookie)[0] == 404
                    assert request("/api/runs", {}, cookie=cookie)[0] == 405
                assert request("/api/account/logout", {}, cookie=cookie)[0] == 200
                assert request("/api/runs", cookie=cookie)[0] == 401
            admin_cookie = login("boss")
            status, headers, _ = request("/__logout", cookie=admin_cookie)
            assert status == 303 and headers["Location"] == "/"
            assert request("/api/runs", cookie=admin_cookie)[0] == 401
            assert lan.session(lan_token) == admin
        finally:
            server.shutdown()
            worker.join(timeout=5)
            backend.shutdown()
            backend_thread.join(timeout=5)
