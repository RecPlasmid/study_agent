"""存储与并发层。

两个职责
--------
1. :class:`Store` —— 会话状态、历史消息、``client_msg_id`` 幂等记录的**原子**读写；
2. :class:`SessionLock` —— 同一会话的串行化（跨线程 + 跨进程），不同会话互不影响。

为什么先有这一层
----------------
并发与幂等是本项目最容易推倒重来的部分。先把「锁 + 单事务提交 + 幂等表」用测试钉死，
``Engine`` 才能只关心「跑一轮」，不必操心数据一致性。

事务边界（全文最重要的一段）
----------------------------
一次 ``commit_turn`` 是一个**短事务**，只包含三条语句：更新会话行、插入两条消息、
插入一条幂等记录。模型调用（3–10 秒）发生在事务**之外**，因此：

- 同一会话靠"会话锁"串行，不同会话之间完全不阻塞；
- 事务中途崩溃 = 整轮回滚，不会出现"状态更新了但历史没写"的半成品。

后端选择
--------
``store_kind`` 由 ``db_path`` 后缀决定（``.json`` → :class:`JsonStore`，其余 → :class:`SqliteStore`）。
两个实现遵守同一套契约，由 ``tests/test_storage.py`` 的共享用例保证——这也是"抽象是否诚实"的验证。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import (
    JSON_BACKEND_SUFFIX,
    JSON_CORRUPT_SUFFIX,
    JSON_TMP_SUFFIX,
    LOCK_BYTE_COUNT,
    LOCK_DIR_SUFFIX,
    LOCK_FILE_HASH_LEN,
    LOCK_FILE_MODE,
    LOCK_RETRY_INTERVAL_SECONDS,
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_TIMEOUT_SECONDS,
)
from .models import Reply

# --------------------------------------------------------------------------- #
# 会话快照
# --------------------------------------------------------------------------- #
@dataclass
class SessionRow:
    """一个会话的完整持久态（与对外暴露的 ``SessionState`` 一一对应）。

    这是**存储层的行结构**：``asked`` 用 ``list``（便于原地 append）、
    时间用 ISO 字符串（便于跨后端序列化）。转成 ``models.Message`` /
    ``models.SessionState`` 的适配在 ``Engine`` 里做。
    """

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
        """深拷贝一份工作副本。

        这是 ``Engine`` 全部可靠性的支点：整轮的所有修改都作用在副本上，
        失败时直接丢弃副本，数据库从未被触碰，因此不需要任何补偿逻辑。
        """
        return SessionRow(**{**asdict(self), "asked": list(self.asked)})


@dataclass(frozen=True)
class MsgRow:
    """一条历史消息的存储形态（``at`` 是 ISO 文本，不是 ``datetime``）。"""

    role: str
    text: str
    at: str


def _encode_reply(reply: Reply) -> str:
    """把 ``Reply`` 序列化成 JSON 文本，用于幂等表回放。"""
    return json.dumps(asdict(reply), ensure_ascii=False)


def _decode_reply(blob: str) -> Reply:
    """从幂等表读回 ``Reply``；``tuple`` 字段要显式转回元组。"""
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
    """会话数据的最小读写契约（6 个方法）。

    两个实现必须满足同一套语义，由共享契约测试保证；换后端（如 Postgres）
    只需新增一个类，``Engine`` 与业务逻辑零改动。
    """

    def close(self) -> None:
        """释放底层资源；调用后本实例不应再被使用。"""
        ...

    def create_session(self, row: SessionRow, messages: list[MsgRow]) -> None:
        """新建会话（可带初始历史），原子写入。"""
        ...

    def load_session(self, session_id: str) -> SessionRow | None:
        """读取会话快照；不存在返回 ``None``（转成 ``KeyError`` 是调用方的事）。"""
        ...

    def read_history(self, session_id: str) -> list[MsgRow]:
        """按写入先后返回全部历史消息。"""
        ...

    def find_reply(self, session_id: str, client_msg_id: str | None) -> Reply | None:
        """查幂等记录：同一会话 + 同一 ``client_msg_id`` 的首次处理结果。

        ``client_msg_id`` 为空时一律返回 ``None``，表示这次请求不需要幂等保护。
        """
        ...

    def commit_turn(self, row: SessionRow, messages: list[MsgRow],
                    client_msg_id: str | None, reply: Reply) -> None:
        """提交一轮：更新会话状态 + 追加两条消息 + 写幂等记录。

        三件事必须在**同一个事务**里完成，否则会出现无法自愈的不一致。
        """
        ...


# --------------------------------------------------------------------------- #
# SQLite 实现
# --------------------------------------------------------------------------- #
_SCHEMA = """
-- 会话状态：一个会话一行，进度字段都在这里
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
-- 历史消息：自增 id 保证同会话内的先后顺序
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  text TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_sid ON messages(session_id, id);
-- 幂等记录：复合主键天然实现"同一会话内 client_msg_id 唯一"
CREATE TABLE IF NOT EXISTS turns(
  session_id TEXT NOT NULL,
  client_msg_id TEXT NOT NULL,
  reply TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY(session_id, client_msg_id)
);
"""


class SqliteStore:
    """默认后端：WAL 模式 + 短事务，读写都不长时间持锁。

    三个 PRAGMA 的作用：

    - ``journal_mode=WAL``：读写不互斥，一个连接在写时另一个仍可读；
    - ``synchronous=NORMAL``：在 WAL 下兼顾安全与速度（掉电最多丢最后一个事务）；
    - ``busy_timeout``：遇到写锁时内部重试的窗口，避免直接抛 "database is locked"。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=SQLITE_TIMEOUT_SECONDS,
            check_same_thread=False,      # 连接会被多个线程共用，并发由 self._lock 串行化
            isolation_level=None,         # 关闭 sqlite3 的隐式事务，改由手写 BEGIN 控制
        )
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            self._conn.executescript(_SCHEMA)

    # -- 基础 ------------------------------------------------------------
    def close(self) -> None:
        """关闭连接。``SqliteStore`` 只有一条连接，进程退出前调用即可。"""
        with self._lock:
            self._conn.close()

    def _row_to_session(self, r: tuple) -> SessionRow:
        """把 SELECT 的裸元组还原成 ``SessionRow``（``asked`` 反序列化 JSON）。"""
        return SessionRow(
            session_id=r[0], student_id=r[1], lesson_id=r[2], mode=r[3], step=r[4],
            done=bool(r[5]), correct_count=r[6], wrong_count=r[7],
            pending_question=r[8], asked=json.loads(r[9]),
            created_at=r[10], updated_at=r[11],
        )

    _COLS = ("session_id, student_id, lesson_id, mode, step, done, correct_count, "
             "wrong_count, pending_question, asked, created_at, updated_at")

    def create_session(self, row: SessionRow, messages: list[MsgRow]) -> None:
        """插入一行会话（+ 可选初始历史）。

        用 ``BEGIN IMMEDIATE`` 而非默认的延迟事务：立刻拿写锁，
        避免"读到旧值 → 写冲突 → 重试"的经典 WAL 陷阱。
        """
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
        """读会话快照；不存在返回 ``None``。"""
        with self._lock:
            cur = self._conn.execute(
                f"SELECT {self._COLS} FROM sessions WHERE session_id=?", (session_id,))
            r = cur.fetchone()
        return self._row_to_session(r) if r else None

    def read_history(self, session_id: str) -> list[MsgRow]:
        """按自增 id 升序返回历史，等价于「按写入顺序」。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT role, text, at FROM messages WHERE session_id=? ORDER BY id",
                (session_id,))
            return [MsgRow(role, text, at) for role, text, at in cur.fetchall()]

    def find_reply(self, session_id: str, client_msg_id: str | None) -> Reply | None:
        """查幂等记录。没有 ``client_msg_id`` 时不做任何查询，直接返回 ``None``。"""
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
        """一轮的全部写入，三条语句、一个事务。

        顺序无关（同事务内），但语义上等价于：状态更新 → 历史追加 → 幂等记录。
        只有传了 ``client_msg_id`` 才写幂等表——不传表示这次调用方不需要幂等保护。
        """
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
    """JSON 单文件后端：全量载入内存 + 原子替换落盘。

    存在的意义有两个：

    1. 题目允许"状态存在 ``db_path``（SQLite 或 JSON 文件）"，它是另一种合法后端；
    2. **验证抽象是否诚实**——同一套契约用例能同时通过 SQLite 与 JSON，
       说明 ``Store`` 接口没有偷偷依赖某个数据库的特性。

    代价：每次操作都要读写整份文件，只适合小数据量与演示场景。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        if not self.path.exists():
            self._save({**_empty()})

    def close(self) -> None:  # 无长连接，无需释放
        """空实现：JSON 后端每次操作即时落盘，不持有连接。"""
        return None

    def _load(self) -> dict[str, Any]:
        """读整份文件。文件不存在或损坏时退回空结构（不抛异常，避免启动即崩）。

        注意顺序：**先隔离坏文件，再返回空结构**。如果直接返回空结构，紧接着的
        ``_save`` 会把损坏文件整份覆盖掉——用户的会话历史就静默消失了。
        """
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _empty()
        except (OSError, json.JSONDecodeError):
            self._quarantine()
            return _empty()

    def _quarantine(self) -> None:
        """把解析失败的文件改名成 ``xxx.json.corrupt.N``，保留现场供人工抢救。

        只改名不删除；同名备份已存在时递增序号，避免连续损坏互相覆盖。
        """
        if not self.path.exists():
            return
        for i in range(1, 100):
            target = self.path.with_name(f"{self.path.name}{JSON_CORRUPT_SUFFIX}.{i}")
            if target.exists():
                continue
            try:
                os.replace(self.path, target)
            except OSError:
                pass
            return

    def _save(self, data: dict[str, Any]) -> None:
        """原子写：先写 ``*.tmp`` 再 ``os.replace``。

        直接覆盖原文件的话，写到一半崩溃会留下半截 JSON（下次启动全丢）。
        ``os.replace`` 在同一分区上是原子的——旧文件要么完好，要么被完整替换。
        """
        tmp = self.path.with_name(self.path.name + JSON_TMP_SUFFIX)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def create_session(self, row: SessionRow, messages: list[MsgRow]) -> None:
        """新建会话；与 ``SqliteStore`` 语义一致（读-改-原子写）。"""
        with self._lock:
            data = self._load()
            data["sessions"][row.session_id] = asdict(row)
            data["messages"][row.session_id] = [asdict(m) for m in messages]
            self._save(data)

    def load_session(self, session_id: str) -> SessionRow | None:
        """读会话快照；不存在返回 ``None``。"""
        with self._lock:
            d = self._load()["sessions"].get(session_id)
        return SessionRow(**d) if d else None

    def read_history(self, session_id: str) -> list[MsgRow]:
        """历史消息按追加顺序保存，读出时顺序天然正确。"""
        with self._lock:
            rows = self._load()["messages"].get(session_id, [])
        return [MsgRow(**r) for r in rows]

    def find_reply(self, session_id: str, client_msg_id: str | None) -> Reply | None:
        """查幂等记录。

        键用 ``\x00`` 拼接而不是嵌套 dict：``\x00`` 不会出现在正常的 session/client
        ID 里，等价于 SQLite 的复合主键，且实现只有一行。
        """
        if not client_msg_id:
            return None
        with self._lock:
            blob = self._load()["turns"].get(f"{session_id}\x00{client_msg_id}")
        return _decode_reply(blob) if blob else None

    def commit_turn(self, row: SessionRow, messages: list[MsgRow],
                    client_msg_id: str | None, reply: Reply) -> None:
        """一轮的全部写入：一次 ``_save`` 即原子提交整份文件。"""
        with self._lock:
            data = self._load()
            data["sessions"][row.session_id] = asdict(row)
            data["messages"].setdefault(row.session_id, []).extend(
                asdict(m) for m in messages)
            if client_msg_id:
                data["turns"][f"{row.session_id}\x00{client_msg_id}"] = _encode_reply(reply)
            self._save(data)


def _empty() -> dict[str, Any]:
    """新建 JSON 后端的初始结构（三张"表"各一个空字典）。"""
    return {"sessions": {}, "messages": {}, "turns": {}}


def open_store(db_path: str | Path) -> Store:
    """按后缀选后端：``.json`` → :class:`JsonStore`，其余 → :class:`SqliteStore`。"""
    p = Path(db_path)
    if p.suffix.lower() == JSON_BACKEND_SUFFIX:
        return JsonStore(p)
    return SqliteStore(p)


# --------------------------------------------------------------------------- #
# 会话锁
# --------------------------------------------------------------------------- #
_registry: dict[str, threading.Lock] = {}
_registry_guard = threading.Lock()


def _thread_lock(key: str) -> threading.Lock:
    """取（或创建）某个会话在本进程内的互斥锁。

    为什么要注册表：同一进程里可能有多个 ``Engine`` 实例操作同一个 ``db_path``，
    它们必须共用同一把进程内锁，否则同会话的两个线程会同时进入临界区。
    """
    with _registry_guard:
        lock = _registry.get(key)
        if lock is None:
            lock = threading.Lock()
            _registry[key] = lock
        return lock


class SessionLock:
    """同一会话串行化：进程内 ``threading.Lock`` + 跨进程文件锁。

    设计要点
    --------
    - **锁粒度 = 会话**：锁文件名取 ``sha1(session_id)`` 前缀，不同会话落到不同文件，
      因此互不等待（这是"一个会话等模型时，别的会话照常处理"的实现方式）；
    - **阻塞等待而非超时**：后到的请求排队等前一句处理完，而不是报错；
    - **两层锁**：进程内 ``Lock`` 先挡掉同进程竞争，文件锁再挡跨进程；
    - **无需清理**：文件锁由操作系统在 fd 关闭/进程退出时释放，
      ``.locks/`` 目录里的空文件留着无害。

    用法::

        with SessionLock(db_path, session_id):
            ...
    """

    def __init__(self, db_path: str | Path, session_id: str):
        self._db_key = str(Path(db_path).resolve())
        self._session_id = session_id
        digest = hashlib.sha1(session_id.encode("utf-8")).hexdigest()[:LOCK_FILE_HASH_LEN]
        self._lock_dir = Path(self._db_key).with_name(Path(self._db_key).name + LOCK_DIR_SUFFIX)
        self._file = self._lock_dir / f"{digest}.lock"
        self._tlock: threading.Lock | None = None
        self._fd: int | None = None

    def __enter__(self) -> "SessionLock":
        """先拿进程内锁，再拿文件锁；任一失败都保证已获得的资源被释放。"""
        key = f"{self._db_key}\x00{self._session_id}"
        self._tlock = _thread_lock(key)
        self._tlock.acquire()
        try:
            self._lock_dir.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(str(self._file), os.O_RDWR | os.O_CREAT, LOCK_FILE_MODE)
            _lock_fd(self._fd)
        except BaseException:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            self._tlock.release()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        """逆序释放：先解文件锁并关 fd，再放进程内锁。"""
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
        """Windows：非阻塞加锁 + 自己循环重试，以此实现"无限等待"。

        不用 ``LK_LOCK`` 的原因：它内部只重试约 10 次就抛 ``OSError``，
        不符合"后到者一直等到前一句处理完"的语义。

        每轮先把文件指针复位到 0：``msvcrt.locking`` 锁的是**从当前指针起**的
        ``LOCK_BYTE_COUNT`` 个字节，指针位置不确定会导致锁区间漂移。
        """
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, LOCK_BYTE_COUNT)
                return
            except OSError:
                time.sleep(LOCK_RETRY_INTERVAL_SECONDS)

    def _unlock_fd(fd: int) -> None:
        """Windows：先定位到锁定区起点，再解锁同一字节区间。"""
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, LOCK_BYTE_COUNT)
        except OSError:
            pass
else:  # pragma: no cover - 平台分支
    import fcntl

    def _lock_fd(fd: int) -> None:
        """POSIX：``flock`` 本身就阻塞等待，一行即可。"""
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock_fd(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
