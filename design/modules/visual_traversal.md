# 视觉主导遍历模块 (visual_traversal)

## 功能说明

当前视觉主导遍历：输入纯截图，用 VLM + OmniParser 识别并命名按钮，
以 region-set/页面语义识别稳定 Page、以可观察事实区分 Variant，在登记节点时在线生成 portable `discovered` 能力，实时重定位后执行像素/键盘动作，**全程不依赖 A11y 树**。

这是当前唯一的图遍历运行时，共享纯视觉 `StateGraph` 和
`app_lifecycle.py`。旧 UI-tree traversal 已于 2026-07-10 退役。

## 设计动机

早期实现依赖 UI tree，无法稳定覆盖无名称图标、动态内容与模态表面。
当前实现以截图中的可见证据作为唯一身份、grounding 和验收来源。

## 文件结构

```
src/core/visual_traversal/
├── __init__.py            # 公共感知/状态/Engine 导出
├── visual_perception.py   # grounding/SoM → VisualElement
├── visual_state.py        # 执行状态、Page/Variant 身份与元素 UID
├── capability_discovery.py # 观察期 portable capability discovery
├── region_registry.py     # node ↔ shared region ↔ button 账本
├── visual_agents.py       # explorer/focus/reviewer/effect 等 VLM 角色
├── visual_cache.py        # 语义缓存与 VLM 调用账本
├── visual_router.py       # 最短 hop、逐跳 identify、偏航重规划与 BACK/reset
├── visual_resume.py       # 临时对象上原子重建 resume runtime
├── visual_relocate.py     # 实时目标重定位算法
├── visual_stitch.py       # 滚动帧/区域拼接算法
├── visual_filter.py       # 候选与键盘/数据控件过滤
├── visual_engine.py       # 编排主循环与 runtime 提交
└── artifacts.py           # StateGraph 兼容产物写盘

run_visual_traversal.py    # 入口（含 --perception-only 单图验证模式）
run_visual_calculator.ps1  # 启动脚本
```

## 复用的现有接口（import-only，不修改）

| 能力 | 来源 |
|---|---|
| YOLO检测/去重叠/caption | `gui_rewalk.env.utils`: `predict_yolo` / `remove_overlap_new` / `get_parsed_content_icon` / `get_yolo_model` |
| 状态图 | `StateGraph.add_state/add_transition/save`（`state_type="visual"`，原生支持 `visual_fingerprint`）|
| 视觉哈希 | `StateGraph.compute_visual_state_id`（pHash）/ `compute_visual_fingerprint` |
| SSIM | `gui_rewalk.src.core.reverse.image_ssim_calculator.get_image_ssim` |
| VLM | `GUIGenAgent.predict_mm(prompt, [ndarray])` |
| VM I/O | `DesktopGUIGenEnv.step(action_dict, pause)` / `_get_obs()` / `controller.get_screenshot()` |

## 关键设计

- **命名 = VLM 统一命名**：检测框画 SoM 编号 → 整图交 VLM → 返回 JSON
  `[{"id","name","type","interactive"}]`；VLM 没覆盖到的框用 Florence-2 caption 兜底。
- **执行坐标是瞬时值**：`execute_gui_action` 仍把当前帧实时定位得到的 `(x,y)` 交给 pyautogui/ADB；持久 ActionEdge/capability 会剥离坐标和 bbox，只保存下一环境可重新 grounding 的语义 selector。
- **Page/Variant 两级身份**：`state_id` 是 Router 可执行的具体 Page@Variant 节点；稳定 `page_id` 聚合同一语义页面，`variant_id` 保存空/非空、开/关、选中模式等可观察功能条件。函数集合变化可以拆执行节点/variant，但不再把同一页面升级为不同 page。
- **在线能力发现**：每个新观察在写 node artifact 的同时生成 `discovered` 能力；只有真实动作、明确 target 与 `landing_verified=True` 才晋升为 `verified`。
- **元素身份**：`compute_element_uid` = 元素区域 pHash + 3×3 网格 zone，替代 a11y `global_uid`。
- **危险元素**：VLM category 负责危险最终动作；无模型安全网只对规范化后的直接会话终止/恢复出厂名称做精确匹配，普通 Reset/Delete 子页入口不能被宽泛子串静默剪掉。
- **实时目标绑定**：历史坐标不能直接点击；每次 pointer action 都从实时帧按 element/region 重新定位，落点超出 region bbox 时 fail-closed。
- **恢复/路由**：现役 `VisualRouter` 只读 schema v3 的 verified `routing_graph`，使用最少 hop、逐跳身份核对、偏航重规划、语义 BACK 与必要时 hard reset；旧 `visual_backtrack.py` 已删除。

## 2026-07-12 当前契约

### 执行节点与 Page/Variant

`VisualStateRegistry` 仍以 region-set、功能签名、selected navigation、页面名和必要时的 same-page VLM judge 区分可执行状态，但登记后为每个 `state_id` 补充两级语义身份：

- `page_id` 由稳定页面语义生成，聚合相同职责和核心结构的页面；
- `variant_id` 由 `page_id + observed_facts` 生成，保存 `states/present_groups/selected_modes` 等截图可观察条件；
- `state_id` 是具体执行节点，可以继续保留不同 variant 的截图、元素账本和落地路径。

因此 Bluetooth off/on、Alarm Home empty/has_alarm 仍是两个执行节点，但共享一个 `page_id`、拥有不同 `variant_id`。Alarm Home、Alarm Editor 与 Alarm Detail 的职责不同，保持不同 page。不同具体闹钟时间的详情只改变实例数据，不拆 page 或 variant。缺失的重访页面名不能覆盖已建立的 page mapping。

### 功能集合状态控件（应用无关）

状态控件不再仅按 `switch/toggle/checkbox` 类型一刀切。`VisualElement` 使用正交字段
`stateful/state_key/state_value/effect_scope/reversible/risk` 描述其当前状态和因果作用：

- `effect_scope=data_only` 仍是节点内取值，不参与 page/variant 身份；
- 只有 `effect_scope=function_set + reversible=true + risk=none + enabled!=false`，且没有 permission/login gate，才可能进入受控探索；
- `signature_names()` 与 observed facts 为 `function_set` 保留状态值，使不同功能可达状态登记为同 page 下的不同 variant；普通数据值不进入身份；
- 每次 probe 前另由 `StatefulRiskGuard` 看整页和执行环境做独立因果风险裁决。裁决按“是否会破坏 automation transport/control channel、会话、数据、权限/认证/安全边界或产生不可逆外部效果”判断，不使用具体 app/page/control 名称白名单；不确定即拒绝；
- Engine 同时只展开一个状态轴；默认每节点最多 2 个、全局最多 20 个 probe，并为逆操作预留最后一个 GUI action。状态轴激活时暂缓共享 sidebar/tab 和其他独立状态轴，先探索新暴露的内容区功能，再实时重绑同 `state_key` 的逆控件；
- probe 与 restore 都必须是实际 GUI 动作并进入同一 `mutation_id` 的 ActionEdge attempts，成功边标 `transition_kind=stateful_surface`。OFF→ON 不能推断出 ON→OFF；只有实际逆操作、状态翻转和落地验收成功才清除 mutation；
- no-effect、错页、离 app 或无法恢复不写成功边。两次确定性 no-effect 记为 `stateful_no_effect` 终态；遍历结束仍有 open mutation 时 `stop_reason=state_restore_failed`。resume 会由 probe/restore 配对恢复未闭合 mutation；GraphQuality 将未恢复 probe 报为 ERROR。

这套策略的判断对象是“功能可达集合与动作后果”，不是 Settings 或某个开关。桌面端和移动端共享同一字段、风险门、事务账本和状态身份规则。

### 可用性、权限与 active surface

`VisualElement` 新增 `enabled: true|false|null`、`requires_permission` 和 canonical `blocked_reason`。明确 disabled 或授权/登录 gate 保留在 node artifact，但不交 Explorer；Engine 将其以 `disabled/permission_blocked` 写入 terminal abnormal ledger。唯一自动例外同时要求：`enabled=true`、`requires_permission=true`、`blocked_reason=system_settings_unlock`、navigation、button/link；该判断不读按钮名称。应用登录及未知 permission context 不自动点。

active surface 统一分为 `page/dialog/popup_menu`。应用内对话框、dropdown、overflow/context menu 和选项 popup 都会停用背景；其 active elements 要求 bbox 至少 80% 落在 `active_surface`，仅中心点落入、主体仍属于背景/sidebar/list 的框会被剔除，不能污染函数签名或候选。每个保留元素同时写 `surface_kind/surface_bbox_xywh/surface_scrollable` sidecar。

overlay-bound 元素点击禁用 OCR/template 快捷命中，必须先主动 capture 最新 observation 再重新 grounding：仍是同类 overlay、live surface 与记录 bbox 至少有 60% 小框重叠、候选 bbox 仍位于 live surface，三项都满足才返回点击中心。生产环境无法取得 fresh screenshot 时直接拒点。因此 Android 排序 popup 消失后，背景页仍显示的当前排序标签和应用列表行都不能冒充 popup option。tab-bar segment 吸附仍只允许显式 `region=tab_bar` 的同 region peers，最终点必须仍在该 region bbox。

### 在线 capability lifecycle

新观察完成 grounding、Page/Variant 登记后，`discover_capabilities()` 从当前可交互元素直接生成 portable 候选：

- 同一 `page_id + semantic_key` 使用稳定 capability id；
- `available_when` 记录可见 variant 与 observed facts；同一 page 的多 variant 证据增量合并；
- recipe 只含动作类型、元素 label/type、region/group 和运行时参数槽；截图路径、坐标和 bbox 不进入便携契约；
- drag/slider 若没有语义目标，不用历史起终点伪造可执行 recipe；
- 观察只能得到 `discovered`；真实动作+明确 target+`landing_verified=True` 才补 action edge/effect/target 并晋升 `verified`。

### ActionEdge attempts 与离场终态

真实 CLICK 在调用 `env.step` **之前**先调用兼容名 `record_action_event()`，把 `outcome=attempted` 的 attempt 追加到语义 `ActionEdge.attempts[]`；环境返回后更新为 `executed`，focus/effect/landing 继续更新同一 attempt。若 `env.step` 抛错，同一 attempt 更新为 `execution_error`、`landing_verified=false`。这样即使后端在送达点击后才抛错，真实操作也不会从账本消失。`graph.json` 不再持久化顶层 `transition_events`，该属性只是从 attempts 生成的只读内存兼容视图。

只有 committed、`landing_verified=True` 且 outcome 可路由的 attempt 才令 ActionEdge 成为 `routing_verified`，并进入 Router 的派生 `routing_graph`。`external_app`、`app_crash`、no-effect、串页隔离、permission gate 和感知失败保留 attempt/异常证据，但不写 verified route，也不晋升 capability。

两次失败只会把当前节点候选退休，不会把失败伪装为成功覆盖。完成证书可接受的 terminal abnormal reason 仅为 `disabled`、`permission_blocked`、`blocked`、`no_effect`、`stateful_no_effect`、`stateful_risk_blocked`、`external_app`/`external_app_*` 和 `app_crash`/`app_crash_*`。重绑失败、执行失败、验收失败、`stateful_verification_failed`、`uncertain` 或 `transitioned_inconsistent` 都必须保持未解决，因此即使调度层已将元素标为 visited，也不能颁发完成证书。

### scroll_ledger 与 resume 补审

Engine 在滚动聚合/区域审计时同步写 `StateGraph.scroll_ledger`。页级 scope 为 `state:<state_id>:page`，稳定桌面区块 scope 为 `region:<region_id>`；记录 `classification/termination/bottom_reached/top_restored/steps/max_steps/detail/observations/complete` 和所覆盖的 `state_ids`。

- static surface 必须以 `static`/`viewport_stable` 结束并回到 canonical top；
- touch 上短且 `surface_scrollable!=true` 的 `popup_menu` 不执行 swipe/stitch，直接以 `static/static/steps=0/top_restored=true` 记录；紧凑 legacy modal 也使用同一保守门，避免滚动事件穿透/关闭浮层后把背景列表并入 popup；
- scrollable surface 必须真实到达 bottom、以稳定边界结束并回到 top；
- hard cap、error、off-app、budget、timeout 和未知终止都保留为不完整证据；
- 已有节点重访时，移动端只在页级 scope 缺失/未完成时重新聚合；桌面共享 region 只复用 `complete=true` 的证据，缺失/未完成的 region 会重新滚动补审。

因此 scroll 尾部被预算截断后可以用 `--resume` 修复原图，而不是因为节点已经注册就永久跳过；已完成共享 region 也不会被后续 reuse 记录降级。

### Android/touch 长图的系统栏边界

Android 状态栏和 gesture/navigation 栏是固定平台几何，但其像素会因时钟、信号、电池和手势提示动画而逐帧变化。`_build_stitched_node()` 现在把感知层的固定 top/bottom band 换算成源帧像素高并传给 `visual_stitch.stitch_frames()`。它们是 sticky 高度下限：系统带本身只保留顶/底一份，同时像素推断可从该下限内侧继续扩展到稳定 app toolbar，不会把 app chrome 等同于 system UI。

`StitchResult` 保存独立的 `system_top_h/system_bot_h` 及原有 `y_map`。短 composite 和 tiled composite 都在元素坐标抬回后查 `composite_y -> (frame, in_frame_y)`；任何源行落在固定系统带的元素都被拒绝。这是 middle tile 的防御性门禁：它不再仅依赖“系统栏应该只在 composite 外缘”的假设，即使坏长图在 seam 残留 pill/时钟，也不会生成 app element、capability 或 frontier。`stitch_frames()` 新参数默认为 0，非 touch 调用保持旧的像素 sticky 推断。

离线合成验证：`python -B tools/test_visual_stitch.py` 同时覆盖旧拼接/tiny-overlap、6 帧每帧不同的 Android 系统栏去重，以及故意把三帧系统栏留在中间 seam 的 tiled provenance 回归，结果 PASS；`python -B tools/test_stitch_node_integration.py` PASS，覆盖现役强制 arrival grounding 后的单次 short-composite naming，以及 5376px 长图的 2-tile merge/坐标回映；`test_system_ui_band.py`、`test_architecture_boundaries.py` 与相关 `py_compile` 通过。未启动 emulator，未调用真实 VLM，不属于 live 验收。

### fail-closed 完成证书

`traversal_completion.py` 只读取持久 schema v3 证据，八项检查全部通过才返回 `status=certified`：`schema_materials`、`frontier_exhaustion`、`scroll_exhaustion`、`control_coverage`、`state_restoration`、`page_variant_consistency`、`routing_reachability`、`capability_integrity`。控件覆盖必须能归因到 verified attempt、白名单 terminal abnormal、selected/back、合格同构 group 代表，或非 navigation/stateful 控件的 grounded inventory capability；`visited=true` 本身不是执行或终态证据。navigation 同构组只有真实 `verified_attempt` 代表能覆盖参数化 aliases；abnormal/no-effect 代表只退休自身，不能掩盖仍未执行的兄弟导航项。

`stop_reason=frontier_empty` 只满足 `frontier_exhaustion` 一项，**不等于完整探索**。正常返回的 CLI 无论是否带 `--require_complete` 都原子写 `<output_root>/completion.json`；带该参数时只有证书为 `certified` 才返回成功，否则退出码 3。`GraphQualityAgent` 嵌入同一个 evaluator，incomplete 产生 graph-level ERROR；`tools/live_status.py` 也复用它，只有 certified 才显示“遍历已完成”。三处不再维护各自漂移的完成定义。

证书的限定 scope 是：**当前 app/环境 fixture 中，在当前视觉感知与安全策略下已经发现且可达的功能表面**。它不证明从未出现在感知结果中的功能不存在，也不覆盖安全策略拒绝的危险操作，不能外推到另一权限、账户、硬件、数据状态、locale、应用/OS 版本。桌面 Settings 与移动 Settings 的“完整”都必须相对于明确 fixture/matrix 陈述。

### capability-driven frontier

遍历 CLI 已移除 discovery prerequisite 开关和默认 resolver。Create/Add、填写、保存、打开条目都是普通 frontier 动作，中间 Page/Variant 逐帧登记；遍历阶段不构造“若没有闹钟则先创建”的领域分支。M13 仍可在后续能力组合/采集阶段使用独立 prerequisite runtime。

覆盖账本是是否完成的权威。Explorer 只负责候选排序；即使模型返回 `done`，只要账本仍有未执行候选，引擎就继续选择下一项，不能把 Create/Add 或其他控件静默标成 visited。失败和 no-effect 由动作事务带证据退休，不由模型提前剪枝。

## 验证

2026-07-11 已确认的离线回归：

```powershell
python -B tools/test_graph_event_ledger.py
python -B tools/test_online_capability_discovery.py
python -B tools/test_functional_surface_identity.py
python -B tools/test_capability_driven_frontier.py
python -B tools/test_discovery_seed_runtime.py
python -B tools/test_visual_run_state_machine.py
python -B tools/test_resume_from_graph.py
python -m pytest -q tools/test_visual_router.py
python -B tools/test_graph_quality_agent.py
python -B tools/test_architecture_boundaries.py
```

上述测试均通过，Router 批次为 7 passed。目标模块 `compileall` 亦通过。本次没有启动 VM、Android emulator 或真实 VLM；Clock/Alarm 的 empty → Create → Editor → Save → has_alarm → Detail live 闭环尚未验收，不能用离线 stub 结果声称遍历已实机完成。

2026-07-12 本轮 scroll/完成证书离线回归：

```powershell
python -B tools/test_traversal_completion_certificate.py
python -B tools/test_graph_event_ledger.py
python -B tools/test_visual_run_state_machine.py
python -B tools/test_resume_from_graph.py
python -B tools/test_graph_quality_agent.py
python -B tools/test_live_status_summary.py
```

六条命令均以退出码 0 通过；该批次只检查纯内存/离线证书、ActionEdge attempt、resume、GraphQuality 和 monitor 契约。没有启动桌面 VM、Android emulator 或真实 VLM，也没有做 live GUI 点击/landing 验收。

2026-07-12 popup active-surface 回归：`python -B tools/test_popup_surface_guard.py` 通过，覆盖 structured dropdown 即使漏 `is_modal` 也提升为 active overlay、背景 bbox 过滤、0 次 swipe 与 static scroll ledger、同一 popup live rebind，以及 popup 消失/换位时拒绝背景同名项。相关 `test_modal_surface_bbox_filter.py`、`test_graph_quality_guards.py`、`test_scroll_waste.py`、`test_visual_cache.py`、`test_modal_candidate_policy.py`、`test_visual_run_state_machine.py`、`test_architecture_boundaries.py` 和 targeted `py_compile` 通过。全部是本机离线/合成验证；未操作 emulator，Notifications 排序 popup 尚未 live 重跑。

### provisional landing reconciliation（2026-07-12）

状态控件点击和 focus-relaunch 都可能在语义验收前把光标/标注抖动帧登记成新 execution state。当前不会笼统删除 rejected landing：只有 before/after 是相同的已知 off/on，源与落地 `page_id` 相同，完整 structured state map 与 selected modes 相同，且新节点没有任何已提交引用时，才调用 `_discard_uncommitted_equivalent_state()` 将 attempt 归一回源并清理 graph/visual registry/region `seen_on`/runtime frontier/artifact index。诊断文件保留，但不再属于图或权威 node index。

`transitioned_inconsistent`、不同页面、facts 不同、unknown value、已提交边或 restore failure 一律保留真实落地节点；unknown relaunch 继续产生 `state_restore_failed`。桌面 GNOME Settings 首轮 live 失败图的 Bluetooth no-effect jitter 与 crash recovery jitter 均满足新谓词，但该判断只验证修复能覆盖已观察故障，不能替代修复后全图复跑。

离线通过 `test_visual_run_state_machine.py`（含两次 no-effect 后 terminal、relaunch unchanged 回收、unknown 保留）、`test_graph_event_ledger.py`、`test_functional_surface_identity.py`、`test_region_click_ledger.py`、`test_architecture_boundaries.py`；本节不声明 VM/VLM runtime validation。

## 修改历史（以下为带日期的历史证据）

### 2026-07-11 — Page/Variant、在线能力与 capability-driven frontier

- 执行节点升级为 Page@Variant：稳定 page 聚合 variants，Router 仍在具体 state 上落地。
- 观察期直接生成 portable discovered capability；真实动作与严格 landing 才 verified。
- schema v3 以 ActionEdge.attempts 为唯一持久动作真值，Router 只读 verified routing view；语义动作不持久化 discovery geometry。
- 遍历移除 domain seed planner；Create/Add 走普通 coverage frontier，Explorer `done` 无权剪掉未执行候选。M13 prerequisite runtime 保留。
- 验证仅为上述离线/纯内存批次；未启动 VM/emulator/VLM，Clock empty→detail 仍待 live 验收。

### 2026-07-11 Settings 小预算现场证据（schema v2 历史）

- `result_visual_setting_v2_smoke_20260711_120003/.../graph.json`：并发手工截图与 guest 固定截图文件竞争，收到截断的 HTTP-200 payload；图安全停止为 1 node / 0 edge / 1 `perception_failed` event，没有伪边。此后 controller 对每个 200 payload 做 PIL 完整解码校验和有界重试。
- `result_visual_setting_v2_smoke_retry_20260711_121136/.../graph.json`：fresh 7 node / 6 edge 后同图 resume 到 12 node / 11 edge / 12 event；前 11 个成功落地均与标题/截图一致，第 12 个 `Learn more` 为未提交 `no_effect`，未伪造边。现图 `stop_reason=max_actions`，不是完整覆盖。
- `result_visual_setting_stateful_smoke_20260711_154035/.../graph.json`：真实识别出一个 `function_set` 控件并在正确视觉位置执行 probe；before/after 的结构化状态仍为 `off`，因此 event 记为未提交 `no_effect`、不建状态边。该结果只证明事务门能拒绝假翻转，不证明当前 VM 具备对应环境能力，也不能据此写页面/控件特判。

### 更早历史记录

- 初版：建模块骨架，感知/状态/回溯/引擎/产物五件 + 入口脚本文档。VLM统一命名、BFS全覆盖、一步到位完整回路。
- 接入 OCR：`detect()` 由纯 YOLO 改为 YOLO+OCR（对齐官方 OmniParser——官方本体不含 OCR 模型，
  顶部无条件 `import easyocr` + `from paddleocr import PaddleOCR`）。实测设置页 YOLO 56 框 → YOLO+OCR 78 框，
  多出的 22 个是左侧导航菜单这类纯文字入口。去重分析确认无重复/高IoU/嵌套框。
  - OCR 引擎可配：`ocr_engine` = easyocr(默认，对齐官方) / paddleocr；`ocr_languages` 默认 en+ch_sim。
  - 懒加载 reader（比官方模块顶部初始化更克制，不用 OCR 时不占内存）。
  - 命令行：`--no_ocr` 关 OCR、`--ocr_engine`、`--ocr_lang`。
  - 命名兜底链：VLM 统一命名 → OCR content（文字入口）→ Florence-2 caption → 空。
  - 分析脚本：`tools/compare_yolo_vs_omniparser.py`、`tools/analyze_box_dedup.py`。
- 加视觉筛选层 `visual_filter.py`（截图版 app_filter.py），与 a11y 版逐条对齐：
  - ① App 窗口裁剪：VLM 返回主窗口框，中心在框外的（Dock/状态栏/桌面）丢弃。
  - ② 活动表面/模态收窄：VLM 返回 `is_modal` + 模态框 bbox，检测到模态时裁剪用模态框
    （对齐 a11y `_pick_active_surface`：有模态框只探模态框，背后菜单不点）。
  - ③ static 文字过滤：VLM 每元素 `category`，纯展示 `static` 不进 BFS 待点队列。
  - ④ 窗口装饰排除：VLM `category=chrome` + 名字匹配（关闭/最小化/最大化）跳过，避免误点关窗。
  - 全部信号来自**同一次** VLM 命名调用（window+is_modal+modal+category），不增加 API 调用。
  - `detect_and_name(apply_filter=True)` 默认过滤；`=False` 保留全部（标注/检视用）。
  - 标注脚本 `tools/annotate_buttons_on_nodes.py` 用颜色展示过滤决策：
    黄=活动表面框，灰=窗口外，红=chrome，紫=static，绿/蓝=保留(vlm/ocr)。
  - 与 a11y 的本质差异：a11y 靠 `st:modal/active/focusable/sensitive` 语义属性，视觉靠 VLM 判断
    + 几何裁剪（2% margin 容错），非 100% 精确但实测带模态框复杂页行为正确。
- 对齐 a11y 四分类（dangerous/shallow/navigation/display），复用 graph_prompts.py 的权威定义：
  - VLM 命名时为每个元素返回 category（四选一），替代原 control/nav/input/static/chrome。
  - **navigation**=可能开新界面→**点**（唯一可点类，OCR 文字入口默认归此）。
  - **shallow**=页内可预测操作（计算器数字/调值/复制等）→**跳过但记录**为 node_local_functions
    （对齐 a11y，写进 state_meta.json，"只发现功能不执行"）。
  - **dangerous**=关机/重启/注销 + 删除/重置/格式化/安装/保存应用/权限开关→**绝不点**。
  - **display**=纯展示只读→跳过。
  - 名字安全网 `_DANGER_NAMES`：即使 VLM 误判，名字命中删除/清空/格式化/最小化等也强制 dangerous
    （防御纵深）。cancel/取消**故意不在**网内——关对话框是安全的回溯正道。
  - 引擎 `_register` 把 shallow 的 node_local_functions 传给 artifacts 写盘；BFS 只点 navigation。
  - 标注脚本颜色改为四分类：绿=navigation(点)、红=dangerous、橙=shallow(记录)、紫=display、灰=窗口外。
  - 实测 Trash 模态框：Empty Trash 正确标红 dangerous 不点，Cancel 归 navigation 可点关窗，
    背后设置项窗口外变灰——完全符合"只发现页面、不执行危险功能"。

## 2026-06-27 应用焦点守卫 AppFocusGuard（治"离开目标 app 仍记节点"）

**问题**（android_calculator it0 实测）：纯视觉引擎**没有应用焦点保护**。一旦某次点击/崩溃
把画面带出目标 app（安卓桌面/启动器、最近任务、电源菜单、崩溃弹窗、或切到另一个 app），
引擎照样把这些**离 app 画面注册成图节点**继续探索——正是 a11y 遍历产出的那种垃圾节点。
日志现象：注册出 `0 clickable, 0 node-local` 的空节点（桌面/加载页感知不到可点元素），
`landed_on_target_app=false`。app 名写错时还会在桌面乱走（曾观测）。

**修复**（最通用、惠及所有 app，不是单 app hack）：新增第 4 个 in-traversal VLM 角色
`AppFocusGuard`（`visual_agents.py`）——一句 `predict_mm` 判"当前画面是否仍在目标 app 内"。
判离开的情形：启动器主屏 / 最近任务 / 通知栏快捷面板 / 电源菜单 / 崩溃无响应弹窗 /
完全不同的 app；**app 内部子页/设置页/对话框仍算 on_app=true**（不误杀正常深入）。
VLM 出错/不可解析时**fail-open**（默认在 app 内），避免抖动阻断正常探索。

引擎接线（`visual_engine.py`）：
- 新增 `_ensure_on_app(obs) -> (obs, relaunched)`：守卫报告离 app 时调用 `relaunch_fn`
  （android = `startup_reset_app` 重新拉起目标 app）重新观测，最多 `MAX_RELAUNCH_ATTEMPTS=3` 次
  防死循环。**离 app 画面永不进 `_register`，故永不成节点**。
- 三个观测点全部过守卫：初始 obs、每次点击 `env.step` 之后、回溯落地之后。
- 点击/回溯触发 relaunch 后画面回到 **app 根**，那条点击路径已不再通向此处 →
  以空 path 在根注册、**不记误导边**（标注"此按钮退出了 app，恢复回根"语义）。
- 开关 `focus_guard_enabled`（默认 True）；`agent is None` 或无 `relaunch_fn` 时自动旁路。

意义：兼顾**崩溃韧性**（崩了自动重拉接着探）与**节点纯净**（不再混入桌面/别的 app/电源菜单），
对齐 PROJECT_GOAL "no garbage / off-app nodes"。代价：每个观测点多一次 VLM 调用（fail-open）。

### 2026-06-27 — 焦点守卫改 fail-CLOSED：重拉失败时拒绝注册离 app 画面 + 不可拉起即中止

**问题（android_calculator iter2 暴露，环境层根因 + 代码层缺陷）**：
该 AVD 上 **未安装** `com.google.android.calculator`（`pm list packages | grep calc` 空），
`startup_reset_app` 每次都失败（monkey "No activities found", pm clear exit 1），
遍历起步落在 Pixel 启动器主屏。iter1 的 AppFocusGuard **正确**检出 62 次 OFF-APP 并触发重拉，
但 app 根本拉不起来 → 重拉全失败 → 旧的 **fail-OPEN** 路径在 `MAX_RELAUNCH_ATTEMPTS=3` 耗尽后
**照样把离 app 画面注册成节点** → 产出 12 个空 page_name / 0 边 / action_counter=0 的
启动器/拨号垃圾节点，且因每步都重拉失败而空转约 55 分钟才被人工杀掉。

**修复（commit 2ef33641，通用，惠及所有 app 的崩溃/不可拉起场景）**：
- `_ensure_on_app` 返回三元组 `(obs, relaunched, on_app)`。`on_app` = 最终画面是否真的在目标 app 内；
  重拉耗尽后仍离 app → `on_app=False`。
- 三个观测点（初始 / 点击后 / 回溯后）：`on_app=False` 时 **不再 `_register`**（fail-CLOSED，
  彻底杜绝垃圾节点），并累加 `off_app_streak`。
- 初始观测就 `on_app=False` → 直接中止（app 启动即不可达，连一个节点都不建）。
- 连续 `MAX_CONSECUTIVE_OFF_APP=3` 次离 app → 判定"此机上 app 不可拉起"，中止遍历（不再空转 55 分钟）。
- `run_visual_traversal.relaunch_fn` 透传 `startup_reset_app` 的失败并 warning（崩溃/未安装/包名错可见）。
- 避免守卫多花一次 VLM：循环内复用上一次 `on_app(shot)` 结果，`attempts==0`（一进来就在 app 内）零额外开销。

**注意**：android_calculator 在该 AVD 本身的问题是环境层（app 未装），需装 APK 或改指向已装 app
（android_dialer / android_clock / android_contacts）才能真正验证视觉引擎；本次修复让引擎面对
任何"拉不起来的 app"都干净中止而非产垃圾节点。

### 2026-06-27 — 三项通用框架修复：页内滚动聚合 + 广度优先 BFS + 落帧 settle

**动机（android_settings 逐眼评审，惠及所有长列表/多页 app）**：visual 引擎只看**首屏 viewport**，
长列表页（设置/时钟/联系人/短信）折叠线以下的功能行（Display / Sound / Storage / System /
About phone…）永远不进 BFS 队列；且引擎**深度优先**——点开一行就一路钻到底（Apps>App-info>
Permissions>逐 app 权限）才回头，导致 max_states 预算被一个子树吃光，主页广度饿死；另有两个节点
截图卡在键盘滑入/转场，分辨率/清晰度不一致，弱化 pHash state-id。

**修复（全部通用、桌面零影响）**：

1. **页内滚动聚合 `_scroll_aggregate`（visual_engine.py，最高杠杆）**：注册**新**节点时，从首屏起
   向下 swipe、重新感知、用 `ElementMatcher`（visual_state.py 既有，按外观 pHash 近似去重）只累加
   **真正新增**的可点元素，直到 viewport 连续 `SCROLL_PATIENCE=2` 帧不变（到底，吸收单帧抖动）或
   `MAX_SCROLL_STEPS=8` 上限，然后滚回顶部复位。镜像 a11y 的 D18/D20 聚合，但纯视觉。每个折叠线以下
   元素记录 `scroll_steps`（从顶部下滑几次才可见，VisualElement 新增字段）。
   - **可点性闭环**：点这类元素前先 `_scroll_to_steps` 滚回它可见处（其 center 在该滚动位有效），
     并把这些 swipe 记入 `action_path`，使 hard-reset 重放能再次抵达折叠线以下的节点。
   - 仅 `vm_platform=="Android"` 启用（触屏 SWIPE 语义）；桌面滚轮语义不同，路径保持不变。

2. **广度优先 BFS（visual_engine.py 主循环）**：点开子页、记录边后**不再**把 `current_id` 切到子页
   深钻，而是 `backtrack_to` 回父页继续点它**剩余的行**（子页已 enqueue 进 FIFO 前沿，稍后按
   最浅优先出队探索）。直接铲掉评审 #1 根因"深度优先吃光预算"。回溯走既有三层（escape/back/hard-reset），
   多数"开页→返回"在便宜的 tier0/1 解决。父页探尽后才下降/出队。

3. **落帧 settle `_settle`（visual_engine.py）**：动作后轮询截图，直到连续两帧 pHash 稳定
   （Hamming ≤ `VIEW_STABLE_DISTANCE=4`）或 `SETTLE_MAX_POLLS=4` 超时，再把该帧当 canonical 注册。
   清掉键盘滑入/转场的瞬态帧，保证节点截图与 state-id 是稳定、统一分辨率的视图。初始观测与点击后均 settle。

**开关**：`VisualTraversalEngine(scroll_aggregate=True, settle=True)`，`run()` 同名透传；
`scroll_aggregate` 经 `vm_platform` 自动只在 Android 生效。改动文件 visual_engine.py、
visual_perception.py（VisualElement.scroll_steps）。本地 + deploy-asr 双端 ast-parse 通过。

---

## 2026-06-27 — ROUND 0 深层瓶颈修复（backtrack / over-split / focus-guard / launch / tab-bar）

上一轮并行 sweep（budget 50）逐眼复核暴露 5 个深层瓶颈，本轮全部处理（feat/visual-traversal）：

1. **回溯可靠性（最高杠杆，visual_backtrack.py）** — 评审 #1 根因：单次 escape 退不回多层父页 →
   状态被标 unreachable、BFS 前沿早死，settings 卡在 ~18。
   - Tier 0 改为 `_tier_back_stack`：连续按 **BACK 最多 `MAX_BACK_PRESSES=6` 次**，**每按一次就 SSIM 核对到达**，
     沿任意深度返回栈爬回父页（Android 上 escape→KEYCODE_BACK，对应 a11y 的 mobile_ops MAX_BACK_PRESSES）。
     并加 **already-arrived 短路**（self-loop / 幂等回溯时不白按 BACK 退出页面）。
   - Tier 2 hard-reset 改 `_replay_once` + **整段重放最多重试 2 次**（单次瞬态误点/动画可由干净二次 relaunch+replay
     恢复，便宜过整棵子树判 unreachable），到达仍 SSIM 校验。
   - 公共 API 顺序：Tier0 back-stack → Tier1 VLM back 控件 → Tier2 hard-reset。

2. **PageIdentityJudge 过分裂（评审 #2，visual_agents.py + visual_state.py）** — 瞬态浮层/动画帧/弹窗背景变暗
   把同一功能页裂成多个节点、吃预算。
   - `_PAGE_IDENTITY_PROMPT` 显式要求**忽略**：动画中间帧、tooltip/气泡/Toast/筛选 chip/高亮/加载圈、
     **弹窗背后的背景变暗蒙层**、软键盘弹收/光标/滚动条；判定原则=去掉瞬态层后标题+主控件集合+可执行操作一致即 same=true。
   - `VisualStateRegistry.LOOSE_DISTANCE` 18→**28**（背景整体压暗/全宽浮层把 pHash 推到 ~20-26，旧 18 截断使这些重复页
     根本到不了 judge），`LOOSE_TOPK=4` 限制每次最多送 judge 的候选数，避免稠密图每节点一次 VLM。

3. **AppFocusGuard 漏放系统/谷歌屏（评审 #3，visual_agents.py + visual_engine.py）** — OS 权限弹窗、Google/GMS
   登录同意屏被当 app 内对话框登记成节点。
   - `_APP_FOCUS_PROMPT` 新增两类 **off-app**：安卓系统级权限请求弹窗（允许/拒绝/仅这次…）、Google/GMS 账户登录/
     同意屏；并保留例外：app **自己**绘制的子页/对话框仍 on_app=true。
   - `_ensure_on_app` 在重启前先**按一次 BACK 廉价 dismiss** 浮层并复判，成功则原地继续（不丢位置），失败才走 kill+relaunch。

4. **files=0 / messaging 空（评审 #4，env/android_controller.py）** — 根因：`monkey -c LAUNCHER` 对无 launcher
   activity 的包（AOSP DocumentsUI 等）静默失败，旧 `launch_app_android` 恒 return True → 实际停在桌面 →
   focus-guard 0 节点中止。
   - `launch_app_android` 现**核对前台包**（`current_activity` 含 package 才算成功）；失败则 `is_package_installed`
     快速判未安装；已安装但没起来则 `cmd package resolve-activity` 解析真正 launchable 组件并 `start_activity` 重试；
     如实返回成败（未安装/无 launchable activity → 上层报 "not installed/launchable"，不再伪 0 节点）。
   - 新增辅助 `is_package_installed` / `_resolved_launch_activity`。

5. **底部 tab x 偏移（评审 #5，visual_engine.py）** — clock 的 Alarm tab 因 YOLO/OCR box center 横向漂移点偏。
   - 新增 `_tabbar_center`：元素落在底部带（y≥`TABBAR_BAND_FRAC=0.86`H）且同排（y 差≤`TABBAR_ROW_TOL_FRAC=0.06`H）
     有 ≥2 个均布兄弟时，把点击 x **吸附到屏宽均分的 segment 中心**（按 x 排名取第 k 段中心），y 取整排均值；
     吸附位移 >0.18W 则放弃（不信任该排假设，保留原 center）。通用：不含任何 app 专属常量，非 tab 点击为 no-op。
   - 屏幕尺寸由 `_screen_wh` 直接读截图像素（与元素 box 同坐标空间，规避逻辑/物理分辨率不一致）。

**改动文件**：visual_backtrack.py、visual_agents.py、visual_state.py、visual_engine.py、env/android_controller.py。
本地 + deploy-asr 双端 ast-parse 通过。

---

## 2026-06-27 — BFS frontier infinite-loop on unreachable backtrack target (评审 #1 连带 bug)

**现象（android_dialer v0 round 0, console 5578）**：遍历早早探完 dialer 5 个可达页（Favorites/
Recents/Contacts/Dialpad/Search），随后**死循环**：`_dequeue_with_work` 反复回传同一节点
`ab6b6b4b4949494b` → `backtrack_to` 每次失败 → `mark_unreachable` → 下轮再次回传同一节点。约 110s/轮，
把整个 action budget（200）耗在一个不可达节点上，BFS 永不前进、永不自然结束。

**根因**：`_dequeue_with_work()` 只 **peek** `self._bfs_queue[0]`，当该节点仍有 unvisited candidate 时
直接 return 而**不出队**。`mark_unreachable` 仅在 graph node 上置 `unreachable=True`，既不弹出队列、也不把
candidate 标 visited。于是 backtrack 失败后该节点仍居队首且仍有未访问候选 → 被无限重选。

**修复（visual_engine.py，两处）**：
1. backtrack 失败分支：`mark_unreachable(nxt)` 后把该节点**逐出 BFS frontier**（队首则 popleft，否则 remove）。
2. `_dequeue_with_work`：循环里**跳过已标 `unreachable` 的节点**（popleft 后 continue），防止其仍埋在队列深处时被再次 peek。

**改动文件**：visual_engine.py。本地 ast-parse 通过；scp 到 deploy-asr 同路径后再 ast-parse 通过。

---

## 2026-06-27 (round 1) — backtrack arrival robustness + global fail budget + focus-guard overlay tightening

round 0 修了五个已知瓶颈但 by-eye 复查仍不达标：settings 卡 13 节点（backtrack 失败 10 次），
contacts 死循环（56 次 backtrack 失败 / ~60min，graph.json 一字未写）。本轮针对**最高杠杆的
backtrack 可靠性**继续加固，并补两条防线。

1. **backtrack 到达判定语义化（评审 #1 最高杠杆，visual_backtrack.py）** — 真因：父页（如 settings
   主页）登记后其**实时数据已变**（不同的取值、列表多了一行），严格 SSIM≥0.85 永远确认不了到达，
   即使我们其实已经回到该页 → 标 unreachable → frontier 死。
   - `VisualBacktracker` 新增可选 `same_page_fn`（= 引擎的 `PageIdentityJudge.same_page`）。`_arrived`
     在 SSIM 不足时回退到**语义同页判定**：把当前帧与目标截图交给 VLM 判"是否同一功能页"，是则算到达。
     只在 SSIM 临界失败路径上触发，单次 VLM，开销可控。
   - 新增可选 `on_app_fn`（= 焦点守卫 `on_app`）+ `_left_app`。Tier 0 `_tier_back_stack` **越界守卫**：
     某次 BACK 把我们带出 app（桌面/最近任务）立即停止再按 BACK（再按只会更深入系统），改交下一 tier
     （back-control / hard-reset）。避免 Tier 0 越过父页冲进 launcher 后被迫昂贵 hard reset。

2. **全局 backtrack 失败预算 + 卡死即时落盘（visual_engine.py）** — contacts 那种"设备上 app 反复拉
   不起来"会产生无界的慢失败串。
   - 新增 `MAX_BACKTRACK_FAILS=12`：累计失败达阈值即**干净收尾**（不再耗满 wall-clock）。
   - backtrack 失败分支每次都 `graph.save()`：卡死的设备也能产出部分结果（修 contacts "graph.json 一字
     未写"——原 save 只在 action 自增 / 干净结束时触发，而 backtrack 循环二者都不触发）。

3. **焦点守卫收紧系统权限浮层（评审 #3，visual_agents.py）** — dialer 把一帧带系统定位权限弹窗的
   Search 页登记成了节点（`ca6a1235`）。`_APP_FOCUS_PROMPT` 明确：**哪怕目标 app 页面在权限/同意弹窗
   背后隐约可见，只要画面出现系统权限/同意浮层（居中小卡片 + Allow/Deny/While using the app/Dismiss +
   一两句说明），就一律 on_app=false**——该帧被系统浮层污染，引擎先关掉再重新观察底层干净页，绝不登记。

4. **files/messaging launchable 解析回退 MAIN（评审 #4，env/android_controller.py）** —
   `_resolved_launch_activity` 原只 resolve LAUNCHER category。部分 AOSP/Google 包（DocumentsUI "Files"、
   某些 Messaging 构建）只暴露 MAIN activity 无 LAUNCHER → LAUNCHER-only resolve 返回空被误判放弃。
   改为先 LAUNCHER 再退回**无 category 的 MAIN resolve**，recover 这些包。

**改动文件**：visual_backtrack.py、visual_engine.py、visual_agents.py、env/android_controller.py。
本地 + deploy-asr 双端 ast-parse 通过。

## 诊断 (2026-06-27, diag0 run, 小克): broad-but-shallow 真因

诊断对象: result_visual_settings_diag0/android_settings_20260627_193019 (21节点/24边/14死端, 跑到 action 50/180 仍在跑, ~85s/action)。

**根因1 (HIGH) — 滚动后坐标失配, 顶层category点错页**: `_scroll_aggregate` 聚合时把元素 center 记成各 scroll_step 当时的视口像素 y。但「restore canonical top」只回滚 `steps` 次, home 注册期实测 10 次下滑 vs 7 次上滑→页面停在底部 (saved screenshot=顶部 Network@y797, som_labeled=底部 Safety/DigitalWellbeing)。点 "Network & internet"(411,797) 实际打开 Digital Wellbeing(日志 page-identity same=False 实锤)。home 探了~20个category只生成7条边, 标签错乱(grid/Privacy icon/Battery)。→ 顶层category大量点错/自环, 子树never生成。修: 注册的 canonical screenshot 必须是聚合用的同一帧(顶部); 点击 below-fold 元素时用「滚到该元素可见后重新感知拿当前帧坐标」而非回放旧 center; 或干脆放弃 scroll-aggregate 改逐屏注册独立 state。

**根因2 (HIGH) — explorer 过早 done + done 抹掉全部候选**: visual_engine.py:620 `done` 分支把剩余 candidates 全 `visited=True` 永久弃。日志 explorer 在 home 仍有 Safety&emergency/Digital Wellbeing/Google/System/Tips 未探时判 done。这些真category就此 0 边。修: done 不抹候选(只记一次, 下次revisit再问); 或 done 前强制要求 explored 覆盖 candidate 名集合才允许。

**根因3 (MEDIUM) — 跨页 ExplorationMemory 按 name 全局剪枝**: `mem.is_explored(name)` 命中即把所有同名元素标 visited(engine:500)。Settings 大量重复/泛名("Settings"/"Back"/""/icon/"1"), 一处点过→他页同名全剪→子页候选塌缩成死端。修: 全局 dedup 只对真正导航类共享控件(Back/Home)生效, 普通 category 名按 (state,name) per-page 维度。

**根因4 (MEDIUM, 放大器) — 每动作10次VLM, ~85s/action**: 512 次 DashScope / 50 action。scroll-aggregate 每滑一屏 detect_and_name(YOLO+VLM naming), backtrack tier 每次 re-perceive, page-identity 199 次。72分钟才28%预算→死端多半是「已注册未出队」。修: 缓存 perception 结果(同 state 不重 detect); backtrack 优先纯 SSIM/pHash 不调 VLM; scroll-aggregate 上限收紧。

**根因5 (LOW) — relaunch 总失败**: "did not appear within timeout" x58, hard-reset replay 经常落不到 target, 但被 page-identity「same=True(只是滚动位置不同)」放行→回放后页面滚动态错位, 叠加根因1。

## 2026-06-27 — broad-but-shallow 三项治本修复 (根因1/2 HIGH + 根因3 MEDIUM)

针对上面 diag0 诊断的 HIGH/MEDIUM 根因落地修复（全部通用、惠及所有 app，桌面零影响）。
改动文件 `visual_engine.py`、`visual_agents.py`。

**根因1 (HIGH) — 滚动后坐标失配 (visual_engine.py)**：聚合用的 canonical screenshot 是顶部帧，
每个 step-0 元素 center 持有顶部视口 y；但旧「restore top」盲滚 `steps` 次上滑（down/up 单次行程不等→
复位不全），页面停在中部/底部 → 点顶层 category 的 stored center 打到当前 y 处的另一行（实测点
"Network & internet" 打开 Digital Wellbeing）。
- **复位改 pHash 校验**：新增 `_scroll_back_to_top(top_view, down_steps)`——记录注册时的顶部帧 pHash，
  向上滑直到**实时帧 pHash 匹配顶部帧**（预算 `down_steps+3` 有界防挂），而非盲数次数。
- **点击 below-fold 元素改用 live center**：新增 `_live_center_for(elem, obs)`——`_scroll_to_steps` 滚到
  该元素可见后，**重新感知当前帧**并用 `ElementMatcher` 按外观匹配回目标元素，取**当前帧的 box center**
  点击，而非回放在不同滚动位采到的 stored center（匹配失败则回退 stored center，best-effort）。

**根因2 (HIGH) — explorer 过早 done + done 抹掉全部候选 (visual_engine.py + visual_agents.py)**：
旧 done 分支把剩余 candidates 全 `visited=True` 永久弃 → 主页真 category 子树（安全/数字健康/谷歌/
系统/提示）被截肢、0 边。
- **done 永不截肢**：done 时只 `visited=True` 那些**无新功能**的候选（generic/blank 名、或已探索同义），
  若仍有真正的 navigation 候选未探，**覆盖** done 改 click 第一个 nav 候选（新增 `_is_navigation`）。
- **prompt 加硬约束**：`_EXPLORER_PROMPT` 显式禁止——只要列表里还有任何可能开新页/二级页/菜单的
  navigation 候选未探就**绝对不许 done**，必须先 click。

**根因3 (MEDIUM) — 跨页 name 全局剪枝塌缩页面 (visual_engine.py + visual_agents.py)**：
`mem.is_explored(name)` 全局命中即剪所有同名元素 → Settings 大量重复/泛名（'Settings'/'Back'/''/
icon/'1'）一处点过→他页同名全剪→子页候选塌缩成死端。
- **泛名直接丢出候选池**：`_GENERIC_NAMES`（''/icon/grid/'1'…）的元素既不进 BFS 也不进全局 dedup 集
  （`_is_generic_name`），不再毒化。
- **全局 dedup 只对真 chrome 控件**：`_CHROME_NAMES`（Back/Home/Close/返回/主页…，子串匹配）才走全局
  `is_explored`；普通行改 **per-(state,name)** dedup（`ExplorationMemory.is_explored_in_state` 新增 +
  `mark_explored(global_scope=)` 参数；引擎 `mark_explored` 只对 chrome 名传 `global_scope=True`）。

本地 + deploy-asr 双端 ast-parse 通过。

## 2026-06-27 — Settings broad-but-shallow 资深诊断三项治本 (RC1 边界守卫 HIGH + RC2 命名漂移 HIGH + RC3 relaunch 假失败 HIGH)

针对 Settings「广而浅」图的资深工程师诊断（root cause 1/2/3），落地全部 HIGH（+便宜 MEDIUM）修复。全部**通用**、惠及所有 app，桌面零影响。改动文件 `visual_engine.py`、`visual_perception.py`、`mobile_ops.py`、`traversal.py`。

**RC1 (HIGH) — scroll-aggregate 越界滑到桌面把启动器图标当成本节点导航行 (visual_engine.py)**：
`_scroll_aggregate` 滑过 in-app 列表底部 → 越界到 Android 桌面/应用建议条 → 感知到 Phone/Gmail/Camera/Maps/YouTube 等启动器图标 → 当成本节点 navigation 行 append。`added==0` patience 永不触发（每帧越界都露出 NEW off-app 元素），永远撞 `MAX_SCROLL_STEPS=8`。这些幻影行成了 root 的 12 条出边，点了全部 off-app 死端。
- **环内边界守卫**：每次下滑后、append 前先跑 `focus_guard.on_app(frame)`，**一旦判定离开 app 立即 STOP 并丢弃该帧元素**（`steps -= 1` 不计该帧）。这是唯一能挡住「footer 全是新 off-app 图标」的判据（pHash/added 都挡不住）。
- **撞 raw cap 视为可疑**：滑满 `MAX_SCROLL_STEPS` 而 patience/bottom 信号未触发 → `hit_cap=True` → WARNING 日志提示尾部行可能是越界垃圾。

**RC2 (HIGH) — 感知 VLM 的 SoM-id→name 映射在密集截图上漂移，边标签/去重键错乱 (visual_perception.py + visual_engine.py)**：
密集（50+ 框）截图上 VLM 把真实行名**绑到错误的框**（Settings 行上挂了启动器 app 名）。日志实锤：`explorer: click 'YouTube' (点击 'Sound & Vibration' 进入…)`——reason 说对了真行、elem.name 是无关 app 名；graph 边因此标错（c1cc9594→e0380e0f 标 'YouTube'）。
- **OCR 几何回绑 (perception)**：OCR 文本几何绑定到**本框**、不会跨 SoM 映射漂移。当该框有自己的 OCR 文本且 VLM name 与之**零 token 重合**（`_shares_token`，拉丁按词、CJK 按字）→ VLM name 是误绑 → 改用 OCR 标签（`source="ocr_rebind"`）。完全匹配则保留 VLM name。
- **边标签用 explorer 的目标描述 (engine)**：ExplorerAgent 看真截图、reason 描述了真正打开的行，比漂移的感知 name 可靠。`_edge_label(elem, reason)`：name 为泛名/空时用 explorer reason，否则保留具体 name。边 `element_label`/`semantic_description` 都改用它，graph 边反映真实点击目标。

**RC3 (HIGH) — Android relaunch 永远假失败「did not appear」烧光 wall-clock (traversal.py + mobile_ops.py)**：
`wait_for_app` 靠 a11y 树 `filter_nodes_for_app` 非空判定「应用出现」。但纯视觉模拟器 accessibilityforwarder 崩溃 → a11y 树恒空 → 该判据**永远超时** → 每次 relaunch/startup_reset 都误报失败（日志 41 次 "did not appear" 而同轮明明注册了 System/Gestures/Network 深层页）→ 整轮 wall-clock 烧在假失败的 relaunch 超时上，56min 只到 ~25 state。
- **Android 改前台包名判据**：新增 `mobile_ops.wait_for_app`——轮询 `current_activity()`，落在目标包（含同 app 内嵌子包 settings.intelligence）即视为出现，与 a11y 完全解耦。`traversal.wait_for_app` 在 `is_android_env` 时委托它（桌面 a11y 路径不变）。

本地 + deploy-asr 双端 ast-parse 通过。

**运行环境修复 (deploy-asr 服务器, 2026-06-27)**：跑 android_contacts 视觉遍历时 `ImportError: cannot import name 'APP_SEED_FILE' from config`。根因=服务器仓库停在 `feat/aliyun-provider` 分支（非 `feat/visual-traversal`）且带大量未提交改动，其 `traversal.py` 已引用 `APP_SEED_FILE`（line 72 import / 13671 使用）但 `config.py` 缺该定义。修法：在服务器 `config.py` 的 `APP_A11Y_NAME_MAP` 定义前补回 `APP_SEED_FILE` 静态 dict（与本地 visual-traversal 分支一致），未动其它未提交改动。服务器 ast-parse + `from ...config import APP_SEED_FILE` 双验通过，遍历正常启动（VLM page-identity/app-focus/visual_filter/backtrack 各层激活）。

**ZeroDivisionError 修复 (`gui_rewalk/env/utils.py` `remove_overlap_new.is_inside`, 2026-06-27)**：android_messaging 视觉遍历跑到 backtrack 阶段 `detect_and_name → detect → remove_overlap_new → is_inside` 崩 `ZeroDivisionError: float division by zero`（utils.py:249）。根因=退化的零面积框（YOLO/OCR 偶发产出 0 宽或 0 高 bbox）进入 `is_inside`，`intersection / box_area(box1)` 除零；同文件 `IoU` 已对零面积加守卫（line 239），唯独 `is_inside` 漏了。修法：`is_inside` 开头 `a1 = box_area(box1); if a1 <= 0: return False`（零面积框不可能"在任何框内部"，且短路除零）。本地 + deploy-asr 双端 ast-parse 通过。

## 2026-06-28 — VLM 主导五项治本（去硬编码规则，提覆盖/降单步成本/补连通）

针对资深评审 5 项（按优先级），把「人看截图就能判」的脆弱字符串/几何规则换成 VLM-prompt 判断，廉价确定性检查只作 VLM 前的快筛。全部通用、桌面零影响。改动文件 `visual_filter.py`、`visual_perception.py`、`visual_agents.py`、`visual_engine.py`、`visual_backtrack.py`、新增 `visual_cache.py`。离线测试 `tools/test_visual_filter_widen.py`、`test_explorer_done_override.py`、`test_visual_cache.py`、`test_replay_closed_loop.py` 全绿（无需模拟器）。

**P1 (最大覆盖杠杆) — keep/drop 从一次性 category tag 移交 ExplorerAgent 看真截图 + danger 网收窄到"点下立即不可逆"**：
旧路径在感知层**硬丢** display/shallow（Settings 主页只留 2/9、子页 2/10、7/27、1/30，绝大多数真导航行被误标 display 静默丢失，不可恢复），且 `_DANGER_NAMES` 子串网把整个 Reset/Erase/Delete-account 子树在任何 VLM 看之前抹掉（0 行幸存）。
- `visual_filter._DANGER_NAMES` 收窄到 shutdown/reboot/power off/log out/sign out/factory reset（+CJK 关机/重启/注销/登出/恢复出厂）——只留点一下就不可逆落地的。reset/delete/remove/erase/format/uninstall 移出网，交 explorer 判（点进子页探索但不点最终确认）。
- 新增 `is_enqueueable`（只排除 dangerous）+ `candidate_priority`（nav=0 < unknown=0 < shallow=2 < display=3，纯**探索顺序**提示，非 keep/drop）。`VisualElement.priority` 新字段。
- `detect_and_name` 不再硬丢 display/shallow：除 dangerous/越界外全保留交 explorer，shallow 仍记 node-local。
- `_EXPLORER_PROMPT` 扩展：候选带优先级，先点 0/1 导航，再看截图判 2/3 低优先项是否其实开新页；危险确认按钮明确"可点进子页探索、绝不点立即不可逆的最终确认"。`ExplorerAgent.decide` 按 priority 升序展示候选。

**P2 (去禁忌规则) — 删 `_is_navigation` 空类别 done-override，信任 ExplorerAgent 的 done + 一句廉价确认**：
`_is_navigation` 正是 standing directive 禁止的"规则覆盖 VLM"，且在真 app 上灾难：它强点软键盘/输入法键（表情/GIF/语音/?123）——explorer 已正确判为非功能——每次强点 off-app → 慢 hard-reset+replay（calendar 烧光预算、真视图切换抽屉没探）。
- 删 `visual_engine._is_navigation` 及 done-override 块。`_EXPLORER_PROMPT` 改为 done 时由 VLM **自己列出截图上仍可见、未探索的真功能入口**（`unexplored` 字段）+ 一句"软键盘/输入法键永远不是功能入口，只剩这些就 done"。引擎只在 `unexplored` 非空时覆盖 done，且只点 VLM 点名的那些——无字符串白名单。

**P3 (深应用最大限制) — Tier-2 hard-reset replay 改闭环：逐步模板重定位 + 一句 same-page 门，不再盲replay末端才验**：
旧 replay 用另一滚动偏移下抓的像素坐标盲点（`_replay_once`），第 k 步错点、后续连锁，3 分钟后末端才发现（Settings 12 失败丢 142 行/12 节点）。
- `_replay_once` 每个 CLICK 用 `visual_relocate.relocate` 把元素存的外观模板匹配到**实时帧**点实时中心（~80ms，无 VLM）；每步用一句 `PageIdentityJudge.same_page`（存的步后截图 vs 实时帧）当 tripwire，不同页即早停返 `derailed=True`，回退而非跑完已脱轨的链。
- `_relaunch_with_retry`：首次 relaunch 无可用帧时重试一次（"app did not appear"）。
- replay hints 经 `_register(path, replay_hints)` 与 path 平行存（每 CLICK `{template, post_shot, scroll_steps}`，scroll/press 为 None），`backtrack_to(replay_hints=)` 透传；引擎在点击时构建并随 `current_hints` 维护。无 hints 时退化回旧 raw replay（向后兼容）。

**P4 (单步成本即覆盖限制) — 四个 VLM 角色加 pHash 内容寻址缓存 + page-identity 前筛 top-K + 滚动内 on_app 降频**：
单步 ~85s，预算先于 frontier 耗尽。PageIdentityJudge 占全部 VLM 调用 38%（355/921）且零缓存，单次 register 内对错候选连发 6 次；on_app 每次观测含每滚动帧（~296 次）。同 pHash 帧就是同屏，内容寻址缓存是**精确**非近似。
- 新增 `visual_cache.VLMRoleCache`（per-run LRU）：`on_app`/naming 按单帧 pHash 键，`same_page` 按**有序** pHash 对键。引擎构造时建实例并注入 page_judge/focus_guard/perception；引擎 per-app 新建=天然 per-run 清空。
- `PageIdentityJudge`/`AppFocusGuard` 加 `cache=` 走缓存；`VisualPerception._name_with_vlm` 按源帧 pHash 缓存命名结果（YOLO 框确定性重算，id→name 表对同帧仍有效）。
- top-K 前筛已存在（`VisualStateRegistry.LOOSE_TOPK=4`，最近优先，杀 6→1 堆叠）。
- scroll-aggregate 内 `on_app` 只在**揭示了新元素的帧**上跑（越界垃圾只在过了真底部才冒出），不再每个中段滑动都查——省调用又保留越界守卫。

**P5 (图连通) — relaunch 重连孤儿子树：落地页 re-register 到既有 state 时认回其存的父路径，不再用空 path**：
旧码 relaunch 后用**空 path** re-register 落地页并跳过边，Settings 图碎成 4 个 indegree-0 根（System、Network&internet 整条 Hotspot/VPN/SIMs/Data-Saver 分支无入边），对能力图目标不可用。
- 新增 `_register_landed(obs, parent_id, parent_action, parent_label)`：落地页若 re-register 到既有 state_id，**采用其存的 `action_path_from_root`** 而非 []，使从此处建的后代边不悬空；若有在途点击边真实发生则补回 `parent→landed` 边。两处 relaunch 分支（空候选 backtrack / 点击 off-app）改用它（点击 off-app 分支不重连点击边——它确实 off-app 了，但仍认回根路径保连通）。

本地 py_compile 全过；deploy-asr import 验证见部署节。

## 桌面端口适配 (2026-06-30, 小克) — 视觉引擎跑桌面 (run_visual_traversal --vm_provider docker)
视觉引擎 `require_a11y_tree=False` 在桌面端一样成立 → 桌面遍历也 a11y-free(不依赖 AT-SPI,a11y 坏了无影响)。三处平台适配(全 `self._is_touch` 门控,移动端/a11y traversal.py 完全不动):
- **scroll 启用**(原 `_scroll_aggregate_enabled = scroll_aggregate and is_touch` 禁用了桌面):桌面滚轮滚的是**鼠标底下那块**,所以 `_scroll_aggregate` 桌面分支先 `MOVE_TO` 内容区中心(屏幕 1/2 高,避开顶部菜单栏),再每步 `SCROLL {dy:-DESKTOP_WHEEL_CLICKS}`(pyautogui.vscroll 负=下);patience/viewport-unchanged 循环平台无关复用;结束滚轮上滚复位。全 try/except,出错退回顶屏不崩。
- **STITCH 仅移动端**:`stitching = _stitch_node_image and _is_touch`(小swipe overlap 是安卓调的)。
- **状态栏条带桌面禁用**:`run_visual_traversal.py` 桌面分支 `visual_filter.SYSTEM_UI_BAND_ENABLED=False`(桌面顶部是菜单栏=真UI,别裁)。
桌面 SCROLL 走 `osworld_reload.execute_gui_action`(`pyautogui.vscroll(dy)`,需 dy;原 `_scroll_action` 只带方向会报错,故桌面用 dy 动作)。结果存 `vlm_graphs_desktop/`。

## 三层完成度模型·第2层(区块级覆盖账本)接线 (2026-07-08, 小克)
**病根(共享侧栏重复点的时序洞)**:第一页 A 侧栏 `seen_on={A}`(=1)尚未认定共享 → 点 A「网络」时 `_is_shared_button` 为 False → 只按 **per-state** 记进 `mem`(非 global)。进第二页 B,注册后侧栏 `seen_on={A,B}`(=2)此刻才共享 → B 上「网络」查 `mem.is_explored`(global)→ 当初没记 global → 返 False → **再点一次**。uid 也拦不住(B 的「网络」是另一张截图裁剪,uid 不同)。
**修法(区块级账本从死代码转正)**:`RegionRegistry.clicked`/`unclicked()` 原是死代码(无处写读)。新增 `mark_clicked(rid,name)`/`is_clicked(rid,name)`(名字经 `_norm` 归一)。给元素打**稳定 region id**(`VisualElement.region_id`,`_regional_scroll_dedup` 在 top-frame `register` 后 + below-fold CHANGE 14 打标点各赋 `e.region_id=rid`)。点击时 `mark_clicked(elem.region_id, elem.name)`(非 seed);`_unvisited_candidates` 开头(visited 检查之后)先查 `is_clicked` → 命中即丢(reason=`region_clicked`)。因 region id **首次注册即固定、跨页由 name-set 重叠(≥0.6)认回**,A 点过 B 当场丢,**无 `seen_on>1` 预热延迟**。纯加法:`region_id` 空处(移动端/桌面无 dedup / 身份计算路径)全自动 no-op。`region_id` 是 dataclass 字段 → `to_dict()` 自动带进 graph 供质检。单测 `tools/test_region_click_ledger.py`(无需 key,3/3 PASS:预热洞关闭/归一一致/未知 region no-op)。节点级(候选耗尽才移动)+按钮级(visited/uid/mem)本已在;此为补上中间层。

## 断点续跑:在既有 graph.json 上继续遍历 (2026-07-08, 小克)
**缺口**:`graph.save/load` 只存节点+边(elements 已带 `region_id/visited/name/group`、node 带 `action_path_from_root`+`visual_fingerprint`(pHash)+`screenshot_path`);但 4 套去重/身份账本(`RegionRegistry`、`VisualStateRegistry`、`_visited_uids`、`_explored_groups`、`mem`)纯内存、退出即丢 → 重跑会重探。
**方案(从 graph.json 重建,不加 sidecar)**:引擎新增 `resume_from_graph(graph)`(best-effort,失败返 False → 调用方回退全新跑)。`_rebuild_from_graph` 逐节点重建:①`_state_data`(dict→`VisualElement`,`_template`/hints 未序列化=None/空,走运行时兜底);②`VisualStateRegistry`(pHash 从 fingerprint 直接 `hex_to_hash` 免读图 + `set_buttons` 填身份/覆盖集 + `_region_sets` 现算 + `_clicked`);③`RegionRegistry` 按 `region_id` 分组重建每个 `Region`(names/seen_on/clicked,`rebuild_region` 内归一 + 顶 `_n` 计数器防新 region 撞 id);④`_visited_uids`/`_explored_groups`/`mem`(global-vs-per-state **镜像点击点** `_is_chrome_name or _is_shared_button`);⑤`_bfs_queue`=全节点。**关键**:`_region_set_from_elements` 严格镜像 `_arrival_region_set`(跳 `_IDENTITY_CHROME_ROLES`、`<2 名`门槛),重启 app 落地页才能 region-set 认回既有节点(自动 MERGE,不新建 root)。`_action_count` 续 `graph._action_counter`。
**入口**:`run_visual_traversal.py --resume <graph.json>` → output_root 指向该图目录(写回同一份,不加 _HHMMSS);`visual_engine.run(resume_path=)` 透传。单测 `tools/test_resume_from_graph.py`(无需 key,dummy stub 构造引擎,2/2 PASS:账本重建+页B已点侧栏项【异 uid】仍被 region 账本丢+未点项保留;坏图 fail-safe 返 False)。**未实机验**:对冒烟图 `--resume` 起一轮看落地页认回(日志 "rset=... SAME as <root> -> MERGE")+ 已探侧栏不再点。**未做**:不序列化 `_template`/replay_hints(现算/退化兜底);不做 UI 变更增量 diff。

## 2026-07-10 — 指定起始模态框的真实遍历闭环

实机复现表明感知层能正确得到 `modal=True`、模态边界及 Identity/IPv4/IPv6/Security 四个页签，但 `VisualTraversalEngine.run()` 在根节点登记前用 `force_first=True` 调用 interruption dismisser。缺少“当前模态框就是待测目标”的任务上下文时，dismisser 会选择 Cancel，导致根节点退回 Settings 主页。修复为显式启动策略：`preserve_initial_surface=True` 时当前画面直接成为根节点并记录 startup policy；默认 `False`，冷启动清 welcome/update 的行为不变。便捷 `visual_engine.run(...)` 已透传，正式 CLI 暂未暴露。

页签闭环同时修复三处：

- `VisualElement.selected` 由 VLM grounding/naming 结构化返回。当前激活页签在 `_regional_scroll_dedup` 中直接写入 region 点击账本；`_unvisited_candidates` 也 fail-safe 排除 selected。`back=True` 的 Cancel/Close 只留给 Router 恢复，不参与普通探索。

## 2026-07-10 — Settings 新图短测：grounding 重试去放大与页面名落盘

- 真机 Background 页连续卡在 75 秒边界，Network/Bluetooth 则需约 53–69 秒，说明整屏 grounding 的大结构化输出不适合统一短 timeout。grounding 现使用单次 150 秒 role timeout（可配置），不再嵌套重试；其它语义 role 保持 75 秒与原 transport policy。
- 空 grounding 是瞬时感知失败，不是合法页面。`_register()` 现在 fail-closed 抛出 `PerceptionUnavailable`；主循环保存已有图、标记 `perception_unavailable`、不写空节点/边且不 commit 候选，后续 resume 可重试。
- `ArtifactWriter.save_node()` 新增 `page_name`，同步写入 `state_meta.json` 与 `node_index.json`。
- startup dismisser 对正常页的 `done` 结果使用明确日志，不再把 force-first 检查写成“interruption flagged”。
- 离线验证覆盖 role timeout、artifact page name、cache、modal candidate、空感知和动作事务；前两轮真机产物仅作失败证据，不作为可接受图。
- 第三轮 2-action Settings 探针确认 Background 在 75.6s 成功，3 节点/2 条落地验收边、lint 0 error。VLM ledger 显示 grounding 占约 79% 模型延迟与约 87% completion tokens，后续正常提速应优化 grounding 输入/输出范围，而不是继续调 retry。
- `_arrival_region_set` 对 tab bar 增加 `tab_selected:<normalized-name>`。IPv4 与 IPv6 即使共享同一个 tab bar 和近似 form body，也会因两个激活 token 发生替换（symmetric diff=2）而登记为不同节点；身份质检不再把这种显式 sibling-tab 差异误报警为过度分裂。
- reviewer 的模态框 self-heal 可能换成一批全新元素。新 `_retag_healed_regions` 复用同帧 segmentation cache，把 `region/region_id/region_bbox` 与 selected coverage 重新绑定，避免新元素绕过 region 点击账本并重复点击已覆盖页签。

新增 `tools/test_live_modal_traversal.py`：只附着运行中的 VM，不 reset/relaunch/close；启动 `tools/live_status.py` 调试台，打开 review/region-match debug，保存预检、每次感知、独立截图、图与最终 JSON 报告。`tools/test_modal_candidate_policy.py` 离线验证 selected/back 候选、自愈重绑和 sibling-tab 身份。

验证（Windows + VMware Ubuntu Settings “New Profile”，Qwen `qwen3.7-plus`）：

```powershell
C:\Users\Admin\miniconda3\envs\guiwalk\python.exe -B tools/test_modal_candidate_policy.py
C:\Users\Admin\miniconda3\envs\guiwalk\python.exe -B tools/test_live_modal_traversal.py --expect-tab Identity --expect-tab IPv4 --expect-tab IPv6 --expect-tab Security --max_actions 3 --max_states 8
```

结果：离线 PASS；实机 4 states / 3 actions，初始 IPv4，三条边 Identity、IPv6、Security，最终四页签全覆盖，missing=[]、no_effect=0、inconsistent=0、modal_closed=False。报告：`_scratch/modal_traversal_20260710_114716_8692/modal_test_report.json`。已知缺口是表单字段 grounding 仍有 reviewer 告警，本轮没有填写/提交表单；两次 VLM timeout 由既有重试自动恢复。

## 2026-07-10 — 旧 Settings 图质量问题的生产级闭环

对 `result_visual_setting/20260708/setting/graph.json` 的截图复核确认：旧点击闭环只在 `scroll_steps>0` 的屏下元素上运行；当前可见侧栏元素直接沿用节点登记时的中心。窗口/布局约 20–30px 漂移后，`Displays` 的旧中心落到 `Power`，`Removable Media` 落到 `Printers`，`Color` 落到 `Removable Media`。同时 `ClickEffectVerifier` 只在 review debug 中记录，错误边仍先写进图；switch/toggle 又被 explorer 点击并扩成状态，Search Locations 三页签膨胀为六节点，最终在 `max_states` 前耗掉预算。

修复分四层：

1. **所有点击实时重绑**：`_live_center_for` 在实时帧重新定位；对 `nav_sidebar/tab_bar` 的文字控件，VLM 只提供语义名称，最终点击点由区域内 OCR 精确锚定文字中心，避免 VLM 名称正确但 bbox 错绑相邻行。其他控件再按当前 grounding 的归一名称/region 或模板匹配。`scroll_steps=0` 也强制执行，找不到或出 region 即 fail-closed。
2. **事务式覆盖提交**：不再在定位/执行前写 visited、uid、region clicked、group、memory。失败重试一次；连续失败只退休当前节点候选，不写共享账本，其他页面上的同一侧栏项仍可尝试。
3. **导航语义验收成为生产 gate**：默认对 navigation/nav_sidebar/tab_bar 点击执行 before/after verifier。`no_effect` 或 `transitioned_inconsistent` 不写目标语义边，并把物理落地状态隔离/重同步。可用 `--no_navigation_effect_verify` 显式关闭，但质量会降级。
4. **数据状态不扩图**：input/checkbox/radio/switch/toggle/slider/combobox 等默认保留在元素/能力清单并视为 node-local；唯一受控例外是结构化确认、安全可逆且会改变功能可达集合的 `function_set` 状态控件。该例外一次只展开一个状态轴并实际恢复，避免配置值笛卡尔积挤占页面预算。

新图证据 schema：节点写 `page_name`；边写 `effect_verdict/effect_note/landing_verified/target_page_name`。`graph_lint.py` 新增截断、运行时 unreachable、自环率、导航边 region、未验收导航边和异常 effect 检查。对旧 41 节点 Settings 图现报告 7 WARN（旧版是 0 WARN），包括 `max_states`、3 个 unreachable、24 条无 region 导航边、58 条未验收导航边和 25.7% 自环。

离线回归：`tools/test_graph_quality_guards.py`、`test_edge_attribution.py`、`test_region_click_guard.py`、`test_region_click_ledger.py`、`test_overlay_split.py`、`test_modal_candidate_policy.py`、`test_resume_from_graph.py`、`test_click_effect_verifier.py`、`test_explorer_done_override.py` 均通过。新增 `tools/test_live_sidebar_rebind.py` 附着当前 VM 并启用调试台：第一轮成功复现 `Displays` 被点到 `Mouse & Touchpad`，verifier 判错并拒绝语义边；修复后将人为偏移 45px 的坐标精确回绑到 `[140,687]`（0px 误差），落页判为 `transitioned_consistent`，报告在 `_scratch/sidebar_rebind_20260710_132127_6408/sidebar_rebind_report.json`，VM 未 reset/close。

正式入口当时新增了只看 `stop_reason` 的初版 `--require_complete` 门禁；当前实现已由八项证书替代：CLI 总写 `completion.json`，该参数只接受 `status=certified`，`frontier_empty` 单独不再等于完成。Settings 启动脚本当时从 40 states/150 actions 提高到 80/300。仍不能用“节点很多”或单独 `graph_lint.py --strict` 代替当前完成证书。

## 2026-07-10 — VLM 调用去重与成本可观测性（第一阶段）

本阶段只消除质量等价的重复调用，不修改 Explorer 决策和导航 click-effect 门禁：

1. `VLMCallLedger` 包装纯视觉目录内全部 `predict_mm`，写 `vlm_calls.json`。按 grounding、region segmentation、merged/annotation review、Explorer、page identity、app focus、interruption、click effect 等角色统计 logical calls、transport attempts、cache hits、error、耗时和 token。
2. VLM grounding 对截图 exact MD5 缓存**原始响应**；命中后重新解析并构造新元素，避免 visited/region/id/template 等运行态跨观察共享。普通重复观察复用；reviewer 的 `force_refresh` 必须真调用模型。
3. 强刷响应先不进入 canonical cache。模态 reviewer 在最多两次强刷中选择 wrong 最少者，随后同时恢复获胜元素、SoM、page/window/modal/system/interruption、all-elements、node-local 与 raw response，并只提升该 winner。空/失败 grounding 不负缓存。
4. Region segmentation 增加 exact-MD5 LRU；强刷空结果保留此前成功分区，不用瞬时超时毒化身份。每次 `_arrival_region_set` 入口清空上一帧 region 描述。
5. merged QA 只有在元素 id/name/bbox 与 SoM exact digest 都一致时，才能作为模态 self-heal 的第一次 verdict；最终 debug 记录 winner 的 review，不记录被淘汰的原始 verdict。

`tools/test_visual_cache.py` 覆盖 exact grounding fresh-object、force bypass、tentative 不污染 canonical、region 空强刷保留、region 描述早退清空、SoM-bound review signature、winner 元数据/响应提升和 ledger 落盘。相关既有 modal/region/overlay/effect/edge/resume/timeout 回归均通过。

实机受控 A/B：`tools/test_live_sidebar_rebind.py --target Network --stale-offset-y 45` 在同一帧故意重复 grounding，并清除单项 region cache 后重访。结果为 3 logical calls（grounding/region/click-effect 各 1）+ 2 cache hits；无缓存的同一受控序列需 5 calls，即本样本减少 40%。导航仍精确落到 Network，报告 `_scratch/sidebar_rebind_20260710_140207_25708/sidebar_rebind_report.json`。该数字不是完整 Settings 图结论；下一阶段需先跑全图收集角色分布，再评估 Explorer 每状态计划和条件式 verifier。

## 2026-07-10 — 纯视觉主链退出 legacy traversal import 图

- 新增共享 `src/core/app_lifecycle.py` 后，`run_visual_traversal.py` 的 startup/relaunch 与 `visual_engine.py` 的 window bbox/surface 均直接依赖该 529 行模块，不再导入 13k+ 行的 A11y `graph/traversal.py`。
- `StateGraph` 的 `UIElement` 依赖改为 `TYPE_CHECKING`；纯视觉导入图层不会顺带加载 `app_filter`。无 a11y 的窗口聚焦路径也只在真的拿到 a11y tree 时才加载 parser。
- 包入口不再默认 import/export 已退休的 `VisualBacktracker`；历史 `visual_backtrack.py` 仍可显式导入，当前 Router 行为不变。此前被 `.gitignore` 的 `_*.py` 误吞的本包 `__init__.py` 增加精确例外，其他临时脚本仍保持忽略。
- 新增 `tools/test_architecture_boundaries.py` 固化 import、兼容 re-export、bbox、启动调用顺序与元素 schema。相关视觉离线回归通过；本次纯结构调整未运行 VM/VLM。
- 下一拆分优先级不是继续制造小文件：先加主循环表征测试，再抽 resume、实时 targeting、滚动/region 三个职责岛；最后才拆 670 行 `run()` 的事务阶段。

## 2026-07-10 — 原子 resume、run/Router 表征与退役回退器删除

- 新增 `visual_resume.py`：从图重建元素、身份、region、memory、visited/group、frontier 和 action count 时只使用全新临时对象；成功后 Engine 才一次性交换并重绑 Router/Explorer。`None` 或后续坏节点不污染当前 runtime，也不修改输入图 hook。
- 新增 `test_visual_run_state_machine.py`，直接跑真实 `VisualTraversalEngine.run()` 的纯内存边界，锁定“执行 → 计数 → 登记落点 → 语义验收 → 提交覆盖 → 写边”顺序，并覆盖串页来源隔离、重绑重试和路由后下一轮再点击。
- 新增 `test_visual_router.py` 6 个现役契约：shared-region 继承、BFS 最少 hop、quarantine 绕行、已知偏航重规划、BACK 上溯、硬重置真实落点与 unknown fail-closed。
- 删除已无任何生产 import 的 `visual_backtrack.py` 和 5 个旧 replay/LCA/arrival 测试。仍有价值的 pHash cache 抖动、候选页作用域、键盘抑制、兄弟页身份与真实 edge-source 隔离已迁到现役测试。另删除仍导入已退役 `signature_verdict` 的僵尸测试和硬编码旧批次的 `verify_signature_identity.py`，现役身份由 region-set、button containment、list/overlay 契约覆盖。包边界测试要求旧文件和 import spec 都不存在。
- 扩大回归同步修复了测试本身的契约漂移：box-binding shim 补 review/region/data-control，scroll-locate 用纯 stub 明确模拟 OCR 名称确认，system-UI 测试改为 canonical 包导入，手工图片 probe 无参时给出 usage。这些修正不改生产策略，但让测试重新真正执行现役方法。
- 全部为 Windows 本地离线/纯内存验证，未操作 VM，未调用 VLM。resume 仍需一次真实落地页续跑闭环。

## 2026-07-10 — 危险名称安全网实现对齐

`visual_filter.effective_category()` 早已按设计取消名称子串强制分类，但 Engine 后续的 `VisualElement.is_dangerous()` 仍保留旧宽表，导致 `Restart tour`、`Format SD card` 等仍在候选阶段被静默剪掉。现改为规范化后的直接会话终止名称精确匹配：`Restart`、`Shut down`、`Log out`、`Factory reset` 等仍作为无模型调用的最小安全网，带更长上下文的子页入口交给 VLM category 和 Explorer 最终确认禁点规则。`test_visual_filter_widen.py` 直接锁定 Engine 实际调用的 `is_dangerous()`，不再测试已不存在的 filter 子串覆写。本改动不新增 VLM 调用，仅做离线验证。

## 2026-07-10 — live monitor 进程结束摘要

`run_visual_traversal.py` 现在以 `--pid <traversal-pid>` 启动 `tools/live_status.py`。
结束判定绑定真实进程存活状态，不把长时间无日志的 grounding 误判为退出。进程结束后，
监视台优先读取日志中 `graph output -> ...` 指向的 `graph.json`，报告节点、实测边、已提交
动作、页面示例；最新 `[进度]` 行补充区块数、导航覆盖和仍有候选的节点数。日志侧累计
off-app/闪退（并归因最近点击）、Router hard reset、隔离点击/边、VLM/grounding 失败和
关键感知失败。历史 monitor 初版曾把 `stop_reason=frontier_empty` 直接显示为“遍历已完成”；
当前实现已改为读取同一 fail-closed 完成证书，只有 `completion_status=certified` 才显示完成，
其余均显示停止并列出失败 check，`frontier_empty` 只作为停止原因说明。

兼容入口 `python tools/live_status.py <log>` 保留；无 PID 时必须观察到明确的环境关闭日志
才结束，不采用静默阈值。离线回归 `tools/test_live_status_summary.py` 覆盖完整结束与预算停止
两类摘要，另通过 `py_compile` 和 `git diff --check`；尚未等待正在运行的旧监视台实例结束，
因此本节不声明当前窗口已真机验证（旧进程不会热加载新文件）。

## 2026-07-10 — 闪退按钮成为可持久化的终态

Settings 100/200 resume 实验在 14 节点后反复点击 `Sound`：坐标每轮都在实时帧重新定位，
但点击后目标窗口消失为桌面，Focus Guard relaunch 回 Network；旧代码既不提交成功覆盖，也
不累计该 off-app 失败，所以候选永远保持 pending。实验由用户关闭 VM，图保持 14 节点/
14 实测边；以下修复只做离线验证。

`AppFocusGuard` 的既有单次判断新增结构化 `kind`：`target_missing`、`crash_dialog`、
`external_app`、`system_overlay`、`unknown/on_app`。完整 verdict/kind/reason 进入原 app-focus
cache，调用数不变；模型漏 kind 时从 reason 兼容归一。Engine 只把前两类视为按钮导致的
`app_crash`，避免把 `Learn more` 打开 Chrome 误称为应用闪退。

崩溃事务不调用 `_commit_explored()`：源元素写 `visited/abnormal_reason/abnormal_detail`，
`StateGraph.abnormal_buttons` 记录 state/element/region/reason/detail/action/timestamps，且不生成
边、不写成功 region clicked 或 memory。运行时异常 ledger 对稳定共享区块使用
`(region_id, normalized button)`，因此其它节点上的同一侧栏按钮也跳过；无 region_id 时用
`(state_id, uid/name)`，避免把其它页面的同名普通按钮误杀。`visual_resume.py` 原子重建该
ledger，并在恢复 registry/region/memory 时明确排除异常元素的“成功覆盖”。旧图无字段按空
账本兼容。

`tools/live_status.py` 增加 `[异常按钮]` 事件和结束摘要字段。离线验证覆盖 target-missing 与
external-app 分类/cache、真实 run-loop 的一次点击→relaunch→记录→无边→不再重试、共享
region 的跨节点 resume 跳过，以及 graph/monitor round-trip；相关现役回归和 `py_compile`
通过，尚未做修复后 VM 复跑。两轮实机日志共含 21 次 Sound→桌面（另有一次 Learn more
打开 Chrome，未计作 crash）；当前 14 节点/14 边 Settings 图已回填唯一
`Sound/app_crash/r1` 异常记录。加载这份真实图做纯内存 resume 后，Sound 候选为 False、
`region_registry.is_clicked(r1, Sound)` 为 False，说明“跳过”没有伪装成成功覆盖。
