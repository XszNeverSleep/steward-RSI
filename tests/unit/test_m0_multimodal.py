"""M0 multimodal parsing layer: store, access control, PII masking, parser, model client."""

import json
import os
import struct
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from personal_agent.contracts.agent import AgentRequest, Usage
from personal_agent.contracts.media import MediaPart, TextPart
from personal_agent.contracts.trace import EventType
from personal_agent.runtime.config import Settings
from personal_agent.runtime.context.budget import BudgetExhausted
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.access import MediaAccessPolicy
from personal_agent.runtime.media.errors import MediaAccessDenied, ModalityUnsupportedError
from personal_agent.runtime.media.parser import FieldSpec, ParseTemplate, parse_media
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models import openai_compat
from personal_agent.runtime.models.client import Message, ModelRequest, ModelResponse
from personal_agent.runtime.models.openai_compat import ModelAPIError, OpenAICompatClient
from personal_agent.runtime.models.roles import ModelRoleConfig, ProviderConfig, load_model_roles
from personal_agent.runtime.policies.policy import Policy
from personal_agent.runtime.tracing.redaction import mask_pii, redact

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_ID = "demo_agent"


def _png(rgb: tuple[int, int, int] = (255, 0, 0), size: int = 64) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    row = b"\x00" + bytes(rgb) * size
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * size))
        + chunk(b"IEND", b"")
    )


# Synthetic templates; not taken from any product test case.
RECEIPT = ParseTemplate(
    doc_type="receipt",
    description="购物小票",
    fields=[
        FieldSpec(name="merchant", label="商户"),
        FieldSpec(name="total", label="合计金额", kind="money", unit="元", key=True),
        FieldSpec(name="card_no", label="卡号", sensitive=True),
    ],
    record_fields=[
        FieldSpec(name="item", label="商品名"),
        FieldSpec(name="price", label="价格", kind="money", unit="元"),
    ],
)
NOTE = ParseTemplate(
    doc_type="note",
    description="便签",
    fields=[FieldSpec(name="title", label="标题")],
)


class FakeModel:
    def __init__(self, *contents: str) -> None:
        self.contents = list(contents)
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            content=self.contents.pop(0),
            usage=Usage(input_tokens=10, output_tokens=5, model_calls=1),
            model="fake",
        )


class FakeTracer:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    @asynccontextmanager
    async def span(self, name, **_):
        yield name

    def emit(self, event_type, payload=None, **fields):
        self.events.append((event_type, payload, fields))


class FakeBudget:
    def __init__(self, exhausted: bool = False) -> None:
        self._exhausted = exhausted
        self.charged: list[Usage] = []

    def exhausted(self) -> bool:
        return self._exhausted

    def charge(self, usage: Usage) -> None:
        self.charged.append(usage)


def _policy(**overrides) -> Policy:
    values = {
        "max_steps": 10,
        "max_model_retries": 1,
        "max_tool_retries": 0,
        "default_timeout_s": 30,
        "max_cost_usd_per_task": 1.0,
        "max_image_pixels": 4_194_304,
    }
    values.update(overrides)
    return Policy(**values)


def _setup(*contents: str, budget: FakeBudget | None = None, grant: bool = True, scope: bool = True, **policy):
    store = InMemoryMediaStore()
    ref = store.put(_png(), "image/png", source="user")
    if grant:
        store.policy.grant(AGENT_ID, [ref.media_id])
    request = AgentRequest(
        task_id="t1",
        trace_id="tr1",
        invocation_id="i1",
        goal="parse",
        inputs=[MediaPart(media=ref)],
        media_scope=[ref.media_id] if scope else [],
    )
    model = FakeModel(*contents)
    ctx = ExecutionContext(
        request=request,
        models=model,
        tools=None,
        tracer=FakeTracer(),
        budget=budget or FakeBudget(),
        media=store,
        profiles=None,
        policy=_policy(**policy),
    )
    return ctx, ref, model, store


def _reply(doc_type: str, fields=(), records=()) -> str:
    return json.dumps(
        {"doc_type": doc_type, "fields": list(fields), "records": list(records)}, ensure_ascii=False
    )


def _f(name, value, confidence=0.97, unit=None) -> dict:
    return {"name": name, "value": value, "unit": unit, "confidence": confidence}


# --- store / access -------------------------------------------------------


def test_store_is_content_addressed():
    store = InMemoryMediaStore()
    a = store.put(_png(), "image/png", source="user")
    b = store.put(_png(), "image/png", source="user")
    c = store.put(_png((0, 0, 255)), "image/png", source="user")
    assert a.media_id == b.media_id != c.media_id
    assert a.media_id.startswith("med_") and len(a.sha256) == 64


def test_store_rejects_non_image_and_pdf(tmp_path):
    store = InMemoryMediaStore()
    with pytest.raises(ModalityUnsupportedError):
        store.put(b"%PDF-1.4", "application/pdf", source="user")
    pdf = tmp_path / "plan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    with pytest.raises(ModalityUnsupportedError):
        store.put_file(pdf, source="user")
    png = tmp_path / "plan.PNG"
    png.write_bytes(_png())
    assert store.put_file(png, source="user").mime_type == "image/png"


def test_access_policy_and_discard():
    store = InMemoryMediaStore()
    ref = store.put(_png(), "image/png", source="user")
    with pytest.raises(MediaAccessDenied):
        store.open(ref.media_id, agent_id="other_agent")
    store.policy.grant(AGENT_ID, [ref.media_id])
    assert store.open(ref.media_id, agent_id=AGENT_ID) == _png()
    part = store.to_model_part(ref)
    assert part["type"] == "image_url"
    assert part["image_url"]["url"].startswith("data:image/png;base64,")
    store.discard(ref.media_id)
    with pytest.raises(MediaAccessDenied):
        store.open(ref.media_id, agent_id=AGENT_ID)


def test_access_policy_is_per_agent():
    policy = MediaAccessPolicy()
    policy.grant("a", ["m1"])
    assert policy.check("a", "m1")
    assert not policy.check("b", "m1")
    assert not policy.check("a", "m2")


# --- redaction ------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("6222021234567890123", "6222 **** **** 0123"),
        ("卡号 6222 0212 3456 7890 尾号", "卡号 6222 **** **** 7890 尾号"),
        ("身份证 11010119900307123X", "身份证 110***********123X"),
        ("电话 13812345678。", "电话 138****5678。"),
    ],
)
def test_mask_pii(raw, masked):
    assert mask_pii(raw) == (masked, True)


def test_mask_pii_keeps_ordinary_numbers():
    text = "贷款 1000000 元，利率 3.9%，日期 2026-11-16，金额 42.50"
    assert mask_pii(text) == (text, False)


def test_redact_recurses():
    payload = {"a": ["13812345678", 3], "b": {"c": "6222021234567890"}}
    assert redact(payload) == {"a": ["138****5678", 3], "b": {"c": "6222 **** **** 7890"}}


# --- parser ---------------------------------------------------------------


async def test_parse_success_high_confidence():
    ctx, ref, model, _ = _setup(_reply("note", [_f("title", "周末计划")]))
    result = await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert result.status == "success"
    assert result.doc_type == "note"
    assert result.fields[0].value == "周末计划"
    assert not result.fields[0].needs_confirmation
    request = model.requests[0]
    assert request.response_format == {"type": "json_object"}
    assert isinstance(request.messages[1].content[0], TextPart)
    assert isinstance(request.messages[1].content[1], MediaPart)
    assert "note" in request.messages[1].content[0].text


async def test_parse_low_confidence_needs_confirmation():
    ctx, ref, _, _ = _setup(_reply("note", [_f("title", "周末?划", confidence=0.6)]))
    result = await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert result.status == "need_confirm"
    assert result.fields[0].needs_confirmation


async def test_parse_key_field_always_needs_confirmation():
    ctx, ref, _, _ = _setup(
        _reply("receipt", [_f("merchant", "便利店"), _f("total", 42.5, confidence=0.99)])
    )
    result = await parse_media(ctx, ref, templates=[RECEIPT, NOTE], agent_id=AGENT_ID)
    fields = {f.name: f for f in result.fields}
    assert result.status == "need_confirm"
    assert fields["total"].value == 42.5 and fields["total"].unit == "元"
    assert fields["total"].needs_confirmation
    assert not fields["merchant"].needs_confirmation


@pytest.mark.parametrize(
    "reply",
    [_reply("other"), _reply("unknown_type", [_f("title", "x")]), _reply("note", [])],
)
async def test_parse_unrecognized_is_fail(reply):
    ctx, ref, _, _ = _setup(reply)
    result = await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert result.status == "fail"
    assert not result.fields
    assert result.warnings


async def test_parse_drops_unknown_fields_and_clamps_confidence():
    ctx, ref, _, _ = _setup(
        _reply("note", [_f("title", "a", confidence=1.7), _f("invented", "b"), _f("title", "dup")])
    )
    result = await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert [f.name for f in result.fields] == ["title"]
    assert result.fields[0].value == "a"
    assert result.fields[0].confidence == 1.0


async def test_parse_keeps_records_separate():
    rows = [{"fields": [_f("item", f"商品{i}"), _f("price", i)]} for i in range(1, 7)]
    ctx, ref, _, _ = _setup(_reply("receipt", [_f("merchant", "超市")], rows))
    result = await parse_media(ctx, ref, templates=[RECEIPT], agent_id=AGENT_ID)
    assert len(result.records) == 6
    assert result.records[5].fields[1].value == 6.0


async def test_parse_masks_pii_in_values():
    ctx, ref, _, _ = _setup(
        _reply(
            "receipt",
            [_f("merchant", "联系 13812345678"), _f("card_no", "尾号1234")],
        )
    )
    result = await parse_media(ctx, ref, templates=[RECEIPT], agent_id=AGENT_ID)
    fields = {f.name: f for f in result.fields}
    assert fields["merchant"].value == "联系 138****5678" and fields["merchant"].redacted
    assert fields["card_no"].value == "******" and fields["card_no"].redacted
    assert "13812345678" not in result.model_dump_json()


async def test_parse_retries_invalid_json_once():
    ctx, ref, model, _ = _setup("not json", _reply("note", [_f("title", "ok")]))
    result = await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert result.status == "success"
    assert len(model.requests) == 2
    assert len(ctx.budget.charged) == 2


async def test_parse_invalid_json_twice_is_fail():
    ctx, ref, model, _ = _setup("bad", "still bad")
    result = await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert result.status == "fail"
    assert len(model.requests) == 2


async def test_parse_budget_exhausted_does_not_call_model():
    ctx, ref, model, store = _setup(budget=FakeBudget(exhausted=True))
    with pytest.raises(BudgetExhausted):
        await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert model.requests == []
    with pytest.raises(MediaAccessDenied):
        store.open(ref.media_id, agent_id=AGENT_ID)


@pytest.mark.parametrize(("grant", "scope"), [(False, True), (True, False)])
async def test_parse_requires_scope_and_grant(grant, scope):
    ctx, ref, model, _ = _setup(grant=grant, scope=scope)
    with pytest.raises(MediaAccessDenied):
        await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert model.requests == []


async def test_parse_rejects_oversized_image():
    ctx, ref, model, _ = _setup(max_image_pixels=100)
    ref = ref.model_copy(update={"meta": {"width": 64, "height": 64}})
    with pytest.raises(ModalityUnsupportedError):
        await parse_media(ctx, ref, templates=[NOTE], agent_id=AGENT_ID)
    assert model.requests == []


async def test_parse_discards_image_and_traces_without_values():
    ctx, ref, _, store = _setup(_reply("receipt", [_f("merchant", "便利店"), _f("total", 42.5)]))
    await parse_media(ctx, ref, templates=[RECEIPT], agent_id=AGENT_ID)
    with pytest.raises(MediaAccessDenied):
        store.open(ref.media_id, agent_id=AGENT_ID)
    [(event_type, payload, fields)] = ctx.tracer.events
    assert event_type == EventType.MEDIA_PARSED
    assert fields["media_ids"] == [ref.media_id]
    assert payload["confirm_fields"] == ["total"]
    dumped = json.dumps(payload, ensure_ascii=False)
    assert "便利店" not in dumped and "42.5" not in dumped


# --- model client ---------------------------------------------------------

PROVIDER = ProviderConfig(
    name="p", kind="openai_compat", base_url="https://example.test/v1", api_key_env="M0_TEST_KEY", max_retries=2
)
ROLES = {
    "vision": ModelRoleConfig(role="vision", provider="p", model="m-vision", modalities=["text", "image"], params={"temperature": 0.2}),
    "text_only": ModelRoleConfig(role="text_only", provider="p", model="m-text"),
}


def _ok_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "m-vision",
            "choices": [{"message": {"content": "红色"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        },
    )


async def test_client_serializes_image_parts(monkeypatch):
    monkeypatch.setenv("M0_TEST_KEY", "secret")
    store = InMemoryMediaStore()
    ref = store.put(_png(), "image/png", source="user")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.headers["Authorization"] == "Bearer secret"
        return _ok_response(request)

    client = OpenAICompatClient(PROVIDER, ROLES, media=store, transport=httpx.MockTransport(handler))
    response = await client.complete(
        ModelRequest(
            role="vision",
            messages=[Message(role="user", content=[TextPart(text="颜色？"), MediaPart(media=ref)])],
            params={"temperature": 0},
        )
    )
    body = seen[0]
    assert body["model"] == "m-vision"
    assert body["temperature"] == 0
    content = body["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "颜色？"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert response.content == "红色"
    assert response.usage.input_tokens == 12 and response.usage.model_calls == 1


async def test_client_rejects_image_for_text_only_role(monkeypatch):
    monkeypatch.setenv("M0_TEST_KEY", "secret")
    store = InMemoryMediaStore()
    ref = store.put(_png(), "image/png", source="user")
    client = OpenAICompatClient(PROVIDER, ROLES, media=store, transport=httpx.MockTransport(_ok_response))
    with pytest.raises(ModalityUnsupportedError):
        await client.complete(
            ModelRequest(role="text_only", messages=[Message(role="user", content=[MediaPart(media=ref)])])
        )


async def test_client_retries_server_errors(monkeypatch):
    monkeypatch.setenv("M0_TEST_KEY", "secret")

    async def no_sleep(_):
        return None

    monkeypatch.setattr(openai_compat.asyncio, "sleep", no_sleep)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) < 3 else _ok_response(request)

    client = OpenAICompatClient(PROVIDER, ROLES, transport=httpx.MockTransport(handler))
    response = await client.complete(ModelRequest(role="vision", messages=[Message(role="user", content="hi")]))
    assert len(calls) == 3 and response.content == "红色"

    calls.clear()
    failing = OpenAICompatClient(PROVIDER, ROLES, transport=httpx.MockTransport(lambda r: httpx.Response(400, text="bad")))
    with pytest.raises(ModelAPIError):
        await failing.complete(ModelRequest(role="vision", messages=[Message(role="user", content="hi")]))


def test_load_model_roles():
    providers, roles = load_model_roles(str(REPO_ROOT / "configs" / "models.yaml"))
    assert providers["tokenlink"].api_key_env == "TOKENLINK_API_KEY"
    assert roles["sub_agent"].model == "hy4-flash"
    assert "image" in roles["sub_agent"].modalities


# --- live -----------------------------------------------------------------


@pytest.mark.live
async def test_live_image_channel():
    key = os.getenv("TOKENLINK_API_KEY")
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        key = settings.tokenlink_api_key.get_secret_value() if settings.tokenlink_api_key else None
    if not key:
        pytest.skip("TOKENLINK_API_KEY not set")
    os.environ.setdefault("TOKENLINK_API_KEY", key)
    providers, roles = load_model_roles(str(REPO_ROOT / "configs" / "models.yaml"))
    store = InMemoryMediaStore()
    ref = store.put(_png((255, 0, 0)), "image/png", source="user")
    client = OpenAICompatClient(providers["tokenlink"], roles, media=store)
    response = await client.complete(
        ModelRequest(
            role="sub_agent",
            messages=[
                Message(
                    role="user",
                    content=[TextPart(text="这张图片是什么颜色？只回答颜色。"), MediaPart(media=ref)],
                )
            ],
            params={"temperature": 0},
        )
    )
    assert "红" in (response.content or "")
