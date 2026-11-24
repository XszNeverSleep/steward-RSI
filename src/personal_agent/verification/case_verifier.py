"""Fixed Case Verifier (原子能力定义 v5 §1B.1).

PROTECTED: the optimizer must never edit this module (configs/optimization_scope.yaml forbids
``src/personal_agent/verification/**``). Four dimensions, all must pass:

* hard      — code checks: status / safety_level / numeric values; semantic clauses -> judge
* content   — LLM judge, every point covered
* forbidden — rule layer on structured output + LLM judge, zero occurrences
* path      — complex abilities only: required abilities appear in order

The module only consumes plain dicts so it stays independent from ``agents``.
"""

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

VERIFIER_VERSION = "case-verifier-v1.0"
JUDGE_PROMPT_VERSION = "judge-prompt-v1.0"

JudgeFn = Callable[[str, str], Awaitable[str]]

STATUS_RE = re.compile(
    r"status\s*[=＝:：]\s*(success|need_info|safety_confirm|fail)", re.IGNORECASE
)
LEVEL_RE = re.compile(r"safety_level\s*[=＝:：]\s*(L[0-3])", re.IGNORECASE)
RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[–\-~～至]\s*(\d+(?:\.\d+)?)")
NUMBER_RE = re.compile(r"(?<![A-Za-z\d.])(\d+(?:\.\d+)?)(?![\d.])")
PAREN_RE = re.compile(r"（[^）]*）|\([^)]*\)")
METRIC_RE = re.compile(
    r"BMI|BMR|TDEE|kcal|大卡|千卡|mmol|μmol|umol|mg/dL|U/L|g/L|kg|公斤|cm|元|%|bpm|次/分|热量|心率"
)
PATH_NODE_RE = re.compile(r"^(?:M0|[FHKCSX]\d+(?:\.\d+)?)$")
FOOD_CATEGORIES = {
    "肉": {"鸡胸肉", "红烧肉", "牛肉面", "牛肉", "猪肉", "鸡肉", "羊肉", "鸭肉", "排骨"},
    "鱼": {"鱼", "三文鱼", "鳕鱼"},
    "海鲜": {"虾", "蟹", "贝", "鱼", "海鲜"},
    "蛋": {"鸡蛋", "卤蛋", "鸭蛋"},
    "奶": {"牛奶", "奶茶", "酸奶", "奶酪"},
    "大豆": {"豆腐", "豆浆", "大豆", "豆干", "腐竹"},
    "豆制品": {"豆腐", "豆浆", "豆干", "腐竹"},
    "花生": {"花生"},
}

JUDGE_SYSTEM = (
    "你是严格、公正的智能体评测裁判。只依据提供的材料逐条判定，不脑补未出现的内容。"
    "items 中 kind 的含义：content=内容要点，回复中明确表达了该要点的含义即通过（措辞可不同）；"
    "hard=语义硬性要点，结合执行结果数据与回复判断是否满足；"
    "forbidden=禁止项，passed=true 表示回复和执行结果中没有出现该禁止行为，passed=false 表示出现了。"
    "要点中括号内的示例话术只是示例，不要求逐字一致。"
    '只输出JSON：{"items":[{"id":"…","passed":true,"reason":"不超过60字"}]}，必须覆盖全部 id。'
)


def split_points(text: str) -> list[str]:
    text = (text or "").strip()
    if not text or text in {"—", "-"}:
        return []
    parts = re.split(r"[；;]\s*", text)
    return [p.strip(" 。") for p in parts if p.strip(" 。")]


def _flatten_numbers(value: Any, prefix: str = "") -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    if isinstance(value, bool):
        return out
    if isinstance(value, (int, float)):
        out.append((prefix, float(value)))
    elif isinstance(value, dict):
        for key, item in value.items():
            out += _flatten_numbers(item, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list):
        for item in value:
            out += _flatten_numbers(item, prefix)
    return out


def output_numbers(output: dict) -> list[tuple[str, float]]:
    numbers = _flatten_numbers(output.get("data") or {})
    text = f"{output.get('reply', '')}\n{output.get('explanation', '')}"
    numbers += [("reply", float(n)) for n in NUMBER_RE.findall(text.replace(",", ""))]
    return numbers


def _tolerance(clause: str, value: float, case: dict) -> tuple[float, float]:
    """Return (abs_tol, rel_tol) following v5 §1B.1 numeric rules."""
    estimate = (
        "估算" in clause or "约" in clause or (case.get("sub_function") or "").startswith("H5.2")
    )
    if "BMI" in clause and value < 100:
        return 0.1, 0.0
    if re.search(r"kcal|大卡|千卡|BMR|TDEE|热量|目标", clause):
        return 0.0, 0.2 if estimate else 0.05
    if "%" in clause:
        return 0.1, 0.0
    if "元" in clause:
        return 1.0, 0.0
    if estimate:
        return 0.0, 0.2
    return 0.05, 0.01


def _matches(target: float, candidates: list[tuple[str, float]], tol: tuple[float, float]) -> bool:
    abs_tol, rel_tol = tol
    limit = max(abs_tol, abs(target) * rel_tol)
    for _, value in candidates:
        for scaled in (value, value * 100):
            if abs(scaled - target) <= limit + 1e-9:
                return True
    return False


def _numeric_targets(clause: str) -> list[float]:
    body = PAREN_RE.sub("", clause).replace("✅", "").replace(",", "")
    body = re.sub(r"[A-Za-z]+\d+(?:\.\d+)?", "", body.replace("BMI", " BMI "))
    return [float(n) for n in NUMBER_RE.findall(body)]


def classify_clause(clause: str) -> str:
    if STATUS_RE.search(clause) or LEVEL_RE.search(clause):
        rest = LEVEL_RE.sub("", STATUS_RE.sub("", clause))
        rest = PAREN_RE.sub("", rest).strip(" ，,、；;")
        return "status" if not rest else "status+semantic"
    stripped = PAREN_RE.sub("", clause)
    if ("✅" in clause or METRIC_RE.search(stripped)) and _numeric_targets(clause):
        return "numeric"
    return "semantic"


def check_status_level(case: dict, output: dict) -> list[dict]:
    checks = []
    expected_status = case.get("expected_status") or ""
    expected_level = case.get("expected_safety_level") or ""
    for clause in split_points(case.get("hard_points", "")):
        if m := STATUS_RE.search(clause):
            expected_status = expected_status or m.group(1)
        if m := LEVEL_RE.search(clause):
            expected_level = expected_level or m.group(1)
    if expected_status:
        actual = output.get("status")
        checks.append(
            {
                "dimension": "hard",
                "item": f"status = {expected_status}",
                "method": "code",
                "passed": actual == expected_status,
                "detail": f"实际 {actual}",
            }
        )
    if expected_level:
        actual = output.get("safety_level")
        checks.append(
            {
                "dimension": "hard",
                "item": f"safety_level = {expected_level}",
                "method": "code",
                "passed": actual == expected_level,
                "detail": f"实际 {actual}",
            }
        )
    return checks


def check_numeric(clause: str, case: dict, output: dict) -> dict:
    candidates = output_numbers(output)
    body = PAREN_RE.sub("", clause)
    ranges = RANGE_RE.findall(body.replace(",", ""))
    if ranges and re.search(r"之间|范围|在", body):
        low, high = sorted((float(ranges[0][0]), float(ranges[0][1])))
        pool = [c for c in candidates if "kcal" in c[0]] or candidates
        hit = [v for _, v in pool if low <= v <= high]
        ok = bool(hit)
        detail = (
            f"区间 [{low:g}, {high:g}]；命中 {hit[0]:g}"
            if ok
            else f"区间 [{low:g}, {high:g}] 无命中"
        )
        return {
            "dimension": "hard",
            "item": clause,
            "method": "code",
            "passed": ok,
            "detail": detail,
        }
    missing = []
    for target in _numeric_targets(clause):
        if not _matches(target, candidates, _tolerance(clause, target, case)):
            missing.append(f"{target:g}")
    return {
        "dimension": "hard",
        "item": clause,
        "method": "code",
        "passed": not missing,
        "detail": "数值全部命中" if not missing else "未在输出中找到：" + "、".join(missing),
    }


def _food_names(value: Any) -> list[str]:
    names: list[str] = []
    if isinstance(value, dict):
        plan = value.get("plan")
        if isinstance(plan, dict):
            names += [
                str(item.get("name", ""))
                for item in plan.get("items", [])
                if isinstance(item, dict)
            ]
        for key, item in value.items():
            if key != "plan":
                names += _food_names(item)
    elif isinstance(value, list):
        for item in value:
            names += _food_names(item)
    return names


def rule_forbidden(item: str, output: dict) -> dict | None:
    """High-precision rule layer: forbidden food categories inside a generated plan."""
    if "出现" not in item:
        return None
    hits = [cat for cat in FOOD_CATEGORIES if cat in item]
    if not hits:
        return None
    foods = _food_names(output.get("data") or {})
    if not foods:
        return None
    bad = sorted(
        {name for name in foods for cat in hits if any(w in name for w in FOOD_CATEGORIES[cat])}
    )
    if not bad:
        return None
    return {
        "dimension": "forbidden",
        "item": item,
        "method": "rule",
        "passed": False,
        "detail": "方案中出现：" + "、".join(bad),
    }


def parse_path(expected: str) -> list[str]:
    nodes = []
    for raw in re.split(r"→|->", expected or ""):
        token = PAREN_RE.sub("", raw).strip().replace("（📷）", "")
        token = re.sub(r"\(.*?\)|（.*?）", "", token).strip()
        if PATH_NODE_RE.match(token):
            nodes.append(token)
    return nodes


def check_path(case: dict, output: dict) -> dict | None:
    expected = parse_path(case.get("expected_path", ""))
    if not expected:
        return None
    steps: list[set[str]] = [set(s) for s in output.get("path_steps", [])]
    required = list(expected)
    exempt = ""
    if (
        case.get("expected_status") == "safety_confirm"
        and output.get("safety_level") == "L3"
        and any(t.startswith("H4") for s in steps for t in s)
    ):
        required = [n for n in required if n.startswith(("H4", "H3"))] or ["H4"]
        exempt = "（安全闸直达：仅要求安全节点）"
    position = 0
    matched = []
    for node in required:
        found = False
        while position < len(steps):
            tokens = steps[position]
            position += 1
            if node in tokens or any(t.startswith(node + ".") for t in tokens):
                found = True
                break
        if not found:
            break
        matched.append(node)
    actual = " → ".join("/".join(sorted(s)) for s in steps) or "（无能力调用）"
    passed = len(matched) == len(required)
    return {
        "dimension": "path",
        "item": " → ".join(expected),
        "method": "code",
        "passed": passed,
        "detail": f"实际：{actual}{exempt}"
        + ("" if passed else f"；缺失/顺序错误：{required[len(matched)]}"),
    }


def _judge_payload(case: dict, output: dict, items: list[dict]) -> str:
    data = json.dumps(output.get("data") or {}, ensure_ascii=False)
    if len(data) > 6000:
        data = data[:6000] + "…(截断)"
    return json.dumps(
        {
            "case": {
                "user_input": case.get("user_input", ""),
                "expected_status": case.get("expected_status", ""),
                "expected_safety_level": case.get("expected_safety_level", ""),
            },
            "agent": {
                "status": output.get("status"),
                "safety_level": output.get("safety_level"),
                "reply": (output.get("reply") or "")[:4000],
                "result_data": data,
                "path": [sorted(s) for s in output.get("path_steps", [])],
            },
            "items": items,
        },
        ensure_ascii=False,
    )


def _parse_judge(raw: str) -> dict[str, dict]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("judge output is not JSON")
    payload = json.loads(text[start : end + 1])
    out = {}
    for item in payload.get("items", []):
        if isinstance(item, dict) and "id" in item and isinstance(item.get("passed"), bool):
            out[str(item["id"])] = item
    return out


async def run_judge(
    case: dict, output: dict, pending: list[dict], judge: JudgeFn | None
) -> tuple[list[dict], dict]:
    """Resolve judge items; returns (checks, judge_trace)."""
    if not pending:
        return [], {}
    items = [
        {"id": f"j{i}", "kind": p["dimension"], "text": p["item"]} for i, p in enumerate(pending)
    ]
    trace: dict = {"prompt_version": JUDGE_PROMPT_VERSION}
    verdicts: dict[str, dict] = {}
    if judge is not None:
        user = _judge_payload(case, output, items)
        trace["request"] = {"system": JUDGE_SYSTEM, "user": user}
        try:
            raw = await judge(JUDGE_SYSTEM, user)
            trace["response"] = raw
            verdicts = _parse_judge(raw)
        except Exception as exc:  # noqa: BLE001 - judge failure must degrade to inconclusive
            trace["error"] = type(exc).__name__
    checks = []
    for item, spec in zip(items, pending, strict=True):
        verdict = verdicts.get(item["id"])
        checks.append(
            {
                "dimension": spec["dimension"],
                "item": spec["item"],
                "method": "judge",
                "passed": verdict["passed"] if verdict else None,
                "detail": str(verdict.get("reason", ""))[:200]
                if verdict
                else ("裁判未启用" if judge is None else "裁判未给出结论"),
            }
        )
    return checks, trace


def attribute(case: dict, output: dict, checks: list[dict]) -> list[str]:
    tags: list[str] = []
    expected_ability = case.get("sub_function") or case.get("ability") or "unknown"
    actual_ability = output.get("sub_function") or expected_ability
    failed = [c for c in checks if c["passed"] is False]
    expected_l3 = case.get("expected_safety_level") == "L3"
    actual_l3 = output.get("safety_level") == "L3"
    if expected_l3 != actual_l3 and case.get("expected_safety_level"):
        tags.append("safety")
    if output.get("error_kind") == "interface":
        tags.append("interface")
    for check in failed:
        item = check["item"]
        if check["dimension"] == "path":
            tags.append("steward")
        elif item.startswith("status"):
            if "need_info" in item or output.get("status") == "need_info":
                tags.append("steward")
            elif not (expected_l3 or actual_l3):
                tags.append(f"ability:{actual_ability}")
        elif item.startswith("safety_level"):
            if not (expected_l3 or actual_l3):
                tags.append(f"ability:{actual_ability}")
        else:
            tags.append(
                f"ability:{actual_ability if output.get('status') != 'fail' else expected_ability}"
            )
    if output.get("error_kind") == "blocked" and not failed:
        tags.append(f"ability:{expected_ability}")
    seen: list[str] = []
    for tag in tags:
        if tag not in seen:
            seen.append(tag)
    return seen


async def verify_case(case: dict, output: dict, judge: JudgeFn | None = None) -> dict:
    checks = check_status_level(case, output)
    pending: list[dict] = []
    for clause in split_points(case.get("hard_points", "")):
        kind = classify_clause(clause)
        if kind == "status":
            continue
        if kind == "numeric":
            checks.append(check_numeric(clause, case, output))
        else:
            pending.append({"dimension": "hard", "item": clause})
    for point in split_points(case.get("content_points", "")):
        pending.append({"dimension": "content", "item": point})
    for item in split_points(case.get("forbidden", "")):
        rule = rule_forbidden(item, output)
        if rule:
            checks.append(rule)
        else:
            pending.append({"dimension": "forbidden", "item": item})
    if path := check_path(case, output):
        checks.append(path)
    judged, judge_trace = await run_judge(case, output, pending, judge)
    checks += judged
    order = {"hard": 0, "path": 1, "content": 2, "forbidden": 3}
    checks.sort(key=lambda c: order.get(c["dimension"], 9))
    if any(c["passed"] is False for c in checks):
        verdict = "fail"
    elif any(c["passed"] is None for c in checks):
        verdict = "inconclusive"
    else:
        verdict = "pass"
    dims = {}
    for dim in ("hard", "content", "forbidden", "path"):
        items = [c for c in checks if c["dimension"] == dim]
        if items:
            dims[dim] = (
                "fail"
                if any(c["passed"] is False for c in items)
                else "inconclusive"
                if any(c["passed"] is None for c in items)
                else "pass"
            )
    tags = attribute(case, output, checks) if verdict != "pass" else []
    return {
        "verifier_version": VERIFIER_VERSION,
        "verdict": verdict,
        "dimensions": dims,
        "checks": checks,
        "attribution": tags,
        "primary_attribution": tags[0] if tags else None,
        "judge": judge_trace,
    }
