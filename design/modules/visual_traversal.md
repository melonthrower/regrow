# 视觉遍历模块当前状态

最后更新：2026-07-20

本文是 `gui_rewalk/src/core/visual_traversal/` 的当前真值。历史设计、旧实验和旧版超长
模块文档已归档到 `design/changelog/visual_traversal_history_through_2026-07-19.md`。

## 1. 模块职责

视觉遍历模块把截图转成可验证的 Page@Variant 图，并在安全条件下持续发现页面：

```text
bootstrap/register
  -> reconcile current position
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
| `navigation/frontier.py` | 可执行候选过滤和覆盖账本策略 |
| `navigation/router.py` | verified graph 规划、逐跳执行、Back、重规划和 hard reset |
| `state/registration.py` | 新观察登记、Page/Variant 与 capability 更新 |
| `state/map_guided.py` | 点击后有界候选、模板证据和 VLM 页面选择 |
| `state/identity.py` / `state/matching.py` | Variant、元素和观察身份辅助 |
| `grounding/` | 感知、滚动、长图、Region 与 below-fold 定位 |
| `live_targeting.py` | 当前帧目标重绑定、Region/overlay 几何门和 reviewer |
| `visual_resume.py` | schema v3 到运行账本的原子重建 |

更细的维护路径见 `design/modules/visual_traversal_file_map.md`。

## 3. 主状态机

`runtime.runner.run_traversal()` 是当前唯一主循环：

1. `bootstrap_traversal` 登记或恢复初始页面；未知/off-app 画面不能成为恢复起点。
2. 每轮 `_reconcile_position` 把运行 cursor 与当前观察同步。
3. `_unvisited_candidates` 从当前 Page@Variant 中去掉已完成/已验证/明确安全 veto 项，生成
   source-local 待选目标；Explorer 根据当前截图和简化覆盖清单选择一个平台动作。
4. 当前页没有候选时，`schedule_frontier` 选择最近的仍有工作的节点并调用 Router。
5. `plan_candidate` 建立候选上下文和 stateful probe/restore 约束，但不触碰环境。
6. `execute_candidate` 在当前帧重新定位目标，先写 attempted，再调用环境动作。
7. `process_landing` 登记真实落地，判断效果并 commit，或 quarantine 后恢复源页面。
8. 达到预算、off-app 上限、恢复失败、滚动不完整或 frontier 耗尽时停止。
9. `finish_traversal` 保存图和证据；CLI 另行生成 `completion.json`。

`frontier_empty` 只表示调度器没有更多可执行候选，不能单独解释为 certified。

## 4. Frontier 与 Explorer 合同

- 正式 semantic inventory 只输出当前 Page/surface、block role 和可操作目标名称；不要求
  `type`、`interactive`、`category`、`enabled`、风险、状态或目的地。
- 框架维护 Page -> block -> element 的稳定身份、source-local 状态、已验证 ActionEdge 和实际
  落地结果。它只删除已完成 occurrence、已有 verified direct edge、终止失败项和明确不可逆/
  会话破坏项，不依据类型、类别、enabled、selected 或 group 决定普通目标是否值得探索。
- Explorer VLM 接收完整当前截图与简化清单：当前界面、每个目标名称、pending/explored/deferred
  状态，以及已有边的实际结果。prompt-local `cN` 只供本次选择；持久 ID 不暴露给模型。
- Android/Mobile Explorer 使用 `click|double_tap|long_press|input_text|keyboard_enter|navigate_back|navigate_home|swipe|wait`；
  桌面 Explorer 使用 `MOVE_TO|CLICK|RIGHT_CLICK|DOUBLE_CLICK|DRAG_TO|TYPING|PRESS|HOTKEY|SCROLL|WAIT`。
  指向已有控件的动作先按 `choice_id` 在实时帧重定位；非控件动作保留平台原生参数。
- Explorer 的 `DONE` 只把剩余 occurrence 记为 `agent_deferred`，不产生 verified 覆盖；完成证书
  仍独立检查图和动作证据。
- 共享 Region 或相同 element UID 只提供语义识别；普通共享控件只有在当前 source State 上已有
  verified direct edge 时才从该 source 的 frontier 中删除。另一宿主页的成功动作不会替当前页
  背书。

## 5. 页面身份

- semantic inventory 先从整张实时截图判断唯一最前景可操作 surface，再在该 surface 内分 block；
  overlay 即使只占小区域也优先，背景只作宿主页语义上下文且不得输出。顶层标签和 block 自相
  矛盾时，同一整图最多重判一次；仍冲突就丢弃，不允许从 block 角色推导或修补 active surface。
- `page` 名称描述当前最前景功能界面本身，不沿用不可操作的背景标题。同一活跃界面的临时文字、
  数据或命名措辞变化不产生新身份；前景界面新增或移除一组自己的功能入口时才是不同状态。

### 5.1 普通点击后的登记

`registration._try_map_guided()` 只在存在本次点击上下文时启用：

- `Router.expected_destinations()` 构造已验证的一跳候选，顺序为点击标签的已知目标、源页面、
  其他 verified sibling 目标和图前驱；全部候选都会进入第一轮，不按数量截断。
- `confirm_arrival()` 先按稳定 Variant 去重，再从局部邻居中寻找与当前 VLM 名称相同的候选；
  局部没有同名项时才扩展到全部已登记界面。同名候选必须唯一，页面裁判只接收该候选完整截图与
  当前完整截图，不制作候选 atlas，也不接收名称、区块、元素、持久 ID 或动作预期。裁判以最前景
  活跃界面的功能入口及组织为准；临时消息、动态内容、时间、数据和轻微视觉差异不影响匹配。
- 一个新界面与已登记界面得到相同名称但两图裁判确认不同时，名称消歧调用只看这两张完整截图，
  为二者生成不同的简短功能名称。该操作只更新可读标签，不修改任何已分配的内部身份；后续感知
  会收到去重后的已登记名称，并在界面相同时原样复用。
- VLM 选择旧候选后，普通实时感知只刷新该状态的截图和元素，不允许 Region、名称、
  `surface_kind` 或内容规则改判为另一状态；VLM 明确 `NO_MATCH` 后则新建状态。
- `NEW` 才进入普通感知/登记路径；确认旧页面时可复用其持久身份与稳定元素。stateful、restore
  或同页像素变化的落地禁止走纯继承，必须执行一次普通实时感知。
- overlay/dialog/menu 的 Region 定义可以跨页面共享；只要它提供自己的一组功能入口，就按该
  活跃界面自身命名并形成独立 Page@Variant 点。返回目标若依赖进入路径，由 source-local
  attempt/route context 记录，不把背景页面写入该活跃界面的身份。
- 已分配的 `page_id` 冻结；revisit 可丰富元素、Region、observed facts 和 Variant 证据，
  不能重算 Page。
- 元素身份同样由框架冻结和对齐：canonical key 由 surface/Region、规范化名称、group 与
  state key 组成，不包含回复顺序、模型临时 ID、`category` 或 UI `type`。重访时先映射到既有
  元素，再合并实时状态；`dangerous` 不会被降级，已知 `navigation` 也不会因单次浅层分类抖动
  消失。capability discovery 只读取合并后的 canonical element ledger。
- 复合控件把稳定功能名放在 `name`，把当前子按钮/值/状态放在可选 `action_label`。重访只刷新
  alias 与实时状态，不因 `Sign in`、`Connected` 等文案变化而换 ID；与稳定名相同或属于纯展示
  内容的 alias 会被清理。grounding、review 与文字回退优先使用 alias，图和 capability 仍使用
  稳定功能名。
- 单目标 reviewer 的输入图只标记实际将点击的蓝色像素，不再绘制或判断 grounding bbox。
  它只回答该像素是否位于目标中能够触发目标动作的区域，输出 `accepted` 和简短原因。
  reviewer 不接收或回写类别、类型、可用性、权限和风险；首次拒绝仍允许带原因重定位一次。
  可用性与安全继续由 inventory/frontier 处理，动作效果由 fresh landing 处理。

### 5.2 Router 落地身份

Router 每次计划内跳转、Back 或恢复后都调用只接收当前 observation 的身份函数：

- 最终导航目标不会作为 expected 或单候选传入；source 只是确定局部图邻居的上下文。
- 第一轮从 source 本身及其全部 verified 前驱/后继邻居中寻找唯一同名候选；局部没有同名项时，
  第二轮再扩展到全部已登记页面。不同名称的截图不会进入页面裁判。
- 页面裁判每次只接收一张登记截图和一张当前截图；不传 atlas、候选编号、名称、区块、元素列表、
  持久 ID、`surface_kind` 或动作预期。
- Router 会实时感知当前帧以获得可读界面名称；名称只负责提出唯一候选，最终是否复用仍由两张
  完整截图的 VLM 判断决定。
  只有规范化像素严格相同且唯一的截图哈希命中可以跳过模型；pHash 不排序、筛选或合并候选。
- 返回实际页面后，Router 才与计划 `dst` 比较；不一致则从实际落点重规划。若局部和全局候选
  都返回未知，同一张实时 on-app 截图进入普通登记路径；登记出的新 State 或重访 State 作为
  实际落点。只有画面缺失/off-app 或普通感知登记也失败时才失败关闭。
- block identity 同样先使用当前页/来源页/相邻页引用的去重候选，再扩展到所有已登记 block；
  使用当前整图、当前 block crop 和候选 block atlas，`bN` 只在本次 prompt 内有效。共享 block
  身份可以复用，但每个 source occurrence 的动作边必须单独真实验证。

## 6. Router 合同

- `plan_route()` 对 verified 边和共享 Region 上目标唯一的预测边做等权最少 hop BFS；两者没有
  人工权重差。目标未知、共享目标有歧义、多步 recipe-only 和隔离边不进入路由。
- 共享预测边只是 `can_execute`，不是 `can_trust`。当前来源/进入上下文没有真实点击证据时不得
  标为 verified；预测与实时身份不一致时记录原预测和实际落点，只修正当前上下文并重规划。
- 每个 hop 都重新定位并执行 selector，然后独立识别实际落地；不得用计划目标兜底。
- 当前 State 刚经过实时 registration 时，Router 只从该次实时元素集合选择重放目标，不从包含
  历史观察的节点累计集合执行。稳定 Region 优先；若 Region 映射抖动，只接受当前帧唯一同名
  元素，并继续通过单目标 grounding 获得实时点击位置。
- below-fold selector 会先把落点恢复到 canonical top，再把持久 `scroll_steps` 当作深度提示
  重放，并在每个当前帧重新 grounding；若目标仍未出现，只允许有界追加实时滚动，最终找不到
  就 fail closed，不使用历史坐标点击。
- 桌面发现、恢复和回放统一使用相同 OSWorld wheel step；移动端统一使用触摸 swipe。
  `scroll_steps` 只能按发现它的平台原语解释，不能混用两种滚动距离。
- 实际落到另一个已知页面，或未知画面被普通登记为实际 State 时，都从该 State 重规划。
- 已确认 hard-reset 根节点后若实时目标缺失且动作未执行，路由结果仍保留该根节点作为实际落点；
  调度器从根节点继续并临时冷却目标，不把未点击误报成未知落点。
- relaunch/hard reset 后的 on-app 截图同样遵循实际落点规则：候选未命中不终止，而是普通登记为
  重访或新恢复起点；只有 off-app、截图缺失或登记感知失败才停止。状态型动作结果未知仍保持
  fail closed。
- 对视觉相同但返回目标依赖进入路径的页面，attempt evidence 保存 `route_context`；派生路由视图
  暴露 `route_contexts`，Router 优先选当前进入来源已验证的目标。无上下文且同一 selector 有多个
  verified 目标时 fail closed，不把其中一个目标当全局真值。
- 无 forward path 或动作后无进展时，可以尝试一次 Back；Back 落地被识别后才能记录
  `effect_kind=return|dismiss_overlay` 的虚拟导航边。
- `not_attempted` 或 `dispatch_unknown` 后禁止补偿 Back，避免在不确定是否投递动作时再改变状态。
- 预算内仍失败时可以 relaunch/hard reset，但只采用实际识别的已知落点。
- Router 成功返回后，调度层再次调用正式 registration 核对；若与目标不一致，会记录
  `backtrack_false_arrival` 并把 cursor 调整到实际页面。
- `route_to()` 返回 `RouteResult`：`arrived|retryable|blocked|dispatch_unknown`，并携带实际落点、
  失败类型、投递状态和尝试次数；两值解包仅作为旧调用兼容层。
- 一次 Router 失败不再写永久 `unreachable`，也不从 frontier 删除目标。调度器只在本轮临时
  冷却目标；发现新节点后重新开放。仍有冷却工作时停止原因为 `routing_incomplete`，因此
  completion 不能把它认证为完整遍历。
- 普通安全导航首次到达新 Page 后，`verify_return_path()` 使用前一页截图、当前页截图、已执行
  动作和当前页有界安全控件，请页面身份模型选择平台 `BACK`、某个候选 `CLICK` 或 `DEFER`。
  Router 识别真实落点、只持久化身份验证通过的 return 边，再沿 verified 图恢复目标页；落到
  第三页时绝不伪造返回源页的边。模型选择的返回控件仅在返回验证成功后计入探索覆盖。
- Router 恢复被探测目标成功后，调度层会用恢复后的实时截图再做一次正式 registration，刷新
  reconcile 使用的 live Region/元素证据。若 return 边已验证但恢复目标失败，只把目标加入本轮
  冷却并从已确认的实际落点继续遍历；实际落点未知或动作投递不确定时才停止。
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
- `ActionEdge.attempts[]` 在 `env.step()` 前先写 attempted；动作结果随后更新同一记录。
- 当前点击效果主要由 before/after pHash 与落地身份推导：相同 hash 为 `no_effect`，变化且
  身份一致/变化有解释时为 `transitioned_consistent`；结构化 stateful 证据优先。
- 登记边界同时返回本次 landing 的 live element inventory。节点重访可以继续保留 durable
  element ledger 的历史身份，但 state value、当前功能差异和 inverse selector 只能读取这份
  live inventory；旧节点字段不得覆盖实时截图证据。
- stateful 事务在登记 landing 前冻结点击前 `before_value`。revisit merge 可以把 canonical
  element 更新为实时 after 值，但效果判断、mutation 记录和 restore 仍使用冻结的 before，
  防止引用同一可变元素对象时把 `off→on` 错算成 `on→on`。
- 可逆 stateful 变化若未增加或移除功能，不创建持久 Variant：未提交的临时观察会被压回源
  节点，并用 live inventory 中的 inverse selector 立即恢复。只有功能集合真实变化时才探索
  新 surface。`stateful_no_effect` 只有在 fresh landing 且 pHash=0 时才能成为完成证据。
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
- 连续 off-app、总 backtrack 失败、thrash、状态恢复失败都有独立停止原因。

## 9. 滚动与长图

- `grounding/scroll.py` 负责普通视口聚合，`grounding/region/scroll.py` 负责 Region 级稳定
  与去重，`grounding/stitch.py` 负责长图和 tiled perception，`grounding/locate.py` 负责
  map/OCR/below-fold 定位。
- 每个页面或稳定 Region scope 必须在 `scroll_ledger` 中证明 static，或证明到达 bottom 并
  回到 canonical top。
- active surface 明确标为不可滚动时直接记录 static；短且不可滚动的 dialog/menu 也不对背景
  页面发送滚动。
- 每次滚动后的新截图必须先通过实时 surface 连续性检查，再参与元素聚合或长图。page、surface
  kind 或选中主导航发生冲突时丢弃该帧，以 `surface_changed` 结束审计，并禁止在错误页面反向
  滚动或把其元素写入旧节点。
- 当前页候选耗尽但首次滚动审计不完整时只补审一次；仍不完整则以 `scroll_incomplete` 停止。

## 10. 调试隔离

- 正式入口只走 Qwen semantic inventory；旧 YOLO/OCR/SoM 和 Qwen 一次性名称+坐标 inventory
  参数已移除。semantic inventory 空回复会失败关闭，不存在隐式旧管线回退。

- Local HTML 可以在后台运行相同状态机，无需 VM/AVD。
- fixture oracle inventory/grounding 可以分别跳过元素识别和目标定位，专门验证调度、Router、
  登记、图和 completion。
- exact VLM response cache 可以复用完全相同的模型请求；force-refresh 会绕过缓存。
- `--inventory_repair_from` 是隔离的 saved-frame 实验：它读取第一次 `elements.json`，用同一
  整图只补审遗漏、或仅被瞬时状态/动作文字表示的控件，结果写 `inventory_repair.json`。它不
  自动并入 canonical ledger，也不改变正式遍历；先用 oracle 对新增真控件和新增误报分别计数。
- Local HTML oracle inventory 会保留带 `aria-current=page` 的当前主导航项作为身份事实，但
  frontier 仍按 selected 状态过滤，不会把当前 tab 当成待点击动作。fixture 中已知可逆的状态
  控件可作为 navigation 类候选用于遍历逻辑实验；不可逆或高风险控件仍保持浅探测/延期。
- map-guided 身份命中不会授权复用实时内容：stateful/restore 或已知同页像素变化会强制普通
  感知，并把 live inventory 单独交给落地验证。Local HTML 全量回归覆盖 search、mute、favorite
  和 notifications 四个状态轴的变化与恢复。
- resume 以 source-local verified `action_edges` 为覆盖真值：已验证动作即使旧 element 快照
  没写 visited 也会恢复为完成；只有 optimistic visited 而没有 verified edge 的控件会重新开放。
  recurring appearance UID 只保留为诊断签名，不跨 State 传播覆盖。
- `dangerous` 仍是入口级安全门；“入口仅打开确认框、最终确认才不可逆”的两阶段风险尚未表达，
  所以严格真值比较可能比框架自身的安全 completion 多报告确认框相关缺口。
- 这些路径不验证 Android system chrome、ADB/touch physics、真实设备或未缓存的真实模型。

## 11. 当前验证重点

遍历逻辑的最小聚焦验证应覆盖：

- frontier 过滤、去重和 safe stateful gate；
- Router verified-edge 规划、逐跳身份、偏航重规划、Back 与 hard reset；
- 普通点击候选和 Router 身份候选的区别；
- source mismatch、false arrival、inconsistent landing 与 cursor resync；
- scroll audit、frontier stop reason 和 completion certificate 的分离；
- resume 后 Router、Region、visited、frontier 和 action counter 的一致性。
- 用已知节点截图和正确 inventory 做离线抖动回放：改变回复顺序、临时 ID、category/type，
  稳定元素 ID、canonical capability 引用和 frontier 候选仍应一致。

本轮最新行为和验证结果记录在 `design/changelog/2026-07.md`。

## 12. Native return actions and transition-aware naming (2026-07-19)

- `PageIdentityJudge.choose_return()` returns `decision=EXECUTE|DEFER` plus one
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
