# LearnFlow Lite 开发计划（SDD · Stage 2/3）

## 进度快照

| 版本 | 状态 | 结果 |
| --- | --- | --- |
| V0.0 工程基线 | ✅ 完成 | 4 份文档；`pip install -e ".[dev]"` 通过 |
| V0.1 配置层 | ✅ 完成 | `modes.py`；`tests/test_modes.py` 68 例全绿 |
| V0.2 存储与并发 | ✅ 完成 | `storage.py`；双后端契约 18 例 + 锁 3 例全绿 |
| V0.3 Harness 核心 | ✅ 完成 | `engine.py`；会话/工具/单轮/可靠性/并发 57 例全绿 |
| V0.4 入口与联调 | ✅ 完成 | `cli.py`；CLI 18 例全绿；`python -m learnflow start s1 cells course` 可跑 |
| V0.5 交付收口 | ✅ 完成 | 测试报告、`DESIGN.md`、`NOTES.md`、`WORKLOG.md`、`RUNBOOK.md` |
| V0.6 代码规范化 | ✅ 完成 | `config.py` 收敛全部硬编码参数；四模块补齐中文注释与 Docstring；[08-CORE-FUNCTIONS.md](08-CORE-FUNCTIONS.md)；架构文档同步 |

当前：**162 个测试全绿**，覆盖率 `engine 98% / modes 97% / storage 96% / cli 90%`（总计 91%，含已提供的 `llm.py`）。
**架构与业务逻辑未变**：V0.6 只做「常量提取 + 注释与 Docstring + 文档同步」，未新增/删除任何功能分支。

> 原则：最小可运行闭环优先；每个版本结束时项目必须**可运行、可测试、可回归**。
> 版本划分按「风险从高到低」排序，而不是按文件顺序。

## 阶段与版本

| 版本 | 主题 | 关键产出 | 完成标准（DoD） |
| --- | --- | --- | --- |
| **V0.0** | 工程基线 | `git init` + 四份文档；`pip install -e ".[dev]"` | `python -c "import learnflow"` 通过；`pytest -q` 可执行（示例测试暂红/绿均可，记录基线） |
| **V0.1** | 配置层闭环 | `modes.load_mode` 全量校验 | FR-1.1–1.15 全部通过；`tests/test_modes.py` ≥25 例（含每条非法路径 + 环 + 起点即终点）；`course.json` / `pretest.json` 可加载 |
| **V0.2** | 存储与并发底座 | `storage.py`（Store 协议、SqliteStore、JsonStore、SessionLock） | 换实例续跑（FR-6）、幂等读写（FR-5.1/5.2）、双线程同会话串行（FR-7.1/7.3）、异会话并行（FR-7.4）在**存储层**层面自测通过 |
| **V0.3** | Harness 核心 | `engine.Engine`（会话生命周期 + `_run_turn` + 工具 + `_advance` + 回滚） | FR-2 / FR-3 / FR-4 / FR-5.5 全部通过；`tests/test_engine_*.py`、`tests/test_tools.py`、`tests/test_reliability.py` 全绿 |
| **V0.4** | 入口与联调 | `cli.py` + 端到端脚本 | FR-8.1–8.7 全部通过；4 命令正例 + 7 类错误路径；`python -m learnflow start s1 cells course` 直接可用 |
| **V0.5** | 交付收口 | `DESIGN.md`、`NOTES.md`、测试报告、面试讲稿 | 文档篇幅合规（DESIGN ≤3 页 / NOTES ≤1 页）；`pytest -q` 全绿且覆盖三轮关键路径；提交历史分层可读 |

> V0.2 先于 V0.3 的原因：并发与幂等是本题**最容易推倒重来**的部分。先把「锁 + 原子提交 + 幂等表」做对并用测试钉死，Engine 才能在正确的底座上写；反之先写 Engine 再补并发，几乎必然要重写 `handle_message` 的骨架。

## 任务分解（依赖关系）

```
V0.0 git/文档
  └─ V0.1 modes.py ─────────────┐
  └─ V0.2 storage.py ───────────┼─ V0.3 engine.py ── V0.4 cli.py ── V0.5 交付
       (SessionLock, Store)     │      (TurnState, _advance, _Toolbox, _run_turn)
                                └─ test_modes / test_concurrency 可独立先行
```

| # | 任务 | 依赖 | 交付物 | 完成标准 |
| --- | --- | --- | --- | --- |
| T1 | 配置结构体与校验器 | — | `modes.py`：`_as_str`/`_as_list`/`_check_step`/`_check_graph` | 每类错误有独立可辨的消息；`ModeConfigError` 是 `ValueError` 子类 |
| T2 | 图可达性 | T1 | `_reachable()` / `_can_reach_terminal()` | BFS 前向可达 + 反向可达终点；环配置合法、死路配置非法 |
| T3 | `Store` 协议 + SQLite 实现 | — | `storage.py` | WAL/busy_timeout；turn 原子提交 |
| T4 | JSON 后端 | T3 | `storage.py::JsonStore` | 与 SQLite 行为一致的契约测试（同测试跑两个后端） |
| T5 | `SessionLock` | — | `storage.py` | 线程/进程双测；异会话不阻塞 |
| T6 | 会话生命周期 | T3 | `Engine.start_session/state/history/close` | KeyError 契约；`SessionState` 字段正确 |
| T7 | 工具实现 | T6 | `_Toolbox.explain/ask_question/grade_answer` | FR-4 全量；`asked` 跨步骤累计；选项不含答案 |
| T8 | `_advance` 转移器 | T6 | `Engine._advance` | 第一条满足即生效；`after_tool`/计数两类事件；转移即清零 |
| T9 | `_run_turn` agent loop | T7+T8 | `Engine.handle_message` | `max_tool_rounds` 边界；同批调用步骤重判；回灌完整 |
| T10 | 幂等与回滚 | T9 | `handle_message` 外壳 + `TurnFailed` | 同 ID 只处理一次；失败零副作用，可同 ID 重试 |
| T11 | CLI | T10 | `cli.py` | 错误映射表；退出码；无 traceback |
| T12 | 测试补齐与回归 | T1–T11 | `tests/` | 覆盖矩阵见 `03-TESTING.md`；`pytest -q` 全绿 |
| T13 | 交付文档 | T12 | `DESIGN.md`、`NOTES.md`、`docs/04-TEST-REPORT.md` | 篇幅合规；含「放弃的方案 + 原因」 |

## 每轮迭代的固定动作

1. 改代码前先确认对应需求编号（FR-x.y），改动只覆盖该编号范围；
2. 先写/补测试，再实现（测试即验收标准）；
3. `pytest -q` 全绿才算完成该任务；
4. 一次提交只做一件事，提交信息形如 `feat(modes): 全量静态校验 + 图可达性 (FR-1.2~1.12)`；
5. 若发现需求歧义 → 记入 `NOTES.md`「自行决定的点」，不改需求本身。

## 风险与对策

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| 隐藏测试对「字段缺失」的宽容度与我的严格校验不一致 | FR-1 误报非法 | README:112 的穷举按「类型不符」从严；同时在 `NOTES.md` 明确该决定；校验消息带定位便于排查 |
| 并发测试在 CI 上不稳定 | FR-7 假红 | 用「阻塞式 LLM + 事件」构造确定性时序，不用 `sleep` 猜时间；超时设为 10s 上限但不作为断言依据 |
| 历史窗口「≥5 轮」被误解为「≥5 条」 | FR-3.2 判错 | 明确按「轮」= 一问一答；取最近 10 条 Message，历史不足则全取 |
| `max_tool_rounds` 语义歧义 | FR-3.8/3.9 边界错 | 按「模型调用次数」计（README:147-148「不再调用模型」）；用 `ScriptedLLM.calls` 长度直接断言 |
| 终点步骤继续发消息时工具全被拒 | FR-3.12 | `done` 步骤 `tools=[]` → `tools` 参数为空列表，调用全进 `rejected_tools`，loop 正常结束 |

## 里程碑判定

- **M1（V0.1）**：配置层可独立演示 —— 非法配置当场炸、合法配置（含环）通过。
- **M2（V0.3）**：`Engine` 可只靠 `ScriptedLLM` 跑完「讲解 → 练习 → 复习」全流程并落库，重启续跑不丢状态。
- **M3（V0.4）**：`python -m learnflow start s1 cells course` → `say` 若干轮 → `state`/`history` 全程可跑，`--llm demo` 闭环。
- **M4（V0.5）**：文档齐备、`pytest -q` 全绿、提交历史呈现过程。
