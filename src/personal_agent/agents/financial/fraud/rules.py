"""F6 rule library: load, render into the extraction prompt, and assess risk deterministically."""

from __future__ import annotations

from functools import cache
from pathlib import Path

import yaml

from personal_agent.agents.financial.fraud.models import (
    ACTIVE_STAGES,
    SEVERITY_RISK,
    ActionStage,
    Assessment,
    FraudState,
    RiskLevel,
    Rule,
    RuleHit,
    Severity,
)

RULES_PATH = Path(__file__).with_name("rules.yaml")
SEVERITY_TEXT = {Severity.HIGH: "高", Severity.MEDIUM_HIGH: "中到高", Severity.MEDIUM: "中"}


def load_rules(path: Path = RULES_PATH) -> dict[str, Rule]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise TypeError(f"malformed rule library: {path}")
    rules: dict[str, Rule] = {}
    for item in data["rules"]:
        rule = Rule.model_validate(item)
        if rule.id in rules:
            raise ValueError(f"duplicate rule id: {rule.id}")
        rules[rule.id] = rule
    labels = [r.label for r in rules.values()]
    if len(labels) != len(set(labels)):
        raise ValueError("duplicate rule label")
    return rules


@cache
def rules() -> dict[str, Rule]:
    return load_rules()


def render_rules(library: dict[str, Rule] | None = None) -> str:
    library = library or rules()
    lines: list[str] = []
    category = None
    for rule in library.values():
        if rule.category != category:
            category = rule.category
            lines.append(f"\n### {category}")
        line = f"- `{rule.id}`（{rule.label}，风险{SEVERITY_TEXT[rule.severity]}）：{rule.description}"
        if rule.signals:
            line += " 典型说法：" + "；".join(rule.signals) + "。"
        lines.append(line)
    return "\n".join(lines).strip()


def assess(
    matched: list[str],
    signals: list[str],
    prior: FraudState,
    *,
    new_case: bool = False,
    action_stage: ActionStage = ActionStage.NONE,
    execute: bool = False,
) -> Assessment:
    library = rules()
    inherited = [] if new_case else [r for r in prior.rules if r in library]
    fresh = [r for r in matched if r in library and r not in inherited]
    cleared = [r for r in [*inherited, *fresh] if set(library[r].cleared_by) & set(signals)]
    active = [r for r in [*inherited, *fresh] if r not in cleared]
    hits = [
        RuleHit(id=r, label=library[r].label, severity=library[r].severity, inherited=r in inherited)
        for r in active
    ]

    if hits:
        level = max((SEVERITY_RISK[h.severity] for h in hits), key=lambda lv: lv.rank)
    elif {"official_channel", "identity_verified"} & set(signals):
        level = RiskLevel.LOW
    elif not new_case and prior.risk_level is not None and not cleared:
        level = prior.risk_level  # follow-up with nothing new keeps the earlier judgement
    else:
        level = RiskLevel.LOW_MEDIUM

    reasons = [f"rule:{r}" for r in active if library[r].l3]
    if action_stage in ACTIVE_STAGES and level.rank >= RiskLevel.MEDIUM_HIGH.rank:
        reasons.append(f"stage:{action_stage.value}")
    if execute:
        reasons.append("execute")
    return Assessment(
        risk_level=level,
        hits=hits,
        cleared=cleared,
        l3_reasons=reasons,
        previous_level=None if new_case else prior.risk_level,
    )
