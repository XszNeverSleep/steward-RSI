#!/usr/bin/env python3
"""Pull paired iPhone HealthKit data into a private local cache. No listener/cloud."""
import argparse
import fcntl
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from cache_security import (
    allowed_types,
    cipher,
    encode_file,
    read_file,
    require_access,
    secure_directory,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = Path.home() / "Library/Application Support/HealthSync/encrypted-cache"
DEFAULT_CLI = ROOT / "macOS/HealthSyncCLI/.build/release/healthsync"
DEFAULT_TYPES = ["steps", "heartRate", "restingHeartRate", "heartRateVariability",
                 "respiratoryRate", "sleepAnalysis", "activeEnergyBurned"]
PRIVATE_V4 = [ipaddress.ip_network(s) for s in
              ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8")]


class SyncError(Exception):
    pass


def data_dir():
    return Path(os.environ.get("HEALTHSYNC_DATA_DIR", str(DEFAULT_DATA_DIR))).expanduser()


def validate_host(host):
    """Only numeric LAN/link-local/loopback endpoints; never resolve a public name."""
    if not isinstance(host, str) or not host:
        raise SyncError("配对地址缺失，请重新配对。")
    text = host.strip("[]").replace("%25", "%").split("%", 1)[0]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        raise SyncError("本地同步仅接受局域网数字 IP；请重新配对手机，不使用公网域名。") from None
    allowed = (any(address in net for net in PRIVATE_V4) if address.version == 4
               else address.is_link_local or address.is_loopback)
    if not allowed:
        raise SyncError("拒绝连接公网地址。本工具只用于本地配对读取。")
    return address


def check_setup(cli):
    if not cli.is_file() or not os.access(cli, os.X_OK):
        raise SyncError("新版 healthsync 尚未构建。请在 macOS/HealthSyncCLI 执行 swift build -c release。")
    path = Path.home() / ".healthsync/config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        host = config.get("host")
        validate_host(host)
        if os.environ.get("HEALTHSYNC_ALLOW_PHONE_SYNC") != "yes":
            raise SyncError("未授权连接配对手机的局域网端点")
        if not host or host != os.environ.get("HEALTHSYNC_PAIRED_HOST"):
            raise SyncError("手机地址未被明确允许，需将当前配对数字IP填入HEALTHSYNC_PAIRED_HOST")
        port = config.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise SyncError("配对端口无效，请重新配对。")
    except (OSError, ValueError, AttributeError):
        raise SyncError("未找到有效配对，请在手机 Start Sharing 后复制配对码，再运行 healthsync scan。") from None


def atomic_json(path, obj):
    secure_directory(path.parent)
    if path.exists():
        read_file(path)
    payload = encode_file(path, obj)
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_page(cli, start, end, metric, offset, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SyncError("同步超过时间上限；已完成的文件保留，请减少日期或指标后重试。")
    command = [str(cli), "fetch", "--start", start, "--end", end, "--types", metric,
               "--format", "json", "--limit", "1000", "--offset", str(offset)]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=min(45, remaining), check=False)
    except subprocess.TimeoutExpired:
        raise SyncError("手机连接超时。请保持解锁、App 前台共享，并检查本地网络。") from None
    if result.returncode:
        # Do not forward stderr: it may include local endpoint or sensitive payloads.
        raise SyncError("手机取数失败。请检查共享状态、健康权限、局域网和配对有效期；旧缓存未删除。")
    try:
        page = json.loads(result.stdout)
    except ValueError:
        raise SyncError("同步程序输出不是 JSON，请重新构建 healthsync。") from None
    if not isinstance(page, dict) or page.get("status") != "ok":
        raise SyncError("手机未返回成功状态，可能处于锁屏或未授权。")
    if not isinstance(page.get("hasMore"), bool):
        raise SyncError("同步程序缺少分页标志，请使用当前源码构建的新版 CLI。")
    samples = page.get("samples")
    if not isinstance(samples, list):
        raise SyncError("手机样本格式不正确。")
    for sample in samples:
        if (not isinstance(sample, dict) or sample.get("type") != metric
                or not isinstance(sample.get("id"), str)
                or not isinstance(sample.get("startDate"), str)
                or not isinstance(sample.get("endDate"), str)):
            raise SyncError("手机返回了无效样本，本批未写入缓存。")
        value = sample.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise SyncError("手机样本包含无效数值，本批未写入缓存。")
    return page


def sync(days=1, types=None, timeout=90, cli=None, directory=None, *, start=None, end=None):
    if (start is None and end is None
            and (not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 7)):
        raise SyncError("days 必须在 1 到 7 之间。")
    if not 5 <= timeout <= 300:
        raise SyncError("timeout 必须在 5 到 300 秒之间。")
    metrics = list(dict.fromkeys(types if types is not None else DEFAULT_TYPES))
    if not metrics or len(metrics) > 35 or any(not isinstance(t, str) or not re.fullmatch(r"[A-Za-z]{1,40}", t) for t in metrics):
        raise SyncError("指标列表无效。")
    require_access()
    cipher()
    if not set(metrics) <= allowed_types():
        raise SyncError("请求指标超出本地同步授权范围")
    cli = Path(cli or os.environ.get("HEALTHSYNC_CLI", str(DEFAULT_CLI))).expanduser()
    check_setup(cli)
    directory = secure_directory(Path(directory) if directory is not None else data_dir())
    stamp = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    status = {"mode": "local-only", "status": "syncing", "startedAt": stamp(),
              "filesWritten": 0, "samplesWritten": 0}
    lock_path = directory / ".sync.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("已有同步正在运行，请稍后重试。") from None
        deadline = time.monotonic() + timeout
        now = datetime.now().astimezone()
        if start is not None or end is not None:
            try:
                last = date.fromisoformat(end) if isinstance(end, str) else (end or now.date())
                first = date.fromisoformat(start) if isinstance(start, str) else (start or last)
            except (TypeError, ValueError):
                raise SyncError("同步日期区间无效，请使用 YYYY-MM-DD。") from None
            if first > last or (last - first).days > 30 or last > now.date():
                raise SyncError("同步区间最多31个自然日，且不能包含未来日期。")
            day_list = [last - timedelta(days=i) for i in range((last - first).days + 1)]
            status.update(start=first.isoformat(), end=last.isoformat())
        else:
            day_list = [now.date() - timedelta(days=previous) for previous in range(days)]
        try:
            for day in day_list:
                # Derive local midnight via astimezone for each date (DST-safe).
                start = datetime.combine(day, datetime.min.time()).astimezone()
                end = datetime.combine(day + timedelta(days=1), datetime.min.time()).astimezone()
                for metric in metrics:
                    offset, by_id = 0, {}
                    while True:
                        page = read_page(cli, start.isoformat(), end.isoformat(), metric, offset, deadline)
                        for sample in page["samples"]:
                            by_id[sample["id"]] = sample
                        if not page["hasMore"]:
                            break
                        if not page["samples"]:
                            raise SyncError("手机分页未前进，本批缓存保持不变。")
                        offset += len(page["samples"])
                        if offset > 100_000:
                            raise SyncError("单日单指标样本过多，请缩小查询范围。")
                    samples = sorted(by_id.values(), key=lambda sample: (sample["startDate"], sample["id"]))
                    envelope = {"version": 1, "day": day.isoformat(), "type": metric,
                                "exportedAt": stamp(), "mode": "local-only", "samples": samples}
                    target = directory / f"{day.isoformat()}-{metric}.json"
                    # HealthKit hides read-denial as an empty result. Do not replace
                    # known data with an ambiguous empty batch (including revoke-all).
                    if not samples and target.exists():
                        try:
                            previous_data = read_file(target)
                        except (OSError, ValueError):
                            raise SyncError("已有缓存无法校验，本批停止，避免覆盖原文件。") from None
                        if previous_data.get("samples"):
                            raise SyncError("手机返回空样本，无法区分权限撤回与全部删除；已保留旧缓存，请检查授权。")
                    # Replace only completed batches, not partial pages. Same IDs
                    # are deduped and non-empty snapshots reflect HealthKit changes.
                    atomic_json(target, envelope)
                    status["filesWritten"] += 1
                    status["samplesWritten"] += len(samples)
            status.update(status="ok", completedAt=stamp())
        except SyncError as error:
            status.update(status="failed", error=str(error), completedAt=stamp())
            atomic_json(directory / ".sync-status.json", status)
            raise
        atomic_json(directory / ".sync-status.json", status)
    return status


def clear_cache(directory=None, *, confirmed=False):
    if confirmed is not True:
        raise SyncError("清理缓存必须由使用者明确确认，不允许模型自动删除")
    require_access()
    cipher()
    directory = secure_directory(Path(directory) if directory is not None else data_dir())
    fd = os.open(directory / ".sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("正在同步，先停止同步再清理") from None
        paths = list(directory.glob("????-??-??-*.json"))
        status = directory / ".sync-status.json"
        if status.exists():
            paths.append(status)
        for path in paths:
            read_file(path)
        for path in paths:
            path.unlink()
    return {"clearedFiles": len(paths), "scope": "local_healthkit_cache_only"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=1)
    parser.add_argument("--types", default=",".join(DEFAULT_TYPES))
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--watch", action="store_true", help="前台循环拉取；Ctrl+C 停止，不安装开机任务")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--diagnose", action="store_true", help="检查程序/配对配置，不连接手机或读取健康数据")
    parser.add_argument("--clear-cache", action="store_true", help="删除本地加密手机缓存，不删除手机健康数据")
    parser.add_argument("--confirm-clear", choices=["yes"])
    args = parser.parse_args()
    if args.clear_cache:
        print(json.dumps(clear_cache(confirmed=args.confirm_clear == "yes")))
        return 0
    if args.interval < 30:
        parser.error("interval 至少 30 秒")
    if args.diagnose:
        try:
            check_setup(Path(os.environ.get("HEALTHSYNC_CLI", str(DEFAULT_CLI))))
            print("程序和本地配对地址有效。是否在线、授权及配对 token 有效性仍需真实连接验证。")
        except SyncError as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0
    while True:
        try:
            print(json.dumps(sync(args.days, args.types.split(","), args.timeout), ensure_ascii=False))
            code = 0
        except SyncError as error:
            print(str(error), file=sys.stderr)
            code = 1
        if not args.watch:
            return code
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
