# 三个 Agent 内核优化方向（只做设计分析，不进入笔试交付范围）

> 前提：V0.5 已通过原始需求验收（162 例全绿）。下面三个方向都满足一条硬约束——
> **不推翻现有三层架构，只在既有扩展点上加装**。凡是需要改动 `Engine.handle_message`
> 主循环内部逻辑的方案，都在这里被主动否掉了。

## 方向一：错题记忆沉淀与薄弱点画像（推荐先做）

### 业务价值
现在每次会话结束，学习痕迹就冻结在 `messages` 里，下次开新会话等于从零开始。把「错哪道题、错在哪个知识点、偏好听讲还是做题」沉淀下来，最直接的收益是：新会话的第一步就能跳过学生已经掌握的内容，也能让 `explain` 的讲解带上「上次你在这类题上错了」的上下文。这是所有学习产品里 ROI 最高的记忆，因为它的数据**已经在库里**（`turns` + `messages` + `sessions`）。

### 核心思路
不改主循环，只在两个边界上加装：

- **写入边界（会话结束/每次 turn 提交后）**：从本轮的工具结果里抽事件，不做 LLM 调用，纯规则：
  ```json
  {"student_id":"s1","lesson_id":"cells",
   "answered":{"cells-q1":{"right":1,"wrong":2,"last":"2026-01-01T00:00:00Z"}},
   "weak_tags":["细胞结构/细胞器功能"],
   "pref":{"explain_then_test":0.7,"questions_per_session":6},
   "updated_at":"..."}
  ```
  `wrong_count` 直接来自 `_grade_answer` 的判分结果，`weak_tags` 由题目的静态 tag（课程 JSON 里加一个 `tags` 字段即可）聚合，**不需要模型参与**。
- **读取边界（`_build_messages` 里 system prompt 之后）**：注入一段「学习者画像」文本（≤200 token），内容只有三件事：薄弱知识点、已掌握题号、偏好。

接口只有一个新增协议，方便以后换存储：
```python
class MemoryProvider(Protocol):
    def snapshot(self, student_id: str, lesson_id: str) -> dict: ...
    def record(self, student_id: str, lesson_id: str, event: dict) -> None: ...
```

### 复用现有架构的位置
| 复用点 | 用法 |
| --- | --- |
| `Store` 协议 | 加一张 `learner_memory` 表（SQLite）/ 一个 JSON 文件，与现有双后端对齐 |
| `MsgRow` + `turns` 的主键 | 「已处理到哪一轮」用 `(session_id, client_msg_id)` 天然去重，记忆不会重复累计 |
| `_build_messages()` | 唯一注入点，一行调用 |
| `_grade_answer()` | 判分结果直接当事件源，不重新推断 |
| `ScriptedLLM` | 记忆相关的行为全部可脚本化回归 |

### 最小 MVP 成本
**0.5–1 人天**：新增 `learnflow/memory.py`（≈120 行：`JsonMemory` + 事件抽取 + 画像渲染），`Engine.__init__` 加一个可选 `memory: MemoryProvider | None = None`（`None` 时行为与现在**完全一致**，保证不回归），`_build_messages` 加 3 行。测试 ≈15 例。

### 风险
- 画像进入 system prompt 会改变模型行为 → 必须在 `ScriptedLLM` 回放里固定「注入内容」，否则回放不稳定。
- 记忆与 `lesson_id` 强绑定的话跨课无用；MVP 阶段允许弱化，只按 `student_id` 聚合 tag 维度。

---

## 方向二：学习材料 → 结构化学习任务拆解

### 业务价值
题目一只做到了「按给定课程学」。真实产品里学生上传的是 20–300 页 PDF，第一步必须是「材料变成课」。这一步做不好，后面所有学习方式都无米下锅。它也是唯一能显著提升**首次可学时间**（题目一要求 1 分钟内能开始第一课）的环节。

### 核心思路
用模型产出**结构化中间态**，代码负责校验与降级——和现在 `load_mode` 的思路完全一致（模型生成 → 代码校验 → 不合格拒绝/降级）：

```json
{"material_id":"m_7f3a","title":"细胞生物学讲义",
 "lessons":[{"id":"l1","title":"细胞的结构","source_pages":[3,18],
             "content":"…","key_points":["…"],
             "questions":[{"id":"l1-q1","prompt":"…","options":["…"],"answer":"B",
                           "tags":["细胞器功能"],"source_page":5}]}]}
```

三道闸门，逐级降级而不是直接失败：
1. **JSON Schema 校验**（结构、`answer∈A–D`、`options` 长度 4、`source_page` 落在材料页范围内、`lessons` 非空）；
2. **语义兜底**：题干与选项重复/空值、`source_pages` 越界 → 该题丢弃，不整篇失败；
3. **降级策略**：若有效题数 < 阈值，退回「分块摘要 + 无题目」的只读课程（`tools=["explain"]` 的极简 `Mode`），保证学生**至少能开始学**。

关键取舍：**拆解产物必须是现有 `Course`/`Lesson`/`Question` 数据类**。这样 `Engine` 一行都不用改——这是本方向最重要的架构约束。

### 复用现有架构的位置
| 复用点 | 用法 |
| --- | --- |
| `Course.from_dict` / `Course.load` | 拆解产物直接落成同一格式，`Engine` 零改动 |
| `load_mode` 的校验风格 | schema 校验器照抄「一次性全量 + 带定位报错」的写法 |
| `client_msg_id` 幂等模式 | 拆解任务键 = `material_hash`，同一份材料提交两次只产出一份课程 |
| `Store` 双后端 | 课程快照写入同一个 `db_path`，测试可直接复用 `store_factory` |

### 最小 MVP 成本
**1–2 人天**：新增 `learnflow/authoring.py`（≈200 行：prompt 组装、`build_course(pages, llm) -> Course`、schema 校验、降级）。**建议先只处理纯文本/txt 与已抽好文本的 PDF**，不做版面解析。测试 ≈20 例（重点在 schema 校验与降级路径，全部用 `ScriptedLLM`）。

### 风险
- 300 页一次性塞进模型不现实 → 必须分块 + 每块产出一节课 + 全局去重合并；这部分才是真正的工作量。
- 拆分质量不可测 → 用「抽 5 节课人工标注 + 回归固定 prompt 版本 + 记录每次拆解的 schema 通过率」当指标，不要追求自动评分。

---

## 方向三：自适应学习路径（在状态机之上加一层「策略」，不动推进器）

### 业务价值
现在学习方式是学生选的、固定的。真实产品里更常见的是：系统根据「本课已答对 3 题、错 2 题、上次复习隔了 6 天」自动决定「该多练还是该讲」。这是留存的关键抓手，也是最容易做崩——一旦模型在 turn 内随意改流程，可控性就没了。

### 核心思路：**自适应 = 在会话边界上换配置，不是在一轮之内改规则**

- **策略层只在两个时机运行**：`start_session` 之前（选一个初始 `Mode`）、以及会话达到某个 `step` 时（决定是否切换到另一份 `Mode` 继续）。
- **策略的输出必须是「一份合法的 `Mode`（或一个已有 `Mode` 的名字）」**，仍然要过 `load_mode` 的同一道校验。于是：
  - 推进逻辑仍然只有 `_advance()` 一个真相来源；
  - 自适应的结果**可在配置层被审计**（面试时可以现场展示「这次为什么进 practice」）；
  - 模型幻觉产出的非法流程会被当场的 schema 校验拦掉，回落预设 `course`。
- 输入是方向一的画像 + 当前 `SessionState`，输出是一个 `Mode`：
  ```python
  class Policy(Protocol):
      def choose(self, state: SessionState, memory: dict) -> Mode: ...
  ```
  最省事的 MVP 甚至不需要模型：写一个 `RuleBasedPolicy`（`correct_rate > 0.8` → `pretest` 直通 `done`；`< 0.4` → `course` 加强 practice 规则 `correct_count: 1`），**纯代码、可单测、行为确定**。

### 复用现有架构的位置
| 复用点 | 用法 |
| --- | --- |
| `Mode` 是纯数据 + `load_mode` 全量校验 | 策略的产物天然被校验，非法即拒绝 |
| `_advance()` 单一转移点 | 完全不动，自适应不引入第二套推进逻辑 |
| `SessionRow.mode` | 已是持久字段，切换方式 = 更新这一列（+ 记一条 `mode_switched` 事件） |
| `ScriptedLLM` | 策略相关的行为同样可回放回归 |

### 最小 MVP 成本
**1 人天**：新增 `learnflow/policy.py`（≈150 行：`RuleBasedPolicy` + 一个 `LLMPolicy` 骨架），`Engine.start_session` 加一个可选 `policy` 参数。测试 ≈12 例（重点：策略产物非法时回落、切换后计数与 `asked` 语义正确）。**先只做「会话开始时选方式」，不做轮内切换**，风险最小、演示效果已经足够。

### 风险
- 「中途切换方式」会引出「计数是否清零、`asked` 是否继承」的语义问题 → MVP 阶段明确：**切换视为新会话阶段，计数清零、`asked` 继承**（题库不重来）。
- 策略若依赖模型，会引入一次额外调用（3–10 秒）→ 只允许在 `start_session` 时调用，不允许在每轮调用。

---

## 三个方向的优先级建议

| 方向 | 业务价值 | 成本 | 风险 | 建议顺序 |
| --- | --- | --- | --- | --- |
| 错题记忆 | 高 | 0.5–1 天 | 低 | **① 先做**（数据已在库里，注入点只有一处） |
| 材料拆解 | 高（补齐产品闭环） | 1–2 天 | 中（分块合并才是真工作量） | ② |
| 自适应路径 | 中高（影响留存） | 1 天 | 中（语义边界多） | ③（依赖 ① 的画像） |

三者共同的架构承诺：**都不新增「第二套推进逻辑」**。记忆只改 prompt 输入，拆解只产出既有数据类，自适应只产出既有 `Mode`。这也是本次实现里「业务层与 Harness 层解耦」这条设计的直接兑现——扩展成本可以按「加一个模块 + 一个可选参数」来估，而不是按「重构引擎」来估。
