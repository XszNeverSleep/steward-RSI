#!/usr/bin/env python3
"""网关层账号登录：Console 与 Testbench 只对已登录账号开放，介绍页保持公开。

账号库沿用 `artifacts/personal-console/accounts.sqlite3`（scrypt 加盐哈希，会话 12 小时，
库里只存会话 token 的哈希）。网关在 80/443 上提供：

    GET  /login                 登录 / 注册页（?mode=register 切到注册）
    POST /auth/login            登录，成功后 303 回到 next
    POST /auth/register         自助注册（PA_AUTH_REGISTER=0 关闭）
    POST /auth/logout           退出（需 csrf）
    GET  /admin/                账号管理（仅管理员）
    POST /admin/                新建 / 重置密码 / 设管理员 / 删除（需 csrf + 同源）

环境变量：
    PA_AUTH_REGISTER   1（默认）开放自助注册；0 只能由管理员开通
    PA_TESTBENCH_ROLE  admin（默认）Testbench 仅管理员；any 所有登录账号
    PA_ACCOUNTS_DB     账号库路径

命令行（在仓库根目录）：
    .venv/bin/python scripts/gateway_auth.py list
    .venv/bin/python scripts/gateway_auth.py add 名字 [--admin]
    .venv/bin/python scripts/gateway_auth.py passwd 名字
    .venv/bin/python scripts/gateway_auth.py admin|unadmin|remove 名字
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import ssl
import sys
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from personal_agent.cli.accounts import Account, Accounts

DB = Path(os.environ.get("PA_ACCOUNTS_DB") or ROOT / "artifacts" / "personal-console" / "accounts.sqlite3")
COOKIE = "steward_gw"
SESSION_SECONDS = 12 * 60 * 60
REGISTER_OPEN = os.environ.get("PA_AUTH_REGISTER", "1").strip() != "0"
TESTBENCH_ROLE = os.environ.get("PA_TESTBENCH_ROLE", "admin").strip().lower()
MIN_PASSWORD = 8
MAX_FORM = 8192
PROTECTED = ("console", "testbench")

_COOKIE_RE = re.compile(r"(?:^|;)\s*" + COOKIE + r"=([A-Za-z0-9_-]{43})\s*(?:;|$)")
_accounts: Accounts | None = None
_accounts_lock = threading.Lock()


def accounts() -> Accounts:
    global _accounts
    with _accounts_lock:
        if _accounts is None:
            _accounts = Accounts(DB, session_scope="gateway")
        return _accounts


class Window:
    """滑动窗口限流：key 在 seconds 内最多 limit 次。"""

    def __init__(self, limit: int, seconds: float) -> None:
        self.limit, self.seconds = limit, seconds
        self.hits: dict[object, deque[float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: object) -> bool:
        now = time.monotonic()
        with self.lock:
            if len(self.hits) > 20000:
                self.hits = {k: q for k, q in self.hits.items() if q and now - q[-1] < self.seconds}
            q = self.hits.setdefault(key, deque())
            while q and now - q[0] > self.seconds:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def full(self, key: object) -> bool:
        """只查询不计数：key 是否已经用满额度。"""
        now = time.monotonic()
        with self.lock:
            q = self.hits.get(key)
            return bool(q) and len([t for t in q if now - t <= self.seconds]) >= self.limit


_login_ip = Window(60, 300)
_login_user = Window(10, 300)
_register_ip = Window(5, 3600)
_scrypt = threading.BoundedSemaphore(2)


# ---------------------------------------------------------------- 会话与校验

def session_of(h) -> tuple[Account | None, str | None]:
    m = _COOKIE_RE.search(h.headers.get("Cookie", "") or "")
    if not m:
        return None, None
    token = m.group(1)
    account = accounts().session(token)
    return (account, token) if account else (None, None)


def upstream_cookie(h) -> str:
    """转发给后端时去掉网关自己的会话 cookie。"""
    parts = [p.strip() for p in (h.headers.get("Cookie", "") or "").split(";")]
    return "; ".join(p for p in parts if p and not p.startswith(COOKIE + "="))


def csrf_of(token: str) -> str:
    return hashlib.sha256(b"steward-gw-csrf\0" + token.encode("ascii")).hexdigest()[:32]


def may_use_testbench(account: Account) -> bool:
    return TESTBENCH_ROLE == "any" or account.admin


def _https(h) -> bool:
    return isinstance(h.connection, ssl.SSLSocket) or h.headers.get("X-Forwarded-Proto", "").lower() == "https"


def _same_origin(h, *, required: bool) -> bool:
    host = (h.headers.get("Host") or "").strip().lower()
    source = h.headers.get("Origin")
    if not source or source == "null":
        source = h.headers.get("Referer")
    if not source:
        return not required
    return bool(host) and urlsplit(source).netloc.lower() == host


def safe_next(value: str | None) -> str:
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/console/"
    if any(ord(c) < 0x20 for c in value):
        return "/console/"
    path = urlsplit(value).path
    for prefix in (*PROTECTED, "admin", "devices"):
        if path == f"/{prefix}" or path.startswith(f"/{prefix}/"):
            return value
    return "/console/"


def _read_form(h) -> dict[str, str] | None:
    try:
        length = int(h.headers.get("Content-Length", "0") or 0)
    except ValueError:
        return None
    if length < 0 or length > MAX_FORM:
        return None
    raw = h.rfile.read(length).decode("utf-8", "replace") if length else ""
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}


def _client_ip(h) -> str:
    return h.client_address[0]


# ---------------------------------------------------------------- 响应

SECURITY_HEADERS = (
    ("Content-Security-Policy", (
        "default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    )),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
)


def _send(h, status: int, body: bytes, ctype: str, extra=(), *, page: bool = True) -> None:
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    if page:
        for name, value in SECURITY_HEADERS:
            h.send_header(name, value)
    for name, value in extra:
        h.send_header(name, value)
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(body)


def _redirect(h, location: str, cookies=()) -> None:
    _send(h, 303, b"", "text/plain; charset=utf-8",
          [("Location", location), *(("Set-Cookie", c) for c in cookies)])


def _cookie(h, token: str) -> str:
    secure = "; Secure" if _https(h) else ""
    return f"{COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Lax{secure}"


def _clear_cookie(h) -> str:
    secure = "; Secure" if _https(h) else ""
    return f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}"


def _login_url(next_url: str, code: str = "", mode: str = "") -> str:
    q = {"next": next_url}
    if code:
        q["e"] = code
    if mode:
        q["mode"] = mode
    return "/login?" + urlencode(q)


def require_login(h, path: str) -> None:
    """未登录访问受保护路径：页面跳登录，接口返回 401。"""
    accept = h.headers.get("Accept", "") or ""
    if h.command in ("GET", "HEAD") and ("text/html" in accept or path.endswith("/")):
        _redirect(h, _login_url(safe_next(path)))
        return
    body = json.dumps({"error": "请先登录", "login": "/login"}, ensure_ascii=False).encode()
    _send(h, 401, body, "application/json; charset=utf-8", page=False)


def send_json(h, status: int, payload: dict, extra=()) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode()
    _send(h, status, body, "application/json; charset=utf-8", extra, page=False)


def account_me(h) -> None:
    """The logged-in account, for the Console header's name + logout control."""
    account, _ = session_of(h)
    if account is None:
        send_json(h, 401, {"error": "请先登录", "login": "/login"})
        return
    send_json(h, 200, {"username": account.username, "admin": account.admin})


def account_logout(h) -> None:
    """Log out from the Console itself (JSON, same-origin); clears the gateway cookie."""
    _, token = session_of(h)
    if token is None:
        send_json(h, 401, {"error": "请先登录", "login": "/login"})
        return
    if not _same_origin(h, required=True):
        send_json(h, 403, {"error": "请求来源校验失败，请刷新页面后重试"})
        return
    accounts().revoke(token)
    send_json(h, 200, {"ok": True}, [("Set-Cookie", _clear_cookie(h))])


def forbidden(h, account: Account, token: str) -> None:
    inner = f"""
<div class="card">
  <h1>需要管理员权限</h1>
  <p class="sub">Testbench 可以审定对话、发布或回滚线上版本，目前只对管理员开放。
  当前账号 <b>{html.escape(account.username)}</b> 是普通成员，可以继续使用 Console；需要权限请联系管理员。</p>
  <div class="row">
    <a class="btn" href="/console/">打开 Console</a>
    {_logout_form(token, "换个账号登录", "btn ghost")}
  </div>
</div>"""
    _send(h, 403, _page("需要管理员权限", inner), "text/html; charset=utf-8")


# ---------------------------------------------------------------- 页面

CSS = """
:root{--bg:#f5f8fc;--card:#fff;--fg:#16202e;--fg2:#4b5a6e;--fg3:#8794a0;--indigo:#2f5fa8;--indigo2:#5c86c8;
--line:rgba(22,32,46,.14);--line2:rgba(22,32,46,.08);--err:#b3412f;--ok:#1f8a7a;
--sans:"PingFang SC","Hiragino Sans GB","Noto Sans CJK SC","Microsoft YaHei",system-ui,sans-serif;
--serif:"Songti SC","Noto Serif CJK SC","Noto Serif SC",Georgia,serif}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%}
body{font:15px/1.6 var(--sans);color:var(--fg);background:
radial-gradient(900px 500px at 12% -10%,#e3ecfa 0,transparent 60%),
radial-gradient(800px 480px at 100% 0,#ece9fb 0,transparent 55%),var(--bg)}
a{color:var(--indigo);text-decoration:none}a:hover{text-decoration:underline}
main{width:min(440px,calc(100% - 40px));margin:0 auto;padding:9vh 0 48px}
main.wide{width:min(980px,calc(100% - 40px));padding-top:48px}
.brand{display:inline-flex;align-items:center;gap:10px;font:700 19px/1 var(--serif);color:var(--fg);letter-spacing:.04em;margin-bottom:22px}
.brand:hover{text-decoration:none}
.sigil{display:grid;place-items:center;width:34px;height:34px;border-radius:50%;border:1.5px solid var(--indigo);
color:var(--indigo);font:700 15px/1 var(--serif)}
.card{background:var(--card);border:1px solid var(--line2);border-radius:16px;padding:30px 30px 26px;
box-shadow:0 34px 70px -40px rgba(24,44,74,.45),0 4px 12px -6px rgba(24,44,74,.1)}
.card+.card{margin-top:20px}
h1{font:700 24px/1.3 var(--serif);margin:0 0 6px}
h2{font:700 17px/1.3 var(--serif);margin:0 0 14px}
.sub{color:var(--fg2);margin:0 0 20px;font-size:14px}
label{display:block;font-size:13px;color:var(--fg2);margin:0 0 14px}
input[type=text],input[type=password],input:not([type]){display:block;width:100%;margin-top:6px;padding:11px 13px;
font:15px var(--sans);color:var(--fg);background:#fbfcfe;border:1px solid var(--line);border-radius:10px;outline:none}
input:focus{border-color:var(--indigo2);box-shadow:0 0 0 3px rgba(92,134,200,.18);background:#fff}
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:11px 18px;border:0;border-radius:10px;
font:600 15px var(--sans);color:#fff;background:linear-gradient(180deg,#3a6cb8,#2f5fa8);cursor:pointer}
button:hover,.btn:hover{filter:brightness(1.06);text-decoration:none}
button.block{width:100%;margin-top:6px}
.ghost{background:#fff;color:var(--indigo);border:1px solid var(--line)}
.danger{background:#fff;color:var(--err);border:1px solid rgba(179,65,47,.35)}
.small{padding:6px 11px;font-size:13px;border-radius:8px}
.alt{margin:18px 0 0;font-size:14px;color:var(--fg2);text-align:center}
.foot{margin:18px 4px 0;font-size:12.5px;color:var(--fg3);text-align:center}
.note{padding:10px 13px;border-radius:10px;font-size:14px;margin:0 0 18px}
.note.err{background:#fbefec;color:var(--err)}.note.ok{background:#e6f4f1;color:var(--ok)}
.hint{font-size:12.5px;color:var(--fg3);margin:-6px 0 14px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.row form{margin:0}
.top{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:22px}
.top .brand{margin:0}
.top .me{display:flex;align-items:center;gap:12px;font-size:14px;color:var(--fg2)}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;font-weight:600;color:var(--fg3);font-size:12.5px;padding:0 10px 10px;border-bottom:1px solid var(--line2)}
td{padding:12px 10px;border-bottom:1px solid var(--line2);vertical-align:middle}
tr:last-child td{border-bottom:0}
td.name{font-weight:600}
.tag{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;background:#eef1f7;color:var(--fg2)}
.tag.admin{background:#e7eefb;color:var(--indigo)}
.acts{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.acts form{display:flex;gap:6px;align-items:center;margin:0}
.acts input[type=password]{width:150px;margin:0;padding:6px 10px;font-size:13px;border-radius:8px}
.chk input{margin:0}
.chk{display:inline-flex;align-items:center;gap:5px;margin:0;font-size:12.5px;color:var(--fg3)}
.create{display:grid;grid-template-columns:1fr 1fr auto auto;gap:12px;align-items:end}
.create label{margin:0}
.meta{display:flex;flex-wrap:wrap;gap:8px 22px;font-size:13px;color:var(--fg2);margin-top:4px}
.meta b{color:var(--fg)}
code,.mono{font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
code{background:#f1f4f9;padding:1px 6px;border-radius:6px;word-break:break-all}
.token{display:block;margin:8px 0 6px;padding:12px 14px;border-radius:10px;background:#f1f4f9;border:1px dashed var(--line);
word-break:break-all;user-select:all;-webkit-user-select:all;font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
ol.steps{margin:0;padding-left:20px;color:var(--fg2);font-size:14px}ol.steps li{margin:7px 0}
ol.steps b{color:var(--fg)}
pre.mono{margin:8px 0 0;padding:12px 14px;border-radius:10px;background:#f1f4f9;white-space:pre-wrap;word-break:break-all;color:var(--fg)}
.muted{color:var(--fg3);font-size:13px}
@media (max-width:720px){.create{grid-template-columns:1fr}.acts input[type=password]{width:120px}table{font-size:13px}}
"""

BADGE_CSS = """
.sw-acct{position:fixed;right:16px;bottom:16px;z-index:2147483000;margin:0;
font:13px/1.3 "PingFang SC","Noto Sans CJK SC","Microsoft YaHei",system-ui,sans-serif;color:#4b5a6e}
.sw-acct summary{list-style:none;display:grid;place-items:center;width:36px;height:36px;border-radius:50%;cursor:pointer;
background:linear-gradient(180deg,#3a6cb8,#2f5fa8);color:#fff;font-weight:700;font-size:14px;
box-shadow:0 8px 22px -10px rgba(24,44,74,.6),0 0 0 3px rgba(255,255,255,.9);user-select:none}
.sw-acct summary::-webkit-details-marker{display:none}
.sw-acct summary:focus-visible{outline:2px solid #5c86c8;outline-offset:3px}
.sw-acct .sw-pop{position:absolute;right:0;bottom:46px;min-width:190px;padding:12px;border-radius:12px;background:#fff;
border:1px solid rgba(22,32,46,.12);box-shadow:0 18px 40px -18px rgba(24,44,74,.5)}
.sw-acct .sw-lbl{display:block;font-size:11.5px;color:#8794a0;margin-bottom:2px}
.sw-acct .sw-who{display:block;font-weight:700;font-size:14px;color:#16202e;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:220px}
.sw-acct .sw-role{display:inline-block;margin-top:6px;padding:1px 8px;border-radius:999px;background:#eef1f7;font-size:11.5px}
.sw-acct .sw-role.admin{background:#e7eefb;color:#2f5fa8}
.sw-acct .sw-act{display:flex;gap:8px;margin-top:12px;padding-top:10px;border-top:1px solid rgba(22,32,46,.08)}
.sw-acct .sw-act form{margin:0}
.sw-acct a,.sw-acct button{all:unset;cursor:pointer;padding:5px 11px;border-radius:8px;background:#eef3fb;color:#2f5fa8;font-weight:600;font-size:12.5px}
.sw-acct a:hover,.sw-acct button:hover{background:#e1eaf8}
@media print{.sw-acct{display:none}}
"""

NOTICES = {
    "bad": ("err", "账号或密码不对。"),
    "limit": ("err", "尝试次数过多，请 5 分钟后再试。"),
    "busy": ("err", "登录请求较多，请稍后再试。"),
    "reg": ("err", "注册失败：账号已存在，或格式不符合要求。"),
    "mismatch": ("err", "两次输入的密码不一致。"),
    "short": ("err", f"密码至少 {MIN_PASSWORD} 位。"),
    "closed": ("err", "当前不开放自助注册，请联系管理员开通账号。"),
    "origin": ("err", "请求来源校验失败，请刷新页面后重试。"),
    "out": ("ok", "已退出登录。"),
}

ADMIN_NOTICES = {
    "created": ("ok", "账号已创建。"),
    "create_fail": ("err", "创建失败：账号已存在，或格式不符合要求。"),
    "passwd": ("ok", "密码已重置，该账号在所有设备上都需重新登录。"),
    "role": ("ok", "角色已更新。"),
    "removed": ("ok", "账号已删除。"),
    "self": ("err", "不能取消自己的管理员身份或删除自己。"),
    "notfound": ("err", "找不到该账号。"),
    "short": ("err", f"密码至少 {MIN_PASSWORD} 位。"),
    "csrf": ("err", "页面已过期，请刷新后重试。"),
    "confirm": ("err", "删除前请勾选「确认」。"),
}


def _page(title: str, inner: str, *, wide: bool = False, brand: bool = True) -> bytes:
    head = '<a class="brand" href="/"><span class="sigil">管</span>steward-RSI</a>' if brand else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · steward-RSI</title>
<link rel="icon" href="data:,">
<link rel="stylesheet" href="/auth/style.css">
</head><body><main class="{'wide' if wide else ''}">{head}{inner}</main></body></html>""".encode()


def _notice(table: dict, code: str | None) -> str:
    if not code or code not in table:
        return ""
    kind, text = table[code]
    return f'<p class="note {kind}">{html.escape(text)}</p>'


def _logout_form(token: str, label: str = "退出", cls: str = "btn ghost") -> str:
    return (f'<form method="post" action="/auth/logout"><input type="hidden" name="csrf" value="{csrf_of(token)}">'
            f'<button class="{cls}" type="submit">{html.escape(label)}</button></form>')


def login_page(h, query: dict[str, str]) -> None:
    nxt = safe_next(query.get("next"))
    register = query.get("mode") == "register" and REGISTER_OPEN
    esc_next = html.escape(nxt, quote=True)
    notice = _notice(NOTICES, query.get("e"))
    if register:
        inner = f"""
<div class="card">
  <h1>注册账号</h1>
  <p class="sub">注册后即可使用 Console；Testbench 需管理员授权。</p>
  {notice}
  <form method="post" action="/auth/register">
    <input type="hidden" name="next" value="{esc_next}">
    <label>账号<input name="username" autocomplete="username" required maxlength="64" autofocus></label>
    <p class="hint">建议用企业微信英文名；字母、数字或中文开头，可含 . - _</p>
    <label>密码<input type="password" name="password" autocomplete="new-password" required minlength="{MIN_PASSWORD}" maxlength="256"></label>
    <label>再输一次<input type="password" name="password2" autocomplete="new-password" required minlength="{MIN_PASSWORD}" maxlength="256"></label>
    <button class="block" type="submit">注册并登录</button>
  </form>
  <p class="alt">已有账号？<a href="{html.escape(_login_url(nxt), quote=True)}">直接登录</a></p>
</div>"""
    else:
        alt = (f'<p class="alt">还没有账号？<a href="{html.escape(_login_url(nxt, mode="register"), quote=True)}">注册一个</a></p>'
               if REGISTER_OPEN else '<p class="alt">没有账号请联系管理员开通。</p>')
        target = "Testbench" if nxt.startswith("/testbench") else ("账号管理" if nxt.startswith("/admin") else "Console")
        inner = f"""
<div class="card">
  <h1>登录</h1>
  <p class="sub">登录后进入 {target}。Console 与 Testbench 使用同一个账号。</p>
  {notice}
  <form method="post" action="/auth/login">
    <input type="hidden" name="next" value="{esc_next}">
    <label>账号<input name="username" autocomplete="username" required maxlength="64" autofocus></label>
    <label>密码<input type="password" name="password" autocomplete="current-password" required maxlength="256"></label>
    <button class="block" type="submit">登录</button>
  </form>
  {alt}
</div>"""
    inner += '<p class="foot">账号由管理员统一管理；忘记密码请联系管理员重置。</p>'
    _send(h, 200, _page("登录" if not register else "注册", inner), "text/html; charset=utf-8")


def admin_page(h, account: Account, token: str, query: dict[str, str]) -> None:
    csrf = csrf_of(token)
    rows = []
    for item, live in accounts().list_accounts():
        name = html.escape(item.username)
        is_self = item.id == account.id
        role = '<span class="tag admin">管理员</span>' if item.admin else '<span class="tag">成员</span>'
        hidden = f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="username" value="{html.escape(item.username, quote=True)}">'
        toggle = "" if is_self else (
            f'<form method="post" action="/admin/">{hidden}<input type="hidden" name="action" value="{"unadmin" if item.admin else "admin"}">'
            f'<button class="small ghost" type="submit">{"取消管理员" if item.admin else "设为管理员"}</button></form>')
        passwd = (f'<form method="post" action="/admin/">{hidden}<input type="hidden" name="action" value="passwd">'
                  f'<input type="password" name="password" placeholder="新密码" autocomplete="new-password" required minlength="{MIN_PASSWORD}" maxlength="256">'
                  f'<button class="small ghost" type="submit">重置密码</button></form>')
        remove = "" if is_self else (
            f'<form method="post" action="/admin/">{hidden}<input type="hidden" name="action" value="remove">'
            f'<label class="chk"><input type="checkbox" name="confirm" value="1" required>确认</label>'
            f'<button class="small danger" type="submit">删除</button></form>')
        me = ' <span class="tag">我</span>' if is_self else ""
        rows.append(f'<tr><td class="name">{name}{me}</td><td>{role}</td><td>{live}</td>'
                    f'<td><div class="acts">{toggle}{passwd}{remove}</div></td></tr>')
    tb = "仅管理员" if TESTBENCH_ROLE != "any" else "所有登录账号"
    inner = f"""
<div class="top">
  <a class="brand" href="/"><span class="sigil">管</span>steward-RSI · 账号管理</a>
  <div class="me">当前 <b>{html.escape(account.username)}</b>
    <a href="/console/">Console</a><a href="/testbench/">Testbench</a>{_logout_form(token, "退出", "small ghost")}</div>
</div>
{_notice(ADMIN_NOTICES, query.get("m"))}
<div class="card">
  <h2>新建账号</h2>
  <form class="create" method="post" action="/admin/">
    <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="action" value="create">
    <label>账号<input name="username" required maxlength="64" autocomplete="off"></label>
    <label>初始密码<input type="password" name="password" required minlength="{MIN_PASSWORD}" maxlength="256" autocomplete="new-password"></label>
    <label class="chk"><input type="checkbox" name="admin" value="1">管理员</label>
    <button type="submit">创建</button>
  </form>
  <div class="meta"><span>自助注册：<b>{"开放" if REGISTER_OPEN else "关闭"}</b>（PA_AUTH_REGISTER）</span>
    <span>Testbench：<b>{tb}</b>（PA_TESTBENCH_ROLE）</span><span>会话有效期：<b>12 小时</b></span></div>
</div>
<div class="card">
  <h2>全部账号 · {len(rows)}</h2>
  <table><thead><tr><th>账号</th><th>角色</th><th>在线会话</th><th>操作</th></tr></thead>
  <tbody>{''.join(rows)}</tbody></table>
</div>"""
    _send(h, 200, _page("账号管理", inner, wide=True, brand=False), "text/html; charset=utf-8")


def badge(account: Account, token: str) -> bytes:
    name = html.escape(account.username)
    initial = html.escape(account.username[:1].upper())
    role = '<span class="sw-role admin">管理员</span>' if account.admin else '<span class="sw-role">成员</span>'
    admin = '<a href="/admin/">账号管理</a>' if account.admin else ""
    return (f'<link rel="stylesheet" href="/auth/badge.css">'
            f'<details class="sw-acct"><summary title="当前账号：{name}">{initial}</summary>'
            f'<div class="sw-pop"><span class="sw-lbl">当前账号</span><span class="sw-who">{name}</span>{role}'
            f'<div class="sw-act"><a href="/devices/">连接手机</a>{admin}<form method="post" action="/auth/logout">'
            f'<input type="hidden" name="csrf" value="{csrf_of(token)}"><button type="submit">退出登录</button></form>'
            f'</div></div></details>').encode()


def inject_badge(data: bytes, account: Account, token: str) -> bytes:
    idx = data.rfind(b"</body>")
    snippet = badge(account, token)
    return data[:idx] + snippet + data[idx:] if idx >= 0 else data + snippet


# ---------------------------------------------------------------- 路由

def handles(path: str) -> bool:
    return path in ("/login", "/admin") or path.startswith(("/auth/", "/admin/"))


def dispatch(h) -> None:
    parts = urlsplit(h.path)
    path = parts.path
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    method = h.command

    if path == "/auth/style.css" and method in ("GET", "HEAD"):
        _send(h, 200, CSS.encode(), "text/css; charset=utf-8",
              [("Cache-Control", "max-age=3600"), ("X-Content-Type-Options", "nosniff")], page=False)
        return
    if path == "/auth/badge.css" and method in ("GET", "HEAD"):
        _send(h, 200, BADGE_CSS.encode(), "text/css; charset=utf-8",
              [("Cache-Control", "max-age=3600"), ("X-Content-Type-Options", "nosniff")], page=False)
        return
    if path == "/login" and method in ("GET", "HEAD"):
        account, _ = session_of(h)
        if account and query.get("mode") != "register" and not query.get("e"):
            _redirect(h, safe_next(query.get("next")))
            return
        login_page(h, query)
        return
    if path == "/auth/login" and method == "POST":
        _login(h)
        return
    if path == "/auth/register" and method == "POST":
        _register(h)
        return
    if path == "/auth/logout" and method == "POST":
        _logout(h)
        return
    if path in ("/admin", "/admin/"):
        account, token = session_of(h)
        if not account:
            require_login(h, "/admin/")
            return
        if not account.admin:
            body = _page("无权访问", '<div class="card"><h1>无权访问</h1><p class="sub">账号管理只对管理员开放。</p>'
                         '<a class="btn" href="/console/">返回 Console</a></div>')
            _send(h, 403, body, "text/html; charset=utf-8")
            return
        if method in ("GET", "HEAD"):
            admin_page(h, account, token, query)
            return
        if method == "POST":
            _admin_action(h, account, token)
            return
    _send(h, 404, b"Not Found", "text/plain; charset=utf-8")


def _login(h) -> None:
    form = _read_form(h)
    nxt = safe_next((form or {}).get("next"))
    if form is None or not _same_origin(h, required=True):
        _redirect(h, _login_url(nxt, "origin"))
        return
    username = form.get("username", "").strip()
    password = form.get("password", "")
    if not _login_ip.allow(_client_ip(h)) or not _login_user.allow(username.lower()):
        _redirect(h, _login_url(nxt, "limit"))
        return
    if not _scrypt.acquire(timeout=10):
        _redirect(h, _login_url(nxt, "busy"))
        return
    try:
        account = accounts().authenticate(username, password)
    finally:
        _scrypt.release()
    if account is None:
        _redirect(h, _login_url(nxt, "bad"))
        return
    token = accounts().issue_session(account)
    _redirect(h, nxt, [_cookie(h, token)])


def _register(h) -> None:
    form = _read_form(h)
    nxt = safe_next((form or {}).get("next"))
    if not REGISTER_OPEN:
        _redirect(h, _login_url(nxt, "closed"))
        return
    if form is None or not _same_origin(h, required=True):
        _redirect(h, _login_url(nxt, "origin", "register"))
        return
    password = form.get("password", "")
    if password != form.get("password2", ""):
        _redirect(h, _login_url(nxt, "mismatch", "register"))
        return
    if len(password) < MIN_PASSWORD:
        _redirect(h, _login_url(nxt, "short", "register"))
        return
    if not _register_ip.allow(_client_ip(h)):
        _redirect(h, _login_url(nxt, "limit", "register"))
        return
    if not _scrypt.acquire(timeout=10):
        _redirect(h, _login_url(nxt, "busy", "register"))
        return
    try:
        account = accounts().register(form.get("username", "").strip(), password)
    except ValueError:
        _redirect(h, _login_url(nxt, "reg", "register"))
        return
    finally:
        _scrypt.release()
    token = accounts().issue_session(account)
    _redirect(h, nxt, [_cookie(h, token)])


def _logout(h) -> None:
    form = _read_form(h) or {}
    _, token = session_of(h)
    if token and form.get("csrf") == csrf_of(token) and _same_origin(h, required=False):
        accounts().revoke(token)
    _redirect(h, "/login?e=out", [_clear_cookie(h)])


def _admin_action(h, account: Account, token: str) -> None:
    form = _read_form(h)
    if form is None or form.get("csrf") != csrf_of(token) or not _same_origin(h, required=False):
        _redirect(h, "/admin/?m=csrf")
        return
    action = form.get("action", "")
    username = form.get("username", "").strip()
    store = accounts()
    code = "notfound"
    if action == "create":
        password = form.get("password", "")
        if len(password) < MIN_PASSWORD:
            code = "short"
        else:
            with _scrypt:
                try:
                    store.register(username, password)
                    if form.get("admin") == "1":
                        store.set_admin(username, True)
                    code = "created"
                except ValueError:
                    code = "create_fail"
    elif action in ("admin", "unadmin", "remove") and username.lower() == account.username.lower():
        code = "self"
    elif action in ("admin", "unadmin"):
        code = "role" if store.set_admin(username, action == "admin") else "notfound"
    elif action == "passwd":
        password = form.get("password", "")
        if len(password) < MIN_PASSWORD:
            code = "short"
        else:
            with _scrypt:
                code = "passwd" if store.set_password(username, password) else "notfound"
    elif action == "remove":
        if form.get("confirm") != "1":
            code = "confirm"
        else:
            code = "removed" if store.remove(username) else "notfound"
    _redirect(h, "/admin/?m=" + quote(code))


# ---------------------------------------------------------------- 命令行

def _cli(argv: list[str]) -> int:
    import getpass

    usage = "用法：gateway_auth.py list | add 名字 [--admin] | passwd 名字 | admin 名字 | unadmin 名字 | remove 名字"
    if not argv:
        print(usage)
        return 2
    cmd, args = argv[0], argv[1:]
    store = accounts()

    def ask() -> str:
        pw = os.environ.get("PA_NEW_PASSWORD") or getpass.getpass("新密码：")
        if len(pw) < MIN_PASSWORD:
            raise SystemExit(f"密码至少 {MIN_PASSWORD} 位")
        if not os.environ.get("PA_NEW_PASSWORD") and getpass.getpass("再输一次：") != pw:
            raise SystemExit("两次输入不一致")
        return pw

    if cmd == "list":
        for item, live in store.list_accounts():
            print(f"{item.username:<24} {'admin' if item.admin else 'member':<7} sessions={live}")
        return 0
    if not args:
        print(usage)
        return 2
    name = args[0]
    if cmd == "add":
        try:
            store.register(name, ask())
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        if "--admin" in args:
            store.set_admin(name, True)
        print(f"已创建 {name}")
    elif cmd == "passwd":
        print("已重置" if store.set_password(name, ask()) else "找不到该账号")
    elif cmd in ("admin", "unadmin"):
        print("已更新" if store.set_admin(name, cmd == "admin") else "找不到该账号")
    elif cmd == "remove":
        print("已删除" if store.remove(name) else "找不到该账号")
    else:
        print(usage)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
