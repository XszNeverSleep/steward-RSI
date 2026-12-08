"""Join the account console and the logged-in testbench under one HTTPS hostname.

This source only listens on loopback and is meant to sit behind a controlled HTTPS
proxy that preserves the public Host and sets X-Forwarded-Proto: https.
"""

from __future__ import annotations

import argparse
import http.client
import re
import ssl
from http import HTTPStatus as HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MAX_BODY = 12 * 1024 * 1024
ASSETS = {"/static/app.css", "/static/app.js", "/static/rsi.css", "/static/rsi.js",
          "/static/chat.css", "/static/chat.js", "/static/admin.css", "/static/admin.js",
          "/static/viewer-login.js"}
DETAIL_ROUTE = re.compile(r"/api/account/reviews/(r-[0-9a-f]{16})")
# Admin requests go to the viewer, which proxies them to the local testbench engine.
# /api/chat alone is the console's chat endpoint; only /api/chat/<...> is an engine route.
ADMIN_ROUTE = re.compile(
    r"/api/(?:status|datasets|compare|flow|versions|candidates|optimizer|state|conversations|"
    r"user-batches|admin|rsi|runs)(?:/[A-Za-z0-9_.%+-]+)*"
    r"|/api/chat/[A-Za-z0-9_.%+-]+(?:/[A-Za-z0-9_.%+-]+)*"
    r"|/media/[A-Za-z0-9_.%+-]+"
)
FORWARD = {"cookie", "content-type", "accept", "x-chat-session", "x-testbench",
           "cf-connecting-ip", "cf-ipcountry", "cf-ray", "user-agent"}
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailer", "transfer-encoding", "upgrade", "content-length"}


def viewer_path(path: str) -> str | None:
    if path in ("/testbench", "/testbench/"):
        return "/"
    if path in ASSETS or path in ("/api/viewer/me", "/__logout"):
        return path
    if DETAIL_ROUTE.fullmatch(path) or ADMIN_ROUTE.fullmatch(path):
        return path
    return None


def site_handler(*, hostname: str, console_authority: str, console_host: str = "127.0.0.1",
                 console_port: int, viewer_port: int):
    unverified = ssl._create_unverified_context()
    console_origin = f"https://{console_authority}"
    public_origin = f"https://{hostname}"

    class Site(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _reply(self, status: HTTP, body: bytes = b""):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _relay(self):
            if self.client_address[0] != "127.0.0.1" or self.headers.get_all("Host", []) != [hostname]:
                return self._reply(HTTP.FORBIDDEN)
            protocol = self.headers.get_all("X-Forwarded-Proto", [])
            if protocol != ["https"]:
                if self.command == "GET" and protocol == ["http"]:
                    self.send_response(HTTP.PERMANENT_REDIRECT)
                    self.send_header("Location", f"{public_origin}{self.path}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self._reply(HTTP.FORBIDDEN)
                return
            origins = self.headers.get_all("Origin", [])
            if (origins and origins != [public_origin]) or (self.command == "POST" and origins != [public_origin]):
                return self._reply(HTTP.FORBIDDEN)
            if self.command not in {"GET", "POST"}:
                return self._reply(HTTP.METHOD_NOT_ALLOWED)
            path = urlsplit(self.path).path
            length = 0
            if self.command == "POST":
                values = self.headers.get_all("Content-Length", [])
                if len(values) != 1 or not values[0].isdigit() or not 0 < int(values[0]) <= MAX_BODY:
                    return self._reply(HTTP.BAD_REQUEST)
                length = int(values[0])
            body = self.rfile.read(length) if length else None
            route = viewer_path(path)
            to_viewer = route is not None
            authority = hostname if to_viewer else console_authority
            headers = {"Host": authority, "Accept-Encoding": "identity",
                       "X-Forwarded-Proto": "https", "Origin": public_origin if to_viewer else console_origin}
            for name, value in self.headers.items():
                if name.lower() in FORWARD:
                    headers[name] = value
            if body is not None:
                headers["Content-Length"] = str(len(body))
            connection = (http.client.HTTPConnection("127.0.0.1", viewer_port, timeout=180) if to_viewer
                          else http.client.HTTPSConnection(console_host, console_port, timeout=180,
                                                           context=unverified))
            target = route if to_viewer and path in ("/testbench", "/testbench/") else self.path
            try:
                connection.request(self.command, target, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in HOP_BY_HOP | {"server", "date"}:
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)
            except (OSError, http.client.HTTPException):
                self._reply(HTTP.BAD_GATEWAY, "后端服务暂时不可用".encode())
            finally:
                connection.close()

        do_GET = _relay
        do_POST = _relay

    return Site


def main(argv=None):
    parser = argparse.ArgumentParser(description="把控制台与测试台合并为一个 HTTPS 网站")
    parser.add_argument("--public-host", required=True, help="公网 HTTPS 域名")
    parser.add_argument("--console-authority", required=True, help="现有个人控制台的 Host:Port")
    parser.add_argument("--console-host", default="127.0.0.1", help="控制台监听地址")
    parser.add_argument("--console-port", type=int, default=8886)
    parser.add_argument("--viewer-port", type=int, default=8895)
    parser.add_argument("--port", type=int, default=8897, help="统一网站源站端口，仅监听 127.0.0.1")
    args = parser.parse_args(argv)
    if len(args.public_host) > 253 or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", args.public_host):
        parser.error("--public-host 须为合法 HTTPS 域名，不含协议、路径及端口")
    if not 1024 <= args.port <= 65535 or not 1 <= args.console_port <= 65535 or not 1 <= args.viewer_port <= 65535:
        parser.error("端口须在有效范围内")
    handler = site_handler(hostname=args.public_host, console_authority=args.console_authority,
                           console_host=args.console_host, console_port=args.console_port,
                           viewer_port=args.viewer_port)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        print(f"统一网站源站已监听 127.0.0.1:{server.server_port}，预期地址 https://{args.public_host}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
