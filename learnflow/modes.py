"""学习方式配置的加载和检查。

对外只有一个入口 :func:`load_mode`：把 dict 或 JSON 文件变成不可变的 :class:`Mode`，
并在加载时做完**全部**静态校验（含图可达性），非法配置一律抛 :class:`ModeConfigError`。

设计约定：
- 学习方式 = 一张状态机图：节点是步骤，边是 ``next`` 规则。
- 哪些交给代码：结构合法性、图可达性、规则判定顺序、工具集合 —— 全部在加载期确定；
  哪些交给模型：在某一步里「用哪个可用工具、说点什么」。
- 校验一次性做完，不做「惰性校验」：配错的流程要在 ``load_mode`` 当场炸，而不是等学生走到那一步。
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 允许的工具名，与 ``llm.TOOL_SPECS`` 的键保持一致。
TOOL_NAMES: frozenset[str] = frozenset({"explain", "ask_question", "grade_answer"})

#: 允许的转移条件名。
CONDITION_NAMES: frozenset[str] = frozenset({"after_tool", "correct_count", "wrong_count"})

#: 需要计数的条件（值必须是正整数，且该步骤必须能用 ``grade_answer``）。
_COUNT_CONDITIONS = frozenset({"correct_count", "wrong_count"})


class ModeConfigError(ValueError):
    """学习方式配置不合法。"""


@dataclass(frozen=True)
class Rule:
    """一条转移规则：满足 ``condition``/``value`` 时跳到 ``to``。"""

    condition: str           # "after_tool" | "correct_count" | "wrong_count"
    value: Any
    to: str


@dataclass(frozen=True)
class Step:
    """一个步骤：模型可用的工具（有序）与转移规则（有序）。"""

    name: str
    tools: tuple[str, ...]
    next: tuple[Rule, ...]

    @property
    def is_terminal(self) -> bool:
        return not self.next


@dataclass(frozen=True)
class Mode:
    """一种学习方式。"""

    name: str
    start: str
    steps: dict[str, Step]

    def step(self, name: str) -> Step:
        """按名字取步骤；不存在时抛 :class:`ModeConfigError`。"""
        try:
            return self.steps[name]
        except KeyError as e:  # pragma: no cover - load_mode 已保证不存在这种情况
            raise ModeConfigError(f"未知步骤 {name!r}") from e

    def is_terminal(self, step_name: str) -> bool:
        return self.step(step_name).is_terminal

    @property
    def step_names(self) -> tuple[str, ...]:
        return tuple(self.steps)

    @property
    def terminals(self) -> tuple[str, ...]:
        return tuple(n for n, s in self.steps.items() if s.is_terminal)


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _read_source(source: dict | str | Path) -> dict[str, Any]:
    if isinstance(source, Mapping):
        return dict(source)
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise ModeConfigError(f"读不到配置文件 {path}: {e}") from e
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as e:
            raise ModeConfigError(f"配置文件不是合法 JSON {path}: {e}") from e
        if not isinstance(raw, Mapping):
            raise ModeConfigError(f"配置文件的顶层必须是 JSON 对象: {path}")
        return dict(raw)
    raise ModeConfigError(f"source 必须是 dict 或 JSON 文件路径，收到 {type(source).__name__}")


# --------------------------------------------------------------------------- #
# 字段校验小工具
# --------------------------------------------------------------------------- #
def _require_str(container: Mapping[str, Any], key: str, where: str, *, non_empty: bool = True) -> str:
    if key not in container:
        raise ModeConfigError(f"{where}: 缺少字段 {key!r}")
    value = container[key]
    if not isinstance(value, str):
        raise ModeConfigError(f"{where}: {key!r} 必须是字符串，收到 {type(value).__name__}")
    if non_empty and not value.strip():
        raise ModeConfigError(f"{where}: {key!r} 不能是空字符串")
    return value


def _is_int(value: Any) -> bool:
    """真正的整数：排除 bool（``True`` 不是计数）。"""
    return isinstance(value, int) and not isinstance(value, bool)


# --------------------------------------------------------------------------- #
# 步骤与规则
# --------------------------------------------------------------------------- #
def _parse_rule(raw: Any, step_name: str, tools: tuple[str, ...], index: int) -> Rule:
    where = f"步骤 {step_name!r} 的第 {index + 1} 条 next"
    if not isinstance(raw, Mapping):
        raise ModeConfigError(f"{where}: 规则必须是对象，收到 {type(raw).__name__}")

    if "when" not in raw:
        raise ModeConfigError(f"{where}: 缺少 'when'")
    when = raw["when"]
    if not isinstance(when, Mapping):
        raise ModeConfigError(f"{where}: 'when' 必须是对象，收到 {type(when).__name__}")
    if len(when) != 1:
        raise ModeConfigError(f"{where}: 'when' 里必须恰好一个条件，收到 {len(when)} 个")

    condition, value = next(iter(when.items()))
    if condition not in CONDITION_NAMES:
        raise ModeConfigError(
            f"{where}: 未知条件 {condition!r}，只能是 {sorted(CONDITION_NAMES)}"
        )

    to = _require_str(raw, "to", where)

    if condition == "after_tool":
        if not isinstance(value, str):
            raise ModeConfigError(f"{where}: after_tool 的值必须是字符串，收到 {type(value).__name__}")
        if value not in TOOL_NAMES:
            raise ModeConfigError(f"{where}: after_tool 指向未知工具 {value!r}")
        if value not in tools:
            raise ModeConfigError(
                f"{where}: after_tool 的工具 {value!r} 不在步骤 {step_name!r} 的 tools {list(tools)} 里"
            )
    else:  # correct_count / wrong_count
        if not _is_int(value) or value < 1:
            raise ModeConfigError(
                f"{where}: {condition} 的值必须是正整数，收到 {value!r}"
            )
        if "grade_answer" not in tools:
            raise ModeConfigError(
                f"{where}: 步骤 {step_name!r} 用 {condition} 计数，但它的 tools 里没有 'grade_answer'"
            )

    return Rule(condition=condition, value=value, to=to)


def _parse_tools(raw: Any, step_name: str) -> tuple[str, ...]:
    where = f"步骤 {step_name!r}"
    if "tools" not in raw:
        raise ModeConfigError(f"{where}: 缺少字段 'tools'")
    tools = raw["tools"]
    if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence):
        raise ModeConfigError(f"{where}: 'tools' 必须是字符串列表，收到 {type(tools).__name__}")
    out: list[str] = []
    for t in tools:
        if not isinstance(t, str):
            raise ModeConfigError(f"{where}: 'tools' 的元素必须是字符串，收到 {type(t).__name__}")
        if t not in TOOL_NAMES:
            raise ModeConfigError(f"{where}: 未知工具 {t!r}，只能是 {sorted(TOOL_NAMES)}")
        if t in out:
            raise ModeConfigError(f"{where}: 'tools' 里工具 {t!r} 重复")
        out.append(t)
    return tuple(out)


def _parse_step(name: Any, raw: Any) -> Step:
    if not isinstance(name, str) or not name.strip():
        raise ModeConfigError(f"步骤名必须是非空字符串，收到 {name!r}")
    where = f"步骤 {name!r}"
    if not isinstance(raw, Mapping):
        raise ModeConfigError(f"{where}: 步骤必须是对象，收到 {type(raw).__name__}")

    tools = _parse_tools(raw, name)

    if "next" not in raw:
        raise ModeConfigError(f"{where}: 缺少字段 'next'")
    next_raw = raw["next"]
    if isinstance(next_raw, (str, bytes)) or not isinstance(next_raw, Sequence):
        raise ModeConfigError(f"{where}: 'next' 必须是列表，收到 {type(next_raw).__name__}")

    rules = tuple(
        _parse_rule(r, name, tools, i) for i, r in enumerate(next_raw)
    )
    return Step(name=name, tools=tools, next=rules)


# --------------------------------------------------------------------------- #
# 图校验
# --------------------------------------------------------------------------- #
def _check_graph(mode: Mode) -> None:
    """校验两条**图性质**：从起点可达所有步骤；每个步骤都能走到某个终点。

    为什么不能"沿边走下去看会不会停"：``next`` 允许成环，
    ``a→b→c→b`` 每条边都走得通，但永远到不了终点——靠正向遍历判断不出死循环。

    解法是两次 BFS：

    1. **正向**：从 ``start`` 出发标记可达集，漏掉的步骤就是"配了但走不到"；
    2. **反向**：从所有终点出发沿反向边标记可达集，漏掉的步骤就是"走不到任何终点"。

    第 2 步和第 1 步互为补充：正向保证"学生能进入每一步"，反向保证"每一步都能出去"。
    """
    # 1) 从起点出发的结构可达性
    seen = {mode.start}
    stack = [mode.start]
    while stack:
        cur = stack.pop()
        for rule in mode.steps[cur].next:
            if rule.to not in seen:
                seen.add(rule.to)
                stack.append(rule.to)
    unreachable = [n for n in mode.steps if n not in seen]
    if unreachable:
        raise ModeConfigError(
            f"有从起点 {mode.start!r} 走不到的步骤: {unreachable}"
        )

    # 2) 每个步骤都能走到某个终点（反向可达）
    terminals = set(mode.terminals)
    if not terminals:
        raise ModeConfigError("配置里没有任何终点步骤（next 为空的步骤）")

    reverse: dict[str, set[str]] = {n: set() for n in mode.steps}
    for name, step in mode.steps.items():
        for rule in step.next:
            reverse[rule.to].add(name)

    reach_terminal = set(terminals)
    stack = list(terminals)
    while stack:
        cur = stack.pop()
        for prev in reverse[cur]:
            if prev not in reach_terminal:
                reach_terminal.add(prev)
                stack.append(prev)

    dead = [n for n in mode.steps if n not in reach_terminal]
    if dead:
        raise ModeConfigError(f"这些步骤走不到任何终点: {dead}")


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def load_mode(source: dict | str | Path) -> Mode:
    """把配置（dict 或 JSON 文件路径）加载成不可变的 :class:`Mode`。

    校验分五组、共 15 项，**全部在加载期做完**——配错的流程要在这里当场炸，
    而不是等学生走到第 4 步才发现第 5 步走不通：

    1. **读取**：文件可读、内容是合法 JSON 对象；
    2. **顶层结构**：``name`` 非空字符串、``start`` 字符串、``steps`` 非空对象；
    3. **单步结构**：步骤名非空、步骤是对象、``tools`` 是字符串列表（元素为已知工具且不重复）、
       ``next`` 是列表；
    4. **规则结构**：规则是对象且含 ``when``/``to``；``when`` 恰好一个已知条件；
       ``after_tool`` 的工具必须在本步 ``tools`` 里；计数条件必须是正整数（``true`` 不算）
       且本步必须有 ``grade_answer``；``start`` 与每条 ``to`` 指向的步骤必须存在；
    5. **图性质**：起点可达所有步骤；每个步骤都能走到某个终点（详见 :func:`_check_graph`）。

    未列出的字段一律忽略——配置里多带注释/说明字段不会报错。

    Args:
        source: 配置 dict，或 JSON 文件路径（``str`` / ``Path``）。

    Returns:
        校验通过的 :class:`Mode`。``steps`` 保持配置里的声明顺序，
        每个 ``Step.tools`` 与 ``Step.next`` 也保持原顺序——**顺序即语义**
        （工具顺序影响模型选择偏好，规则顺序决定优先级）。

    Raises:
        ModeConfigError: 上述任一项不满足。消息里带步骤名与规则序号，便于定位。
    """
    raw = _read_source(source)

    name = _require_str(raw, "name", "配置顶层")
    start = _require_str(raw, "start", "配置顶层")

    if "steps" not in raw:
        raise ModeConfigError("配置顶层: 缺少字段 'steps'")
    steps_raw = raw["steps"]
    if not isinstance(steps_raw, Mapping):
        raise ModeConfigError(f"配置顶层: 'steps' 必须是对象，收到 {type(steps_raw).__name__}")
    if not steps_raw:
        raise ModeConfigError("配置顶层: 'steps' 不能是空对象")

    steps: dict[str, Step] = {}
    for step_name, step_raw in steps_raw.items():
        steps[step_name] = _parse_step(step_name, step_raw)

    if start not in steps:
        raise ModeConfigError(f"起点步骤 {start!r} 不存在")

    for step in steps.values():
        for rule in step.next:
            if rule.to not in steps:
                raise ModeConfigError(
                    f"步骤 {step.name!r} 的规则指向不存在的步骤 {rule.to!r}"
                )

    mode = Mode(name=name, start=start, steps=steps)
    _check_graph(mode)
    return mode


def load_modes_dir(path: str | Path) -> dict[str, Mode]:
    """加载一个目录下的所有 ``*.json``，按文件内 ``name`` 建索引。"""
    directory = Path(path)
    if not directory.is_dir():
        raise ModeConfigError(f"学习方式目录不存在: {directory}")
    modes: dict[str, Mode] = {}
    for file in sorted(directory.glob("*.json")):
        mode = load_mode(file)
        if mode.name in modes:
            raise ModeConfigError(f"学习方式 {mode.name!r} 重复（{file}）")
        modes[mode.name] = mode
    if not modes:
        raise ModeConfigError(f"学习方式目录里没有 *.json: {directory}")
    return modes
