"""Periodically sync an already paired phone, strictly through its USB interface."""
import argparse
import fcntl
import ipaddress
import json
import os
import plistlib
import re
import shutil
import socket
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from cache_security import allowed_types, cipher, read_file, require_access, secure_directory
from local_sync import SyncError, atomic_json, check_setup, data_dir, sync

LABEL = "local.healthsync.usb-autosync"
STATUS_FILE = ".usb-auto-status.json"


class USBError(SyncError):
    pass


def usb_interfaces(tree):
    result = set()

    def visit(node, phone=False, ncm=False):
        if not isinstance(node, dict):
            return
        phone = phone or (node.get("IOObjectClass") == "IOUSBHostDevice"
                          and node.get("IORegistryEntryName") == "iPhone")
        ncm = ncm or (phone and node.get("IOObjectClass") == "AppleUSBNCMData")
        name = node.get("BSD Name")
        if phone and ncm and isinstance(name, str) and re.fullmatch(r"en\d+", name):
            result.add(name)
        for child in node.get("IORegistryEntryChildren", []):
            visit(child, phone, ncm)

    for root in tree if isinstance(tree, list) else [tree]:
        visit(root)
    return result


def connected_usb_interfaces():
    result = subprocess.run(["/usr/sbin/ioreg", "-a", "-l", "-p", "IOService"],
                            capture_output=True, timeout=12, check=True)
    return usb_interfaces(plistlib.loads(result.stdout))


def paired_endpoint():
    if os.environ.get("HEALTHSYNC_DELIVERY_MODE") != "pull":
        raise USBError("需明确启用pull模式，不能静默切换手机取数方式")
    path = Path.home() / ".healthsync/config.json"
    directory = path.parent
    for item in (directory, path):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise USBError("配对配置权限不安全")
    if not path.is_file() or path.stat().st_size > 8000:
        raise USBError("配对配置无效")
    config = json.loads(path.read_text())
    host = config.get("host", "")
    match = re.fullmatch(r"\[([^%\[\]]+)%25(en\d+)\]", host)
    if not match or not ipaddress.IPv6Address(match[1]).is_link_local:
        raise USBError("只允许已配对且明确绑定USB接口的IPv6地址")
    if host != os.environ.get("HEALTHSYNC_PAIRED_HOST"):
        raise USBError("手机地址与精确白名单不一致")
    return config, str(ipaddress.IPv6Address(match[1])), match[2]


def dns_query(arguments, timeout=2):
    process = subprocess.Popen(["/usr/bin/dns-sd", *arguments], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            output, _ = process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate(timeout=2)
    if len(output) > 131072:
        raise USBError("USB服务发现结果过大")
    return output


def browse_names(output, index):
    pattern = rf"\bAdd\s+\d+\s+{index}\s+local\.\s+_healthsync\._tcp\.\s+(.+)$"
    names = []
    for line in output.splitlines():
        match = re.search(pattern, line)
        if match and 0 < len(match[1]) <= 200 and match[1] not in names:
            names.append(match[1])
    return names[:6]


def resolved_service(output, index):
    for line in output.splitlines():
        match = re.search(r"can be reached at ([\w.-]+):(\d+) \(interface (\d+)\)", line)
        if match and int(match[3]) == index and 1 <= int(match[2]) <= 65535:
            return match[1], int(match[2])
    return None


def addresses_match(output, address, index, interface):
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 7 or fields[1] != "Add" or fields[3] != str(index):
            continue
        candidate = fields[5]
        ip, separator, zone = candidate.partition("%")
        try:
            same = ipaddress.ip_address(ip) == ipaddress.ip_address(address)
        except ValueError:
            continue
        if same and (not separator or zone in (interface, str(index))):
            return True
    return False


def discover_port(address, interface):
    index = socket.if_nametoindex(interface)
    names = browse_names(dns_query(["-i", interface, "-B", "_healthsync._tcp", "local."]), index)
    for name in names:
        service = resolved_service(dns_query(["-i", interface, "-L", name,
                                             "_healthsync._tcp", "local."]), index)
        if service is None:
            continue
        hostname, port = service
        addresses = dns_query(["-i", interface, "-G", "v6", hostname])
        if addresses_match(addresses, address, index, interface):
            return port
    return None


def reconnect(cli, port):
    result = subprocess.run([str(cli), "reconnect-port", "--port", str(port)],
                            check=False, capture_output=True, text=True, timeout=12)
    if result.returncode:
        if re.search(r"HTTP (401|403)\b", result.stderr):
            raise USBError("pairing_required")
        raise USBError("connection_failed")
    try:
        if json.loads(result.stdout).get("status") != "ok":
            raise USBError("connection_failed")
    except ValueError:
        raise USBError("connection_failed") from None


def cycle(cli, metrics, directory):
    require_access()
    cipher()
    check_setup(cli)
    _, address, interface = paired_endpoint()
    if interface not in connected_usb_interfaces():
        return {"status": "waiting_usb", "note": "请连接原已配对手机的USB数据线"}
    port = discover_port(address, interface)
    if port is None:
        return {"status": "waiting_phone", "note": "请解锁手机并在App前台开启共享"}
    if interface not in connected_usb_interfaces():
        return {"status": "waiting_usb", "note": "USB已断开"}
    reconnect(cli, port)
    if interface not in connected_usb_interfaces():
        return {"status": "waiting_usb", "note": "USB已断开"}
    outcomes = {}
    files_written = samples_written = 0
    for metric in metrics:
        if interface not in connected_usb_interfaces():
            outcomes[metric] = {"status": "waiting_usb"}
            continue
        try:
            result = sync(days=2 if metric == "sleepAnalysis" else 1, types=[metric],
                          timeout=15, cli=cli, directory=directory)
        except (SyncError, OSError, ValueError, subprocess.SubprocessError):
            outcomes[metric] = {"status": "sync_failed"}
            continue
        outcomes[metric] = {"status": "ok", "samplesWritten": result["samplesWritten"]}
        files_written += result["filesWritten"]
        samples_written += result["samplesWritten"]
    succeeded = sum(item["status"] == "ok" for item in outcomes.values())
    return {"status": "ok" if succeeded == len(metrics) else "partial" if succeeded else "sync_failed",
            "filesWritten": files_written, "samplesWritten": samples_written,
            "completedAt": datetime.now(UTC).isoformat(timespec="seconds"), "perMetric": outcomes}


def run_once(metrics):
    require_access()
    cipher()
    if not metrics or not set(metrics) <= allowed_types():
        raise USBError("自动同步指标超出授权")
    directory = secure_directory(data_dir())
    cli = Path(os.environ.get("HEALTHSYNC_CLI", ""))
    fd = os.open(directory / ".usb-auto.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy"}
        try:
            state = cycle(cli, metrics, directory)
        except USBError as error:
            code = str(error) if str(error) in {"pairing_required", "connection_failed"} else "configuration_error"
            state = {"status": code}
        except SyncError:
            state = {"status": "sync_failed", "note": "旧缓存保留，请核对手机权限及共享状态"}
        except (OSError, ValueError, subprocess.SubprocessError):
            state = {"status": "configuration_error", "note": "检查USB接口、配对配置、钥匙串与依赖"}
        state["checkedAt"] = datetime.now(UTC).isoformat(timespec="seconds")
        state["metrics"] = metrics
        atomic_json(directory / STATUS_FILE, state)
        return state


def service_path():
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def install(env_file, metrics):
    env_file = env_file.expanduser().absolute()
    info = env_file.lstat()
    if env_file.is_symlink() or not env_file.is_file() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise USBError("仅接受当前用户权限600的可信env文件")
    uv = shutil.which("uv")
    if uv is None:
        raise USBError("找不到uv")
    path = service_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise USBError("已有自动同步服务，不覆盖；先显式卸载")
    log_dir = secure_directory(env_file.parent / ".local/usb-autosync")
    for name in ("stdout.log", "stderr.log"):
        fd = os.open(log_dir / name, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    configuration = {
        "Label": LABEL,
        "ProgramArguments": [str(Path(uv).resolve()), "run", "--offline", "--env-file", str(env_file),
                             "python", str(Path(__file__).resolve()), "--once", "--types", ",".join(metrics)],
        "WorkingDirectory": str(env_file.parent),
        "RunAtLoad": True,
        "StartInterval": 60,
        "ProcessType": "Background",
        "StandardOutPath": str(log_dir / "stdout.log"),
        "StandardErrorPath": str(log_dir / "stderr.log"),
    }
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        plistlib.dump(configuration, handle)
    result = subprocess.run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
                            check=False, capture_output=True)
    if result.returncode:
        path.unlink()
        raise USBError("启动服务失败，已撤销新建plist")
    print("USB自动同步已启用：登录Mac后每60秒检查，只同步指定授权指标；不读取剪贴板或调用模型。")


def uninstall():
    path = service_path()
    subprocess.run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], check=False, capture_output=True)
    if path.exists() and not path.is_symlink():
        path.unlink()
    print("自动同步服务已停用；未删除健康缓存、档案或配对授权。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--once", action="store_true")
    actions.add_argument("--install", type=Path, metavar="TRUSTED_ENV")
    actions.add_argument("--uninstall", action="store_true")
    actions.add_argument("--status", action="store_true")
    parser.add_argument("--types", default="steps", help="只同步明确授权指标，默认仅步数")
    args = parser.parse_args()
    metrics = list(dict.fromkeys(args.types.split(",")))
    if not metrics or any(not re.fullmatch(r"[A-Za-z]{1,40}", metric) for metric in metrics):
        parser.error("指标格式无效")
    try:
        if args.install:
            require_access()
            cipher()
            if not set(metrics) <= allowed_types():
                raise USBError("超出指标授权")
            install(args.install, metrics)
        elif args.uninstall:
            uninstall()
        elif args.status:
            require_access()
            path = data_dir() / STATUS_FILE
            print(json.dumps(read_file(path) if path.exists() else {"status": "not_started"}, ensure_ascii=False))
        else:
            print(json.dumps(run_once(metrics), ensure_ascii=False), flush=True)
    except (SyncError, OSError, ValueError, subprocess.SubprocessError):
        print("USB自动同步未完成：请检查配置、授权与服务状态；不输出密钥或健康值。", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
