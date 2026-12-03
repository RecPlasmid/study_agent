"""学习方式引擎：会话、步骤、工具、存储、并发。

分层：本模块是 **Harness 层**（怎么跑一轮、怎么存、怎么锁），业务语义全部来自
``Mode`` 配置 + 三个工具的代码实现。这里不出现任何「课/题」的业务判断，
只做「取工具 → 执行 → 判规则 → 换步骤」。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .clock import Clock
from .llm import TOOL_SPECS, LLMClient
from .models import (
    Course,
    Lesson,
    LLMResponse,
    Message,
    Question,
    Reply,
    SessionState,
    ToolCall,
)
from .modes import Mode, Step
from .storage import SessionLock, SessionRow, Store, MsgRow, open_store

_CHOICES = ("A", "B", "C", "D")

#: 送给模型的最近历史轮数（一轮 = 学生一句 + 回复一句）。
HISTORY_ROUNDS = 5


class TurnFailed(Exception):
    """模型调用失败，这句话的所有效果都没有保存。"""


def _iso(at: datetime) -> str:
    return at.isoformat()


class Engine:
    def __init__(self, db_path: str | Path, course: Course, modes: dict[str, Mode],
                 llm: LLMClient, clock: Clock, max_tool_rounds: int = 4):
        if max_tool_rounds < 1:
            raise ValueError(f"max_tool_rounds 必须是正整数，收到 {max_tool_rounds!r}")
        self._db_path = Path(db_path)
        self._course = course
        self._modes = dict(modes)
        self._llm = llm
        self._clock = clock
        self._max_tool_rounds = max_tool_rounds
        self._store: Store = open_store(self._db_path)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def close(self) -> None:
        self._store.close()

    def __enter__(self) -> "Engine":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def start_session(self, student_id: str, lesson_id: str, mode_name: str) -> str:
        lesson = self._course.lesson(lesson_id)          # 不存在 → KeyError
        mode = self._modes[mode_name]                    # 不存在 → KeyError
        session_id = uuid.uuid4().hex
        now = _iso(self._clock.now())
        row = SessionRow(
            session_id=session_id,
            student_id=student_id,
            lesson_id=lesson.id,
            mode=mode_name,
            step=mode.start,
            done=mode.is_terminal(mode.start),
            correct_count=0,
            wrong_count=0,
            pending_question=None,
            asked=[],
            created_at=now,
            updated_at=now,
        )
        self._store.create_session(row, [])
        return session_id

    def state(self, session_id: str) -> SessionState:
        row = self._load(session_id)
        return SessionState(
            session_id=row.session_id,
            student_id=row.student_id,
            lesson_id=row.lesson_id,
            mode=row.mode,
            step=row.step,
            done=row.done,
            correct_count=row.correct_count,
            wrong_count=row.wrong_count,
            pending_question=row.pending_question,
            asked=tuple(row.asked),
        )

    def history(self, session_id: str) -> list[Message]:
        self._load(session_id)                            # 不存在 → KeyError
        return [
            Message(role=m.role, text=m.text, at=datetime.fromisoformat(m.at))  # type: ignore[arg-type]
            for m in self._store.read_history(session_id)
        ]

    # ------------------------------------------------------------------ #
    # 一句话
    # ------------------------------------------------------------------ #
    def handle_message(self, session_id: str, text: str,
                       client_msg_id: str | None = None) -> Reply:
        self._load(session_id)                            # 不存在 → KeyError

        # 快路径：已处理过的 ID 不必排队
        cached = self._store.find_reply(session_id, client_msg_id)
        if cached is not None:
            return cached

        with SessionLock(self._db_path, session_id):
            # 锁内二次检查：并发同 ID 只处理一次
            cached = self._store.find_reply(session_id, client_msg_id)
            if cached is not None:
                return cached

            row = self._load(session_id).copy()
            started = self._clock.now()
            reply = self._run_turn(row, text)             # 失败抛 TurnFailed，不落库
            finished = self._clock.now()

            row.updated_at = _iso(finished)
            self._store.commit_turn(
                row,
                [
                    MsgRow("student", text, _iso(started)),
                    MsgRow("assistant", reply.text, _iso(finished)),
                ],
                client_msg_id,
                reply,
            )
            return reply

    # ------------------------------------------------------------------ #
    # 一轮 agent loop
    # ------------------------------------------------------------------ #
    def _run_turn(self, row: SessionRow, text: str) -> Reply:
        mode = self._modes[row.mode]
        lesson = self._course.lesson(row.lesson_id)

        messages = self._build_messages(row, mode, lesson, text)
        executed: list[str] = []
        rejected: list[str] = []
        last_text = ""
        rounds = 0

        while True:
            rounds += 1
            current = self._step(mode, row)
            tools = [TOOL_SPECS[name] for name in current.tools]

            try:
                response = self._llm.complete(messages, tools)
            except Exception as e:                       # 模型失败 → 整轮作废
                raise TurnFailed(f"模型调用失败：{e}") from e

            last_text = response.text
            messages.append(_assistant_message(response))

            if not response.tool_calls:
                break

            for call in response.tool_calls:
                # 逐个调用重新判定：前面的调用可能已经改变了步骤
                current = self._step(mode, row)
                if call.name in current.tools:
                    result = self._execute(row, mode, lesson, call)
                    executed.append(call.name)
                    target = self._advance(mode, row, call.name)
                    if target is not None:
                        self._enter_step(mode, row, target)
                else:
                    result = (
                        f"工具 {call.name} 在当前步骤 {current.name} 不可用，"
                        f"这一步可以用的工具是 {list(current.tools)}。"
                    )
                    rejected.append(call.name)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": result,
                })

            if rounds >= self._max_tool_rounds:
                # 最后一批工具已执行，不再调用模型
                break

        return Reply(
            text=last_text,
            step=row.step,
            done=mode.is_terminal(row.step),
            executed_tools=tuple(executed),
            rejected_tools=tuple(rejected),
        )

    # ------------------------------------------------------------------ #
    # 步骤与转移
    # ------------------------------------------------------------------ #
    @staticmethod
    def _step(mode: Mode, row: SessionRow) -> Step:
        return mode.steps[row.step]

    def _advance(self, mode: Mode, row: SessionRow, tool: str) -> str | None:
        """按当前步骤的 ``next`` 顺序检查，第一条满足的规则生效。"""
        for rule in self._step(mode, row).next:
            if rule.condition == "after_tool":
                if rule.value == tool:
                    return rule.to
            elif rule.condition == "correct_count":
                if row.correct_count >= rule.value:
                    return rule.to
            elif rule.condition == "wrong_count":
                if row.wrong_count >= rule.value:
                    return rule.to
        return None

    @staticmethod
    def _enter_step(mode: Mode, row: SessionRow, step: str) -> None:
        row.step = step
        row.done = mode.is_terminal(step)
        row.correct_count = 0        # 计数作用域是「当前步骤」
        row.wrong_count = 0
        row.pending_question = None  # 待答题作废

    # ------------------------------------------------------------------ #
    # 三个工具（业务语义由代码保证，不由模型判断）
    # ------------------------------------------------------------------ #
    def _execute(self, row: SessionRow, mode: Mode, lesson: Lesson, call: ToolCall) -> str:
        if call.name == "explain":
            return lesson.content
        if call.name == "ask_question":
            return self._ask_question(row, lesson)
        if call.name == "grade_answer":
            return self._grade_answer(row, lesson, call.args)
        return f"未知工具 {call.name}。"

    @staticmethod
    def _ask_question(row: SessionRow, lesson: Lesson) -> str:
        questions = lesson.questions
        if not questions:
            return "这节课没有题目。"

        asked = set(row.asked)
        fresh = [q for q in questions if q.id not in asked]
        question = fresh[0] if fresh else questions[0]   # 全出过了 → 从第一题重来
        row.asked.append(question.id)
        row.pending_question = question.id

        lines = [question.prompt]
        lines.extend(f"{letter}. {option}" for letter, option in zip(_CHOICES, question.options))
        return "\n".join(lines)

    @staticmethod
    def _grade_answer(row: SessionRow, lesson: Lesson, args: dict[str, Any]) -> str:
        if row.pending_question is None:
            return "当前没有待回答的题目。"

        choice = args.get("choice") if isinstance(args, dict) else None
        if not isinstance(choice, str):
            return "无效的选项：choice 必须是 A、B、C 或 D。"
        normalized = choice.strip().upper()
        if normalized not in _CHOICES:
            return f"无效的选项 {choice!r}：choice 必须是 A、B、C 或 D。"

        question = _find_question(lesson, row.pending_question)
        row.pending_question = None
        if question is None:                              # 数据不一致的兜底
            return "找不到当前题目，这道题作废。"

        if normalized == question.answer.strip().upper():
            row.correct_count += 1
            return "回答正确。"
        row.wrong_count += 1
        return f"回答错误，正确答案是 {question.answer}。"

    # ------------------------------------------------------------------ #
    # 消息组织
    # ------------------------------------------------------------------ #
    def _build_messages(self, row: SessionRow, mode: Mode, lesson: Lesson,
                        text: str) -> list[dict[str, Any]]:
        current = self._step(mode, row)
        system = (
            f"你是一位学习伙伴，正在陪学生学《{lesson.title}》。\n"
            f"当前学习方式：{mode.name}；当前步骤：{current.name}。\n"
            f"这一步你可以调用这些工具：{list(current.tools) or '（无）'}。\n"
            "判分由系统完成，你不需要自己判断答案对错。"
        )
        if row.pending_question:
            system += f"\n当前待回答的题号：{row.pending_question}。"

        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]

        window = self._store.read_history(row.session_id)[-2 * HISTORY_ROUNDS:]
        for m in window:
            role = "user" if m.role == "student" else "assistant"
            messages.append({"role": role, "content": m.text})

        messages.append({"role": "user", "content": text})
        return messages

    # ------------------------------------------------------------------ #
    def _load(self, session_id: str) -> SessionRow:
        row = self._store.load_session(session_id)
        if row is None:
            raise KeyError(session_id)
        return row


def _assistant_message(response: LLMResponse) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": response.text}
    if response.tool_calls:
        message["tool_calls"] = [
            {"id": call.id, "name": call.name, "args": dict(call.args or {})}
            for call in response.tool_calls
        ]
    return message


def _find_question(lesson: Lesson, question_id: str) -> Question | None:
    for question in lesson.questions:
        if question.id == question_id:
            return question
    return None
