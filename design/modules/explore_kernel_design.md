# GUI 状态探索内核重新设计（explore kernel）

日期：2026-07-26（初稿 2026-07-25）
状态：设计已确认，待实现
目标读者：实现者（codex）。本文自包含，实现前不需要读旧 `visual_traversal` 的设计文档。

## 0. 怎么读这份文档

全文只有一条核心主张，其余都是它的推论：

> **探索与判断属于 VLM；框架只负责如实测量、准确呈现、忠实记录。**

按这个顺序读：

1. **§3.2 职责边界** 与 **§3.3 测量呈现原则** —— 这两节是判据。实现中任何拿不准的地方，回到这两节。
2. **§4 Ledger** —— 框架"记什么"。三层结构（页面／区域／按钮）是全局去重的载体；§4.8 的置信度是
   "不确定该不该记"时的出口。
3. **§5 Toolbox** —— 框架"能做什么"。§5.3 是成本控制。
4. **§6 Loop** —— 框架"什么时候把控制权交给 VLM"。
5. **§9 真机约束** —— C1–C17，别破坏它们。注意读 §9.2 末尾的「读法说明」：表里的数值是测试输入，
   不是代码阈值。

实现顺序建议见 §10。三层测试见 §8，其中 Ledger 层必须先完整通过 —— 它不依赖模型和环境，是唯一
能完全离线保证正确性的部分。

## 1. 背景与问题

现有 `gui_rewalk/src/core/visual_traversal/` 共约 26k 行，`visual_engine.py` 单文件 3528 行。
`design/CURRENT_FRAMEWORK.md` 的 §4「跨模块不变量」有约 300 行散文式规则，每一条都是一次真机
踩坑后追加的补丁。

这些规则最终落在 `visual_engine.py` / `runtime/landing.py` / `runtime/scheduling.py` /
`navigation/router.py` 的命令式控制流中。结构性后果有三个：

1. **没有单一的决策核。** "下一步做什么"从十几处 if 分支涌现，不可枚举、不可单测。
2. **知识与过程混在一起。** 去重规则写在遍历流程里，而不是写在一个纯数据结构上。
3. **"未知情况"没有一等公民表示。** 观察不确定时唯一出口是 fail closed，没有降级／挂起／
   事后重试的通用机制。

因此每遇到一个设计时没预想到的情况，运行就中止或该节点作废。这是本次重新设计要解决的核心问题。

## 2. 设计决策（已确认，不再重开）

| 决策 | 结论 |
|---|---|
| 改造范围 | 新内核 + 复用旧组件。新建 `explore/`，不改动 `visual_traversal/`。 |
| 权力边界 | 放权给模型（agent 主导）。框架只做记账、身份分配、提供工具。 |
| 动作空间 | 完整平台原生动作（点击／输入／滚动／手势／返回／长按），不再只开 CLICK。 |
| 安全边界 | 快照兑回，完全放开。不再按 `category/risk` 硬 veto 破坏性动作。 |
| 去重粒度 | 区域身份全局唯一；"探过"按 `(page, region, target)` 三元组记账；agent 可申请重探。 |
| 完成定义 | 账本为准，无特殊完成证书。每个三元组都有一个结局。 |
| 控制流形态 | 工具循环：agent 拿工具自己跑一段（episode）。 |
| 物理测量的判决权 | 框架**测**，VLM**判**。工具返回原始数值与全部候选，不返回布尔结论（§3.3）。 |
| 不确定观察的处置 | 由 VLM 给每条事实一个置信度；`PROVISIONAL` 记录但不参与推理（§4.8）。 |

保留 **页面 → 区域 → 按钮** 三层结构，它是全局去重的载体。

## 3. 总体架构

新内核位于 `gui_rewalk/src/core/explore/`，四个部件，依赖方向严格单向：

```
Loop  ──uses──>  Toolbox  ──wraps──>  现有已验证组件
 │                                    (perception / grounding / stitch / env)
 └──reads──>  Ledger  <──writes──  Recorder
              (纯数据 + 纯函数，仅依赖 stdlib)
```

约束：

- **Ledger 零依赖。** 除 stdlib 外不 import 任何东西（不碰 numpy／PIL／模型／环境）。可完全离线
  单测，可从 JSON 无损重建。
- **Recorder 是账本唯一写入口。** "什么能被记为事实"集中在一处。
- **Toolbox 无状态。** 每个工具签名固定，返回结构化结果（含失败原因）。不读账本、不做策略判断。
  它是唯一碰环境和模型的地方。
- **Loop 极薄**（目标 ≤200 行）：挑目标 → 起 episode → 交给 agent → 落账 → 下一个。只管
  episode 边界与预算。

`visual_engine.py` 不被重构，而是被绕过。它内部有价值的感知／滚动／定位组件直接进 Toolbox。

### 3.1 目录结构

```
gui_rewalk/src/core/explore/
  ledger/
    models.py        # Page / Region / Target / Fact 数据类
    ledger.py        # Ledger 容器 + 查询函数
    queries.py       # 未探目标选取、覆盖统计、摘要生成
    serde.py         # JSON 读写与版本迁移
  toolbox/
    protocol.py      # ToolResult / ToolError 与工具签名 Protocol
    observe.py       # 感知工具（包装 VisualPerception）
    interact.py      # locate / act（包装 grounding + env.step）
    scroll.py        # scroll_region（包装 stitch）
    navigate.py      # route_to（沿账本已验证边导航）
    snapshot.py      # checkpoint / revert（包装 env save_state/revert）
  loop/
    runner.py        # 主循环
    episode.py       # 单个 episode 的执行与预算
    budget.py        # token/轮数/无进展 计数
  recorder/
    recorder.py      # 工具结果与 agent 结论 → 账本事实
  agent/
    prompts.py       # 探索指引（原不变量的去代码化承载处）
    contracts.py     # agent 工具调用与结论的 JSON schema
  run_explore.py     # CLI 入口
```

### 3.2 职责边界（框架 vs VLM）

这是全文的第一原则，其余各节都是它的推论：**探索能力全部属于 VLM；框架只做动作映射、信息记录、上下文提供。**

| 类别 | 谁做 | 具体内容 |
|---|---|---|
| 语义判断 | **VLM** | 页面是否同一、区域是否对应、按钮语义与类型、是否只读、是否同组备选、下一步做什么、何时结束 episode |
| 动作映射 | 框架 | 把 VLM 的目标引用与动作意图翻译成平台原生事件：定位 → 当前帧坐标 → `env.step`；手势跨度与步数换算；归一化坐标反算 |
| 信息记录 | 框架 | 身份 ID 分配、三元组账本、事实流 append、去重传播、覆盖报告 |
| 上下文提供 | 框架 | 最新截图、当前页面已知区域与按钮清单、本 episode 历史摘要、工具清单与调用 schema |
| 物理测量 | 框架**测**，VLM**判** | 框架只负责算出数值（像素位移相关性、几何越界量、帧哈希是否相同）并如实呈现；"这个数值意味着什么"归 VLM。框架不得把测量值折叠成布尔结论后再喂给 VLM（见 §3.3） |
| 信息是否入账 | **VLM** | 观察不确定时，由 VLM 决定该事实是登记、标为待定、还是不登记（见 §3.3 与 §4.8） |
| 预算与安全 | 框架 | episode 轮数与 token 上限、快照 checkpoint／revert |

**实现期自检规则**：框架代码里不允许出现形如"若按钮名包含 X 则…""若元素数少于 N 则判为过场页""若 `category == destructive` 则跳过"的分支。这类判断要么改为消费 VLM 输出的字段，要么根本不需要存在。旧框架的 `_GENERIC_BUTTONS` 黑名单、`category/risk` veto、`navigation/frontier.py` 的候选筛选规则全部属于此列，一律不移植。

一句话判据：**框架可以报告"这两个像素带的位移相关性是 0.353"，不可以断定"所以这不是同一个滚动面"。**

### 3.3 测量呈现原则：不把数值折叠成结论

C1–C17 里的数值（位移相关性、Hamming 距离、几何越界像素、批次大小）在真机上都不稳定 —— 它们是
连续量，阈值切在哪里都会有反例。旧框架的做法是把它们折叠成布尔结论（`scroll_stalled`、
`surface_changed`、`same=false`）再驱动控制流，于是每次遇到反例就只能改阈值或加补丁分支。这正是
用户指出的"不稳定"的根源。

新内核的做法：**框架测量，如实呈现原始数值与备选解释，由 VLM 判断。**

具体规定：

1. **工具返回测量值，不返回判决。** `ToolResult.data` 里给的是 `shift_px`、`correlation`、
   `overflow_px`、`frame_hash_equal` 这类原始量，以及框架已经试过的**每一个**候选方案及其各自的
   测量结果。不允许只返回胜出者。
2. **多解并呈。** 以 C1 为例：整框相关性 0.353、合并上方相邻容器后 0.947、去除固定边带后 0.61 —— 
   三个候选连同各自数值一起进 agent 上下文，由 VLM 选用哪个物理视口并说明理由。框架不预先排序，
   也不因某个数值"够高"就替 VLM 决定。
3. **没有隐式阈值。** 框架内不得存在"相关性 > 0.55 即视为连续"这类常数。若某个数值确实需要一条
   参考线（例如让 VLM 知道经验上 0.9 以上很可信），把它写在 `agent/prompts.py` 的探索指引里，
   **作为给 VLM 的提示文本**，而不是代码里的比较运算。提示可以随真机数据迭代，代码分支不能。
4. **唯一例外**：`ElementMatcher` 的 pHash 距离（≤12）保留为代码常数。它服务于 YOLO/OCR 框的
   像素抖动吸收，输出的是同一节点内元素 uid 的稳定性，不进入任何身份、导航或去重决策。§4.6
   已说明这是内核中唯一的数值阈值。

这条原则的代价是 agent 上下文变长（每次滚动多出几十 token 的测量表）与 VLM 判错的可能。收益是
**遇到没预想到的情况时，出口是改 prompt 而不是改阈值** —— 这是本次重新设计的核心目标。

## 4. Ledger：三层知识模型

### 4.1 Page（页面）

一个界面。身份由框架分配，一旦分配不因后续观察改写。

```python
@dataclass
class Page:
    page_id: str                  # 框架分配，稳定
    name: str                     # 人类可读，仅用于检索与图可读性
    variant_facts: dict[str, str] # 可选：区分同一页面的不同功能状态（如某开关的当前值）
    screenshot_ref: str           # node_artifacts 下的截图路径，身份锚点
    surface_kind: str             # page | dialog | popup | menu | sheet
    first_seen_episode: str
```

`variant_facts` 为空表示该页面只有一个已知状态。不同 `variant_facts` 属于同一 `page_id`，
但是不同的可路由目标。**variant 不是第四层结构**，它只是 page 的限定符；区域与按钮都挂在
`page_id` 上。

**`state_key` 定义**：`state_key = page_id` 当 `variant_facts` 为空，否则
`state_key = f"{page_id}@{variant_signature}"`，其中 `variant_signature` 是 `variant_facts`
按键名排序后的稳定哈希。`state_key` 是 `route_to` 的唯一寻址单位。Ledger 提供
`ledger.state_key_of(page_id, variant_facts)` 作为唯一计算入口，其他地方不得自行拼接。

### 4.2 Region（区域）

界面里的一块功能区。**身份全局唯一，跨页面共享。**

```python
@dataclass
class Region:
    region_id: str            # 框架分配，全局唯一
    name: str                 # 人类可读，如 "左侧导航栏"
    member_names: set[str]    # 已知成员按钮名（用于身份匹配）
    seen_on: set[str]         # 出现过它的 page_id 集合
    scrollable: bool
    long_image_ref: str | None    # 滚动完整后的长图
    scroll_complete: bool
```

**区域身份不用字符串相似度判定。** 它由 VLM 在两个界面各自**已登记的区块表**之间做一次
成对对应（`toolbox.correspond_regions`），框架只记录映射结果。完整理由见 §4.6：名称重叠度是
硬编码启发式，在真实 GUI 上既会假合并也会漏合并；现有框架已经明令禁止"枚举 raw inventory
做同名匹配"。

对应流程（**必须在页面身份确认之后**）：

1. 当前观察的区块先得到请求内临时标签（`B1`、`B2`…）。这些标签只在本次请求内有效。
2. 取当前 `page_id` 的**邻居页面**（候选顺序见 §4.5）中已登记的区块表。
3. 把两边的区块表（每个区块含名称 + 其直接包含的完整目标名单）交给 VLM 做成对对应，
   输出哪些是同一区域。**要求整个功能区与完整目标集都对应，部分词语或目标重叠不算同一区域。**
4. 对应上的沿用已有 `region_id`；没对应上的由框架 mint 新 `region_id`。

`region_id` 一经分配不因后续观察改写。只能通过 `Recorder.extend_region` 追加成员，或通过
一条显式 `regions_merged` 事实合并（需带 VLM 对应结果作证据）。VLM 从不生成或改写 `region_id`
—— 它只在本次请求的候选之间作映射，身份归框架。

**相邻区块合并**（滚动场景，从现有框架继承）：若一个语义区块在首次滚动后失去纵向连续性，
框架用首滑前后的像素位移检查**与它纵向相邻的上方区块**；只有当更大的合并候选框恢复出可信的
共同位移时，才把该合并范围作为本次的物理滚动视口。这是像素运动证据，不是名称或位置规则。
同理，若语义框把固定的顶部/底部交互框架与内部移动内容一起包住，只有去除固定边带后的内容
恢复强纵向位移时，才把内部范围作为物理滚动视口。

### 4.3 Target（按钮 occurrence）

记账单位是三元组 `(page_id, region_id, target_key)`。

```python
@dataclass
class Target:
    page_id: str
    region_id: str
    target_key: str        # 规范化后的按钮名（小写、折叠空白/下划线/连字符）
    display_name: str      # 原始名称
    outcome: Outcome
    outcome_reason: str    # 非 EXPLORED 时必填
    evidence: list[str]    # 相关 fact_id
    landing_page_id: str | None   # 已探且导致跳转时的落地页面
```

```python
class Outcome(StrEnum):
    UNEXPLORED = "unexplored"
    EXPLORED   = "explored"      # 真实执行过动作并验证了落地
    COVERED_BY = "covered_by"    # 被同组/同区域的代表按钮覆盖，reason 记代表引用
    READONLY   = "readonly"      # 只读标签/图形，无可执行语义
    UNREACHABLE = "unreachable"  # 点不到，reason 记具体失败类型
    BUDGET_STOP = "budget_stop"  # 预算耗尽未探，可在下轮重开
```

`target_key` 只是**账本内的记录键**（同一 region 内唯一化），不是身份判据。它的输入必须是已经过 VLM 映射的名称；不得拿它跨 region 或跨 page 做同名匹配来推断"是同一个按钮"——那是 §4.2 区域对应的职责。规范化只吸收大小写与空白差异，不做语义合并。

`UNREACHABLE` 与 `BUDGET_STOP` 的区别：前者是已尝试并留下失败证据的结论，后者只是没排上。
resume 时 `BUDGET_STOP` 自动重开，`UNREACHABLE` 保留但可被 agent 申请重探。

### 4.4 全局去重的落地

同一个按钮在多个页面上出现（如"左侧导航栏 / 网络"在 20 个页面都有），行为是：

1. 区域 `region_id` 全局唯一，20 个页面的 `seen_on` 都含这个区域。
2. 三元组记账仍然是 20 条独立 Target 记录。
3. 当一条 `target_resolved(EXPLORED)` 事实落账时，**Recorder** 立即把其余页面上同一
   `(region_id, target_key)` 的 `UNEXPLORED` 记录写为 `COVERED_BY`，
   `outcome_reason = "region_global_dedup:<已探的 page_id>"`。去重是写入时传播，不是查询时
   副作用 —— `queries` 保持纯函数。
4. agent 可以写一条 `retry_requested` 事实申请重探，必须带理由文本。重探后该三元组独立记
   `EXPLORED`，并在证据里保留两次落地对比。

这样既省掉绝大部分重复步数，又不把"同一按钮在不同页面行为不同"这种情况变成盲区。

### 4.5 身份判定：邻居比较法（页面）

**页面身份不用集合相似度、不用按钮集合匹配、不用 pHash 排序。** 它是"邻居优先的候选枚举 +
成对视觉裁判"，从现有框架继承（现有实现见 `prompts/identity_candidates.py`）：

1. **候选顺序由图结构给出，先近后远。** 先取 source 页面自身及其全部 verified 前驱/后继；
   这批都配不上，才扩展为所有已登记页面。这就是"邻居比较"——绝大多数落地页就在来源的邻居里，
   因此正常情况下只需极少次比较。
2. **先按文本描述挑一个可能候选。** 用各节点已登记的可分性描述让 VLM 选一个最可能项
   （对应现有 `build_page_candidate_selection_prompt`）。这一步只是缩小范围，不是判定。
3. **再做成对视觉裁判。** 把该候选的**登记完整截图**与**当前完整截图**两张图交给 VLM 判同否
   （对应现有 `build_pair_page_identity_prompt`）。不匹配就取下一个候选，直到命中或全部排除。
   不能因为名称抖动、候选不唯一或首选错误就直接返回 `NEW`。
4. **裁判的判据**：围绕最前景、当前拥有交互的活跃界面及其功能入口。临时消息、动态内容、时间、
   数据变化和轻微视觉差异不影响匹配。**同一页面或同一独立滚动容器的不同视口位置仍是同一界面**，
   即使两图当前显示的条目子集不相交 —— 只有能由同一容器内滚动解释的差异适用此规则，新增前景
   surface 或真正改变功能组织仍判为不同界面。
5. **撞名处理**：新界面与已有界面同名时，先逐张与当前截图做上述视觉比较；命中就复用已有身份。
   全部不同才用两张截图重写各自的功能名称（对应现有 `build_page_name_disambiguation_prompt`）。
   名称只用于检索和可读性，`page_id` 不变。

**pHash 的唯一合法用途**是节点内元素层：吸收 YOLO/OCR 框抖动、保持滚动不变的元素 uid
（现有 `state/matching.py` 的 `ElementMatcher`，Hamming 距离 ≤12）。规范化像素严格相同且唯一的
截图哈希可以直接命中页面，但 **pHash 不参与页面候选排序、筛选或合并**。

### 4.6 为什么不用相似度阈值

值得写下来，因为这是最容易被"简化"掉的一条：

- 名称重叠度是硬编码启发式。真实 GUI 上它两头都错 —— 共享侧栏在不同页面显示的条目子集不同
  （滚动位置、权限、动态内容）会**漏合并**；两个只有通用 chrome（返回/更多/搜索）的过场页会
  **假合并**。现有框架为此专门维护了一份 `_GENERIC_BUTTONS` 黑名单来打补丁，那正是启发式失效的
  症状。
- 现有框架已明令禁止这条路径：*"不得先枚举当前 raw inventory 再做字符串同名匹配"*，且
  *"未经映射的原始措辞不能参与去重、路由、页面合并或覆盖传播"*。
- 语义判断交给 VLM、身份分配留给框架，两者职责不混：VLM 只在本次请求的候选之间作映射，
  从不生成或改写持久 ID。这样"没预想到的情况"落在 VLM 的语义判断里（可以靠 prompt 迭代），
  而不是落在一个需要改阈值的代码分支里。

因此内核中**没有任何身份判定阈值常量**。唯一保留的数值阈值是 `ElementMatcher` 的 pHash 距离，
它服务于像素抖动吸收，不服务于身份语义。

### 4.7 Fact（事实流）

账本的所有内容都由 append-only 的事实流派生。Page/Region/Target 是事实流的物化视图。

```python
@dataclass
class Fact:
    fact_id: str
    episode_id: str
    kind: FactKind
    payload: dict          # 按 kind 定 schema
    artifacts: list[str]   # 截图等证据路径
    seq: int               # 单调递增
```

`FactKind` 至少包含：`page_observed`、`region_observed`、`region_extended`、`regions_merged`、
`target_observed`、`action_attempted`、`landing_identified`、`target_resolved`、
`retry_requested`、`checkpoint_taken`、`reverted`、`episode_ended`、`identity_ruled_out`、
`fact_superseded`。

`identity_ruled_out` 是 §5.3 调用短路的载体：payload 记 `(frame_hash, candidate_page_id, reason)`，
表示这两者已被成对裁判判为不同，此后不再重判。它是"负结论也是事实"的体现 —— 把否决持久化，
而不是让每个 episode 重新付一次否决的代价。

事实流是 resume 与离线重放的唯一依据。重建账本 = 按 `seq` 重放全部事实。

### 4.8 观察置信度：VLM 决定信息怎样保存

前面各节假定观察是确定的。真机上不是 —— 一次感知可能漏项（C17）、一帧可能不连贯（C4）、一个区域
可能只滚了一半（C5）。旧框架此时只有两个出口：当成事实登记（于是错的东西进了图，如 C14 的重复
State），或者 fail closed（于是节点作废）。

新内核给"不确定"一个一等公民表示。每条 Fact 带一个由 **VLM 给出**的置信度：

```python
class Confidence(StrEnum):
    CONFIRMED   = "confirmed"     # 观察充分，直接进账本
    PROVISIONAL = "provisional"   # 记下来但不作为后续推理依据，待再次观察升级或推翻
    REJECTED    = "rejected"      # 不登记为知识，只留证据供审计
```

```python
@dataclass
class Fact:
    ...
    confidence: Confidence
    confidence_reason: str    # 非 CONFIRMED 时必填，VLM 的原话
```

规则：

1. **置信度由 VLM 判定，不由框架推断。** 工具把测量值与候选解释交给 VLM（§3.3），VLM 在返回结论时
   一并给出置信度与理由。框架不得根据"元素数少于 N""相关性低于 X"自行降级。
2. **`PROVISIONAL` 事实参与呈现，不参与推理。** 它会出现在 agent 的账本摘要里（标注为待定），
   但不被 `queries` 当作已知事实：不触发 §4.4 的 `COVERED_BY` 去重传播，不作为 `route_to` 的可用边，
   不计入覆盖报告的分子。这保证不确定的观察不会污染下游。
3. **升级与推翻都是新事实，不改旧事实。** 再次观察后 VLM 可以写一条指向原 `fact_id` 的
   `fact_superseded`，把结论提为 `CONFIRMED` 或改判 `REJECTED`。事实流保持 append-only，
   审计时能看到完整的认识变化过程。
4. **`REJECTED` 仍然落盘。** 证据（截图、测量值）保留，只是不进物化视图。这样"框架当时看到了什么、
   VLM 为什么不信"可离线复查 —— 这是 prompt 迭代的主要数据来源。

`Outcome` 与 `Confidence` 是两个正交维度：前者说"这个按钮探没探过"，后者说"这条记录有多可信"。
一个 `EXPLORED` 但 `PROVISIONAL` 的目标意味着动作做了、落地页身份还没确认，下轮会被重新观察。

**与 §5.3 缓存的关系**：只有 `CONFIRMED` 事实能作为短路依据。`PROVISIONAL` 的
`scroll_complete` 不允许跳过重新滚动，`PROVISIONAL` 的 `identity_ruled_out` 不允许阻止重判。
缓存只能建立在已确认的知识上。

## 5. Toolbox：无状态工具

所有工具返回统一结构：

```python
@dataclass
class ToolResult:
    ok: bool
    data: dict                  # ok=True 时的结构化结果
    failure: str | None         # ok=False 时的失败类型（枚举字符串）
    detail: str                 # 人类可读说明，进 agent 上下文
    artifacts: list[str]
    measurements: dict          # 原始测量值（§3.3），如 shift_px / correlation / overflow_px
    alternatives: list[dict]    # 框架试过的每个候选方案及其各自测量值，不排序、不筛选
```

工具永不抛异常给 agent；失败也是一个正常返回。这是"未知情况不再 fail closed"的机制基础。

`measurements` 与 `alternatives` 是 §3.3 的落地：工具把它测到的一切如实交出，包括失败时的
（`ok=False` 也要带上测量值，"为什么判定失败"必须可由 VLM 复核）。工具**不得**在 `data` 里
写入已经折叠好的布尔判决。

### 5.1 工具清单

| 工具 | 输入 | 输出 | 复用的现有组件 |
|---|---|---|---|
| `observe()` | — | 当前 active surface、区块列表（含 `bbox_1000`、`scrollable`）、每区块元素（名称／类型／`enabled`／`stateful`） | `VisualPerception.semantic_inventory`（`visual_perception.py:877`） |
| `locate(target_ref)` | 按钮引用 | `found`、目标框、点击点（当前帧坐标） | `VisualPerception.ground_target`（`:1337`）；有长图时用 `ground_target_with_scroll_map`（`:1441`） |
| `act(native_action)` | 平台原生动作 dict | 动作是否投递、动作后截图 | `env.step`；动作规范化用 `action_space.normalize_native_action`（`action_space.py:66`） |
| `scroll_region(region_ref)` | 区域引用 | 长图、`scroll_complete`、区块内元素全集 | `VisualPerception.inventory_scrollable_region`（`:1169`）+ `stitch.stitch_region_crops`（`stitch.py:508`） |
| `route_to(state_key)` | 目标页面 | 是否到达、实际落点 | 新写（沿账本已验证边 BFS）；不复用旧 `router.py` |
| `checkpoint()` | — | `checkpoint_id` | `env.save_state` / `_save_state`（desktop `desktop_gui_gen_env.py:207`，android `android_gui_gen_env.py:77`） |
| `revert(checkpoint_id)` | — | 是否成功 | `env._revert_to_snapshot`（desktop `:156`，android `:81`）+ desktop 侧必须调 `_wait_for_ready`（`:168`） |
| `identify_page(screenshot, source_page_id)` | 当前截图 + 来源页 | 命中的已有 `page_id` 或 `NEW` | 邻居优先候选枚举 + 成对视觉裁判，见 §4.5。复用现有 prompt：`prompts/identity_candidates.py` 的 `build_page_candidate_selection_prompt` / `build_pair_page_identity_prompt` / `build_page_name_disambiguation_prompt` |
| `correspond_regions(page_a, page_b)` | 两个界面各自已登记的区块表 | 同一区域的对应关系 | 复用现有 prompt `build_region_correspondence_prompt`（同上文件），见 §4.2 |

`route_to` 与 `identify_page` 新写的原因：旧 `router.py`(1450 行) 和身份链的复杂度几乎全部来自
为框架决策服务的候选筛选规则，在 agent 主导下这些规则不再需要。

### 5.2 明确不复用

- `visual_engine.py` 整体（编排器，已被 Loop 取代）
- `runtime/scheduling.py`、`runtime/landing.py`（决策逻辑，已被 agent 取代）
- `navigation/frontier.py`（候选筛选，已被账本查询取代）
- `agents/explorer.py`、`agents/review.py`、`agents/focus.py`（窄合同 agent，已被单一探索 agent 取代）

### 5.3 调用预算：账本即缓存

放权给 VLM 的代价是调用次数。控制手段只有一条总原则：**账本里已经有答案的问题，不再问模型。**
所有短路都必须由账本事实驱动，不允许工具层自己维护一份私有可变缓存 —— 否则 resume 后缓存与账本
分叉，离线重放也不再确定（违反 §4.7）。缓存键一律用内容哈希，不用计数器。

单 episode 的调用点与短路手段：

| 调用点 | 短路条件 | 机制 |
|---|---|---|
| `identify_page` | 规范化像素哈希精确命中已登记截图 | **0 次调用**直接返回该 `page_id`（§4.5 允许的唯一 pHash 用途） |
| `identify_page` | 本次落地由账本上一条已验证边到达 | 预测页面已知 → **只做 1 次成对裁判确认**，跳过候选枚举阶段。不符则退回完整枚举，实测为准（C8 不变） |
| `identify_page` | 同一 `(frame_hash, candidate_page_id)` 曾判为不同 | 落一条 `identity_ruled_out` 事实，此后**永不重判**（跨 episode 有效） |
| `scroll_region` | Region 的 `scroll_complete = True` | **0 次调用**，目标清单直接取账本；只有 `locate` 走实时 |
| `correspond_regions` | 该 `page_id` 已登记过区域表 | 重访**不再对应**。对应只在页面首次登记时对邻居页做一次（候选范围同 §4.5 邻居优先） |
| `observe` | 帧哈希与上次相同 | 返回缓存并计一次无进展（§6.3 第 3 条，此处推广到所有感知工具） |
| agent 推理 | 静态前缀（工具 schema + 探索指引，约 2k token） | 走 prompt caching，不随轮次重复计费 |

**帧指纹缓存**是覆盖面最广的一条：`observe` / `locate` / `identify_page` 全部以规范化截图哈希为键
记忆本 episode 内的结果。agent 常在一个无效动作后重新 `observe`，这类重复调用直接归零。

估算：`identify_page` 从 6-12 次降到 2-4 次；已探区域的重访滚动从 3-14 次降到 0。整体单 episode
模型调用约减半，agent 轮次不变（那是探索能力本身，不该省）。数量级仅供规划，需真机核实。

**缓存失效的唯一情形**：C14 要求新 State 覆盖同 ID 的遗留截图文件。一旦某 `page_id` 的登记截图被
覆盖，所有以它为对象的 `identity_ruled_out` 事实必须一并作废 —— 否决的前提图已经不存在了。这是
实现时最容易漏的一处，§8 第 1 层须有对应单测。

**明确不做的省法**：不因"页面已登记"就跳过实时 `observe` 去复用账本元素清单。C10 与 C17 都是这么
坏的 —— 可用性（`enabled`／是否真的在场）必须实时看，历史坐标永不获得权威。省调用只能省
**语义结论**（身份、对应、已完成的滚动清单），不能省**实时观察**。

## 6. Loop 与 Episode

Loop 是框架里唯一的控制流，职责只有两件：**决定什么时候把控制权交给 VLM，以及在 episode 之间
维护安全边界。** 它不参与探索判断。

### 6.1 主循环

**Bootstrap**：账本为空时没有可选目标，因此主循环前有一次固定的引导步骤 ——
启动目标应用 → `observe()` → `identify_page()` 返回 `NEW` → Recorder 登记首个 Page、其区域与
按钮（全部 `UNEXPLORED`）。此后账本非空，主循环才开始。resume 时跳过引导，直接从事实流重建账本。

```
bootstrap_if_empty(ledger, toolbox, recorder)

while budget_remaining():
    target = queries.next_target(ledger, current_state_key)   # 纯函数，无副作用
    if target is None: break
    state_key = ledger.state_key_of(target.page_id, ledger.page(target.page_id).variant_facts)
    routed = toolbox.route_to(state_key)
    if not routed.ok:
        recorder.mark_unreachable(target, "route_failed", routed.artifacts)
        continue
    cp = toolbox.checkpoint()
    result = run_episode(target, cp)
    recorder.commit(result.facts)
    if result.needs_revert:
        toolbox.revert(cp)
```

`queries.next_target(ledger, current_state_key)` 的选取顺序：当前 `state_key` 上的未探目标优先
（省一次路由），其次同一 `page_id` 的其他 variant，最后按发现顺序取全局第一个 `UNEXPLORED`。
无 `UNEXPLORED` 时返回 `None`，循环结束。

这是本框架里唯一一处看起来像"决策"的地方，因此明确它的性质：**它是账本上的排队顺序，不是价值判断。**
判据只有 `outcome == UNEXPLORED` 与路由成本（同页优先），不看按钮名、类型、风险或"像不像重要功能"。
它决定的只是**先给 agent 哪个入口**；进入 episode 后探什么、深入到哪、就地放弃还是换路，全部由 agent 决定
（agent 在段内可以处理入口之外的任何目标，Recorder 照样落账）。因此这个函数不需要"聪明"，它只需要
穷举完账本。按 §8 第 1 层，它必须是可离线单测的纯函数。

### 6.2 Episode

一个 episode 处理一个入口目标，但 agent 在段内可自由深入（多层向导、填表单、自己退回）。
agent 每轮收到：

- 最新一张截图（**只有最新一张**）
- 账本摘要：当前页面已知区域与按钮清单、本 episode 已做过的动作与结果（文字）
- 工具清单与调用 schema

agent 每轮返回一个工具调用，或返回 `finish_episode` 带上它的结论列表
（哪些按钮 `explored`／`covered_by`／`readonly`／`unreachable`，各带理由）。

`needs_revert` 由一个显式配置项 `revert_policy` 决定，有两档：

- `always`（**默认，且首轮真机跑必须用这档**）：每个 episode 结束都 revert。慢，但基线绝不污染。
- `on_demand`：仅当 agent 声明本段有不可逆动作，或 `act` 结果显示离开目标应用且未自行恢复时
  才 revert。快，但依赖 agent 的自我判断。

拿到首轮真机数据、确认 agent 的不可逆声明可靠后再切 `on_demand`。这两档之外没有第三种行为。

### 6.3 预算与失控防护

三个硬杠杆，写进代码而非留给调参：

1. **episode 上限**：默认 12 轮工具调用、40k 输入 token。超限强制 `finish_episode`，未解决的
   目标退回账本记 `BUDGET_STOP`。
2. **上下文只保留最新截图**，历史轮次转为文字摘要。这是 token 成本的主要控制点：
   保留全部截图会让 8 轮 episode 的累计输入从约 36k 涨到约 60k。
3. **无进展检测**：同一帧（截图 hash 相同）重复 `observe` 直接返回缓存并计一次无进展；
   连续 2 次无进展强制结束 episode。

成本量级估算（供规划参考，非承诺）：单 episode 约 36k 输入 / 1.6k 输出；一个 app 约 600 个
按钮 occurrence、每 episode 覆盖 2-3 个目标 → 约 200 episode → 约 7M 输入 token。相对现有
框架约贵 2-3 倍，不是一个数量级。计入 §5.3 的账本短路后，身份与滚动这两类辅助调用约减半，
其中重访已探区域的长图感知归零。DashScope qwen-vl 单价需在实现时按当前价目核实。

注意这三个杠杆与 §5.3 的分工：**§6.3 管 agent 自己打转，§5.3 管框架重复问同一个问题。**
前者是行为上限，后者是缓存；不要用调低 episode 上限来代替做缓存，那会牺牲探索深度去省本来
不该花的钱。

## 7. 错误处理

原则：**所有异常都变成账本上的一条事实，循环继续。**

| 情况 | 处理 |
|---|---|
| 工具失败 | 返回 `ToolResult(ok=False, failure=...)`，进 agent 上下文，agent 决定改道或放弃 |
| agent 输出非法 JSON | 带具体错误局部纠正一次；再失败则结束 episode，目标记 `BUDGET_STOP` |
| 路由到不了目标页 | 目标记 `UNREACHABLE`，reason=`route_failed`，继续下一个 |
| 动作后画面离开目标应用 | 先尝试一次平台返回；仍在外则记 `UNREACHABLE`，reason=`external_app`，结束 episode |
| 截图缺失／环境无响应 | episode 中止，目标退回 `BUDGET_STOP`；连续 3 次环境失败才中止整轮 |
| 快照 revert 失败 | 中止整轮并落账（这是唯一必须硬停的情况，因为基线已污染） |

没有 `certified` 概念。每轮结束输出一份覆盖报告：发现了多少页／区／按钮，各 outcome 的分布，
`UNREACHABLE` 按 reason 分组。

## 8. 测试策略

三层，逐层独立：

1. **Ledger 单测（无需模型、无需环境）**：身份匹配、全局去重传播、事实流重放一致性、
   resume 后 outcome 恢复规则、`identity_ruled_out` 在登记截图被覆盖时的连带作废（§5.3）。
   这层必须有完整覆盖，它是正确性的地基。
2. **Toolbox 契约测试（fixture）**：用 `--vm_provider local_html` 的确定性 fixture
   （现有 `local_html_gui_gen_env.py`）验证每个工具的成功与失败返回形状，包括
   `measurements` / `alternatives` 是否如实填充（§3.3）。另加一条静态检查：Toolbox 与 Loop
   源码中不得出现对测量值的数值比较（`correlation >`、`shift_px <` 之类），唯一豁免是
   `ElementMatcher` 的 pHash 距离。这条防止阈值随实现悄悄回归。
3. **Episode 重放测试**：录制真实 episode 的工具调用序列与返回，离线重放验证 Recorder 落账
   与账本状态。不需要模型和环境。

真机验收单独报告，fixture 结果不能替代 Android／桌面 VM 的 live 验证。

## 9. 真机故障提炼的最小约束

来源：`design/changelog/2026-07.md` 第 1926–3340 行，Android Settings v1–v29 真机遍历。约 35 条
记录。下面**不照搬那些补丁**，只提取新内核不能破坏的最小约束，每条注明对应故障。

### 9.1 先说哪些故障在新架构里不存在

这是读那段日志最重要的收获，避免把复杂度白搬过来：

- **stateful 探测/恢复事务整族消失。** v11–v29 里约十条记录（冻结 inverse selector、
  source-first 恢复路由、grouped 选项分别冻结 baseline、`state_key` 措辞漂移、
  Region-role 漂移、execution-only 返回副本、baseline-return 闭合证据持久化…）全部服务于同一件事：
  框架把开关拨过去了，必须自己拨回来并证明拨回来了。新内核 `revert_policy=always`
  由 episode 边界的快照恢复设备状态，**没有恢复义务需要跟踪**。不移植：inverse selector 冻结、
  mutation ledger、restore 路由、`stateful_baseline_return`、恢复副本重开机制。
  代价明确：agent 拨动开关后当前 episode 内看到的是拨动后的状态，这是它自己的上下文，不需要
  框架建模。
- **Explorer 合同违规整族消失**（v-`explorer_unavailable` 系列，含 2026-07-24 "use the final
  complete JSON"、2026-07-25 "defer one invalid Explorer Region"）。这些来自窄合同：Explorer 只能
  回 `covered/semantic_only/next_action`，回错了就没有合法动作可选。新内核里 agent 的输出是
  工具调用，非法输出只是一次失败的工具调用（§7），不会让整轮停住。
- **`route_unavailable` 的全局计数与批次排空**（2026-07-24 第一条、v-606/607 那条）。这些是
  frontier 调度器的记账 bug。新内核的调度是"从账本取一个未探三元组"，`UNREACHABLE` 就是账本上
  一个终态，不存在跨目标累加的停机条件，也不存在"结案释放出新候选却再也调度不到"。

保留的只有下面这些 —— 它们描述的是**物理现实或身份正确性**，不是策略。

### 9.2 必须遵守的约束

| # | 约束 | 对应故障 |
|---|---|---|
| C1 | **滚动视口必须由像素运动证据确定，不能信语义框。** 语义区块框可能把两个物理滚动面合成一个、或把固定 header/footer 包进来。首次滑动后若整框相关性失败，依次尝试：相邻上方容器合并、去除固定边带后的内部带；只有恢复出可信纵向位移才采用该物理视口。长图最后裁回语义边界。 | 2026-07-24 "motion-inferred physical scroll viewport"（App info 折叠标题 + 列表，整框 shift 0.353 < 0.55，合并后 0.947）；2026-07-24 "infer an inner moving viewport inside fixed Region chrome"（Edit VPN profile 固定 footer，整框 0.735 → 内带 0.99999） |
| C2 | **滚动手势跨度按 Region 物理视口高度缩放，步数上限反向缩放。** 固定按屏高的手势在小型独立滚动容器里只剩极小重叠，纵向连续性直接断。 | 2026-07-24 "Region-relative semantic scroll distance"（Search 结果区视口 839px，旧固定手势 806px 只留 33px 重叠，停在 `surface_changed`） |
| C3 | **"没动"要在 Region 裁图内测，不能用整屏 pHash。** 固定屏幕里一个小列表在滚动，整屏 pHash 几乎不变。框架同时给出整屏与 Region 裁图两个测量值，由 VLM 判是否真的停滚。 | 2026-07-24 "persist completed retry maps and verify Region-local movement"（被误判 `scroll_stalled`） |
| C4 | **一帧不连贯不等于换页。** 先做一次等待并重新截图：回到上一稳定帧算触底证据，恢复位移就继续拼，只有持续不连贯才判 surface 变化。 | 2026-07-24 "motion-inferred..."（Android 底部 overscroll 被误判为新 surface） |
| C5 | **长图必须分批送感知，任一批失败则整个 Region 记 `perception_unavailable`。** 不允许用部分批次的结果冒充完整清单。 | 2026-07-24 "bound long-map inventory calls"（1080×39718 合成图一次送 14 视图超时，空结果被当成完成的滚动审计） |
| C6 | **同一滚动容器的不同视口位置是同一个界面。** 页面身份裁判必须显式接受这一点，否则长页面返回后停在下方就分裂出重复节点。 | 2026-07-25 "keep scroll-position variants in one visual Page identity"（Privacy 页从外部组件返回后停在下方视口，判 `same=false` 建了重复 State） |
| C7 | **`visible` 必须是完整可操作几何位于视口内，仅露出文字不算。** 框触到视口上/下边界时按 `above`/`below` 继续滚。框架测出越界像素与方向（`overflow_px`、`clipped_edge`）随 `locate` 结果一并返回，是否足以点击由 VLM 判；框架不因越界自行取消动作。 | 2026-07-25 "scroll clipped long-map targets into a clickable viewport"（只露标题就点，点击点落在手势区，两次点击同一帧） |
| C8 | **落地页身份由动作后的实时截图独立判定；预测与实际不符时以实际为准并修正边。** 修正对普通前向动作全局生效，不因换了入口上下文而让旧的错目标复活。 | 2026-07-24 "split source-local execution States"（预测边与实测边并存导致 Router 认为动作歧义）；2026-07-25 "keep forward live corrections valid across entry contexts"（换入口后旧错目标又参与规划，重复一次已被否决的跳转） |
| C9 | **返回要靠导航栈结构证据识别，不能靠控件名/元数据。** 实时维护父子栈：前向到达记父，返回到达弹出并恢复目标原有的父。落到栈上任一祖先都是返回（不只是直接父），且目标保持实际验证到的那个祖先。 | 2026-07-25 "preserve live parent context across nested returns"（People→Messages→Conversations→Messages 后父被覆盖，建了重复 People）；2026-07-25 "classify verified clicks to live stack ancestors as returns"（Cancel 跨两层关闭，落到 About 被当成新前向宿主）；2026-07-25 "preserve the parent entry context on structural returns" |
| C10 | **同一外观页面从不同宿主进入时，页面身份共享，但执行清单必须用当前实时观察。** 复用前一个 State 的持久元素账本会让 source-local 可用性判断出错。 | 2026-07-24 "split source-local execution States without splitting Page identity"（两个视觉相同的 Search 面板，一个从 All apps 进、一个从存储排序列表进，合并后 `Android Auto` 消失） |
| C11 | **身份候选顺序必须以来源为中心（邻居优先）。** 恢复路径（off-app Back、relaunch）也要传入最后可信的 pre-click State 作为来源上下文，否则第一阶段候选退化成整张图。 | 2026-07-25 "preserve source-local identity context after off-app recovery"（`source_id=None` 使首阶段变成全图搜索） |
| C12 | **空截图不是崩溃。** 动作后无截图先做一次平台返回并重新观察；恢复到目标应用就把该入口记为"界面不可观察"并继续其他工作。空帧永不登记为页面。 | 2026-07-25 "recover from protected surfaces"（点 `Pattern` 进入 OS 保护窗口返回 0 字节截图，被误记 `app_crash` 并停机） |
| C13 | **Android 应用归属按前台 task 归属判断，不按包名，不维护白名单。** 顶层 Activity 属于别的包但仍在以目标应用为 root/affinity 的当前前台 task 内，算同一功能流。 | 2026-07-25 "derive Android app flow from foreground task ownership"（Permission Controller 在 Settings task 内却被判外部应用） |
| C14 | **图是权威，截图 sidecar 不是。** 相对权威图为新 State 时必须覆盖同 ID 的中断遗留截图文件；已知 State 的普通重访保留原截图。 | 2026-07-25 "make the graph authoritative over interrupted screenshot sidecars"（v14 中断留下孤儿截图，v15 新落地拿到同一 ID，节点的元素与截图描述两个不同界面，身份判错建重复 State） |
| C15 | **重复备选组（group）是感知给的语义，框架不按名称/位置/列表长度推断。** 首屏已确认的组要传给长图分批感知，避免同一区域前后两段给出不一致的分组。组只在**同一 State 同一稳定 Region 内**、非 stateful/无风险/未禁用的成员之间做代表覆盖。 | 2026-07-25 "preserve repeated-alternative groups across long-map phases"（首屏 7 项归 `app_item`，8993px 长图返回的其余项 group 为空，导致 46 行待办）；2026-07-25 "fold verified non-stateful groups"（1763 个可交互 occurrence 里 611 个是同组额外成员）；2026-07-25 "pass perception group semantics to Explorer" |
| C16 | **进度计数必须区分可交互 occurrence 与只读元素。** 2027 个命名 occurrence 里 264 个是只读的，全算成按钮会虚报。 | 2026-07-25 "fold verified non-stateful groups and report truthful counts" |
| C17 | **已登记的首屏目标不因后续一次整页感知漏项/改名而失去资格；但折叠线下的目标仍需完整 Region 长图，且该要求对当前与远程 State 一致。** 历史坐标永不获得权威，点击前必须当前帧重新定位。 | 2026-07-25 "keep durable top-viewport targets through live inventory omission"（`Autofill service settings` 齿轮图标被整页感知漏掉，Router 在两个 State 间反复跳而不执行） |

C1–C5 落在 `toolbox/scroll.py`；C6、C7、C10、C11 落在 `toolbox/observe.py` 与 `identify_page`；
C8、C9 落在 `toolbox/navigate.py`（`route_to` 与实时栈）；C12、C13 落在 `toolbox/interact.py`
与环境适配层；C14 落在 `recorder`；C15–C17 落在 `ledger` 与 `queries`。

**读法说明（重要）**：上表里出现的具体数值（0.353/0.947、839px/806px/33px、Hamming 12 等）是
**故障当时的实测值，用作回归测试的输入与 prompt 指引里的经验参考，不是要写进代码的阈值**。
按 §3.3，这些约束的实现形态是"框架把该测的量都测出来、把候选都试一遍、连同数值一起交给 VLM 判"，
而不是"框架按某个门限自己判"。例如 C1 的落地不是 `if correlation < 0.55: merge_upward()`，而是
`scroll_region` 同时给出整框／上方合并／去边带三个候选的相关性，由 VLM 选定物理视口并写入
置信度（§4.8）。C4 的"一帧不连贯"同理：框架负责等待、重截、给出两帧的测量对比，是否判为
surface 变化由 VLM 说。

### 9.3 这些约束不改变架构形态

值得注意：C1–C17 全部落在 Toolbox 与 Ledger 内部，**没有一条需要 Loop 增加分支**。这是对
§3 架构的一次检验 —— 真机故障要么是物理观察问题（归 Toolbox），要么是身份/记账正确性问题
（归 Ledger/Recorder）。旧框架把它们写成遍历循环里的规则，才导致 `visual_engine.py` 膨胀。

新内核的测试策略（§8）据此加一条：**C1–C17 每条都要有一个对应的回归测试**，多数可以用旧
框架已保存的真机帧离线复现（那段日志里几乎每条都记录了可复现的具体数值，如 C1 的
0.353/0.947、C2 的 839px/806px/33px、C14 的具体 State id）。

由 §3.3 决定，这些回归测试断言的是**测量与呈现**而非最终判决：给定那些真机帧，`scroll_region`
必须测出 0.353 与 0.947 并把两个候选都放进 `alternatives`。"VLM 选对了哪个"属于 prompt 质量，
用真机数据统计准确率，不写成断言 —— 否则测试又把阈值请回来了。

## 10. 交付与迁移

- 新内核在**新 fork 仓库**实现，`explore/` 与现有 `visual_traversal/` 并存，互不 import。
- 旧图数据不迁移。新账本格式独立，需要对比时用工具从旧 `graph.json` 导出只读视图。

### 10.1 实现顺序

依赖方向决定顺序，每步都有可验证的完成标准：

| 步 | 内容 | 完成标准 |
|---|---|---|
| 1 | `ledger/`（models / ledger / queries / serde），含 `Outcome`、`Confidence`、`Fact`、`state_key_of` | §8 第 1 层单测全绿。此时无模型无环境依赖 |
| 2 | `recorder/` —— 全局去重传播、置信度规则、C14 的截图覆盖与连带作废 | 事实流重放一致性、`COVERED_BY` 传播、`identity_ruled_out` 作废三组单测通过 |
| 3 | `toolbox/protocol.py` + `observe` / `interact`（含 `measurements`／`alternatives`） | fixture 契约测试通过；静态检查无数值比较（§8 第 2 层） |
| 4 | `toolbox/scroll.py`（C1–C5，多候选并呈） | 用旧框架保存的真机帧复现 C1 的 0.353/0.947、C2 的 839px 等测量值 |
| 5 | `toolbox/navigate.py`（`route_to` + 实时导航栈，C8／C9）、`snapshot.py` | 栈上祖先返回分类的离线单测 |
| 6 | `identify_page` / `correspond_regions`（邻居优先候选 + 成对裁判，复用现有 prompt） | fixture 上首次登记与重访命中各一例 |
| 7 | `agent/`（prompts + contracts）与 `loop/` | 第一个里程碑：Local HTML fixture 跑通一个完整 episode 并落账 |
| 8 | `run_explore.py` + 覆盖报告 | 第二个里程碑：Android Settings 跑 20 个 episode，与现有框架覆盖报告对比 |

步 1–2 完全离线，是正确性地基，不要为了早看到跑起来而跳过。步 3–6 每个工具独立可测。
只有步 7 开始才需要真实模型调用。

### 10.2 两个里程碑的验收口径

- **里程碑一（fixture）**：一个 episode 内至少解决一个 `UNEXPLORED` 目标并写出 `target_resolved`；
  账本能序列化后无损重建；`PROVISIONAL` 事实不进覆盖报告分子。
- **里程碑二（Android Settings）**：与现有框架对比**覆盖率与错误分布**，不比对图结构（两边身份
  分配不同，节点 id 不可比）。重点看三项：`UNREACHABLE` 的 reason 分布、重复页面数、
  `PROVISIONAL` 占比。第三项是新增指标 —— 它衡量"有多少观察是模型自己都不确定的"，
  是 prompt 迭代的主要抓手。

## 11. 已知风险

- **agent 局部打转**：靠 §6.3 三个杠杆控制，但 fixture 上验证不了真实 app 的打转模式，
  需要真机数据调 episode 上限。
- **区域对应的假合并/漏合并**：改用 VLM 成对对应后（§4.2），风险从"阈值调不准"变成"VLM 判错"。
  需要在真机数据上统计对应准确率，靠 prompt 迭代而非改常数。
- **测量交由 VLM 判读的整体风险**（§3.3）：把物理测量的判决权从代码移给 VLM，好处是没预想到的
  情况可以靠 prompt 解决，代价是 VLM 可能读不懂数值（例如面对 0.61 这种中间值选错物理视口）。
  缓解手段是 §4.8 的 `PROVISIONAL` —— 判不准时不必赌，标待定即可，下次观察再定。这是本设计
  最需要真机数据验证的一处；C1–C17 的回归测试只能保证测量正确，判读质量必须靠统计。
  若真机数据表明某个量 VLM 始终判不准，正确的处理是把该量的经验参考线写进 prompt 指引，
  而不是在代码里加回一条 if。
- **放开破坏性动作后的基线污染**：快照 revert 是唯一防线，revert 失败必须硬停。种子基线
  （`Small_Phone_seeded`、`/tmp/System_seeded.qcow2`）应在跑之前另存一份离线备份。
- **agent 声明"不可逆"的可靠性**：`revert_policy=on_demand` 依赖 agent 自我判断，尚无数据支撑。
  这是默认档为 `always` 的原因（见 §6.2）。切换档位应当是一个有数据支撑的独立决定。
