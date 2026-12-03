"""测试共用夹具。

小工具（FixedClock / llm_call / SAMPLES 等）放在 ``tests/support.py``，测试文件直接 import。
各模块自己的 fixture 就地定义（例如存储后端在 ``test_storage.py`` 里），避免 conftest 反向依赖待实现模块。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import FixedClock  # noqa: E402


@pytest.fixture
def course():
    from learnflow.models import Course
    from support import COURSE_FILE
    return Course.load(COURSE_FILE)


@pytest.fixture
def modes():
    from learnflow.modes import load_modes_dir
    from support import MODES_DIR
    return load_modes_dir(MODES_DIR)


@pytest.fixture
def engine_factory(tmp_path, course, modes):
    """``engine_factory(llm, clock=None, max_tool_rounds=4, db_name="db.sqlite",
    course=None, modes=None)``。

    同一个工厂创建的 Engine 共享 ``tmp_path``，因此可用同一 ``db_name`` 模拟「另一个进程」。
    """
    from learnflow.engine import Engine

    created = []

    def make(llm, clock=None, max_tool_rounds=4, db_name="db.sqlite",
             course=None, modes=None):
        eng = Engine(tmp_path / db_name, course if course is not None else _course,
                     modes if modes is not None else _modes, llm,
                     clock or FixedClock(), max_tool_rounds=max_tool_rounds)
        created.append(eng)
        return eng

    _course = course
    _modes = modes
    yield make
    for eng in created:
        eng.close()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "db.sqlite"
