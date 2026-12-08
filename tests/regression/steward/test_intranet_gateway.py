import ipaddress
import json
import ssl
import threading
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from personal_agent.cli.intranet_gateway import intranet_handler
from personal_agent.cli.lan_security import tls_context


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = json.dumps({"path": self.path, "host": self.headers.get("Host"),
                              "origin": self.headers.get("Origin"),
                              "client": self.headers.get("CF-Connecting-IP"),
                              "cookie": self.headers.get("Cookie"), "body": body.decode()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Set-Cookie", "__Host-steward_site=unified; Path=/; Secure; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply


def test_intranet_gateway_only_accepts_private_clients_and_same_origin(tmp_path):
    authority = "127.0.0.1:12345"
    origin = f"https://{authority}"
    certificate = tmp_path / "gateway.pem"
    context, _ = tls_context(ipaddress.IPv4Address("127.0.0.1"), certificate)
    client_context = ssl.create_default_context(cafile=str(certificate))
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    handler = intranet_handler(authority=authority, upstream_host="site.example.com",
                               upstream_port=upstream.server_port,
                               allowed_networks=(ipaddress.ip_network("127.0.0.0/8"),))
    gateway = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    gateway.socket = context.wrap_socket(gateway.socket, server_side=True)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (upstream, gateway)]
    for thread in threads:
        thread.start()

    def request(path, data=None, *, host=authority, request_origin=origin):
        conn = HTTPSConnection("127.0.0.1", gateway.server_port, context=client_context, timeout=10)
        headers = {"Host": host, "Cookie": "__Host-steward_site=unified"}
        if request_origin is not None:
            headers["Origin"] = request_origin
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
        status, headers, result = request("/")
        assert status == 200 and "__Host-steward_site=unified" in headers["Set-Cookie"]
        assert result["host"] == "site.example.com" and result["origin"] == "https://site.example.com"
        assert result["client"] == "127.0.0.1" and result["cookie"] == "__Host-steward_site=unified"
        status, _, result = request("/api/account/login", {"username": "test"})
        assert status == 200 and result["path"] == "/api/account/login" and result["body"] == '{"username": "test"}'
        assert request("/", host="wrong.example")[0] == 403
        assert request("/", request_origin="https://wrong.example")[0] == 403
        assert request("/api/account/login", {}, request_origin=None)[0] == 403
    finally:
        for server in (gateway, upstream):
            server.shutdown()
        for thread in threads:
            thread.join(timeout=5)

