"""网关层的手机健康数据入口：不再需要 USB，手机通过 iOA 直接把健康数据传到自己的账号。

    GET  /devices/                 连接手机页（需登录）：签发/撤销上传令牌、看最近收到的数据
    POST /devices/                 新建设备（令牌只显示一次）/ 撤销设备（需 csrf + 同源）
    GET  /devices/ca.crt           本机根证书，手机安装并信任后 HTTPS 不再报不安全（公开）
    POST /health/api/v1/shortcut   快捷指令上传（Authorization: Bearer 设备令牌）
    POST /health/api/v1/upload     HealthSync App 上传（同上）

上传口只写不读：令牌只能把数据写进签发它的账号，不能读取任何健康数据。真正的校验与加密
落盘在回环地址上的 personal_agent.cli.phone_upload（默认 127.0.0.1:8767）完成。
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import gateway_auth as auth

ROOT = Path(__file__).resolve().parent.parent
CA_CERT = ROOT / "artifacts" / "devcloud" / "ca.pem"
UPSTREAM = ("127.0.0.1", int(os.environ.get("PA_PHONE_UPLOAD_PORT", "8767")))
DOMAIN = os.environ.get("PA_PUBLIC_DOMAIN", "").strip() or "steward-rsi.devcloud.woa.com"
MAX_UPLOAD = 16 * 1024 * 1024
UPLOADS = {"/health/api/v1/shortcut": "/api/v1/shortcut", "/health/api/v1/upload": "/api/v1/upload"}
_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?")

_bad_token = auth.Window(20, 300)      # 每个 IP 5 分钟内最多 20 次错误令牌
_per_device = auth.Window(120, 60)     # 每台设备每分钟最多 120 次上传
_create = auth.Window(10, 3600)        # 每个账号每小时最多新建 10 台设备

METRICS = (
    ("steps", "步数", "按「小时」分组"),
    ("activeEnergyBurned", "活动能量", "按「小时」分组"),
    ("exerciseTime", "锻炼分钟数", "按「小时」分组"),
    ("heartRate", "心率", "不分组"),
    ("restingHeartRate", "静息心率", "不分组"),
    ("heartRateVariability", "心率变异性", "不分组"),
    ("respiratoryRate", "呼吸速率", "不分组"),
    ("sleepAnalysis", "睡眠分析", "不分组"),
    ("weight", "体重", "不分组"),
    ("height", "身高", "不分组"),
)
MODES = {"phone-push": "App", "phone-shortcut": "快捷指令"}

NOTICES = {
    "revoked": ("ok", "设备已撤销，它的令牌立即失效。"),
    "notfound": ("err", "找不到该设备。"),
    "csrf": ("err", "页面已过期，请刷新后重试。"),
    "limit": ("err", "新建设备太频繁，请稍后再试。"),
}


def handles(path: str) -> bool:
    return path in UPLOADS or path in ("/devices", "/devices/", "/devices/ca.crt") or path.startswith("/health/")


def dispatch(h) -> None:
    parts = urlsplit(h.path)
    path, method = parts.path, h.command
    if path in UPLOADS:
        if method != "POST":
            _json(h, 405, {"error": "upload_only", "message": "这里只接收上传"})
            return
        _upload(h, UPLOADS[path])
        return
    if path.startswith("/health/"):
        _json(h, 404, {"error": "not_found"})
        return
    if path == "/devices/ca.crt" and method in ("GET", "HEAD"):
        _ca(h)
        return
    if path == "/devices":
        auth._redirect(h, "/devices/")
        return
    account, token = auth.session_of(h)
    if account is None:
        auth.require_login(h, "/devices/")
        return
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    if method in ("GET", "HEAD"):
        _page(h, account, token, notice=query.get("m"))
        return
    if method == "POST":
        _action(h, account, token)
        return
    auth._send(h, 405, b"Method Not Allowed", "text/plain; charset=utf-8")


# ---------------------------------------------------------------- 上传转发


def _json(h, status: int, body: dict, *, close: bool = True) -> None:
    payload = json.dumps(body, ensure_ascii=False).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(payload)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    if close:
        h.send_header("Connection", "close")
        h.close_connection = True
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(payload)


def _loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def _bearer(h) -> str:
    values = h.headers.get_all("Authorization") or []
    if len(values) != 1 or not values[0].startswith("Bearer "):
        return ""
    return values[0][7:].strip()


def _upload(h, upstream_path: str) -> None:
    ip = auth._client_ip(h)
    if not auth._https(h) and not _loopback(ip):
        _json(h, 403, {"error": "https_required", "message": "请用 https:// 上传，令牌不能走明文"})
        return
    if _bad_token.full(ip):
        _json(h, 429, {"error": "too_many_failures", "message": "令牌错误次数过多，请 5 分钟后再试"})
        return
    token = _bearer(h)
    found = auth.accounts().device(token) if token else None
    if found is None:
        _bad_token.allow(ip)
        _json(h, 401, {"error": "unauthorized", "message": "设备令牌无效、已撤销或已过期，请到 /devices/ 重新生成"})
        return
    account, device = found
    if not _per_device.allow(device.id):
        _json(h, 429, {"error": "rate_limited", "message": "上传太频繁，请稍后再试"})
        return
    if h.headers.get("Transfer-Encoding"):
        _json(h, 411, {"error": "length_required", "message": "需要 Content-Length"})
        return
    raw = h.headers.get("Content-Length", "")
    if not re.fullmatch(r"[0-9]{1,9}", raw) or not 0 < int(raw) <= MAX_UPLOAD:
        _json(h, 413, {"error": "body_limit", "message": "请求体为空或超过 16MB"})
        return
    ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        _json(h, 415, {"error": "json_only", "message": "请求体请选 JSON"})
        return
    body = h.rfile.read(int(raw))
    if len(body) != int(raw):
        _json(h, 400, {"error": "incomplete"})
        return
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "X-Steward-Account": account.id,
        "X-Steward-User": quote(account.username),
        "X-Steward-Device": device.id,
    }
    connection = http.client.HTTPConnection(*UPSTREAM, timeout=60)
    try:
        connection.request("POST", upstream_path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read(1024 * 1024)
        try:
            payload = json.loads(data)
        except ValueError:
            payload = {"error": "upstream"}
        _json(h, response.status, payload, close=response.status != 200)
    except (OSError, http.client.HTTPException):
        _json(h, 502, {"error": "receiver_down", "message": "接收服务未启动，请联系管理员"})
    finally:
        connection.close()


def _status(account) -> dict | None:
    connection = http.client.HTTPConnection(*UPSTREAM, timeout=8)
    try:
        connection.request("GET", "/api/v1/status", headers={
            "X-Steward-Account": account.id, "X-Steward-User": quote(account.username),
        })
        response = connection.getresponse()
        data = response.read(2 * 1024 * 1024)
        return json.loads(data) if response.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _ca(h) -> None:
    if not CA_CERT.is_file():
        auth._send(h, 404, "根证书尚未生成（网关启动 HTTPS 后自动生成）".encode(), "text/plain; charset=utf-8")
        return
    auth._send(h, 200, CA_CERT.read_bytes(), "application/x-x509-ca-cert", [
        ("Content-Disposition", 'attachment; filename="steward-rsi-ca.crt"'),
        ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
    ], page=False)


# ---------------------------------------------------------------- 页面


def _host(h) -> str:
    host = (h.headers.get("Host") or "").strip()
    return host if _HOST.fullmatch(host) else DOMAIN


def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "从未"


def _iso_short(text: str) -> str:
    try:
        return datetime.fromisoformat(text).astimezone().strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""


def _devices_card(account, csrf: str) -> str:
    rows = []
    for device in auth.accounts().list_devices(account.id):
        rows.append(
            f'<tr><td class="name">{html.escape(device.name)}</td><td>{_when(device.created_at)}</td>'
            f'<td>{_when(device.last_seen)}</td><td>{_when(device.expires_at)}</td><td>'
            f'<form method="post" action="/devices/"><input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="action" value="revoke">'
            f'<input type="hidden" name="device" value="{html.escape(device.id, quote=True)}">'
            f'<button class="small danger" type="submit">撤销</button></form></td></tr>'
        )
    table = (
        '<table><thead><tr><th>设备</th><th>创建</th><th>最近上传</th><th>到期</th><th></th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        if rows else '<p class="muted">还没有设备。先新建一个，拿到上传令牌。</p>'
    )
    return f"""
<div class="card">
  <h2>我的设备</h2>
  {table}
  <form class="row" method="post" action="/devices/" style="margin-top:16px">
    <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="action" value="create">
    <input name="name" placeholder="设备名，例如：我的 iPhone" maxlength="40" style="flex:1;min-width:180px;margin:0">
    <button type="submit">新建设备并生成令牌</button>
  </form>
  <p class="muted" style="margin:10px 0 0">令牌只能往<b>本账号</b>写入健康数据，不能读取；有效期 180 天，丢了就撤销重建。</p>
</div>"""


def _guide(host: str, token: str | None) -> str:
    endpoint = f"https://{host}/health/api/v1/shortcut"
    shown = html.escape(token) if token else "你的设备令牌"
    metrics = "".join(
        f"<tr><td>{label}</td><td><code>{key}</code></td><td>{group}</td></tr>" for key, label, group in METRICS
    )
    body = json.dumps({"type": "steps", "lines": "（合并后的文本）"}, ensure_ascii=False)
    return f"""
<div class="card">
  <h2>第一步 · 让手机信任这台服务器（只做一次）</h2>
  <ol class="steps">
    <li>手机打开 iOA，用 Safari 访问 <a href="/devices/ca.crt"><code>/devices/ca.crt</code></a>，允许下载描述文件。</li>
    <li><b>设置 → 已下载描述文件 → 安装</b>。</li>
    <li><b>设置 → 通用 → 关于本机 → 证书信任设置</b>，打开「steward-RSI Local Root CA」。</li>
  </ol>
  <p class="muted" style="margin:10px 0 0">之后 Safari 打开 https://{html.escape(host)}/ 不再提示不安全，快捷指令也能直接上传。</p>
</div>
<div class="card">
  <h2>第二步 · 用「快捷指令」上传（不用装 App）</h2>
  <ol class="steps">
    <li>新建快捷指令，添加 <b>查找健康样本</b>：类型选「步数」，筛选条件「开始日期 是在最近 2 天」；步数、活动能量、锻炼分钟数把<b>分组方式</b>设为「小时」。</li>
    <li>添加 <b>重复每一项</b>，里面放一个 <b>文本</b>：<code>重复项目·值</code>,<code>重复项目·开始日期</code>,<code>重复项目·结束日期</code>（用英文逗号隔开；两个日期点开后格式选 <b>ISO 8601</b>，打开「包括时间」）。</li>
    <li>重复结束后添加 <b>合并文本</b>，合并方式选「换行」。</li>
    <li>添加 <b>获取 URL 内容</b>：
      <div class="mono" style="margin-top:6px">URL：<code>{html.escape(endpoint)}</code><br>
      方法：<code>POST</code><br>
      头部：<code>Authorization</code> = <code>Bearer {shown}</code><br>
      请求体：JSON，<code>type</code>（文本）= <code>steps</code>；<code>lines</code>（文本）= 上一步的「合并文本」</div>
      <pre class="mono">{html.escape(body)}</pre></li>
    <li>（可选）添加 <b>显示通知</b>，内容选「URL 的内容」，能看到「已收到 N 条步数」。</li>
    <li>其他指标：复制这个快捷指令，改「查找健康样本」的类型和 <code>type</code> 即可（见下表）。</li>
    <li>打开 <b>快捷指令 → 自动化 → 新建个人自动化</b>，选「特定时间」（如每天 8:00、22:00）或「打开 App 时」，运行上面的快捷指令，关闭「运行前询问」。</li>
  </ol>
  <table style="margin-top:14px"><thead><tr><th>健康样本类型</th><th>type</th><th>分组</th></tr></thead>
  <tbody>{metrics}</tbody></table>
  <p class="muted" style="margin:12px 0 0">时间范围可放宽到最近 31 天用于首次补传。同一天如果已经有 HealthSync App 传来的完整数据，以 App 为准，快捷指令不会覆盖或重复计数。</p>
</div>"""


def _received_card(account) -> str:
    status = _status(account)
    if status is None:
        return ('<div class="card"><h2>最近收到的数据</h2>'
                '<p class="muted">接收服务暂时不可用，稍后刷新。</p></div>')
    items = status.get("items") or []
    if not items:
        return ('<div class="card"><h2>最近收到的数据</h2>'
                '<p class="muted">最近 14 天还没有收到任何数据。按上面的步骤运行一次快捷指令后刷新本页。</p></div>')
    rows = "".join(
        f'<tr><td>{html.escape(str(item.get("day", "")))}</td>'
        f'<td>{html.escape(str(item.get("label") or item.get("type", "")))}</td>'
        f'<td>{"无法读取" if item.get("error") else int(item.get("samples") or 0)}</td>'
        f'<td>{html.escape(MODES.get(str(item.get("mode")), "Mac 同步"))}</td>'
        f'<td>{html.escape(_iso_short(str(item.get("exportedAt") or "")))}</td></tr>'
        for item in items[:120]
    )
    return f"""
<div class="card">
  <h2>最近收到的数据 · 14 天</h2>
  <table><thead><tr><th>日期</th><th>指标</th><th>样本数</th><th>来源</th><th>上传时间</th></tr></thead>
  <tbody>{rows}</tbody></table>
  <p class="muted" style="margin:12px 0 0">只显示条数，不显示数值。Console 里问「我昨天走了多少步」即可让管家读取。</p>
</div>"""


def _page(h, account, token: str, *, notice: str | None = None, created: tuple | None = None,
          error: str | None = None) -> None:
    csrf = auth.csrf_of(token)
    host = _host(h)
    flash = auth._notice(NOTICES, notice)
    if error:
        flash = f'<p class="note err">{html.escape(error)}</p>'
    fresh = ""
    if created:
        device, secret = created
        fresh = f"""
<div class="card">
  <h2>设备「{html.escape(device.name)}」已创建</h2>
  <p class="sub" style="margin:0">上传令牌只显示这一次，长按全选复制到快捷指令里；离开本页后无法再看到。</p>
  <div class="token">{html.escape(secret)}</div>
</div>"""
    inner = f"""
<div class="top">
  <a class="brand" href="/"><span class="sigil">管</span>steward-RSI · 连接手机</a>
  <div class="me">当前 <b>{html.escape(account.username)}</b>
    <a href="/console/">Console</a>{auth._logout_form(token, "退出", "small ghost")}</div>
</div>
{flash}{fresh}
{_devices_card(account, csrf)}
{_guide(host, created[1] if created else None)}
{_received_card(account)}"""
    auth._send(h, 200, auth._page("连接手机", inner, wide=True, brand=False), "text/html; charset=utf-8")


def _action(h, account, token: str) -> None:
    form = auth._read_form(h)
    if form is None or form.get("csrf") != auth.csrf_of(token) or not auth._same_origin(h, required=False):
        auth._redirect(h, "/devices/?m=csrf")
        return
    action = form.get("action", "")
    store = auth.accounts()
    if action == "create":
        if not _create.allow(account.id):
            auth._redirect(h, "/devices/?m=limit")
            return
        try:
            created = store.issue_device(account, form.get("name", ""))
        except ValueError as exc:
            _page(h, account, token, error=str(exc))
            return
        _page(h, account, token, created=created)
        return
    if action == "revoke":
        ok = store.revoke_device(account.id, form.get("device", ""))
        auth._redirect(h, "/devices/?m=" + ("revoked" if ok else "notfound"))
        return
    auth._redirect(h, "/devices/")
