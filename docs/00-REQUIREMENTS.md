# LearnFlow Lite 需求规格（SDD · Stage 2）

> 来源：`README.md`（原始题目，唯一权威）。本文只做**拆解与编号**，不新增需求。
> 冲突时以 `README.md` 原文为准；本文的每一条都能回溯到 README 的行号。

## 0. 项目定位

实现「学习方式引擎」的最小内核（题目二）：**按配置驱动一节课的学习**。学生发一句话 → 引擎调模型 → 执行模型请求的工具 → 按配置规则推进步骤 → 状态持久化。

- 不做：拆课、出题、登录鉴权、加密、前端、部署、监控（README:12）
- 不用：多 Agent、RAG、MCP、沙箱、分布式、复杂记忆（任务书要求，且 README 无此需求）

## 1. 硬约束（不可协商）

| ID | 约束 | 来源 |
| --- | --- | --- |
| C1 | Python 3.11+，**包本身只用标准库** | README:80 |
| C2 | 不修改已提供文件、函数签名、类名、模块路径（`models.py` / `clock.py` / `llm.py`） | README:81 |
| C3 | 可新增模块与辅助函数；`Mode`/`Step`/`Rule` 字段可自定义（外部只经 `load_mode` 与 `Engine` 使用） | README:81、`modes.py` docstring |
| C4 | 测试用 pytest；**单元测试不得调用真实模型** | README:80,82 |
| C5 | `pip install -e ".[dev]"` 后 `python -m learnflow start s1 cells course` 必须直接可跑 | README:198 |
| C6 | `--llm qwen` 只需能跑通，不参与评分 | README:82 |

## 2. 功能需求

### FR-1 学习方式配置加载与校验（`modes.load_mode`）— **P0**

`load_mode(source: dict | str | Path) -> Mode`，非法配置一律抛 `ModeConfigError`（`ValueError` 子类）。

配置语法（README:88-107）：

```json
{"name":"course","start":"explain",
 "steps":{"explain":{"tools":["explain"],"next":[{"when":{"after_tool":"explain"},"to":"practice"}]},
          "done":{"tools":[],"next":[]}}}
```

验收点（逐条可测）：

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-1.1 | `source` 可为 dict，也可为 JSON 文件路径（`str`/`Path`） | README:84-86 |
| FR-1.2 | 文件不存在 / 读失败 / JSON 解析失败 → `ModeConfigError` | README:111 |
| FR-1.3 | `name` 必须非空字符串；`start` 必须字符串；`steps` 必须非空对象 | README:112 |
| FR-1.4 | 每个步骤必须是对象；`tools` 必须是字符串列表（可空）；`next` 必须是列表（可空） | README:112 |
| FR-1.5 | 每条 `next` 规则必须含 `when` 对象与 `to` 字符串 | README:112 |
| FR-1.6 | `start` 指向的步骤必须存在；每条规则的 `to` 必须存在 | README:113 |
| FR-1.7 | 工具只能是 `explain` / `ask_question` / `grade_answer`；同一步不可重复 | README:101,114 |
| FR-1.8 | `when` 条件只能是 `after_tool` / `correct_count` / `wrong_count`；**且恰好一个条件** | README:102-105,114-115 |
| FR-1.9 | `after_tool` 的工具必须在该步 `tools` 里 | README:116 |
| FR-1.10 | 计数条件必须是**正整数**（`true`/`false` 不算，`0` 不算），且该步必须含 `grade_answer` | README:117 |
| FR-1.11 | 从 `start` 走不到的步骤 → 非法 | README:118 |
| FR-1.12 | 走不到任何终点的步骤 → 非法（允许环，但必须可达终点） | README:106,119 |
| FR-1.13 | `next` 为空的步骤是终点；`start` 本身可以是终点 | README:106 |
| FR-1.14 | 未列出的字段一律忽略 | README:107 |
| FR-1.15 | 步骤声明**顺序**必须被保留（`tools` 顺序影响 `llm.tools`、`next` 顺序影响规则判定） | README:139,145 |

### FR-2 会话生命周期（`Engine` 会话接口）— **P0**

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-2.1 | `Engine(db_path, course, modes, llm, clock, max_tool_rounds=4)`；`max_tool_rounds < 1` → `ValueError` | README:124-127 |
| FR-2.2 | `start_session(student_id, lesson_id, mode_name) -> str`，从 `start` 步骤开始；课程或学习方式不存在 → `KeyError` | README:131 |
| FR-2.3 | `state(session_id) -> SessionState`，不存在 → `KeyError` | README:132 |
| FR-2.4 | `history(session_id) -> list[Message]`，不存在 → `KeyError` | README:132 |
| FR-2.5 | `correct_count` / `wrong_count` 是**当前步骤内**计数；`asked` 是本会话按顺序出过的题（可重复）；`pending_question` 是待答 `Question.id` | README:133 |
| FR-2.6 | 历史每条 `Message.at` 取自注入的 `clock`：学生话取**开始处理**时间，回复取**处理完**时间 | README:134 |
| FR-2.7 | 同一 `db_path` 新建 `Engine` 能接着用（含 `client_msg_id` 记录） | README:170 |
| FR-2.8 | 提供 `close()` 释放资源 | 骨架签名 |

### FR-3 单轮消息处理（`handle_message`）— **P0**

签名：`handle_message(session_id, text, client_msg_id=None) -> Reply`；会话不存在 → `KeyError`。

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-3.1 | 首轮 `llm.complete(messages, tools)`：`tools` **只放当前步骤的工具**，按配置声明顺序，条目取自 `TOOL_SPECS` | README:139 |
| FR-3.2 | `messages` 按 `llm.py` 文档格式组织，必须含学生这句话，并含**至少最近 5 轮**历史 | README:140 |
| FR-3.3 | 工具可用性以**处理该调用那一刻的当前步骤**判定（同批调用中前一个已使步骤变化时，后一个按新步骤判） | README:142 |
| FR-3.4 | 不可用工具不执行，名字记入 `Reply.rejected_tools` | README:143 |
| FR-3.5 | 可用工具执行，名字记入 `Reply.executed_tools`（**不论是否产生实际效果**） | README:144 |
| FR-3.6 | 每执行一个工具后按当前步骤 `next` 顺序检查，**第一条满足的规则生效**；进入新步骤时 `correct_count`/`wrong_count` 清零、待答题清空 | README:145 |
| FR-3.7 | **每个**工具调用（含被拒绝的）都要有一条 `role="tool"` 消息以相同 `tool_call_id` 回灌模型 | README:146,`llm.py`:11-12 |
| FR-3.8 | 回灌后再调模型，`tools` 用**当前步骤**的；直到无工具调用或模型调用次数达 `max_tool_rounds` | README:147 |
| FR-3.9 | 达上限时，最后一次返回里的工具调用**照常执行**，但不再调模型 | README:148 |
| FR-3.10 | `Reply.text` = 模型最后一次返回的文字，可为空字符串；`Reply.step` = 处理完后的步骤；终点步骤 `done=True` | README:149-150 |
| FR-3.11 | 学生话与 `Reply.text` 按顺序记入历史 | README:150 |
| FR-3.12 | 终点步骤的会话仍可继续发消息，照常处理 | README:150 |

### FR-4 三个工具的语义（由代码保证，模型不判分）— **P0**

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-4.1 | `explain` 结果 = 该节课 `content` | README:154 |
| FR-4.2 | `ask_question` 按课程顺序出下一道**本会话未出过**的题；全出过则从第一题重来（`asked` 跨步骤累计） | README:155 |
| FR-4.3 | `ask_question` 使该题成为待答题，**替换**之前未答的题；结果含题干与四个选项，**不含正确答案** | README:155-157 |
| FR-4.4 | `grade_answer(choice)` 由代码判分：`choice` 为 A–D，不区分大小写、忽略首尾空白 | README:158 |
| FR-4.5 | 无待答题 → 无任何效果 | README:159 |
| FR-4.6 | 选项无效（缺 `choice` / 非字符串 / 不在 A–D）→ 无效果，待答题**保留** | README:160 |
| FR-4.7 | 有效作答 → 累计答对或答错一次，待答题清空 | README:161 |

### FR-5 可靠性与幂等 — **P0**

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-5.1 | 同一 `client_msg_id` 重复发送 → 直接返回第一次的 `Reply`，**不再调模型、不重复记历史** | README:165 |
| FR-5.2 | `client_msg_id` 只在**同一会话内**有效 | README:166 |
| FR-5.3 | 两次请求**同时**到达也只处理一次 | README:167 |
| FR-5.4 | 失败的那句不算发送过，可用同一 ID 重试 | README:168 |
| FR-5.5 | 模型抛异常 → 抛 `TurnFailed`；这句话的**所有**效果不保存：状态与历史原样，工具已产生的效果撤销（all-or-nothing） | README:169 |

### FR-6 持久化 — **P0**

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-6.1 | 状态存 `db_path`（SQLite 或 JSON 文件） | README:170 |
| FR-6.2 | 持久化范围：会话状态、历史消息、`client_msg_id` 幂等记录 | README:170 |
| FR-6.3 | 同路径新建 `Engine` 可继续（跨进程、跨启动） | README:170 |

### FR-7 并发 — **P0**

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-7.1 | 两进程/两线程（各用自己 `Engine`）同时处理**同一会话**：两句话都要处理，后到者等前一句完成，**不报错** | README:171-173 |
| FR-7.2 | 进度不丢（无丢失更新） | README:173 |
| FR-7.3 | 历史中每句学生话后**紧跟它自己的回复**（不留交错） | README:174 |
| FR-7.4 | **不同会话**之间不互相等待：一个会话等模型时，别的会话照常处理 | README:175 |

### FR-8 命令行（`python -m learnflow`）— **P0**

| 编号 | 要求 | 来源 |
| --- | --- | --- |
| FR-8.1 | `python -m learnflow [--db PATH] [--course FILE] [--modes DIR] [--llm demo\|qwen] <命令>` | README:180 |
| FR-8.2 | 默认 `--db learnflow.db`、`--course samples/cell_biology.json`、`--modes samples/modes`、`--llm demo` | README:183 |
| FR-8.3 | `--modes` 目录下每个 `*.json` 是一种学习方式 | README:183 |
| FR-8.4 | `start STUDENT LESSON_ID MODE` → 单独一行输出会话 ID | README:185 |
| FR-8.5 | `say SESSION_ID TEXT` → 输出回复与当前步骤名 | README:186 |
| FR-8.6 | `state SESSION_ID` / `history SESSION_ID` | README:187-188 |
| FR-8.7 | 文件不存在、会话/课程/学习方式不存在、模型失败、qwen 缺 key → **stderr 清楚提示 + 非零退出码 + 不打印 traceback** | README:190 |

## 3. 非功能需求

| ID | 要求 | 验证方式 |
| --- | --- | --- |
| NFR-1 | 核心链路纯标准库：`import learnflow` 不引入第三方包 | `grep` 依赖 + 干净环境导入测试 |
| NFR-2 | 确定性：同输入（同 clock / 同 ScriptedLLM）产生同输出；不依赖系统时间与随机 | 单元测试断言具体值 |
| NFR-3 | 业务层（步骤/工具/转移/判分）与 Harness 层（循环/工具调度/状态/持久化）解耦 | 模块职责审查 |
| NFR-4 | 可回归：`pytest` 一条命令跑完全部测试，均在秒级 | `pytest -q` |
| NFR-5 | 错误可解释：CLI 所有失败路径都有中文可读提示 | 手工 + 测试 |

## 4. 优先级划分

- **P0（必须，MVP 边界）**：FR-1 ~ FR-8 全部。题目一/题目二的核心即在此。
- **P1（增强，仅在核心全绿后评估）**：无新增业务能力，只做可测性/可观测性增强（如 `Reply` 之外的调试快照、CLI `--verbose`、`store` 抽象的多后端一致性测试）。
- **P2（明确不做）**：多 Agent 编排、RAG/向量检索、MCP、沙箱执行、分布式存储、跨会话记忆、权限体系、Web/API 层。（README 明确排除或本任务禁止）

## 5. 验收矩阵（需求 → 模块 → 测试）

| 需求 | 实现位置 | 测试文件 | 完成判据 |
| --- | --- | --- | --- |
| FR-1 全量 | `learnflow/modes.py` | `tests/test_modes.py` | 每条非法情形一个用例（≥20 例），合法配置（含环、起点即终点）通过 |
| FR-2 全量 | `learnflow/engine.py` | `tests/test_engine_session.py` | 会话 CRUD、KeyError、计数作用域、`asked` 语义、`at` 时间来源 |
| FR-3.1–3.2 | `learnflow/engine.py` | `tests/test_engine_turn.py` | 断言 `llm.calls` 里的 tools 顺序与 messages 结构（含 ≥5 轮历史） |
| FR-3.3–3.9 | `learnflow/engine.py` | `tests/test_engine_tools.py` | 同批调用中步骤切换后的判定、拒绝/执行记录、`max_tool_rounds` 边界 |
| FR-4 全量 | `learnflow/engine.py` | `tests/test_tools.py` | 出题顺序、题池循环、选项不含答案、判分大小写/空白/无效值 |
| FR-5 全量 | `learnflow/engine.py` + `storage.py` | `tests/test_reliability.py` | 幂等、并发同 ID、`TurnFailed` 回滚（状态+历史+工具效果） |
| FR-6 全量 | `learnflow/storage.py` | `tests/test_persistence.py` | 换 `Engine` 实例续跑、重启后 `client_msg_id` 仍生效 |
| FR-7 全量 | `learnflow/storage.py` | `tests/test_concurrency.py` | 多线程/多进程同会话不丢进度、不交错；异会话不互等（用阻塞式 LLM 断言） |
| FR-8 全量 | `learnflow/cli.py` | `tests/test_cli.py` | 4 个命令正例 + 7 类错误路径的 stderr 与非零码 |

## 6. README 未写明、需自行决定并写入 NOTES.md 的点

1. `tools` / `next` 字段**缺失**时：按「类型不符」处理（抛 `ModeConfigError`），而非默认空列表。
2. `max_tool_rounds` 计数单位：按**模型调用次数**计（README:147-148「总调用次数」+「不再调用模型」）。
3. 同批多个工具调用中「被拒绝」的调用是否也触发规则检查：**否**（README:145 只对「每执行一个工具」检查）。
4. `ask_question` 的「本会话未出过」以 `asked` 为准；步骤切换**不清空** `asked`（README:155「计数跨步骤累计」）。
5. 历史窗口：取最近 5 轮（10 条）之外的裁剪策略为「按轮对齐截断」，system 提示常驻。
6. `client_msg_id` 幂等记录的保留策略：与 `db_path` 同生命周期，不设 TTL。
