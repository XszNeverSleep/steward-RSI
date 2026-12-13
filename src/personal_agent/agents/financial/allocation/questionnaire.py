"""F5.1 question bank and scoring thresholds.

Product docs only specify "8 fixed questions, 1–5 points per option, middle
option = 3". Question texts, options and level bands are an engineering
completion pending product confirmation; change them only here.
"""

from __future__ import annotations

from dataclasses import dataclass

LETTERS = ("A", "B", "C", "D", "E")


@dataclass(frozen=True)
class Question:
    number: int
    topic: str
    text: str
    options: tuple[str, str, str, str, str]


QUESTIONS: tuple[Question, ...] = (
    Question(1, "资金使用期限", "这笔钱预计多久之内会用到？",
             ("1 年内", "1–3 年", "3–5 年", "5–10 年", "10 年以上")),
    Question(2, "年龄", "您的年龄是？",
             ("60 岁及以上", "50–59 岁", "40–49 岁", "30–39 岁", "30 岁以下")),
    Question(3, "收入稳定性", "您的收入稳定性如何？",
             ("没有固定收入", "不太稳定", "一般", "比较稳定", "很稳定且每月有结余")),
    Question(4, "可接受亏损", "如果投资出现亏损，您最多能接受多大幅度？",
             ("不能亏", "5% 以内", "5%–15%", "15%–30%", "30% 以上")),
    Question(5, "投资知识", "您对投资知识的了解程度？",
             ("完全不了解", "了解很少", "一般", "比较熟悉", "非常熟悉")),
    Question(6, "投资经验", "您过去的投资经验主要是？",
             ("基本没有", "只存过定期或货币类", "买过债券类或混合类",
              "有股票等权益类投资经验", "权益类投资经验 5 年以上")),
    Question(7, "投资目标", "您的投资主要目标是？",
             ("保住本金为主", "稳定增值", "收益与稳定兼顾",
              "追求较高收益", "追求高收益，接受大幅波动")),
    Question(8, "亏损 15% 时的做法", "如果投资一段时间后亏损了 15%，您会怎么做？",
             ("立即全部卖出", "卖出一部分", "继续持有观察", "小幅加仓", "大幅逢低加仓")),
)

QUESTION_COUNT = len(QUESTIONS)

# (inclusive upper bound of total score, level key)
LEVEL_BANDS: tuple[tuple[int, str], ...] = (
    (14, "conservative"),
    (20, "moderate"),
    (27, "balanced"),
    (33, "growth"),
    (40, "aggressive"),
)

# Q4 asks for the maximum acceptable loss. Use the upper end of each band; "30% 以上" adds no
# stricter cap beyond the level's own drawdown preset.
MAX_LOSS_BY_OPTION = {"A": 0.0, "B": 0.05, "C": 0.15, "D": 0.30}


def max_loss_of_answers(answers: dict) -> float | None:
    """The user's stated loss tolerance from Q4, if that answer exists."""
    letter = answers.get(4) or answers.get("4")
    return MAX_LOSS_BY_OPTION.get(str(letter or "").strip().upper())

# Answer pairs that contradict each other: (question, letters, question, letters).
CONTRADICTIONS: tuple[tuple[int, str, int, str], ...] = (
    (4, "A", 7, "DE"),
    (1, "A", 4, "DE"),
    (1, "A", 8, "DE"),
    (6, "A", 5, "DE"),
)


def score_of(letter: str) -> int:
    return LETTERS.index(letter) + 1


def option_text(number: int, letter: str) -> str:
    return QUESTIONS[number - 1].options[LETTERS.index(letter)]


def age_option(age: int) -> str:
    if age >= 60:
        return "A"
    if age >= 50:
        return "B"
    if age >= 40:
        return "C"
    if age >= 30:
        return "D"
    return "E"


def remaining_numbers(answers: dict[int, str]) -> list[int]:
    return [number for number in range(1, QUESTION_COUNT + 1) if number not in answers]


def render_questions(numbers: list[int]) -> str:
    """All remaining questions at once, so the user can answer in one message."""
    return "\n".join(render_question(number) for number in numbers)


def render_question(number: int) -> str:
    question = QUESTIONS[number - 1]
    options = "  ".join(f"{letter}. {text}" for letter, text in zip(LETTERS, question.options, strict=True))
    return f"第 {number} 题：{question.text}\n{options}"
