"""命令行。

python -m learnflow [--db PATH] [--course FILE] [--modes DIR] [--llm demo|qwen] <命令>

命令：
  start STUDENT LESSON_ID MODE   新建会话，输出会话 ID（单独一行）
  say   SESSION_ID TEXT...       处理一句话，输出回复与当前步骤
  state SESSION_ID               输出会话状态
  history SESSION_ID             输出对话历史

这一层的职责只有三个：**解析参数、装配依赖、把异常翻译成人话**。
业务逻辑一律不在这里——它只调用 ``Engine`` 的四个方法。

错误处理约定（题目硬要求）
--------------------------
所有失败路径都往 stderr 写一句可读提示并返回非零退出码，**绝不打印 traceback**：
用法错误由 argparse 处理（退出码 2），业务/IO 错误由 :func:`_fail` 处理（退出码 1）。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence

from .config import (
    DEFAULT_COURSE,
    DEFAULT_DB,
    DEFAULT_MODES,
    DOTENV_FILENAME,
    DOTENV_QWEN_KEY,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    QWEN_KEY_ENV,
)
from .engine import Engine, TurnFailed
from .llm import DemoLLM, LLMError, QwenLLM
from .models import Course, SessionState
from .modes import ModeConfigError, load_modes_dir


class CliError(Exception):
    """可以直接展示给用户的错误（不附带 traceback）。"""


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="learnflow",
        description="学习方式引擎：按配置驱动一节课的学习。",
    )
    parser.add_argument("--db", default=DEFAULT_DB, help=f"状态文件路径（默认 {DEFAULT_DB}）")
    parser.add_argument("--course", default=DEFAULT_COURSE,
                        help=f"课程 JSON（默认 {DEFAULT_COURSE}）")
    parser.add_argument("--modes", default=DEFAULT_MODES,
                        help=f"学习方式目录（默认 {DEFAULT_MODES}）")
    parser.add_argument("--llm", choices=("demo", "qwen"), default="demo",
                        help="模型：demo 是离线假模型（默认），qwen 需要 DASHSCOPE_API_KEY")

    sub = parser.add_subparsers(dest="command", metavar="<命令>")
    sub.required = True

    p_start = sub.add_parser("start", help="新建会话")
    p_start.add_argument("student")
    p_start.add_argument("lesson_id")
    p_start.add_argument("mode")

    p_say = sub.add_parser("say", help="处理学生的一句话")
    p_say.add_argument("session_id")
    p_say.add_argument("text", nargs="+")

    p_state = sub.add_parser("state", help="查看会话状态")
    p_state.add_argument("session_id")

    p_history = sub.add_parser("history", help="查看对话历史")
    p_history.add_argument("session_id")

    return parser


# --------------------------------------------------------------------------- #
# 装配
# --------------------------------------------------------------------------- #
def _load_dotenv_key() -> None:
    """``--llm qwen`` 且环境里没有 key 时，尝试读项目根的 ``.env``。

    只做两件事：优先认 ``DASHSCOPE_API_KEY``，其次认 ``QWEN_API_KEY``（本仓库用的名字），
    读到后写进环境变量——``QwenLLM`` 只认前者（已提供文件，不可改）。

    这是"能跑通"的最低满足：不引入 dotenv 依赖，不覆盖已有的环境变量，
    文件不存在或读失败都静默返回（随后 ``QwenLLM`` 会给出"缺少 key"的清晰报错）。
    """
    if os.environ.get(QWEN_KEY_ENV):
        return
    env_file = Path(DOTENV_FILENAME)
    if not env_file.is_file():
        return
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key == QWEN_KEY_ENV and value:
                os.environ[QWEN_KEY_ENV] = value
                return
            if key == DOTENV_QWEN_KEY and value and not os.environ.get(QWEN_KEY_ENV):
                os.environ[QWEN_KEY_ENV] = value
                return
    except OSError:
        return


def build_engine(args: argparse.Namespace) -> Engine:
    """按命令行参数装配出 ``Engine``：加载课程、加载学习方式、选模型。

    顺序刻意如此：先校验**文件存在**（提示最直白），再加载**学习方式配置**
    （可能抛 ``ModeConfigError`` 并带定位信息），最后才是课程与模型。
    这样多个问题同时存在时，用户先看到最容易修的那个。

    Raises:
        CliError: 课程文件不存在或读不出来。
        ModeConfigError: ``--modes`` 目录不存在，或其中某个 json 不合法。
        LLMError: ``--llm qwen`` 但没有可用的 key。
    """
    course_file = Path(args.course)
    if not course_file.is_file():
        raise CliError(f"课程文件不存在：{course_file}")

    modes = load_modes_dir(args.modes)          # 目录/配置不合法 → ModeConfigError

    try:
        course = Course.load(course_file)
    except (OSError, KeyError, TypeError) as e:
        raise CliError(f"课程文件读不出来：{course_file}（{e}）") from e

    if args.llm == "qwen":
        _load_dotenv_key()
        llm = QwenLLM()                          # 缺 key → LLMError
    else:
        llm = DemoLLM()

    return Engine(args.db, course, modes, llm, _SystemClock())


class _SystemClock:
    def now(self):
        from datetime import datetime, timezone
        return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# 命令
# --------------------------------------------------------------------------- #
def cmd_start(engine: Engine, args: argparse.Namespace) -> int:
    """新建会话，**只打印会话 ID 一行**（便于脚本 `SID=$(...)` 取值）。"""
    session_id = engine.start_session(args.student, args.lesson_id, args.mode)
    print(session_id)
    return EXIT_OK


def cmd_say(engine: Engine, args: argparse.Namespace) -> int:
    """处理一句话，打印回复正文与处理完后的步骤。

    ``say`` 后面允许跟多个词（``nargs="+"``），这里用空格重新拼回一句话，
    这样 ``say SID 我想 先 听讲解`` 不必手动加引号。
    """
    text = " ".join(args.text)
    reply = engine.handle_message(args.session_id, text)
    if reply.text:                       # 模型可能只调工具、没有文字，此时不打印空行
        print(reply.text)
    suffix = " / 已完成" if reply.done else ""
    print(f"[步骤: {reply.step}{suffix}]")
    return EXIT_OK


def cmd_state(engine: Engine, args: argparse.Namespace) -> int:
    """打印会话状态（步骤、本步对错、待答题、出过的题）。"""
    _print_state(engine.state(args.session_id))
    return EXIT_OK


def cmd_history(engine: Engine, args: argparse.Namespace) -> int:
    """打印对话历史，每条带时间戳与角色。"""
    messages = engine.history(args.session_id)
    if not messages:
        print("（还没有对话）")
        return EXIT_OK
    for message in messages:
        who = "学生" if message.role == "student" else "助手"
        print(f"[{message.at.isoformat()}] {who}: {message.text}")
    return EXIT_OK


def _print_state(state: SessionState) -> None:
    """把 ``SessionState`` 渲染成人类可读的多行文本。"""
    print(f"会话 ID:       {state.session_id}")
    print(f"学生:          {state.student_id}")
    print(f"课:            {state.lesson_id}")
    print(f"学习方式:      {state.mode}")
    print(f"当前步骤:      {state.step}")
    print(f"已完成:        {'是' if state.done else '否'}")
    print(f"本步答对/答错: {state.correct_count}/{state.wrong_count}")
    print(f"待回答问题:    {state.pending_question or '（无）'}")
    print(f"出过的题:      {', '.join(state.asked) or '（无）'}")


_COMMANDS = {
    "start": cmd_start,
    "say": cmd_say,
    "state": cmd_state,
    "history": cmd_history,
}


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口：解析 → 装配 → 执行命令，并把所有异常翻译成可读提示。

    异常映射表（顺序即优先级，子类在前）：

    ============================  ==========================================
    ``CliError``                  装配阶段的业务错误（课程文件读不出来等）
    ``ModeConfigError``           学习方式配置不合法（含图可达性错误）
    ``LLMError``                  模型不可用（最常见：qwen 缺 key）
    ``TurnFailed``                模型调用失败，这句话可原样重发
    ``KeyError``                  课 / 学习方式 / 会话不存在
    ``FileNotFoundError``         路径不存在（``OSError`` 的子类，必须写在前面）
    ``OSError``                   其余读写失败
    ``KeyboardInterrupt``         Ctrl-C，返回 130
    ============================  ==========================================

    ``finally`` 里一定会 ``close()`` 引擎，保证 SQLite 连接不泄漏。
    """
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    engine: Engine | None = None
    try:
        engine = build_engine(args)
        return _COMMANDS[args.command](engine, args)
    except CliError as e:
        return _fail(str(e))
    except ModeConfigError as e:
        return _fail(f"学习方式配置不合法：{e}")
    except LLMError as e:
        return _fail(f"模型不可用：{e}")
    except TurnFailed as e:
        return _fail(f"这句话没处理成功，可以重发：{e}")
    except KeyError as e:
        return _fail(f"找不到 {e.args[0]!r}：请检查课 ID、学习方式名或会话 ID")
    except FileNotFoundError as e:
        return _fail(f"文件不存在：{e.filename or e}")
    except OSError as e:
        return _fail(f"读写失败：{e}")
    except KeyboardInterrupt:                       # pragma: no cover
        return 130
    finally:
        if engine is not None:
            engine.close()


def _fail(message: str) -> int:
    """统一的失败出口：写 stderr，返回退出码 1（不带 traceback）。"""
    print(f"错误：{message}", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":                          # pragma: no cover
    sys.exit(main())
