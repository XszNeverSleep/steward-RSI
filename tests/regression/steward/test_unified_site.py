import ipaddress
import json
import threading
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from personal_agent.cli.lan_security import tls_context
from personal_agent.cli.unified_site import site_handler


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = json.dumps({"method": self.command, "path": self.path, "host": self.headers.get("Host"),
                              "origin": self.headers.get("Origin"), "body": body.decode(),
                              "proto": self.headers.get("X-Forwarded-Proto")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Set-Cookie", "__Host-steward_site=unified; Path=/; Secure; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply


def test_unified_site_routes_console_testbench_and_review_detail(tmp_path):
    context, _ = tls_context(ipaddress.IPv4Address("127.0.0.1"), tmp_path / "console.pem")
    console = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    console.socket = context.wrap_socket(console.socket, server_side=True)
    viewer = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    site = ThreadingHTTPServer(("127.0.0.1", 0), site_handler(
        hostname="site.example.com", console_authority="10.2.39.116:8886",
        console_port=console.server_port, viewer_port=viewer.server_port))
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (console, viewer, site)]
    for thread in threads:
        thread.start()

    def request(path, data=None, *, host="site.example.com", proto="https", origin="https://site.example.com"):
        conn = HTTPConnection("127.0.0.1", site.server_port, timeout=10)
        headers = {"Host": host, "X-Forwarded-Proto": proto,
                   "Cookie": "__Host-steward_site=unified"}
        if origin is not None:
            headers["Origin"] = origin
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request("GET" if data is None else "POST", path,
                         None if data is None else json.dumps(data), headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, response.headers, json.loads(raw) if raw else {}
        finally:
            conn.close()

    try:
        assert request("/")[2]["host"] == "10.2.39.116:8886"
        assert request("/")[2]["origin"] == "https://10.2.39.116:8886"
        assert "__Host-steward_site=unified" in request("/")[1]["Set-Cookie"]
        assert request("/testbench")[2]["path"] == "/"
        assert request("/testbench")[2]["host"] == "site.example.com"
        assert request("/static/app.js")[2]["path"] == "/static/app.js"
        assert request("/api/viewer/me")[2]["origin"] == "https://site.example.com"
        assert request("/api/runs")[2]["path"] == "/api/runs"
        detail = "/api/account/reviews/r-0123456789abcdef"
        assert request(detail)[2]["path"] == detail
        assert request("/static/admin.js")[2]["path"] == "/static/admin.js"
        assert request("/static/chat.css")[2]["host"] == "site.example.com"
        assert request("/api/versions", {"confirm": True})[2]["host"] == "site.example.com"
        assert request("/api/chat/new", {})[2]["host"] == "site.example.com"
        assert request("/api/admin/reviews?archived=1")[2]["path"] == "/api/admin/reviews?archived=1"
        assert request("/__logout")[2]["host"] == "site.example.com"
        status, _, result = request("/api/account/review", {"submit": 1})
        assert status == 200 and result["host"] == "10.2.39.116:8886" and result["body"] == '{"submit": 1}'
        assert request("/api/chat", {"text": "hi"})[2]["host"] == "10.2.39.116:8886"
        assert request("/", host="other.example")[0] == 403
        assert request("/", origin="https://other.example")[0] == 403
        assert request("/api/account/review", {}, origin=None)[0] == 403
        status, headers, _ = request("/", proto="http")
        assert status == 308 and headers["Location"] == "https://site.example.com/"
        assert request("/api/account/review", {}, proto="http")[0] == 403
    finally:
        for server in (site, viewer, console):
            server.shutdown()
        for thread in threads:
            thread.join(timeout=5)
