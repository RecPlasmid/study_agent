# 核心函数说明（职责 · 参数 · 返回 · 调用关系）

> 定位：一页看清「谁调谁、每个函数负责什么、出错时抛什么」。适合面试前速览与后续改动前定位。
> 配套：[07-RUNBOOK.md](07-RUNBOOK.md)（怎么跑）、[01-ARCHITECTURE.md](01-ARCHITECTURE.md)（为什么这么设计）。

## 1. 模块级调用关系

```
                    ┌─────────────┐
   命令行用户 ──────►│   cli.py    │  main / build_engine / cmd_*
                    └──────┬──────┘
                           │ 只调 Engine 的 4 个公开方法
                    ┌──────▼──────┐
                    │  engine.py  │  handle_message / start_session / state / history
                    └──┬───┬───┬──┘
          ┌────────────┘   │   └──────────────┐
          ▼                ▼                  ▼
   ┌────────────┐   ┌────────────┐   ┌──────────────┐
   │ modes.py   │   │ storage.py │   │ llm.py(冻结) │
   │ 配置校验   │   │ 读写 + 锁  │   │ 模型客户端   │
   └────────────┘   └────────────┘   └──────────────┘
          │                │
          └────────┬───────┘
                   ▼
            ┌─────────────┐        ┌──────────────┐
            │ models.py   │        │  config.py   │  所有魔法值（被上面四个共享）
            └─────────────┘        └──────────────┘
```

依赖严格单向：`storage` 不反向依赖 `engine`；`config` 与 `models` 不依赖任何业务模块。

## 2. 一次 `say` 经过的函数（按执行顺序）

| # | 函数 | 职责 | 关键点 |
|---|---|---|---|
| 1 | `cli.main` | 解析参数、装配、异常翻译 | 6 类异常映射成"中文提示 + 退出码 1" |
| 2 | `cli.build_engine` | 加载课程/学习方式/模型 | 先查文件存在，再校验配置，最后建模型 |
| 3 | `Engine.handle_message` | 五步骨架 | 锁 → 幂等 → 副本 → 跑一轮 → 提交 |
| 4 | `Storage.find_reply` | 查幂等记录 | 锁外查一次、锁内再查一次 |
| 5 | `SessionLock.__enter__` | 进临界区 | 进程内 Lock → 跨进程文件锁 |
| 6 | `SessionRow.copy` | 造工作副本 | 整轮可靠性支点 |
| 7 | `Engine._run_turn` | 单轮 agent loop | 调模型 → 工具 → 回灌 → 推进 |
| 8 | `Engine._build_messages` | 组装 messages | system + 最近 5 轮 + 当前这句 |
| 9 | `Engine._advance` | 步骤转移 | 唯一转移点，首条命中生效 |
| 10 | `Engine._execute` | 工具分派 | 三个工具都只改副本 |
| 11 | `Storage.commit_turn` | 单事务提交 | 状态 + 2 条消息 + 幂等记录 |
| 12 | `SessionLock.__exit__` | 出临界区 | 逆序释放（先文件锁后线程锁） |

## 3. 核心函数详解（五个最该讲清的）

### 3.1 `Engine.handle_message(session_id, text, client_msg_id=None) -> Reply`

| 项 | 内容 |
|---|---|
| **职责** | 处理学生一句话，返回本轮回复；对外唯一入口 |
| **参数** | `session_id`：会话 ID；`text`：原话；`client_msg_id`：可选幂等键 |
| **返回** | `Reply(text, step, done, executed_tools, rejected_tools)` |
| **异常** | `KeyError`（会话不存在）；`TurnFailed`（模型失败，可用同 ID 重试） |
| **副作用** | 成功后写库（状态 + 2 条消息 + 幂等记录，单事务） |
| **调用** | `_load` → `find_reply`×2 → `SessionLock` → `row.copy()` → `_run_turn` → `commit_turn` |

**为什么这样组织**：三层保护各自独立——锁管"同会话串行"，幂等键管"重复请求"，单事务管"要么全有要么全无"。

### 3.2 `Engine._run_turn(row, text) -> Reply`

| 项 | 内容 |
|---|---|
| **职责** | 跑完一轮 agent loop |
| **参数** | `row`：工作副本（就地修改）；`text`：学生原话 |
| **返回** | `Reply`，`step`/`done` 是**处理完之后**的状态 |
| **异常** | `TurnFailed`（任意一次 `llm.complete` 抛异常） |
| **副作用** | 只改 `row`，**不写库** |
| **终止条件** | ① 模型不再返回 `tool_calls`；② 模型调用次数达 `max_tool_rounds`（此时最后一批工具仍执行） |

**八个可讲点**：工具按配置顺序暴露 / 无工具即退出 / 同批调用逐个重判步骤 / 工具只改副本 / 规则短路 / 转移即清零 / 被拒也要回灌 / 上限边界。

### 3.3 `Engine._advance(mode, row, tool) -> str | None`

| 项 | 内容 |
|---|---|
| **职责** | **唯一**的步骤转移判定：按 `next` 顺序，第一条满足的规则生效 |
| **参数** | `mode`：学习方式；`row`：会话状态（只读）；`tool`：刚执行的工具名 |
| **返回** | 目标步骤名；无规则满足返回 `None`（留在原步骤） |
| **三种条件** | `after_tool`（工具名匹配）/ `correct_count`（≥ 阈值）/ `wrong_count`（≥ 阈值） |

**为什么只此一处**：单一真相源保证"界面显示什么"与"进度怎么算"永远一致；新增学习方式不动它，只有新增**条件类型**才需要改它 + `load_mode` 校验。

### 3.4 `Storage.commit_turn(row, messages, client_msg_id, reply) -> None`

| 项 | 内容 |
|---|---|
| **职责** | 一轮的全部写入，**一个事务** |
| **参数** | `row`：提交后的最终状态；`messages`：本轮两条消息；`client_msg_id`：非空才写幂等表；`reply`：用于回放 |
| **返回** | `None` |
| **原子性** | SQLite：`BEGIN IMMEDIATE` + 三条语句；JSON：整份文件 `_save`（`tmp` + `os.replace`） |
| **不变量** | 三张表要么一起更新，要么都没变——杜绝"状态更新了但历史没写" |

### 3.5 `load_mode(source) -> Mode`

| 项 | 内容 |
|---|---|
| **职责** | 配置加载 + **全量静态校验**（15 项，含图可达性） |
| **参数** | `source`：`dict` 或 JSON 文件路径 |
| **返回** | 不可变的 `Mode`（`steps`/`tools`/`next` 均保持声明顺序） |
| **异常** | `ModeConfigError`（`ValueError` 子类），消息带步骤名/规则序号 |
| **调用** | `_read_source` → `_parse_step`×N（内含 `_parse_tools`/`_parse_rule`）→ `_check_graph` |

**图性质的两步 BFS**：正向从 `start` 标记可达集（查"走不到的步骤"）；反向从所有终点标记可达集（查"走不到终点的步骤"）。允许环，但不允许死路。

## 4. 其它函数速查

| 函数 | 职责 | 返回/异常 |
|---|---|---|
| `Engine.start_session(student_id, lesson_id, mode_name)` | 建会话，从 `Mode.start` 开始 | 会话 ID；`KeyError` 如果课/方式不存在 |
| `Engine.state(session_id)` | 读状态快照 | `SessionState`；`KeyError` |
| `Engine.history(session_id)` | 读对话历史（只含 student/assistant） | `list[Message]`；`KeyError` |
| `Engine._enter_step(mode, row, step)` | 进入新步骤：清零计数、作废待答题、重算 `done` | `None`（就地改 `row`） |
| `Engine._execute(row, mode, lesson, call)` | 工具分派（explain / ask_question / grade_answer） | 回灌给模型的文本 |
| `Engine._ask_question(row, lesson)` | 出下一道未出过的题；全出过从头来 | 题干 + 四个选项（不含答案） |
| `Engine._grade_answer(row, lesson, args)` | 代码判分；无效输入**不改任何状态** | 判分结果文本 |
| `Engine._build_messages(row, mode, lesson, text)` | 组装 system + 历史窗口 + 当前这句 | `list[dict]` |
| `Storage.open_store(db_path)` | 按后缀选后端 | `Store` |
| `Storage.SessionLock(db_path, session_id)` | 会话级临界区（线程 + 进程） | 上下文管理器 |
| `modes.load_modes_dir(path)` | 加载目录下所有 `*.json`，按 `name` 建索引 | `dict[str, Mode]`；重名/空目录抛错 |
| `cli.main(argv)` | CLI 入口 | 退出码（0/1/2） |

## 5. 配置项速查（`learnflow/config.py`）

| 分组 | 常量 | 默认值 | 含义 |
|---|---|---|---|
| 上下文 | `HISTORY_ROUNDS` | `5` | 送模型的最近轮数（实际拼 10 条消息） |
| 单轮 | `DEFAULT_MAX_TOOL_ROUNDS` | `4` | 一轮内最多调用模型几次 |
| 单轮 | `CHOICES` | `("A","B","C","D")` | 合法选项字母 |
| 持久化 | `SQLITE_TIMEOUT_SECONDS` | `5.0` | SQLite 连接超时（秒） |
| 持久化 | `SQLITE_BUSY_TIMEOUT_MS` | `5000` | SQLite 内部锁重试窗口（毫秒） |
| 持久化 | `JSON_BACKEND_SUFFIX` | `".json"` | 用该后缀选 JSON 后端 |
| 持久化 | `JSON_TMP_SUFFIX` | `".tmp"` | 原子替换的临时文件后缀 |
| 锁 | `LOCK_DIR_SUFFIX` | `".locks"` | 锁目录后缀 |
| 锁 | `LOCK_FILE_HASH_LEN` | `16` | 锁文件名取 sha1 前 N 位 |
| 锁 | `LOCK_RETRY_INTERVAL_SECONDS` | `0.01` | Windows 重试间隔 |
| 锁 | `LOCK_BYTE_COUNT` | `1` | 锁定字节数 |
| CLI | `DEFAULT_DB` / `DEFAULT_COURSE` / `DEFAULT_MODES` | `learnflow.db` / `samples/...` | 三个默认路径 |
| CLI | `EXIT_OK` / `EXIT_ERROR` / `EXIT_USAGE` | `0` / `1` / `2` | 退出码约定 |
| CLI | `DOTENV_FILENAME` / `QWEN_KEY_ENV` / `DOTENV_QWEN_KEY` | `.env` / `DASHSCOPE_API_KEY` / `QWEN_API_KEY` | qwen key 兜底读取 |
| Prompt | `SYSTEM_PROMPT_TEMPLATE` | 见文件 | 首轮 system 文案模板 |
| Prompt | `PENDING_QUESTION_SUFFIX` | 见文件 | 有待答题时的追加提示 |
| Prompt | `TOOLS_EMPTY_PLACEHOLDER` | `（无）` | 无工具时的占位文本 |

> **配置的边界**：只收「数值阈值 / 路径与文件名 / 有调优意义的文案模板」。
> 与算法强绑定的局部常量（如错误消息措辞、工具返回句子）仍留在使用处——抽出去只会让逻辑变难读。

## 6. 三层"不变式"（改代码前先确认没破坏）

1. **转移唯一**：只有 `_advance` 决定下一步；任何别的函数都不许改 `row.step`。
2. **写入唯一**：只有 `commit_turn` 落库；`_run_turn` 及其下游一律只改内存副本。
3. **失败原子**：`TurnFailed` 之后数据库与抛出前完全一致（有测试钉住）。
