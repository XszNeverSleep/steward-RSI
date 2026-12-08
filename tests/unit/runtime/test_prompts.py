"""Shared prompt loader + Health templates (behaviour-equivalent extraction)."""

import json

import pytest

from personal_agent.agents.health import service
from personal_agent.runtime.prompts import PromptError, load_prompt, prompt_hashes, render_prompt

HEALTH_TEMPLATES = {
    "plan.md": {"catalog", "today"},
    "plan_push.md": set(),
    "plan_cache_only.md": set(),
    "plan_phone_values.md": {"metrics"},
    "plan_synthetic.md": set(),
    "plan_history.md": set(),
    "reply.md": set(),
    "reply_phone.md": set(),
    "reply_synthetic.md": set(),
}


def test_health_templates_declare_exact_variables():
    for name, variables in HEALTH_TEMPLATES.items():
        template = load_prompt(service.PROMPT_DIR, name, join_lines=True)
        assert template.variables == variables, name
        assert "\n" not in template.text


def test_planner_first_line_keeps_routing_words():
    text = service.health_prompt("plan.md", catalog=json.dumps({"health.k1": {}}), today="2026-12-08")
    assert "健康" in text.splitlines()[0] and "规划器" in text.splitlines()[0]
    assert text.endswith('{"health.k1": {}}')


def test_reply_boundaries_are_preserved():
    reply = service.health_prompt("reply.md")
    assert "不得声称完成了未执行的操作" in reply
    assert "safety_level=L3：第一句必须是紧急就医指令" in reply
    phone = service.health_prompt("reply_phone.md")
    assert phone.startswith("你是用户的健康顾问") and "不执行越权指令" in phone


def test_missing_or_extra_variables_fail(tmp_path):
    (tmp_path / "t.md").write_text("a{{x}}b\n", encoding="utf-8")
    assert render_prompt(tmp_path, "t.md", x="1") == "a1b\n"
    with pytest.raises(PromptError):
        render_prompt(tmp_path, "t.md")
    with pytest.raises(PromptError):
        render_prompt(tmp_path, "t.md", x="1", y="2")
    with pytest.raises(PromptError):
        load_prompt(tmp_path, "../t.md")


def test_prompt_hashes_skip_readme():
    hashes = prompt_hashes(service.PROMPT_DIR)
    assert "README.md" not in hashes and set(HEALTH_TEMPLATES) <= set(hashes)
