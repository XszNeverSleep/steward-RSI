"""The Console's own account menu (name + logout) is answered by the gateway.

The Console backend has no gateway session token, so `/api/account/me` and
`/api/account/logout` under `/console/` are handled in `scripts/gateway_auth.py`.
"""

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]


def _load_gateway_auth(tmp_path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "gateway_auth.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.DB = tmp_path / "accounts.sqlite3"
    return module


class _Handler:
    """Just enough of BaseHTTPRequestHandler for gateway_auth's response helpers."""

    def __init__(self, headers, *, command="GET"):
        self.headers = headers
        self.command = command
        self.client_address = ("127.0.0.1", 0)
        self.connection = SimpleNamespace()
        self.wfile = io.BytesIO()
        self.status = None
        self.sent: list[tuple[str, str]] = []

    @property
    def body(self) -> bytes:
        return self.wfile.getvalue()

    def send_response(self, status, *_):
        self.status = status

    def send_header(self, name, value):
        self.sent.append((name, value))

    def end_headers(self):
        pass

    def header(self, name):
        return next((value for key, value in self.sent if key.lower() == name.lower()), None)


def _login(gateway_auth, username="tester"):
    gateway_auth.accounts().register(username, "password123")
    account = gateway_auth.accounts().authenticate(username, "password123")
    return gateway_auth.accounts().issue_session(account)


def test_me_returns_the_logged_in_username(tmp_path):
    gateway_auth = _load_gateway_auth(tmp_path, "gateway_auth_me")
    token = _login(gateway_auth)
    handler = _Handler({"Cookie": f"{gateway_auth.COOKIE}={token}", "Accept": "application/json"})
    gateway_auth.account_me(handler)
    assert handler.status == 200
    assert json.loads(handler.body) == {"username": "tester", "admin": False}


def test_logout_revokes_the_session_and_clears_the_cookie(tmp_path):
    gateway_auth = _load_gateway_auth(tmp_path, "gateway_auth_logout")
    token = _login(gateway_auth)
    handler = _Handler(
        {"Cookie": f"{gateway_auth.COOKIE}={token}", "Host": "example.test", "Origin": "https://example.test"},
        command="POST",
    )
    gateway_auth.account_logout(handler)
    assert handler.status == 200
    assert json.loads(handler.body) == {"ok": True}
    assert gateway_auth.accounts().session(token) is None
    assert "Max-Age=0" in (handler.header("Set-Cookie") or "")


def test_logout_rejects_a_foreign_origin(tmp_path):
    gateway_auth = _load_gateway_auth(tmp_path, "gateway_auth_origin")
    token = _login(gateway_auth)
    handler = _Handler(
        {"Cookie": f"{gateway_auth.COOKIE}={token}", "Host": "example.test", "Origin": "https://evil.test"},
        command="POST",
    )
    gateway_auth.account_logout(handler)
    assert handler.status == 403


def test_console_header_offers_the_gateway_account_menu():
    html = (ROOT / "src/personal_agent/cli/console/static/index.html").read_text(encoding="utf-8")
    assert 'id="gwAccount"' in html and 'id="gwLogoutBtn"' in html
    assert 'fetch("/api/account/me"' in html
    assert 'fetch("/api/account/logout", { method: "POST"' in html
