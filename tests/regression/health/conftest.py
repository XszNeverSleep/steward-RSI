"""Shared fake model for health tests: answers the screening/extraction calls, delegates the rest.

The health agent now asks the model to classify each request (emergency / boundary /
medication / triage) and to read pasted lab reports. A fake model that only knows the planner
call would fail those requests, so test doubles inherit from ``ScreeningModel`` and implement
``complete_inner`` for their own planner/reply behaviour.
"""

import json
from typing import ClassVar

from personal_agent.runtime.models.client import ModelResponse

CLEAR_VERDICT = {
    "emergency": False, "emergency_code": "", "medication_question": False, "boundary": "",
    "symptom_present": False, "symptoms": "", "ask_drug": False,
    "triage_urgency": "择期门诊", "triage_departments": ["全科医学科"], "within_24h": False,
}
GUARD_PREFIX = "你是一个健康助手的请求审核器"
EXTRACT_PREFIX = "从用户粘贴的体检/化验报告文字中逐项提取指标"
QUALITATIVE_PREFIX = "判断一条化验定性结果是阳性还是阴性"


def usage():
    from personal_agent.contracts.agent import Usage

    return Usage(model_calls=1, input_tokens=10, output_tokens=10)


class ScreeningModel:
    """Answers guard, extraction and qualitative calls; ``complete_inner`` handles the rest.

    ``verdicts`` maps a goal substring to screening fields; ``reports`` maps a report-text
    substring to the rows the model "reads". Qualitative results are judged from their
    result_text so image/direct-input rows behave like the real model would.
    """

    verdicts: ClassVar[dict[str, dict]] = {}
    reports: ClassVar[dict[str, list[dict]]] = {}

    async def complete(self, request):
        system = request.messages[0].content
        if system.startswith(GUARD_PREFIX):
            goal = json.loads(request.messages[1].content)["goal"]
            verdict = dict(CLEAR_VERDICT)
            for key, fields in self.verdicts.items():
                if key in goal:
                    verdict.update(fields)
            content = json.dumps(verdict, ensure_ascii=False)
        elif system.startswith(EXTRACT_PREFIX):
            text = json.loads(request.messages[1].content)["text"]
            rows = next((r for k, r in self.reports.items() if k in text), [])
            content = json.dumps({"rows": rows}, ensure_ascii=False)
        elif system.startswith(QUALITATIVE_PREFIX):
            row = json.loads(request.messages[1].content)
            content = json.dumps(self.judge_qualitative(row), ensure_ascii=False)
        else:
            content = await self.complete_inner(request)
            if isinstance(content, ModelResponse):
                return content
        return ModelResponse(content=content, model="synthetic", usage=usage())

    @staticmethod
    def judge_qualitative(row: dict) -> dict:
        """What a model answers for one qualitative result; tests may override for edge cases."""
        text = str(row.get("result_text", "")).strip()
        if text in {"阴性", "-", "正常", "未见"}:
            return {"positive": False, "strong_positive": False}
        return {"positive": True, "strong_positive": text.startswith(("2+", "3+", "4+")) or "++" in text}

    async def complete_inner(self, request) -> str:
        raise AssertionError(f"unexpected model call: {request.messages[0].content[:60]}")
