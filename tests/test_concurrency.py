"""FR-7：并发。同一会话串行、异会话互不等待（线程 + 跨进程）。"""
from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

import pytest

from learnflow.models import LLMResponse

from support import COURSE_FILE, MODES_DIR, llm_text

WORKER = Path(__file__).resolve().parent / "_proc_worker.py"


class EchoLLM:
    """回复内容 = 学生最后一句，便于断言「回复紧跟它自己的问题」。"""

    def __init__(self, delay: float = 0.02):
        self.delay = delay
        self.calls = 0
        self._guard = threading.Lock()

    def complete(self, messages, tools):
        import time
        with self._guard:
            self.calls += 1
        time.sleep(self.delay)
        last_user = [m["content"] for m in messages if m["role"] == "user"][-1]
        return LLMResponse(text=f"回:{last_user}")


class FirstCallBlocksLLM:
    """第一次调用阻塞，用于验证「异会话不互等」。"""

    def __init__(self, entered: threading.Event, release: threading.Event):
        self._entered = entered
        self._release = release
        self.calls = 0

    def complete(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            self._entered.set()
            self._release.wait(5)
        return LLMResponse(text=f"回复{self.calls}")


def assert_alternating(history) -> None:
    """历史必须是 student/assistant 成对出现，且回复内容与那句对应。"""
    assert len(history) % 2 == 0
    for i in range(0, len(history), 2):
        assert history[i].role == "student"
        assert history[i + 1].role == "assistant"
        assert history[i + 1].text == f"回:{history[i].text}"


# --------------------------------------------------------------------------- #
# 线程：同一会话
# --------------------------------------------------------------------------- #
def test_two_threads_same_session_both_processed(engine_factory):
    llm = EchoLLM()
    a = engine_factory(llm, db_name="shared.sqlite")
    b = engine_factory(llm, db_name="shared.sqlite")
    sid = a.start_session("s1", "cells", "course")

    errors: list[BaseException] = []

    def send(engine, text):
        try:
            engine.handle_message(sid, text)
        except BaseException as e:          # noqa: BLE001 - 测试要看到任何意外
            errors.append(e)

    t1 = threading.Thread(target=send, args=(a, "第一句"))
    t2 = threading.Thread(target=send, args=(b, "第二句"))
    t1.start()
    t2.start()
    t1.join(10)
    t2.join(10)

    assert errors == []
    assert llm.calls == 2                   # 两句都真的处理了
    history = a.history(sid)
    assert len(history) == 4
    assert_alternating(history)
    assert {history[0].text, history[2].text} == {"第一句", "第二句"}


def test_sequential_reports_are_not_lost(engine_factory):
    """进度不丢：连续两轮出题，第二次要出下一道而不是重复。"""
    from support import llm_call

    class AskOnceLLM:
        def __init__(self):
            self.calls = 0

        def complete(self, messages, tools):
            self.calls += 1
            if self.calls % 2 == 1:
                return llm_call("ask_question")
            return LLMResponse(text="出好了")

    eng = engine_factory(AskOnceLLM(), db_name="asks.sqlite")
    sid = eng.start_session("s1", "cells", "pretest")
    eng.handle_message(sid, "出题")
    eng.handle_message(sid, "再出一题")
    assert eng.state(sid).asked == ("cells-q1", "cells-q2")


# --------------------------------------------------------------------------- #
# 线程：不同会话互不等待
# --------------------------------------------------------------------------- #
def test_different_sessions_run_in_parallel(engine_factory):
    entered, release = threading.Event(), threading.Event()
    llm = FirstCallBlocksLLM(entered, release)
    a = engine_factory(llm, db_name="shared.sqlite")
    sid_slow = a.start_session("s1", "cells", "course")
    sid_fast = a.start_session("s2", "cells", "course")

    t_slow = threading.Thread(target=lambda: a.handle_message(sid_slow, "慢的"))
    t_slow.start()
    assert entered.wait(5), "第一个会话应该在等模型"

    done = threading.Event()

    def fast():
        a.handle_message(sid_fast, "快的")
        done.set()

    t_fast = threading.Thread(target=fast)
    t_fast.start()
    assert done.wait(2), "另一个会话不该被慢会话的模型调用挡住"

    release.set()
    t_slow.join(10)
    t_fast.join(10)


# --------------------------------------------------------------------------- #
# 跨进程
# --------------------------------------------------------------------------- #
def test_two_processes_same_session(tmp_path, engine_factory):
    """两个进程（各用自己的 Engine）同时处理同一会话：都要成功、历史成对。"""
    import learnflow.engine as engine_mod
    from learnflow.models import Course
    from learnflow.modes import load_modes_dir

    db = tmp_path / "proc.sqlite"
    course, modes = Course.load(COURSE_FILE), load_modes_dir(MODES_DIR)
    creator = engine_mod.Engine(db, course, modes, EchoLLM(0), _Clock())
    sid = creator.start_session("s1", "cells", "course")
    creator.close()

    def run(text: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, str(WORKER), str(db), str(COURSE_FILE), str(MODES_DIR),
             sid, text],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    p1, p2 = run("进程一"), run("进程二")
    out1, err1 = p1.communicate(timeout=60)
    out2, err2 = p2.communicate(timeout=60)

    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    assert out1.strip() == "ok" and out2.strip() == "ok"

    reader = engine_mod.Engine(db, course, modes, EchoLLM(0), _Clock())
    history = reader.history(sid)
    reader.close()
    assert len(history) == 4
    assert_alternating(history)


class _Clock:
    def now(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc)
