"""FR-3：单轮 agent loop、工具调度与状态推进。"""
from __future__ import annotations

import pytest

from learnflow.llm import ScriptedLLM
from learnflow.modes import load_mode

from support import llm_call, llm_calls, llm_text

QUIZ_THEN_DONE = {
    "name": "one",
    "start": "quiz",
    "steps": {
        "quiz": {"tools": ["ask_question", "grade_answer"],
                 "next": [{"when": {"correct_count": 1}, "to": "done"}]},
        "done": {"tools": [], "next": []},
    },
}

FINISHED_AT_START = {
    "name": "finished",
    "start": "done",
    "steps": {"done": {"tools": [], "next": []}},
}


def tool_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m.get("role") == "tool"]


def assistant_messages(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m.get("role") == "assistant"]


# --------------------------------------------------------------------------- #
# tools 与 messages 的组织
# --------------------------------------------------------------------------- #
def test_tools_only_current_step_in_config_order(engine_factory):
    llm = ScriptedLLM([llm_text("嗯")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")
    eng.handle_message(sid, "你好")

    tools = llm.calls[0][1]
    assert [t["name"] for t in tools] == ["explain"]


def test_tools_switch_after_step_change(engine_factory):
    llm = ScriptedLLM([llm_call("explain"), llm_text("讲完了")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")
    eng.handle_message(sid, "开始")

    assert [t["name"] for t in llm.calls[0][1]] == ["explain"]
    assert [t["name"] for t in llm.calls[1][1]] == ["ask_question", "grade_answer"]


def test_messages_shape(engine_factory):
    llm = ScriptedLLM([llm_text("嗯")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")
    eng.handle_message(sid, "你好")

    messages = llm.calls[0][0]
    assert messages[0]["role"] == "system"
    assert messages[-1] == {"role": "user", "content": "你好"}


def test_history_window_keeps_at_least_five_rounds(engine_factory):
    """FR-3.2：至少最近 5 轮；第 7 轮时第 1 轮应被裁掉。"""
    llm = ScriptedLLM([llm_text(f"回复{i}") for i in range(7)])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")

    for i in range(1, 8):
        eng.handle_message(sid, f"m{i}")

    newest = llm.calls[6][0]
    users = [m["content"] for m in newest if m["role"] == "user"]
    assert users == ["m2", "m3", "m4", "m5", "m6", "m7"]
    assert len([m for m in newest if m["role"] == "assistant"]) == 5


def test_assistant_tool_calls_are_echoed_into_messages(engine_factory):
    llm = ScriptedLLM([llm_call("explain"), llm_text("讲完了")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")
    eng.handle_message(sid, "开始")

    second = llm.calls[1][0]
    assistants = assistant_messages(second)
    assert len(assistants) == 1
    call = assistants[0]["tool_calls"][0]
    tool_msg = tool_messages(second)[0]
    assert tool_msg["tool_call_id"] == call["id"]
    assert tool_msg["name"] == "explain"


# --------------------------------------------------------------------------- #
# 同批工具调用：逐个按「当时」的步骤判定
# --------------------------------------------------------------------------- #
def test_same_batch_rechecks_step_for_each_call(engine_factory):
    """前一个调用让步骤变了，后一个调用按新步骤判定（这里被拒）。"""
    modes = {"one": load_mode(QUIZ_THEN_DONE)}
    llm = ScriptedLLM([
        llm_calls(("ask_question", {}), ("grade_answer", {"choice": "B"}),
                  ("grade_answer", {"choice": "B"})),
        llm_text("结束了"),
    ])
    eng = engine_factory(llm, modes=modes)
    sid = eng.start_session("s1", "cells", "one")
    reply = eng.handle_message(sid, "B")

    assert reply.executed_tools == ("ask_question", "grade_answer")
    assert reply.rejected_tools == ("grade_answer",)
    assert reply.step == "done"
    assert reply.done is True


def test_rejected_calls_are_also_fed_back(engine_factory):
    modes = {"one": load_mode(QUIZ_THEN_DONE)}
    llm = ScriptedLLM([
        llm_calls(("ask_question", {}), ("grade_answer", {"choice": "B"}), ("explain",)),
        llm_text("ok"),
    ])
    eng = engine_factory(llm, modes=modes)
    sid = eng.start_session("s1", "cells", "one")
    eng.handle_message(sid, "B")

    second = llm.calls[1][0]
    call_ids = [c["id"] for a in assistant_messages(second) for c in a["tool_calls"]]
    fed_back = [m["tool_call_id"] for m in tool_messages(second)]
    assert fed_back == call_ids            # 每个调用都有对应结果，含被拒的
    assert "不可用" in tool_messages(second)[-1]["content"]


# --------------------------------------------------------------------------- #
# max_tool_rounds 边界
# --------------------------------------------------------------------------- #
def test_max_tool_rounds_one_still_executes_tools(engine_factory):
    """FR-3.9：达到上限时最后一次返回里的工具照常执行，但不再调模型。"""
    llm = ScriptedLLM([llm_call("explain"), llm_text("不该被用到")])
    eng = engine_factory(llm, max_tool_rounds=1)
    sid = eng.start_session("s1", "cells", "course")
    reply = eng.handle_message(sid, "开始")

    assert len(llm.calls) == 1
    assert reply.executed_tools == ("explain",)
    assert reply.step == "practice"
    assert reply.text == ""


def test_max_tool_rounds_limits_model_calls(engine_factory):
    """模型一直要工具时，模型调用次数不超过上限。"""
    modes = {"one": load_mode(QUIZ_THEN_DONE)}
    llm = ScriptedLLM([llm_call("ask_question") for _ in range(10)])
    eng = engine_factory(llm, modes=modes, max_tool_rounds=3)
    sid = eng.start_session("s1", "cells", "one")
    reply = eng.handle_message(sid, "一直出题")

    assert len(llm.calls) == 3
    assert reply.executed_tools == ("ask_question",) * 3
    assert reply.text == ""


# --------------------------------------------------------------------------- #
# 其它
# --------------------------------------------------------------------------- #
def test_plain_text_reply(engine_factory):
    llm = ScriptedLLM([llm_text("我就聊两句")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")
    reply = eng.handle_message(sid, "随便聊聊")

    assert reply.text == "我就聊两句"
    assert reply.executed_tools == ()
    assert reply.rejected_tools == ()
    assert reply.step == "explain"


def test_terminal_session_can_continue(engine_factory):
    """FR-3.12：终点步骤仍可继续发消息，工具全被拒绝。"""
    modes = {"finished": load_mode(FINISHED_AT_START)}
    llm = ScriptedLLM([llm_call("explain"), llm_text("课已经上完了")])
    eng = engine_factory(llm, modes=modes)
    sid = eng.start_session("s1", "cells", "finished")

    assert eng.state(sid).done is True
    reply = eng.handle_message(sid, "还有吗")

    assert reply.done is True
    assert reply.step == "done"
    assert reply.rejected_tools == ("explain",)
    assert reply.executed_tools == ()
    assert llm.calls[0][1] == []          # 终点步骤没有工具


def test_step_reported_is_step_after_processing(engine_factory):
    llm = ScriptedLLM([llm_call("explain"), llm_text("讲完了")])
    eng = engine_factory(llm)
    sid = eng.start_session("s1", "cells", "course")
    reply = eng.handle_message(sid, "开始")

    assert reply.step == "practice"
    assert eng.state(sid).step == "practice"
