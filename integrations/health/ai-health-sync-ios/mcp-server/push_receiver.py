"""Local HTTPS upload receiver. Explicit setup/serve, no cloud, no health reads over HTTP."""
import argparse
import base64
import fcntl
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cache_security import allowed_types, cipher, read_file, require_access, secure_directory
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from local_sync import atomic_json, data_dir

MAX_BODY = 16 * 1024 * 1024
UNITS = {"steps": "count", "heartRate": "count/min", "restingHeartRate": "count/min",
         "heartRateVariability": "s", "respiratoryRate": "count/min", "sleepAnalysis": "category",
         "activeEnergyBurned": "kcal", "weight": "kg", "height": "m", "exerciseTime": "min"}


def endpoint(host, port):
    address = ipaddress.ip_address(host)
    networks = [ipaddress.ip_network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8")]
    if not any(address in network for network in networks):
        raise ValueError("只支持明确的本机/私有数字IP")
    if not 1024 <= port <= 65535:
        raise ValueError("端口必须在1024到65535之间")
    if address.version != 4:
        raise ValueError("首版Mac接收端使用明确IPv4地址，不允许网段或通配绑定")
    return f"https://{host}:{port}"


def timestamp(value):
    if not isinstance(value, str) or len(value) > 50:
        raise ValueError("时间格式无效")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return result


def credentials(host, port):
    url = endpoint(host, port)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "HealthSync Local Receiver")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=90))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256()))
    return {
        "HEALTHSYNC_PUSH_URL": url,
        "HEALTHSYNC_PUSH_TOKEN": secrets.token_urlsafe(32),
        "HEALTHSYNC_PUSH_DEVICE_ID": str(uuid.uuid4()),
        "HEALTHSYNC_PUSH_EXPIRES_AT": (now + timedelta(days=30)).isoformat(),
        "HEALTHSYNC_PUSH_CERT": base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode(),
        "HEALTHSYNC_PUSH_TLS_KEY": base64.b64encode(key.private_bytes(serialization.Encoding.PEM,
             serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode(),
    }


def initialize_env(path, host, port):
    path = Path(path).absolute()
    if path.is_symlink() or not path.is_file():
        raise ValueError("只初始化已有可信环境文件")
    text = path.read_text()
    if any(re.match(r"^HEALTHSYNC_PUSH_\w+\s*=", line) for line in text.splitlines()):
        raise ValueError("已有接收端配置，不覆盖凭据；轮换需单独撤销并重新配对")
    values = credentials(host, port)
    addition = "\n# Local Mac HTTPS receiver secrets. Do not share or commit.\n"
    addition += "".join(f'{name}="{value}"\n' for name, value in values.items())
    os.chmod(path, 0o600)
    with path.open("a") as handle:
        handle.write(addition)
    print("Mac接收端凭据已初始化并仅保存于env；未输出token/私钥，未启动监听。")


class Receiver:
    def __init__(self, env=None, directory=None):
        env = os.environ if env is None else env
        self.owner = require_access()
        cipher()
        from urllib.parse import urlsplit
        parts = urlsplit(env.get("HEALTHSYNC_PUSH_URL", ""))
        if parts.scheme != "https" or parts.username or parts.password or parts.path or parts.query or parts.fragment:
            raise ValueError("接收地址必须是纯HTTPS数字IP及端口")
        self.host, self.port = parts.hostname, parts.port
        self.url = endpoint(self.host, self.port)
        self.token = env.get("HEALTHSYNC_PUSH_TOKEN", "")
        if len(self.token) < 40:
            raise ValueError("接收端token缺失或过短")
        self.device_id = str(uuid.UUID(env.get("HEALTHSYNC_PUSH_DEVICE_ID", "")))
        self.expires = timestamp(env.get("HEALTHSYNC_PUSH_EXPIRES_AT"))
        if self.expires <= datetime.now(timezone.utc):
            raise ValueError("接收端授权已过期，需要重新配对")
        self.cert = base64.b64decode(env.get("HEALTHSYNC_PUSH_CERT", ""), validate=True)
        self.key = base64.b64decode(env.get("HEALTHSYNC_PUSH_TLS_KEY", ""), validate=True)
        cert = x509.load_pem_x509_certificate(self.cert)
        if not cert.not_valid_before_utc <= datetime.now(timezone.utc) < cert.not_valid_after_utc:
            raise ValueError("TLS证书不在有效期内")
        self.fingerprint = cert.fingerprint(hashes.SHA256()).hex()
        self.metrics = allowed_types() & UNITS.keys()
        if not self.metrics:
            raise ValueError("没有受支持且被授权的上传指标")
        self.directory = secure_directory(directory or data_dir())
        self.lock = threading.Lock()
        self.rate_window, self.rate_calls = time.monotonic(), 0

    def authorized(self, authorization):
        return (datetime.now(timezone.utc) < self.expires and isinstance(authorization, str)
                and secrets.compare_digest(authorization, "Bearer " + self.token))

    def pairing(self):
        return {"version": 1, "url": self.url, "token": self.token, "deviceID": self.device_id,
                "fingerprint": self.fingerprint, "expiresAt": self.expires.isoformat(timespec="seconds"),
                "allowedTypes": sorted(self.metrics)}

    def validate(self, obj):
        fields = {"version", "deviceID", "day", "type", "rangeStart", "rangeEnd", "exportedAt", "samples"}
        if not isinstance(obj, dict) or set(obj) != fields or obj["version"] != 1:
            raise ValueError("上传结构无效")
        if obj["deviceID"] != self.device_id or obj["type"] not in self.metrics:
            raise PermissionError("设备或指标未授权")
        metric = obj["type"]
        start, end, exported = (timestamp(obj[x]) for x in ("rangeStart", "rangeEnd", "exportedAt"))
        now = datetime.now(timezone.utc)
        if not 0 < (end-start).total_seconds() <= 90000 or start.date().isoformat() != obj["day"]:
            raise ValueError("日期边界无效")
        if not now - timedelta(days=3) <= start <= now + timedelta(minutes=5):
            raise ValueError("首版仅接受手机最近两天的完整日快照")
        if abs((now-exported).total_seconds()) > 300:
            raise ValueError("上传时间过期或时钟不一致")
        samples = obj["samples"]
        if not isinstance(samples, list) or len(samples) > 20000:
            raise ValueError("样本数量超限")
        by_id = {}
        sample_fields = {"id", "type", "value", "unit", "startDate", "endDate", "sourceName", "metadata"}
        for row in samples:
            if not isinstance(row, dict) or not set(row) <= sample_fields:
                raise ValueError("样本结构无效")
            sample_id = str(uuid.UUID(row["id"]))
            if row.get("type") != metric or row.get("unit") != UNITS[metric]:
                raise ValueError("指标/单位不一致")
            value = row.get("value")
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
                raise ValueError("样本数值无效")
            first, last = timestamp(row.get("startDate")), timestamp(row.get("endDate"))
            if not start <= first < end or first > last or last > now + timedelta(minutes=5):
                raise ValueError("样本日期越界")
            if not isinstance(row.get("sourceName"), str) or len(row["sourceName"]) > 200:
                raise ValueError("来源无效")
            metadata = row.get("metadata")
            if metadata is not None and (not isinstance(metadata, dict) or len(metadata) > 30
                    or any(not isinstance(k, str) or not isinstance(v, str) or len(k) > 100 or len(v) > 1000
                           for k, v in metadata.items())):
                raise ValueError("样本元信息无效")
            if sample_id in by_id and by_id[sample_id] != row:
                raise ValueError("重复ID的样本内容冲突")
            by_id[sample_id] = row
        return {"version": 1, "day": obj["day"], "type": metric, "exportedAt": exported.isoformat(),
                "mode": "phone-push", "rangeStart": start.isoformat(), "rangeEnd": end.isoformat(),
                "samples": sorted(by_id.values(), key=lambda x: (x["startDate"], x["id"]))}

    def store(self, obj):
        envelope = self.validate(obj)
        with self.lock:
            if time.monotonic() - self.rate_window >= 60:
                self.rate_window, self.rate_calls = time.monotonic(), 0
            self.rate_calls += 1
            if self.rate_calls > 60:
                raise BlockingIOError("上传频率超过限制")
            fd = os.open(self.directory / ".sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                target = self.directory / f'{envelope["day"]}-{envelope["type"]}.json'
                if target.exists():
                    previous = read_file(target)
                    if not envelope["samples"] and previous.get("samples"):
                        raise ValueError("空数据无法区分权限撤回与删除，旧缓存保留")
                    if timestamp(previous["exportedAt"]) > timestamp(envelope["exportedAt"]):
                        raise ValueError("拒绝旧快照覆盖新数据")
                atomic_json(target, envelope)
        return {"status": "ok", "day": envelope["day"], "type": envelope["type"],
                "receivedAt": datetime.now(timezone.utc).isoformat(), "samplesStored": len(envelope["samples"])}

    def ssl_context(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        with tempfile.TemporaryDirectory() as directory:
            cert, key = Path(directory)/"cert.pem", Path(directory)/"key.pem"
            for path, content in ((cert, self.cert), (key, self.key)):
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
            context.load_cert_chain(cert, key)
        return context


class UploadHandler(BaseHTTPRequestHandler):
    server_version = "HealthSync"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def respond(self, code, body):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def do_POST(self):
        try:
            if self.path != "/api/v1/upload":
                self.respond(404, {"error": "unsupported_path"})
                return
            if not self.server.receiver.authorized(self.headers.get("Authorization")):
                self.respond(401, {"error": "unauthorized"})
                return
            if any(len(self.headers.get_all(key, [])) != 1 for key in ("Authorization", "Content-Length", "Content-Type")):
                raise ValueError("重复/缺少请求头")
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Type") != "application/json":
                raise ValueError("不支持请求编码")
            raw = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,9}", raw) or not 0 < int(raw) <= MAX_BODY:
                self.respond(413, {"error": "body_limit"})
                return
            body = self.rfile.read(int(raw))
            if len(body) != int(raw):
                raise ValueError("请求不完整")
            obj = json.loads(body, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid_number")))
            self.respond(200, self.server.receiver.store(obj))
        except PermissionError:
            self.respond(403, {"error": "outside_scope"})
        except BlockingIOError:
            self.respond(409, {"error": "busy_try_later"})
        except (ValueError, KeyError, TypeError, OSError):
            self.respond(400, {"error": "invalid_or_uncommitted_snapshot", "oldCachePreserved": True})

    def do_GET(self):
        self.respond(405, {"error": "upload_only_no_health_reads"})


class UploadServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, receiver):
        self.receiver = receiver
        self.slots = threading.BoundedSemaphore(4)
        super().__init__((receiver.host, receiver.port), UploadHandler, bind_and_activate=False)
        self.server_bind()
        self.server_activate()
        self.socket = receiver.ssl_context().wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(20)
            request.do_handshake()
            super().process_request_thread(request, client_address)
        except (OSError, socket.timeout):
            request.close()
        finally:
            self.slots.release()

    def handle_error(self, *_args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--init-env", type=Path)
    actions.add_argument("--copy-pairing", action="store_true")
    actions.add_argument("--serve", action="store_true")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        if args.init_env:
            initialize_env(args.init_env, args.host, args.port)
            return
        receiver = Receiver()
        if args.copy_pairing:
            subprocess.run(["/usr/bin/pbcopy"], input=json.dumps(receiver.pairing()).encode(), check=True)
            print("配对信息已复制至本机剪贴板；仅粘贴到自己的手机App，勿分享；token/私钥未输出。")
            print("核对Mac证书指纹：" + receiver.fingerprint)
            return
        print("Mac HTTPS接收端已启用，手机需配对；地址：" + receiver.url)
        with UploadServer(receiver) as server:
            server.serve_forever(poll_interval=0.5)
    except (ValueError, OSError, TypeError):
        raise SystemExit("接收端未完成：检查固定Mac地址、授权、缓存密钥和凭据；敏感信息未输出。") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
