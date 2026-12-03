"""FR-4：三个工具的语义（由代码保证，不由模型判断）。"""
from __future__ import annotations

import pytest

from learnflow.llm import ScriptedLLM
from learnflow.models import Course

from support import COURSE_FILE, llm_call, llm_text


@pytest.fixture
def lesson_cells():
    return Course.load(COURSE_FILE).lesson("cells")


def tool_results(llm: ScriptedLLM, round_index: int = 1) -> list[str]:
    """取某一轮模型调用里回灌的 tool 消息内容。"""
    messages = llm.calls[round_index][0]
    return [m["content"] for m in messages if m.get("role") == "tool"]


def ask_scripts(n: int) -> list:
    """n 轮「出题 → 说一句」，每个 LLMResponse 的 tool_call id 唯一。"""
    out = []
    for _ in range(n):
        out.extend([llm_call("ask_question"), llm_text("题来了")])
    return out


def test_explain_returns_lesson_content(engine_factory, lesson_cells):
    llm = ScriptedLLM([llm_call("explain"), llm_text("讲完了")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    reply = eng.handle_message(sid, "开始")
    assert reply.executed_tools == ("explain",)
    assert tool_results(llm) == [lesson_cells.content]
    assert reply.step == "practice"


def test_ask_question_follows_course_order(engine_factory):
    llm = ScriptedLLM(ask_scripts(5))
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")

    for _ in range(5):
        eng.handle_message(sid, "下一题")

    assert eng.state(sid).asked == ("cells-q1", "cells-q2", "cells-q3", "cells-q4", "cells-q1")


def test_ask_question_result_has_no_answer(engine_factory, lesson_cells):
    llm = ScriptedLLM(ask_scripts(1))
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")
    eng.handle_message(sid, "出题")

    content = tool_results(llm)[0]
    question = lesson_cells.questions[0]
    assert question.prompt in content
    for option in question.options:
        assert option in content
    assert "答案" not in content
    assert "answer" not in content


def test_new_ask_replaces_pending_question(engine_factory):
    llm = ScriptedLLM(ask_scripts(2))
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")

    eng.handle_message(sid, "第一题")
    assert eng.state(sid).pending_question == "cells-q1"
    eng.handle_message(sid, "换一题")
    assert eng.state(sid).pending_question == "cells-q2"


@pytest.mark.parametrize("choice", ["B", "b", " B ", "b\n"])
def test_grade_answer_accepts_case_and_whitespace(engine_factory, choice):
    llm = ScriptedLLM([
        llm_call("ask_question"),
        llm_call("grade_answer", choice=choice),
        llm_text("对了"),
    ])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")
    reply = eng.handle_message(sid, "B")

    state = eng.state(sid)
    assert reply.executed_tools == ("ask_question", "grade_answer")
    assert state.correct_count == 1
    assert state.wrong_count == 0
    assert state.pending_question is None


@pytest.mark.parametrize("args", [{}, {"choice": 1}, {"choice": None}, {"choice": "E"}, {"choice": ""},
                                  {"choice": "AB"}])
def test_grade_answer_invalid_choice_keeps_pending(engine_factory, args):
    llm = ScriptedLLM([
        llm_call("ask_question"),
        llm_call("grade_answer", **args),
        llm_text("没判"),
    ])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")
    reply = eng.handle_message(sid, "?")

    state = eng.state(sid)
    assert reply.executed_tools == ("ask_question", "grade_answer")
    assert state.pending_question == "cells-q1"
    assert (state.correct_count, state.wrong_count) == (0, 0)


def test_grade_answer_without_pending_question(engine_factory):
    llm = ScriptedLLM([llm_call("grade_answer", choice="B"), llm_text("没有题")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")
    reply = eng.handle_message(sid, "B")

    state = eng.state(sid)
    assert reply.executed_tools == ("grade_answer",)
    assert (state.correct_count, state.wrong_count) == (0, 0)
    assert state.pending_question is None


def test_wrong_answer_triggers_transition(engine_factory):
    """pretest 的 next 先判 wrong_count>=1 → explain，转移时计数与待答题清零。"""
    llm = ScriptedLLM([
        llm_call("ask_question"),
        llm_call("grade_answer", choice="A"),      # cells-q1 正确答案是 B
        llm_text("答错了"),
    ])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")
    reply = eng.handle_message(sid, "A")

    state = eng.state(sid)
    assert reply.step == "explain"
    assert state.done is False
    assert (state.correct_count, state.wrong_count) == (0, 0)
    assert state.pending_question is None
    assert state.asked == ("cells-q1",)


def test_asked_accumulates_across_steps(engine_factory):
    """FR-4.2：出题历史跨步骤累计，不随转移清空。"""
    llm = ScriptedLLM([
        # 第 1 轮：出 q1 → 答错 → 进 explain
        llm_call("ask_question"),
        llm_call("grade_answer", choice="A"),
        llm_text("答错了"),
        # 第 2 轮：讲解 → 进 practice
        llm_call("explain"),
        llm_text("讲完了"),
        # 第 3 轮：practice 里再出题 → 应该是 q2
        llm_call("ask_question"),
        llm_text("下一题"),
    ])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "pretest")

    eng.handle_message(sid, "A")
    assert eng.state(sid).step == "explain"
    eng.handle_message(sid, "继续")
    assert eng.state(sid).step == "practice"
    eng.handle_message(sid, "再来一题")

    state = eng.state(sid)
    assert state.asked == ("cells-q1", "cells-q2")
    assert state.pending_question == "cells-q2"


def test_ask_question_on_lesson_without_questions(engine_factory):
    """课程里没有题时的兜底：不炸，给出可读结果。"""
    from learnflow.models import Course
    from learnflow.modes import load_mode

    course = Course.from_dict({
        "id": "empty", "title": "空课",
        "lessons": [{"id": "blank", "title": "没有题的课", "content": "内容", "questions": []}],
    })
    mode = load_mode({"name": "quiz_only", "start": "quiz",
                      "steps": {"quiz": {"tools": ["ask_question", "grade_answer"], "next": []}}})
    llm = ScriptedLLM([llm_call("ask_question"), llm_text("没有题")])
    eng = engine_factory(llm, course=course, modes={"quiz_only": mode})
    sid = eng.start_session("s1", "blank", "quiz_only")

    reply = eng.handle_message(sid, "出题")
    assert reply.executed_tools == ("ask_question",)
    assert eng.state(sid).pending_question is None
    assert "没有题目" in tool_results(llm)[0]
