# Knowledge Memory：最小化适配方案 v2（语义全交 LLM，代码只做三件事）

> 本版相对 v1 的核心变化：**不再新增工具**，改由「动态 System Prompt + 回复内结构化块」完成沉淀。
> 于是 `engine.py` 的挂点从 6 处降到 **4 处、约 12 行**，且完全不碰工具分派逻辑。
> 代码职责收敛为三件：**阈值控制、数据校验、持久化**。语义判断、知识提取、分类、归纳全部交给 LLM。

## 0. 结论先行

| 项 | 值 |
| --- | --- |
| 引擎挂点 | **4 处 / ≈12 行**（`__init__`、`_run_turn`、`handle_message`、`_build_messages`） |
| 新增代码 | `learnflow/memory/` 四个模块，**≈360 行**，纯标准库 |
| 额外模型调用 | **0 次**（沉淀在同一轮回复里顺带完成；只有「融合」是批处理时的一次独立调用） |
| 冻结文件 | `models.py` / `clock.py` / `llm.py` / `modes.py` / `storage.py` 全部不动 |
| 关闭开关 | `Engine(..., memory=None)` 时不产生任何行为差异，原 162 例测试逐字节不变 |

**一句话架构**：`Engine` 每轮照旧调模型；若记忆开启，则在 system prompt 里多两段（沉淀指导、已有知识），在回复文本里剥出结构化知识块并落盘。**模型既是讲解者，也是知识提取器。**

## 1. 与 v1 的差异（为什么更简单）

| 维度 | v1（工具驱动） | v2（Prompt 驱动，本版） |
| --- | --- | --- |
| 沉淀入口 | 新增 `record_knowledge` 工具 | **不新增工具**，靠回复内的结构化块 |
| 工具分派 | 要改 `_tool_names` / `_tool_specs` / `_execute` 三处 | **一处都不用改** |
| 触发语义 | 代码判 `grade_answer` 结果 → 决定记不记 | 代码只管「什么时候提示模型」；**记不记、记什么由模型判断** |
| 引擎挂点 | 6 处 ≈18 行 | **4 处 ≈12 行** |
| 模型调用 | 不增加 | 不增加 |
| 主要风险 | 模型不主动调工具就记不到 | 模型不遵守输出格式 → 靠容错解析兜底（解析失败=这一轮不记，不炸轮次） |

代价是「模型可能不按格式输出」。缓解手段有三条，成本都很低：

1. 沉淀指导里给**可直接照抄的示例**（few-shot 一例即可）；
2. 轮次阈值只在「到点的那几轮」注入指导，避免每轮都念格式拖长 prompt；
3. 解析失败静默忽略并计入 `parse_failures` 指标，**绝不让格式问题影响学生看到的回复**。

## 2. 数据模型（沿用 v1）

```python
@dataclass(frozen=True)
class Knowledge:
    id: str = ""                 # 确定性 ID = sha1(session|client_msg|seq)[:16]
    kind: str = "generic"        # 反序列化分派键
    topic: str = ""              # 中文 Topic，由模型自由生成（代码只清洗）
    name: str = ""               # 知识点名称
    summary: str = ""            # 综合知识描述
    keywords: tuple[str, ...] = ()
    count: int = 1               # 触发次数（代码维护）
    difficulty: int = 3          # 1–5
    created_at: str = ""         # 代码维护（来自注入的 Clock）
    updated_at: str = ""
    last_seen_at: str = ""
    source: KnowledgeSource = field(default_factory=KnowledgeSource)

@dataclass(frozen=True)
class MistakeKnowledge(Knowledge):
    kind: str = "mistake"
    error_points: tuple[str, ...] = ()   # 错误要点
    question_type: str = ""              # 题型

@dataclass(frozen=True)
class GenericKnowledge(Knowledge):
    kind: str = "generic"
```

- 类型注册表：`@register_knowledge("mistake")` / `@register_knowledge("generic")`；新增类型只加一个 dataclass。
- 序列化：`dataclasses.asdict()` + `kind`；反序列化按 `kind` 查表，未知 `kind` 明确报错（不静默降级）。
- 向后兼容：老记录缺字段 → dataclass 默认值补齐。

## 3. 沉淀机制：动态 Prompt + 结构化块

### 3.1 结构化输出协议

模型在**正常回复文本里**追加一到多个块：

```
（这里是给学生看的回复正文……）

<knowledge>
{"kind":"mistake","topic":"细胞器功能","name":"线粒体与叶绿体功能区分",
 "summary":"反复把 ATP 的产生归到叶绿体","keywords":["线粒体","叶绿体","ATP"],
 "error_points":["把光合作用与细胞呼吸的场所弄反","回答 cells-q4 时选了 C"],
 "question_type":"single_choice","difficulty":4}
</knowledge>
```

代码侧只做四步：**抽取 → JSON 解析 → schema 校验 → 从正文里剥离**。

### 3.2 两类触发

| 触发 | 由谁判定 | 代码做什么 |
| --- | --- | --- |
| **普通知识点** | 模型（是否值得长期记） | 在 `turn_count % summary_every(5) == 0` 的那一轮，把「知识总结与沉淀指导」拼进 system prompt；其余轮次不拼 |
| **错题知识点** | 模型（明确判断学生答错） | 无阈值：只要模型输出 `kind="mistake"` 的块就落盘；代码在校验时**不要求**是否真的判错 |
| **`grade_answer` 辅助信号**（可选） | 代码 → 提示模型 | 判分函数返回的 tool 结果末尾追加一句：`（这道题答错了。如果这次错误有长期记录价值，请按格式输出 kind=mistake 的知识块。）` | 

第三行是「`grade_answer` 仅作为可选辅助能力」的落地方式：**代码不替模型决定记不记，只把确定性事实（答错了）告诉模型**。模型可以选择不记（比如纯口误），也可以补充更细的错因。

> 为什么不用「代码直接记一条错题」：v1 那样做会产生「代码记一条 + 模型也记一条」的重复，且代码写的 `error_points` 只能是机械拼装（"选了 A，正确答案是 B"），没有长期记忆价值。交给模型总结，质量更高，代码只兜底校验。

### 3.3 解析与剥离

```python
_BLOCK = re.compile(r"<knowledge>\s*(\{.*?\})\s*</knowledge>", re.S)

def extract(text: str) -> tuple[str, list[Knowledge]]:
    """返回 (剥离后的回复, 校验通过的知识列表)。任何异常都只影响本块，不影响回复。"""
```

- 多块支持；单块解析失败只丢该块；
- 剥离后去掉多余空行，学生只看到正常回复；
- 回灌给模型的 assistant 消息也用剥离后的文本（避免模型被自己的格式块带偏）；
- 若模型整段输出混乱（比如块没闭合），正则不匹配 → 视为这一轮没有知识，静默跳过。

### 3.4 校验清单（代码唯一涉及语义边界的地方）

| 字段 | 规则 | 不合法时 |
| --- | --- | --- |
| `kind` | 必须在类型注册表里 | 丢弃该块 |
| `topic` | 非空，≤40 字符 | 丢弃该块 |
| `name` | 非空，≤60 字符 | 丢弃该块 |
| `summary` | 非空，≤300 字符 | 丢弃该块 |
| `keywords` | 字符串列表，≤8 条，每条 ≤30 字符 | 截断 |
| `difficulty` | 1–5 整数（`bool` 不算） | 回落为按 `count` 推断 |
| `error_points` | `kind=mistake` 时非空，≤5 条，每条 ≤120 字符 | 丢弃该块 |
| `question_type` | `kind=mistake` 时非空 | 回落为 `"unknown"` |
| 未知字段 | 一律忽略 | — |

## 4. Topic 分类：模型生成，代码只清洗与对齐

```python
def normalize_topic(raw: str, known: list[str]) -> str:
    """代码只做三件事：清空白/标点 → 与已有分类做归一化比对 → 未命中则新建或归入兜底。"""
```

- **slug**：保留中英文数字，其余替换为 `_`，截断 40 字符，用于文件路径。
- **已有分类匹配**：对 `known` 逐个做「去空格 / 去标点 / 小写」后比对；命中即复用已有写法（避免「细胞器功能」与「细胞器 功能」分裂成两个目录）。
- **兜底**：`topic` 无法识别（空、全标点、超长）→ 归入默认 `常见知识`。

> **需要你确认的一点**：如果严格按「未命中已有分类 → 归入常见知识」实现，分类就永远长不出新的（第一个新 topic 也进不了库）。建议放宽为：**「无法识别」进兜底；「可识别但未命中」新建分类**，并在记录里保留 `topic_raw` 便于后续融合时合并。下面按这个放宽版设计，若你坚持原意，只需去掉 `store.new_topic_policy` 那一个分支。

## 5. 融合：阈值触发 + 装饰器注册 + 策略留空

触发条件（**代码判**）：同一 topic 记忆数 ≥ `fuse_threshold`（默认 8）或距上次融合 ≥ `fuse_interval_days`（默认 7）。

```python
@fusion("你的策略名", max_merge=3, keep="highest_count")
def merge(items, ctx):
    """items: 该 topic 下的 Knowledge 列表
       ctx:   FusionContext(params, llm, clock, now, known_topics)"""
    ...                      # 去重 / 归类 / 重写 summary，由你实现（可调 ctx.llm）
    return items
```

- 注册表与开关沿用 v1 的设计：`fusion=None` → 走内置 `identity`（原样返回，永久不融合也不会报错）；`fusion_params` 覆盖装饰器默认参数；`@fusion(..., enabled=False)` 可整体停用某策略。
- **代码负责的客观元数据**（不由策略决定）：合并后 `count = sum(counts)`、`created_at = min(...)`、`updated_at = now`、`last_seen_at = max(...)`、`source` 保留为**最早来源 + 来源列表**。
- **结果校验**（防错误融合，硬闸门）：① `id` 必须来自输入 ② 子类特有字段（`error_points`/`question_type`）不得丢失 ③ 不得跨 `kind` 合并 ④ 条数不得增加。
- 落盘：整文件原子重写（`.tmp` → `os.replace`）。

融合是**唯一的额外 LLM 调用点**，且发生在批量维护时，不在学生回复路径上。

## 6. 动态注入

`memory/prompt.py` 提供两个独立组件，都由 `Engine` 显式拼进 system：

| 组件 | 何时拼 | 内容 |
| --- | --- | --- |
| `render_guidance(turn_count)` | `turn_count % 5 == 0` 或本轮检测到错题信号 | 「如何提取知识 + 输出格式 + 一个示例」，约 250 字符 |
| `render_knowledge(query, known)` | 每次（若存在相关记忆） | top-3 条相关知识，总长 ≤600 字符 |

- 打分：`2.0×topic 命中 + 1.0×关键词重叠率 + 0.5×min(count,5) + 1.0×新鲜度(7 天内)`（纯字符串，无向量）。
- 都是**追加的 system 段**，不改原 system、不改历史；`history()` 与 DB 内容逐字节不变。

## 7. 引擎挂点（4 处，≈12 行）

| # | 位置 | 改动 |
| --- | --- | --- |
| 1 | `engine.py` L40 `__init__` | 末尾加 `memory: MemoryStore \| None = None` |
| 2 | L170 `_run_turn` 内 | `last_text = response.text` → 若启用记忆，`last_text, found = self._memory.extract(response.text)`，`found` 并入本轮列表；回灌消息用剥离后的文本 |
| 3 | L144 `handle_message` | `commit_turn(...)` 成功之后 `self._memory.record(found, ...)` |
| 4 | L305 `_build_messages` | 在 `[system]` 之后按需 `append` 记忆块与沉淀指导两条 system 消息 |

**`_advance()`、`_tool_names()`、`_execute()` 一行都不改**——这是 v2 最大的收益：记忆彻底退化成「文本层旁路」，不碰状态机、不碰工具调度。

## 8. 幂等与事务（沿用三层网）

| 层 | 机制 | 效果 |
| --- | --- | --- |
| 失败轮次 | `TurnFailed` → `commit_turn` 不执行 → 知识对象只活在局部变量 | 失败轮次不产生记忆 |
| 重复请求 | `client_msg_id` 幂等：命中缓存 `Reply` 时不再执行 `_run_turn` | 不重复提取 |
| 落盘重放 | `id = sha1(session|client_msg|seq)[:16]`，确定性 | 重放两次也只有一个 ID |

写入时机：**DB 提交成功之后**。宁可罕见丢一条，不要重复一条（重复会污染注入、虚高 `count`）。

## 9. 隔离与测试（约 26 例，全部 ScriptedLLM）

| 文件 | 覆盖点 | 数量 |
| --- | --- | --- |
| `test_knowledge_model.py` | 基类/子类往返；`extract` 单块多块；块未闭合不匹配；JSON 坏 → 丢块保回复；剥离后无残留标签；未知 kind 报错；缺字段补默认值 | 8 |
| `test_memory_store.py` | 按 student/topic 落盘；slug 清洗与碰撞；topic 归一化复用；无法识别 → 常见知识；确定性去重；坏行跳过；原子重写；`enabled=False` 空转 | 8 |
| `test_memory_engine.py` | 阈值轮才注入指导；非阈值轮不注入；错题块立刻落盘（不等阈值）；`TurnFailed` 不落盘；同 `client_msg_id` 不重复；关闭记忆时 `reply/state/history` 与基线逐字段相等；注入块出现/不出现；`grade_answer` 辅助提示只加在判错时 | 8 |
| `test_memory_fusion.py` | 未达阈值不触发；达阈值触发一次；`fusion=None` 走 identity；参数覆盖装饰器默认；`enabled=False` 跳过；策略造 id / 丢 `error_points` / 跨 kind → 被拒并保留原文件 | 6 |

回归护栏（写在测试里）：关掉记忆后 `reply / state / history` 必须与不传 `memory` 时**完全相等**。

## 10. 里程碑与代码量

| 里程碑 | 内容 | 代码量 |
| --- | --- | --- |
| **M1 模型层** | `knowledge.py`：基类/子类/注册表/dict 互转 + `extract` 解析与剥离 | ≈140 行 |
| **M2 存储层** | `store.py`：`MemoryConfig`、分区路径、topic 归一化、append/load/去重/原子重写 | ≈110 行 |
| **M3 引擎闭环** | 4 处挂点 + `prompt.py`（沉淀指导 + 注入渲染） | ≈60 行 + 引擎 12 行 |
| **M4 融合骨架** | `fusion.py`：装饰器、`FusionContext`、阈值触发、结果校验、三层开关 | ≈50 行 |

合计 **≈360 行新增 + 12 行挂点**，零新依赖。

## 11. 留给你实现的部分

1. **融合策略本体** `@fusion(...)`：去重判定、归类、`summary` 重写（可调 `ctx.llm`）。
2. **`difficulty` 推断规则**：占位为「同题第 1 次=3、第 2 次=4、≥3 次=5」。
3. **沉淀指导的具体措辞**：`prompt.py` 里留一个 `GUIDANCE_TEMPLATE` 常量，措辞调优是你的主场。
4. **新增知识类型**：写一个 `@register_knowledge("...")` 的 dataclass 即可，存储/注入自动兼容。

## 12. 三个待你确认的点

1. **topic 兜底**：严格版（未命中即进「常见知识」，分类永不增长）vs 放宽版（未命中即新建分类，仅无法识别时兜底）。**建议放宽**。
2. **`grade_answer` 辅助信号的措辞**：是否允许在判错的 tool 结果里追加一句"若值得记录请按格式输出"。**建议允许**（这是「可选辅助」最有价值的用法）。
3. **剥离策略**：知识块从学生可见回复中移除（建议），还是保留原始文本便于调试（会污染体验）。
