"""存储与并发层。

两个职责：
1. :class:`Store` —— 会话状态、历史消息、``client_msg_id`` 幂等记录的**原子**读写；
2. :class:`SessionLock` —— 同一会话的串行化（跨线程 + 跨进程），不同会话互不影响。

为什么先有这一层：并发与幂等是本项目最容易推倒重来的部分。先把「锁 + 单事务提交 + 幂等表」
用测试钉死，Engine 才能只关心「跑一轮」。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .models import Reply

# --------------------------------------------------------------------------- #
# 会话快照
# --------------------------------------------------------------------------- #
@dataclass
class SessionRow:
    """一个会话的完整持久态（与 ``SessionState`` 一一对应）。"""

    session_id: str
    student_id: str
    lesson_id: str
    mode: str
    step: str
    done: bool
    correct_count: int
    wrong_count: int
    pending_question: str | None
    asked: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    def copy(self) -> "SessionRow":
        return SessionRow(**{**asdict(self), "asked": list(self.asked)})


@dataclass(frozen=True)
class MsgRow:
    role: str
    text: str
    at: str


def _encode_reply(reply: Reply) -> str:
    return json.dumps(asdict(reply), ensure_ascii=False)


def _decode_reply(blob: str) -> Reply:
    d = json.loads(blob)
    return Reply(
        text=d["text"],
        step=d["step"],
        done=bool(d["done"]),
        executed_tools=tuple(d.get("executed_tools") or ()),
        rejected_tools=tuple(d.get("rejected_tools") or ()),
    )


# --------------------------------------------------------------------------- #
# 协议
# --------------------------------------------------------------------------- #
class Store(Protocol):
    def close(self) -> None: ...
    def create_session(self, row: SessionRow, messages: list[MsgRow]) -> None: ...
    def load_session(self, session_id: str) -> SessionRow | None: ...
    def read_history(self, session_id: str) -> list[MsgRow]: ...
    def find_reply(self, session_id: str, client_msg_id: str | None) -> Reply | None: ...
    def commit_turn(self, row: SessionRow, messages: list[MsgRow],
                    client_msg_id: str | None, reply: Reply) -> None: ...


# --------------------------------------------------------------------------- #
# SQLite 实现
# --------------------------------------------------------------------------- #
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY,
  student_id TEXT NOT NULL,
  lesson_id  TEXT NOT NULL,
  mode       TEXT NOT NULL,
  step       TEXT NOT NULL,
  done       INTEGER NOT NULL DEFAULT 0,
  correct_count INTEGER NOT NULL DEFAULT 0,
  wrong_count   INTEGER NOT NULL DEFAULT 0,
  pending_question TEXT,
  asked TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  text TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_sid ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS turns(
  session_id TEXT NOT NULL,
  client_msg_id TEXT NOT NULL,
  reply TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY(session_id, client_msg_id)
);
"""


class SqliteStore:
    """默认后端：单事务提交 + WAL，读写都短，事务期间不持锁。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=5.0, check_same_thread=False,
                                     isolation_level=None)
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)

    # -- 基础 ------------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_session(self, r: tuple) -> SessionRow:
        return SessionRow(
            session_id=r[0], student_id=r[1], lesson_id=r[2], mode=r[3], step=r[4],
            done=bool(r[5]), correct_count=r[6], wrong_count=r[7],
            pending_question=r[8], asked=json.loads(r[9]),
            created_at=r[10], updated_at=r[11],
        )

    _COLS = ("session_id, student_id, lesson_id, mode, step, done, correct_count, "
             "wrong_count, pending_question, asked, created_at, updated_at")

    def create_session(self, row: SessionRow, messages: list[MsgRow]) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                f"INSERT INTO sessions({self._COLS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (row.session_id, row.student_id, row.lesson_id, row.mode, row.step,
                 int(row.done), row.correct_count, row.wrong_count, row.pending_question,
                 json.dumps(row.asked), row.created_at, row.updated_at),
            )
            self._conn.executemany(
                "INSERT INTO messages(session_id, role, text, at) VALUES(?,?,?,?)",
                [(row.session_id, m.role, m.text, m.at) for m in messages],
            )

    def load_session(self, session_id: str) -> SessionRow | None:
        with self._lock:
            cur = self._conn.execute(
                f"SELECT {self._COLS} FROM sessions WHERE session_id=?", (session_id,))
            r = cur.fetchone()
        return self._row_to_session(r) if r else None

    def read_history(self, session_id: str) -> list[MsgRow]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT role, text, at FROM messages WHERE session_id=? ORDER BY id",
                (session_id,))
            return [MsgRow(role, text, at) for role, text, at in cur.fetchall()]

    def find_reply(self, session_id: str, client_msg_id: str | None) -> Reply | None:
        if not client_msg_id:
            return None
        with self._lock:
            cur = self._conn.execute(
                "SELECT reply FROM turns WHERE session_id=? AND client_msg_id=?",
                (session_id, client_msg_id))
            r = cur.fetchone()
        return _decode_reply(r[0]) if r else None

    def commit_turn(self, row: SessionRow, messages: list[MsgRow],
                    client_msg_id: str | None, reply: Reply) -> None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "UPDATE sessions SET step=?, done=?, correct_count=?, wrong_count=?, "
                "pending_question=?, asked=?, updated_at=? WHERE session_id=?",
                (row.step, int(row.done), row.correct_count, row.wrong_count,
                 row.pending_question, json.dumps(row.asked), row.updated_at, row.session_id),
            )
            self._conn.executemany(
                "INSERT INTO messages(session_id, role, text, at) VALUES(?,?,?,?)",
                [(row.session_id, m.role, m.text, m.at) for m in messages],
            )
            if client_msg_id:
                self._conn.execute(
                    "INSERT INTO turns(session_id, client_msg_id, reply, at) VALUES(?,?,?,?)",
                    (row.session_id, client_msg_id, _encode_reply(reply), row.updated_at),
                )


# --------------------------------------------------------------------------- #
# JSON 文件实现（验证存储抽象是否真解耦）
# --------------------------------------------------------------------------- #
class JsonStore:
    """JSON 单文件后端：全量载入内存 + 原子替换落盘，语义与 :class:`SqliteStore` 对齐。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        if not self.path.exists():
            self._save({**_empty()})

    def close(self) -> None:  # 无长连接
        return None

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _empty()

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def create_session(self, row: SessionRow, messages: list[MsgRow]) -> None:
        with self._lock:
            data = self._load()
            data["sessions"][row.session_id] = asdict(row)
            data["messages"][row.session_id] = [asdict(m) for m in messages]
            self._save(data)

    def load_session(self, session_id: str) -> SessionRow | None:
        with self._lock:
            d = self._load()["sessions"].get(session_id)
        return SessionRow(**d) if d else None

    def read_history(self, session_id: str) -> list[MsgRow]:
        with self._lock:
            rows = self._load()["messages"].get(session_id, [])
        return [MsgRow(**r) for r in rows]

    def find_reply(self, session_id: str, client_msg_id: str | None) -> Reply | None:
        if not client_msg_id:
            return None
        with self._lock:
            blob = self._load()["turns"].get(f"{session_id}\x00{client_msg_id}")
        return _decode_reply(blob) if blob else None

    def commit_turn(self, row: SessionRow, messages: list[MsgRow],
                    client_msg_id: str | None, reply: Reply) -> None:
        with self._lock:
            data = self._load()
            data["sessions"][row.session_id] = asdict(row)
            data["messages"].setdefault(row.session_id, []).extend(
                asdict(m) for m in messages)
            if client_msg_id:
                data["turns"][f"{row.session_id}\x00{client_msg_id}"] = _encode_reply(reply)
            self._save(data)


def _empty() -> dict[str, Any]:
    return {"sessions": {}, "messages": {}, "turns": {}}


def open_store(db_path: str | Path) -> Store:
    """按后缀选后端：``.json`` → :class:`JsonStore`，其余 → :class:`SqliteStore`。"""
    p = Path(db_path)
    if p.suffix.lower() == ".json":
        return JsonStore(p)
    return SqliteStore(p)


# --------------------------------------------------------------------------- #
# 会话锁
# --------------------------------------------------------------------------- #
_registry: dict[str, threading.Lock] = {}
_registry_guard = threading.Lock()


def _thread_lock(key: str) -> threading.Lock:
    with _registry_guard:
        lock = _registry.get(key)
        if lock is None:
            lock = threading.Lock()
            _registry[key] = lock
        return lock


class SessionLock:
    """同一会话串行化：进程内 ``threading.Lock`` + 跨进程文件锁。

    - 锁粒度 = 会话：不同会话的锁文件不同 → 互不等待（FR-7.4）；
    - 阻塞等待而非超时：后到的请求等前一句处理完（FR-7.1）。
    """

    def __init__(self, db_path: str | Path, session_id: str):
        self._db_key = str(Path(db_path).resolve())
        self._session_id = session_id
        digest = hashlib.sha1(session_id.encode("utf-8")).hexdigest()[:16]
        self._lock_dir = Path(self._db_key).with_name(Path(self._db_key).name + ".locks")
        self._file = self._lock_dir / f"{digest}.lock"
        self._tlock: threading.Lock | None = None
        self._fd: int | None = None

    def __enter__(self) -> "SessionLock":
        key = f"{self._db_key}\x00{self._session_id}"
        self._tlock = _thread_lock(key)
        self._tlock.acquire()
        try:
            self._lock_dir.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(str(self._file), os.O_RDWR | os.O_CREAT, 0o644)
            _lock_fd(self._fd)
        except BaseException:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            self._tlock.release()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if self._fd is not None:
                _unlock_fd(self._fd)
                os.close(self._fd)
                self._fd = None
        finally:
            if self._tlock is not None:
                self._tlock.release()
                self._tlock = None


if os.name == "nt":  # pragma: no cover - 平台分支
    import msvcrt
    import time

    def _lock_fd(fd: int) -> None:
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(0.01)

    def _unlock_fd(fd: int) -> None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:  # pragma: no cover - 平台分支
    import fcntl

    def _lock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock_fd(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
