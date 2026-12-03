# LearnFlow Lite 测试验证计划（SDD · Stage 4）

> 原则：**测试要能发现真实的 bug**，不是覆盖率装饰。每条测试都对应一个需求编号或一个已知易错点。
> 环境：`conda activate agent_study`（Python 3.12）+ `pip install -e ".[dev]"`；`pytest -q` 一条命令跑完。
> 硬规则：单元测试**不调用真实模型**（README:82），统一用 `ScriptedLLM` / 自定义 FakeLLM / `FixedClock`。

## 1. 测试分层

| 层 | 对象 | 手段 | 关注 |
| --- | --- | --- | --- |
| L1 单元 | `load_mode` | 表驱动参数化 | 每条非法配置路径都被单独命中 |
| L2 单元 | `_advance` / 工具实现 | 直接构造 `Mode` + 轻量上下文 | 规则顺序、计数作用域、无效输入 |
| L3 组件 | `Engine` + `ScriptedLLM` | 脚本化模型响应 | agent loop、回灌、`max_tool_rounds`、位移 |
| L4 集成 | `Engine` + `Store` 双后端 | 契约测试（同一套用例跑两个后端） | 持久化、幂等、续跑 |
| L5 并发 | 双线程 / 双进程 | 阻塞式 FakeLLM + 事件 | 串行、不交错、异会话并行 |
| L6 端到端 | `python -m learnflow` | `subprocess` 调 CLI | 4 命令正例 + 错误路径与退出码 |

## 2. 用例矩阵

### 2.1 `tests/test_modes.py`（FR-1）

合法路径（必须通过）：
- `samples/modes/course.json`、`samples/modes/pretest.json` 从**路径**加载；
- 同样内容从 **dict** 加载（两种 source 形态）；
- 含环配置（`a --[after_tool]--> b --[after_tool]--> a`，且 `b` 另有出口到终点）；
- 起点即终点（`start` 的 `next` 为空）；
- 步骤/规则里的**额外字段**被忽略；
- `tools` 为空列表的终点步骤。

非法路径（每条一个用例，断言 `ModeConfigError`）：
1. 文件不存在；2. 文件非 JSON；3. `name` 缺失/空串/非字符串；4. `start` 非字符串；5. `steps` 缺失/空对象/非对象；
6. 步骤值非对象；7. `tools` 非列表/元素非字符串；8. `next` 非列表；9. 规则非对象/缺 `when`/缺 `to`/`to` 非字符串；
10. `start` 指向不存在的步骤；11. 规则 `to` 指向不存在的步骤；12. 未知工具名；
13. 同步骤工具重复；14. 未知条件名；15. `when` 里两个条件；16. `when` 为空对象；
17. `after_tool` 的工具不在该步 `tools`；18. 计数条件为 `0`；19. 计数条件为 `True`（bool 不算整数）；20. 计数条件为负/浮点/字符串；
21. 有计数条件但该步无 `grade_answer`；22. 从 `start` 不可达的步骤；23. 走不到终点的步骤（纯环）。

### 2.2 `tests/test_engine_session.py`（FR-2）

- `start_session` 返回新 ID，初始 `step == mode.start`，计数 0，`pending_question is None`，`asked == ()`；
- 未知 `lesson_id` / 未知 `mode_name` → `KeyError`；
- `state` / `history` 未知会话 → `KeyError`；
- `max_tool_rounds=0` / `-1` → `ValueError`；
- `FixedClock` 递增时，学生消息 `at` = 处理开始时间、回复 `at` = 处理结束时间（两者不同）。

### 2.3 `tests/test_tools.py`（FR-4）

- `explain` 结果包含 `lesson.content`；
- `ask_question` 依次出 `q1,q2,q3,q4`，第 5 次回到 `q1`（题池循环）；
- `ask_question` 结果**不含正确答案**（不出现 `answer` 字段，不含形如「答案是 B」的文本）；
- 待答题被新 `ask_question` 替换；
- `grade_answer("b")` / `" B "` 都判对；`"E"` / `1` / 缺参 → 无效果且 `pending_question` 保留；
- 无待答题时 `grade_answer` 无效果；
- 判错累计 `wrong_count`；
- `asked` 跨步骤累计（转移后不清空）。

### 2.4 `tests/test_engine_turn.py`（FR-3）

- `llm.calls[0]` 的 tools 顺序 == 配置中 `step.tools` 顺序，且只含当前步骤；
- `messages` 首条为 `system`，末条为本次学生话；历史 ≥5 轮时窗口只取最近 5 轮（断言不含最老那句）；
- 同一次返回里两个 `grade_answer`：第一个使 `correct_count` 达阈值触发转移 → 第二个按**新步骤**判定（若新步骤无该工具则进 `rejected_tools`）；
- 被拒绝的工具也有 `role="tool"` 回灌（断言 `tool_call_id` 一一对应）；
- `max_tool_rounds=1`：只调一次模型，该次返回的工具**仍被执行**，`Reply.text` 为该次 text；
- 模型返回纯文本（无工具）→ `executed_tools == ()`；
- 终点步骤继续发消息：`tools == []`，全部 rejected，`done is True` 且不报错。

### 2.5 `tests/test_reliability.py`（FR-5）

- 同 `client_msg_id` 二次发送：`llm.calls` 长度不变、`history()` 长度不变、返回 `Reply` 相等；
- 不同会话用同 `client_msg_id` 互不干扰；
- `TurnFailed`：状态（`state()`）与历史逐字段不变，且失败后同 ID 重试成功（`turns` 表未写入）；
- 工具已产生的效果被撤销（例：`explain` 已执行后模型失败 → 步骤仍在 `explain`，`asked` 未变）；
- 并发同 ID（两线程同时发同一 ID）→ `llm.calls` 只增加一轮。

### 2.6 `tests/test_concurrency.py`（FR-7）

- 两线程（各自 `Engine` 实例，同一 `db_path`）同时处理同会话：
  - 两句都处理（`history` 有 2 个 student + 2 个 assistant）；
  - 顺序合规：`history[i].role == "student"` 时 `history[i+1].role == "assistant"` 且 `history[i+1]` 是它自己的回复；
  - 无异常；
- 两进程（`multiprocessing`）同会话 smoke：结束后 `history` 长度为 4（2 轮）；
- 异会话并行：会话 A 的 LLM 阻塞在 `Event.wait()`，另起线程处理会话 B，B 在 A 释放前完成 → 断言 B 完成时间早于 A 释放（用事件而非 sleep 判断）。

### 2.7 `tests/test_cli.py`（FR-8）

- `start` 输出单行可读 ID；`say` 输出回复 + 步骤；`state` / `history` 可读。
- 错误路径（各自断言退出码非 0、stderr 有可读提示、stderr 不含 `Traceback`）：
  1. `--course` 指向不存在文件；2. `--modes` 目录不存在；3. `--modes` 目录里某 json 非法；
  4. `start` 未知 lesson；5. `start` 未知 mode；6. `say` 未知 session；7. `--llm qwen` 且无 `DASHSCOPE_API_KEY`。

## 3. 关键易错点清单（测试必须覆盖）

1. 同批工具调用中**步骤已变**，后续调用要用新步骤判定（FR-3.3）。
2. 被拒绝的调用**也要回灌** `tool` 消息（FR-3.7）。
3. 计数条件判定的**作用域**是当前步骤，转移即清零（FR-2.5 / FR-3.6）。
4. `asked` **跨步骤累计**，转移不清空（FR-4.2）。
5. `max_tool_rounds` 达到时，**最后一批工具仍执行**（FR-3.9）。
6. `TurnFailed` 必须撤销**工具已产生的效果**（FR-5.5）。
7. `client_msg_id` 幂等的**并发-only-once**（FR-5.3）。
8. 历史中 student/assistant **不交错**（FR-7.3）。
9. 布尔值冒充整数（`True` 作为 `correct_count`）必须被拒（FR-1.10）。
10. `grade_answer` 的 `choice` 大小写/空白归一化（FR-4.4）。

## 4. 执行与交付

```bash
conda activate agent_study
pip install -e ".[dev]"
pytest -q                     # 全量
pytest -q --cov=learnflow     # 覆盖率（辅助，不作为验收指标）
python -m learnflow start s1 cells course   # 冒烟
```

测试报告（`docs/04-TEST-REPORT.md`）记录：用例总数、通过/失败、发现并修复的真实 bug 列表（含「AI 写错后被我改掉」的实例，供 NOTES.md 引用）。
