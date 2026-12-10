#!/usr/bin/env python3
"""静态预览服务器：支持 HTTP Range（视频可拖动 / 章节跳转），可开放给公司内网。

用法：
    python3 serve.py                  # 默认 0.0.0.0:8080，仅私有网段可访问
    python3 serve.py 8080 127.0.0.1  # 只在本机预览
    python3 serve.py 80 0.0.0.0      # 部署到常驻机器 / 接入 IAS 时用 80 端口

安全边界：只服务本目录内的静态文件，非私有网段来源一律 403，不列目录。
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
PRIVATE = (
    IPv4Network("127.0.0.0/8"),
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)


class RangeHandler(SimpleHTTPRequestHandler):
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
        if client is None or not any(client in net for net in PRIVATE):
            self.send_error(HTTPStatus.FORBIDDEN, "Private networks only")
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
    httpd = ThreadingHTTPServer((host, port), partial(RangeHandler, directory=root))
    print(f"serving {root} at http://{host}:{port}/ (private networks only)", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
