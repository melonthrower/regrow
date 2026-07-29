# 视觉遍历模块当前状态

最后更新：2026-07-28

本文是 `gui_rewalk/src/core/visual_traversal/` 的当前真值。历史设计、旧实验和旧版超长
模块文档已归档到 `design/changelog/visual_traversal_history_through_2026-07-19.md`。

## 1. 模块职责

视觉遍历模块把截图转成可验证的 Page@Variant 图，并在安全条件下持续发现页面：

```text
bootstrap/register
  -> keep the screenshot/VLM-confirmed cursor identity
  -> enumerate source-local pending targets -> VLM Explorer chooses one action
  -> live rebind and dispatch
  -> register actual landing
  -> verify/commit or quarantine/recover
  -> route to nearest remaining frontier
  -> finish and emit completion evidence
```

它不负责旧 A11y 图遍历、业务领域 prerequisite 推断或 M13 多能力任务规划。

## 2. 当前文件边界

| 位置 | 当前职责 |
|---|---|
| `visual_engine.py` | 依赖装配、兼容 wrapper、共享运行账本和少量编排接口 |
| `runtime/runner.py` | 主状态机协调器 |
| `runtime/bootstrap.py` | 初始页面、resume 和启动登记 |
| `runtime/scheduling.py` | frontier 选择、目标页面调度和 Router 接入 |
| `runtime/execution.py` | 点击前实时绑定、attempt 开始和动作投递 |
| `runtime/landing.py` | 落地登记、效果判断、commit/quarantine/recovery |
| `runtime/recovery.py` | off-app、动作异常和路由后的恢复 |
| `runtime/region_observation.py` | 新 State 的 Region-only 登记、单 Region 按需观察与重试 |
| `navigation/frontier.py` | 可执行候选过滤和覆盖账本策略 |
| `navigation/router.py` | verified graph 规划、逐跳执行、Back、重规划和 hard reset |
| `state/registration.py` | 新观察登记、Page/Variant 与 capability 更新 |
| `state/resolver.py` | 普通落地与 Router 共用的 KNOWN/SAME_PAGE_VARIANT/NEW/UNRESOLVED 身份入口 |
| `state/map_guided.py` | 点击后有界候选、模板证据和 VLM 页面选择 |
| `state/identity.py` / `state/matching.py` | Variant、元素和观察身份辅助 |
| `grounding/` | 感知、滚动、长图、Region 与 below-fold 定位 |
| `live_targeting.py` | 当前帧目标重绑定、Region/overlay 几何门和 locator 合同验收 |
| `visual_resume.py` | schema v3 到运行账本的原子重建 |

更细的维护路径见 `design/modules/visual_traversal_file_map.md`。

### 2.1 身份优先与 Region-lazy 感知

正式 semantic 路径采用以下顺序：

1. `state/resolver.py::IdentityResolver` 先对当前完整截图给出
   `known | variant | new | unresolved`。普通 registration 与 Router 共用同一实例和同一
   Page pairwise judge；身份调用不依赖整页控件观察。
2. `known` 复用 State 的 `semantic_blocks`、`region_observation` 和 elements，
   不重新枚举整页控件。当前截图仍作为 Observer 和单目标 Grounder 的实时证据。
3. `new` 由 `runtime/region_observation.py::register_region_map()` 调用 Page map，
   只登记 Region 目录。Page map 有多个候选 Region 时，`BlockFirstInventoryExperiment`
   用同一截图追加一次 active-region filter；筛选只返回当前操作界面的候选 ID 和界面名，
   单候选结果跳过。无效或空筛选使本轮 Page map 失败关闭，由登记层既有三次预算重试。
   `variant` 走同一登记路径。source-local 与全局候选若都被 Page VLM 判为同页变体，
   Region VLM 会分别比较这些候选；框架按 unresolved 最少、持久对应最多选择映射参照并
   继承该参照的 `page_id`，不使用 Region name/role 的字符串兜底。
   只有 `same_page_variant` 的当前候选目录与选中的稳定目录做集合映射，允许
   1:1、1:N、N:1、N:N；映射输入包含动作前后完整截图和触发动作，只规范化当前
   节点分区，不把集合中的多个稳定 Region 全局合并为同一 ID。`different_page`
   的 Region 身份按 Page 隔离，当前目录全部登记为新 Region，不跨 Page 继承区块或元素。
   Region 的控件清单初始为空，`observation_status=pending`。
4. `schedule_frontier()` 在当前 Region 没有待处理控件时观察一个 pending Region：
   完整截图定位 Region，`context_crop` 请求只列该 Region 的控件。新增控件进入原有
   source-local frontier，Explorer 仍只接收一个 Region 的 pending/verified 简表。
5. 单个 Region 失败最多三次；失败不会清空其他 Region，也不会生成“无控件”结论。
   所有其他工作耗尽后，只要仍有 unresolved Region 就以
   `region_observation_unresolved` 结束。

同页新变体还持久化 `region_transition.v1`：来源/目标 State、延续 Region、新增
Region、消失 Region、无法映射 Region，以及触发动作的 `attempt_id`。只有模型明确
给出 `same_page_variant`、区块映射成功且新增集合可用时，才生成
`result_binding(kind=introduced_region)`；证据不足保留为 unresolved，不猜一个对象。

旧整页 `semantic_inventory` 保留为显式环境回退与 fixture 兼容路径，不再是正式
semantic traversal 的默认首屏/落地感知合同。Region-lazy 启用时，启动欢迎页或对话框
按当前最前景 surface 自身登记和探索，不再先支付旧的整页 interruption inventory。

## 3. 主状态机

`runtime.runner.run_traversal()` 是当前唯一主循环：

1. `bootstrap_traversal` 登记或恢复初始页面；未知/off-app 画面不能成为恢复起点。
2. 每轮沿用最近一次实时 registration 已确认的 cursor；不再用 Region/按钮集合二次改判页面。
3. 当前 Region 尚未观察且当前没有已发现候选时，先定位并观察一个 Region；持续失败最多三次，
   unresolved 保留在账本中。
4. `_unvisited_candidates` 从当前 Page@Variant 中去掉已结案/终止/明确安全 veto 项，生成
   source-local 待选目标；Explorer 每次只处理一个功能区，并根据当前截图、该区待选按钮、已验证
   动作及实际结果选择一个 CLICK。
5. 当前页没有候选时，`schedule_frontier` 把仍有 Region/控件工作的节点一次性交给 Router；
   Router 用单次等权 BFS 选择最近目标，同 hop 时保持图中的候选顺序，然后执行对应路线。
6. `plan_candidate` 建立候选上下文和 stateful probe/restore 约束，但不触碰环境。
7. `execute_candidate` 在当前帧重新定位目标，先写 attempted，再调用环境动作。
8. `process_landing` 登记真实落地，判断效果并 commit，或 quarantine 后恢复源页面。
9. 达到预算、off-app 上限、恢复失败、Region/滚动不完整或 frontier 耗尽时停止。
10. `finish_traversal` 保存图和证据；CLI 另行生成 `completion.json`。

`frontier_empty` 只表示调度器没有更多可执行候选，不能单独解释为 certified。

## 4. Frontier 与 Explorer 合同

- 正式 Region Inventory 只负责发现和描述所选 Region 中语义可区分、当前可见的
  action affordance。每项只由 `id/name/description/interaction/enabled/
  execution_safety/state` 构成；不输出坐标、目的页、探索优先级、`navigation`、
  `shallow`、`group` 或能力完成结论。Region 名称/描述定义语义归属，完整截图只作
  上下文，Region crop 提供控件证据；同页其他 Region 的名称/描述用于避免跨区重复登记。
  仅以连续序号或坐标区分、交互语义相同的重复目标压缩为一个代表项；可见名称代表不同
  对象、内容或目的地时仍分别登记。
- 旧整页回退 semantic inventory 一次输出临时界面摘要、surface、surface/area 是否可滚动、每个 area 的
  `bbox_1000/name/context_labels`，以及控件的
  `name/purpose/expected_immediate_effect/visible_state/evidence/selected/enabled`、
  `execution_safety` 和 `changes_available_controls`。离散状态控件才附加
  `state_axis/state/state_effect`；同一互斥选择集共享 `state_axis`，
  框架再投影为内部兼容的 `category/risk/stateful/state_key/state_value/effect_scope/reversible`。
  模型不输出 `result/group/category`、持久 ID、目标框、`type` 或目的地，也不再追加 group-review
  或 block-localization VLM。
  block 以可见容器边界和共同移动关系划分；同一容器内会一起移动的语义小节不得因主题不同而拆开，
  固定交互框架与其中独立移动的内容视口则必须分开。顶层 `surface_scrollable=true` 与 block 全 false
  冲突时只追加一次 movement-only 复核；它只输出父滚动视口，不枚举或改名控件。框架将该视口登记为
  不拥有元素的 `scroll_viewport` 父 Region，原功能 block、元素归属和悬浮控件保持不变。复核图像只
  保留首次登记的 active blocks，区块外背景用黑色遮蔽且不得作为滚动证据。提示和解析器都不按顶部、
  侧边、宽栏或宽高比补猜。
  `enabled` 只来自当前画面的明确可用/灰置证据；`false` 直接记录节点局部 `disabled`，不调用目标定位。
  `display` 是 UI 中只帮助用户理解
  当前界面的只读功能标签或图形，不可点击且不会显露新功能。
- 框架维护 Page -> Region -> element 的稳定身份、source-local 动作账本、已验证 ActionEdge 和实际
  落地结果。当前 Explorer 只开放 CLICK；同一来源控件已有 landing-verified CLICK 时，其当前动作
  空间已穷尽，由框架直接标记 `complete`，不再发回模型。
- 正式 inventory 不输出 `group`，重复数据实例只有在截图足以证明同一交互模板时才压缩成一个
  代表控件。旧缓存/fixture 的 group 仅保留兼容行为，不再触发正式模型复核或生成新分组。
- Explorer VLM 接收应用名、平台、完整当前截图、当前界面、当前 Region 的人类可读名称/描述，以及该区
  pending 控件的名称、描述、可见状态、执行安全性和有界失败历史，当前界面所有 Region 的 verified 控件/实际边和同一稳定 Region 在其他界面中的 verified
  按钮/实际边简表。跨界面记录不按名称自动覆盖当前 occurrence，而是由 Explorer 结合当前截图
  判断。截图中的其他功能区只作上下文。prompt-local
  `cN/vN` 只供本次选择；Region、element、State 等持久 ID 不暴露给模型。
- pending 按钮还携带本轮框架已经观察到的有界失败历史，例如当前帧无法安全绑定目标、环境动作
  投递失败、动作无效果或落地不一致。该历史只帮助 Explorer 理解此前尝试，不强制其判定按钮
  等价、缺失、`covered` 或 `semantic_only`；当前截图支持重试时，Explorer 仍可选择该按钮。
  失败结案、重试预算和 completion 仍由框架决定。
- Android 当前只接受 AndroidWorld `click`，桌面当前只接受 OSWorld `CLICK`。Explorer 只给出
  `choice_id`，实时 grounding 仍负责当前帧坐标。完整多动作合同保留给 Router/执行层，但暂不属于
  Explorer 的探索空间。
- Region Inventory 元素保留该 Region 本次定位得到的像素 bbox；单目标 Grounder 同时接收
  Region 名称、同区 sibling 和规范化 Region bbox。默认先在带少量上下文的 Region 裁图中定位；
  若裁图结果越出该 Region，则只重试一次整图，并继续用同一个 Region bbox 约束结果。返回点即使
  满足 JSON/坐标合同，只要最终仍落在所属 Region 外，就以 `region_mismatch` 失败关闭，不能点击
  背景中的同名或同功能入口。
- return-path judge 已确认但因同页其他功能尚未完成而标记为 `deferred_return` 的控件，不再在
  成为该 Region 唯一剩余候选后交给 Explorer 重复判断。框架直接执行对应平台的 CLICK，并仍以
  实时 grounding 和落地身份验证返回边；普通候选仍必须由 Explorer 选择。
- Explorer 输出 `covered`、`semantic_only` 和最多一个 `next_action`，三者都必须带简短理由。
  `covered` 必须引用另一个有真实 verified attempt 的代表按钮，不能让按钮代表自己；
  `semantic_only` 表示可见语义已经足够且执行不会发现另一功能界面或入口。VLM 不返回 `DONE`；
  框架在当前区全部按钮被 verified CLICK、covered 或 semantic_only 解释后自行结案。
- `covered` 的语义判断归 Explorer：它比较当前按钮与代表按钮造成的界面/状态变化和后续功能空间；
  只有参数值或数据实例不同、而功能机制与后续功能空间相同时，可以复用代表结果。每项覆盖还要由
  只读 Observer 根据当前截图和代表的真实结果独立确认。Observer 不要求文字相同，共享位置、类别、
  Region 归属或数据值差异也不自动判等；框架不按名称、界面布局、同一 area 或旧 group 替模型判等。
  跨 State 覆盖只允许引用同一稳定 Region 中的 verified 事实。
- 首次回复中的每个分类与 `next_action` 分别校验。无效分类直接丢弃，其按钮保持 pending；若同一
  回复的 `next_action` 引用真实待选按钮、动作类型和理由都合法，框架可执行该动作而不追加修复
  调用。只有没有合法动作且仍有未解决按钮时，才用同一截图、未解决按钮、verified 边简表和具体
  错误局部纠正一次。纠正仍失败时，首次回复中已经独立通过合同校验的分类继续生效，无效证据不
  持久化；当前 State/Region 暂时退出可选 frontier，框架继续同页其他 Region 和其他 State。其他
  可用 frontier 耗尽后，该 Region 再获得一次独立决策机会；若仍无合法动作，则以
  `explorer_unavailable` 保留未完成证书，不把其中按钮标为已覆盖、缺失或 terminal。
- 公共 VLM JSON 解析器在同一回复出现多段完整 fenced JSON 时只采用最后一段可解析结果，然后仍
  执行上述角色合同校验。模型可以在回复中推翻草稿，但较早草稿不能覆盖最后的明确修正。
- 共享 Region 只限定可提供的跨界面证据范围。Explorer 明确判定等价且 Observer 返回
  `same_result` 后，可引用另一 State 的真实 verified 动作把当前 occurrence 记为 `covered`；
  框架保存代表来源和元素，但不会把它写成当前 State 的 verified attempt、ActionEdge 或 route
  evidence。路由仍只相信真实 source-local 动作事实；相同 element UID 自身也不能自动传播覆盖。

## 5. 页面身份

- Region-lazy Page map 先从整张实时截图提出候选 Region；候选多于一个时，同一截图上的
  active-region filter 按统一的“最前方、实际接收下一步操作”定义只保留当前操作界面的
  Region，单候选不增加调用。旧整页回退
  semantic inventory 才在同一次调用内继续枚举 area 与控件；
  overlay 即使只占小区域也优先，背景只作宿主页语义上下文且不得输出。顶层 `surface_kind`
  是整图阶段的唯一结构化结论；block role 只负责组织内容，不能触发 surface 重判或覆盖顶层结论。
  只列下一次点击能触发自身功能的前景控件；被前景层接管的背景控件不得输出。模型不再承担
  `scope/interaction` 分类，旧缓存和 fixture 才兼容读取这些字段。
- Page map 的 Region 分区描述“预计共同呈现的内容”，不是“一个区块只对应一个功能”。
  模型依据当前截图中的容器、视觉边界和呈现关系进行一次观察级划分；可独立出现、消失或
  被替换的部分应当分开。名称和描述只概括可见内容范围与呈现关系，`rN` 只在本次回复中有效。
- Region 是当前操作界面中预计共同呈现的一组内容，可以包含不同功能和只读信息；Region
  本身不以“是否直接可点击”定义。只有其中本帧可直接接收操作的控件进入 Explorer；仍然
  可见、但被前景界面接管的底层栏或面板只作截图上下文，不属于当前 Region 表。
- 无操作入口的信息提示浮层（toast/snackbar/banner/tooltip）不成为 Page、Region 或按钮；若提示
  浮层含 Undo、View、Close、链接等真实入口，只登记该入口而不把提示正文强制变成按钮。此类非阻塞
  提示不遮蔽底层页面，真正接管交互的 dialog/menu 仍按 active surface 处理。
- semantic inventory 顶层 `passive_feedback_present` 只表示当前帧仍有无操作入口的临时提示。
  登记层看到该值为 true 时不登记当前截图，而是有界地重新抓取稳定画面并用
  `force_refresh=True` 重做清单；清除后的截图和元素才进入 Page/Variant 身份、Region 与落地验证。
  两次刷新仍为 true 时失败关闭，避免提示遮挡/消失制造伪状态。
- `page` 名称描述当前最前景功能界面本身，不沿用不可操作的背景标题。同一活跃界面的临时文字、
  数据或命名措辞变化不产生新身份；前景界面新增或移除一组自己的功能入口时才是不同状态。

### 5.1 普通点击后的登记

正式路径由 `IdentityResolver` 统一处理普通落地与 Router；以下
`registration._try_map_guided()` 细节只描述
`GUIWALK_REGION_LAZY_INVENTORY=0` 的旧整页回退兼容路径：

- `Router.expected_destinations()` 构造已验证的一跳候选，顺序为点击标签的已知目标、源页面、
  其他 verified sibling 目标和图前驱；全部候选都会进入第一轮，不按数量截断。
- `confirm_arrival()` 先按稳定 Variant 去重，不使用当前 VLM 临时页面名称做严格相等筛选。
  第一轮使用全部局部邻居，未命中再扩展到全部已登记界面。多个候选先按已登记的可分性文本描述
  选择可能项，再逐张与当前完整截图比较；首选不匹配后继续剩余候选，不能直接判 `NEW`。页面裁判
  不制作候选 atlas，也不接收名称、区块、元素、持久 ID 或动作预期。裁判以最前景
  活跃界面的功能入口及组织为准；临时消息、动态内容、时间、数据和轻微视觉差异不影响匹配。
  同一页面/独立滚动容器的不同视口位置仍属于同一界面，即使当前可见条目子集不同；仅当差异可由
  同一容器内滚动解释时合并，新增前景 surface 或改变功能组织仍必须分开。
- 一个待登记界面与已登记界面同名时，框架逐个取出全部同名节点的 canonical 完整截图，与当前
  完整截图做两图裁判。命中先确认同一 Page；Router 前向进入还要确认候选执行 State 的首次
  verified 前向宿主 Page 与当前来源 Page 一致。宿主一致才复用旧稳定 State；宿主不同则沿用
  旧 `page_id`，但用当前实时 inventory 新建 source-local 执行 State。return、dismiss 和
  shared peer-navigation 不做该前向拆分。`back=true` 的可见返回控件在提交时写
  `return_via_control`；旧图若遗漏该字段，Router 从同一来源 State 的元素身份恢复该语义。
  若旧元素也没有 `back=true`，但已验证点击在当前 route context 中落回该执行 State 的实时
  进入来源或导航栈中的更早祖先，则只在该上下文恢复 `return_via_control`；这覆盖一次关闭多层
  flow 的真实返回，不按控件名称猜测，也不改变其他来源下的动作语义。全部 Page 候选不同才让
  名称消歧调用为旧界面和当前
  界面生成不同的简短功能名称。名称变化不修改任何已分配的内部身份。
- VLM 选择来源兼容的旧候选后，普通实时感知只刷新该状态的截图和元素，不允许 Region、名称、
  `surface_kind` 或内容规则改判为另一状态；VLM 命中来源不兼容的同 Page 候选时，普通登记只
  复用 Page 身份，不复用旧 State 的元素账本。
- `NEW` 或上述 source-local 执行 State 拆分才进入普通感知/登记路径；确认来源兼容的旧页面时
  可复用其持久身份与稳定元素。stateful、restore 或同页像素变化的落地禁止走纯继承，必须执行
  一次普通实时感知。
- overlay/dialog/menu 的 Region 定义可以跨页面共享；只要它提供自己的一组功能入口，就按该
  活跃界面自身命名并形成独立 Page@Variant 点。返回目标若依赖进入路径，由 source-local
  attempt/route context 记录，不把背景页面写入该活跃界面的身份。
- 已分配的 `page_id` 冻结；revisit 刷新实时截图和 observation，但稳定 Region 表只经节点间
  VLM correspondence 合并，不能由本轮 raw inventory 改名、扩展或重算 Page。
- 页面身份确认后，框架把两个节点各自的稳定 Region 文本表一次性交给 VLM；VLM 只回答两个
  页面内哪些 Region 属于同一个区域，并给出两边最终 Region 表。框架把本次局部标签映射回稳定
  `region_id` 后才允许共享和合并。raw role、raw target wording、临时数组 ID、`category` 或
  UI `type` 都不能直接参与去重、路由或页面合并。

- 该合同在 Page、Region、scroll viewport 和 Router landing 统一为四条规则：框架拥有稳定身份；
  页面以本次完整截图为证据；Region 只在页面身份确定后由 VLM 对齐两边已登记文本表；动作完成后
  若预测错误则以实时落点修正预测边。映射不可用时 fail closed，不得退回字符串同名、按钮集、
  pHash 近似或历史坐标合并。
- 同一来源动作存在旧预测边与后来的 live-corrected 边时，动作账本保留两者；路由视图根据纠正
  attempt 的 `predicted_target`、`actual_target` 和 `prediction_match=false` 隐藏旧预测目标。
  普通前向动作的纠正跨进入上下文生效；只有明确的 Back/return 动作读取 `route_context`，因此
  其他进入上下文的合法返回目标不受影响。
- 复合控件把稳定功能名放在 `name`，把当前子按钮/值/状态放在可选 `action_label`。重访只刷新
  alias 与实时状态，不因 `Sign in`、`Connected` 等文案变化而换 ID；与稳定名相同或属于纯展示
  内容的 alias 会被清理。grounding 与文字回退优先使用 alias，图和 capability 仍使用稳定功能名。
- 单目标 grounding 解析器校验 `found`、`coordinate_space`、规范化整数 bbox、正面积，以及点击点
  位于 bbox 内；Region-map 可见目标使用同一几何合同。合法结果直接成为当前帧点击点，不再强制
  调用 target Reviewer 或因 Reviewer 拒绝而重复 grounding。诊断 artifact 仍保存红色目标框和
  黑色点击十字，并用 `locator_schema_validated` 记录本地验收；可用性与安全继续由
  inventory/frontier 处理，动作效果由 fresh landing 处理。`AnnotationReviewer` 保留给显式调试和
  旧 SoM 质检路径，不参与正式 semantic 点击热路径。

#### Region 同现分区后续 TODO

- 用相邻 State 的实际出现/消失证据区分“单次 Page map 抖动”与“Region 生命周期真实拆分或合并”。
- 调整当前 1:N / N:1 分区规范化：确认成员能够独立出现后保留独立 Region，不再强制折回旧的
  单 Region 分区；仅属划分抖动时才复用旧分区。
- 将 Region 同现关系与控件功能等价、Explorer 覆盖结论分开。处于同一 Region 只能提供局部上下文，
  不能让其中一个控件的验证结果自动覆盖其他控件或能够独立变化的 Region。
- 保留 `region_transition.v1` 的 introduced/removed/result binding，使“创建对象后出现的新 Region”
  仍能被后续采集 recipe 可靠引用。
- 在复用旧图或 resume 前记录 Page-map 分区合同版本；旧合同产生的 Region 表不得在没有重新观察证据
  时被解释为新的同现分区。

### 5.2 Router 落地身份

Router 每次计划内跳转、Back 或恢复后都调用只接收当前 observation 的身份函数：

- 最终导航目标不参与第一轮独立候选选择；source 只用于确定局部图邻居。若独立选择命中一个
  与计划 `dst` 不同的相似已知页面，Router 才额外对 `dst` 的登记完整截图做一次两图验证：
  两者都匹配当前帧时，将这次歧义落地归到计划节点；`dst` 验证失败时仍保留独立识别出的
  实际落点并重规划。
- 第一轮使用 source 本身及其全部 verified 前驱/后继邻居，不按临时名称删除候选；第一轮未命中，
  第二轮再扩展到全部已登记页面。候选选择只使用已登记的简单可分性描述提出比较顺序，最终身份
  仍由登记完整截图与当前完整截图的两图裁判决定。
- 页面裁判每次只接收一张登记截图和一张当前截图；不传 atlas、候选编号、名称、区块、元素列表、
  持久 ID、`surface_kind` 或动作预期。
- Router 不再先做整页语义感知。统一 IdentityResolver 直接按 source-local、再全局的候选顺序，
  逐对比较登记完整截图与当前完整截图；可读名称不再是身份调用的前置。
  `same_page_variant` 只作为暂定关系继续检查其余候选；任何已有候选的 `same_state`
  命中优先复用该 State，只有其余候选均被排除后才登记新 Variant。
  只有规范化像素严格相同且唯一的截图哈希命中可以跳过模型；pHash 不排序、筛选或合并候选。
- 返回实际页面后，Router 才与计划 `dst` 比较；不一致则从实际落点重规划。若局部和全局候选
  都返回未知，同一张实时 on-app 截图进入普通登记路径；登记出的新 State 或重访 State 作为
  实际落点。只有画面缺失/off-app 或普通感知登记也失败时才失败关闭。
- 点击进入外部应用或系统浮层、再由 Back 返回目标应用时，恢复登记把点击前最后一个可信
  State 作为 source-local 候选上下文；真实 relaunch 也先用原 State 的局部邻居。该上下文只
  缩小第一轮候选，未命中仍扩展到全图并采用真实落点，不能把原 State 强制当作恢复结果。
- 目标动作后的 focus guard 使用动作前已确认截图、动作后截图、来源界面和被激活控件判断连续性；
  画面像常见系统应用不等于所有权已经转移。普通独立 focus 检查仍可按单帧缓存，动作上下文判断
  不使用只含动作后帧的缓存键。
- Region 比较只发生在页面身份已经确定之后。新节点先登记当前状态下可直接互动的 Region；随后
  将新节点与来源节点的 Region 文本表比较。两个已知节点之间只比较各自已有的 Region 表，不发现
  新 Region。一次调用完成整对节点的对应关系，不逐 Region 调用，也不向 VLM 暴露稳定 ID。

## 6. Router 合同

- `plan_route()` 对 verified 边和共享 Region 上目标唯一的预测边做等权最少 hop BFS；两者没有
  人工权重差。状态型控件由探索事务执行并恢复，不得继承成 Router 中转边；目标未知、共享目标
  有歧义、多步 recipe-only 和隔离边也不进入路由。
- 全局 frontier 选择复用同一套 BFS 语义，一次寻找全部待探索目标，而不是为每个目标重复
  构造和搜索路由图；目标深度优先，同深度按调度器传入的图顺序打破平局。
- 共享预测边只是 `can_execute`，不是 `can_trust`。当前来源没有真实点击证据时不得标为
  verified；预测与实时身份不一致时记录原预测和实际落点。普通前向动作修正该 source-local
  canonical action 后重规划，返回动作则只修正当前进入上下文。
- 每个 hop 都重新定位并执行 selector，然后独立识别实际落地；不得用计划目标兜底。
- Router 从图中读取已映射的稳定 Region 与 canonical action 描述。普通 Region 直接在当前完整
  截图定位；可滚动 Region 使用当前完整截图与首次登记保存的 Region 长图联合定位。不枚举当前
  raw inventory，也不做 raw label/role 字符串匹配。历史节点元素只提供动作语义，不提供可执行
  坐标或固定滚动次数。
- 属于已确认可滚动 Region 的待选目标优先把当前完整截图与首次登记保存的 Region 长图一起交给
  单目标 VLM，输出 `visible|above|below|absent|map_mismatch|uncertain`。`above/below` 每次只执行一个
  区块内有界滚动段，随后立即以新截图和同一长图重判；画面不再移动、达到长图登记安全上限或模型
  无法继续对齐时 fail closed。`absent` 只有长图也不含目标时成立。`map_mismatch/uncertain` 或长图
  缺失时记录本次 occurrence 的定位失败并继续其他候选；不再回退 canonical top +
  `scroll_steps`，任何路径都不得使用历史坐标点击。
- 长图联合定位只在目标完整操作框严格位于当前 Region 的纵向可见边界内时接受 `visible`。
  bbox 接触上边界或下边界分别转为 `above` 或 `below`，使用 Region 中心继续一个滚动段后重判；
  仅露出标题、图标或其他文字不能证明该控件可安全点击。提示合同和 runtime bbox 验收执行同一
  规则，runtime 验收不增加模型调用。目标执行滚动复用采集路径的 Region-relative 手势比例，
  小型独立滚动区块不再按整屏 `0.42` 跨度移动。
- 实际落到另一个已知页面，或未知画面被普通登记为实际 State 时，都从该 State 重规划。
- 已确认 hard-reset 根节点后若实时目标缺失且动作未执行，路由结果仍保留该根节点作为实际落点；
  调度器从根节点继续并临时冷却目标，不把未点击误报成未知落点。
- relaunch/hard reset 后的 on-app 截图同样遵循实际落点规则：候选未命中不终止，而是普通登记为
  重访或新恢复起点；只有 off-app、截图缺失或登记感知失败才停止。状态型动作结果未知仍保持
  fail closed。
- 对视觉相同但返回目标依赖进入路径的页面，attempt evidence 保存 `route_context`；派生路由视图
  暴露 `route_contexts`，Router 优先选当前进入来源已验证的目标。当前入口第一次出现、尚无该
  context 的 verified 返回边时，明确的 Back/return 动作以本次进入来源作为待验证预测目标，而不
  复用旧入口的无上下文返回目标；实际落地仍可纠正并持久化。无上下文且同一 selector 有多个
  verified 目标时 fail closed，不把其中一个目标当全局真值。
- live landing 若从当前 State 回到其已记录的入口父节点，即使控件或 VLM 漏标 `back=true` /
  return effect，也按导航栈结构认定为返回：弹出层/子界面从栈中弹出，父节点保留它原来的进入
  来源。该判断不使用页面类型、控件名称、坐标或应用规则。
- 无 forward path 或动作后无进展时，可以尝试一次 Back；Back 落地被识别后才能记录
  `effect_kind=return|dismiss_overlay` 的虚拟导航边。
- `not_attempted` 或 `dispatch_unknown` 后禁止补偿 Back，避免在不确定是否投递动作时再改变状态。
- 预算内仍失败时可以 relaunch/hard reset，但只采用实际识别的已知落点。
- Router 成功返回后，调度层再次调用正式 registration 核对；若与目标不一致，会记录
  `backtrack_false_arrival` 并把 cursor 调整到实际页面。若实际已知 State 中存在目标的
  同一稳定 Region 与同名语义控件，则该实时 State 已满足本轮 route goal：调度器在这里继续，
  不再要求精确历史 `state_id`。Region role/name 不参与这一判定；同名非 stateful 控件在该
  稳定 Region 上已有 landing-verified CLICK 时，可结案历史 occurrence。
- `route_to()` 返回 `RouteResult`：`arrived|retryable|blocked|dispatch_unknown`，并携带实际落点、
  失败类型、投递状态和尝试次数；两值解包仅作为旧调用兼容层。
- Router 失败后的实际画面若被确认是另一个已知 State，调度器先在本轮冷却目标；若没有其他
  可执行工作，会重试一次。两次仍无法回到目标时，只把目标历史 State 中剩余 occurrence 记录
  为本轮 `route_unavailable`，不写永久 `unreachable`，也不生成成功动作或共享覆盖。失败次数
  按目标 State 独立维护，不使用跨目标累计阈值终止整次遍历。发现新节点会在第二次失败前清空
  冷却和计数。结案循环读取同一 State 后续才释放的 source-local 候选，直到包括
  `deferred_return` 在内的本地 frontier 全部收敛，避免留下已达到失败上限却不再可调度的目标。
  Router 返回 unknown/off-app 时，调度层先对返回截图执行统一焦点恢复和正式 landing 登记；
  若得到已知 State，就把它作为本次失败的实际落点和后续 cursor。恢复后仍无法确认任何已知
  落点，或 stateful restore 目标不适用该结案，仍以 `routing_incomplete` 或
  `state_restore_failed` 停止。
- graph 保存把 source-local 实时元素状态按 `uid` 回填到节点；没有 `uid` 时只在同一 State 内
  使用唯一元素编号，不跨来源匹配。resume 以通过证据校验的异常账本补正落后的节点快照，因此
  `route_unavailable` 等真实终态不会因进程重启重新进入 frontier；无效或旧式有界失败仍重开。
- 普通安全导航首次到达新 Page 后，`verify_return_path()` 使用前一页截图、当前页截图、已执行
  动作和当前页有界安全控件，请页面身份模型选择一个平台原生动作、`NO_ACTION` 或 `DEFER`。
  开页动作本身为 Back 时不再追加返回探测；`NO_ACTION` 也不执行环境动作。
  Router 识别真实落点、只持久化身份验证通过的 return 边，再沿 verified 图恢复目标页；落到
  第三页时绝不伪造返回源页的边。恢复目标页时沿用返回落点自身的真实 live entry context，
  不把待恢复目标伪装成该落点的进入来源，否则落点上的 Back 控件会被误预测成前往目标的边。
  模型选择的返回控件仅在返回验证成功后计入探索覆盖。
- Router 的实时进入上下文是导航栈关系，不是“最近一次从哪个页面观察到当前 State”。前向动作
  记录目标的父 State；返回动作弹出当前 State，并恢复目标此前的父上下文。否则
  `parent → child → grandchild → child → parent` 会把返回后的 child 错记为从 grandchild
  前向进入，进而制造 source-local 重复 State。同一 source→target 已有 verified 平台返回边时，
  该 source 上落到同一 target 的控件点击可补正为 `return_via_control`；不使用页面或控件名称。
  hard reset 清空实时栈上下文。
- 返回候选表在框架内部同时保留安全的 `navigation` 和 `shallow` 控件，使局部收起、关闭等逆操作
  不会在模型判断前被删除；模型只收到 request-local choice、名称、用途、即时效果和可见状态，
  不收到内部类别或元素 ID。`dangerous`、`display`、disabled、permission-gated 和数据输入控件
  仍在调用前排除。
- Router 恢复被探测目标成功后，调度层会用恢复后的实时截图再做一次正式 registration，刷新
  reconcile 使用的 live Region/元素证据。探测失败先经一次有界 app 恢复；恢复后的实时画面只要
  能登记，就以其实际 State 继续，不能因预期身份未命中直接终止。
- 返回探测控件若在点击前定位失败，动作尚未投递，框架保留当前目标页、不建边并继续探索；
  它与“动作可能已投递但落点未知”分开处理，后者仍然失败关闭。
- 模型选择平台 `BACK` 后，若身份验证证明动作无效且仍停在目标页，Router 只在存在唯一、
  enabled、非危险且名称与来源页一致的可见返回控件时执行一次 control fallback。Back 已落到
  第三页、候选不唯一或目的语义冲突时不使用 fallback。
- 若返回来源本身是 overlay，关闭后真实落到相同 `page_id` 的裸宿主页属于有效的实际落点；
  Router 记录 overlay→裸宿主页，再从该宿主页重放动作恢复原 overlay，而不是把两张截图当同一 State。
- 若模型选择的专用控件显式指向其他页面（例如 `Back to home`，但本次来源是 Activity），
  该选择转为 `DEFER`；只有与来源语义匹配或通用 Back/Close/Cancel 的控件才可执行。
- 表单控件、输入/拖拽等预动作、stateful probe/restore、非 CLICK 和较高风险动作延期返回探测；
  `--no_return_path_verify` 可在隔离调试时关闭该默认行为。

## 7. 动作与落地事务

- 点击前必须 fresh capture 和 live rebind；存储坐标只作证据，不能直接执行。
- 第一次定位后的点击若被真实帧判为 `no_effect`，第二次定位会携带上次已执行点及“必须选择不同的
  可操作部位”的纠正信息；模型仍可返回 `found=false`。两次均无效果才把该 source-local occurrence
  退休，继续调度其他目标，不把失败扩散为共享覆盖。
- `ActionEdge.attempts[]` 在 `env.step()` 前先写 attempted；动作结果随后更新同一记录。
- 当前点击效果主要由 before/after pHash 与落地身份推导：相同 hash 为 `no_effect`，变化且
  身份一致/变化有解释时为 `transitioned_consistent`；结构化 stateful 证据优先。
- 登记边界同时返回本次 landing 的 live element inventory。节点重访可以继续保留 durable
  element ledger 的历史身份，但 state value、当前功能差异和 inverse selector 只能读取这份
  live inventory；旧节点字段不得覆盖实时截图证据。
- 截图 sidecar 的存在不参与判断 State 是否已登记；权威图中没有该 State 时，同 ID 文件只是
  可能由中断留下的孤儿。新 State 登记会替换它，已知 State 重访则继续保留原 canonical
  screenshot。这样恢复中断不会产生“新元素表配旧截图”的混合节点。
- 已知 State 的普通重访不会因 live inventory 恰好只有一个区块就向 durable ledger 追加目标。
  实时别名映射只服务当前帧的目标对应；真正新增的功能界面必须由通用 Page/Variant/State 身份
  合同表示，不能靠区块数量或布局捷径合并进旧 State。resume 原子重建必须恢复节点的
  `semantic_blocks` 与 `perception_mode`，使重访复用真实持久 Region 表。
- live inventory 中唯一的规范化名称对应可为持久目标提供本帧 enabled/state value，但整页清单
  漏掉图标、只输出父行或发生别名漂移时，不能据此宣告已登记的首屏功能目标不存在。该目标仍交给
  Explorer，执行前由单目标定位在当前整图确认；定位失败走普通 occurrence 重试/退休，不直接点击
  历史坐标。历史明确位于折叠下方的目标必须已有完整 Region 长图才进入 frontier，而且该门对当前
  与远程 State 使用同一条件，不能出现“远程有候选、路由到达后候选消失”的往返。
- stateful 事务在登记 landing 前冻结点击前 `before_value`。revisit merge 可以把 canonical
  element 更新为实时 after 值，但效果判断、mutation 记录和 restore 仍使用冻结的 before，
  防止引用同一可变元素对象时把 `off→on` 错算成 `on→on`。
- probe 还保存执行器专门保留的 pre-click 整屏 pHash，不能把点击后 cursor 当成事务基线。
  restore 的 fresh 结构化值等于 before 即成功；结构化值为 `unknown` 时，只有恢复帧精确匹配
  pre-click 基线才以视觉回环结案。两种证据都不足时以 `state_restore_failed` 停止，且不再次
  点击该非幂等控件。
- probe 只打开确认 surface 时允许暂存 `after_value=unknown`。若随后执行的普通
  deny/dismiss/back 返回原 source State，且本次 fresh inventory 明确看到同一状态轴仍等于
  冻结的恢复候选基线值，则清除 pending mutation，禁止再把原控件当作 inverse 重点击一次。
  清除时把 `restoration_kind=verified_baseline_return`、冻结恢复值和 fresh observation 证据合并到
  触发该最新真实落地的 committed、landing-verified attempt；resume 和 completion 从同一持久
  证据判断事务已闭合。
  对互斥选项组，这个值来自原选中 restore 候选，而不是未选中 probe 候选的 before；旧图缺少
  独立值时，先从 source State 已登记的精确恢复候选推导，再兼容回退到 probe before。返回页、
  fresh 结构化值或 baseline 任一不成立都不会清除事务。
- 同一个确认 surface 再次出现时，dismiss/return 控件可能已经因前一次探索标为 `complete`。
  若当前存在 `after_value=unknown` 的 pending mutation，Router 对该 surface 已保存
  landing-verified CLICK，并按本次到达上下文把它解析为返回事务 source 或 source 当前
  live navigation stack 上的祖先 State，调度器只重开一个 execution-only 副本；原
  occurrence 的 durable completion 不变。该副本仍须在当前截图重新定位并重新验证落地。
  目标不在当前 live stack、缺少 verified return 图证据或控件当前不安全/不可用时 fail closed。
- 可逆 stateful 变化若未增加或移除功能，不创建持久 Variant：未提交的临时观察会被压回源
  节点，并用 live inventory 中的 inverse selector 立即恢复。只有功能集合真实变化时才探索
  新 surface。`stateful_no_effect` 只有在 fresh landing 且 pHash=0 时才能成为完成证据。
- 对同一 `group` 中互斥的可逆状态选项，事务同时保存本次 probe 选项和原选中选项；restore
  重新定位并选择原选项，而不是假定 probe 选项可再次点击恢复。group 只表示功能相同、数据值
  不同的重复备选项，不能合并后果或入口不同的控件。
- `state_key` 的运行时身份统一折叠大小写、空白、下划线和连字符，避免同一状态轴因 VLM 拼写
  漂移而失去 inverse。安全 probe 已经冻结精确 restore selector 后，关闭态把同一控件的
  `effect_scope` 漂成 `data_only` 不会撤销恢复资格；当前控件仍必须明确 stateful、值可见、可逆、
  无风险且无权限阻塞。Router 若到达包含该精确 inverse 的另一实时 Variant，调度器接纳真实
  落点并就地恢复，不再强迫返回旧 Variant。Region role 是实时区块描述，不进入该 selector
  的稳定等价判断；名称、控件类型、group 和 `state_key` 仍须一致。resume 若只持久化了 before
  值的 canonical element，未闭合事务仍优先路由到 mutation host，正式登记当前帧并采用 live
  inverse，不能因普通 frontier 看不到 after 值而提前报 `state_restore_failed`。
- 安全可逆的 stateful probe 若 fresh landing 的像素已变化、但结构化值仍等于 before，
  该结果不是可重试的普通 `uncertain`。运行时把 after 记为 `unknown`，把 probe 控件结为
  `stateful_effect_uncertain`，创建只允许恢复的 active mutation，并在任何其他探索之前选择冻结的
  restore selector。持久化图中的未提交 attempt 只在同时具有 fresh 观测、正 pHash 距离、
  可逆且无风险、已知 before 和明确 restore selector 时，才会在 resume 重建这种事务。
- 只有 consistent、committed、landing-verified 的 attempt 才加入 routing view。
- `transitioned_inconsistent` 会隔离边并尝试 Router 恢复源页面；恢复失败时
  `state_restore_failed` 并停止。
- 新建但未被权威事实引用的 provisional state 可以在严格等价条件下原子回收；既有或已提交
  节点不能删除。

## 8. Back、off-app 与恢复

- 语义 Back 优先使用当前已存元素中明确的 Back/Close，并在当前帧重新定位。
- Android/detail 等无可见返回控件页面可使用平台 Back；桌面回退使用对应键操作。
- Back 是平台虚拟动作，不参与 Region 覆盖或普通 frontier。
- `_ensure_on_app` 在登记前阻止 launcher、其他 App、崩溃画面或空截图成为节点；允许有限次数
  relaunch。
- 桌面 `_is_target_app_foreground` 优先读取入口在应用启动时绑定的 `DesktopWindowOwner`。
  当前 active window ID、同 PID 窗口或绑定窗口的 transient dialog 直接判为应用内；明确的
  其他窗口直接判为 `external_app`。只有窗口管理器无结果或尚未绑定时才调用截图
  `AppFocusGuard`。Android 继续使用前台 task ownership，同样只在平台结果不可用时回退 VLM。
- 桌面 `_refresh_window_crop` 只读取当前真实窗口矩形并更新 grounding crop，不按固定像素宽度
  推断窗口是否缩小，也不改变窗口大小或焦点。应用启动时的显式最大化仍由 lifecycle 负责。
- Android 前台活动检查的 `different_app` 与 VLM focus 的 `external_app` 都结案为 source-local
  `external_app`；它们不建立目标应用内 verified edge，也不会在恢复后重新开放同一 occurrence。
  focus guard 用真实 Back 恢复时，该 Back 只证明外跳已恢复，恢复页面不是控件的应用内落点；
  具有持久化 terminal 证据的动作不会再被 Router 当作直接边或共享目标重放。
- 连续 off-app、总 backtrack 失败、thrash、状态恢复失败都有独立停止原因。

## 9. 滚动与长图

- `grounding/scroll.py` 负责普通视口聚合和 semantic Region 像素采集，
  `grounding/region/scroll.py` 负责旧几何模式的 Region 级稳定与去重，`grounding/stitch.py`
  提供复用的 Region 拼接函数；Region 长图联合定位在 `visual_perception.py`，有界滚动与坐标验收在
  `runtime/execution.py`。
- 新稳定 Region 首次观察后建立一个 `region:<region_id>` 行为审计；审计证明 static，或证明
  到达 bottom 并回到 canonical top。同一稳定 Region 的完整记录可被多个 Variant 复用。
  普通回溯不因旧 State 缺少 ledger 而逐节点重滚；只有明确 `scrollable=true` 或已经开始审计
  的 scope 缺少完成证据时才阻塞。
- block 级 `scrollable=true` 是发送区块内滚动的直接证据；顶层 `surface_scrollable` 只描述整个
  active surface，不能压过一个明确可独立滚动的内部 Region。顶层不是 true 且 block 全 false 时
  直接记录 static；顶层 true 与 block 全 false 的冲突必须经 movement-only 复核确认父视口，并新增
  一个不拥有元素的 `scroll_viewport` 父 Region，否则记录感知不足。短且不可滚动的 dialog/menu
  不对背景页面发送滚动。
- 可滚动 block 的 bbox 首先表示语义功能区，而不是无条件等同于物理滚动容器。首滑后若该 bbox
  不能形成可信纵向连续性，框架用同一对前后帧检查与它纵向相邻的上方 Region；只有更大的候选框
  恢复可信共同位移时才采用该物理视口。这个边界来自图像运动关系，不来自工具栏、列表或某类应用
  的命名规则，也不增加滚动期间 VLM 调用。
- 同一语义 bbox 也可能把固定标题或操作 footer 包在内部移动内容周围。首滑前后若检测到固定上下
  边带，框架仅在去除边带后的内容具有强纵向位移时采用该内部物理视口；长图只拼移动内容，不重复
  固定按钮。检测和验收都来自同一对像素帧，不使用 dialog、表单或控件名称规则。
- 首次 semantic inventory 已同时给出 Region 的 `bbox_1000` 与可滚动性；登记后该位置以
  `viewport_bbox_1000` 保存在稳定 `semantic_blocks` 中，只供同一 State 的滚动复核使用，不参与
  Region 身份或目标点击。滚动循环把动作锚定在
  每个可滚动 Region 内逐一执行，只做截图、Region 裁剪、区块内像素移动/纵向连续性判断、到底检测和恢复
  该区顶部；回顶以该 Region 首屏裁图为证据，允许反向手势移动距离小于采集手势，并检查最后一次有界
  反向手势后的画面；不调用逐帧 semantic inventory、页面裁判或 Region correspondence。固定 Region 使用
  首屏 crop；可滚动 Region 正常只把自身 crop 序列交给既有 `stitch_region_crops()`。若已由运动
  证据确认更大的物理视口，则先拼该视口，再按首屏语义 bbox 裁掉上方相邻 Region，最终 Region
  长图仍只包含目标功能区。真实 Android 还会先按已知状态栏/导航栏边界收紧 crop，避免系统手势条
  进入拼接缝。若某区 crop 缺失、宽度不兼容、
  未到底、未恢复顶部或没有形成高于单视口的 composite，则连该区首屏 crop 也不作为长图保存，且
  不回退历史滚动次数；已完成的其他 Region 不受影响。
- 采集与回顶手势长度是目标物理视口高度的固定比例，不是整屏高度的固定比例；这为任意大小的
  独立滚动区保留可拼接重叠。正常结束由连续稳定帧证明物理顶部/底部；统一的高步数上限只防止
  异常页面无限滚动，不估算内容长度，也不因独立 Region 较小而减少可覆盖范围。
- 当前稳定 Region 的首次滚动审计若尚未完成，runner 会在开放该 Region 的控件候选前先以 `WAIT`
  获取新截图，然后直接复用该 State 已登记的 `rN + viewport_bbox_1000`；它只补审当前 incomplete
  Region，不要求同一 State 中尚未观察的其他 Region 已有位置，也不重新运行整页 semantic
  inventory、registration，也不把本轮漂移后的 `bN` 猜回稳定 Region。每个可滚动 Region 先用
  无 VLM 的反向滚动确认物理顶部，再从该顶部补审。补审成功后重启本轮选择；稳定位置缺失或补审仍
  不完整则以 `scroll_incomplete` 停止，不能先把历史长图中的不可见目标判为定位失败。映射到
  同一稳定 Region 的其他 State 直接复用该记录，不单独路由补审。补审生成的完整 Region composite 会覆盖该 State
  原来持久化的首屏 crop，并把完整 inventory 写回该 State 的元素账本、Region registry、原生图节点
  与 capability 候选；只有 `scroll_ledger.complete=true` 的 Region 才允许加载这张图参与联合定位。
- 完成长图先切成有重叠、按顺序连续的可读视图，每次最多 4 张交给一次 Region inventory VLM；
  短图仍只调用一次，超长图分批后由框架合并去重。任一批请求失败或结构无效时，整张长图以
  `perception_unavailable` 失败关闭，不保存局部元素或完成 ledger。长图 inventory 使用相同的
  事实描述和重复实例压缩规则；分批回复只按规范化名称合并，不传递或生成 group。以后定位
  该 Region 的 target 时，当前整屏与这张长图构成联合定位输入；每次滚动后都以新整屏和同一长图重判，
  不再每滚一步都重复询问目标是否可见。每个有界滚动段是否移动优先比较
  `viewport_bbox_1000` 对应 Region 裁图的像素变化，避免大面积固定界面让整屏 pHash 把真实列表移动
  误报为 `scroll_stalled`。
- 滚动期间若语义 Region 自身出现明显变化却不能与前一裁图形成可信的纵向连续性，先尝试上述
  共同运动的物理视口；该候选仍不能对齐时，先执行一次无 VLM 的等待并重取稳定帧。稳定帧若回到
  前一裁图则作为底部停滞证据，若恢复可信位移则继续拼接；只有仍无法对齐时才丢弃该帧，以
  `surface_changed` 结束审计，并禁止在未确认的页面反向滚动。Region 外固定界面的视觉变化不进入
  最终 Region 长图，也不单独触发换页判定。
- 回顶既可由首屏 Region crop 的精确 pHash 命中证明，也可由物理上界证明：连续反向手势不再产生
  可信的纵向内容位移。首次采集后的回顶至少执行与采集步数相称的有界检查；已知 State 的补审允许
  从当前任意位置一直探测到上界。两者都依赖纵向运动而非整块像素静止，因此动态文字、数值或状态
  小片段持续变化不会单独阻止回顶。
- block 是正式滚动判据：任一明确 `scrollable=true` 的已定位 Region 只滚动自身；若已声明 block
  全部明确为 `scrollable=false` 且顶层不是 true，State 直接以 static 完成且不发送探测滚动。顶层
  true 的冲突复核不确定、block 缺少滚动结论或可滚动 block 缺少定位/裁图时都登记为感知不足。

## 10. 调试隔离

- 正式入口只走 Qwen semantic inventory；旧 YOLO/OCR/SoM 和 Qwen 一次性名称+坐标 inventory
  参数已移除。semantic inventory 空回复会失败关闭，不存在隐式旧管线回退。

- Local HTML 可以在后台运行相同状态机，无需 VM/AVD。
- fixture oracle inventory/grounding 可以分别跳过元素识别和目标定位，专门验证调度、Router、
  登记、图和 completion。
- exact VLM response cache 可以复用完全相同的模型请求；force-refresh 会绕过缓存。
- `--block_first_inventory` CLI 仍是隔离的 saved-frame 三阶段诊断入口；其 Page map、可选
  active-region filter、Region
  localization 和 Region-local inventory 原语同时已被正式 Region-lazy runtime 复用。整图 Page map 只输出 Region 名称和
  描述；显式选择 Region 后，完整截图调用只输出该 Region 的 bbox/可滚动性；随后 Region crop
  调用输出元素名称、简短证据、category/risk、enabled 和可选 state，不输出元素坐标。输出分别为
  `page_map.json`、`region_localization.json`、`selected_region_crop.png` 和
  `region_inventory.json`。无论 Region 的长宽比如何，inventory 只接收一个完整 Region crop；
  `context_crop` 额外提供一张完整页面作上下文，但不会把 Region 自动切成左中右或重叠细节图。
  非法枚举或 category/risk 后果不一致时，仅对 rejected 行追加一次无图片、不得增删改名的合同
  修复；合法行不复核。仍非法的行保留在 rejected 清单并返回 partial。该路径不写 canonical
  ledger；正式 runtime 则由 `runtime/region_observation.py` 将相同合同逐 Region 写入 canonical ledger。
- `--inventory_repair_from` 是隔离的 saved-frame 实验：它读取第一次 `elements.json`，用同一
  整图只补审遗漏、或仅被瞬时状态/动作文字表示的控件，结果写 `inventory_repair.json`。它不
  自动并入 canonical ledger，也不改变正式遍历；先用 oracle 对新增真控件和新增误报分别计数。
- 当前正式首轮 prompt 已要求无文字图标也必须登记，但保存截图复测仍观察到纯图标入口偶发漏检；
  默认路径没有为了召回率固定增加一次全页漏项调用，该边界必须与分类/分组正确性分开报告。
- Local HTML oracle inventory 会保留带 `aria-current=page` 的当前主导航项作为观察事实；
  `selected` 本身不再让 Region 登记或 frontier 自动结案，该 occurrence 与同一稳定 Region 的
  跨界面 verified 结果一起交给 Explorer 判断。fixture 中已知可逆的状态
  控件可作为 navigation 类候选用于遍历逻辑实验；不可逆或高风险控件仍保持浅探测/延期。
- map-guided 身份命中不会授权复用实时内容：stateful/restore 或已知同页像素变化会强制普通
  感知，并把 live inventory 单独交给落地验证。Local HTML 全量回归覆盖 search、mute、favorite
  和 notifications 四个状态轴的变化与恢复。
- resume 以元素的明确探索终态为 frontier 结案真值；只有 verified `action_edges` 不再自动把整个
  控件恢复为完成。旧图的 optimistic `visited` 若没有 `complete|covered|semantic_only|terminal`
  会重新开放；recurring appearance UID 只保留为诊断签名，不跨 State 传播覆盖。
- frontier 把 `category=display` 直接结案为 `semantic_only`；`category=dangerous` 或任何非 `none`
  风险都记录 terminal `blocked`，不送 Explorer，但继续处理同一界面其他候选。category/risk 依据
  当前点击的直接后果和完整 active surface 判断，不按名称匹配：进入普通可观察、可控制的中间界面
  可继续；当前点击会提交高风险后果，或开始高风险流程并进入 OS 保护/其他不可观察界面时，在执行前
  停止。认证相关入口使用 `authentication`；缺失或非法语义按 `dangerous/unknown` 失败关闭。
- 动作后的 observation 无截图时不登记空节点，也不立即把来源控件归为应用崩溃。运行时先执行一次
  平台返回并重新观察；若恢复到目标应用，就把该来源 occurrence 记为
  `unobservable_surface` 并继续其他 frontier；未恢复才使用既有有界 relaunch 和失败关闭。
- Android focus guard uses foreground task ownership, not a package allowlist.
  A delegated Activity remains in scope only when the resumed task is rooted in
  the target app's package/affinity; an Activity in another foreground task is
  off-app. Exact-package screens avoid the extra task dump.
- 正式 Page map/Region-local inventory 与旧整页回退都不要求 VLM 判应用归属，也不把固定导航、
  侧栏、标签或位置写成过滤规则。
  它只按当前最前景交互事实列出可直接触发控件；旧格式的 `scope/interaction` 仅用于缓存/fixture
  兼容。密集数据实例只有在截图足以证明同一交互模板、差别仅为数据或选择时才压缩为一个代表；
  共享位置或视觉相似不足以压缩不同用途/效果的控件。
- 既有 Settings 截图的 `qwen3.7-plus` 复放证明最终 `Disable app` 能正确拦截，但首层 `Disable` 被判为
  `dangerous/unknown` 而不是 `navigation/none`；当前实现安全地过度拦截，尚不能把该实例计为两阶段
  风险闭环。
- 2026-07-28 的真实桌面 Clock 运行只保留 `repeat days` 和 `preset duration` 两个重复数据组，
  没有把顶栏标签、菜单项或不同功能合组；但 completion 仍因 Help 窗口中的三个链接缺少权威
  outcome 而失败。运行同时确认窗口管理控件可污染 Router、菜单 State 会重复登记进入它的
  `Menu` occurrence，以及同名顶栏项可能在菜单上下文中重绑定到错误来源。它们属于执行、焦点、
  occurrence 和 Router 合同问题，不能用增加应用名、控件名或固定位置规则修补 inventory prompt。
- 这些路径不验证 Android system chrome、ADB/touch physics、真实设备或未缓存的真实模型。

## 11. 当前验证重点

遍历逻辑的最小聚焦验证应覆盖：

- frontier 过滤、去重和 safe stateful gate；
- Router verified-edge 规划、逐跳身份、偏航重规划、Back 与 hard reset；
- 普通点击候选和 Router 身份候选的区别；
- source mismatch、false arrival、inconsistent landing 与 cursor resync；
- scroll audit、frontier stop reason 和 completion certificate 的分离；
- resume 后 Router、Region、visited、frontier 和 action counter 的一致性。
- 用已知页面截图和 Region 文本表做离线抖动回放：改变 raw role、目标措辞、回复顺序、临时 ID、
  category/type，映射后的 Region、canonical capability 引用和 frontier 候选仍应一致。

本轮最新行为和验证结果记录在 `design/changelog/2026-07.md`。

## 13. 2026-07-21 source-local 结果与 fixture 长页面回放

- verified、Explorer 结案和 abnormal/terminal 都按来源 State occurrence 保存。共享 Region
  只共享稳定结构和可执行关系；另一来源上的 `target_rebind_failed`、外跳或崩溃不参与当前
  occurrence 的 frontier 过滤。resume 会清除旧版本由跨来源污染写入的
  `terminal_observed_outcome` 占位标记。
- fixture-oracle 的 full-surface inventory 在完成真实滚动采集后读取完整页面 DOM 与文档坐标，
  不得在恢复顶部后把当前视口误当完整页面。正式 semantic 路径不读取 fixture 的历史滚动深度。
- fixture inventory 为页面身份保留当前 selected 导航项时，fixture grounding 必须接受同一
  selected DOM occurrence，即使 oracle 的动作清单省略了“跳到当前页”的 no-op 入口；否则同一
  调试后端会制造假的 `target_rebind_failed`。未登记且未 selected 的 filler 仍排除。
- Router native-action 重放若边本身没有 element id，会在来源 State 的稳定 Region 内恢复唯一
  canonical 元素；可滚动目标同样必须通过 Region 长图联合定位。语义有歧义、长图不可用或目标
  未确认时 fail closed，不用 raw inventory 字符串或历史滚动次数猜测。
- Explorer 不再接收或输出 `finished_buttons/DONE`。每个分类和 CLICK 都必须带理由；局部无效的
  `covered/semantic_only` 不会覆盖独立合法的 CLICK，也不会被持久化；同一回复中独立合法的分类
  同样不会因另一个按钮纠正失败而丢失。没有合法 CLICK 时才用同一截图和精简错误上下文局部纠正
  一次；再次不合法只暂缓当前 State/Region，先继续其余 frontier。所有可用工作耗尽后再重试该区，
  bounded retry 仍失败才以 `explorer_unavailable` 停止并保留未完成证书。

## 12. Native return actions and transition-aware naming (2026-07-19)

- `PageIdentityJudge.choose_return()` returns `decision=EXECUTE|NO_ACTION|DEFER` plus one
  native action dictionary. Android uses AndroidWorld JSONAction names; desktop
  uses OSWorld `computer_13` atomic actions.
- Listed-control actions carry `choice_id`; Router resolves the stable element
  on the live frame before attaching coordinates. Non-pointer actions retain
  their native recipe. The generic executor deliberately does not run focus
  recovery before landing identity, because recovery would hide the action's
  real destination.
- Router route derivation and replay retain verified native action dictionaries.
  Historical semantic click and platform Back edges remain compatible.
- New-frame semantic inventory is supplemented with the source page, opening
  control, and up to three verified predecessor descriptions. The context is
  evidence for ambiguous sparse frames, not a replacement for image evidence.
- `_return_probe_policy` rejects a State/Variant transition only when both its
  stable `page_id` and `surface_kind` match the source. A transient banner or
  local content change cannot trigger an automatic return, while a page,
  popup-menu, or dialog boundary still receives its own live return check even
  when those surfaces share one host-page identity.
- A control selected by the return judge is not executed while the new State
  still has other unresolved source-local controls. It is persisted as
  `deferred_return`, withheld by the frontier, and released only after the
  remaining local controls are resolved. The rule uses only the model-selected
  return identity and the source-local ledger; it does not inspect names,
  application identity, geometry, or surface size.

## 14. Stateful transaction and evidence-scoped exploration (2026-07-23)

- `navigation/frontier.py` applies the engine's stateful scope after deterministic
  terminal/safety filtering. A function-set probe snapshots the host's semantic
  controls; while it is active, only newly exposed host controls remain eligible.
  Other states are closed until the inverse action restores the original value.
- The retained inverse control bypasses Explorer and prior-click completion. The
  framework emits the ordinary CLICK shape, then current-frame live targeting and
  Landing verification still decide whether restoration succeeded.
- An active transaction may be restored on any registered live Variant that owns
  the unique frozen inverse selector and still satisfies current value,
  reversibility, permission, and risk evidence. The selector preserves the
  control name, type, and normalized group; observation-local Region wording
  and a fresh VLM paraphrase of `state_key` are not stable identity. Ambiguous
  selector matches fail closed. The scheduler never
  borrows the stored inverse object into a different State and never exposes
  unrelated controls on an alternate Variant. For a same-control toggle, a
  historical baseline-valued occurrence is not an inverse and is not clicked.
- A completed return control reopened solely for pending restoration is an
  execution copy. Prior verified-CLICK coverage does not immediately complete
  that copy again; current-frame targeting and landing verification still run,
  while the canonical control remains complete. A reusable surface may have
  been verified under another entry context, so the saved destination may be
  the current mutation source or one of its live navigation-stack ancestors;
  destinations outside that live stack are not eligible restoration evidence.
- If a reusable post-action surface is reachable from more than one source, an
  active transaction routes to its frozen source State before routing to that
  surface. Before the scheduler can re-enter the post-action surface, it
  consumes any fresh source inventory and closes an already-restored baseline;
  otherwise ordinary source candidates stay withheld until restoration closes.
  A route failure on either transaction endpoint fails closed and cannot retire
  unrelated controls on that State.
- Explorer owns the functional-result comparison behind `covered`; the framework
  validates the referenced verified evidence, source choices, self-reference,
  duplicate classifications, and non-empty reasons without imposing name or
  repeated-content-group equivalence. `semantic_only` is judged from the
  screenshot plus factual purpose/effect evidence, not rejected by an internal
  category rule. A valid action can still be used when another classification
  in the same response is invalid.
- The formal inventory no longer asks for `group`; repeated-instance compression
  is a screenshot-grounded inventory judgment, while coverage still requires
  Explorer and actual verified result evidence.
- Active overlays inherit the source Page identity while keeping a distinct State
  and Variant. This preserves host affinity without collapsing dialog or popup
  controls into the background state.
- Completion accepts a committed, landing-verified local change for a `data_only`
  stateful control. A `function_set` control still requires explicit mutation
  evidence and a closed restore transaction.
## Transition Observer

The current default navigation-effect check is a compact, read-only
`ObserverAgent.observe_transition` call after the landing has been registered.
It sees the real before/after screenshots, the activated control, bounded local
Region siblings, and a bounded landing-control summary.  It does not receive
stable ids, route nodes, or a global graph, and it does not select the next
action.  Exact label matching is not required: semantically equivalent entry
points may be judged `matched`.

Observer results map to the existing ledger outcomes:
`matched -> transitioned_consistent`,
`mismatched -> transitioned_inconsistent`, plus direct `blocked`, `no_effect`,
and `uncertain`.  A malformed response or model/transport failure becomes
`uncertain`; it is not upgraded by pHash or a different landing State.  The
verdict, factual observed result, and reason are retained in
`action_edges[].attempts[].evidence.transition_observer`.  Identical before/after
frames still close through the deterministic `no_effect` path without paying
for this VLM call.  Stateful actions remain governed by structured state-value
and restoration evidence.

One transition observation may make at most three read-only judgments over the
same before/after frames. The first judgment may use the response cache; later
judgments bypass it so a malformed or stale cached reply is not replayed. No GUI
action is repeated during these judgments. If all three remain `uncertain`, the
attempt stays uncommitted and the source control remains pending, but the runtime
adopts the freshly registered actual landing and continues its local frontier.
That source occurrence is withheld for the rest of the current run rather than
being marked failed, covered, or terminal. If no other work remains, traversal
stops with `observer_unresolved`, never `frontier_empty`. This recovery adds no
model-visible prompt or schema field.

## Same-Page Region evidence for Explorer

Page observation, Region partition, and adjacent Region mapping remain upstream
facts and are not changed by exploration coverage. Explorer normally receives
verified results from the current State and from the same stable Region. It may
also receive a verified result from another State when both States already have
the same non-empty `page_id` and both Regions have the same normalized
human-readable role.

This is an evidence boundary, not automatic equivalence. Explorer must still
compare the actual verified result with the current screenshot and return an
explicit `covered` decision; the framework's review path must accept that
decision. Different Pages or differently named Regions do not share this
evidence. The rule contains no application, control-name, navigation-class, or
position special case.
