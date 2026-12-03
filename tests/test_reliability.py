"""FR-5：幂等、并发同 ID、以及失败回滚（all-or-nothing）。"""
from __future__ import annotations

import threading

import pytest

from learnflow.engine import TurnFailed
from learnflow.llm import LLMError, ScriptedLLM

from support import llm_call, llm_text


class BlockingLLM:
    """第一次调用阻塞到 release 被置位，用来制造「两个请求同时到达」。"""

    def __init__(self, entered: threading.Event, release: threading.Event):
        self._entered = entered
        self._release = release
        self.calls = 0

    def complete(self, messages, tools):
        self.calls += 1
        self._entered.set()
        self._release.wait(5)
        from learnflow.models import LLMResponse
        return LLMResponse(text=f"第{self.calls}次回复")


# --------------------------------------------------------------------------- #
# client_msg_id 幂等
# --------------------------------------------------------------------------- #
def test_same_client_msg_id_returns_cached_reply(engine_factory):
    llm = ScriptedLLM([llm_text("第一次"), llm_text("第二次")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    first = eng.handle_message(sid, "你好", client_msg_id="c1")
    second = eng.handle_message(sid, "你好", client_msg_id="c1")

    assert first == second
    assert first.text == "第一次"
    assert len(llm.calls) == 1                     # 没有第二次模型调用
    assert [m.text for m in eng.history(sid)] == ["你好", "第一次"]


def test_cached_reply_survives_new_engine_instance(tmp_path):
    """FR-5.1 + FR-6.3：幂等记录要落库，换 Engine 仍然生效。"""
    from learnflow.engine import Engine
    from learnflow.models import Course
    from learnflow.modes import load_modes_dir
    from support import COURSE_FILE, MODES_DIR, FixedClock

    course, modes = Course.load(COURSE_FILE), load_modes_dir(MODES_DIR)
    db = tmp_path / "db.sqlite"

    first_llm = ScriptedLLM([llm_text("只该出现一次")])
    a = Engine(db, course, modes, first_llm, FixedClock())
    sid = a.start_session("s1", "cells", "course")
    reply = a.handle_message(sid, "你好", client_msg_id="c1")
    a.close()

    second_llm = ScriptedLLM([llm_text("不该被调用")])
    b = Engine(db, course, modes, second_llm, FixedClock())
    again = b.handle_message(sid, "你好", client_msg_id="c1")
    b.close()

    assert again == reply
    assert second_llm.calls == []


def test_client_msg_id_scoped_per_session(engine_factory):
    llm = ScriptedLLM([llm_text("一号会话"), llm_text("二号会话")])
    eng = engine_factory(llm)
    s1 = eng.start_session("s1", "cells", "course")
    s2 = eng.start_session("s2", "cells", "course")

    a = eng.handle_message(s1, "hi", client_msg_id="c1")
    b = eng.handle_message(s2, "hi", client_msg_id="c1")

    assert a.text == "一号会话"
    assert b.text == "二号会话"
    assert len(llm.calls) == 2


def test_without_client_msg_id_each_call_is_processed(engine_factory):
    llm = ScriptedLLM([llm_text("一"), llm_text("二")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    eng.handle_message(sid, "同一句")
    eng.handle_message(sid, "同一句")

    assert len(llm.calls) == 2
    assert len(eng.history(sid)) == 4


# --------------------------------------------------------------------------- #
# 失败回滚
# --------------------------------------------------------------------------- #
def test_turn_failed_leaves_state_and_history_untouched(engine_factory):
    llm = ScriptedLLM([LLMError("boom")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    with pytest.raises(TurnFailed):
        eng.handle_message(sid, "你好")

    state = eng.state(sid)
    assert state.step == "explain"
    assert (state.correct_count, state.wrong_count) == (0, 0)
    assert state.asked == ()
    assert eng.history(sid) == []


def test_tool_effects_are_rolled_back_on_failure(engine_factory):
    """工具已执行、步骤已推进，但模型随后失败 → 全部撤销。"""
    llm = ScriptedLLM([llm_call("explain"), LLMError("第二轮炸了")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    with pytest.raises(TurnFailed):
        eng.handle_message(sid, "开始")

    assert eng.state(sid).step == "explain"        # explain 的效果被撤销
    assert eng.history(sid) == []


def test_failed_turn_can_be_retried_with_same_id(engine_factory):
    """FR-5.4：失败的那句话不算发送过，同一 ID 可以重试。"""
    llm = ScriptedLLM([
        llm_call("explain"), LLMError("第一次失败"),
        llm_call("explain"), llm_text("这次成功了"),
    ])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    with pytest.raises(TurnFailed):
        eng.handle_message(sid, "开始", client_msg_id="c1")

    reply = eng.handle_message(sid, "开始", client_msg_id="c1")
    assert reply.text == "这次成功了"
    assert reply.step == "practice"
    assert [m.text for m in eng.history(sid)] == ["开始", "这次成功了"]


def test_failed_turn_does_not_store_client_msg_id(engine_factory):
    llm = ScriptedLLM([LLMError("boom")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    with pytest.raises(TurnFailed):
        eng.handle_message(sid, "你好", client_msg_id="c1")
    assert eng._store.find_reply(sid, "c1") is None      # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# 并发同 ID 只处理一次
# --------------------------------------------------------------------------- #
def test_concurrent_same_client_msg_id_processed_once(engine_factory):
    entered, release = threading.Event(), threading.Event()
    llm = BlockingLLM(entered, release)
    a = engine_factory(llm, db_name="shared.sqlite")
    b = engine_factory(llm, db_name="shared.sqlite")
    sid = a.start_session("s1", "cells", "course")

    results: list = []

    def send(engine):
        results.append(engine.handle_message(sid, "同一句", client_msg_id="c1"))

    t1 = threading.Thread(target=send, args=(a,))
    t2 = threading.Thread(target=send, args=(b,))
    t1.start()
    assert entered.wait(5)
    t2.start()
    release.set()
    t1.join(10)
    t2.join(10)

    assert len(results) == 2
    assert results[0] == results[1]
    assert llm.calls == 1                         # 只调用了一次模型
    assert len(a.history(sid)) == 2
