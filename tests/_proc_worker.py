"""跨进程测试的 worker（由 tests/test_concurrency.py 用 subprocess 拉起，不被 pytest 收集）。

用法：python _proc_worker.py DB COURSE MODES SESSION_ID TEXT
"""
from __future__ import annotations

import sys
import time

from learnflow.engine import Engine
from learnflow.llm import LLMResponse
from learnflow.models import Course
from learnflow.modes import load_modes_dir


class SlowLLM:
    """故意慢一点，让两个进程有机会重叠。"""

    def __init__(self, delay: float = 0.3):
        self.delay = delay
        self.calls = 0

    def complete(self, messages, tools):
        self.calls += 1
        time.sleep(self.delay)
        last_user = [m["content"] for m in messages if m["role"] == "user"][-1]
        return LLMResponse(text=f"回:{last_user}")


def main() -> int:
    db, course_file, modes_dir, session_id, text = sys.argv[1:6]
    engine = Engine(
        db,
        Course.load(course_file),
        load_modes_dir(modes_dir),
        SlowLLM(),
        _Clock(),
    )
    engine.handle_message(session_id, text)
    engine.close()
    print("ok")
    return 0


class _Clock:
    def now(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc)


if __name__ == "__main__":
    sys.exit(main())
