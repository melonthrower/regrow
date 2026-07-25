# GUI 状态探索内核重新设计（explore kernel）

日期：2026-07-25
状态：设计已确认，待实现
目标读者：实现者（codex）。本文自包含，实现前不需要读旧 `visual_traversal` 的设计文档。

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
`retry_requested`、`checkpoint_taken`、`reverted`、`episode_ended`。

事实流是 resume 与离线重放的唯一依据。重建账本 = 按 `seq` 重放全部事实。

## 5. Toolbox：无状态工具

所有工具返回统一结构：

```python
@dataclass
class ToolResult:
    ok: bool
    data: dict          # ok=True 时的结构化结果
    failure: str | None # ok=False 时的失败类型（枚举字符串）
    detail: str         # 人类可读说明，进 agent 上下文
    artifacts: list[str]
```

工具永不抛异常给 agent；失败也是一个正常返回。这是"未知情况不再 fail closed"的机制基础。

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

## 6. Loop 与 Episode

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
框架约贵 2-3 倍，不是一个数量级。DashScope qwen-vl 单价需在实现时按当前价目核实。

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
   resume 后 outcome 恢复规则。这层必须有完整覆盖，它是正确性的地基。
2. **Toolbox 契约测试（fixture）**：用 `--vm_provider local_html` 的确定性 fixture
   （现有 `local_html_gui_gen_env.py`）验证每个工具的成功与失败返回形状。
3. **Episode 重放测试**：录制真实 episode 的工具调用序列与返回，离线重放验证 Recorder 落账
   与账本状态。不需要模型和环境。

真机验收单独报告，fixture 结果不能替代 Android／桌面 VM 的 live 验证。

## 9. 交付与迁移

- 新内核在**新 fork 仓库**实现，`explore/` 与现有 `visual_traversal/` 并存，互不 import。
- 旧图数据不迁移。新账本格式独立，需要对比时用工具从旧 `graph.json` 导出只读视图。
- 第一个里程碑：Local HTML fixture 上跑通一个完整 episode 并落账。
- 第二个里程碑：Android Settings 上跑 20 个 episode，与现有框架的覆盖报告对比。

## 10. 已知风险

- **agent 局部打转**：靠 §6.3 三个杠杆控制，但 fixture 上验证不了真实 app 的打转模式，
  需要真机数据调 episode 上限。
- **区域身份跨页面假合并**：Jaccard ≥0.6 + 交集 ≥2 的阈值来自现有 `RegionRegistry` 的经验值
  （`grounding/region/registry.py:173` 用的是 overlap 0.6 / min_names 2），但新匹配去掉了 bbox
  维度，需要在真机数据上单独验证假合并率。
- **放开破坏性动作后的基线污染**：快照 revert 是唯一防线，revert 失败必须硬停。种子基线
  （`Small_Phone_seeded`、`/tmp/System_seeded.qcow2`）应在跑之前另存一份离线备份。
- **agent 声明"不可逆"的可靠性**：`revert_policy=on_demand` 依赖 agent 自我判断，尚无数据支撑。
  这是默认档为 `always` 的原因（见 §6.2）。切换档位应当是一个有数据支撑的独立决定。
