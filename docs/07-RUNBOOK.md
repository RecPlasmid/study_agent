# 运行手册：跑起来、看结构、看清一次 LLM 调用的全过程

> 面向：第一次拿到这个仓库的人 / 面试时现场演示 / 现场改代码前的定位。
> 配套文档：[WORKLOG.md](../WORKLOG.md)（我做了什么）、[DESIGN.md](../DESIGN.md)（题目一）、[docs/01-ARCHITECTURE.md](01-ARCHITECTURE.md)（架构取舍）。

---

## 1. 五分钟跑起来

### 1.1 环境

```
conda activate agent_study          # Python 3.12
cd learnflow-lite
pip install -e ".[dev]"             # 只装 pytest / pytest-cov，运行时零第三方依赖
```

### 1.2 最小验证（三条命令）

```bash
python -m learnflow start s1 cells course
# 输出一行会话 ID，例如：a37b67d8b18e456c93b6c77c08546657

python -m learnflow say <SESSION_ID> 开始
# 细胞是生命的基本单位。……（讲解全文）
# 下列哪种细胞没有细胞核？
# A. 植物细胞
# B. 细菌
# C. 动物细胞
# D. 真菌细胞
# [步骤: practice]

python -m learnflow say <SESSION_ID> B
# 回答正确。
# 细胞膜的基本结构是？……
# [步骤: practice]
```

### 1.3 四条命令与默认值

```
python -m learnflow [--db PATH] [--course FILE] [--modes DIR] [--llm demo|qwen] <命令>
```

| 命令 | 作用 | 输出 |
| --- | --- | --- |
| `start STUDENT LESSON_ID MODE` | 新建会话 | 会话 ID（单独一行） |
| `say SESSION_ID TEXT...` | 处理一句话 | 回复正文 + `[步骤: xxx]` |
| `state SESSION_ID` | 看会话状态 | 步骤 / 本步对错 / 待答题 / 出过的题 |
| `history SESSION_ID` | 看对话历史 | 每条带时间戳与角色 |

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--db` | `learnflow.db` | SQLite 或 `.json`（按后缀选后端） |
| `--course` | `samples/cell_biology.json` | 一门两节课，每节 4 题 |
| `--modes` | `samples/modes` | 目录下每个 `*.json` 是一种学习方式 |
| `--llm` | `demo` | `demo` 离线假模型；`qwen` 需 `DASHSCOPE_API_KEY`（也会读项目根 `.env` 的 `QWEN_API_KEY`） |

### 1.4 测试

```bash
pytest -q                                    # 162 passed
pytest -q --cov=learnflow --cov-report=term  # 总 91%
```

当前各项：`engine 98% / modes 97% / storage 96% / cli 90% / models 100%`（`llm.py` 的 Qwen 分支按要求不联网测）。

### 1.5 常用排错

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `学习方式配置不合法：…` | `--modes` 下某个 json 违反校验 | 报错信息带步骤名/规则序号，直接定位 |
| `找不到 'xxx'` | lesson_id / 学习方式名 / 会话 ID 打错 | 用 `state` 或看 `samples/modes` 文件名 |
| 改了 `samples/*.json` 但没生效 | 同一 `db_path` 里会话已绑定旧配置 | 换 `--db` 或删掉 `learnflow.db*` |
| 进程被杀后重跑报 `database is locked` | 有残留进程持有 WAL 锁 | 确认无其他 `python -m learnflow` 在跑；`.locks/` 目录可安全删除 |

---

## 2. 项目结构：谁负责什么

```
learnflow/
├── models.py      冻结  数据类：Course/Lesson/Question/ToolCall/LLMResponse/Reply/SessionState/Message
├── clock.py       冻结  Clock 协议 + SystemClock（时间从外部注入，测试可完全确定）
├── llm.py         冻结  LLMClient 协议 + TOOL_SPECS + ScriptedLLM / DemoLLM / QwenLLM
├── modes.py       实现  学习方式即状态机：load_mode 全量静态校验 + 图可达性
├── storage.py     实现  Store 协议 + SqliteStore / JsonStore + SessionLock（会话级跨进程锁）
├── engine.py      实现  Harness：会话生命周期 + 单轮 agent loop + 工具调度 + 状态推进
└── cli.py         实现  四命令 + 错误映射（stderr + 非零退出码，无 traceback）
samples/                  课程数据与两种学习方式（course / pretest）
tests/                    162 例；support.py 放测试小工具，conftest.py 放夹具
docs/                     00 需求 → 01 架构 → 02 计划 → 03 测试计划 → 04 报告 → 06 记忆设计
DESIGN.md / NOTES.md      题目一设计 / 题目二自述
```

依赖方向严格单向，`storage` 不反向依赖 `engine`：

```
cli ──► engine ──► modes
              ├──► storage ──► models
              ├──► llm
              └──► clock
```

**分层原则**：`engine` 是纯调度器，代码里没有任何 `if mode == "course"` 之类的业务分支；所有"学什么、怎么推进"来自 `Mode` 配置 + 三个工具的代码实现。

---

## 3. 一次 LLM 调用的真实链路

以 `python -m learnflow say <sid> 开始` 为例，从命令行到落库的完整路径：

```
cli.main
 └─ build_engine: Course.load + load_modes_dir + DemoLLM/QwenLLM + Engine(...)
 └─ cmd_say → engine.handle_message(sid, "开始")            ← 从这里进入核心
      │
      ├─①  _load(sid)                                     会话不存在 → KeyError
      ├─②  store.find_reply(sid, client_msg_id)           快路径幂等（不进锁，不必排队）
      │
      ├─③  with SessionLock(db_path, sid):                ← 进入临界区
      │     ├─ ④  find_reply 再查一次                     并发同 ID 只处理一次
      │     ├─ ⑤  row = _load(sid).copy()                 拿的是工作副本，不是活的持久态
      │     ├─ ⑥  started = clock.now()                   学生这句话的时间戳
      │     │
      │     ├─⑦  _run_turn(row, "开始")  ────────────────────────────────┐
      │     │      ├─ mode = modes[row.mode]；lesson = course.lesson(...)  │
      │     │      ├─ messages = _build_messages(...)                     │
      │     │      │    ├─ system：课程标题 / 学习方式 / 当前步骤 /          │
      │     │      │    │          这一步可用的工具 / 当前待答题号           │
      │     │      │    ├─ 历史窗口：store.read_history(sid)[-10:]（最近 5 轮）│
      │     │      │    └─ 当前这句话 {"role":"user","content":"开始"}      │
      │     │      │                                                      │
      │     │      └─ while True:                                         │
      │     │           rounds += 1                                       │
      │     │           tools = [TOOL_SPECS[n] for n in step.tools]  ①按配置顺序│
      │     │           response = llm.complete(messages, tools)  ★★★ 唯一真实模型调用（3–10s）│
      │     │           last_text = response.text                         │
      │     │           messages.append(assistant 消息，含 tool_calls)      │
      │     │           if not response.tool_calls: break   ← 终止条件①    │
      │     │           for call in tool_calls:                            │
      │     │               current = _step(mode, row)  ②逐个重取当前步骤   │
      │     │               if call.name in current.tools:                 │
      │     │                   result = _execute(...)  ③改工作副本       │
      │     │                   executed += call.name                     │
      │     │                   target = _advance(...)  ④第一条满足的规则  │
      │     │                   if target: _enter_step(...) ⑤计数清零+待答作废│
      │     │               else:                                          │
      │     │                   result = "工具不可用…"；rejected += name     │
      │     │               messages.append(tool 消息，携带同一 tool_call_id)│
      │     │           if rounds >= max_tool_rounds: break  ← 终止条件②   │
      │     │      └─ 返回 Reply(text=last_text, step, done, executed, rejected)│
      │     │                                                              │
      │     ├─⑧  finished = clock.now()                    回复的时间戳     │
      │     ├─⑨  store.commit_turn(row, [student@started, assistant@finished],│
      │     │                     client_msg_id, reply)   ← 单事务原子提交  │
      │     └─⑩  退出 SessionLock（释放文件锁）                              │
      └─⑪  return reply
```

### 3.1 关键点逐条说明

**① 工具列表**：只放当前步骤的工具，**按配置声明顺序**（`samples/modes/course.json` 里 `["ask_question","grade_answer"]` 就是这个顺序）。顺序影响模型选择偏好，所以是有意保留的。

**② 逐个重取步骤**：模型一次可能返回多个 tool_call。前一个调用可能已经让步骤变化（比如 `explain` 完成后从 `explain` 跳到 `practice`），后一个调用必须按**新步骤**判定是否可用。这是最容易写错的地方，有专门测试。

**③ 执行 = 改工作副本**：`explain` 取 `lesson.content`，`ask_question` 按 `asked` 游标出题并设 `pending_question`，`grade_answer` 由代码比对 `question.answer`。三者都只改 `row`（内存副本），不碰数据库。

**④ 转移判定**：按 `next` 顺序检查，`after_tool` 匹配本次工具名、`correct_count`/`wrong_count` 匹配本步计数，**第一条满足的生效**，其余不看。

**⑤ 进入新步骤**：`correct_count/wrong_count` 清零、`pending_question` 置空、`done` 按是否终点重算。`asked`（题池游标）**不清零**——题目要求"计数跨步骤累计"。

**⑥ 回灌完整性**：**每一个** tool_call（含被拒绝的）都必须回灌一条 `role="tool"` 且 `tool_call_id` 相同的消息（`llm.py` 里的硬规则），否则真实模型会报错。

**★ 唯一外部不确定性**：整个链路里只有 `llm.complete` 会失败、会慢、会有副作用（花钱）。所以它被刻意夹在"工作副本已就绪"和"尚未提交"之间——失败就整轮丢弃。

### 3.2 落库时机（这是全部可靠性的来源）

- 学生那句话和回复**一次事务写入**，`messages` 表用自增主键保证顺序；
- 同一事务里写 `turns(session_id, client_msg_id)` 幂等记录；
- **提交之前不写任何东西**，提交之后不再改任何东西。

---

## 4. 关键机制速查

### 4.1 中断恢复靠什么？

这个问题有三层答案，**没有 checkpoint、没有快照、没有重放日志**：

| 场景 | 靠什么保证 | 恢复动作 |
| --- | --- | --- |
| 模型抛异常 | `_run_turn` 把异常包成 `TurnFailed`，**不执行 `commit_turn`** | 客户端用**同一个 `client_msg_id` 重发**；因为 `turns` 表没记录，会被当新请求正常处理 |
| 进程被 kill / 断电 | ① SQLite：单事务 `BEGIN IMMEDIATE` 提交，未提交即整体回滚；② JSON 后端：`写 .tmp → os.replace` 原子替换，旧文件完好 | 重启后**同一个 `db_path` 新建 `Engine` 即可续**，会话/历史/幂等记录都在库里 |
| 锁没释放 | 文件锁是 OS 级（Windows `msvcrt.locking` / POSIX `fcntl.flock`），**进程退出即释放**；`threading.Lock` 随进程消失 | 无需人工清理；`.locks/` 目录里残留的空文件无害 |
| 提交到一半崩 | 事务原子性：要么整轮（状态+2 条消息+幂等记录）都在，要么都不在 | 重发即可 |

**设计上的关键判断**：一轮的语义单位是"把学生这一句话处理完"。所以**不需要"恢复半轮"**——半途失败的那句话等于没发过。这正是选择「工作副本 + 单事务提交」而不是「逐步写库 + 断点续跑」的原因：少一套恢复机制，语义还更干净。

### 4.2 幂等

```
client_msg_id 由客户端生成 → (session_id, client_msg_id) 是 turns 表主键
```
- 锁外查一次（快路径，不排队）；
- 抢到锁后再查一次（防两个请求同时到达）；
- 命中直接返回第一次的 `Reply`，**不调模型、不记历史**；
- 只在同一会话内有效；失败的那句不写 `turns`，所以能同 ID 重试。

### 4.3 并发

| 维度 | 机制 |
| --- | --- |
| 同会话 | 进程内 `threading.Lock` + 跨进程文件锁，**后到者阻塞等待**而不是报错 |
| 异会话 | 锁文件按 `sha1(session_id)` 分片 → 不同会话互不等待 |
| 数据库 | 模型调用期间**不持有任何长事务**，只有读快照/写提交两个短事务 |
| 多机 | 把 `SessionLock` 换成数据库 advisory lock，接口不变（当前实现仅同机有效） |

### 4.4 失败回滚

`TurnFailed` 时**不需要补偿代码**：整轮的步骤、计数、待答题、题池、工具效果全在 `row` 这个副本上，异常直接让副本随栈帧消失。有测试专门验证"工具已执行、步骤已推进，随后模型失败 → 全部撤销"。

### 4.5 步骤推进的唯一真相源

`Engine._advance(mode, row, tool_name) -> str | None`
- 全项目只有这一处决定"下一步是哪一步"；
- 新增学习方式不改它（只加 JSON）；新增**条件类型**才改它 + `load_mode` 校验；
- 因此"页面显示什么"和"进度怎么算"永远一致。

### 4.6 配置校验（为什么配错会当场炸）

`load_mode` 一次性做完 15 项检查，包括两个**图性质**检查：
- 从 `start` 出发广度优先，所有步骤必须可达（否则报"走不到的步骤"）；
- 从所有终点反向可达，所有步骤必须能走到某个终点（允许环，但不允许死循环）。

这两条只能静态算，也必须在加载期算——否则要等学生走到第 4 步才发现第 5 步配错。

---

## 5. 想改点什么，改哪里

| 需求 | 落点 | 工作量 |
| --- | --- | --- |
| 加一种学习方式 | `samples/modes/` 加一个 json | 0 行代码 |
| 改判分规则（比如多选、给分） | `Engine._grade_answer` | 局部 |
| 改转移条件类型（如加 `elapsed_seconds`） | `modes.load_mode` 校验 + `Engine._advance` | 两处，各几行 |
| 换存储后端 | 实现 `Store` 协议（`storage.py`） | 新类，不动引擎 |
| 换模型 | 实现 `LLMClient.complete` | 新类，不动引擎 |
| 改 prompt / 注入内容 | `Engine._build_messages` | 单点 |
| 改 CLI 输出格式 | `cli.py::cmd_*` | 单点 |
| 加长期记忆 | 见 [docs/06-KNOWLEDGE-MEMORY-DESIGN.md](06-KNOWLEDGE-MEMORY-DESIGN.md)（4 处挂点，默认关闭） | 设计已完成，未实现 |

---

## 6. 验收自检清单

```bash
pip install -e ".[dev]"
python -m learnflow start s1 cells course      # ① 空库直接可跑
pytest -q                                      # ② 162 passed
pytest -q --cov=learnflow --cov-report=term    # ③ 总覆盖 91%
git log --oneline                              # ④ 提交历史分层可读
git diff 3fa512c HEAD -- learnflow/models.py learnflow/clock.py learnflow/llm.py
                                               # ⑤ 输出为空：冻结文件一行未改
```
