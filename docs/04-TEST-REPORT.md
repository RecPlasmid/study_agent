# 测试验证报告（Stage 4）

## 1. 环境与命令

```
conda activate agent_study      # Python 3.12.14
pip install -e ".[dev]"         # pytest 9.1.1 / pytest-cov 7.1.0 / coverage 7.18.0
pytest -q
pytest -q --cov=learnflow --cov-report=term-missing
```

## 2. 结果总览

| 指标 | 值 |
| --- | --- |
| 用例总数 | **162** |
| 通过 | 162 |
| 失败 / 错误 | 0 |
| 总覆盖率 | **91%**（874 行语句，78 行未覆盖） |
| 我们实现的四个模块 | `engine 98%` / `modes 97%` / `storage 96%` / `cli 90%` |
| 未覆盖的主要部分 | 已提供文件 `llm.py` 的 `QwenLLM`（真实联网调用，按要求不测）、`__main__.py`（由子进程测试覆盖但主进程统计不到）、POSIX 分支（Windows 环境）、`cli._load_dotenv_key` 的若干异常分支 |

用例分布：

| 文件 | 数量 | 对应需求 |
| --- | --- | --- |
| `test_modes.py` | 68 | FR-1（含 23 类非法配置参数化） |
| `test_storage.py` | 18 | FR-5/6/7 的存储与锁原语（SQLite / JSON 双后端同一套用例） |
| `test_engine_session.py` | 14 | FR-2 |
| `test_tools.py` | 18 | FR-4 |
| `test_engine_turn.py` | 12 | FR-3 |
| `test_reliability.py` | 9 | FR-5 |
| `test_concurrency.py` | 4 | FR-7（含 2 个子进程） |
| `test_cli.py` | 18 | FR-8（含 2 个 `python -m learnflow` 子进程用例） |
| `test_example.py` | 1 | 题目自带示例，保留未改 |

## 3. 覆盖的十条易错点（逐条有测试钉住）

1. 同批工具调用中步骤已变，后续调用按新步骤判定 → `test_same_batch_rechecks_step_for_each_call`
2. 被拒绝的调用也要回灌 `tool` 消息 → `test_rejected_calls_are_also_fed_back`
3. 计数作用域是当前步骤、转移即清零 → `test_wrong_answer_triggers_transition`
4. `asked` 跨步骤累计 → `test_asked_accumulates_across_steps`
5. `max_tool_rounds` 达到时最后一批工具仍执行 → `test_max_tool_rounds_one_still_executes_tools`
6. `TurnFailed` 撤销工具已产生的效果 → `test_tool_effects_are_rolled_back_on_failure`
7. 并发同 `client_msg_id` 只处理一次 → `test_concurrent_same_client_msg_id_processed_once`
8. 历史 student/assistant 不交错 → `test_two_threads_same_session_both_processed`（断言成对且回复内容对应）
9. `true` 冒充整数必须被拒 → `test_bad_count_value[True]`
10. `grade_answer` 大小写/空白归一化 → `test_grade_answer_accepts_case_and_whitespace`

## 4. 测试过程中发现并修掉的问题（真实记录）

| # | 问题 | 怎么发现的 | 怎么修的 |
| --- | --- | --- | --- |
| 1 | `storage.MsgRow` 最初叫 `_MsgRow`（私有），engine 直接 import 了它 | 写 engine 时手滑 import 私有名，代码能跑但耦合到实现细节 | 重命名为公开 `MsgRow`，两个文件同步替换 |
| 2 | 测试辅助 `llm_calls(("explain",))` 解包崩溃 | 跑 `test_engine_turn.py` 时 `ValueError: not enough values to unpack` | helper 同时接受 `"name"`、`("name",)`、`("name", {})` 三种写法 |
| 3 | CLI 覆盖率统计为 0% | 跑 `--cov` 发现 `cli.py 0%`：测试全在 subprocess 里跑 | 主用例改为进程内调用 `cli.main`，只留 2 个子进程用例验证真实入口；覆盖率升到 90% |
| 4 | 历史窗口最初打算按「5 条消息」截取 | 写 `test_history_window_keeps_at_least_five_rounds` 时意识到需求写的是「5 轮」 | 改为 `HISTORY_ROUNDS = 5` → 取最近 10 条消息 |
| 5 | `test_message_times_come_from_injected_clock` 第一版断言写错（新建 `FixedClock()` 比较） | 自查发现新实例必然返回起点时间 | 改用注入时钟的秒数递增断言 |

## 5. 手工冒烟记录

```
$ python -m learnflow start s1 cells course
a37b67d8b18e456c93b6c77c08546657

$ python -m learnflow say <sid> 开始
细胞是生命的基本单位。……（讲解全文）

下列哪种细胞没有细胞核？
A. 植物细胞  B. 细菌  C. 动物细胞  D. 真菌细胞
[步骤: practice]

$ python -m learnflow say <sid> B
回答正确。

细胞膜的基本结构是？……
[步骤: practice]

$ python -m learnflow state <sid>
当前步骤: practice / 本步答对: 1 / 待回答: cells-q2 / 出过的题: cells-q1, cells-q2
```

## 6. 已知局限（同步写入 NOTES.md）

- `--llm qwen` 只验证了「能构造、缺 key 会干净报错」，没有真实联网回归（README:82 明确不参与评分）。
- 跨进程并发只测了 2 进程 smoke；更高并发下的 SQLite 写竞争依赖 `busy_timeout`，未做压测。
- `SessionLock` 在 POSIX 上走 `fcntl.flock` 分支，本机是 Windows，未在 Linux CI 上跑过。
