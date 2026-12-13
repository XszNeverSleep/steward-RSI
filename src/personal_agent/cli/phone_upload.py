"""Phone health upload receiver, reachable only through the gateway (binds loopback).

The gateway authenticates the phone with its device token (or the browser with its session)
and forwards ``X-Steward-Account`` / ``X-Steward-User`` / ``X-Steward-Device``. Samples are
written per account into the encrypted HealthSync cache format, bound to that account's
owner id, so ``healthsync_server.py`` (and therefore the Health agent) reads them unchanged.

    POST /api/v1/upload     HealthSync App 当天快照（与原 Mac 接收端同一结构）
    POST /api/v1/shortcut   iOS 快捷指令：{"type": "steps", "lines": "值,开始,结束[,来源]\\n..."}
    GET  /api/v1/status     本账号最近 14 天每个指标的样本数与上传时间（不返回数值）

Run: python -m personal_agent.cli.phone_upload --port 8767
"""

from __future__ import annotations

import argparse
import base64
import binascii
import fcntl
import json
import math
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from personal_agent.cli.phone_accounts import (
    DEVICE_HEADER,
    identity_from_headers,
    owner_for,
    phone_dir_for,
)

MAGIC = b"HEALTHSYNC-AESGCM-V1\n"
UNITS = {
    "steps": "count", "heartRate": "count/min", "restingHeartRate": "count/min",
    "heartRateVariability": "s", "respiratoryRate": "count/min", "sleepAnalysis": "category",
    "activeEnergyBurned": "kcal", "weight": "kg", "height": "m", "exerciseTime": "min",
}
LABELS = {
    "steps": "步数", "heartRate": "心率", "restingHeartRate": "静息心率",
    "heartRateVariability": "心率变异性", "respiratoryRate": "呼吸速率", "sleepAnalysis": "睡眠",
    "activeEnergyBurned": "活动能量", "weight": "体重", "height": "身高", "exerciseTime": "锻炼时间",
}
ALIASES = {label: metric for metric, label in LABELS.items()} | {
    "睡眠分析": "sleepAnalysis", "锻炼分钟数": "exerciseTime", "锻炼分钟": "exerciseTime",
    "动态能量": "activeEnergyBurned", "活动消耗": "activeEnergyBurned", "HRV": "heartRateVariability",
    "呼吸频率": "respiratoryRate", "静息心率平均值": "restingHeartRate",
}
MAX_BODY = 16 * 1024 * 1024
MAX_SAMPLES = 20000
APP_DAYS = 3
SHORTCUT_DAYS = 31
STATUS_DAYS = 14
APP_MODE = "phone-push"
SHORTCUT_MODE = "phone-shortcut"
SHORTCUT_SOURCE = "快捷指令"
_SAMPLE_NS = uuid.UUID("5c6f0a52-4d1e-4b7e-9f39-2f7f5b1c9a10")
_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})-([A-Za-z]+)\.json")
_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")


class UploadError(ValueError):
    """Rejected upload; the message is safe to show on the phone."""


class Forbidden(UploadError):
    pass


def _key() -> bytes:
    raw = os.environ.get("HEALTHSYNC_ENCRYPTION_KEY") or os.environ.get("HEALTH_ENCRYPTION_KEY", "")
    try:
        key = base64.b64decode(raw, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != 32:
        raise SystemExit("缺少有效 32 字节缓存密钥（HEALTHSYNC_ENCRYPTION_KEY / HEALTH_ENCRYPTION_KEY）")
    return key


def _allowed_metrics() -> frozenset[str]:
    text = os.environ.get("HEALTHSYNC_ALLOWED_TYPES", "")
    chosen = {item for item in text.split(",") if item} if text else set(UNITS)
    return frozenset(chosen & set(UNITS))


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not 10 <= len(value) <= 50:
        raise UploadError("时间格式无效，请用 ISO 8601（含时区）")
    try:
        result = datetime.fromisoformat(value.strip())
    except ValueError:
        raise UploadError("时间格式无效，请用 ISO 8601（含时区）") from None
    if result.tzinfo is None:
        raise UploadError("时间必须包含时区")
    return result


def _secure_directory(directory: Path) -> Path:
    directory = Path(directory).expanduser().absolute()
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        raise UploadError("缓存目录不安全")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


class PhoneCache:
    """Per-owner encrypted cache, byte-compatible with ``cache_security.py``."""

    def __init__(self, key: bytes, metrics: frozenset[str]) -> None:
        self._aead = AESGCM(key)
        self.metrics = metrics
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @staticmethod
    def _aad(owner: str, path: Path) -> bytes:
        return json.dumps(["healthsync-cache-v1", owner, path.name]).encode()

    def lock(self, owner: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(owner, threading.Lock())

    def read(self, owner: str, path: Path) -> dict[str, Any]:
        if path.is_symlink() or path.stat().st_size > 32 * 1024 * 1024:
            raise UploadError("缓存文件不安全或过大")
        raw = path.read_bytes()
        if not raw.startswith(MAGIC):
            raise UploadError("已有明文缓存，拒绝覆盖")
        raw = raw[len(MAGIC):]
        try:
            obj = json.loads(self._aead.decrypt(raw[:12], raw[12:], self._aad(owner, path)))
        except (InvalidTag, ValueError, UnicodeError):
            raise UploadError("已有缓存无法用本账号解密，拒绝覆盖") from None
        if not isinstance(obj, dict):
            raise UploadError("已有缓存结构无效")
        return obj

    def write(self, owner: str, path: Path, obj: dict[str, Any]) -> None:
        nonce = os.urandom(12)
        payload = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        data = MAGIC + nonce + self._aead.encrypt(nonce, payload, self._aad(owner, path))
        fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _locked(self, owner: str, directory: Path, action: Callable[[Path], Any]) -> Any:
        directory = _secure_directory(directory)
        with self.lock(owner):
            fd = os.open(directory / ".sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                return action(directory)

    # -- App snapshots --------------------------------------------------------

    def store_app(self, owner: str, directory: Path, obj: Any, now: datetime) -> dict[str, Any]:
        envelope = validate_app(obj, self.metrics, now)

        def action(folder: Path) -> None:
            target = folder / f'{envelope["day"]}-{envelope["type"]}.json'
            if target.exists():
                previous = self.read(owner, target)
                if not envelope["samples"] and previous.get("samples"):
                    raise UploadError("空快照无法区分权限撤回与删除，已保留旧数据")
                exported = previous.get("exportedAt")
                if isinstance(exported, str) and _timestamp(exported) > _timestamp(envelope["exportedAt"]):
                    raise UploadError("拒绝旧快照覆盖新数据")
            self.write(owner, target, envelope)

        self._locked(owner, directory, action)
        return {"status": "ok", "day": envelope["day"], "type": envelope["type"],
                "receivedAt": now.isoformat(), "samplesStored": len(envelope["samples"])}

    # -- Shortcut uploads -----------------------------------------------------

    def store_shortcut(self, owner: str, directory: Path, obj: Any, now: datetime) -> dict[str, Any]:
        metric, by_day = parse_shortcut(obj, self.metrics, now)
        stored: dict[str, int] = {}
        kept: list[str] = []

        def action(folder: Path) -> None:
            for day, samples in sorted(by_day.items()):
                target = folder / f"{day}-{metric}.json"
                existing: list[dict[str, Any]] = []
                if target.exists():
                    previous = self.read(owner, target)
                    if previous.get("mode") != SHORTCUT_MODE:
                        # A full-day App/Mac snapshot already covers this day; mixing sources
                        # would double count additive metrics, so the richer snapshot wins.
                        kept.append(day)
                        continue
                    existing = [s for s in previous.get("samples") or [] if isinstance(s, dict)]
                merged = _merge(existing, samples)
                start = datetime.combine(date.fromisoformat(day), time(), _offset_of(samples))
                self.write(owner, target, {
                    "version": 1, "day": day, "type": metric, "exportedAt": now.isoformat(),
                    "mode": SHORTCUT_MODE, "rangeStart": start.isoformat(),
                    "rangeEnd": (start + timedelta(days=1)).isoformat(), "samples": merged,
                })
                stored[day] = len(samples)

        self._locked(owner, directory, action)
        received = sum(len(v) for v in by_day.values())
        message = f"已收到 {received} 条{LABELS[metric]}"
        if kept:
            message += f"；{'、'.join(kept)} 已有 App 同步的完整数据，未覆盖"
        return {"status": "ok", "type": metric, "received": received, "stored": stored,
                "keptAppDays": kept, "message": message}

    # -- Status ---------------------------------------------------------------

    def status(self, owner: str, directory: Path, today: date) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if directory.is_dir() and not directory.is_symlink():
            oldest = (today - timedelta(days=STATUS_DAYS - 1)).isoformat()
            for path in sorted(directory.glob("????-??-??-*.json"), reverse=True):
                match = _FILE.fullmatch(path.name)
                if match is None or match.group(1) < oldest or match.group(2) not in UNITS:
                    continue
                try:
                    obj = self.read(owner, path)
                except (UploadError, OSError):
                    items.append({"day": match.group(1), "type": match.group(2), "error": "unreadable"})
                    continue
                items.append({
                    "day": match.group(1), "type": match.group(2), "label": LABELS[match.group(2)],
                    "samples": len(obj.get("samples") or []), "mode": obj.get("mode") or "",
                    "exportedAt": obj.get("exportedAt") or "",
                })
        return {"items": items, "metrics": sorted(self.metrics)}


# ----------------------------------------------------------------- validation


def validate_app(obj: Any, metrics: frozenset[str], now: datetime) -> dict[str, Any]:
    """Same rules as the original Mac receiver; the device is identified by its token instead."""
    fields = {"version", "deviceID", "day", "type", "rangeStart", "rangeEnd", "exportedAt", "samples"}
    if not isinstance(obj, dict) or set(obj) != fields or obj["version"] != 1:
        raise UploadError("上传结构无效")
    if not isinstance(obj["deviceID"], str) or len(obj["deviceID"]) > 100:
        raise UploadError("设备标识无效")
    metric = obj["type"]
    if metric not in metrics:
        raise Forbidden("该指标未授权上传")
    start, end, exported = (_timestamp(obj[x]) for x in ("rangeStart", "rangeEnd", "exportedAt"))
    if not 0 < (end - start).total_seconds() <= 90000 or start.date().isoformat() != obj["day"]:
        raise UploadError("日期边界无效")
    if not now - timedelta(days=APP_DAYS) <= start <= now + timedelta(minutes=5):
        raise UploadError(f"只接受最近 {APP_DAYS} 天的日快照")
    if abs((now - exported).total_seconds()) > 300:
        raise UploadError("上传时间过期或手机时钟不准")
    samples = obj["samples"]
    if not isinstance(samples, list) or len(samples) > MAX_SAMPLES:
        raise UploadError("样本数量超限")
    by_id: dict[str, dict[str, Any]] = {}
    sample_fields = {"id", "type", "value", "unit", "startDate", "endDate", "sourceName", "metadata"}
    for row in samples:
        if not isinstance(row, dict) or not set(row) <= sample_fields:
            raise UploadError("样本结构无效")
        try:
            sample_id = str(uuid.UUID(str(row.get("id"))))
        except ValueError:
            raise UploadError("样本 ID 无效") from None
        if row.get("type") != metric or row.get("unit") != UNITS[metric]:
            raise UploadError("指标或单位不一致")
        value = row.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise UploadError("样本数值无效")
        first, last = _timestamp(row.get("startDate")), _timestamp(row.get("endDate"))
        if not start <= first < end or first > last or last > now + timedelta(minutes=5):
            raise UploadError("样本日期越界")
        if not isinstance(row.get("sourceName"), str) or len(row["sourceName"]) > 200:
            raise UploadError("来源无效")
        metadata = row.get("metadata")
        if metadata is not None and (
            not isinstance(metadata, dict) or len(metadata) > 30
            or any(not isinstance(k, str) or not isinstance(v, str) or len(k) > 100 or len(v) > 1000
                   for k, v in metadata.items())
        ):
            raise UploadError("样本元信息无效")
        if sample_id in by_id and by_id[sample_id] != row:
            raise UploadError("重复 ID 的样本内容冲突")
        by_id[sample_id] = row
    return {"version": 1, "day": obj["day"], "type": metric, "exportedAt": exported.isoformat(),
            "mode": APP_MODE, "rangeStart": start.isoformat(), "rangeEnd": end.isoformat(),
            "samples": sorted(by_id.values(), key=lambda x: (x["startDate"], x["id"]))}


def _sleep_code(text: str) -> int | None:
    value = text.strip().lower().replace(" ", "").replace("_", "")
    if value in {"0", "1", "2", "3", "4", "5"}:
        return int(value)
    for code, words in (
        (5, ("rem", "快速眼动", "快速动眼")),
        (4, ("deep", "深度", "深睡")),
        (3, ("core", "核心", "浅睡", "轻度")),
        (2, ("awake", "清醒", "醒着")),
        (0, ("inbed", "卧床", "在床")),
        (1, ("asleep", "睡眠", "睡着", "入睡")),
    ):
        if any(word in value for word in words):
            return code
    return None


def _number(raw: Any) -> float:
    if isinstance(raw, bool):
        raise UploadError("数值无效")
    if isinstance(raw, (int, float)):
        value = float(raw)
    else:
        text = str(raw).strip().replace("\u00a0", "").replace(" ", "")
        if re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d+)?", text):
            text = text.replace(",", "")
        match = _NUMBER.match(text)
        if match is None:
            raise UploadError(f"数值无效：{text[:20]}")
        value = float(match.group())
    if not math.isfinite(value) or value < 0 or value > 1e7:
        raise UploadError("数值超出范围")
    return value


def _convert(metric: str, value: float, unit: str) -> float:
    """Shortcuts report the Health app's display units; store the units the App uses."""
    unit = unit.strip().lower()
    if metric == "heartRateVariability" and (unit in {"ms", "毫秒"} or (not unit and value > 1.5)):
        return value / 1000
    if metric == "height" and (unit in {"cm", "厘米"} or (not unit and value > 3)):
        return value / 100
    if metric == "weight" and unit in {"lb", "lbs", "磅"}:
        return value * 0.45359237
    if metric == "weight" and unit == "斤":
        return value / 2
    if metric == "activeEnergyBurned" and unit in {"kj", "千焦"}:
        return value / 4.184
    return value


def _rows(obj: dict[str, Any]) -> list[tuple[Any, Any, Any, Any]]:
    """(value, start, end, source) from either ``lines`` text or a ``samples`` list."""
    rows: list[tuple[Any, Any, Any, Any]] = []
    if isinstance(obj.get("lines"), str):
        for line in obj["lines"].splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                raise UploadError("每行格式应为：值,开始时间,结束时间[,来源]")
            if len(parts) >= 4 and _looks_like_time(parts[-3]) and _looks_like_time(parts[-2]):
                rows.append((",".join(parts[:-3]), parts[-3], parts[-2], parts[-1]))
            else:
                rows.append((",".join(parts[:-2]), parts[-2], parts[-1], None))
    elif isinstance(obj.get("samples"), list):
        for item in obj["samples"]:
            if not isinstance(item, dict):
                raise UploadError("samples 里每一项都应是对象")
            rows.append((item.get("value"), item.get("start") or item.get("startDate"),
                         item.get("end") or item.get("endDate"), item.get("source")))
    else:
        raise UploadError("缺少 lines（文本）或 samples（列表）")
    if len(rows) > MAX_SAMPLES:
        raise UploadError("样本数量超限")
    return rows


def _looks_like_time(text: str) -> bool:
    return bool(re.match(r"\d{4}-\d{2}-\d{2}T", text))


def parse_shortcut(
    obj: Any, metrics: frozenset[str], now: datetime
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    if not isinstance(obj, dict) or not set(obj) <= {"type", "lines", "samples", "unit", "source"}:
        raise UploadError("上传结构无效：只认 type、lines/samples、unit、source")
    name = str(obj.get("type") or "").strip()
    metric = ALIASES.get(name, name)
    if metric not in UNITS:
        raise UploadError(f"不支持的指标：{name[:30]}")
    if metric not in metrics:
        raise Forbidden("该指标未授权上传")
    unit = obj.get("unit") or ""
    default_source = obj.get("source") or SHORTCUT_SOURCE
    if not isinstance(unit, str) or len(unit) > 20 or not isinstance(default_source, str):
        raise UploadError("unit / source 无效")
    oldest = now - timedelta(days=SHORTCUT_DAYS)
    by_day: dict[str, dict[str, dict[str, Any]]] = {}
    for raw_value, raw_start, raw_end, raw_source in _rows(obj):
        start, end = _timestamp(raw_start), _timestamp(raw_end)
        if start > end or end - start > timedelta(days=2):
            raise UploadError("样本起止时间无效")
        if start < oldest or end > now + timedelta(minutes=5):
            raise UploadError(f"只接受最近 {SHORTCUT_DAYS} 天、且不晚于现在的样本")
        if metric == "sleepAnalysis":
            code = _sleep_code(str(raw_value))
            if code is None:
                raise UploadError(f"无法识别的睡眠阶段：{str(raw_value)[:20]}")
            value: float | int = code
        else:
            value = round(_convert(metric, _number(raw_value), unit), 6)
        source = (raw_source or default_source).strip()[:200] or SHORTCUT_SOURCE
        key = f"{metric}|{start.astimezone(UTC).isoformat()}|{end.astimezone(UTC).isoformat()}|{source}"
        sample = {
            "id": str(uuid.uuid5(_SAMPLE_NS, key)), "type": metric, "value": value,
            "unit": UNITS[metric], "startDate": start.isoformat(), "endDate": end.isoformat(),
            "sourceName": source,
        }
        by_day.setdefault(start.date().isoformat(), {})[sample["id"]] = sample
    if not by_day:
        raise UploadError("没有样本：请确认快捷指令找到了健康数据")
    return metric, {day: list(items.values()) for day, items in by_day.items()}


def _merge(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same start/end/source replaces the older value (an hourly total keeps growing)."""
    by_id = {str(s.get("id")): s for s in existing}
    by_id.update({s["id"]: s for s in incoming})
    return sorted(by_id.values(), key=lambda s: (str(s.get("startDate")), str(s.get("id"))))


def _offset_of(samples: list[dict[str, Any]]):
    return datetime.fromisoformat(samples[0]["startDate"]).tzinfo or UTC


# ----------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    cache: PhoneCache
    server_version = "StewardPhoneUpload/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: HTTPStatus, body: dict[str, Any]) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _target(self) -> tuple[str, Path] | None:
        identity = identity_from_headers(self.headers)
        if identity is None:
            return None
        owner = owner_for(*identity)
        directory = phone_dir_for(owner) if owner else None
        return (owner, directory) if owner and directory else None

    def do_GET(self) -> None:
        if self.path != "/api/v1/status":
            return self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        target = self._target()
        if target is None:
            return self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        owner, directory = target
        return self._send(HTTPStatus.OK, self.cache.status(owner, directory, date.today()))

    def do_POST(self) -> None:
        kind = {"/api/v1/upload": "app", "/api/v1/shortcut": "shortcut"}.get(self.path)
        if kind is None:
            return self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        target = self._target()
        if target is None or not self.headers.get(DEVICE_HEADER):
            return self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        raw = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,9}", raw) or not 0 < int(raw) <= MAX_BODY:
            return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body_limit"})
        body = self.rfile.read(int(raw))
        owner, directory = target
        now = datetime.now(UTC)
        try:
            obj = json.loads(body, parse_constant=_reject_constant)
            store = self.cache.store_app if kind == "app" else self.cache.store_shortcut
            result = store(owner, directory, obj, now)
        except Forbidden as exc:
            return self._send(HTTPStatus.FORBIDDEN, {"error": "outside_scope", "message": str(exc)})
        except UploadError as exc:
            return self._send(HTTPStatus.BAD_REQUEST,
                              {"error": "rejected", "message": str(exc), "oldCachePreserved": True})
        except (ValueError, TypeError, KeyError, RecursionError):
            return self._send(HTTPStatus.BAD_REQUEST,
                              {"error": "invalid_json", "message": "请求不是有效的 JSON",
                               "oldCachePreserved": True})
        except OSError:
            return self._send(HTTPStatus.SERVICE_UNAVAILABLE,
                              {"error": "storage", "message": "服务端写入失败，请稍后重试"})
        return self._send(HTTPStatus.OK, result)


def _reject_constant(_: str) -> Any:
    raise ValueError("invalid_number")


def make_server(host: str, port: int, cache: PhoneCache) -> ThreadingHTTPServer:
    handler = type("BoundPhoneHandler", (Handler,), {"cache": cache})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Steward phone health upload receiver")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        raise SystemExit("接收端只监听本机回环地址，对外由网关鉴权转发")
    from personal_agent.cli.wiring import load_local_env

    load_local_env()
    if os.environ.get("HEALTHSYNC_CACHE_CONSENT") != "yes":
        raise SystemExit("未配置 HEALTHSYNC_CACHE_CONSENT=yes，不接收手机健康数据")
    cache = PhoneCache(_key(), _allowed_metrics())
    server = make_server(args.host, args.port, cache)
    print(f"手机健康数据接收端：http://{args.host}:{args.port}/  指标：{','.join(sorted(cache.metrics))}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
