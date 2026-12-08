"""Problem-episode boundaries for user conversations (P5): rules first, HY4 second.

A *problem episode* is one user goal across one or more turns. Rules decide the obvious cases
(answering a pending question card, confirm/refuse); otherwise the HY4 Verifier classifies the
turn. Low confidence never silently merges: the result is ``uncertain`` and the episode stays
unsealed for review in the testbench.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from personal_agent.runtime.prompts import render_prompt

PROMPT_DIR = Path(__file__).parent / "prompts"
ACTIONS = {"continue", "new_problem", "resume_problem", "split_message", "uncertain"}
CONFIRM_WORDS = re.compile(r"^(?:确认|同意|好的?|可以|行|嗯|是的?|不同意|拒绝|不用了?|算了|取消)[。！!,.，]*$")
NEW_TOPIC = re.compile(r"^(?:另外|换个问题|再问一个|还有个事|顺便问|对了)")
MIN_CONFIDENCE = 0.6

Classifier = Callable[[str, str], Awaitable[str]]


@dataclass
class Boundary:
    action: str
    episode_id: str | None
    confidence: float
    reason: str
    goal_summary: str = ""
    method: str = "rule"


def rule_boundary(turn: dict, episodes: list[dict]) -> Boundary | None:
    """turn: {text, ask_id?}; episodes: open ones, newest last, each {episode_id, pending_ask_id,
    goal_summary, sealed}."""
    open_eps = [e for e in episodes if not e.get("sealed")]
    ask_id = turn.get("ask_id")
    if ask_id:
        for episode in reversed(open_eps):
            if episode.get("pending_ask_id") == ask_id:
                return Boundary("continue", episode["episode_id"], 1.0, "回答该问题的追问卡")
    text = (turn.get("text") or "").strip()
    last = open_eps[-1] if open_eps else None
    if last and last.get("pending_ask_id") and CONFIRM_WORDS.match(text):
        return Boundary("continue", last["episode_id"], 0.95, "确认/拒绝上一轮待确认事项")
    if not open_eps:
        return Boundary("new_problem", None, 1.0, "没有进行中的问题")
    if NEW_TOPIC.match(text) and not last.get("pending_ask_id"):
        return Boundary("new_problem", None, 0.7, "出现明确的换题标记")
    return None


def _parse(raw: str, episodes: list[dict]) -> Boundary:
    text = (raw or "").strip()
    start, end = text.find("{"), text.rfind("}")
    try:
        payload = json.loads(text[start : end + 1]) if 0 <= start < end else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    action = str(payload.get("action", "uncertain"))
    if action not in ACTIONS:
        action = "uncertain"
    known = {e["episode_id"] for e in episodes}
    episode_id = str(payload.get("episode_id") or "") or None
    if action in {"continue", "resume_problem"} and episode_id not in known:
        if action == "continue" and episodes:
            episode_id = episodes[-1]["episode_id"]
        else:
            action, episode_id = "uncertain", None
    try:
        confidence = max(0.0, min(1.0, float(payload.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < MIN_CONFIDENCE and action != "new_problem":
        action = "uncertain"
    return Boundary(
        action,
        episode_id,
        confidence,
        str(payload.get("reason", ""))[:120],
        str(payload.get("goal_summary", ""))[:80],
        method="verifier",
    )


async def classify_boundary(
    turn: dict, episodes: list[dict], classifier: Classifier | None = None
) -> Boundary:
    if decided := rule_boundary(turn, episodes):
        return decided
    if classifier is None:
        last = [e for e in episodes if not e.get("sealed")][-1]
        return Boundary("uncertain", last["episode_id"], 0.4, "无 Verifier 模型，暂按原问题待复核")
    payload = {
        "latest_user_message": (turn.get("text") or "")[:2000],
        "episodes": [
            {
                "episode_id": e["episode_id"],
                "goal_summary": e.get("goal_summary", ""),
                "last_turns": e.get("last_turns", [])[-4:],
                "sealed": bool(e.get("sealed")),
            }
            for e in episodes[-6:]
        ],
    }
    try:
        raw = await classifier(render_prompt(PROMPT_DIR, "grouping.md"),
                               json.dumps(payload, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 - grouping must never break the conversation
        last = [e for e in episodes if not e.get("sealed")][-1]
        return Boundary("uncertain", last["episode_id"], 0.0, f"分组模型失败：{type(exc).__name__}")
    return _parse(raw, episodes)
