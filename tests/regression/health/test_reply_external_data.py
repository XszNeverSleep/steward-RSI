import pytest

from personal_agent.agents.health.context import HealthContext
from personal_agent.agents.health.schemas import HealthAbilityResult
from personal_agent.agents.health.service import HealthService
from personal_agent.contracts.agent import Usage
from personal_agent.runtime.models.client import ModelResponse


class CapturingModel:
    def __init__(self):
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(
            content="合成回复：仅依据聚合摘要作答。",
            model="synthetic-hy4-flash",
            usage=Usage(model_calls=1, input_tokens=10, output_tokens=10),
        )


def sent_payload(ctx):
    return "".join(
        message.content or ""
        for request in ctx.model.requests
        for message in request.messages
        if message.role == "user"
    )


@pytest.fixture
def ctx():
    context = HealthContext("synthetic-owner", "reply-task", allow_model_data=True)
    context.model = CapturingModel()
    return context


def phone_result():
    return HealthAbilityResult(
        status="success",
        sub_function="HEALTH_DATA",
        safety_level="L0",
        explanation="已读取手机最近一次上传的加密缓存。",
        data={
            "metrics": {
                "steps": {
                    "samples": [
                        {
                            "id": "sample-1",
                            "type": "steps",
                            "value": "SENTINEL-STEP-9f3c",
                            "sourceName": "private-iphone",
                        }
                    ],
                    "count": 1,
                    "returned": 1,
                    "truncated": False,
                    "coverage": {"2026-11-23": True},
                    "rangeComplete": True,
                    "stale": False,
                    "lastSuccessfulSync": "2026-11-23T10:00:00+00:00",
                    "mode": "local-cache",
                    "sync": {"status": "ok"},
                }
            },
            "source": "paired_iphone_healthkit_cache",
            "stale": False,
            "complete": True,
        },
    )


async def test_compose_reply_never_sends_phone_samples(ctx):
    result = phone_result()
    await HealthService().compose_reply(ctx, "今天的步数是多少", result)

    payload = sent_payload(ctx)
    assert ctx.model.requests
    assert "SENTINEL-STEP-9f3c" not in payload
    assert "private-iphone" not in payload
    assert "samples_withheld" in payload
    assert "phone_samples_withheld" in payload
    assert "sample_count" in payload
    assert "steps" in payload
    assert "count" in payload
    assert result.data["metrics"]["steps"]["samples"][0]["value"] == "SENTINEL-STEP-9f3c"


async def test_compose_reply_keeps_other_ability_values(ctx):
    result = HealthAbilityResult(
        sub_function="BODY_METRICS",
        safety_level="L0",
        data={"bmi": 26.1, "bmr": 1758.75, "tdee": 2418},
        explanation="BMI计算完成。",
    )
    await HealthService().compose_reply(ctx, "帮我算BMI", result)

    payload = sent_payload(ctx)
    assert "26.1" in payload
    assert "1758.75" in payload
    assert "samples_withheld" not in payload


async def test_compose_reply_without_consent_does_not_call_model():
    context = HealthContext("synthetic-owner", "reply-task")
    context.model = CapturingModel()
    reply = await HealthService().compose_reply(context, "今天的步数是多少", phone_result())

    assert context.model.requests == []
    assert reply
