"""命令行。

python -m learnflow [--db PATH] [--course FILE] [--modes DIR] [--llm demo|qwen] <命令>

命令：
  start STUDENT LESSON_ID MODE   新建会话，输出会话 ID（单独一行）
  say   SESSION_ID TEXT...       处理一句话，输出回复与当前步骤
  state SESSION_ID               输出会话状态
  history SESSION_ID             输出对话历史

所有失败路径都写 stderr 并返回非零退出码，不打印 traceback。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence

from .engine import Engine, TurnFailed
from .llm import DemoLLM, LLMError, QwenLLM
from .models import Course, SessionState
from .modes import ModeConfigError, load_modes_dir

DEFAULT_DB = "learnflow.db"
DEFAULT_COURSE = "samples/cell_biology.json"
DEFAULT_MODES = "samples/modes"

EXIT_USAGE = 2
EXIT_ERROR = 1


class CliError(Exception):
    """可以直接展示给用户的错误。"""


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
    """--llm qwen 但环境里没有 key 时，尝试用项目根目录的 .env。

    只认 ``DASHSCOPE_API_KEY``，其次认 ``QWEN_API_KEY``（本仓库 .env 用的名字）。
    """
    if os.environ.get("DASHSCOPE_API_KEY"):
        return
    env_file = Path(".env")
    if not env_file.is_file():
        return
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key == "DASHSCOPE_API_KEY" and value:
                os.environ["DASHSCOPE_API_KEY"] = value
                return
            if key == "QWEN_API_KEY" and value and not os.environ.get("DASHSCOPE_API_KEY"):
                os.environ["DASHSCOPE_API_KEY"] = value
                return
    except OSError:
        return


def build_engine(args: argparse.Namespace) -> Engine:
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
    session_id = engine.start_session(args.student, args.lesson_id, args.mode)
    print(session_id)
    return 0


def cmd_say(engine: Engine, args: argparse.Namespace) -> int:
    text = " ".join(args.text)
    reply = engine.handle_message(args.session_id, text)
    if reply.text:
        print(reply.text)
    suffix = " / 已完成" if reply.done else ""
    print(f"[步骤: {reply.step}{suffix}]")
    return 0


def cmd_state(engine: Engine, args: argparse.Namespace) -> int:
    _print_state(engine.state(args.session_id))
    return 0


def cmd_history(engine: Engine, args: argparse.Namespace) -> int:
    messages = engine.history(args.session_id)
    if not messages:
        print("（还没有对话）")
        return 0
    for message in messages:
        who = "学生" if message.role == "student" else "助手"
        print(f"[{message.at.isoformat()}] {who}: {message.text}")
    return 0


def _print_state(state: SessionState) -> None:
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
    print(f"错误：{message}", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":                          # pragma: no cover
    sys.exit(main())
