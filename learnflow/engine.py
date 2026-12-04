"""学习方式引擎：会话、步骤、工具、存储、并发。

分层定位
--------
本模块是 **Harness 层**：只负责「怎么跑一轮、怎么存、怎么锁」，代码里不出现任何
「课/题」的业务判断。业务语义全部来自两处——

- ``Mode`` 配置：有哪些步骤、每步能用什么工具、按什么规则跳转；
- 三个工具的代码实现：``_execute`` 里那几个分支（讲解、出题、判分）。

一次调用的执行流程
------------------
``handle_message`` 是五步骨架（详见各方法 docstring）::

    取会话锁 → 幂等检查 → 载入快照(工作副本) → 跑一轮 → 单事务提交

其中「跑一轮」= ``_run_turn``：调模型 → 执行它要的工具 → 回灌结果 → 按规则推进 → 再调模型，
直到模型不再要工具，或达到 ``max_tool_rounds``。

可靠性设计：三个"唯一"
----------------------
1. ``llm.complete`` 是**唯一**的外部不确定性——它被夹在「工作副本已就绪」和「尚未提交」
   之间，失败即整轮丢弃（``TurnFailed``），因此不需要任何补偿代码；
2. ``_advance`` 是**唯一**的步骤转移点——保证"界面显示什么"与"进度怎么算"永远一致；
3. ``store.commit_turn`` 是**唯一**的写入点——一句话的两条消息与幂等记录在同一事务里落地。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .clock import Clock
from .config import (
    CHOICES,
    DEFAULT_MAX_TOOL_ROUNDS,
    HISTORY_ROUNDS,
    PENDING_QUESTION_SUFFIX,
    SYSTEM_PROMPT_TEMPLATE,
    TOOLS_EMPTY_PLACEHOLDER,
)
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


class TurnFailed(Exception):
    """模型调用失败，这句话的所有效果都没有保存。

    抛出时机：``_run_turn`` 里任何一次 ``llm.complete`` 抛异常。
    语义保证：抛出时数据库**完全没有被触碰**（整轮都在工作副本上做），
    因此调用方可以放心用同一个 ``client_msg_id`` 重试。
    """


def _iso(at: datetime) -> str:
    """把 ``Clock`` 给出的时刻转成落库用的 ISO8601 字符串（保留时区信息）。"""
    return at.isoformat()


class Engine:
    """学习方式引擎：按配置驱动一节课的学习，并把状态持久化到 ``db_path``。

    一个 ``Engine`` 实例可以同时服务多个会话；会话之间互相隔离、互不等待。
    进程内只持有三样东西：**只读配置**（course / modes）、**注入依赖**
    （llm / clock）、**存储与锁的句柄**——所有可变状态都在 ``db_path`` 里。

    典型用法::

        engine = Engine("learnflow.db", course, modes, llm, clock)
        sid = engine.start_session("s1", "cells", "course")
        reply = engine.handle_message(sid, "开始吧", client_msg_id="m-1")
        engine.close()

    Args:
        db_path: 状态文件路径。后缀为 ``.json`` 时用 JSON 后端，其余走 SQLite。
        course: 课程数据（只读）。
        modes: ``{学习方式名: Mode}``，由 :func:`learnflow.modes.load_mode` 产出。
        llm: 模型客户端，需实现 ``complete(messages, tools) -> LLMResponse``。
        clock: 时钟，所有时间戳都从这里取，便于测试完全确定。
        max_tool_rounds: 一轮内最多调用模型的次数；小于 1 抛 ``ValueError``。

    Raises:
        ValueError: ``max_tool_rounds < 1``。
    """

    def __init__(self, db_path: str | Path, course: Course, modes: dict[str, Mode],
                 llm: LLMClient, clock: Clock,
                 max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS):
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
        """释放存储句柄。之后不应再调用本实例的其他方法。

        文件锁不在这里释放——它由 ``with SessionLock(...)`` 的退出保证，
        进程异常退出时由操作系统回收，所以无需人工清理。
        """
        self._store.close()

    def __enter__(self) -> "Engine":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def start_session(self, student_id: str, lesson_id: str, mode_name: str) -> str:
        """新建一个会话（一个学生 × 一节课 × 一种学习方式），返回会话 ID。

        初始状态取自 ``Mode.start``：计数为 0、无待答题、题池为空。
        若起点本身是终点步骤（``next`` 为空），``done`` 直接为 True。

        Args:
            student_id: 学生标识，仅作为元数据，不参与任何校验。
            lesson_id: 课 ID，必须在课程里存在。
            mode_name: 学习方式名，必须在 ``modes`` 里存在。

        Returns:
            新会话 ID（uuid4 十六进制串）。

        Raises:
            KeyError: 课或学习方式不存在。
        """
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
        """读取会话当前状态（只读快照，不影响后续处理）。

        Returns:
            ``SessionState``，其中 ``correct_count``/``wrong_count`` 是**当前步骤内**的计数，
            ``asked`` 是整个会话的出题历史（跨步骤累计）。

        Raises:
            KeyError: 会话不存在。
        """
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
        """读取对话历史（学生与助手交替出现，按时间先后）。

        只包含 ``student`` / ``assistant`` 两种角色：工具调用的往返只在**同一轮内**
        的临时 messages 里存在，不落历史。

        Raises:
            KeyError: 会话不存在。
        """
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
        """处理学生的一句话，返回本轮回复。

        五步骨架（每一步都有明确的失败语义）::

            ① 取会话锁   —— 同一会话串行（跨线程 + 跨进程），不同会话互不影响
            ② 幂等检查   —— 命中 client_msg_id 直接返回上次的 Reply，不调模型、不记历史
            ③ 载入快照   —— row.copy() 得到工作副本，后续所有修改都只改副本
            ④ 跑一轮     —— _run_turn：调模型 → 工具 → 回灌 → 推进 → 再调模型
            ⑤ 单事务提交 —— 状态 + 两条消息(student/assistant) + 幂等记录，一次落库

        Args:
            session_id: 会话 ID。
            text: 学生这句话的原文。
            client_msg_id: 客户端生成的幂等键；同会话内重复发送只处理一次。
                传 ``None`` 表示不需要幂等保护。

        Returns:
            ``Reply``：模型最后一句文字、处理完后的步骤、是否终点、
            本轮实际执行与被拒绝的工具名。

        Raises:
            KeyError: 会话不存在。
            TurnFailed: 模型调用失败；此时数据库未被触碰，可用同一 ``client_msg_id`` 重试。
        """
        self._load(session_id)                            # 不存在 → KeyError

        # 快路径：绝大多数重试都是"上一次其实已成功"，锁外命中就不必排队
        cached = self._store.find_reply(session_id, client_msg_id)
        if cached is not None:
            return cached

        with SessionLock(self._db_path, session_id):
            # 锁内二次检查：覆盖"两个请求同时到达"的竞态（Check-Lock-Check）
            cached = self._store.find_reply(session_id, client_msg_id)
            if cached is not None:
                return cached

            # 工作副本：整轮的可变状态都在这里，异常时随栈帧丢弃 → 天然 all-or-nothing
            row = self._load(session_id).copy()
            started = self._clock.now()
            reply = self._run_turn(row, text)             # 失败抛 TurnFailed，不落库
            finished = self._clock.now()

            row.updated_at = _iso(finished)
            self._store.commit_turn(
                row,
                [
                    MsgRow("student", text, _iso(started)),   # 学生话取开始处理时间
                    MsgRow("assistant", reply.text, _iso(finished)),  # 回复取处理完时间
                ],
                client_msg_id,
                reply,
            )
            return reply

    # ------------------------------------------------------------------ #
    # 一轮 agent loop
    # ------------------------------------------------------------------ #
    def _run_turn(self, row: SessionRow, text: str) -> Reply:
        """跑完一轮：调模型 → 执行工具 → 回灌结果 → 按规则推进 → 再调模型。

        终止条件（任意一条满足即退出）：
        1. 模型这次没有返回 ``tool_calls``；
        2. 模型调用次数达到 ``max_tool_rounds``——此时**最后一次返回里的工具仍会执行**，
           只是不再回调模型。

        状态修改**全部发生在 ``row``（工作副本）上**，本方法不写数据库。
        因此模型一旦抛异常，整轮效果随异常一起消失，调用方无需做任何补偿。

        Args:
            row: 会话工作副本；本方法会就地修改它（步骤、计数、待答题、题池）。
            text: 学生这句话。

        Returns:
            ``Reply``，``step``/``done`` 取的是**处理完之后**的状态。

        Raises:
            TurnFailed: 任意一次 ``llm.complete`` 抛异常。
        """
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
            # ① 只暴露"当前步骤"允许的工具，顺序沿用配置声明顺序（顺序影响模型的选择偏好）
            tools = [TOOL_SPECS[name] for name in current.tools]

            try:
                response = self._llm.complete(messages, tools)
            except Exception as e:                       # 模型失败 → 整轮作废
                raise TurnFailed(f"模型调用失败：{e}") from e

            last_text = response.text                    # 最终 Reply.text 取"最后一次"返回的文字
            messages.append(_assistant_message(response))

            if not response.tool_calls:                  # ② 终止条件一：模型不再要工具
                break

            for call in response.tool_calls:
                # ③ 逐个调用重新取"当前步骤"：前面的调用可能已经让步骤变了
                #    （例：explain 执行完立刻从 explain 跳到 practice），
                #    后面的调用必须按新步骤判定可用性，不能用循环外的快照。
                current = self._step(mode, row)
                if call.name in current.tools:
                    result = self._execute(row, mode, lesson, call)   # ④ 只改工作副本
                    executed.append(call.name)
                    target = self._advance(mode, row, call.name)      # ⑤ 规则短路，首条命中生效
                    if target is not None:
                        self._enter_step(mode, row, target)           # ⑥ 计数清零 + 待答题作废
                else:
                    result = (
                        f"工具 {call.name} 在当前步骤 {current.name} 不可用，"
                        f"这一步可以用的工具是 {list(current.tools)}。"
                    )
                    rejected.append(call.name)
                # ⑦ 被拒绝的调用也必须回灌：llm.py 规定每个 tool_call 都要有对应结果，
                #    否则真实模型会直接报错。tool_call_id 必须与发起时一致。
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": result,
                })

            if rounds >= self._max_tool_rounds:
                # ⑧ 终止条件二：最后一批工具已执行完，只是不再回调模型
                break

        return Reply(
            text=last_text,
            step=row.step,                       # 处理完之后的步骤
            done=mode.is_terminal(row.step),
            executed_tools=tuple(executed),      # 不看有没有实际效果，执行了就记
            rejected_tools=tuple(rejected),
        )

    # ------------------------------------------------------------------ #
    # 步骤与转移
    # ------------------------------------------------------------------ #
    @staticmethod
    def _step(mode: Mode, row: SessionRow) -> Step:
        """取会话当前所在的步骤定义（``Step``：可用工具 + 转移规则）。"""
        return mode.steps[row.step]

    def _advance(self, mode: Mode, row: SessionRow, tool: str) -> str | None:
        """按当前步骤的 ``next`` 声明顺序检查，**第一条满足的规则**生效。

        这是全项目**唯一**的步骤转移判定点，三种条件各有语义：

        - ``after_tool``：本次执行的工具名正好等于规则里写的工具；
        - ``correct_count``：本步骤内累计答对数 ≥ 阈值；
        - ``wrong_count``：本步骤内累计答错数 ≥ 阈值。

        注意"短路"是有意设计：写在前面的规则优先级更高。例如 ``pretest`` 里
        ``wrong_count: 1`` 写在 ``correct_count: 2`` 之前，所以答错一次会立刻转入讲解，
        而不会被后面的规则"覆盖"。

        Args:
            mode: 学习方式。
            row: 会话工作副本（只读，本方法不修改状态）。
            tool: 本次刚执行完的工具名，供 ``after_tool`` 条件比对。

        Returns:
            命中的目标步骤名；没有任何规则满足时返回 ``None``（留在原步骤）。
        """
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
        """进入新步骤，并施加"跨步骤不继承"的三项副作用。

        题目规定：进入新步骤时答对/答错计数清零、待答题清空。
        **``asked``（题池游标）刻意不清零**——题目要求"计数跨步骤累计"，
        否则每换一步都会从第一题重新出题。
        """
        row.step = step
        row.done = mode.is_terminal(step)
        row.correct_count = 0        # 计数作用域是「当前步骤」
        row.wrong_count = 0
        row.pending_question = None  # 待答题作废

    # ------------------------------------------------------------------ #
    # 三个工具（业务语义由代码保证，不由模型判断）
    # ------------------------------------------------------------------ #
    def _execute(self, row: SessionRow, mode: Mode, lesson: Lesson, call: ToolCall) -> str:
        """执行一个工具调用，返回要回灌给模型的文本结果。

        调用方（``_run_turn``）已保证 ``call.name`` 在这一步的 ``tools`` 里，
        因此这里只需分派。三个工具都可能修改 ``row``（工作副本），但都不写数据库。

        Returns:
            工具结果文本。这份文本会作为 ``role="tool"`` 消息的 ``content`` 回灌模型，
            同时也是学生能看到的内容（``explain``/``ask_question`` 的结果拼进回复）。
        """
        if call.name == "explain":
            return lesson.content
        if call.name == "ask_question":
            return self._ask_question(row, lesson)
        if call.name == "grade_answer":
            return self._grade_answer(row, lesson, call.args)
        return f"未知工具 {call.name}。"      # 兜底：配置校验已排除未知工具，理论上不可达

    @staticmethod
    def _ask_question(row: SessionRow, lesson: Lesson) -> str:
        """出下一道题：按课程顺序取第一道**本会话没出过**的题。

        全都出过时从第一题重新开始（题目要求"都出过了就从第一题重新开始"）。
        新题会成为待答题，并**替换**之前没答的那道；同时追加到 ``row.asked``。

        Returns:
            题干 + 四个选项的文本。**不含正确答案**——判分归代码，答案不能泄给模型。
        """
        questions = lesson.questions
        if not questions:
            return "这节课没有题目。"

        asked = set(row.asked)
        fresh = [q for q in questions if q.id not in asked]
        question = fresh[0] if fresh else questions[0]   # 全出过了 → 从第一题重来
        row.asked.append(question.id)
        row.pending_question = question.id

        lines = [question.prompt]
        lines.extend(f"{letter}. {option}" for letter, option in zip(CHOICES, question.options))
        return "\n".join(lines)

    @staticmethod
    def _grade_answer(row: SessionRow, lesson: Lesson, args: dict[str, Any]) -> str:
        """判分：由代码比对答案，**不由模型判断**。

        有效性检查是"早退"设计——任何一项不合法都直接返回提示，
        **不改动任何状态**（尤其是待答题要保留，让学生能重答）。

        归一化：``strip().upper()``，所以 ``" b "`` 与 ``"B"`` 等价。

        Returns:
            给模型（也给学生）看的判分结果文本。
        """
        if row.pending_question is None:
            return "当前没有待回答的题目。"

        choice = args.get("choice") if isinstance(args, dict) else None
        if not isinstance(choice, str):
            return "无效的选项：choice 必须是 A、B、C 或 D。"
        normalized = choice.strip().upper()
        if normalized not in CHOICES:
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
        """拼出本次要送给模型的 messages（system + 最近窗口 + 当前这句话）。

        三段结构：

        1. **system**：只放"模型此刻必须知道"的最小上下文——学什么、在哪一步、
           这一步能用什么工具、以及"别自己判分"；
        2. **历史窗口**：最近 ``HISTORY_ROUNDS`` 轮（= ``2 * HISTORY_ROUNDS`` 条消息）。
           题目要求"至少最近 5 轮"，所以按轮截取而不是按条；
        3. **当前这句话**：必须以 ``user`` 结尾。

        刻意**不**把工具调用的往返写进历史：历史是给学生看的对话，
        工具的中间过程只在同一轮的临时 messages 里存在。
        """
        current = self._step(mode, row)
        system = SYSTEM_PROMPT_TEMPLATE.format(
            lesson_title=lesson.title,
            mode_name=mode.name,
            step_name=current.name,
            tools=list(current.tools) or TOOLS_EMPTY_PLACEHOLDER,
        )
        if row.pending_question:
            system += PENDING_QUESTION_SUFFIX.format(question_id=row.pending_question)

        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]

        window = self._store.read_history(row.session_id)[-2 * HISTORY_ROUNDS:]
        for m in window:
            role = "user" if m.role == "student" else "assistant"
            messages.append({"role": role, "content": m.text})

        messages.append({"role": "user", "content": text})
        return messages

    # ------------------------------------------------------------------ #
    def _load(self, session_id: str) -> SessionRow:
        """读取会话快照；不存在时抛 ``KeyError``（对外契约的一部分）。

        注意返回的是**新构造的对象**，调用方若打算修改，应再 ``.copy()`` 一次
        ——``handle_message`` 就是这么做的，以此获得"整轮可丢弃"的工作副本。
        """
        row = self._store.load_session(session_id)
        if row is None:
            raise KeyError(session_id)
        return row


def _assistant_message(response: LLMResponse) -> dict[str, Any]:
    """把 ``LLMResponse`` 转成 messages 里的 assistant 消息。

    有工具调用时必须带上 ``tool_calls``（含唯一 ``id``），
    后续 ``role="tool"`` 消息靠这个 ``id`` 与之一一对应。
    """
    message: dict[str, Any] = {"role": "assistant", "content": response.text}
    if response.tool_calls:
        message["tool_calls"] = [
            {"id": call.id, "name": call.name, "args": dict(call.args or {})}
            for call in response.tool_calls
        ]
    return message


def _find_question(lesson: Lesson, question_id: str) -> Question | None:
    """按 ID 在课里找题；找不到返回 ``None``（由调用方决定如何兜底）。"""
    for question in lesson.questions:
        if question.id == question_id:
            return question
    return None
