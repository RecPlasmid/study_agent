# 错题长期记忆沉淀：最小实现路线（设计分析，待落地）

> 目标：在不引入框架/向量库/调度服务的前提下，用**尽可能少的代码**跑通「识别 → 存储 → 融合 → 注入」闭环。
> 融合算法本身由你实现，本文只给**注册表与可拔插接口**。
> 与原始笔试交付隔离：`memory=None` 时 `Engine` 行为**逐字节不变**（有回归测试钉住）。

## 0. 结论先行

| 类别 | 内容 | 量级 |
| --- | --- | --- |
| **直接复用（零改动）** | `ServerClock`/`Clock` 注入、`ScriptedLLM` 回放、`SessionLock`、`client_msg_id` 幂等、`TurnFailed` 整轮丢弃、`Store` 的会话/历史读取、`Mode` 配置校验 | — |
| **复用但需要 1–3 行挂点** | `engine.py` 的 `__init__` / `_run_turn` / `handle_message` / `_build_messages` / `_execute` | 约 **18 行** |
| **需要新增** | `learnflow/memory.py`（协议 + JSONL 存储 + 注册表 + 注入渲染）、`record_misconception` 工具的 spec 与参数校验 | 约 **230 行** |
| **完全不碰** | `models.py` / `clock.py` / `llm.py`（题目冻结）、`modes.py` 的配置校验、`storage.py` 的事务语义 | 0 行 |

一句话：**记忆是 `Engine` 的旁路观察者，不是第二条执行链路。** 它读 `Engine` 已经算好的结果（判分对错、工具调用），不参与决策，不改变推进。

## 1. 为什么不用「子类 + 覆写」做到零改动

试过并否掉：

- 覆写 `_execute`：要重新实现三个工具的分派，等于把业务逻辑复制一份（违反 DRY，且以后改判分逻辑要改两处）。
- 覆写 `_build_messages`：要重新实现「system + 最近 5 轮窗口 + 当前这句话」的组装，同样复制。
- 用「装饰器包一层 `handle_message`」：拿不到「本轮判错的是哪道题」这个中间结果，只能从 `Reply.text` 里猜——正是要避免的隐式判断。

所以选择**最小挂点**：`engine.py` 增加约 18 行 + 1 个可选参数，默认路径完全不变。这个取舍写进面试讲稿：**「复用」不等于「零改动」，而是「改动集中且可被测试证明无副作用」**。

## 2. `engine.py` 的六处挂点（精确位置）

| # | 位置 | 现状 | 改动 |
| --- | --- | --- | --- |
| 1 | `__init__`（L40） | 6 个参数 | 末尾加 `memory: MemoryStore \| None = None`，存 `self._memory`；`None` 时所有挂点短路 |
| 2 | `_run_turn`（L163） | `tools = [TOOL_SPECS[n] for n in current.tools]` | 改为 `self._tool_specs(self._tool_names(current))`，把记忆工具拼进可用工具列表 |
| 3 | `_run_turn`（L179） | `if call.name in current.tools` | 改为 `in self._tool_names(current)`（保证记忆工具不会被误判成「不可用」） |
| 4 | `_execute`（L243） | 返回 `str` | 返回 `(str, MistakeDraft \| None)`；判错与 `record_misconception` 各产出一条 draft；`_run_turn` 收集进局部列表 |
| 5 | `handle_message`（L144 之后） | `commit_turn(...)` 后直接 `return reply` | `commit_turn` 成功后再 `self._memory.record(drafts, ...)`；**写在 DB 提交之后**，失败轮次天然不产生记忆 |
| 6 | `_build_messages`（L305） | `messages = [system]` | 其后若 `memory` 启用则追加一条独立的 `{"role":"system","content": memory_block}`，不改历史、不改原 system |

新增两个私有方法（约 12 行）：

```python
def _tool_names(self, step: Step) -> list[str]:
    names = list(step.tools)
    if self._memory is not None:
        names.append(MEMORY_TOOL_NAME)       # 只在启用记忆时追加
    return names

def _tool_specs(self, names: list[str]) -> list[dict]:
    return [TOOL_SPECS.get(n) or MEMORY_TOOL_SPEC for n in names]
```

> `MEMORY_TOOL_SPEC` 定义在 `memory.py`，不进 `llm.py` 的 `TOOL_SPECS`（那是冻结文件），也不进 `modes.TOOL_NAMES`（配置里不会出现记忆工具，校验逻辑一行不改）。
> `_advance()` 完全不改：`after_tool` 规则值必须属于配置的 `step.tools`，记忆工具永远不匹配任何规则 → **不可能因为记错题而跳步**。这一点有专门测试。

## 3. 新增模块 `learnflow/memory.py` 的结构

```
learnflow/memory.py
├─ 数据契约
│   ├─ MistakeDraft      # 一轮内还没落盘的错题草稿（内存对象）
│   ├─ MistakeRecord     # JSONL 里的一行
│   └─ MEMORY_TOOL_SPEC  # record_misconception 的 tool spec
├─ 协议（Engine 只认这些）
│   ├─ MemoryStore(Protocol)     # record() / render() / maybe_fuse()
│   └─ FusionStrategy(Protocol)  # 你来实现的东西
├─ 实现
│   ├─ JsonlMemory               # 默认实现：每个学生一个 .jsonl
│   ├─ validate_tool_args()      # record_misconception 的参数校验（代码侧）
│   └─ render_block()            # 记忆 → 可直接塞进 system 的文本
└─ 注册表（你扩展的地方）
    ├─ register_fusion(name, fn)
    ├─ get_fusion(name)
    └─ available_fusions()
```

### 3.1 数据契约

```python
@dataclass(frozen=True)
class MistakeDraft:
    topic: str                     # 模型给，代码校验（非空、≤40 字符、无换行）
    summary: str                   # 模型给（一句综合描述，≤200 字符）
    points: tuple[str, ...]        # 模型给（0–5 条具体要点，每条 ≤120 字符）
    difficulty: int | None         # 模型可选给 1–5；判分路径由代码按「是否首错」推断
    question_id: str | None        # 判分路径有，模型路径可为 None
    origin: Literal["grade", "model"]
```

JSONL 一行（你列的字段全在，另加两个内部字段用于去重）：

```json
{"id":"m_9f2c1a7b3d4e5f60","student_id":"s1","lesson_id":"cells",
 "topic":"细胞器功能","count":2,"difficulty":3,
 "summary":"反复混淆线粒体与叶绿体的功能归属","points":["线粒体产 ATP","叶绿体做光合"],
 "created_at":"2026-01-01T00:00:00+00:00","last_seen_at":"2026-01-02T00:00:00+00:00",
 "source":{"session_id":"...","client_msg_id":"c1","seq":1,"step":"practice",
           "question_id":"cells-q4","origin":"grade"}}
```

`created_at` / `last_seen_at` / `count` 三个字段就是「创建时间、最近触发时间、触发频率」。

## 4. 两条触发路径（都不依赖自然语言关键词）

```
路径 A：代码触发（确定性，优先级高）
  _grade_answer 判错
    → MistakeDraft(topic=题目 topic 兜底 "cells"、origin="grade", question_id=...)
    → 断言：答案不进入 draft，只记「错了哪道题 + 学生的选择对不对」

路径 B：模型触发（需要总结能力）
  模型调用 record_misconception({"topic":"…","summary":"…","points":[…]})
    → 代码校验 schema（类型/长度/条数），任一不合法 → 不执行、不落盘，
      回灌一条可读的 tool 消息让模型自己修正
    → MistakeDraft(origin="model")
```

**为什么不用关键词**：用户明确要求「避免通过自然语言关键词隐式触发保存」。所以路径 B 必须是**结构化工具调用**——模型要么调工具，要么不记。代码只认 schema，不认文本。
**为什么路径 A 也要**：判分错是**客观事实**，不依赖模型是否记得调工具；这是记忆的主要来源，也是最可测的那条。

两条路径最终都汇成同一批 `MistakeDraft`，走同一个 `record()`，不区分处理。

## 5. 幂等与事务：三层网，全部复用现有机制

| 层 | 复用什么 | 效果 |
| --- | --- | --- |
| 失败轮次 | `_run_turn` 抛 `TurnFailed` → `commit_turn` 不执行 → draft 只存在于本地列表，随栈帧消失 | **失败轮次永不产生记忆**，零额外代码 |
| 重复请求 | `client_msg_id` 幂等：第二次请求在锁外直接返回缓存 `Reply`，**不会执行工具、不会判分** | 不会重复产生 draft |
| 落盘重放 | `memory_id = sha1(f"{session_id}|{client_msg_id}|{seq}")[:16]`，确定性 | 即使同一批 draft 被重放两次，JSONL 里也只有一条（写入前用内存索引判重） |

写入时机：**DB 提交成功后**。宁可「罕见情况下丢一条记忆」，也不要「重复一条记忆」——因为记忆会被注入 prompt，重复条目会污染上下文、也会让 `count` 虚高。

> 没有引入 outbox 表。理由：outbox 能换来「跨介质 exactly-once」，但它要多一张表 + 一个 drain 流程 + 崩溃恢复测试，成本约 60 行；而这里的失败模式只是「丢一条可选记忆」，业务上无损。

## 6. 周期性融合：注册表 + 可拔插

```python
FusionStrategy = Callable[[list[MistakeRecord], FusionContext], list[MistakeRecord]]

_FUSIONS: dict[str, FusionStrategy] = {"identity": lambda items, ctx: items}

def register_fusion(name: str, fn: FusionStrategy) -> None: ...
def get_fusion(name: str) -> FusionStrategy: ...
def available_fusions() -> tuple[str, ...]: ...
```

- `Engine` 只会在 `record()` 之后调用 `self._memory.maybe_fuse(...)`，不关心策略细节。
- `JsonlMemory(fusion="identity")` 是默认值 —— **不注册任何策略也能跑**，行为和纯追加一致。
- 你要实现的融合逻辑，只需：
  ```python
  from learnflow.memory import register_fusion, MistakeRecord
  def merge_by_topic(items, ctx): ...
  register_fusion("topic-merge-v1", merge_by_topic)
  JsonlMemory(path, fusion="topic-merge-v1")
  ```
- **触发条件是代码判的**（不由模型决定）：
  `len(topic_records) >= fusion_threshold`（默认 5）或 `now - last_fusion_at >= fusion_interval`（默认 7 天）。
  两者都在 `maybe_fuse` 里，策略拿到的是「已经筛好、已经按 topic 分好组」的候选集。
- 落盘方式：融合后**整文件重写**（先写 `.tmp` 再 `os.replace`），与 `JsonStore` 同一套原子写手法，可直接复用那 6 行实现。
- 若某个策略返回的结构不合法（缺 `id`、重复 `id`、丢 `source`），`JsonlMemory` 直接拒绝并保留原文件 —— **策略是你的，但闸门在代码这边**。

## 7. 动态注入

`_build_messages` 里追加的第二条 system 消息，内容形如：

```
【该学生在本课的历史错题】
- 反复混淆线粒体与叶绿体的功能归属（出现 2 次，最近 2026-01-02）
  要点：线粒体产 ATP；叶绿体做光合
```

选片规则（代码，不做向量）：

```
score = 2.0 * topic_命中(lesson.title + 当前题目题干 + 学生这句话)
      + 0.5 * min(count, 5)
      + 1.0 * 新鲜度(last_seen 距今 7 天内)
```

- 只取 **top-3**，总长度 ≤ **600 字符**（超出则截断 `points`）；
- **不修改原始对话历史**：历史仍只存 student/assistant 两种角色，`history()` 与 DB 内容逐字节不变（有测试）；
- 记忆块是独立的 `system` 消息，关掉记忆时它那一行都不存在。

## 8. 与笔试交付的隔离

| 手段 | 说明 |
| --- | --- |
| 默认关闭 | `Engine(...)` 不传 `memory` → 所有挂点短路；原始 162 例测试**一行不改**继续全绿 |
| 独立模块 | 记忆逻辑全在 `learnflow/memory.py`，不 import `engine`；`engine` 只依赖 `MemoryStore` 协议 |
| 独立测试 | `tests/test_memory_store.py` / `test_memory_engine.py` / `test_memory_fusion.py`，不混进原有测试文件 |
| 独立文档 | 本文件 + `docs/07-MEMORY-PLAN.md`（落地进度） |
| 提交隔离 | 单独分支或单独一组提交（`feat(memory): …`），不进原始版本 tag |

## 9. 测试计划（约 24 例，全部用 `ScriptedLLM`，不联网）

| 文件 | 覆盖点 | 数量 |
| --- | --- | --- |
| `test_memory_store.py` | JSONL 追加/读取/按学生分文件；确定性 `id` 去重；原子重写；坏行跳过不炸 | 8 |
| `test_memory_engine.py` | 判错产生一条且仅一条；判对不产生；`turnFailed` 不产生；同 `client_msg_id` 重发不产生；记忆工具参数非法 → `rejected_tools` + 不落盘；记忆工具执行不影响 `_advance`（不跳步）；注入块出现/不出现；关闭记忆时 `history()` 与无记忆时逐字段相等 | 10 |
| `test_memory_fusion.py` | 未达阈值不触发；达阈值触发一次；`identity` 策略结果不变；自定义策略被调用且入参正确；策略返回非法结构被拒并保留原文件；注册表可查/可覆盖 | 6 |

关键回归断言（写在测试里的「不许破坏」清单）：

```python
# 关掉记忆时，Engine 的对外行为必须与没有这个功能时完全一致
assert engine.history(sid) == baseline_history
assert reply == baseline_reply
assert engine.state(sid) == baseline_state
```

## 10. 代码量与里程碑

| 里程碑 | 内容 | 代码量 | 交付判据 |
| --- | --- | --- | --- |
| **M1 存储层** | `MistakeDraft`/`MistakeRecord`/`JsonlMemory`（append/load/rewrite/去重） | ≈110 行 | 8 例绿；坏文件不炸 |
| **M2 引擎闭环** | 6 处挂点 + `_tool_names/_tool_specs` + `record_misconception` 校验 + `render_block` | ≈80 行（含 engine 18 行） | 10 例绿；关掉记忆后原 162 例仍全绿 |
| **M3 融合与注入调优** | `maybe_fuse` + 注册表 + `render` 打分与预算 | ≈70 行 | 6 例绿；你注册自己的策略即可替换 |

**合计约 260 行新增 + 18 行挂点。** 全部标准库，无新依赖。

## 11. 明确留给你自己写的部分

以下留空并标 `TODO(you)`，只提供注册点与契约：

1. **融合算法本体**：`merge_by_topic(items, ctx) -> list[MistakeRecord]` 的语义归纳（是取并集？保留最高 `count` 那条？还是让 LLM 重写 `summary`？）。
2. **可选的 LLM 语义归纳**：若你的策略要调模型，把 `llm` 传进 `FusionContext`，`memory.py` 不预设任何 prompt。
3. **difficulty 的推断规则**：目前判分路径按「同一题错第 1 次=3，第 2 次=4，≥3 次=5」给个占位实现，规则由你定。

## 12. 一个需要你拍板的点

`record_misconception` 目前设计为**每个步骤都可调用**（包括 `done`），因为学生可能在任何时候说「我一直搞不清 X」。
代价是模型可能在讲解步骤里频繁调它、拖慢轮次。

两个选项：
- **A（推荐）**：全步骤可用，但 `record_misconception` 不参与 `_advance`（已保证），且一次返回里若已调用过 `grade_answer` 则本条 draft 合并进判分那条，避免一轮记两条重复。
- **B**：只在该步 `tools` 含 `grade_answer` 时追加（更保守，但学生自由提问时记不了）。

默认按 A 实现。
