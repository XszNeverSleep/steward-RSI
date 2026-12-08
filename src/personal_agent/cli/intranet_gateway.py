"""Expose the unified website to the corporate intranet without publishing it.

The gateway terminates HTTPS on the private network, admits RFC 1918 clients,
and relays to the loopback unified-site origin with a fixed upstream authority.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import re
from http import HTTPStatus as HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from personal_agent.cli.lan_security import tls_context

MAX_BODY = 12 * 1024 * 1024
PRIVATE = (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12"),
           ipaddress.ip_network("192.168.0.0/16"))
FORWARD = {"cookie", "content-type", "accept", "x-chat-session", "x-testbench", "user-agent"}
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailer", "transfer-encoding", "upgrade", "content-length",
              "server", "date"}


def intranet_handler(*, authority: str, upstream_host: str, upstream_port: int,
                     allowed_networks: tuple[ipaddress.IPv4Network, ...]):
    upstream_origin = f"https://{upstream_host}"
    expected_origin = f"https://{authority}"

    class Gateway(BaseHTTPRequestHandler):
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
            try:
                client = ipaddress.IPv4Address(self.client_address[0])
            except ValueError:
                return self._reply(HTTP.FORBIDDEN)
            if not any(client in network for network in allowed_networks):
                return self._reply(HTTP.FORBIDDEN)
            if self.headers.get_all("Host", []) != [authority]:
                return self._reply(HTTP.FORBIDDEN)
            origins = self.headers.get_all("Origin", [])
            if (origins and origins != [expected_origin]) or (self.command == "POST" and origins != [expected_origin]):
                return self._reply(HTTP.FORBIDDEN)
            if self.command not in {"GET", "POST"}:
                return self._reply(HTTP.METHOD_NOT_ALLOWED)
            body = None
            if self.command == "POST":
                values = self.headers.get_all("Content-Length", [])
                if len(values) != 1 or not values[0].isdigit() or not 0 < int(values[0]) <= MAX_BODY:
                    return self._reply(HTTP.BAD_REQUEST)
                body = self.rfile.read(int(values[0]))
            headers = {"Host": upstream_host, "Origin": upstream_origin,
                       "X-Forwarded-Proto": "https", "CF-Connecting-IP": str(client),
                       "Accept-Encoding": "identity"}
            for name, value in self.headers.items():
                if name.lower() in FORWARD:
                    headers[name] = value
            if body is not None:
                headers["Content-Length"] = str(len(body))
            connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=180)
            try:
                connection.request(self.command, self.path, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in HOP_BY_HOP:
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)
            except (OSError, http.client.HTTPException):
                self._reply(HTTP.BAD_GATEWAY, "网站源站暂时不可用".encode())
            finally:
                connection.close()

        do_GET = _relay
        do_POST = _relay

    return Gateway


def main(argv=None):
    parser = argparse.ArgumentParser(description="把统一网站开放给公司内网 HTTPS 访问")
    parser.add_argument("--host", default="0.0.0.0", help="内网监听地址，默认所有接口")
    parser.add_argument("--port", type=int, default=8898)
    parser.add_argument("--authority", required=True, help="内网访问使用的 Host:Port")
    parser.add_argument("--cert-address", default="10.2.39.116", help="现有证书覆盖的 IP")
    parser.add_argument("--cert", default="artifacts/personal-console/certificate.pem")
    parser.add_argument("--upstream-host", required=True, help="统一网站源站使用的公网 Host")
    parser.add_argument("--upstream-port", type=int, default=8897)
    parser.add_argument("--allow-subnet", action="append", default=[],
                        help="额外允许的内网网段，可重复指定")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9.]+:[0-9]{4,5}", args.authority):
        parser.error("--authority 须为 Host:Port")
    if not 1024 <= args.port <= 65535 or not 1 <= args.upstream_port <= 65535:
        parser.error("端口须在有效范围内")
    try:
        extra = tuple(ipaddress.ip_network(value) for value in args.allow_subnet)
    except ValueError as exc:
        parser.error(f"网段无效：{exc}")
    if any(not any(item.subnet_of(private) for private in PRIVATE) for item in extra):
        parser.error("额外网段必须是私有 IPv4 网段")
    networks = PRIVATE + extra
    cert = Path(args.cert)
    context, _ = tls_context(ipaddress.IPv4Address(args.cert_address), cert)
    handler = intranet_handler(authority=args.authority, upstream_host=args.upstream_host,
                               upstream_port=args.upstream_port, allowed_networks=networks)
    with ThreadingHTTPServer((args.host, args.port), handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        print(f"公司内网网站：https://{args.authority}/", flush=True)
        print("允许网段：" + "、".join(str(network) for network in networks), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
