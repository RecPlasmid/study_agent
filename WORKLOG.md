# WORKLOG：这个仓库里我具体做了什么

> 面试用：别人问「你做了什么」，从第 2 节往下逐条对得上文件、提交和命令。
> 配套：[docs/07-RUNBOOK.md](docs/07-RUNBOOK.md)（怎么跑、链路怎么走）、[DESIGN.md](DESIGN.md)（题目一）、[NOTES.md](NOTES.md)（题目二自述）。

## 1. 一句话

在**纯标准库**的约束下，把一个 1.2 万字的笔试题规格，做成了一份**可运行、可测试、可现场改**的实现：`modes.py`（配置即状态机）+ `storage.py`（双后端 + 会话锁）+ `engine.py`（单轮 Agent Loop）+ `cli.py`，**162 个测试全绿、总覆盖率 91%**，并补齐了 DESIGN / NOTES / 6 份工程文档与 10 个分层提交。

## 2. 六个阶段，我具体做了什么

### 阶段一：把需求变成规格（不改一行代码）

**动作**
1. 读完全部 17 个文件：`README.md`（1.2 万字题目）、`models.py` / `clock.py` / `llm.py`（冻结）、三个待实现空壳、`samples/`（2 门课程 + 2 种学习方式）、`tests/test_example.py`。
2. 把题目拆成 **FR-1 ~ FR-8 共 44 条可测需求**，每条标注它来自 README 的第几行——这样后面任何一条实现都能回溯到原文，不会跑偏。

**产出**：[docs/00-REQUIREMENTS.md](docs/00-REQUIREMENTS.md)
- 8 组需求 + 6 条硬约束（C1–C6）+ 5 条非功能需求（NFR）
- 每组的验收标准列成表，最后一节是「需求 → 模块 → 测试文件 → 判据」的验收矩阵
- 专门列了 6 个「README 未写明、需自行决定」的点，避免后面自相矛盾

**证据**：该文件里每条都带 `README:行号`。

### 阶段二：技术调研（决定"不抄什么"）

**动作**：在 `agent_study` 环境里只读源码，调研 `deepagents 0.7.32` + `langchain 1.4.7` 的 Harness 实现（未引入任何依赖）。

**关键发现**：`deepagents` 自己**不含主循环**——`create_deep_agent()` 只做中间件装配，真正的「模型→工具→回灌→再调用」在 `langchain.agents.factory.create_agent`（LangGraph `StateGraph`）里。所以「Harness」是三层叠加。

**结论（写进架构文档 §10）**：只借 4 个零件，明确不抄 5 样东西。

| 借了 | 落位 |
| --- | --- |
| 循环骨架 + 轮次预算 + 「无 tool_calls 即退出」 | `Engine._run_turn` |
| 单字段跳转（其 `jump_to`） | `SessionRow.step` + `_advance()` |
| 工具失败降级为 message，循环继续 | 被拒/无效调用一律回灌 `role="tool"` |
| `tool_call.id` 当对账锚点 | 回灌消息 `tool_call_id` 一一对应（有测试） |

| 不抄 | 理由 |
| --- | --- |
| LangGraph（channel / superstep / checkpointer） | 步骤是配置给定的有限图，`while` + `dict` 更清晰可测 |
| 洋葱式中间件 + profile 排除 | 单一产品，无「一套 SDK 服务多客户」需求 |
| Backend 五件套 + 全 async 镜像 | 只有一种存储 |
| Skills / SubAgent / Memory 注入 / 摘要压缩 | 单轮 token 可控 |
| `recursion_limit=9999` | 那是绕框架默认上限的 hack；我们显式 `max_tool_rounds` |

**产出**：[docs/01-ARCHITECTURE.md](docs/01-ARCHITECTURE.md) §10

### 阶段三：实现四个模块（含"为什么先做存储"的判断）

**关键判断：把存储层排在引擎之前**。并发与幂等是这题最容易推倒重来的部分，先把「锁 + 原子提交 + 幂等表」用测试钉死，引擎才能在正确底座上写；反过来几乎必然重写 `handle_message` 骨架。

| 模块 | 行数 | 解决了什么 | 关键设计 |
| --- | --- | --- | --- |
| `modes.py` | 234 | 配置加载 + **15 类校验** | 图可达性双重 BFS（起点可达全体 + 全体可达终点）；错误消息带步骤名/规则序号 |
| `storage.py` | 307 | 状态/历史/幂等三类数据 | `Store` 协议 + SQLite(WAL) + JSON 双后端；`SessionLock` = 进程内 Lock + 跨进程文件锁，粒度到会话 |
| `engine.py` | 276 | 单轮 agent loop + 状态机 | 工作副本 `row.copy()`；`_advance()` 是唯一转移点；`TurnFailed` 零补偿回滚 |
| `cli.py` | 174 | 四命令 + 错误映射 | 所有失败路径写 stderr + 非零退出码，**不打印 traceback** |

**具体做了什么（按难点）**

1. **配置校验的图性质**：`next` 允许成环，所以不能用"沿路走下去看看会不会停"的朴素做法。实现为两次 BFS——正向从 `start` 出发标记可达集，反向从所有终点出发标记可达集，两个集合任一不全 → 抛 `ModeConfigError`。
2. **`True` 不是整数**：题目明确"`true` 不算整数"。写了 `_is_int()` 排除 `bool`，并有参数化测试覆盖。
3. **同批工具调用要重新取步骤**：模型一次返回多个 `tool_call`，前一个可能已让步骤变化。实现里在 `for call in tool_calls` 循环内**每次重新 `_step(mode, row)`**，而不是用循环外的快照。
4. **被拒绝的调用也要回灌**：`llm.py` 规定每个 tool_call 都必须有对应 `tool` 消息，否则真实模型会 400。实现里被拒绝的分支同样 `messages.append({... "tool_call_id": call.id ...})`。
5. **`max_tool_rounds` 的边界语义**：按「模型调用次数」计。达到上限时**最后一批工具照常执行**，只是不再调模型——这是 README 第 148 行的原话，实现里在 for 循环之后再 `break`。
6. **回滚不需要补偿**：整轮所有变更都在 `row` 副本上，异常直接让副本消失。这一条让 `TurnFailed` 的实现只有 3 行。
7. **不同会话不互等**：锁按 `sha1(session_id)` 分文件；模型调用期间不持有数据库长事务。测试用「阻塞式 LLM + Event」精确构造时序，不靠 `sleep` 猜。
8. **幂等的 Check-Lock-Check**：锁外查一次走快路径（不排队），抢到锁后再查一次（防并发同 ID）。
9. **跨进程锁的落地**：Windows 用 `msvcrt.locking(LK_NBLCK)` 循环重试，POSIX 用 `fcntl.flock`；退出时 OS 自动释放，不需要清理。

### 阶段四：测试（162 例，9 个文件）

**设计原则**：每条测试要么对应一个 FR 编号，要么对应一个已知易错点。不用 `sleep` 猜时序，用 `ScriptedLLM`（题目提供）+ `FixedClock` + `Event` 构造确定性场景。

| 文件 | 例数 | 打的是什么 |
| --- | --- | --- |
| `test_modes.py` | 68 | 23 类非法配置逐条参数化 + 环/起点即终点/字段顺序 |
| `test_storage.py` | 18 | 同一套契约用例跑 SQLite 与 JSON 两个后端 + 三种锁行为 |
| `test_engine_session.py` | 14 | KeyError 契约、计数作用域、`at` 时间来源、换实例续跑 |
| `test_tools.py` | 18 | 出题顺序/题池循环/结果不含答案/判分大小写空白/无效值保留待答 |
| `test_engine_turn.py` | 12 | 工具顺序、历史 5 轮窗口、**同批调用重判步骤**、`max_tool_rounds` 边界 |
| `test_reliability.py` | 9 | 幂等、并发同 ID、`TurnFailed` 连工具副作用一起撤销 |
| `test_concurrency.py` | 4 | 双线程同会话串行且历史成对、异会话不互等、**2 个真子进程** |
| `test_cli.py` | 18 | 4 命令正例 + 9 类错误路径（断言 stderr 有提示、无 Traceback） |
| `test_example.py` | 1 | 题目自带示例，原样保留不改 |

**测试真的抓到了 bug**（不是装饰）：见第 5 节。

**覆盖率**：`engine 98% / modes 97% / storage 96% / cli 90% / models 100%`，总 91%（`llm.py` 的 Qwen 分支按要求不联网测，故拉低总数字）。

### 阶段五：交付文档

| 文件 | 内容 | 为什么要写 |
| --- | --- | --- |
| `DESIGN.md` | 题目一：学习方式表示、多方式共存、新增与校验、架构与并发、稳定性证明 + 3 个附件（架构图/示例配置/示例对话） | 题目硬性要求，且**每个决定都写了放弃的方案和原因** |
| `NOTES.md` | 3 个最重要决定、与题目一的差异、已知局限、AI 使用与改错记录 | 题目限定 1 页 |
| `docs/02-PLAN.md` | V0.0–V0.5 版本计划 + 进度快照 | 用来说明"先做什么后做什么、为什么" |
| `docs/03-TESTING.md` | 分层测试计划 + 10 条易错点清单 | 测试不是随手写的，有设计 |
| `docs/04-TEST-REPORT.md` | 162 例结果、覆盖率、**5 条真实 bug 记录**、手工冒烟、已知局限 | 可复现的证据 |
| `docs/05-OPTIMIZATION-IDEAS.md` | 三个后续方向（记忆/拆解/自适应），只做设计 | 展示"架构能不能长大" |

### 阶段六：版本管理

10 个提交，**第一个提交特意保留了原始的待实现空壳**——这样历史能证明冻结文件一行没动：

```bash
git diff 3fa512c HEAD -- learnflow/models.py learnflow/clock.py learnflow/llm.py   # 输出为空
```

```
8a61f1b docs(memory): v2 改为 Prompt 驱动沉淀，代码只做阈值/校验/持久化
2d5e4bf docs(memory): 改为通用 Knowledge Memory 内核设计
a60f276 docs(memory): 错题长期记忆沉淀的最小实现路线
2d5979f docs: 架构与需求规格、开发计划、测试报告、DESIGN/NOTES
daa5e2d feat(cli): 命令行入口与统一错误映射
53c54f3 test: 幂等、失败回滚与并发的回归用例
d9c91eb feat(engine): 单轮 agent loop、工具调度与状态机推进
d440f8f feat(storage): SQLite/JSON 双后端与会话级跨进程锁
6fef99a feat(modes): 学习方式配置的全量静态校验与图可达性
3fa512c chore: 导入笔试题模板（已提供的数据类、时钟、模型接口与样例课程）
```

### 阶段七：长期记忆模块（只设计，未实现）

被要求设计了**三版**，每版都在收敛：

| 版本 | 沉淀载体 | 引擎挂点 | 结论 |
| --- | --- | --- | --- |
| v1 | 新增 `record_knowledge` 工具 | 6 处 ≈18 行 | 能用，但要改工具分派三处 |
| v2 | **回复内 `<knowledge>` 结构化块** | **4 处 ≈12 行** | 不碰工具与状态机，代码只管阈值/校验/持久化 |
| v3（通用化） | `Knowledge` 基类 + `MistakeKnowledge` 子类 | 同上 | 加知识类型不改存储与注入 |

产出：[docs/06-KNOWLEDGE-MEMORY-DESIGN.md](docs/06-KNOWLEDGE-MEMORY-DESIGN.md)，含融合策略的装饰器注册表（算法留空，可注入参数、可启停），**默认关闭因此不影响笔试验收**。

## 3. 关键决策清单（每条都写了放弃什么）

| # | 决策 | 放弃了什么 | 为什么 |
| --- | --- | --- | --- |
| 1 | 自研极简 Harness，~600 行 | LangChain / Deep Agents 作为运行时依赖 | 题目要求包本身只用标准库；且本题链路确定性，不需要 ReAct 自由探索 |
| 2 | 学习方式 = 配置化状态机 | 每种模式写一个 Python 类 | 加一种方式要改代码，且校验分散在运行时 |
| 3 | 判分与推进全归代码 | 让模型自己判对错、自己决定下一步 | 不可测、不可复现，同配置跑两次会漂移 |
| 4 | 锁到会话，不锁数据库 | 一个 `BEGIN IMMEDIATE` 事务包住整轮 | 模型一次 3–10 秒，会把整库写成串行，违反「不同会话不互等」 |
| 5 | 一轮 = 工作副本，成功才提交 | undo 日志 / 反向补偿 | 同样效果多一套代码，而补偿逻辑本身最容易错 |
| 6 | 存储层先于引擎实现 | 先写引擎再补并发 | 并发是这题最易推倒重来的部分 |
| 7 | SQLite（默认）+ JSON 双后端 | 只做一种 | 双后端才逼出诚实的 `Store` 抽象，也验证解码成本 |
| 8 | 会话级文件锁（OS 级） | 数据库 advisory lock | 跨进程且不需要额外依赖；多机时换实现即可，接口不变 |
| 9 | 幂等用复合主键 + Check-Lock-Check | 丢给客户端去重 | 题目明确要求「两次请求同时到达也只能处理一次」 |
| 10 | 配置校验一次性做完（含图性质） | 运行时逐步校验 | 配错要在 `load_mode` 当场炸，不能等学生走到第 4 步 |

## 4. 我写的东西，怎么读

```
先看  README.md 顶部「提交说明」        → 怎么跑
再看  docs/07-RUNBOOK.md                → 结构 + 一次调用的完整链路 + 中断恢复
再看  DESIGN.md                         → 题目一（设计题，面试主要问这个）
再看  learnflow/engine.py 的 _run_turn  → 30 行看懂整个 Harness
最后  tests/test_engine_turn.py         → 12 例看懂所有边界语义
```

## 5. 踩坑与修复（都是"跑测试/看覆盖率"才暴露的）

| # | 坑 | 怎么暴露的 | 怎么修 |
| --- | --- | --- | --- |
| 1 | 历史窗口按「5 条消息」实现，而需求是「5 轮」 | 写第 7 轮测试时发现第 1 轮被裁太早 | `HISTORY_ROUNDS = 5` → 取最近 **10 条** |
| 2 | CLI 测试全放 `subprocess`，覆盖率统计 0% | `pytest --cov` 显示 `cli.py 0%` | 主用例改为进程内直调 `cli.main()`，只留 2 个子进程验证真实入口；覆盖率回到 90% |
| 3 | `engine` 直接 import 了 `storage` 的私有名 `_MsgRow` | 写 engine 时手滑，能跑但耦合实现细节 | 重命名为公开 `MsgRow`，两处同步 |
| 4 | 测试辅助 `llm_calls(("explain",))` 解包崩溃 | 跑 `test_engine_turn.py` 报 `ValueError: not enough values to unpack` | helper 支持 `"name"` / `("name",)` / `("name", {})` 三种写法 |
| 5 | 时间断言写错（新建 `FixedClock()` 去比较） | 自查时发现新实例必然返回起点时间 | 改断言注入时钟的秒数递增 |

共同点：**没有一条是"读代码看出来的"**，全是执行反馈。这也是我把测试放在实现同一个提交里的原因。

## 6. 可复现的证据

```bash
pytest -q                                    # 162 passed
pytest -q --cov=learnflow --cov-report=term  # TOTAL 91%
python -m learnflow start s1 cells course    # 空库直接可跑
git log --oneline                            # 10 个分层提交
git diff 3fa512c HEAD -- learnflow/models.py learnflow/clock.py learnflow/llm.py   # 空：冻结文件未改
```

规模：实现 **≈990 行**（`modes+storage+engine+cli`），测试 **≈1290 行**，文档 7 份。

## 7. 我明确没做的事

| 没做 | 为什么 |
| --- | --- |
| 拆课 / 出题 | 题目明说"课程内容和题目已经给好" |
| 鉴权 / 加密 / 前端 / 部署 / 监控 | 题目明说不需要 |
| 多 Agent / RAG / MCP / 沙箱 / 分布式 | 无业务需求驱动，属过度工程 |
| 长期记忆模块的实现 | 只到设计（第 2 节阶段七）；默认关闭，不影响验收 |
| 真实调用 Qwen 做回归 | 题目说 `--llm qwen` 只要求能跑通、不参与评分；单测不调真实模型 |
| 多机部署的锁实现 | 当前 `SessionLock` 仅同机；多机换实现即可，接口不变 |

## 8. 如果被追问，我会这样讲

- **「你这套为什么不需要断点续跑？」** → 因为一轮的语义单位是"处理完一句话"，半途失败等于没发过；配合 `TurnFailed` 整轮丢弃 + `client_msg_id` 重试，比引入 checkpoint 更简单也更正确。
- **「两个进程同时改同一会话怎么办？」** → 会话级文件锁让后到者阻塞等待；写完提交后用 `(session_id, client_msg_id)` 复合主键挡重复；不同会话锁文件不同，所以互不等待。
- **「现场改一处」最可能改什么？** → 加一种学习方式（只改 json）、加一种转移条件（`modes` 校验 + `_advance` 两处）、换模型（实现 `LLMClient`）。RUNBOOK 第 5 节列了落点表。
