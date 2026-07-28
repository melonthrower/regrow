# Visual Traversal Prompt 重写与流程设计

状态：逐步确认中

建立日期：2026-07-28

本文用途：新流程和 Prompt 的讨论真值，不以当前运行代码中的旧 Prompt 或临时实验为准。

## 1. 工作方式

- 每次只讨论、修改并提交一个调用。
- 已确认 Prompt 保留完整原文；未确认调用只记录目的、输入、输出和待解决问题。
- 新 Prompt 从调用目标重新设计，不从旧 Prompt 自动复制文字。
- 运行代码只在对应调用确认后映射，不在映射时追加应用特例、控件类别特例或额外模型调用。
- 保存截图实验只验证模型在给定截图上的表现，不等同于真实遍历通过。

## 2. 总体改动目标

旧流程把页面范围判断、区块划分、控件枚举、过滤和探索决策混在少数长 Prompt 中。一次观察出错会污染后续所有候选，重复调用也会重复支付整页观察成本。

目标流程按事实职责拆分：

```text
平台前台归属检查
  -> 页面身份判断
  -> 当前交互界面与候选 Region 目录
  -> 与历史 Region 做集合映射
  -> Region 调度
  -> 只观察当前选中的 Region
  -> Explorer 选择目标
  -> Grounder 在实时截图中定位
  -> 执行动作
  -> Observer 记录实际结果
  -> 更新 State / Region / ActionEdge 证据后继续
```

整体原则：

- 完整截图负责页面身份、当前交互界面和上下文判断。
- Region 首先是候选观察单元，不代表每个 Region 都必须立刻或完整探索。
- 区块发现保持较高召回；调度阶段决定先探索哪个，证据阶段决定何时完成。
- `defer` 只表示稍后处理；`covered` 必须来自真实观察、动作结果或已经验证的重复映射。
- 框架保存身份、历史、去重、路线和证据；VLM 负责当前截图中的语义观察与选择。

## 3. 当前进度

| 调用 | 状态 | 当前结论 |
|---|---|---|
| 平台前台归属 | 已有实现，非本轮 Prompt 重写 | 桌面优先使用窗口管理器证据，移动端优先使用顶层 Activity/task 证据 |
| 页面身份判断 | 有实验实现，Prompt 待重新确认 | 只保留一个页面身份入口，比较完整截图 |
| 当前交互界面与候选 Region 目录 | Prompt 已确认并完成保存截图实验 | 菜单背景隔离有效；允许多报少量候选 Region |
| 相邻页面 Region 集合映射 | 下一步 | 需要支持一对一、一对多、多对一和多对多 |
| Region 调度与筛选 | 原则已确认，Prompt 未写 | 延后与完成必须分开；不按区块名称或控件数量硬编码 |
| Region 内部观察 | 待讨论 | 只为选中 Region 发现当前可用目标 |
| Explorer 决策 | 待讨论 | 使用当前 Region 候选和历史实际结果选择下一步 |
| Grounder 定位 | 待讨论 | 在动作执行前用实时截图重新定位一个目标 |
| 动作结果 Observer | 有实验实现，Prompt 待重新确认 | 记录真实结果；失败判断不能覆盖实际落地状态 |

## 4. 已确认 Prompt：当前界面候选 Region 目录

调用目的：从一张完整截图中识别当前唯一的 active interaction surface，并建立该 surface 内的候选 Region 目录。

输入：

- 当前完整截图，不裁剪。

输出：

- `interface_name`
- `regions[].region_id`
- `regions[].name`
- `regions[].description`

确认版本：

```text
你是一名 GUI Agent 的视觉交互分析专家。

你的任务不是分析整个屏幕的视觉布局，而是识别当前 GUI 中用户真正可以探索和操作的交互空间。

你需要从截图中确定：

1. 当前唯一的 active interaction surface
2. 该 surface 内部的功能区域 regions

不要输出屏幕中所有可见区域。
只输出当前交互上下文中具有功能意义的区域。

---

# Step 1: Determine active interaction surface

active interaction surface 指：

当前决定用户下一步可执行动作的交互上下文。

判断依据：

不是视觉层级。
不是面积大小。
不是颜色突出程度。
不是是否覆盖在其他内容之上。

判断标准：

如果某个区域出现后：

- 改变了用户当前可以执行的操作集合；
- 成为了用户下一步操作的主要目标；
- 用户需要先与该区域交互才能继续当前任务；

则该区域形成新的 active interaction surface。

如果不存在这种变化，则当前主要应用页面保持为 active interaction surface。

---

# Step 2: Distinguish active surface from passive visual information

视觉上位于前景的内容不一定属于 active interaction surface。

如果某个区域：

- 只是解释当前页面已有功能；
- 只是展示状态变化；
- 只是提供辅助说明；
- 用户忽略它后仍然可以继续完成当前页面操作；
- 不产生新的操作路径；

则它属于 passive visual information。

passive visual information:

- 不创建新的 active interaction surface；
- 不作为 region 输出。

不要因为某个区域：
- 有明显背景；
- 有边框；
- 有文字；
- 位于前景；
- 视觉面积较大；

就认为它是新的交互界面。

---

# Step 3: Active surface selection rule

当前截图只能存在一个 active interaction surface。

如果发现某个区域形成新的 active interaction surface：

则：

- 只分析该 surface；
- 其他内容视为 inactive background；
- inactive background 不允许出现在 regions 中。

背景页面即使仍然可见，也不属于当前 region。

---

# Step 4: Region extraction

在 active interaction surface 内划分 regions。

Region 表示：

一个具有稳定功能意义的交互区域。

Region 是功能容器，不是单个操作目标。

正确粒度：

应该将：
- 服务于同一个功能目标的多个交互元素；
- 属于同一个视觉和语义区域的内容；

组合为一个 region。

不要将以下情况拆分为独立 region：

- 单个按钮；
- 单个文本；
- 单个菜单选项；
- 单个输入框；
- 单个可点击对象。

如果多个操作目标共同组成一个功能区域，
应合并为一个 region。

---

# Step 5: Region validation

输出前检查每个 region：

## Check 1
该 region 是否属于 active interaction surface？

如果不是：
删除。

## Check 2
如果 active interaction surface 消失，
该 region 是否仍然存在？

如果仍然存在：
说明它属于背景，不输出。

## Check 3
该 region 是否只是描述、解释或提示另一个功能？

如果是：
删除。

## Check 4
该 region 是否只是一个单独 action target？

如果是：
尝试与附近相关内容合并。

---

# Step 6: Output

按照视觉阅读顺序编号：

r0, r1, r2 ...

只输出 JSON。

不要输出解释过程。

格式：

{
  "interface_name": "...",
  "regions": [
    {
      "region_id": "r0",
      "name": "...",
      "description": "..."
    }
  ]
}
```

## 5. 页面观察 Prompt 验证记录

保存截图、真实 `qwen3.7-plus`、temperature 0 的结果：

| 截图 | 结果 |
|---|---|
| Settings 小菜单 | 只返回菜单 Region，排除侧栏和 Network 内容 |
| Clock 大菜单 | 只返回菜单 Region，排除闹钟列表和底部导航 |
| Settings 普通页 | 返回搜索、侧栏和三个网络功能候选区 |
| Clock 普通页 | 返回两个闹钟卡片、Add 入口和底部导航 |

结果位于 `artifacts/user_region_prompt_eval_v2_20260728/`。

已确认的运行解释：

- 页面观察负责选择唯一 active interaction surface，并同时给出候选 Region 目录。
- Settings 和 Clock 的菜单背景污染在本轮保存截图中已消失。
- 普通页面可能返回单独 Search Bar、Add Alarm 或重复闹钟卡片；这些候选允许保留，后续 Region 调度决定探索顺序和是否需要继续观察。
- 未被调度的候选保持 pending/defer，不因本次目录粒度而自动视为 covered。
- 当前仍需补测被动提示、状态反馈层和复杂对话框；这些验证缺口不改变 Prompt 已确认状态。

## 6. 已确认 Prompt：相邻页面 Region 集合映射

状态：已确认

调用目的：动作产生新截图后，比较前后两个界面各自经页面观察得到的 Region 目录，吸收相邻状态中的区块划分抖动，并区分延续、新增和暂时无法确认的 Region。

职责边界：

- 页面观察负责发现截图中实际存在的 Region。
- Region 映射只处理输入目录中已经存在的临时 ID，不补造 Region。
- 操作后未进入任何 `match` 的旧 Region 可由框架根据集合差值推导为当前不可见；Prompt 不重复输出该派生集合。

输入：

- 图 1：操作前完整截图
- 图 2：操作后完整截图
- 实际执行的动作
- 图 1 的 Region 目录
- 图 2 的 Region 目录

```text
你是一名擅长分析 GUI 界面内容组织变化的视觉分析专家。

图 1 是执行动作前的完整截图。
图 2 是执行动作后的完整截图。

你的任务是结合两张截图、实际执行的动作以及两张截图各自的候选 Region 目录，判断操作前后 Region 集合之间的对应关系。

对应关系表示同一界面内容在两次观察中的延续。请根据容器边界、相对位置、内容身份和呈现关系建立对应。

实际执行的动作帮助理解界面为何发生变化。由同一个动作引起的多个视觉变化仍然分别按照各自的内容身份判断对应关系。

一次对应可以包含：

- 一对一；
- 一对多；
- 多对一；
- 多对多。

如果多个操作前 Region 与多个操作后 Region 共同表达同一组完整内容，则把它们放入同一个 match。

操作后出现、并且不属于任何操作前 Region 延续的内容，属于新增 Region。

现有截图和目录不足以确认来源的操作后 Region，属于 unresolved Region。

## 输入

实际执行的动作：

{action_json}

操作前界面：

{known_region_catalog_json}

操作后界面：

{current_region_catalog_json}

## 输出要求

输出中的 Region 只使用输入目录提供的临时 ID，不重复输出 Region 的名称和描述。

matches 表示已经确认的对应关系：

- known_region_ids：对应的操作前 Region ID 数组；
- current_region_ids：对应的操作后 Region ID 数组；
- reason：建立该对应关系的简短视觉依据。

new_current_region_ids 只包含操作后真正新增的 Region ID。

unresolved_current_region_ids 只包含当前证据不足以确认来源的操作后 Region ID。

每个操作前 Region ID 最多出现在一个 match 中。

每个操作后 Region ID 必须且只能出现在以下一个位置：

- 一个 match 的 current_region_ids；
- new_current_region_ids；
- unresolved_current_region_ids。

只输出 JSON，不输出分析过程或其他文字。

输出格式：

{
  "matches": [
    {
      "known_region_ids": ["A1"],
      "current_region_ids": ["B1", "B2"],
      "reason": "简短的视觉依据"
    }
  ],
  "new_current_region_ids": ["B3"],
  "unresolved_current_region_ids": ["B4"]
}
```

已完成的真实 `qwen3.7-plus`、temperature 0 验证：

- Clock 闹钟卡片展开：四组 Region 均正确一对一延续，无新增或 unresolved。
- Settings 标题栏菜单展开：菜单 Region 被判为新增，没有错误映射到背景页面。
- Ubuntu Clocks 空 Alarms 页面点击 `Add Alarm`：前后截图分别独立执行页面观察；后图观察产生三个 `New Alarm` 对话框 Region，映射结果将三个 ID 全部判为新增，没有补造 ID，也没有错误匹配旧的 Add Alarm 区域。
- 三组结果均满足“每个操作后 ID 恰好归类一次”的输出契约。

验证结果位于：

- `artifacts/new_region_mapping_prompt_eval_20260728/`
- `artifacts/observed_new_region_eval_20260728/result.json`

## 7. Region 探索账本与确定性调度

状态：原则已确认，不调用 VLM

页面观察得到的 Region 目录是当前界面的候选表。Region 映射将本次临时 ID 对应到稳定 Region 身份后，框架为每个稳定 Region 保存实际观察、动作尝试和结果证据。

调度由框架根据账本确定性完成：

1. 只保留当前 active interaction surface 中仍然可达的 Region。
2. 有完成证据的 Region 直接跳过。
3. 没有完成证据的 Region 保持待探索；一次观察、一次选择或一次失败都不会自动将其标记为完成。
4. 动作或模型调用因临时故障失败时，按调用所属步骤的重试预算处理；预算耗尽后暂时跳过该 Region，继续其他候选，但保留未完成事实。
5. 从剩余候选中优先选择从当前状态可达距离最近的 Region；距离相同时使用稳定的视觉阅读顺序。
6. 已知 State 重访时复用稳定 Region 账本，不重复执行整页观察和滚动。

Region 内部观察确认其中没有可探索入口时，可以把该观察结果作为完成证据。重复结构的结果只有在代表成员的真实探索结果足以支持共享时才传播，不能仅凭名称或外观相似跳过其他成员。

只有当前页面的全部可达 Region 都具有完成证据时，才能判定该页面的 Region 探索完成。因持续故障而暂时不可用的 Region 不计为完成，应在运行结果中保留未完成原因。

## 8. Region 内部观察

状态：待逐段确认

目标：只观察调度器选中的 Region，返回该 Region 当前真实可用的功能入口和状态。当前尚未确认是否始终使用完整截图、如何指示目标 Region，以及何时需要局部长图。

## 9. Explorer 决策

状态：待逐段确认

目标：根据当前 Region 的候选入口、已探索结果、待探索结果和动作历史选择下一目标。Explorer 的选择只影响调度，不直接证明其他目标已经覆盖。

## 10. Grounder 定位

状态：待逐段确认

目标：在动作执行前，用当前实时完整截图定位 Explorer 选中的单一目标。历史坐标只能作为诊断证据，不能直接作为本次点击真值。

## 11. Observer 与图反馈

状态：流程原则已明确，Prompt 待重新确认

- 动作后使用新截图记录真实可见结果。
- 结果与预期不一致时保留实际落地状态，并让 Router/Explorer 基于事实重新规划。
- 模型调用失败可以重试，但重试不重复 GUI 动作。
- 持续无法判断的尝试保持 unresolved，并继续其他可探索工作；不能伪装成成功、覆盖或遍历完成。

## 12. 当前代码与目标设计的差距

截至 2026-07-28，运行工作树仍包含未提交的历史修改和临时实验，本节只做盘点，不表示确认：

- `PAGE_MAP_PROMPT` 在工作树中仍是此前的短版中文 Prompt，尚未映射为第 4 节的正式页面观察 Prompt。
- `BlockFirstInventoryExperiment.discover()` 仍包含额外的 `semantic_active_region_filter` 调用。第 4 节正式 Prompt 已在同一次调用中负责 active surface 和候选 Region，因此该额外调用不属于目标流程。
- `prompts/interface_scope.py` 及其在身份、Region 映射 Prompt 中的复用仍是未确认实验，其中包含我们决定不继续叠加的共享硬定义。
- 页面身份、Region 集合映射、Region-local 观察和 Observer 的部分代码已经存在，但 Prompt 与数据契约尚未按本文逐段重新核对。
- 当前没有一轮基于本文完整流程的 Settings、Clock 或 Calc 真实遍历结果。

代码映射阶段必须逐项对照本文，删除被新流程替代的旧调用；不能在保留旧调用的同时再追加一层补丁。

## 13. 完成目标

本轮 Prompt 和流程重写完成时应满足：

1. 菜单、对话框和应用页面能够稳定选择正确的当前交互界面，被动提示不会错误接管页面。
2. Region 目录保持高召回，并通过相邻状态集合映射吸收划分抖动。
3. 只有被调度的 Region 才触发局部观察，重访不重复支付已经稳定的观察成本。
4. Region 延后、重复覆盖和完成都有可审计依据，不靠名称、位置、面积或控件类型硬编码。
5. Explorer 看到足够的当前截图、Region 上下文和真实动作结果，但不接收无关的全局图文字。
6. Grounder 对每次动作使用实时截图，Observer 把实际结果反馈回图。
7. Settings、Clock 和 Calc 的保存截图 Prompt 检查通过后，再进行真实 VM 遍历验证；保存截图测试不冒充真实遍历完成。

## 14. 讨论顺序

下一步只讨论第 6 节“相邻页面 Region 集合映射”：先确定一次调用的目的、输入和最小输出，再逐段写 Prompt。确认并提交后，才进入 Region 调度与筛选。
