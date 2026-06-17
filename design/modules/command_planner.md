# command_planner — 命令规划器

`gui_rewalk/src/core/scenario/command_planner.py`

## 作用
把用户一句自由命令规划成**有序子目标链**，供调试台/采集逐个图回放推进。
流程：自由命令 → VLM 拆功能（带优先级+依赖）→ 功能名解析回状态图节点 →
拓扑+优先级+最短路径调度 → 有序 `PlannedGoal` 列表。

体现项目核心理念：**导航是图的事，VLM 只挑要执行的具体功能**。页面间跳转交给图
最短路径，VLM 不需要、也不应该列导航步骤。

## 核心类
- `PlannedGoal`：一个目标（capability / node_id / page_name / name / priority /
  depends_on / value / order）。
- `CommandPlanner(generator, graph)`：
  - `generator` = 已 `load_capabilities()` 的 `CapabilityInstructionGenerator`
    （提供功能清单 `_inventory_text` 和功能名→节点的 `_by_key`）。
  - `graph` = `StateGraph`（提供 `shortest_path`）。

## 方法
- `decompose(command)`：调 VLM，把命令拆成 goals 原始列表。用**过滤后的**功能清单
  （见下「导航功能过滤」）。
- `_resolve_cap(cap_name)`：功能名→`_Cap`。**收紧匹配**：①整键精确 ②去页前缀功能名
  精确 ③高重叠模糊（互为子串且较短/较长≥0.6 才接受）。否则返回 None（不再任意子串
  兜底，避免错配）。
- `schedule(goals, start_node)`：按 优先级分层（high 先）→ 层内拓扑约束（depends_on
  先行）→ 层内贪心最短路径（每次跳到图距离最近的未访问目标）。
- `plan(command, start_node)`：一站式。未解析的功能名记入 `self.last_unresolved`
  供 UI 提示（清单里没有该功能 → 不静默错配）。

## 导航功能过滤（关键设计）
合成出的功能清单里约 10% 是泛化"导航类"功能（如「切换系统设置页面」「切换到指定
设置页面」）。这些只是"跳到某页"，不是具体设置操作。`_is_nav_cap` 识别它们
（名字含"切换…页面/导航"或匹配 `_NAV_CAP_PATTERNS`），`_filtered_inventory_text`
把它们从给 VLM 的清单中剔除。

**为什么**：不过滤时，VLM 会把清单里**没有对应具体功能**的请求（如"打开蓝牙"，若无
蓝牙开关 capability）错套到"切换系统设置页面"这类泛化导航功能上（实测错配到
Keyboard Shortcuts 节点）。过滤后 VLM 只能选具体功能，配合 prompt 叮嘱"找不到就忽略
不要勉强套"，错配消失。

## 调度示例（已离线单测 + 实机验证）
- 「调一下系统音量，再把声音静音」→ `#1 Sound::调节系统播放音量`、
  `#2 Sound::切换静音 dep=[调音量]`（VLM 正确识别"再"的依赖，静音排在调音量后）。
- 「换音频输出，顺便打开蓝牙」→ 仅 `#1 Sound::切换音频输出设备`，蓝牙无具体功能被
  正确忽略（不再错配）。

## 调用方
- `_debug_server.py`：`/plan`（命令→规划，返回可读目标链 + unresolved）、
  `/plan_advance`（把当前子目标推进到指定序号）。UI 区块③'。

## 已知限制 / 待改进
- 层内最短路径贪心对**有向图**非全局最优（从 A 可能回不到同层另一目标 D，被困不可达
  时按 1e6 距离排到最后）。实机执行时图回放按当前实时位置算路径，排序只决定先后，
  可接受。如需全局最优可改"距共同根的距离"排序。
- runtime 参数（`<runtime>`）目前只标记，回填闭环仍在待办。

## 修改历史
- 2026-06-17 创建（D23）。VLM 拆解+节点定位+拓扑/优先级/最短路径调度跑通；
  收紧 `_resolve_cap` + 导航功能过滤，消除"打开蓝牙→错配 Keyboard Shortcuts"。
