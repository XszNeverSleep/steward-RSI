#!/usr/bin/env python3
"""Single domain entry for the three sites, matching the devcloud HTTPS gateway style.

The devcloud domain resolves to this machine and its gateway forwards to port 80.
All backends stay on loopback; only this entry is exposed. Path prefixes select
the site, and absolute asset/API URLs in responses are rewritten to stay under
the same origin.

/console/ 与 /testbench/ 需要登录（见 gateway_auth.py）；介绍页公开。
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway_auth as auth
import gateway_phone as phone

ROOT = Path(__file__).resolve().parent.parent
CERT_DIR = ROOT / "artifacts" / "devcloud"
CERT = CERT_DIR / "certificate.pem"
KEY = CERT_DIR / "key.pem"
CA_CERT = CERT_DIR / "ca.pem"
CA_KEY = CERT_DIR / "ca-key.pem"
# 对外域名与证书里的名字都可用环境变量覆盖，换环境（改名/迁移）后不用改代码：
#   PA_PUBLIC_DOMAIN   主域名（默认 steward-rsi.devcloud.woa.com）
#   PA_EXTRA_DOMAINS   额外域名，逗号分隔（默认保留旧环境名 finhe-any1.devcloud.woa.com）
DOMAIN = os.environ.get("PA_PUBLIC_DOMAIN", "").strip() or "steward-rsi.devcloud.woa.com"
EXTRA_DOMAINS = tuple(
    item.strip()
    for item in os.environ.get("PA_EXTRA_DOMAINS", "finhe-any1.devcloud.woa.com").split(",")
    if item.strip()
)
CERT_NAMES = tuple(dict.fromkeys((DOMAIN, *EXTRA_DOMAINS, "steward-RSI")))

ROUTES = {
    "console": ("127.0.0.1", 8766, ("api",)),
    "testbench": ("127.0.0.1", 8765, ("api", "static", "media")),
}
SITE = ("127.0.0.1", 8080)
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "content-length",
    "content-encoding", "server", "date",
}
SKIP = HOP_BY_HOP | {
    "host", "origin", "accept-encoding", "x-testbench", "x-forwarded-for", "cookie", "x-steward-user",
    "x-steward-account", "x-steward-device",
}
REWRITABLE = ("text/html", "javascript", "text/css", "application/json")


def local_addresses() -> list[ipaddress.IPv4Address]:
    """本机非回环 IPv4：换环境后 IP 会变，证书要跟着变。"""
    found: set[ipaddress.IPv4Address] = set()
    try:
        for addr in socket.gethostbyname_ex(socket.gethostname())[2]:
            ip = ipaddress.IPv4Address(addr)
            if not ip.is_loopback:
                found.add(ip)
    except OSError:
        pass
    return sorted(found)


def _write_key(path: Path, key) -> None:
    from cryptography.hazmat.primitives import serialization

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
    path.chmod(0o600)


def ensure_ca():
    """本机根证书：手机/电脑装一次并信任后，网关证书（含快捷指令上传）不再报不安全。"""
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    if CA_CERT.is_file() and CA_KEY.is_file():
        cert = x509.load_pem_x509_certificate(CA_CERT.read_bytes())
        if cert.not_valid_after_utc - datetime.now(UTC) > timedelta(days=60):
            key = serialization.load_pem_private_key(CA_KEY.read_bytes(), password=None)
            return cert, key
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "steward-RSI Local Root CA"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "steward-RSI"),
    ])
    now = datetime.now(UTC)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=5 * 365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(ski, critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_key(CA_KEY, key)
    CA_CERT.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key


def _certificate_current(names: tuple[str, ...], addresses: list[ipaddress.IPv4Address], ca) -> bool:
    """已有证书由当前根证书签发、覆盖所有域名/IP，且 30 天内不过期，才继续沿用。"""
    if not (CERT.is_file() and KEY.is_file()):
        return False
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.exceptions import InvalidSignature

    try:
        cert = x509.load_pem_x509_certificates(CERT.read_bytes())[0]
        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (ValueError, IndexError, x509.ExtensionNotFound):
        return False
    try:
        cert.verify_directly_issued_by(ca)
    except (ValueError, TypeError, InvalidSignature):
        return False
    has_names = set(names) <= set(sans.get_values_for_type(x509.DNSName))
    has_ips = set(addresses) <= set(sans.get_values_for_type(x509.IPAddress))
    fresh = cert.not_valid_after_utc - datetime.now(UTC) > timedelta(days=30)
    return has_names and has_ips and fresh


def ensure_certificate() -> None:
    addresses = local_addresses()
    ca_cert, ca_key = ensure_ca()
    if _certificate_current(CERT_NAMES, addresses, ca_cert):
        return
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, DOMAIN)])
    now = datetime.now(UTC)
    # iOS 要求：有 SAN、带 serverAuth、有效期不超过 825 天。
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName([
                *(x509.DNSName(item) for item in CERT_NAMES),
                *(x509.IPAddress(ip) for ip in addresses),
            ]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_key(KEY, key)
    CERT.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(serialization.Encoding.PEM)
    )


class Gateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _route(self, path: str):
        for prefix, (host, port, kinds) in ROUTES.items():
            if path == f"/{prefix}" or path.startswith(f"/{prefix}/"):
                upstream_path = path[len(prefix) + 1:] or "/"
                return prefix, (host, port), upstream_path, kinds
        return None, SITE, path, ()

    def _relay(self):
        path = urlsplit(self.path).path
        if auth.handles(path):
            auth.dispatch(self)
            return
        if phone.handles(path):
            phone.dispatch(self)
            return
        prefix, (host, port), upstream_path, kinds = self._route(self.path)
        account = token = None
        if prefix in auth.PROTECTED:
            account, token = auth.session_of(self)
            if account is None:
                auth.require_login(self, path)
                return
            if prefix == "testbench" and not auth.may_use_testbench(account):
                auth.forbidden(self, account, token)
                return
        # Console's own account menu: answer the name / logout locally so the backend
        # (which has no gateway session token) never sees them.
        route_path = upstream_path.split("?", 1)[0]
        if prefix == "console" and route_path in ("/api/account/me", "/api/account/logout"):
            if route_path == "/api/account/me" and self.command in ("GET", "HEAD"):
                auth.account_me(self)
            elif route_path == "/api/account/logout" and self.command == "POST":
                auth.account_logout(self)
            else:
                auth.send_json(self, 405, {"error": "method not allowed"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            self.send_error(400)
            return
        body = self.rfile.read(length) if length else None
        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() not in SKIP
        }
        headers["Host"] = f"{host}:{port}"
        headers["Accept-Encoding"] = "identity"
        headers["X-Forwarded-For"] = self.client_address[0]
        cookie = auth.upstream_cookie(self)
        if cookie:
            headers["Cookie"] = cookie
        if account is not None:
            headers["X-Steward-User"] = quote(account.username)
            headers["X-Steward-Account"] = account.id
        if prefix == "testbench":
            headers["Origin"] = f"http://{host}:{port}"
            if self.command == "POST":
                headers["X-Testbench"] = "1"
        if body is not None:
            headers["Content-Length"] = str(len(body))

        connection = http.client.HTTPConnection(host, port, timeout=180)
        try:
            connection.request(self.command, upstream_path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            content_type = response.getheader("Content-Type", "").lower()
            if prefix and kinds and any(kind in content_type for kind in REWRITABLE):
                allowed = "|".join(kinds)
                pattern = re.compile(r'(["\'`(])/(' + allowed + r')/')
                data = pattern.sub(
                    lambda m: f"{m.group(1)}/{prefix}/{m.group(2)}/",
                    data.decode("utf-8", "replace"),
                ).encode("utf-8")
            badged = account is not None and response.status == 200 and "text/html" in content_type
            if badged:
                data = auth.inject_badge(data, account, token)
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() in HOP_BY_HOP:
                    continue
                if badged and name.lower() in ("cache-control", "etag", "last-modified"):
                    continue
                if name.lower() == "location" and prefix and value.startswith("/"):
                    value = f"/{prefix}{value}"
                self.send_header(name, value)
            if badged:
                self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data and self.command != "HEAD":
                self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.send_error(502, "Upstream unavailable")
        finally:
            connection.close()

    do_GET = _relay
    do_HEAD = _relay
    do_POST = _relay


def serve(port: int, tls: bool) -> None:
    server = ThreadingHTTPServer(("0.0.0.0", port), Gateway)
    if tls:
        ensure_certificate()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERT, KEY)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    print(f"devcloud entry: {'https' if tls else 'http'}://{DOMAIN}"
          f"{'' if port in (80, 443) else ':' + str(port)}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    threading.Thread(target=serve, args=(80, False), daemon=True).start()
    serve(443, True)
