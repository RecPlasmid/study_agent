"""FR-2：会话生命周期。"""
from __future__ import annotations

import pytest

from learnflow.engine import Engine
from learnflow.llm import ScriptedLLM

from support import COURSE_FILE, MODES_DIR, FixedClock, StaticClock, llm_text

from learnflow.models import Course
from learnflow.modes import load_modes_dir


def test_start_session_initial_state(engine_factory):
    eng = engine_factory(ScriptedLLM([]))
    sid = eng.start_session("s1", "cells", "course")

    state = eng.state(sid)
    assert state.session_id == sid
    assert state.student_id == "s1"
    assert state.lesson_id == "cells"
    assert state.mode == "course"
    assert state.step == "explain"
    assert state.done is False
    assert (state.correct_count, state.wrong_count) == (0, 0)
    assert state.pending_question is None
    assert state.asked == ()


def test_start_session_pretest_keeps_declared_start(engine_factory):
    eng = engine_factory(ScriptedLLM([]))
    sid = eng.start_session("s1", "energy", "pretest")
    assert eng.state(sid).step == "pretest"
    assert eng.state(sid).lesson_id == "energy"


def test_start_session_id_is_unique(engine_factory):
    eng = engine_factory(ScriptedLLM([]))
    a = eng.start_session("s1", "cells", "course")
    b = eng.start_session("s1", "cells", "course")
    assert a != b


@pytest.mark.parametrize("lesson_id,mode_name", [("ghost", "course"), ("cells", "ghost")])
def test_start_session_unknown_raises_keyerror(engine_factory, lesson_id, mode_name):
    eng = engine_factory(ScriptedLLM([]))
    with pytest.raises(KeyError):
        eng.start_session("s1", lesson_id, mode_name)


def test_state_and_history_unknown_session(engine_factory):
    eng = engine_factory(ScriptedLLM([]))
    with pytest.raises(KeyError):
        eng.state("nope")
    with pytest.raises(KeyError):
        eng.history("nope")


@pytest.mark.parametrize("rounds", [0, -1])
def test_bad_max_tool_rounds(tmp_path, course, modes, rounds):
    with pytest.raises(ValueError):
        Engine(tmp_path / "db.sqlite", course, modes, ScriptedLLM([]), FixedClock(),
               max_tool_rounds=rounds)


def test_history_starts_empty(engine_factory):
    eng = engine_factory(ScriptedLLM([]))
    sid = eng.start_session("s1", "cells", "course")
    assert eng.history(sid) == []


def test_message_times_come_from_injected_clock(engine_factory):
    """FR-2.6：学生话取开始处理时间，回复取处理完时间。"""
    eng = engine_factory(ScriptedLLM([llm_text("讲完了")]))
    sid = eng.start_session("s1", "cells", "course")
    eng.handle_message(sid, "开始吧")

    student, assistant = eng.history(sid)
    assert student.role == "student" and student.text == "开始吧"
    assert assistant.role == "assistant" and assistant.text == "讲完了"
    assert student.at.second == 1
    assert assistant.at.second == 2
    assert student.at < assistant.at


def test_same_clock_value_when_static(engine_factory):
    eng = engine_factory(ScriptedLLM([llm_text("嗯")]), clock=StaticClock())
    sid = eng.start_session("s1", "cells", "course")
    eng.handle_message(sid, "hi")
    student, assistant = eng.history(sid)
    assert student.at == assistant.at


def test_engine_reopens_on_same_db(tmp_path):
    """FR-2.7：同一 db_path 新建 Engine 能接着用。"""
    course = Course.load(COURSE_FILE)
    modes = load_modes_dir(MODES_DIR)
    db = tmp_path / "db.sqlite"

    first = Engine(db, course, modes, ScriptedLLM([llm_text("第一句")]), FixedClock())
    sid = first.start_session("s1", "cells", "course")
    first.handle_message(sid, "你好")
    first.close()

    second = Engine(db, course, modes, ScriptedLLM([llm_text("第二句")]), FixedClock())
    assert second.state(sid).step == "explain"
    assert [m.text for m in second.history(sid)] == ["你好", "第一句"]
    assert second.handle_message(sid, "还在吗").text == "第二句"
    second.close()


def test_close_is_idempotent(tmp_path, course, modes):
    eng = Engine(tmp_path / "db.sqlite", course, modes, ScriptedLLM([]), FixedClock())
    eng.close()


def test_engine_works_as_context_manager(tmp_path, course, modes):
    with Engine(tmp_path / "db.sqlite", course, modes, ScriptedLLM([]), FixedClock()) as eng:
        sid = eng.start_session("s1", "cells", "course")
        assert eng.state(sid).step == "explain"
