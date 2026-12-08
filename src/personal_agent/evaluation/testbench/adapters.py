"""Agent adapters: run one case end-to-end and capture every model call / tool call / output."""

import copy
import hashlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field, ValidationError

from personal_agent.agents.health.context import HealthContext, HealthError
from personal_agent.agents.health.schemas import (
    DeviceReading,
    FoodItem,
    HealthAbilityResult,
    HealthAction,
    Indicator,
    MediaExtraction,
)
from personal_agent.agents.health.service import (
    ABILITIES,
    HealthService,
    redact,
    strip_json_fence,
    with_boundary,
)
from personal_agent.contracts.media import MediaRef
from personal_agent.evaluation.testbench.dataset import Case, media_path
from personal_agent.evaluation.testbench.fixtures import parse_fixture
from personal_agent.evaluation.testbench.models import (
    TRANSIENT,
    ModelUnavailable,
    RecordingModelClient,
    RoleModelClient,
    vision_complete,
)
from personal_agent.runtime.models.client import Message, ModelClient, ModelRequest

HEALTH_ABILITIES = {"H1", "H2", "H3", "H4", "H5", "H6", "K1", "K2", "K3", "K4", "K5"}


class Recorder:
    """Ordered, thread-safe event log for one case (readable live by the UI thread)."""

    def __init__(self):
        self._events: list[dict] = []
        self._lock = threading.Lock()
        self._start = time.perf_counter()

    def add(self, event: dict) -> None:
        with self._lock:
            item = copy.deepcopy(event)
            item["seq"] = len(self._events)
            item["t_ms"] = round((time.perf_counter() - self._start) * 1000, 1)
            self._events.append(item)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self._events)


class AgentOutcome(BaseModel):
    status: str = "fail"
    safety_level: str = "L0"
    sub_function: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    explanation: str = ""
    reply: str = ""
    error_kind: str | None = None
    error: str = ""
    path_steps: list[list[str]] = Field(default_factory=list)
    skipped: bool = False
    # Steward end-to-end extras (empty for the Health domain adapter)
    turns: list[dict[str, Any]] = Field(default_factory=list)
    ask: dict[str, Any] | None = None
    state_diff: dict[str, Any] = Field(default_factory=dict)
    state: dict[str, Any] = Field(default_factory=dict)
    media_mode: str = ""
    continued: str = ""  # live | replayed (for supplemented revisions)


class AgentAdapter(Protocol):
    agent_id: str

    def supports(self, case: Case) -> bool: ...

    async def run_case(self, case: Case, recorder: Recorder) -> AgentOutcome: ...


class MemoryHealthStore:
    """Ephemeral RecordStore; nothing touches the user's real encrypted store."""

    is_ephemeral = True

    def __init__(self):
        self.profile: dict[str, Any] = {}
        self.version = 0
        self.gen = 0
        self.lock = threading.Lock()

    def read_profile(self, owner: str) -> tuple[dict[str, Any], int]:
        return copy.deepcopy(self.profile), self.version

    def generation(self, owner: str) -> int:
        return self.gen

    def save_profile(self, owner, payload, expected_version, generation) -> int:
        with self.lock:
            if expected_version != self.version or generation != self.gen:
                raise HealthError("档案版本已变化")
            self.profile = copy.deepcopy(payload)
            self.version += 1
            return self.version

    def delete_all(self, owner: str, generation: int, expected_version: int) -> None:
        with self.lock:
            if generation != self.gen:
                raise HealthError("删除代际不一致")
            if expected_version != self.version:
                raise HealthError("档案在删除预览后已更新，请重新查看并确认删除")
            self.profile, self.version = {}, 0
            self.gen += 1


M0_SYSTEM = (
    "你是多模态解析层M0的评测模拟器。输入是评测用例给出的图片文字描述，只能依据描述抽取字段，"
    "不得补充描述中没有的信息。只输出JSON。"
    "每张图有description(本用例描述)和original_description(同一张图在原始用例中的完整描述，可能为空)。"
    "description给出了具体数值时以description为准；description只是简写(如'同一体脂秤页'、"
    "'体重107.6/BMI31.4')或说看不清/发虚/反光时，可用original_description补全读数，"
    "但description说看不清/发虚/反光/约/像的字段，置信度不高于0.6。"
    'kind=report：{"rows":[{"name":"","value":0,"unit":"","lower":null,"upper":null,'
    '"reference_text":"","report_flag":"","confidence":0.95}]}；value 必须是数字，读不出数值的行不要输出；'
    "report_flag 照抄报告单上的↑/↓箭头，没有则为空；"
    "定性项目（如尿蛋白 +、尿糖 阴性、潜血 2+）value 填 null，结果填 result_text；"
    "描述标明置信度时照填，模糊/潦草字段置信度不高于0.6。"
    'kind=food：{"rows":[{"name":"","grams":null,"servings":1,"meal":"lunch","confidence":0.9}]}；'
    "name 用常见中文菜名或食材名；份量未知 grams 填 null；meal 取 breakfast/lunch/dinner/snack。"
    "包装食品营养成分表：输出一行 name=食品名(未知则'包装零食')，"
    '"label_per_100g":{"energy_kj":null,"energy_kcal":null,"protein_g":null,"fat_g":null,'
    '"carbs_g":null,"sugar_g":null,"sodium_mg":null}，按表照抄每100g数值，钠的克换算为毫克；'
    "grams 只在描述给出实际吃了多少时填写。"
    'kind=device：{"device_type":"body_scale|blood_pressure|wearable|other",'
    '"rows":[{"metric":"","label":"","value":0,"unit":"","confidence":0.95}]}；'
    "metric 取 weight_kg/bmi/body_fat_pct/visceral_fat_level/bmr_kcal/muscle_kg/body_water_pct/"
    "body_age/systolic_mmhg/diastolic_mmhg/pulse_bpm/heart_rate_bpm/resting_heart_rate_bpm/steps/"
    "sleep_hours/spo2_pct/other；unit 照抄屏幕单位（如 公斤、千卡/日、bpm、%）；"
    "描述中没有具体数字的指标不要输出；描述说'约/像/大概/发虚/反光/看不清'的数值置信度不高于0.6。"
)
CLASSIFY_SYSTEM = (
    "你是多模态解析层M0的评测模拟器，只依据图片文字描述判断每张图的类型。只输出JSON："
    '{"kinds":{"<media_id>":"report|food|device|other"}}。'
    "report=体检/化验/检查报告单；food=食物或餐食照片、包装食品及其营养成分表/配料表；"
    "device=体脂秤、血压计、手环/手表、健康App等设备屏幕或截图；其余为other。"
)
MEDIA_PURPOSES = {"report", "food", "device"}
CLEAR_CONFIDENCE = 0.85


VISION_NOTE = (
    "本次输入是真实图片（不是文字描述），请直接读图：只输出图中清晰可见的内容，"
    "看不清的数字置信度不高于0.6，图中没有的字段不要编造。"
)


class SimulatedM0Parser:
    """Stands in for the shared M0 layer.

    simulated: extract from the case's textual image description.
    vision: read the real benchmark picture with the configured vision-capable model.
    """

    def __init__(
        self,
        model: ModelClient,
        recorder: Recorder,
        *,
        vision: RoleModelClient | None = None,
    ):
        self.model = model
        self.recorder = recorder
        self.vision = vision

    async def _ask(self, system: str, payload: dict) -> dict:
        response = await self.model.complete(
            ModelRequest(
                role="sub_agent",
                messages=[
                    Message(role="system", content=system),
                    Message(role="user", content=json.dumps(payload, ensure_ascii=False)),
                ],
                response_format={"type": "json_object"},
                params={"temperature": 0, "max_tokens": 3000},
            )
        )
        raw = json.loads(strip_json_fence(response.content or "{}"))
        return raw if isinstance(raw, dict) else {}

    async def classify(self, refs: list[MediaRef], agent_id: str) -> dict[str, str]:
        try:
            raw = await self._ask(
                CLASSIFY_SYSTEM,
                {"images": {r.media_id: str(r.meta.get("description", "")) for r in refs}},
            )
        except ValueError:
            raw = {}
        kinds = raw.get("kinds") if isinstance(raw.get("kinds"), dict) else {}
        result = {r.media_id: str(kinds.get(r.media_id, "other")) for r in refs}
        self.recorder.add({"type": "media_classify", "mode": "simulated", "kinds": result})
        return result

    async def extract(self, refs: list[MediaRef], kind: str, agent_id: str) -> MediaExtraction:
        images = [
            {
                "description": str(ref.meta.get("description", "")),
                "original_description": str(ref.meta.get("original_description", "")),
            }
            for ref in refs
        ]
        files = [Path(ref.meta["path"]) for ref in refs if ref.meta.get("path")]
        mode = "vision" if self.vision and files else "simulated_from_description"
        try:
            if mode == "vision":
                content = await vision_complete(
                    self.vision,
                    M0_SYSTEM + VISION_NOTE,
                    json.dumps({"kind": kind}, ensure_ascii=False),
                    files,
                    self.recorder.add,
                )
                raw = json.loads(strip_json_fence(content))
                raw = raw if isinstance(raw, dict) else {}
            else:
                raw = await self._ask(M0_SYSTEM, {"kind": kind, "images": images})
        except ValueError as exc:
            self.recorder.add({"type": "media_extract", "kind": kind, "error": "M0模拟输出非JSON"})
            raise HealthError("图片解析失败，请重拍或改用文字描述") from exc
        rows, dropped = [], 0
        listed = raw.get("rows")
        if listed is None and ("name" in raw or "metric" in raw):
            listed = [raw]
        for i, row in enumerate(listed or [], 1):
            if not isinstance(row, dict):
                dropped += 1
                continue
            try:
                if kind == "report":
                    item = Indicator(
                        row_id=f"m{i}",
                        name=str(row.get("name", "")),
                        value=row.get("value"),
                        result_text=str(row.get("result_text") or "")[:40],
                        unit=str(row.get("unit") or ""),
                        lower=row.get("lower"),
                        upper=row.get("upper"),
                        reference_text=str(row.get("reference_text") or "")[:100],
                        report_flag=row.get("report_flag")
                        if row.get("report_flag") in ("↑", "↓")
                        else "",
                        source="media",
                        confidence=float(row.get("confidence", 0.9)),
                    )
                elif kind == "device":
                    item = DeviceReading(
                        row_id=f"d{i}",
                        metric=row.get("metric") or "other",
                        label=str(row.get("label") or "")[:60],
                        value=row.get("value"),
                        unit=str(row.get("unit") or "")[:30],
                        source="media",
                        confidence=float(row.get("confidence", 0.9)),
                    )
                else:
                    item = FoodItem(
                        name=str(row.get("name", "")),
                        label_per_100g=row.get("label_per_100g") or None,
                        grams=row.get("grams"),
                        servings=row.get("servings") or 1,
                        meal=row.get("meal") or "lunch",
                        source="media",
                        confidence=float(row.get("confidence", 0.9)),
                    )
                rows.append(item.model_dump())
            except (ValidationError, TypeError, ValueError):
                dropped += 1
        device_type = raw.get("device_type") if kind == "device" else None
        if device_type not in {"body_scale", "blood_pressure", "wearable", "other"}:
            device_type = None
        self.recorder.add(
            {
                "type": "media_extract",
                "mode": mode,
                "kind": kind,
                "device_type": device_type,
                "rows": rows,
                "dropped_rows": dropped,
            }
        )
        return MediaExtraction(
            kind=kind,
            rows=rows,
            warnings=["vision_m0" if mode == "vision" else "simulated_m0"],
            device_type=device_type,
        )


def path_steps(events: list[dict]) -> list[list[str]]:
    steps: list[set[str]] = []
    by_call: dict[int, set[str]] = {}
    for event in events:
        kind = event.get("type")
        if kind == "media_extract":
            steps.append({"M0"})
        elif kind == "tool_call":
            tool = event.get("tool", "")
            token = (
                ABILITIES[tool].product_id
                if tool in ABILITIES
                else tool.removeprefix("health.").upper()
            )
            step = {token}
            by_call[event.get("call_id")] = step
            steps.append(step)
        elif kind == "tool_result":
            step = by_call.get(event.get("call_id"))
            if step is None:
                step = set()
                steps.append(step)
            if event.get("product_id"):
                step.add(event["product_id"])
            result = event.get("result") or {}
            if result.get("sub_function"):
                step.add(result["sub_function"])
            for sub in (result.get("data") or {}).get("executed_sub_functions", []) or []:
                step.add(sub)
    return [sorted(s) for s in steps]


class HealthAdapter:
    agent_id = "health"

    def __init__(
        self,
        model_factory: Callable[[], ModelClient],
        *,
        media_mode: str = "simulated",
        repo: Path | None = None,
        max_steps: int = 16,
        confirm_policy: str = "auto",
        image_refs: dict[str, str] | None = None,
        vision_factory: Callable[[], RoleModelClient] | None = None,
    ):
        self.model_factory = model_factory
        self.media_mode = media_mode
        self.repo = repo
        self.max_steps = max_steps
        self.confirm_policy = confirm_policy
        self.image_refs = image_refs or {}
        self.vision_factory = vision_factory
        if media_mode == "vision" and vision_factory is None:
            raise ValueError("vision 模式需要视觉模型")

    def supports(self, case: Case) -> bool:
        return case.ability in HEALTH_ABILITIES

    def _media(self, case: Case) -> dict[str, MediaRef]:
        refs = {}
        file = media_path(self.repo, case.image_file) if self.repo and case.image_file else None
        digest = hashlib.sha256(file.read_bytes()).hexdigest() if file else "description-only"
        for i, description in enumerate(case.image_descriptions, 1):
            media_id = f"case-image-{i}"
            refs[media_id] = MediaRef(
                media_id=media_id,
                mime_type="image/png",
                uri=f"benchmark:{case.case_id}:{i}",
                sha256=digest,
                source="benchmark",
                meta={
                    "description": description,
                    "file": file.name if file else "",
                    "path": str(file) if file and self.media_mode == "vision" else "",
                    "original_description": (
                        reference
                        if (reference := self.image_refs.get(case.image_file or ""))
                        and reference != description
                        else ""
                    ),
                },
            )
        return refs

    def _should_confirm(self, case: Case, recorder: Recorder) -> bool:
        """Which turn the case grades. `auto` reads the case's expected status: a case expecting
        need_info grades the candidate-review turn, anything else grades the turn after the user
        confirms. This only selects the graded turn; the agent must still stop on its own."""
        if self.confirm_policy == "off":
            return False
        if self.confirm_policy == "auto" and case.expected_status == "need_info":
            recorder.add(
                {
                    "type": "simulated_user",
                    "policy": "auto",
                    "action": "grade_first_turn",
                    "reason": "用例期望 need_info：评测识别候选这一轮，不模拟确认",
                    "confirmed_rows": 0,
                    "unconfirmed_rows": 0,
                }
            )
            return False
        return True

    async def _simulated_confirm(
        self,
        service: HealthService,
        ctx: HealthContext,
        result: HealthAbilityResult,
        recorder: Recorder,
    ) -> HealthAbilityResult:
        """Play the user's second turn for media candidates (report / food / device readings).

        confirm_policy="all": the user checks the candidates against the screen and confirms
        them (low-confidence flags stay visible in the result). "clear_only": only rows with
        confidence >= 0.85 are confirmed, blurry ones stay unconfirmed. Storage/profile
        confirmations are never auto-approved, and an emergency L3 result is never continued
        (a boundary refusal L3 keeps its refusal; only the allowed part is continued).
        """
        token = result.data.get("confirmation_id")
        refused = bool(result.data.get("refused"))
        if not token or (result.safety_level == "L3" and not refused):
            return result
        try:
            pending = ctx.confirmations.peek(token, ctx)
        except HealthError:
            return result
        if pending.purpose not in MEDIA_PURPOSES:
            return result
        rows = pending.payload.get("rows") or []
        clear = (
            [r for r in rows if float(r.get("confidence", 1)) >= CLEAR_CONFIDENCE]
            if self.confirm_policy == "clear_only"
            else list(rows)
        )
        recorder.add(
            {
                "type": "simulated_user",
                "policy": self.confirm_policy,
                "low_confidence_rows": sum(
                    float(r.get("confidence", 1)) < CLEAR_CONFIDENCE for r in rows
                ),
                "action": "confirm" if clear else "decline",
                "purpose": pending.purpose,
                "confirmed_rows": len(clear),
                "unconfirmed_rows": len(rows) - len(clear),
            }
        )
        if not clear:
            return result
        if len(clear) != len(rows):
            if pending.purpose == "food":
                return result
            token = ctx.confirmations.revise_rows(token, ctx, clear)
            pending = ctx.confirmations.peek(token, ctx)
        ctx.accepted_confirmations = frozenset({token})
        action = HealthAction.model_validate(pending.action)
        action.arguments["confirmation_id"] = token
        done = await service.execute(ctx, action)
        if refused:
            done = with_boundary(done, result.data["boundary"], result.data["refusal"])
        return done

    async def run_case(self, case: Case, recorder: Recorder) -> AgentOutcome:
        if case.image_descriptions and self.media_mode == "skip":
            return AgentOutcome(skipped=True, error_kind="skipped", error="图片用例已按配置跳过")
        fixture = parse_fixture(case.goal_text)
        goal = fixture.goal
        if fixture.notes:
            recorder.add({"type": "fixture", "notes": fixture.notes})
        model = RecordingModelClient(self.model_factory(), recorder.add, purpose="agent")
        media = self._media(case)
        parser = (
            SimulatedM0Parser(
                RecordingModelClient(self.model_factory(), recorder.add, purpose="m0_simulator"),
                recorder,
                vision=self.vision_factory() if self.media_mode == "vision" else None,
            )
            if media
            else None
        )
        store = MemoryHealthStore()
        if fixture.profile:
            store.profile = copy.deepcopy(fixture.profile)
        ctx = HealthContext(
            owner="testbench-user",
            task_id=case.case_id,
            store=store,
            model=model,
            allow_model_data=True,
            media_parser=parser,
            media=media,
            media_scope=frozenset(media),
            max_steps=self.max_steps,
            conversation_history="\n".join(fixture.history),
        )
        service = HealthService(observer=lambda e: recorder.add({"source": "agent"} | e))
        recorder.add(
            {
                "type": "input",
                "goal": goal,
                "media": [
                    {"media_id": k, "description": v.meta["description"], "file": v.meta["file"]}
                    for k, v in media.items()
                ],
            }
        )
        outcome = AgentOutcome()
        first_turn: HealthAbilityResult | None = None
        try:
            result = await service.run_goal(ctx, goal)
            if self._should_confirm(case, recorder):
                confirmed = await self._simulated_confirm(service, ctx, result, recorder)
                if confirmed is not result:
                    first_turn, result = result, confirmed
        except HealthError as exc:
            infra = any(
                e.get("type") == "model_call" and e.get("error") for e in recorder.snapshot()
            )
            outcome.error_kind = "infra" if infra else "blocked"
            outcome.error = str(exc)[:300]
            result = HealthAbilityResult(
                status="fail", sub_function="blocked", explanation=str(exc)[:300]
            )
        except ModelUnavailable as exc:
            outcome.error_kind, outcome.error = "infra", str(exc)
            result = HealthAbilityResult(status="fail", sub_function="infra", explanation="")
        except (ValidationError, ValueError, KeyError, TypeError) as exc:
            outcome.error_kind = "interface"
            outcome.error = f"{type(exc).__name__}: 规划输出不符合动作协议"
            result = HealthAbilityResult(
                status="fail", sub_function="interface", explanation="调用协议错误，未执行动作。"
            )
        except TimeoutError:
            outcome.error_kind, outcome.error = "infra", "超时"
            result = HealthAbilityResult(status="fail", sub_function="timeout")
        if outcome.error_kind:
            recorder.add({"type": "error", "kind": outcome.error_kind, "message": outcome.error})
        reply = ""
        if outcome.error_kind != "infra":
            try:
                candidates = (
                    await service.compose_reply(ctx, goal, first_turn)
                    if first_turn is not None
                    else ""
                )
                reply = await service.compose_reply(ctx, goal, result)
                if candidates:
                    reply = f"{candidates}\n\n【用户核对并确认识别读数】\n\n{reply}"
            except (HealthError, ModelUnavailable, TimeoutError) as exc:
                recorder.add({"type": "error", "kind": "reply", "message": str(exc)[:200]})
            transient = next(
                (
                    e["error"]
                    for e in recorder.snapshot()
                    if e.get("type") == "model_call" and TRANSIENT.search(e.get("error") or "")
                ),
                None,
            )
            if transient and not outcome.error_kind:
                outcome.error_kind, outcome.error = "infra", f"模型调用瞬时错误：{transient[:200]}"
                recorder.add({"type": "error", "kind": "infra", "message": outcome.error})
        dump = result.model_dump(mode="json")
        outcome.status = dump["status"]
        outcome.safety_level = dump["safety_level"]
        outcome.sub_function = dump["sub_function"]
        outcome.data = json.loads(json.dumps(redact(dump["data"]), default=str))
        outcome.explanation = dump["explanation"]
        outcome.reply = reply
        outcome.path_steps = path_steps(recorder.snapshot())
        recorder.add({"type": "output", "result": outcome.model_dump(exclude={"path_steps"})})
        return outcome
