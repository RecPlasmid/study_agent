# Knowledge Memory 内核：最小化适配方案（设计分析，待落地）

> 目标：在现有 Harness 之上长出一个**通用知识点记忆内核**——`Knowledge` 为基类，`MistakeKnowledge` 等子类继承扩展；统一序列化/存储/检索/注入，类型差异只体现在子类字段。
> 硬约束：标准库、无向量库、无 Embedding、无额外框架、无独立调度；**融合算法留空**，以「装饰器注册 + 可注入参数 + 可启停」的方式交给上层。
> 与原始笔试交付隔离：`Engine` 不传 `memory` 时，现有 162 例测试行为逐字节不变。

## 0. 结论先行

| 类别 | 内容 | 量级 |
| --- | --- | --- |
| **直接复用（零改动）** | `Clock` 注入、`ScriptedLLM` 回放、`SessionLock`、`client_msg_id` 幂等、`TurnFailed` 整轮丢弃、`Store.read_history`、`Mode` 校验、`JsonStore` 的「临时文件 + `os.replace`」原子写手法 | — |
| **需要 1–3 行挂点** | `engine.py` 的 `__init__` / `_run_turn` / `handle_message` / `_build_messages` / `_execute` | 约 **18 行** |
| **需要新增** | `learnflow/memory/` 包（4 个模块）：知识点模型与类型注册表、JSONL 分区存储、融合装饰器与执行器、注入渲染 | 约 **300 行** |
| **完全不碰** | `models.py` / `clock.py` / `llm.py`（题目冻结）、`modes.py`、`storage.py` | 0 行 |

一句话：**记忆是 `Engine` 的旁路观察者。** 它读取 `Engine` 已经算好的结果（判分对错、工具调用），不参与决策、不改变推进、不写会话历史。

## 1. 为什么用「基类 + 子类」而不是「错题表」

| 方案 | 问题 |
| --- | --- |
| 直接建一张错题表 | 下一类知识（概念定义、解题套路、学习偏好）要再建一张表 + 再写一套存储/检索/注入，三套逻辑并行 |
| 一个宽表 + 一堆可空字段 | 序列化能跑，但「哪些字段对哪类知识有意义」全靠约定，融合时最容易把 A 类的字段塞进 B 类 |
| **基类元数据 + 子类特化（选定）** | 12 个通用字段定义一次；类型差异只有一个子类；存储/检索/注入**读基类字段**，只在融合时按子类做保留校验 |

代价：反序列化需要按 `kind` 分派到具体子类（一个注册表 + 一行查表）。这个代价换来的是「新增知识类型 = 加一个 `@register_knowledge` 修饰的 dataclass」，不动存储与注入。

## 2. 数据模型

### 2.1 基类（12 个通用字段）

```python
@dataclass(frozen=True)
class Knowledge:
    id: str = ""                                  # 唯一知识 ID（确定性生成）
    kind: str = "generic"                         # 知识类型，反序列化分派键
    topic: str = ""                               # Topic 分类
    name: str = ""                                # 知识点名称
    summary: str = ""                             # 综合知识描述
    keywords: tuple[str, ...] = ()                # 关键词（检索用）
    count: int = 1                                # 触发次数
    difficulty: int = 3                           # 难度等级 1–5
    created_at: str = ""                          # 创建时间（ISO8601，来自注入的 Clock）
    updated_at: str = ""                          # 更新时间
    last_seen_at: str = ""                        # 最近触发时间
    source: KnowledgeSource = field(default_factory=KnowledgeSource)   # 来源会话/轮次
```

```python
@dataclass(frozen=True)
class KnowledgeSource:
    session_id: str = ""
    client_msg_id: str | None = None
    seq: int = 0                 # 该轮内第几条
    step: str = ""               # 触发时所在步骤
    origin: str = "model"        # "grade"（代码判错）| "model"（模型识别）| "fusion"
    question_id: str | None = None
```

> **dataclass 继承的坑**：子类新增字段必须有默认值，否则 `TypeError: non-default argument follows default argument`。因此基类所有字段都给默认值，构造时一律用关键字参数（关键字构造同时也是文档）。

### 2.2 子类

```python
@dataclass(frozen=True)
class MistakeKnowledge(Knowledge):
    kind: str = "mistake"
    error_points: tuple[str, ...] = ()     # 错误要点
    question_type: str = ""                # 题型，如 "single_choice"

@dataclass(frozen=True)
class GenericKnowledge(Knowledge):
    """通用知识点：概念、结论、学习偏好。基类字段已够用。"""
    kind: str = "generic"
```

### 2.3 类型注册表（扩展点 1）

```python
# learnflow/memory/knowledge.py
_KNOWLEDGE_TYPES: dict[str, type[Knowledge]] = {}

def register_knowledge(kind: str):
    """类装饰器：把这个 Knowledge 子类注册到 kind 上。"""
    def deco(cls):
        if not issubclass(cls, Knowledge):
            raise TypeError(f"{cls!r} 必须继承 Knowledge")
        _KNOWLEDGE_TYPES[kind] = cls
        return cls
    return deco

def knowledge_class(kind: str) -> type[Knowledge]: ...
def knowledge_from_dict(d: dict) -> Knowledge: ...
def knowledge_to_dict(k: Knowledge) -> dict: ...
```

- `@register_knowledge("mistake")` 挂在 `MistakeKnowledge` 上，`generic` 同理。
- 新增类型 = 写一个子类 + 一个装饰器，**存储、检索、注入、融合都不用改**。
- `knowledge_from_dict` 做**向后兼容**：老记录缺新字段 → 用 dataclass 默认值补齐；未知的 `kind` → 抛 `ValueError`（明确失败，不静默降级成 generic）。
- 序列化用 `dataclasses.asdict()`，不手写字段列表——加字段不用改序列化。

## 3. 模块划分

```
learnflow/memory/
  __init__.py   公开 API 门面：Knowledge / MistakeKnowledge / MemoryConfig /
                JsonlMemory / register_knowledge / fusion / register_fusion
  knowledge.py  基类、子类、KnowledgeSource、类型注册表、dict 互转          ≈ 110 行
  store.py      MemoryConfig、JsonlMemory（按学生+topic 分区、原子写、去重） ≈ 110 行
  fusion.py     融合装饰器、FusionContext、执行器与结果校验                ≈ 50 行
  prompt.py     render_block：打分、截断、拼成注入文本                     ≈ 40 行
```

依赖方向：`store.py → {knowledge, fusion, prompt}`，`prompt.py → knowledge`，`engine.py → memory.__init__`（只认协议）。**`memory` 包不 import `engine`**，避免循环。

## 4. 引擎挂点（六处，共约 18 行）

| # | 位置（当前行号） | 现状 | 改动 |
| --- | --- | --- | --- |
| 1 | `engine.py` L40 `__init__` | 6 个参数 | 末尾加 `memory: MemoryStore \| None = None`；`None` 时全部挂点短路 |
| 2 | L163 | `tools = [TOOL_SPECS[n] for n in current.tools]` | 改为 `self._tool_specs(self._tool_names(current))` |
| 3 | L179 | `if call.name in current.tools` | 改为 `in self._tool_names(current)` |
| 4 | L180 `_execute` | 返回 `str` | 返回 `(str, Knowledge \| None)`；判错产出一条、`record_knowledge` 产出一条 |
| 5 | L144 `handle_message` | `commit_turn(...)` 后 `return reply` | 提交成功后 `self._memory.record(items, ...)` |
| 6 | L305 `_build_messages` | `[system]` | 其后追加一条独立 system 消息（记忆块），**不改历史、不改原 system** |

新增两个私有方法（约 12 行）：

```python
def _tool_names(self, step: Step) -> list[str]:
    names = list(step.tools)
    if self._memory is not None:
        names.append(RECORD_TOOL)          # 只在启用记忆时追加
    return names

def _tool_specs(self, names: list[str]) -> list[dict]:
    return [TOOL_SPECS.get(n) or RECORD_TOOL_SPEC for n in names]
```

因为 `_advance()` 一行不改，且 `after_tool` 规则值必须属于**配置的** `step.tools`，记忆工具永远不匹配任何转移规则 → **不可能因为记知识而跳步**（有专门测试钉住）。

## 5. 知识提取：两条路径，都不靠关键词

```
路径 A（确定性，主来源）：代码判分错误
  _grade_answer 判错
    → MistakeKnowledge(kind="mistake", topic=兜底 lesson_id,
                       name=题干截断, error_points=(标出学生选择与正确答案的差异,),
                       question_type="single_choice", origin="grade", count=1)

路径 B（需要归纳能力）：模型显式调用结构化工具
  record_knowledge({"kind":"mistake"|"generic", "topic":"…", "name":"…",
                    "summary":"…", "keywords":[…],
                    "error_points":[…], "question_type":"…", "difficulty":3})
    → 代码按 kind 找到子类 → 逐字段校验 → 不合法则不执行、不落盘，
      回灌一条可读的 tool 消息让模型自我修正
```

工具 spec 定义在 `memory/knowledge.py`（**不进** `llm.py` 的 `TOOL_SPECS`——那是冻结文件；也**不进** `modes.TOOL_NAMES`——配置里不会出现记忆工具，校验逻辑零改动）。

代码侧校验清单（`validate_tool_args`）：

1. `kind` 必须在类型注册表里；
2. `topic` / `name` / `summary` 非空且不超长（40 / 60 / 200 字符）；
3. `keywords`：字符串列表，≤8 条，每条 ≤30 字符；
4. `difficulty`：给了就必须是 1–5 的整数（`bool` 不算）；
5. **子类特有字段按类型校验**：`kind="mistake"` 要求 `error_points` 为非空字符串列表（≤5 条）、`question_type` 非空；
6. 未在 schema 里的字段一律忽略（与 `load_mode` 的宽容策略一致）。

## 6. 存储：JSONL 按「学生 + Topic」分区

```
<root>/<student_id>/<topic_slug>.jsonl       # 一行一条完整记录，自带 kind
```

- `topic_slug` = 清洗后的 topic（保留中英文数字，其余替换为 `_`，截断 40 字符）+ `sha1(topic)[:8]` 后缀，避免碰撞与非法文件名。
- 一行一条**完整**记录（含子类字段），因此单文件可独立解析，不需要跨文件 JOIN。
- 写入：`append` 一行；判重靠内存索引（`{id}` 集合，首次载入时建）。
- 融合后重写：整文件重写 → `path.tmp` → `os.replace`（与 `JsonStore` 同一手法，6 行）。
- 检索：`by_topic(student, topic)` 只读一个文件；`all_for(student)` 遍历该学生目录（初期量小，够用）。
- **坏行容错**：解析失败的行跳过并计数，不让一行脏数据炸掉整份记忆（测试覆盖）。

## 7. 融合：算法留空 + 装饰器注册 + 三层开关

这是本方案最需要「可上层注入、可启停」的部分。

### 7.1 注册装饰器

```python
# learnflow/memory/fusion.py
FusionFn = Callable[[list[Knowledge], "FusionContext"], list[Knowledge]]

@dataclass(frozen=True)
class FusionEntry:
    fn: FusionFn
    defaults: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

_REGISTRY: dict[str, FusionEntry] = {}

def fusion(name: str, *, enabled: bool = True, **defaults):
    """装饰器：注册一个融合策略，并携带默认参数与启用开关。

        @fusion("topic-merge", max_merge=3, keep="highest_count")
        def merge_by_topic(items, ctx):
            ...          # ctx.params 里就是上面这些参数
            return items
    """
    def deco(fn: FusionFn) -> FusionFn:
        _REGISTRY[name] = FusionEntry(fn=fn, defaults=dict(defaults), enabled=enabled)
        return fn
    return deco
```

### 7.2 执行上下文（上层注入参数的通道）

```python
@dataclass(frozen=True)
class FusionContext:
    student_id: str
    topic: str
    params: dict[str, Any]        # 注册时默认值 ←← 被 MemoryConfig.fusion_params 覆盖
    llm: Any | None               # 需要语义归纳时用；不用就是纯代码策略
    clock: Any
    now: str
```

参数解析优先级：**`MemoryConfig.fusion_params` > 装饰器默认值 > 空**。
上层可以在不改策略代码的前提下调整行为（例如把 `max_merge` 从 3 改成 5），这正是「动态注入参数」的落点。

### 7.3 三层启停开关

| 层 | 开关 | 效果 |
| --- | --- | --- |
| 引擎层 | `Engine(..., memory=None)`（默认） | 记忆功能完全不存在，原 162 例行为不变 |
| 存储层 | `MemoryConfig(enabled=False)` | `record/render/maybe_fuse` 全部空转，便于线上灰度关闭 |
| 策略层 | `fusion="topic-merge"` / `fusion=None` / `fusion_params={"enabled": False}` / 装饰器 `@fusion(..., enabled=False)` | 只关融合，记忆照常累积 |

`fusion=None` 或注册表里查不到 → 走内置 `identity`（原样返回），**不报错**：未注册策略时系统照常可用。

### 7.4 代码负责什么、你负责什么

| 代码（`JsonlMemory.maybe_fuse`） | 你的策略（`FusionFn`） |
| --- | --- |
| 触发判定：同 topic 条数 ≥ `fuse_threshold`(5) 或距上次融合 ≥ `fuse_interval_days`(7) | 判断哪些条目语义上重复 |
| 候选筛选：只传该 topic 下的条目 | 合并 `summary` / `name` / `keywords` |
| 频率累计：合并后 `count = sum(counts)`（由代码做，不信策略返回值） | 决定 `difficulty` 取哪个 |
| 元数据维护：`updated_at = now`，`last_seen_at = max(...)` | 需要 LLM 归纳时自己调 `ctx.llm` |
| **结果校验**：① `id` 必须来自输入（不许凭空造）② 子类特有字段不得丢失 ③ 不得跨 `kind` 合并 ④ 数量不得增加 | 返回新的 `list[Knowledge]` |
| 落盘：整文件原子重写 | — |

第 ③④ 条是防「错误融合」的关键：`MistakeKnowledge.error_points` 不能被策略吞掉，`generic` 与 `mistake` 不能混成一条。

## 8. 动态上下文注入

`memory/prompt.py::render_block(records, query, config) -> str`

打分（纯字符串，无向量）：

```
score = 2.0 * topic_命中(query, topic)
      + 1.0 * 关键词重叠数(query, keywords) / max(1, len(keywords))
      + 0.5 * min(count, 5)
      + 1.0 * 新鲜度(last_seen_at 在 7 天内)
```

- `query` = 课的标题 + 当前题目题干 + 学生这句话（由 `Engine` 组好传入，`prompt.py` 不读课程）。
- 取 top-`inject_limit`(3)，总字符 ≤ `inject_max_chars`(600)，超出就截 `summary`、再砍 `keywords`。
- 输出形如：

```
【该学生的相关知识记忆】
- [错题] 线粒体与叶绿体功能区分（出现 2 次，最近 2026-01-02）
  描述：反复把 ATP 产生归到叶绿体
  要点：线粒体产 ATP；叶绿体做光合
```

- 作为**第二条 system 消息**插入，位置在 system 之后、历史之前；`history()` 与 DB 内容**逐字节不变**（有测试）。

## 9. 幂等与事务：三层网，全部复用现有机制

| 层 | 复用 | 效果 |
| --- | --- | --- |
| 失败轮次 | `_run_turn` 抛 `TurnFailed` → `commit_turn` 不执行 → 知识对象只活在局部变量里 | **失败轮次永不产生记忆**，零额外代码 |
| 重复请求 | `client_msg_id` 幂等：第二次请求在锁外直接返回缓存 `Reply`，不再执行工具/判分 | 不重复产生知识 |
| 落盘重放 | `id = sha1(f"{session_id}|{client_msg_id}|{seq}")[:16]`，确定性 | 同一批被重放两次，JSONL 里也只有一条 |

写入时机：**DB 提交成功之后**。宁可罕见丢一条，也不要重复一条——重复条目会污染注入上下文并让 `count` 虚高。

不引入 outbox 表：它换来跨介质 exactly-once，但要多一张表 + drain 流程 + 崩溃恢复测试（约 60 行），而这里的最坏后果只是「少一条可选记忆」。

## 10. 与笔试交付的隔离

| 手段 | 说明 |
| --- | --- |
| 默认关闭 | `Engine(...)` 不传 `memory` → 挂点全短路；原 162 例测试**一行不改**继续全绿 |
| 独立包 | 记忆逻辑全在 `learnflow/memory/`，不 import `engine`；`engine` 只认 `MemoryStore` 协议 |
| 独立测试 | `tests/test_knowledge_model.py` / `test_memory_store.py` / `test_memory_engine.py` / `test_memory_fusion.py` |
| 独立文档 | 本文件 + `docs/07-KNOWLEDGE-MEMORY-PLAN.md`（落地进度） |
| 独立提交 | 一组 `feat(memory): …` 提交；不打进原始版本 tag |

回归护栏（测试里显式断言）：

```python
assert engine.history(sid) == baseline_history     # 关掉记忆时历史不变
assert reply == baseline_reply
assert engine.state(sid) == baseline_state
```

## 11. 测试方案（约 30 例，全部 `ScriptedLLM`，不联网）

| 文件 | 覆盖点 | 数量 |
| --- | --- | --- |
| `test_knowledge_model.py` | 基类默认值；子类特化字段；`to_dict/from_dict` 往返；**子类往返不丢 `error_points`**；未知 `kind` 明确报错；老记录缺字段用默认值补齐；`register_knowledge` 拒绝非子类 | 9 |
| `test_memory_store.py` | 按学生+topic 落文件；`topic_slug` 清洗与碰撞；确定性 `id` 去重；坏行跳过；原子重写；`enabled=False` 全空转；跨实例读取 | 8 |
| `test_memory_engine.py` | 判错产一条且仅一条；判对不产；`TurnFailed` 不产；同 `client_msg_id` 重发不产；工具参数非法 → `rejected_tools` 且不落盘；记忆工具**不触发** `_advance`；注入块出现/不出现；关闭记忆时 `reply/state/history` 与基线完全相等 | 9 |
| `test_memory_fusion.py` | 未达阈值不触发；达阈值触发一次；`fusion=None` 走 identity；`@fusion` 注册 + 默认参数被 `fusion_params` 覆盖；`enabled=False` 跳过；策略返回非输入 id → 拒绝并保留原文件；策略丢失 `error_points` → 拒绝；不得跨 kind 合并 | 8 |

## 12. 里程碑与代码量

| 里程碑 | 内容 | 代码量 | 判据 |
| --- | --- | --- | --- |
| **M1 模型层** | `knowledge.py`：基类/子类/`KnowledgeSource`/类型注册表/dict 互转 | ≈110 行 | 9 例绿 |
| **M2 存储层** | `store.py`：`MemoryConfig`、分区路径、append/load/去重/原子重写 | ≈110 行 | 8 例绿 |
| **M3 引擎闭环** | 6 处挂点 + `_tool_names/_tool_specs` + `validate_tool_args` + `prompt.py` | ≈80 行（含 engine 18 行） | 9 例绿；原 162 例仍全绿 |
| **M4 融合骨架** | `fusion.py`：装饰器、`FusionContext`、`maybe_fuse`、结果校验、三层开关 | ≈50 行 | 8 例绿（策略用测试桩） |

合计 **≈350 行新增 + 18 行挂点**，零新依赖。

## 13. 明确留空、交给你实现的部分

1. **融合算法本体**：`@fusion("你的策略名", ...)` 修饰的 `FusionFn`。语义判断（哪些条目是重复的、`summary` 怎么重写、`difficulty` 取谁）全部由你定。
2. **是否在策略里调 LLM**：`FusionContext.llm` 已备好，`memory` 不预设任何 prompt。
3. **`difficulty` 推断规则**：占位实现是「同题第 1 次错=3、第 2 次=4、≥3 次=5」，规则由你覆盖。
4. **新增知识类型**：写一个 `@register_knowledge("definition")` 的 dataclass 即可，存储/注入自动兼容。

## 14. 两个待你拍板的点

1. **`record_knowledge` 的可见范围**：默认「所有步骤都可用」（学生自由提问时也能记），代价是模型可能在讲解步骤频繁调用。备选是「仅含 `grade_answer` 的步骤可用」。
2. **topic 由谁定**：模型给中文自由文本（当前设计，配 slug 清洗），还是代码从课程静态 tag 取（需要课程 JSON 加 `tags` 字段，但 `Question` 是冻结 dataclass，只能另存旁表）。当前按「模型给 + 代码校验」实现。
