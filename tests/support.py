"""测试用的共享小工具（不是 pytest fixture，测试文件直接 import）。"""
from __future__ import annotations

import itertools
from datetime import datetime, timezone
from pathlib import Path

from learnflow.models import LLMResponse, ToolCall

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
COURSE_FILE = SAMPLES / "cell_biology.json"
MODES_DIR = SAMPLES / "modes"


class FixedClock:
    """可控时钟：每次 now() 返回当前值并把内部时间推进 step_seconds 秒。"""

    def __init__(self, step_seconds: int = 1):
        self._now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._step = step_seconds

    def now(self) -> datetime:
        current = self._now
        self._now = self._now.replace(second=self._now.second + self._step)
        return current


class StaticClock:
    """永远返回同一时刻。"""

    def __init__(self, at: datetime | None = None):
        self._at = at or datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._at


_seq = itertools.count(1)


def tool_call(name: str, **args) -> ToolCall:
    """造一个 id 唯一的工具调用。"""
    return ToolCall(f"call-{next(_seq)}", name, args)


def llm_call(name: str, **args) -> LLMResponse:
    """脚本：模型返回一个工具调用。"""
    return LLMResponse(tool_calls=(tool_call(name, **args),))


def llm_calls(*items) -> LLMResponse:
    """脚本：模型一次返回多个工具调用。

    每项可以是工具名（无参数）或 ``(工具名, 参数字典)``。
    """
    calls = []
    for item in items:
        if isinstance(item, str):
            name, args = item, {}
        elif len(item) == 1:
            name, args = item[0], {}
        else:
            name, args = item
        calls.append(tool_call(name, **args))
    return LLMResponse(tool_calls=tuple(calls))


def llm_text(text: str = "好的") -> LLMResponse:
    """脚本：模型返回纯文本。"""
    return LLMResponse(text=text)
