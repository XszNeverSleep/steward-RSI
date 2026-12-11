#!/usr/bin/env python3
"""静态预览服务器：支持 HTTP Range（视频可拖动 / 章节跳转），可开放给公司内网。

用法：
    python3 serve.py                  # 默认 0.0.0.0:8080，白名单网段可访问
    python3 serve.py 8080 127.0.0.1  # 只在本机预览
    python3 serve.py 80 0.0.0.0      # 部署到常驻机器 / 接入 IAS 时用 80 端口

访问白名单：默认放行回环、RFC1918、100.64/10 和公司内网段（9/8、11/8、21/8、30/8），
让同事在内网直接打开 http://<本机 IP>:8080/ 即可预览。需要收紧或换网段时用环境变量覆盖：
    PA_SITE_ALLOW=10.0.0.0/8,192.168.0.0/16 python3 serve.py

安全边界：只服务本目录内的静态文件，不在白名单内的来源一律 403，不列目录，不做写操作。
"""

from __future__ import annotations

import os
import re
import sys
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network

RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")
DEFAULT_ALLOW = (
    "127.0.0.0/8",  # 本机回环：网关（80/443）反代过来时就是这个来源
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",  # 运营商级 NAT / 远程接入
    "9.0.0.0/8",  # 公司内网段
    "11.0.0.0/8",
    "21.0.0.0/8",
    "30.0.0.0/8",
)


def _nets(spec) -> tuple[IPv4Network, ...]:
    nets: list[IPv4Network] = []
    for item in spec:
        try:
            nets.append(IPv4Network(item, strict=False))
        except ValueError:
            print(f"忽略无法解析的网段：{item}", file=sys.stderr)
    return tuple(nets)


DEFAULT_ALLOW_NETS = _nets(DEFAULT_ALLOW)


def allow_networks() -> tuple[IPv4Network, ...]:
    """PA_SITE_ALLOW 覆盖默认白名单（逗号分隔的 CIDR）。"""
    raw = os.environ.get("PA_SITE_ALLOW", "").strip()
    if not raw:
        return DEFAULT_ALLOW_NETS
    return _nets(tuple(item.strip() for item in raw.split(",") if item.strip()))


class RangeHandler(SimpleHTTPRequestHandler):
    allow: tuple[IPv4Network, ...] = DEFAULT_ALLOW_NETS

    def __init__(self, *args, allow=None, directory=None, **kwargs):
        if allow:
            self.allow = tuple(allow)
        super().__init__(*args, directory=directory, **kwargs)

    def send_head(self):  # noqa: D401
        rng = self.headers.get("Range")
        path = self.translate_path(self.path)
        if not rng or not os.path.isfile(path):
            return super().send_head()
        m = RANGE_RE.match(rng.strip())
        size = os.path.getsize(path)
        if not m or (not m.group(1) and not m.group(2)):
            self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            return None
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start, end = max(0, size - int(m.group(2))), size - 1
        end = min(end, size - 1)
        if start > end:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return None
        f = open(path, "rb")
        f.seek(start)
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self._remaining = end - start + 1
        return f

    def copyfile(self, source, outputfile):
        remaining = getattr(self, "_remaining", None)
        if remaining is None:
            return super().copyfile(source, outputfile)
        try:
            while remaining > 0:
                chunk = source.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                outputfile.write(chunk)
                remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._remaining = None

    def parse_request(self):
        if not super().parse_request():
            return False
        try:
            client = IPv4Address(self.client_address[0])
        except ValueError:
            client = None
        if client is None or not any(client in net for net in self.allow):
            self.send_error(HTTPStatus.FORBIDDEN, "Not on the allowed network")
            return False
        return True

    def list_directory(self, path):
        self.send_error(HTTPStatus.NOT_FOUND, "Directory listing disabled")
        return None

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    host = sys.argv[2] if len(sys.argv) > 2 else "0.0.0.0"
    root = os.path.dirname(os.path.abspath(__file__))
    allow = allow_networks()
    httpd = ThreadingHTTPServer((host, port), partial(RangeHandler, directory=root, allow=allow))
    nets = ", ".join(str(net) for net in allow)
    print(f"serving {root} at http://{host}:{port}/ (allow: {nets})", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
