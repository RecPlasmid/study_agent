"""FR-1：学习方式配置的加载与全量静态校验。"""
from __future__ import annotations

import copy
import json

import pytest

from learnflow.modes import Mode, ModeConfigError, load_mode, load_modes_dir

SAMPLES = "samples/modes"


def valid_config() -> dict:
    """一个最小合法配置：讲解 → 练习 → 终点。"""
    return {
        "name": "demo",
        "start": "explain",
        "steps": {
            "explain": {"tools": ["explain"], "next": [{"when": {"after_tool": "explain"}, "to": "practice"}]},
            "practice": {"tools": ["ask_question", "grade_answer"],
                         "next": [{"when": {"correct_count": 2}, "to": "done"}]},
            "done": {"tools": [], "next": []},
        },
    }


def broken(mutate) -> dict:
    cfg = copy.deepcopy(valid_config())
    mutate(cfg)
    return cfg


# --------------------------------------------------------------------------- #
# 合法路径
# --------------------------------------------------------------------------- #
def test_load_from_path_sample_course():
    mode = load_mode(f"{SAMPLES}/course.json")
    assert isinstance(mode, Mode)
    assert mode.name == "course"
    assert mode.start == "explain"
    assert list(mode.steps) == ["explain", "practice", "review", "done"]
    assert mode.steps["practice"].tools == ("ask_question", "grade_answer")
    assert mode.terminals == ("done",)


def test_load_from_path_sample_pretest():
    mode = load_mode(f"{SAMPLES}/pretest.json")
    assert mode.start == "pretest"
    # 规则声明顺序必须保留：先判 wrong_count，再判 correct_count
    assert [r.condition for r in mode.steps["pretest"].next] == ["wrong_count", "correct_count"]


def test_load_from_dict_equals_load_from_path():
    from_path = load_mode(f"{SAMPLES}/course.json")
    from_dict = load_mode(json.loads(open(f"{SAMPLES}/course.json", encoding="utf-8").read()))
    assert from_path == from_dict


def test_load_pathlib_path():
    from pathlib import Path
    assert load_mode(Path(f"{SAMPLES}/pretest.json")).name == "pretest"


def test_cycle_is_legal():
    """允许有环，只要每一步都能走到某个终点。"""
    cfg = {
        "name": "loop",
        "start": "a",
        "steps": {
            "a": {"tools": ["explain"], "next": [{"when": {"after_tool": "explain"}, "to": "b"}]},
            "b": {"tools": ["explain"], "next": [
                {"when": {"after_tool": "explain"}, "to": "a"},
            ]},
        },
    }
    # b → a → b 是环，但没有任何终点 → 非法
    with pytest.raises(ModeConfigError):
        load_mode(cfg)

    cfg["steps"]["b"]["next"].append({"when": {"correct_count": 1}, "to": "b"})  # 仍是环，无终点
    with pytest.raises(ModeConfigError):
        load_mode(cfg)

    # 加一条真出口后合法
    cfg["steps"]["b"]["tools"] = ["explain", "grade_answer"]
    cfg["steps"]["b"]["next"] = [
        {"when": {"correct_count": 1}, "to": "end"},
        {"when": {"after_tool": "explain"}, "to": "a"},
    ]
    cfg["steps"]["end"] = {"tools": [], "next": []}
    mode = load_mode(cfg)
    assert mode.terminals == ("end",)


def test_start_can_be_terminal():
    cfg = {"name": "t", "start": "done", "steps": {"done": {"tools": [], "next": []}}}
    mode = load_mode(cfg)
    assert mode.start == "done"
    assert mode.is_terminal("done")


def test_unknown_fields_are_ignored():
    cfg = valid_config()
    cfg["nonsense"] = {"x": 1}
    cfg["steps"]["explain"]["note"] = "解释这一步"
    cfg["steps"]["explain"]["next"][0]["label"] = "自动前进"
    load_mode(cfg)  # 不抛


def test_tools_order_is_preserved():
    cfg = valid_config()
    cfg["steps"]["practice"]["tools"] = ["grade_answer", "ask_question"]
    mode = load_mode(cfg)
    assert mode.steps["practice"].tools == ("grade_answer", "ask_question")


# --------------------------------------------------------------------------- #
# 非法路径（每类各一个用例）
# --------------------------------------------------------------------------- #
def test_missing_file(tmp_path):
    with pytest.raises(ModeConfigError):
        load_mode(tmp_path / "nope.json")


def test_bad_json(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(ModeConfigError):
        load_mode(p)


def test_top_level_not_object(tmp_path):
    p = tmp_path / "list.json"
    p.write_text("[1,2,3]", encoding="utf-8")
    with pytest.raises(ModeConfigError):
        load_mode(p)


@pytest.mark.parametrize("bad_name", [None, "", "   ", 123])
def test_bad_name(bad_name):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c.update(name=bad_name)))


def test_missing_name():
    cfg = valid_config()
    del cfg["name"]
    with pytest.raises(ModeConfigError):
        load_mode(cfg)


@pytest.mark.parametrize("bad_start", [None, 1, ["explain"]])
def test_bad_start_type(bad_start):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c.update(start=bad_start)))


def test_start_step_missing():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c.update(start="nope")))


@pytest.mark.parametrize("bad_steps", [None, {}, "steps", ["explain"]])
def test_bad_steps_container(bad_steps):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c.update(steps=bad_steps)))


def test_missing_steps():
    cfg = valid_config()
    del cfg["steps"]
    with pytest.raises(ModeConfigError):
        load_mode(cfg)


def test_step_not_object():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"].update(explain="讲解")))


@pytest.mark.parametrize("bad_tools", [None, "explain", {"explain": True}, [1], ["explain", None]])
def test_bad_tools(bad_tools):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(tools=bad_tools)))


def test_missing_tools():
    cfg = valid_config()
    del cfg["steps"]["done"]["tools"]
    with pytest.raises(ModeConfigError):
        load_mode(cfg)


@pytest.mark.parametrize("bad_next", [None, {}, "nope", [1], ["x"]])
def test_bad_next(bad_next):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(next=bad_next)))


def test_missing_next():
    cfg = valid_config()
    del cfg["steps"]["done"]["next"]
    with pytest.raises(ModeConfigError):
        load_mode(cfg)


def test_rule_missing_when():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(next=[{"to": "practice"}])))


def test_rule_when_not_object():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": "after_tool", "to": "practice"}])))


def test_rule_missing_to():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"after_tool": "explain"}}])))


@pytest.mark.parametrize("bad_to", [None, 1, False])
def test_rule_to_not_string(bad_to):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"after_tool": "explain"}, "to": bad_to}])))


def test_rule_to_missing_step():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"after_tool": "explain"}, "to": "ghost"}])))


def test_unknown_tool():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(tools=["lecture"])))


def test_duplicate_tool():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["practice"].update(tools=["ask_question", "ask_question"])))


def test_unknown_condition():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"elapsed": 3}, "to": "practice"}])))


def test_when_two_conditions():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"after_tool": "explain", "correct_count": 1}, "to": "practice"}])))


def test_when_empty():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {}, "to": "practice"}])))


def test_after_tool_not_in_step_tools():
    """explain 步只有 explain，规则却要求 after_tool ask_question。"""
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"after_tool": "ask_question"}, "to": "practice"}])))


def test_after_tool_unknown_tool():
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["explain"].update(
            next=[{"when": {"after_tool": "lecture"}, "to": "practice"}])))


@pytest.mark.parametrize("bad_count", [0, -1, True, False, 1.5, "2", None])
def test_bad_count_value(bad_count):
    with pytest.raises(ModeConfigError):
        load_mode(broken(lambda c: c["steps"]["practice"].update(
            next=[{"when": {"correct_count": bad_count}, "to": "done"}])))


def test_count_without_grade_answer():
    """计数条件要求该步能用 grade_answer。"""
    def mutate(cfg):
        cfg["steps"]["practice"].update(
            tools=["ask_question"],
            next=[{"when": {"wrong_count": 1}, "to": "done"}],
        )
    with pytest.raises(ModeConfigError):
        load_mode(broken(mutate))


def test_unreachable_step():
    def mutate(cfg):
        cfg["steps"]["orphan"] = {"tools": [], "next": []}
    with pytest.raises(ModeConfigError):
        load_mode(broken(mutate))


def test_step_cannot_reach_terminal():
    """b 与 c 互指，形成没有出口的环。"""
    cfg = {
        "name": "dead",
        "start": "a",
        "steps": {
            "a": {"tools": ["explain"], "next": [{"when": {"after_tool": "explain"}, "to": "b"}]},
            "b": {"tools": ["explain"], "next": [{"when": {"after_tool": "explain"}, "to": "c"}]},
            "c": {"tools": ["explain"], "next": [{"when": {"after_tool": "explain"}, "to": "b"}]},
        },
    }
    with pytest.raises(ModeConfigError):
        load_mode(cfg)


def test_no_terminal_at_all():
    cfg = {
        "name": "nodesc",
        "start": "a",
        "steps": {"a": {"tools": ["explain"], "next": [{"when": {"after_tool": "explain"}, "to": "a"}]}},
    }
    with pytest.raises(ModeConfigError):
        load_mode(cfg)


def test_error_is_value_error():
    with pytest.raises(ValueError):
        load_mode({"name": "", "start": "a", "steps": {}})


# --------------------------------------------------------------------------- #
# 目录加载
# --------------------------------------------------------------------------- #
def test_load_modes_dir():
    modes = load_modes_dir(SAMPLES)
    assert set(modes) == {"course", "pretest"}


def test_load_modes_dir_missing(tmp_path):
    with pytest.raises(ModeConfigError):
        load_modes_dir(tmp_path / "nope")


def test_load_modes_dir_empty(tmp_path):
    with pytest.raises(ModeConfigError):
        load_modes_dir(tmp_path)


def test_load_modes_dir_duplicate_name(tmp_path):
    cfg = valid_config()
    (tmp_path / "a.json").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(ModeConfigError):
        load_modes_dir(tmp_path)
