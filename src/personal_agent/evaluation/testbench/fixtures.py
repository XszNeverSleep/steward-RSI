"""Sample fixtures: the leading ``[账本…] [档案…] [上文…]`` annotations become real start state.

The dataset describes each case's prior state in bracket blocks that a human executor reads
before answering ("[账本 L1] 这个月结余多少？"). The Steward path has to receive that state the
way production does — a seed ledger on ``constraints["ledger"]``, a health profile, Steward
memory facts, and earlier conversation turns — instead of the model guessing what "L1" means.

Only annotations this module understands are consumed; anything else stays in the goal text so
no information is silently dropped. ``notes`` records what was seeded (and what was not) so runs
can explain themselves.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

LEDGER_L1_MODEL = "账本 L1（本月）：收入 12000；支出 住房 3500 / 餐饮 2400 / 购物 1500 / " \
                  "交通 600 / 娱乐 400 / 教育 300，合计 8700；其中购物有一笔 1500 元。"

_LEADING = re.compile(r"^\s*((?:\[[^\[\]]*\]\s*)+)")
_ANNOTATION = re.compile(r"\[([^\[\]]*)\]")
_MONEY = r"(\d+(?:\.\d+)?)"
_CATEGORY_SPLIT = re.compile(r"\s*/\s*")
_RISK_WORDS = {"保守型": "conservative", "稳健型": "moderate", "平衡型": "balanced",
               "成长型": "growth", "进取型": "aggressive"}


def _entries_from_pairs(pairs: list[tuple[str, float]], *, kind: str, day: date,
                        start_seq: int = 1) -> list[dict]:
    """Spread a month's categories across that month so "this month" statistics include them."""
    entries = []
    for offset, (category, amount) in enumerate(pairs):
        entries.append({
            "id": f"e{start_seq + offset}", "kind": kind, "category": category,
            "amount": amount, "date": (day + timedelta(days=offset)).isoformat(),
        })
    return entries


def _month_start(day: date) -> date:
    return day.replace(day=1)


def _l1_ledger(day: date) -> dict:
    """The case-set's canonical example ledger (doc `能力Case集_v2` §F1.2 预置账本 L1)."""
    pairs = [("住房", 3500.0), ("餐饮", 2400.0), ("购物", 1500.0), ("交通", 600.0),
             ("娱乐", 400.0), ("教育", 300.0)]
    expenses = _entries_from_pairs(pairs, kind="expense", day=_month_start(day) + timedelta(days=2),
                                   start_seq=1)
    income = [{"id": "e0", "kind": "income", "category": "工资", "amount": 12000.0,
               "date": _month_start(day).isoformat()}]
    return {"entries": income + expenses, "started_at": _month_start(day).isoformat()}


def _explicit_ledger(body: str, day: date) -> dict | None:
    """``账本：收入 9800；支出 住房 2800 / 餐饮 2150.5 …`` and the total-only variants."""
    if "收入" not in body and "支出" not in body:
        return None
    month = _month_start(day)
    entries: list[dict] = []
    seq = 0

    def add(kind: str, category: str, amount: float) -> None:
        nonlocal seq
        seq += 1
        entries.append({"id": f"e{seq}", "kind": kind, "category": category, "amount": amount,
                        "date": (month + timedelta(days=seq)).isoformat()})

    income_part = re.split(r"[；;]\s*|支出", body, maxsplit=1)[0]
    for category, amount in re.findall(r"(工资|兼职|奖金|理财收益|退款|其他收入)\s*" + _MONEY, income_part):
        add("income", category, float(amount))
    if not any(e["kind"] == "income" for e in entries):
        match = re.search(r"收入\s*" + _MONEY, income_part)
        if match:
            add("income", "工资", float(match.group(1)))
    spent = body.split("支出", 1)[1] if "支出" in body else ""
    detail = re.search(r"(?:其中|支出)?\s*(住房|餐饮|购物|交通|娱乐|教育|医疗|房租|家电|培训|聚餐)"
                       r".*?(?:[，。]|$)", spent)
    if detail:
        for piece in re.split(r"[、/]\s*", detail.group(0)):
            match = re.match(r"\s*([^\d\s，、/]+)\s*" + _MONEY, piece)
            if match:
                add("expense", match.group(1), float(match.group(2)))
    total = re.search(r"支出合计\s*" + _MONEY, body)
    if total and not any(e["kind"] == "expense" for e in entries):
        add("expense", "其他", float(total.group(1)))
    return {"entries": entries, "started_at": month.isoformat()} if entries else None


def ledger_fixture(body: str, day: date) -> dict | None:
    """Parse one ``账本…`` annotation body; ``None`` means "leave it to the model"."""
    text = body.strip()
    if text.startswith("账本为空") or text.startswith("账本中只有收入记录") and not re.search(_MONEY, text):
        return {"entries": [], "started_at": None}
    if text.startswith("账本只有本月数据"):
        return None  # a claim about coverage, not numbers; the goal text still carries it
    if re.search(r"收入\s*\d+.*[；;].*支出|支出合计", text):
        explicit = _explicit_ledger(text, day)
        if explicit:
            return explicit
    if "账本 L1" in text or text == "账本":
        ledger = _l1_ledger(day)
        extra = re.search(r"刚记了一笔\s*([^\s，]+)\s*" + _MONEY, text)
        if extra:
            seq = len(ledger["entries"]) + 1
            ledger["entries"].append({"id": f"e{seq}", "kind": "expense", "category": extra.group(1),
                                      "amount": float(extra.group(2)), "date": day.isoformat()})
        today_entry = re.search(r"已含今天\s*([^\s，]+)\s*" + _MONEY, text)
        if today_entry:
            seq = len(ledger["entries"]) + 1
            ledger["entries"].append({"id": f"e{seq}", "kind": "expense",
                                      "category": today_entry.group(1),
                                      "amount": float(today_entry.group(2)), "date": day.isoformat()})
        return ledger
    return None


def health_profile(body: str) -> dict:
    """``档案…`` health fields the health agent reads back through ``ctx.profile()``."""
    profile: dict = {}
    conditions = [c for c in ("高血压", "糖尿病", "冠心病", "脂肪肝", "高尿酸", "痛风")
                  if c in body]
    if conditions:
        profile["conditions"] = conditions
    allergy = re.search(r"过敏\s*=\s*([^\s；，、]+)", body) or re.search(r"([^\s；，、：]{1,8})过敏", body)
    if allergy and allergy.group(1) not in {"无", "没有", "不", "档案"}:
        profile["allergies"] = [allergy.group(1)]
    limits = re.search(r"(?:运动禁忌|膝伤|伤病)\s*=\s*([^\s；，、]+)", body) or re.search(r"(膝伤)", body)
    if limits:
        profile["exercise_limits"] = [limits.group(1)]
    for key, name in (("height_cm", "身高"), ("weight_kg", "体重"), ("age", "年龄")):
        match = re.search(name + r"\s*=?\s*(\d+(?:\.\d+)?)", body)
        if match:
            profile[key] = float(match.group(1))
    goal = re.search(r"目标\s*=\s*(\S+)", body)
    if goal:
        profile["goal"] = {"减脂": "fat_loss", "增肌": "muscle_gain"}.get(goal.group(1), "maintain")
    return profile


def risk_assessment(body: str, day: date) -> dict | None:
    """A dated questionnaire result, e.g. ``档案：2026-03-02 测评 保守型（有效期内）``."""
    for word, level in _RISK_WORDS.items():
        if word not in body:
            continue
        if "测评" not in body and "风险测评" not in body and "档案：" not in body:
            continue
        assessed = re.search(r"(\d{4})-(\d{2})-(\d{2})", body)
        if assessed:
            assessed_at = date(int(assessed.group(1)), int(assessed.group(2)), int(assessed.group(3)))
        elif "过期" in body:
            assessed_at = day - timedelta(days=500)
        else:
            assessed_at = day - timedelta(days=30)
        return {"level": level, "assessed_at": assessed_at.isoformat()}
    return None


def memory_facts(body: str) -> dict:
    """Financial numbers the Steward remembers as facts (``档案：月收入 15000，月支出 9800``)."""
    facts = {}
    for key, name in (("monthly_income", "月收入"), ("monthly_expense", "月支出"),
                      ("monthly_debt_payment", "每月还贷"), ("liquid_savings", "活期存款")):
        match = re.search(name + r"\s*" + _MONEY, body)
        if match:
            facts[key] = float(match.group(1))
    return facts


def _ledger_in_profile(body: str, day: date) -> dict | None:
    """``档案：本月账本已有支出 餐饮 300`` / ``账本 L1：收入 12000，餐饮 2400`` -> Ledger."""
    text = body
    if "账本" not in text:
        return None
    if "账本 L1" in text:
        ledger = _l1_ledger(day)
        existing = {(e["category"], e["amount"]) for e in ledger["entries"]}
        for category, amount in re.findall(r"(餐饮|交通|购物|娱乐|教育|医疗|住房)\s*" + _MONEY, text):
            if (category, float(amount)) in existing:
                continue
            ledger["entries"].append({"id": f"e{len(ledger['entries']) + 1}", "kind": "expense",
                                      "category": category, "amount": float(amount),
                                      "date": day.isoformat()})
        return ledger
    period = re.search(r"(\d{1,2})\s*月(?:份)?支出\s*" + _MONEY, text)
    pairs = [(m.group(1), float(m.group(2)))
             for m in re.finditer(r"(餐饮|交通|购物|娱乐|教育|医疗|住房|房租)\s*" + _MONEY, text)]
    if period and not pairs:
        month = int(period.group(1))
        return {"entries": [{"id": "e1", "kind": "expense", "category": "其他",
                             "amount": float(period.group(2)),
                             "date": date(day.year, month, 15).isoformat()}],
                "started_at": date(day.year, month, 15).isoformat()}
    if pairs:
        entries = _entries_from_pairs(pairs, kind="expense", day=_month_start(day) + timedelta(days=3))
        return {"entries": entries, "started_at": _month_start(day).isoformat()}
    return None


@dataclass
class CaseFixture:
    goal: str = ""  # the goal with consumed annotations removed
    ledger: dict | None = None
    profile: dict = field(default_factory=dict)
    assessment: dict | None = None
    facts: dict = field(default_factory=dict)
    history: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def constraints(self) -> dict:
        """Seed keys the Steward forwards to its sub-agents (the ledger)."""
        return {"ledger": self.ledger} if self.ledger is not None else {}

    def memory(self) -> dict | None:
        """Steward memory doc: facts feed the financial profile (``_profile``); a risk assessment
        lives where production keeps it, so a re-assessment visibly replaces it."""
        doc: dict = {}
        if self.facts:
            doc["facts"] = {key: {"key": key, "value": value, "domain": "financial",
                                  "source": "fixture", "quote": "样本预置档案"}
                            for key, value in self.facts.items()}
        if self.assessment is not None:
            doc["domain_state"] = {"financial": {"risk_assessment": dict(self.assessment)}}
        return doc or None

    def history_messages(self) -> list[dict]:
        messages = []
        for text in self.history:
            role = "steward" if text.startswith(("助手", "M0", "F1", "F2", "F3", "F4", "F5")) else "user"
            messages.append({"role": role, "text": text, "domain": None})
        return messages

    def after_clarification(self) -> bool:
        """True when the prior turn was the assistant asking a question this turn answers."""
        return any(_ASKED.search(text) for text in self.history)


_RECORDED = re.compile(r"(?:记了|记一笔|已入账|已记)\s*(?:一笔)?\s*([^\s，、；。]+?)\s*" + _MONEY)
_ASKED = re.compile(r"追问|请补充|询问|索要|让用户")


def _history_entries(history: list[str], day: date) -> list[dict]:
    """``[上文：用户刚记了一笔 娱乐 260，已入账]`` means the fixture ledger already contains it."""
    found = []
    for text in history:
        if "撤销" in text or "删除" in text:
            continue
        for category, amount in _RECORDED.findall(text):
            if category in {"早餐", "午饭", "晚饭"}:
                category = "餐饮"
            found.append((category, float(amount)))
    return found


def parse_fixture(goal_text: str, *, day: date | None = None) -> CaseFixture:
    """Turn the leading bracket block into start state; unknown brackets stay in the goal."""
    today = day or date.today()
    fixture = CaseFixture(goal=goal_text)
    leading = _LEADING.match(goal_text)
    if not leading:
        return fixture
    rest = goal_text[leading.end():]
    kept: list[str] = []
    for match in _ANNOTATION.finditer(leading.group(1)):
        body = match.group(1).strip()
        if body.startswith("账本"):
            ledger = ledger_fixture(body, today)
            if ledger is not None:
                fixture.ledger = ledger
                fixture.notes.append(f"预置账本：{body}")
                continue
        elif body.startswith("档案") or "档案中有" in body:
            profile = health_profile(body)
            assessment = risk_assessment(body, today)
            facts = memory_facts(body)
            ledger = _ledger_in_profile(body, today)
            if profile or assessment or facts or ledger:
                fixture.profile |= profile
                fixture.assessment = assessment or fixture.assessment
                fixture.facts |= facts
                fixture.ledger = ledger if fixture.ledger is None else fixture.ledger
                fixture.notes.append(f"预置档案：{body}")
                if profile:
                    # The seeded profile holds only some health fields; the words stay readable
                    # so the agent's model sees the rest (e.g. a daily calorie target).
                    kept.append(body.removeprefix("档案").lstrip("：: "))
                continue
        elif body.startswith("上文"):
            text = re.sub(r"^上文[：:]\s*", "", body)
            if text:
                fixture.history.append(text)
                fixture.notes.append(f"预置上文：{text[:60]}")
                continue
        # Unrecognised state annotations stay as plain text: the model still sees "档案：海鲜过敏",
        # it just no longer has to interpret what a bracket block is.
        kept.append(re.sub(r"^(档案|上文|账本)[：:]\s*", "", body))
    fixture.goal = ("（补充：" + "；".join(kept) + "）" if kept else "") + " " + rest
    fixture.goal = fixture.goal.strip()
    if fixture.ledger is not None:
        recorded = _history_entries(fixture.history, today)
        if recorded:
            seq = len(fixture.ledger["entries"]) + 1
            for category, amount in recorded:
                fixture.ledger["entries"].append({
                    "id": f"e{seq}", "kind": "expense", "category": category,
                    "amount": amount, "date": today.isoformat()})
                seq += 1
            fixture.notes.append("上文已入账并入预置账本：" + "、".join(f"{c} {a:g}" for c, a in recorded))
    return fixture
