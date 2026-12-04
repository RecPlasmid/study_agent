"""FR-5 / FR-6 的存储层契约测试：同一套用例跑 SQLite 与 JSON 两个后端。"""
from __future__ import annotations

import threading
import time

import pytest

from learnflow.models import Reply
from learnflow.storage import (
    JsonStore,
    MsgRow,
    SessionLock,
    SessionRow,
    SqliteStore,
    open_store,
)


@pytest.fixture(params=["sqlite", "json"])
def store_kind(request) -> str:
    return request.param


@pytest.fixture
def store_factory(tmp_path, store_kind):
    """返回 (创建 store 的函数, db 路径)，用于验证「同路径重建能续上」。"""
    path = tmp_path / ("db.sqlite" if store_kind == "sqlite" else "db.json")

    def make():
        return SqliteStore(path) if store_kind == "sqlite" else JsonStore(path)

    return make, path


def make_row(sid: str = "s1") -> SessionRow:
    return SessionRow(
        session_id=sid, student_id="stu", lesson_id="cells", mode="course",
        step="explain", done=False, correct_count=0, wrong_count=0,
        pending_question=None, asked=[], created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def test_create_and_load_roundtrip(store_factory):
    make, _ = store_factory
    store = make()
    row = make_row()
    row.asked = ["cells-q1", "cells-q2"]
    row.pending_question = "cells-q2"
    store.create_session(row, [MsgRow("student", "开始", "2026-01-01T00:00:00+00:00")])

    loaded = store.load_session("s1")
    assert loaded is not None
    assert loaded.session_id == "s1"
    assert loaded.asked == ["cells-q1", "cells-q2"]
    assert loaded.pending_question == "cells-q2"
    assert loaded.done is False
    store.close()


def test_load_missing_returns_none(store_factory):
    make, _ = store_factory
    store = make()
    assert store.load_session("nope") is None
    store.close()


def test_survives_reopen(store_factory):
    """FR-6.3：同路径新建 store 能接着用。"""
    make, path = store_factory
    store = make()
    store.create_session(make_row(), [])
    store.close()

    reopened = open_store(path)
    assert reopened.load_session("s1") is not None
    reopened.close()


def test_history_order_and_append(store_factory):
    make, _ = store_factory
    store = make()
    store.create_session(make_row(), [MsgRow("student", "第一句", "t1")])

    row = make_row()
    row.step = "practice"
    row.correct_count = 1
    store.commit_turn(row, [MsgRow("student", "第二句", "t2"), MsgRow("assistant", "回话", "t3")],
                      None, Reply(text="回话", step="practice", done=False))

    rows = store.read_history("s1")
    assert [(m.role, m.text) for m in rows] == [
        ("student", "第一句"), ("student", "第二句"), ("assistant", "回话"),
    ]
    assert store.load_session("s1").step == "practice"  # type: ignore[union-attr]
    assert store.load_session("s1").correct_count == 1  # type: ignore[union-attr]
    store.close()


def test_find_reply_none_without_client_msg_id(store_factory):
    make, _ = store_factory
    store = make()
    store.create_session(make_row(), [])
    assert store.find_reply("s1", None) is None
    assert store.find_reply("s1", "c1") is None
    store.close()


def test_find_reply_roundtrip(store_factory):
    make, _ = store_factory
    store = make()
    store.create_session(make_row(), [])
    reply = Reply(text="你好", step="practice", done=False,
                  executed_tools=("explain",), rejected_tools=("grade_answer",))
    store.commit_turn(make_row(), [], "c1", reply)

    got = store.find_reply("s1", "c1")
    assert got == reply
    store.close()


def test_client_msg_id_is_scoped_per_session(store_factory):
    """FR-5.2：同一个 client_msg_id 在不同会话里互不干扰。"""
    make, _ = store_factory
    store = make()
    store.create_session(make_row("s1"), [])
    store.create_session(make_row("s2"), [])
    store.commit_turn(make_row("s1"), [], "c1", Reply(text="一号", step="explain", done=False))

    assert store.find_reply("s2", "c1") is None
    store.close()


def test_open_store_picks_backend_by_suffix(tmp_path):
    from learnflow.storage import JsonStore, SqliteStore
    assert isinstance(open_store(tmp_path / "x.json"), JsonStore)
    assert isinstance(open_store(tmp_path / "x.db"), SqliteStore)


# --------------------------------------------------------------------------- #
# SessionLock（FR-7 的锁原语）
# --------------------------------------------------------------------------- #
def test_same_session_is_serialized(tmp_path):
    db = tmp_path / "db.sqlite"
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def first():
        with SessionLock(db, "s1"):
            order.append("first-in")
            entered.set()
            release.wait(5)
            order.append("first-out")

    def second():
        with SessionLock(db, "s1"):
            order.append("second-in")

    t1 = threading.Thread(target=first)
    t1.start()
    assert entered.wait(5)

    t2 = threading.Thread(target=second)
    t2.start()
    time.sleep(0.1)
    assert order == ["first-in"], "同会话的第二把锁不该在第一个持有期间进来"

    release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["first-in", "first-out", "second-in"]


def test_different_sessions_do_not_block(tmp_path):
    """FR-7.4：不同会话互不等待。"""
    db = tmp_path / "db.sqlite"
    entered = threading.Event()
    release = threading.Event()

    def hold_s1():
        with SessionLock(db, "s1"):
            entered.set()
            release.wait(5)

    t1 = threading.Thread(target=hold_s1)
    t1.start()
    assert entered.wait(5)

    done = threading.Event()

    def take_s2():
        with SessionLock(db, "s2"):
            done.set()

    t2 = threading.Thread(target=take_s2)
    t2.start()
    assert done.wait(2), "s1 被持有时 s2 必须能立刻拿到锁"
    release.set()
    t1.join(5)
    t2.join(5)


def test_lock_is_reentrant_across_instances(tmp_path):
    """同一会话连续两次加锁不应自锁（用完即释放）。"""
    db = tmp_path / "db.sqlite"
    for _ in range(3):
        with SessionLock(db, "s1"):
            pass


# --------------------------------------------------------------------------- #
# 坏文件处理（不静默丢数据）
# --------------------------------------------------------------------------- #
def test_corrupt_json_is_quarantined_not_overwritten(tmp_path):
    """JSON 文件损坏时应先改名备份，而不是被下一份空结构覆盖。"""
    path = tmp_path / "db.json"
    path.write_text("{broken json", encoding="utf-8")

    store = JsonStore(path)
    assert store.load_session("s1") is None          # 读不到，但不崩
    assert not path.exists(), "损坏文件应被挪走"
    assert (tmp_path / "db.json.corrupt.1").exists(), "备份必须保留"

    # 隔离之后仍能正常创建与读取
    store.create_session(make_row(), [])
    assert store.load_session("s1") is not None
    store.close()


def test_repeated_corruptions_do_not_erase_backups(tmp_path):
    """连续损坏时备份序号递增，不互相覆盖。"""
    path = tmp_path / "db.json"
    for _ in range(2):
        path.write_text("not json at all", encoding="utf-8")
        JsonStore(path).load_session("s1")

    assert (tmp_path / "db.json.corrupt.1").exists()
    assert (tmp_path / "db.json.corrupt.2").exists()
