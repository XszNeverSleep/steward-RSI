"""HTTPS and request authentication for the opt-in LAN services."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
import secrets
import socket
import ssl
import stat
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

USERNAME = "steward"
PASSWORD_ENV = "STEWARD_LAN_PASSWORD"
MAX_BODY = 32 * 1024
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def lan_binding(host: str, subnet: str) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Network]:
    address = ipaddress.IPv4Address(host)
    network = ipaddress.IPv4Network(subnet, strict=True)
    if address not in network or not any(network.subnet_of(n) for n in PRIVATE_NETWORKS):
        raise ValueError("局域网地址必须位于指定的私有 IPv4 网段内")
    return address, network


CERT_DAYS = 3650  # trust the self-signed LAN certificate once, keep it across restarts


def _not_after(cert: x509.Certificate) -> datetime:
    value = getattr(cert, "not_valid_after_utc", None)
    return value if value is not None else cert.not_valid_after.replace(tzinfo=UTC)


def _reusable(cert_path: Path, key_path: Path, address: ipaddress.IPv4Address) -> bool:
    if cert_path.is_symlink() or key_path.is_symlink():
        raise ValueError("证书和私钥不能是符号链接")
    if not cert_path.is_file() or not key_path.is_file():
        return False
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (ValueError, x509.ExtensionNotFound):
        return False
    if _not_after(cert) <= datetime.now(UTC) + timedelta(days=1):
        return False
    if not any(isinstance(item, x509.IPAddress) and item.value == address for item in san):
        return False
    mode = stat.S_IMODE(key_path.stat().st_mode)
    if mode & 0o077:
        os.chmod(key_path, 0o600)
    return True


def _fingerprint(cert_path: Path) -> str:
    return x509.load_pem_x509_certificate(cert_path.read_bytes()).fingerprint(hashes.SHA256()).hex(":").upper()


def tls_context(address: ipaddress.IPv4Address, cert_path: Path,
                *, days: int = CERT_DAYS) -> tuple[ssl.SSLContext, str]:
    """Reuse the certificate/key pair already on disk so a trusted browser stays trusted.

    A fresh pair is only generated when nothing exists, the certificate is about to expire,
    or its SAN no longer covers this address.
    """
    cert_path = Path(cert_path)
    key_path = cert_path.with_name("key.pem")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if _reusable(cert_path, key_path, address):
        context.load_cert_chain(cert_path, key_path)
        return context, _fingerprint(cert_path)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Steward LAN {address}")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ))
    finally:
        os.close(fd)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    context.load_cert_chain(cert_path, key_path)
    return context, cert.fingerprint(hashes.SHA256()).hex(":").upper()


class LanTransport(ThreadingHTTPServer):
    def __init__(self, host, port, handler, *, network, context: ssl.SSLContext | None):
        self.network = network
        self.context = context
        self.scheme = "https" if context is not None else "http"
        super().__init__((str(host), port), handler)
        self.authority = f"{host}:{self.server_port}"

    def get_request(self):
        conn, addr = super().get_request()
        try:
            conn.settimeout(8)
            if self.context is None:
                return conn, addr
            return self.context.wrap_socket(conn, server_side=True, do_handshake_on_connect=False), addr
        except OSError:
            conn.close()
            raise

    def verify_request(self, request: socket.socket, client_address) -> bool:
        return ipaddress.IPv4Address(client_address[0]) in self.network


class LanServer(LanTransport):
    def __init__(self, host, port, handler, *, network, password: str, context: ssl.SSLContext):
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", password):
            raise ValueError(f"{PASSWORD_ENV} 必须是至少 24 个字符的随机口令")
        self.auth_digest = hashlib.sha256(base64.b64encode(f"{USERNAME}:{password}".encode())).digest()
        super().__init__(host, port, handler, network=network, context=context)


class LanRequestPolicy:
    """Verify HTTP framing, origin and Host before dispatching LAN requests."""

    server: LanTransport
    chat_body_limit = MAX_BODY

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        hosts = self.headers.get_all("Host", [])
        if hosts != [self.server.authority]:
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        request_path = r"/[A-Za-z0-9_./-]*(?:\?[A-Za-z0-9_=&.%-]*)?"
        if self.command not in {"GET", "POST"} or not re.fullmatch(request_path, self.path):
            self.send_error(HTTPStatus.NOT_FOUND)
            return False
        origins = self.headers.get_all("Origin", [])
        expected = [f"{self.server.scheme}://{self.server.authority}"]
        if (self.command == "POST" or origins) and origins != expected:
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        if self.command == "POST":
            limit = self.chat_body_limit if self.path == "/api/chat" else MAX_BODY
            digits = max(6, len(str(limit)))
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or not re.fullmatch(rf"[0-9]{{1,{digits}}}", lengths[0])
                    or "Transfer-Encoding" in self.headers):
                self.send_error(HTTPStatus.BAD_REQUEST)
                return False
            if not 0 < int(lengths[0]) <= limit:
                self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return False
            if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
                self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                return False
        return True

    def log_message(self, format, *args):
        return

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()


class LanRequest(LanRequestPolicy):
    server: LanServer

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        auth = self.headers.get_all("Authorization", [])
        scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
        if scheme.lower() == "basic" and secrets.compare_digest(
            hashlib.sha256(token.encode()).digest(), self.server.auth_digest
        ):
            return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="Steward LAN", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False
