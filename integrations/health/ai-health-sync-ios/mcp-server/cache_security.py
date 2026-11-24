"""Encrypted, purpose-scoped local HealthKit cache. No credentials in output."""
import base64
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"HEALTHSYNC-AESGCM-V1\n"
DEFAULT_TYPES = {"steps", "heartRate", "restingHeartRate", "heartRateVariability",
                 "respiratoryRate", "sleepAnalysis", "activeEnergyBurned"}
ALL_TYPES = DEFAULT_TYPES | {"weight", "height", "bodyMassIndex", "exerciseTime", "workouts",
    "standHours", "distanceWalkingRunning", "distanceCycling", "flightsClimbed",
    "basalEnergyBurned", "bloodPressureSystolic", "bloodPressureDiastolic", "bloodOxygen",
    "bodyTemperature", "vo2Max", "bodyFatPercentage", "leanBodyMass",
    "walkingHeartRateAverage", "sleepInBed", "sleepAsleep", "sleepAwake", "sleepREM",
    "sleepCore", "sleepDeep"}


class CacheError(ValueError):
    pass


def allowed_types():
    text = os.environ.get("HEALTHSYNC_ALLOWED_TYPES")
    values = set(text.split(",")) if text else DEFAULT_TYPES.copy()
    if not values <= ALL_TYPES:
        raise CacheError("缓存指标授权配置无效")
    return values


def require_access():
    if os.environ.get("HEALTHSYNC_CACHE_CONSENT") != "yes":
        raise CacheError("尚未明确同意本地缓存访问与保存，请配置HEALTHSYNC_CACHE_CONSENT=yes")
    owner = os.environ.get("HEALTHSYNC_OWNER_ID", "")
    if not owner or len(owner) > 200:
        raise CacheError("缺少可信缓存用户HEALTHSYNC_OWNER_ID")
    return owner


def cipher():
    try:
        raw = os.environ.get("HEALTHSYNC_ENCRYPTION_KEY") or os.environ.get("HEALTH_ENCRYPTION_KEY", "")
        key = base64.b64decode(raw, altchars=b"-_", validate=True)
        if len(key) != 32:
            raise ValueError()
        return AESGCM(key)
    except ValueError:
        raise CacheError("缺少有效32字节缓存加密密钥，不允许明文读写") from None


def aad(path):
    return json.dumps(["healthsync-cache-v1", require_access(), Path(path).name]).encode()


def encode_file(path, obj):
    nonce = os.urandom(12)
    payload = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
    return MAGIC + nonce + cipher().encrypt(nonce, payload, aad(path))


def read_file(path):
    path = Path(path)
    if path.is_symlink() or path.stat().st_size > 32 * 1024 * 1024:
        raise CacheError("缓存文件不安全或过大")
    raw = path.read_bytes()
    if not raw.startswith(MAGIC):
        raise CacheError("检测到旧明文缓存，请单独迁移或清除；不会自动加载或覆盖")
    raw = raw[len(MAGIC):]
    try:
        return json.loads(cipher().decrypt(raw[:12], raw[12:], aad(path)))
    except (InvalidTag, ValueError, UnicodeError):
        raise CacheError("缓存密钥/用户不匹配或文件损坏，拒绝读取") from None


def secure_directory(directory):
    directory = Path(directory).expanduser().absolute()
    if any(p.is_symlink() for p in (directory, *directory.parents)):
        raise CacheError("缓存目录不可使用符号链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory
