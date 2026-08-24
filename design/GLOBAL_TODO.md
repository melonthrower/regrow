# 全局待办

本文只记录已经确认需要保留、但明确延期实现的跨阶段工作，避免待办只存在于对话或历史
实验中。当前模块行为仍以 `CURRENT_FRAMEWORK.md` 和对应 `design/modules/*.md` 为准。

## 遍历后的 Region 原地功能观察

状态：**已确认方向，延期到遍历相关 Prompt 全部定稿后处理**

- [ ] 设计并验证“Region 原地功能观察”Prompt。
- [ ] 使用遍历阶段已经保存的完整截图、Region crop、所属 Page/State 和到达路线，离线发现
  不会打开新内容、但能够完成用户目标的原地功能。
- [ ] 以一项可完成的操作目的组织共同使用的控件，避免逐个枚举 Calculator 数字键、运算键等
  重复控件。
- [ ] 观察结果只登记为待验证的功能候选；不能直接写成 Capability 或真实完成证据。
- [ ] 后续指令采集沿遍历图返回对应 State，实际执行并验证候选功能。

边界：

- 实时界面遍历继续只探索会进入、切换、展开新内容，或解除当前内容限制的入口。
- 不把原地功能重新塞入 Region 功能入口 Prompt，避免扩大实时遍历动作空间。
- Calculator 计算、表单填写与提交、原地开关或数值修改等属于本待办。
- 会显露新可探索内容的展开、菜单、弹窗和 Unlock 仍属于实时遍历。

相关设计背景：

- `design/specs/visual_traversal_prompt_rewrite.md` 的“功能组合观察”未决章节。
- `design/modules/visual_traversal.md` 的 Region-lazy 感知与后续 capability/collection 合同。

## State 有向执行图与 Operation 可达成本

状态：**v1 离线规划合同已实现；任意实机 State 起步和根 State 恢复仍未接线或实机验证**

已确认决策：

- v1 采集任务统一从可复现的应用初始 State 出发，所有 `access_distance` 与任务最短路径默认以该根 State 为起点。
- 后续可升级为任意实机 State 出发；升级前必须先以实时截图 fail-closed 地定位当前具体 State，不能用最近 State、
  Page 名称或无向距离猜测。

- [x] 以具体 `State` 作为执行图节点，以真实成功且落地已验证的 GUI 动作为有向边；
  `Page` 只聚合具有相同主要功能目的地的 State，不作为最短路径节点。
- [x] 把原 route-facing 无向 `state_distances` 收窄为只沿 verified 有向边的
  `directed_route_distance` 服务 Router、Scheduler 和采集；忽略方向的邻近性只服务
  Page/State/Region Identity 候选召回，不得作为可达跳数。
- [x] 为 canonical Operation 从其所有当前可执行的 State-local Operation binding 派生
  `access_distance`：到来源 State 的最短有向成本，加上让所属 RegionOccurrence 和本地
  Operation 真正可见、可 grounding 的 `reveal_cost`。v1 功能表的 `locations` 只表示已可执行、
  可 grounding 的本地 binding，故 `reveal_cost=0`；当前 State 已直接提供该操作时距离为 0。
- [x] 另行派生 `completion_cost`：`access_distance` 加上执行目标操作、必要参数步骤和完成目标
  所需的后续真实 GUI action steps；不能把“入口距离为 0”写成“任务无需动作”。
- [x] RegionOccurrence 与本地 Operation 可以在规划视图中作为 State 的零成本包含/可用关系；
  canonical Region/Operation 只负责跨 State 语义聚合，不能成为连接多个 State 的零成本路由节点。
- [ ] 采集时从明确的可复现起始 State 或当前已验证 State 出发，对候选 Operation 的全部合法来源
  求最小成本；离线 planner 已严格使用有向路线并默认唯一根 State，但逐跳 fresh grounding、落地 State
  验证和任意 verified live start 尚未接入真实采集。
- [x] 为任意实机起步实现独立、只读的 `KnownPageStateLocator`：先由调用方确认目标 App 与 Page，再按该 Page 的
  State 摘要、持久 Region/Operation 结构和候选截图匹配当前帧；只返回精确 `known state_ref` 或 `unresolved`，
  不在采集阶段临时新建 State 或污染遍历图。该 helper 已接入模块化 traversal resume 的 Page→State 启动定位；
  尚未自动替换 M13 采集的根计划，`unresolved` 后恢复根 State 仍属下项。
- [ ] 明确根 State 的恢复合同：冷启动、数据保留重启或恢复快照后必须真实到达同一持久 State；若应用记住上次页面，
  需要 verified route 返回根 State，不能把“重新启动应用”本身当作已经回到根节点。

v1 已确认边界：

- 每个真实 GUI primitive 统一计 1；`execution_steps` 必须是正整数，默认 1。
- `completion_cost` 只计算到目标结果出现，不包含验证、清理或恢复到可复用基线。
