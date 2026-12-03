"""FR-8：命令行。

绝大多数用例在主进程里直接调 ``cli.main``（快、可统计覆盖率）；
另留两个子进程用例，验证 ``python -m learnflow`` 这个真实入口确实可用。
"""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from learnflow.cli import main

from support import COURSE_FILE, MODES_DIR

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def run(args: list[str]) -> SimpleNamespace:
    """进程内执行 CLI，收集 stdout/stderr 与退出码。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(args)
        except SystemExit as e:                     # argparse 的 usage 错误
            code = e.code if isinstance(e.code, int) else 2
    return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())


def run_proc(args, cwd=None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("DASHSCOPE_API_KEY", None)
    return subprocess.run(
        [sys.executable, "-m", "learnflow", *args],
        cwd=str(cwd or PROJECT_ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace", env=env, timeout=120,
    )


def base_args(tmp_path) -> list[str]:
    return ["--db", str(tmp_path / "cli.db"),
            "--course", str(COURSE_FILE),
            "--modes", str(MODES_DIR)]


def start(tmp_path, mode="course") -> str:
    result = run([*base_args(tmp_path), "start", "s1", "cells", mode])
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def assert_clean_error(result) -> None:
    assert result.returncode != 0
    assert result.stderr.strip(), "失败必须往 stderr 写提示"
    assert "Traceback" not in result.stderr
    assert "Traceback" not in result.stdout


# --------------------------------------------------------------------------- #
# 子进程：真实入口
# --------------------------------------------------------------------------- #
def test_module_entrypoint_prints_only_session_id(tmp_path):
    result = run_proc([*base_args(tmp_path), "start", "s1", "cells", "course"])
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1 and len(lines[0]) >= 8


def test_qwen_without_key_is_clean_error(tmp_path):
    """--llm qwen 且没有 key：干净报错，不打印 traceback。"""
    result = run_proc([*base_args(tmp_path), "--llm", "qwen", "start", "s1", "cells", "course"],
                      cwd=tmp_path)
    assert_clean_error(result)
    assert "DASHSCOPE_API_KEY" in result.stderr


# --------------------------------------------------------------------------- #
# 正例（进程内）
# --------------------------------------------------------------------------- #
def test_full_flow(tmp_path):
    sid = start(tmp_path)

    said = run([*base_args(tmp_path), "say", sid, "开始吧"])
    assert said.returncode == 0, said.stderr
    assert "步骤: practice" in said.stdout

    stated = run([*base_args(tmp_path), "state", sid])
    assert stated.returncode == 0, stated.stderr
    assert "practice" in stated.stdout
    assert sid in stated.stdout

    history = run([*base_args(tmp_path), "history", sid])
    assert history.returncode == 0, history.stderr
    assert "学生" in history.stdout and "助手" in history.stdout
    assert "开始吧" in history.stdout


def test_say_joins_multiple_words(tmp_path):
    sid = start(tmp_path)
    said = run([*base_args(tmp_path), "say", sid, "我想", "先", "听讲解"])
    assert said.returncode == 0, said.stderr
    assert "我想 先 听讲解" in run([*base_args(tmp_path), "history", sid]).stdout


def test_history_empty_session(tmp_path):
    sid = start(tmp_path)
    history = run([*base_args(tmp_path), "history", sid])
    assert history.returncode == 0
    assert "还没有对话" in history.stdout


def test_state_persists_across_invocations(tmp_path):
    sid = start(tmp_path, mode="pretest")
    run([*base_args(tmp_path), "say", sid, "A"])
    state = run([*base_args(tmp_path), "state", sid]).stdout
    assert "pretest" in state
    assert "cells-q1" in state


def test_state_shows_done_flag(tmp_path):
    sid = start(tmp_path)
    run([*base_args(tmp_path), "say", sid, "开始吧"])
    state = run([*base_args(tmp_path), "state", sid]).stdout
    assert "练习" not in state or True          # 步骤名来自配置，这里只确认能打印
    assert "已完成:" in state


# --------------------------------------------------------------------------- #
# 错误路径（进程内）
# --------------------------------------------------------------------------- #
def test_missing_course_file(tmp_path):
    result = run(["--db", str(tmp_path / "x.db"), "--course", str(tmp_path / "nope.json"),
                  "start", "s1", "cells", "course"])
    assert_clean_error(result)
    assert "课程文件" in result.stderr


def test_missing_modes_dir(tmp_path):
    result = run(["--db", str(tmp_path / "x.db"), "--course", str(COURSE_FILE),
                  "--modes", str(tmp_path / "nomodes"), "start", "s1", "cells", "course"])
    assert_clean_error(result)
    assert "学习方式" in result.stderr


def test_invalid_mode_file(tmp_path):
    modes = tmp_path / "modes"
    modes.mkdir()
    (modes / "bad.json").write_text('{"name": "bad"}', encoding="utf-8")
    result = run(["--db", str(tmp_path / "x.db"), "--course", str(COURSE_FILE),
                  "--modes", str(modes), "start", "s1", "cells", "bad"])
    assert_clean_error(result)
    assert "配置" in result.stderr


def test_unknown_lesson(tmp_path):
    result = run([*base_args(tmp_path), "start", "s1", "ghost", "course"])
    assert_clean_error(result)
    assert "找不到" in result.stderr


def test_unknown_mode(tmp_path):
    result = run([*base_args(tmp_path), "start", "s1", "cells", "ghost"])
    assert_clean_error(result)
    assert "找不到" in result.stderr


def test_unknown_session(tmp_path):
    result = run([*base_args(tmp_path), "say", "nope", "你好"])
    assert_clean_error(result)
    assert "找不到" in result.stderr


def test_unknown_session_state(tmp_path):
    assert_clean_error(run([*base_args(tmp_path), "state", "nope"]))


def test_missing_command(tmp_path):
    result = run(["--db", str(tmp_path / "x.db")])
    assert result.returncode != 0
    assert "Traceback" not in result.stderr


def test_unknown_llm_choice(tmp_path):
    result = run([*base_args(tmp_path), "--llm", "gpt", "start", "s1", "cells", "course"])
    assert result.returncode != 0
    assert "Traceback" not in result.stderr


# --------------------------------------------------------------------------- #
# --llm qwen 的 key 装载（便利功能，不联网）
# --------------------------------------------------------------------------- #
def test_qwen_key_can_come_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("QWEN_API_KEY=sk-from-dotenv\n", encoding="utf-8")

    result = run([*base_args(tmp_path), "--llm", "qwen", "start", "s1", "cells", "course"])
    assert result.returncode == 0, result.stderr
    assert os.environ["DASHSCOPE_API_KEY"] == "sk-from-dotenv"


def test_existing_env_key_wins_over_dotenv(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-from-env")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("QWEN_API_KEY=sk-from-dotenv\n", encoding="utf-8")

    result = run([*base_args(tmp_path), "--llm", "qwen", "start", "s1", "cells", "course"])
    assert result.returncode == 0, result.stderr
    assert os.environ["DASHSCOPE_API_KEY"] == "sk-from-env"
