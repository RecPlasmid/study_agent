# LearnFlow Lite 架构设计与技术选型（SDD · Stage 1）

> 目标：在**纯标准库**约束下，交付一个「配置驱动、确定性、可持久化、并发安全」的学习方式引擎。
> 原则：KISS / YAGNI / DRY / SOLID / 低耦合 / 可扩展 / 可验证。

## 1. 技术选型结论

| 决策点 | 选择 | 放弃的方案 | 理由 |
| --- | --- | --- | --- |
| 运行时框架 | **自研极简 Harness（约 600 行）** | LangChain / Deep Agents 作为运行时依赖 | README:80 要求「包本身只用标准库」。引入框架会把依赖、异步、回调栈带进评分环境，且本题链路是确定性的、不需要 ReAct 自由探索 |
| Harness 设计来源 | **借鉴 Deep Agents 的机制划分**（Loop / State / Backend / Tools / Middleware 分层），不用其代码 | 照搬 `create_deep_agent()` | 抽象值得抄，实现体量不值：本题没有子智能体、沙箱、文件系统、摘要压缩的需求 |
| 持久化 | **SQLite（默认）** + JSON 文件（备选） | 只用 JSON 文件 / 只用内存 + 手写日志 / Redis | 幂等记录 + 历史 + 状态需要**单事务原子提交**，SQLite 直接提供；JSON 备选满足「或 JSON 文件」的措辞，同时验证存储层抽象是否真解耦 |
| 并发控制 | **会话级文件锁 + 进程内 Lock 双层** | ① 全局单锁 ② `BEGIN IMMEDIATE` 事务包住整轮 ③ 乐观锁 + 重试 | ②会把整库写锁持有到模型调用结束（3–10s），直接违反 FR-7.4「不同会话不互等」；③ 无法保证「后到者按序处理」；全局单锁同样违反 FR-7.4 |
| 并发模型 | **同步 API + 线程安全**，无 asyncio | 全异步 Engine | 骨架签名是同步的（`handle_message -> Reply`），测试会直接同步调用。异步只会让调用方多一层 `run_until_complete` |
| 工具执行 | **代码判定 + 代码判分**，模型只决定「调什么」 | 让模型自行判分 / 让模型输出结构化 JSON 再解析 | README:158 明确「由代码判分，不由模型判断」。硬约束交给代码 = 可测 |
| 回滚策略 | **内存态副本 + 成功才落库** | 事务日志 undo / 反向补偿 | 一轮的所有变更（state/history/工具效果）都在内存副本上做，`TurnFailed` 时直接丢弃副本，天然 all-or-nothing，零补偿代码 |
| 配置校验 | **一次性全量静态校验（含图可达性）** | 运行时逐步校验 / 只做 pydantic 式字段校验 | FR-1.11–1.12 是**图性质**，只能静态算；配错了要在 `load_mode` 当场炸，不能等学生用到那步才炸 |

## 2. 分层与目录结构

```
learnflow/
  models.py      已提供（冻结）：数据类
  clock.py       已提供（冻结）：Clock 注入
  llm.py         已提供（冻结）：LLMClient 协议 + Scripted/Demo/Qwen
  config.py      ← 配置层：所有阈值 / 路径 / 文案模板的单一来源
  modes.py       ← 配置层：load_mode + 全量静态校验 + 图可达性
  storage.py     ← 存储/并发层（新增）：Store 协议、SqliteStore、JsonStore、SessionLock
  engine.py      ← Harness 层：会话生命周期 + 单轮 agent loop + 工具调度 + 状态机推进
  cli.py         ← 入口层：argparse、错误映射、输出格式
  __main__.py    已提供：转调 cli.main
tests/           测试（pytest）
docs/            本文档族（SDD 产物）
```

依赖方向严格单向：`cli → engine → {modes, storage, llm, models, clock}`，`storage` 不反向依赖 `engine`。
**业务层（学什么、怎么推进）与 Harness 层（怎么跑一轮、怎么存、怎么锁）解耦**：
- 业务语义全部来自 `Mode`（配置）+ 三个工具的代码实现；
- Harness 不出现任何 "course/lesson/题" 的业务判断，只做「取工具 → 执行 → 判规则 → 换步骤」。

### 2.1 配置管理约定

`config.py` 只收三类东西：**数值阈值 / 路径与文件名 / 有调优意义的文案模板**。

- 为什么单独一个模块：调参时不用在四个业务文件里翻数字；讲解时能一屏说清"有哪些可调参数、默认值是多少"；
- 为什么不把一切都抽出去：与算法强绑定的局部常量（校验错误措辞、工具返回句子）留在使用处，否则读代码要来回跳；
- 签名兼容：`Engine(max_tool_rounds=DEFAULT_MAX_TOOL_ROUNDS)` 的默认值仍为 4，**构造签名与行为完全不变**。

完整清单见 [08-CORE-FUNCTIONS.md](08-CORE-FUNCTIONS.md) 第 5 节。

## 3. 核心抽象

| 抽象 | 载体 | 职责 |
| --- | --- | --- |
| `Mode` / `Step` / `Rule` | `modes.py` | 学习方式的**声明式**描述（纯数据，不可变） |
| 状态机推进器 | `Engine._advance()` | 唯一决定「下一步是什么」的地方：`(mode, row, tool) -> step \| None` |
| 工具执行器 | `Engine._execute()` + `_ask_question` / `_grade_answer` | 三个工具的唯一实现，全部只改**工作副本** |
| 单轮执行器 | `Engine._run_turn()` | agent loop：调模型 → 执行工具 → 回灌 → 再调；到上限停 |
| 工作副本 | `SessionRow.copy()`（`storage.py`） | 一轮的可变状态，结束时整体提交或整体丢弃 |
| `Store` | `storage.py` | 会话/历史/幂等记录的原子读写（`SqliteStore` / `JsonStore`） |
| `SessionLock` | `storage.py` | 同一会话串行化（跨进程 + 跨线程），不同会话互不影响 |
| 配置 | `config.py` | 所有阈值 / 路径 / 文案模板的单一来源 |

> 各函数的职责、参数、返回与调用关系见 [08-CORE-FUNCTIONS.md](08-CORE-FUNCTIONS.md)。

## 4. 单轮执行链路（含 Harness 映射）

```
handle_message(session_id, text, client_msg_id)
  │
  ├─ 1. 取会话锁（进程内 Lock → 跨进程文件锁，按 session_id 分片）
  ├─ 2. 幂等前置检查：client_msg_id 已存 → 直接反序列化返回原 Reply（不调模型/不记历史）
  ├─ 3. 载入持久态 snapshot = store.load_session(sid) → 构造工作副本 TurnState
  ├─ 4. _run_turn()：
  │      messages = [system(角色+当前步骤+可用工具+待答题)] + 历史窗口(最近≥5轮) + [user: text]
  │      rounds = 0
  │      loop:
  │        rounds += 1
  │        tools = [TOOL_SPECS[t] for t in step.tools]          # 按配置顺序
  │        resp = llm.complete(messages, tools)                 # ★ 唯一外部不确定性来源
  │        messages.append(assistant(resp))
  │        last_text = resp.text
  │        if not resp.tool_calls: break
  │        for call in resp.tool_calls:                        # 同批内**逐调用**重新判定步骤
  │            if call.name not in step.tools: → rejected_tools, tool_msg=「不可用」
  │            else:
  │                result = execute(call)                      # 改工作副本
  │                executed_tools += call.name                 # 不论有无实际效果
  │                nxt = _advance(step, event)                 # 第一条满足的规则
  │                if nxt: step = nxt; correct=wrong=0; pending=None
  │            messages.append(tool(tool_call_id=call.id, content=result))
  │        if rounds >= max_tool_rounds: break                  # 最后一批工具已执行，不再调模型
  ├─ 5. 提交：一个事务内写 state + 两条 Message（student, assistant）+ 幂等记录(Reply)
  ├─ 6. 返回 Reply(text=last_text, step, done, executed_tools, rejected_tools)
  │   └─ 任一步抛异常 → 丢弃工作副本，不写库，抛 TurnFailed
  └─ 7. 释放锁（finally）
```

关键点：
- **锁内不碰数据库长事务**：只有第 3、5 步短事务，模型调用期间数据库无锁 → 其他会话可并行读写（FR-7.4）。
- **同批工具调用的步骤判定**：`step` 在 for 循环里被 `_advance` 改写，后面的调用自然按新步骤判（FR-3.3）。
- **回灌完整性**：`for` 里对**每个** call 都 append 一条 `role="tool"`（含被拒绝的），满足 `llm.py`:11-12 的硬规则（FR-3.7）。
- **计数作用域**：`correct/wrong` 在进入新步骤时清零，是 `TurnState` 的字段而非会话全局（FR-2.5）。

## 5. 状态模型

### 5.1 会话状态（持久）

```python
class _SessionRow:   # 与 SessionState 一一对应
    session_id: str      # uuid4 hex
    student_id: str
    lesson_id: str
    mode: str
    step: str
    done: bool
    correct_count: int
    wrong_count: int
    pending_question: str | None    # Question.id
    asked: list[str]                # 出题历史，按顺序，可重复，跨步骤累计
    created_at / updated_at: str    # ISO8601（来自 clock）
```

### 5.2 存储 schema（SQLite）

```sql
CREATE TABLE sessions(
  session_id TEXT PRIMARY KEY, student_id TEXT, lesson_id TEXT, mode TEXT,
  step TEXT, done INTEGER, correct_count INTEGER, wrong_count INTEGER,
  pending_question TEXT, asked TEXT,            -- JSON 数组
  created_at TEXT, updated_at TEXT);

CREATE TABLE messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,         -- 全局单调 → 同会话顺序天然正确
  session_id TEXT NOT NULL, role TEXT, text TEXT, at TEXT);
CREATE INDEX idx_msg_sid ON messages(session_id, id);

CREATE TABLE turns(                              -- 幂等记录
  session_id TEXT NOT NULL, client_msg_id TEXT NOT NULL,
  reply TEXT,                                    -- Reply 的 JSON
  PRIMARY KEY(session_id, client_msg_id));
```

- 打开数据库即 `PRAGMA journal_mode=WAL`、`PRAGMA busy_timeout=5000`、`PRAGMA synchronous=NORMAL`。
- 一个 turn 的写入 = `BEGIN IMMEDIATE` → `sessions UPDATE` + `messages INSERT×2` + `turns INSERT` → `COMMIT`。
- JSON 后端：内存 dict 全量载入 + `os.replace` 原子落盘，其余语义逐项对齐，用于验证 `Store` 抽象的诚实性。

### 5.3 状态流转（示例：course 模式）

```
start_session → explain
   explain  --[explain 执行成功]--> practice        (correct=0, wrong=0, pending=None)
   practice --[correct_count>=2]--> review          (清零)
   review   --[correct_count>=1]--> done            (清零，done=True)
   done     --(无 next，会话仍可继续发消息；无工具可用→全部 rejected)
pretest 模式：
   pretest --[wrong_count>=1]--> explain --[explain]--> practice --[correct_count>=2]--> done
   pretest --[correct_count>=2]--> done            (规则按声明顺序，先判 wrong 再判 correct)
```

## 6. 并发设计（本项目的技术核心）

四层保护，逐层对应验收点：

1. **会话级互斥**：`SessionLock(db_path, session_id)`
   - 进程内：`threading.Lock`，注册表 `{(abs_db_path, sid): Lock}` + 全局元锁；
   - 跨进程：锁文件 `<db>.locks/<sha1(sid)[:16]>.lock`，Windows `msvcrt.locking(LK_LOCK)` / POSIX `fcntl.flock(LOCK_EX)`；阻塞等待（FR-7.1「后到者等」，不超时、不报错）。
   - → 保证 FR-7.1 / FR-7.3（历史不交错）。
2. **幂等双重检查**（Check-Lock-Check）：锁外查一次（快路径，不排队）→ 抢锁 → 锁内再查一次（防并发同 ID，FR-5.3）。
3. **单事务提交 + `busy_timeout`**：写入原子，`sessions`/`messages`/`turns` 一致，进度不丢（FR-7.2）。
4. **锁粒度 = 会话**：不同会话的锁文件不同、数据库事务极短 → 互不等待（FR-7.4）。

不放在进程内存里的东西（对应题目一「多进程/多机」的追问）：会话进度、历史、幂等记录、题池游标（`asked`）全部在 `db_path`；进程内只有**锁对象**与配置对象（只读、可重建）。

## 7. 错误模型

| 异常 | 触发 | 处理 |
| --- | --- | --- |
| `ModeConfigError(ValueError)` | 配置任一条 FR-1.2–1.12 不满足 | `load_mode` 当场抛出，消息带定位（哪个步骤/哪条规则） |
| `KeyError` | 会话 / 课程 / 学习方式不存在 | 原样向上抛（骨架契约） |
| `TurnFailed` | `llm.complete` 抛任何异常 | 丢弃工作副本，不写库，`raise TurnFailed(...) from e` |
| `ValueError` | `max_tool_rounds < 1` | 构造时抛出 |
| CLI 层 | 以上全部 + 文件 IO + 缺 key | 捕获 → `stderr` 中文提示 → 退出码 1/2，**不打印 traceback** |

## 8. 可扩展点（预留，不实现）

- `LLMClient` 协议 → 换模型零改动（已有 Demo/Scripted/Qwen 三实现印证）。
- `Store` 协议 → 换 Postgres/Redis 只加一个类。
- `Mode` 是纯数据 → 新增学习方式 = 加一个 JSON，不改代码（FR-1 的全部校验即「自定义方式的合法性闸门」）。
- `_advance()` 是唯一转移点 → 未来加条件类型（如 `elapsed_seconds`）只改这一处 + 校验一处。

## 9. 不做清单（YAGNI 显式化）

多 Agent 编排、SubAgent 调度、RAG/向量库、MCP 工具、沙箱执行、摘要压缩中间件、Web/API 层、鉴权、部署与监控。Deep Agents 中上述机制在本项目**无业务需求驱动**，引入即为过度工程。

## 10. Deep Agents Harness 调研与最小化借鉴

调研对象：本机 conda `agent_study` 环境里的 `deepagents 0.7.32` + `langchain 1.4.7`（只读源码，不引入依赖）。

关键发现：`deepagents` 自身**不含主循环**，`create_deep_agent()` 只做中间件装配，真正的「模型 → 工具 → 回灌 → 再调用」在 `langchain.agents.factory.create_agent`（LangGraph `StateGraph`）里。所以「Harness 架构」是三层叠加：deepagents 装配层 + langchain 循环层 + langgraph 执行层。

### 抄了什么（4 件，均已落地）

| 借鉴点 | 落位 | 说明 |
| --- | --- | --- |
| 循环骨架：`messages` 列表 + 轮次预算 + 「无 tool_calls 即退出」 | `Engine._run_turn` | 整套机制的实质只有二十来行，价值在骨架本身 |
| 单字段跳转 `jump_to ∈ {model, tools, end}` | `SessionRow.step` + `_advance()` | 我们的「跳转」就是配置里的 `next` → 下一步骤 |
| 工具失败降级为 `status="error"` 的 ToolMessage，循环继续 | `_run_turn` 里被拒绝/无效调用一律回灌 `role="tool"` | 绝不让一次工具拒绝炸掉整轮 |
| `tool_call.id` 当对账锚点 | `messages` 里 `tool_call_id` 一一对应（有测试钉住） | 我们更进一步：`(session_id, client_msg_id)` 做数据库主键级幂等 |

### 明确不抄（5 件）

| 不抄 | 原因 |
| --- | --- |
| LangGraph（channel / superstep / checkpointer / `Send` / `Command`） | 我们的步骤是配置给定的有限图，一个 `while` + `dict` 更清晰、更好测 |
| 洋葱式 `wrap_*` 中间件 + 按名替换 + profile 排除 | 只有一份产品，没有「一套 SDK 服务多种模型/多客户」的需求 |
| Backend 抽象五件套（Filesystem/Store/Composite/Sandbox/Hub）+ 12 个 Result 类 + 全 async 镜像 | 只有一种存储；真要「挂载」就在 DAO 加一列 |
| Skills / SubAgent / Memory 注入 / PromptCaching / BlobOffload / MessageEviction | 全是给「无限上下文 + 长跑 coding agent」的；单轮 token 可控 |
| `recursion_limit = 9999` | 那是绕 LangGraph 默认上限的 hack。我们反过来：显式 `max_tool_rounds`，宁早停不空转 |

### 一句话映射

> `handle_message` = `persist( loop( 取当前步骤工具 → model → 逐个执行并回灌 → 判规则推进 ) )`，
> 外面套一层 `SessionLock` + 幂等检查 + 单事务提交。

其中真正值得从 Deep Agents 带走的只有四个零件：**消息按 id 对账**、**单字段跳转**、**工具失败降级为消息**、**判分不过就打回重跑**（其 `RubricMiddleware` 的形状）。其余都是框架税。
