"""Explicitly synthetic identities, isolated profiles and deterministic demo measurements."""

import base64
import hashlib
import hmac
import os
import random
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from personal_agent.agents.health.context import HealthError
from personal_agent.agents.health.phone_data import PHONE_METRICS
from personal_agent.agents.health.phone_sharing import authorized_measurements
from personal_agent.agents.health.schemas import ProfilePatch
from personal_agent.agents.health.storage import SQLiteHealthStore

DEMO_IDENTITIES = {
    "demo-active": {
        "label": "演示用户 · 小林", "description": "28岁，规律运动，增肌目标",
        "profile": {"sex": "male", "age": 28, "height_cm": 175, "weight_kg": 70,
                    "goal": "muscle_gain", "activity": "moderate", "pregnant": False,
                    "allergies": [], "conditions": [], "medications": [], "exercise_limits": []},
        "steps": 9200, "sleep_minutes": 450, "heart_rate": 65,
    },
    "demo-office": {
        "label": "演示用户 · 小周", "description": "35岁，久坐工作，健康减脂目标",
        "profile": {"sex": "female", "age": 35, "height_cm": 162, "weight_kg": 63,
                    "goal": "fat_loss", "activity": "sedentary", "pregnant": False,
                    "allergies": ["花生"], "conditions": [], "medications": [], "exercise_limits": []},
        "steps": 3800, "sleep_minutes": 375, "heart_rate": 74,
    },
    "demo-balanced": {
        "label": "演示用户 · 老陈", "description": "52岁，轻度活动，维持健康目标",
        "profile": {"sex": "male", "age": 52, "height_cm": 168, "weight_kg": 76,
                    "goal": "maintain", "activity": "light", "pregnant": False,
                    "allergies": [], "conditions": [], "medications": [], "exercise_limits": ["避免膝部冲击"]},
        "steps": 5700, "sleep_minutes": 420, "heart_rate": 70,
    },
}


def demo_enabled() -> bool:
    return os.environ.get("HEALTH_TESTBENCH_DEMO", "yes") == "yes"


def demo_identity(identity_id: str) -> dict:
    if not demo_enabled():
        raise HealthError("模拟数据入口已被服务端关闭")
    if identity_id not in DEMO_IDENTITIES:
        raise HealthError("请选择有效的演示身份")
    return DEMO_IDENTITIES[identity_id]


def demo_owner(identity_id: str) -> str:
    demo_identity(identity_id)
    return "testbench-synthetic:v1:" + identity_id


class DemoProfiles:
    def __init__(self, repo: Path):
        self.repo = repo
        self.lock = threading.RLock()
        self._store = None

    def store(self) -> SQLiteHealthStore:
        if not demo_enabled():
            raise HealthError("模拟数据入口已被服务端关闭")
        with self.lock:
            if self._store is None:
                try:
                    raw = base64.b64decode(os.environ.get("HEALTH_ENCRYPTION_KEY", ""),
                                           altchars=b"-_", validate=True)
                except ValueError as exc:
                    raise HealthError("请配置有效的 HEALTH_ENCRYPTION_KEY") from exc
                if len(raw) != 32:
                    raise HealthError("演示档案需要环境中配置32字节 HEALTH_ENCRYPTION_KEY")
                path = self.repo / "artifacts/testbench/demo/health.sqlite3"
                real_dir = os.environ.get("HEALTH_DATA_DIR")
                if real_dir and path.resolve() == (Path(real_dir) / "health.sqlite3").resolve():
                    raise HealthError("演示档案路径不能与真实档案相同")
                key = hmac.digest(raw, b"testbench-synthetic-profiles:v1", "sha256")
                store = SQLiteHealthStore(path, key)
                for identity_id, info in DEMO_IDENTITIES.items():
                    owner = demo_owner(identity_id)
                    existing, version = store.read_profile(owner)
                    generation = store.generation(owner)
                    if not existing and version == 0 and generation == 0:
                        profile = ProfilePatch.model_validate(info["profile"]).model_dump(exclude_none=True)
                        try:
                            store.save_profile(owner, profile, 0, 0)
                        except HealthError:
                            if store.read_profile(owner)[1] == 0 and store.generation(owner) == 0:
                                raise
                self._store = store
            return self._store

    def preview(self, identity_id: str) -> dict:
        info = demo_identity(identity_id)
        store = self.store()
        profile, version = store.read_profile(demo_owner(identity_id))
        return {"identity_id": identity_id, "label": info["label"], "synthetic": True,
                "profile": profile, "profile_version": version,
                "note": "全部为合成演示数据，不来自真实用户或手机；档案独立保存，修改仍需确认。",
                "health_data": DemoPhone(identity_id).snapshot()}


class DemoPhone:
    cache_only = True
    delivery_mode = "synthetic"
    allowed_metrics = PHONE_METRICS

    def __init__(self, identity_id: str):
        self.identity_id = identity_id
        self.info = demo_identity(identity_id)
        self.owner = demo_owner(identity_id)

    def _rows(self, metric: str, day: date, now: datetime) -> list[dict]:
        seed = hashlib.sha256(f"demo-v1:{self.identity_id}:{day}:{metric}".encode()).digest()
        rng = random.Random(int.from_bytes(seed, "big"))
        stamp = datetime.combine(day, datetime.min.time(), tzinfo=now.tzinfo)
        end = min(stamp + timedelta(hours=20), now)
        if end < stamp:
            return []

        def row(value, unit, start=stamp, finish=end):
            return {"type": metric, "value": value, "unit": unit,
                    "startDate": start.isoformat(), "endDate": finish.isoformat()}

        if metric == "sleepAnalysis":
            start = stamp - timedelta(minutes=45 + rng.randint(0, 45))
            finish = start + timedelta(minutes=self.info["sleep_minutes"] + rng.randint(-20, 20))
            if finish > now:
                return []
            length = (finish - start).total_seconds() / 60
            boundaries = [start, start + timedelta(minutes=length * .2),
                          start + timedelta(minutes=length * .75), finish]
            return [row(stage, "category", boundaries[i], boundaries[i + 1])
                    for i, stage in enumerate([4, 3, 5])]
        values = {
            "steps": (self.info["steps"] + rng.randint(-600, 600), "count"),
            "heartRate": (self.info["heart_rate"] + rng.randint(-4, 8), "count/min"),
            "restingHeartRate": (self.info["heart_rate"] - 5 + rng.randint(-2, 2), "count/min"),
            "heartRateVariability": (round(38 + rng.uniform(-8, 8), 1), "ms"),
            "respiratoryRate": (round(15 + rng.uniform(-1, 1), 1), "count/min"),
            "activeEnergyBurned": (round(self.info["steps"] * .04 + rng.uniform(-20, 20)), "kcal"),
            "exerciseTime": (35 if self.identity_id == "demo-active" else 15, "min"),
            "weight": (self.info["profile"]["weight_kg"], "kg"),
            "height": (self.info["profile"]["height_cm"], "cm"),
        }
        value, unit = values[metric]
        if metric in {"steps", "activeEnergyBurned", "exerciseTime"} and day == now.date():
            value = round(value * min(1, (now - stamp).total_seconds() / (20 * 3600)))
        return [row(value, unit)]

    async def call(self, name: str, arguments: dict) -> dict:
        demo_identity(self.identity_id)
        if name != "get_health_data":
            raise HealthError("模拟数据不会连接、同步或写入手机")
        metric = arguments.get("type")
        if metric not in self.allowed_metrics:
            raise HealthError("不支持的模拟健康指标")
        start, end = date.fromisoformat(arguments["start"]), date.fromisoformat(arguments["end"])
        now = datetime.now().astimezone()
        if not 0 <= (end - start).days <= 30 or end > now.date():
            raise HealthError("模拟查询最多31天且不能查询未来")
        limit = arguments.get("limit", 1000)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise HealthError("无效的模拟查询条数")
        first = now.date() - timedelta(days=30)
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        rows = [row for day in days if day >= first for row in self._rows(metric, day, now)]
        return {"mode": "synthetic-demo", "source": "synthetic_demo", "synthetic": True,
                "generatedAt": now.isoformat(), "lastSuccessfulSync": None,
                "count": len(rows), "returned": min(limit, len(rows)), "samples": rows[:limit],
                "coverage": [day.isoformat() for day in days if day >= first],
                "rangeComplete": start >= first, "truncated": len(rows) > limit,
                "note": "按演示身份合成的健康记录，生成时间不是手机同步时间，不能作为真实健康判断。"}

    def snapshot(self) -> dict:
        now = datetime.now().astimezone()
        today = now.date()
        return {"generated_at": now.isoformat(), "available_days": 31,
                "metrics": {metric: authorized_measurements(metric, self._rows(metric, today, now), 20)
                            for metric in sorted(PHONE_METRICS)}}
