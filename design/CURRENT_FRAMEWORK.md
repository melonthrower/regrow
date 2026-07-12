# GUI-ReWalk 当前框架（权威现状）

最后更新：2026-07-12（working tree）

本文只描述当前可维护、可继续演进的框架。带日期的实验/评审文档是历史证据，不能覆盖本文。

## 1. 当前结论

框架现已统一为纯截图/VLM 路线，并补齐从功能图到 M13 实机采集的现役主链：

```text
截图观察
  → 视觉感知与语义 grounding
  → Page/Variant 身份 + 区域/元素/滚动覆盖账本
  → 在线 portable capability discovery（discovered）
  → VisualTraversalEngine + VisualRouter
  → graph.json schema v3 + ActionEdge.attempts + verified routing view
  → fail-closed traversal completion certificate
  → 真实动作与落地验收晋升 verified capability
  → 可选离线 capability 归一/旧图补录
  → 单应用/联邦 capability-backed instructions
  → VisualCollectionExecutor（M13）+ EngineVisualAdapter
  → CollectionWriter.write_visual_episode + 可选 VLM 完成判定
```

旧 A11y 图遍历、旧随机游走、`ScenarioExecutor`、旧 scenario/atom/chain pipeline 及其运行入口已经删除，不再提供兼容层。环境 observation 只包含截图和可选 terminal；动作仍通过 pyautogui/ADB 执行。

图使用两级身份。`state_id` 是 Router 能识别和执行的具体 `Page@Variant` 节点；稳定 `page_id` 聚合同一职责和核心结构的语义页面，`variant_id` 保存截图可观察的功能/数据/环境条件。蓝牙关闭与打开、闹钟空列表与已有闹钟仍是不同执行节点和 variant，但分别归入同一个 Bluetooth page 和 Alarm Home page；Alarm Home、Editor、Detail 保持不同 page。具体闹钟时间、光标、tooltip、滚动位置等实例/瞬时数据不应拆 page 或 variant。

截图、元素 bbox 和视觉 fingerprint 是本次感知、resume 与质检的 sidecar 证据；持久 `ActionEdge` 和 capability recipe 只保存语义 selector 与运行时参数，不依赖截图文件名或历史坐标。看到控件只能产生 `discovered` 能力；只有真实动作已有明确 target 且 `landing_verified=True` 才晋升 `verified` 并进入可路由视图。

## 2. 当前入口

| 入口 | 状态 | 作用 |
|---|---|---|
| `gui_rewalk/run_visual_traversal.py` | 当前主入口 | 桌面/Android 纯视觉 capability-driven 遍历；默认保留 app 数据，`--clean_start` 才清 app state；Create/Add 是普通 frontier；每轮写 `completion.json`，`--require_complete` 只接受完成证书；也支持单图 perception-only |
| `gui_rewalk/run_capability_synth.py` | 可选离线入口 | 对视觉节点做能力归一/参数化或补录旧图 `page_capabilities.json`；单截图默认只能得到 discovered |
| `gui_rewalk/run_graph_quality.py` | 当前只读质检入口 | 规则质检默认开启；`--use-vlm` 可增加截图语义裁判；`--annotated-dir` 为每个 ERROR/WARN 输出标注 PNG + manifest，均不改源图/截图 |
| `gui_rewalk/run_visual_collection.py` | 当前 M13 入口 | 校验多应用图/能力目录/指令，按图执行并写 `m13.visual_collection.v1` episode；`--validate-only` 不启动 VM/VLM |
| `run_local_visual.ps1` | 本地部署入口 | 以仓库相对路径启动 VMware 桌面视觉遍历；凭据只从环境变量读取 |

所有指向 `run_random_walker.py`、`run_scenario_pipeline.py`、`run_capability_collection.py`、`run_parallel_collect.py` 的旧脚本已退役。

## 3. 活跃模块边界

### 3.1 环境与 VLM

- `env/desktop_gui_gen_env.py`：桌面 VM/容器 reset、截图、terminal、动作与录屏。
- `env/android_gui_gen_env.py`：Android emulator 生命周期、截图、terminal 与动作。
- `env/android_controller.py`：ADB/AndroidWorld 截图、动作、应用生命周期。
- `env/osworld_reload.py`：桌面 guest HTTP 控制；不再请求 `/accessibility`。
- `env/gui_gen_agent.py`：220 行截图-only VLM transport，只保留 `predict_mm`、超时/重试、JSON 解析与 reset。
- `src/core/app_lifecycle.py`：跨平台启动、重置、窗口聚焦与裁剪；不解析 UI 树。

### 3.2 图遍历

- `src/core/visual_traversal/visual_engine.py`：主循环、frontier、滚动聚合、动作事务和落地验收。
- `visual_perception.py`：截图 grounding、命名和候选构建。
- `visual_state.py`：执行节点、稳定 Page、Variant 与元素身份。
- `capability_discovery.py`：从当前视觉观察生成去坐标的 portable discovered capability。
- `region_registry.py`：node → region → element 的覆盖账本。
- `visual_router.py`：只沿 verified routing view 做图内恢复/返回目标节点。
- `visual_resume.py`：从持久化图原子恢复运行态。
- `visual_cache.py` / `visual_agents.py`：按角色缓存 VLM 结果并提供语义判定器。
- `graph/state_graph.py`：schema v3 图存储；负责 Page/Variant 目录、capability、ActionEdge.attempts、verified routing view、异常按钮、视觉 fingerprint、原子保存和旧图迁移。
- `graph/traversal_completion.py`：只读、确定性的完成证书评估器；从 v3 原始账本检查 frontier、scroll、control outcome、状态恢复、Page/Variant、路由和 capability，不信任单独的 `visited` 或缓存 route bit。
- `graph/graph_quality_agent.py`：只读规则质检与可选 VLM 语义裁判；不修改源图或截图。
- `graph/graph_quality_annotations.py`：把质检 ERROR/WARN 渲染为稳定命名的节点/边证据 PNG 与 manifest；缺图只跳过该 finding。
- `graph/mobile_ops.py`：Android lifecycle/foreground 工具。

`visual_engine.py` 仍是大型编排器，是下一轮结构性拆分的主要对象；但不能以破坏动作事务、Page/Variant 身份、在线能力晋升或 Router 状态一致性为代价机械切文件。

### 3.3 能力、指令和采集支撑

- `scenario/capability_synthesizer.py`：可选离线归一/旧图入口；只读 `screenshot.png`、视觉 `elements.json` 和节点元数据，单截图输出默认 discovered，不能替代真实动作验证。
- `scenario/capability_instruction_gen.py`：从 capability 生成带 app、图节点、grounding、参数与依赖 refs 的指令数据，不再转换为旧 Scenario。
- `scenario/prerequisite_runtime.py`：M13 的 resource/state/authorization/login 前置运行时；选择最少 GUI 动作的可行 setup，并只清理本轮创建的资源，不接入独立遍历 CLI。
- `scenario/visual_prerequisite_agent.py`：把截图语义判断、实时 grounding 和 `PrerequisiteRuntime` 接起来；应用登录始终返回 `needs_user`。
- `scenario/federated_capability_catalog.py`：在不合并状态图的前提下，加载多个 app 的能力目录并生成带 `app_id` 的跨应用指令；同一 Page 的 Page@Variant sidecar 按稳定 page/capability semantic identity 合并证据，冲突仍 fail-closed。
- `scenario/visual_collection_executor.py`：M13 计划/执行器；按每个应用自己的图做最少 GUI 操作路径、重规划、前置处理和完成判定。
- `scenario/live_visual_collection.py`：复用已 resume 的 `VisualTraversalEngine` 做实时页面身份、元素重定位、动作与 settle。
- `scenario/collection_writer.py`：`write_visual_episode()` 将 M13 内存 observation 落为截图与 JSON-safe 轨迹；旧 `write_episode()` 仍仅作遗留数据兼容。
- `scenario/trajectory_verifier.py`：规则质检与可选 VLM 质检。

## 4. 当前遍历工作流

1. 环境取得截图并确认目标应用处于前台。
2. 感知层输出视觉元素：稳定 ID、名称、类型、category、bbox/center、region、selected/modal/back，以及 `enabled/requires_permission/blocked_reason`。活动表面另分 `page/dialog/popup_menu`，并把 `surface_bbox_xywh/surface_scrollable` 绑定到当前表面内的元素。
3. `VisualStateRegistry` 先用 region-set、selected navigation、页面语义和函数签名区分执行节点，再为其登记稳定 `page_id` 与基于 observed facts 的 `variant_id`。函数集合变化可以拆 Page@Variant 执行节点，但同一语义页面仍由 `page_id` 聚合；模糊页面身份才交 VLM same-page judge。
4. 对话框、下拉、overflow/context menu 和选项 popup 都是 active overlay；只保留 bbox 足够落在该 surface 内的元素，背景元素不能进入身份签名或点击 frontier。短且非 scrollable 的 popup/menu 直接记为 static scope，不执行整页 swipe/长图拼接。
5. 登记节点时立即从当前可交互元素生成 `discovered` capabilities，合并到 page/variant 目录；截图与 geometry 留在 node artifact，recipe 只写语义 selector。
6. 引擎按 node/region/element 覆盖账本筛选 frontier。Explorer 只排序；即使它返回 `done`，只要账本仍有未执行候选就继续探索，不能静默剪掉 Create/Add。disabled/login/permission gate 以 terminal outcome 退休，不交 Explorer；唯一自动例外仍是结构化确认的、当前可用、无密码系统 Settings Unlock。
7. 点击前必须对实时帧重新 grounding/绑定；历史坐标不能直接作为执行坐标。绑定在 dialog/popup 上的元素先主动 capture 最新 observation，禁用 OCR/template 快捷命中，并确认同类 active overlay 仍存在、live surface bbox 与记录重叠且候选仍在其中；浮层消失后背景上的同名标签不能接管点击。tab-bar 吸附只对同一显式 `tab_bar` region 生效，落点必须仍在该 region bbox 内。
8. 每次实际 GUI 动作在交给 `env.step()` 前先向对应 `ActionEdge.attempts[]` 追加 `attempted`，再由执行/focus/effect/landing 更新同一记录；这样后端在已投递点击后抛异常时仍留下 `execution_error`。只有 committed、`landing_verified=True` 的成功 attempt 才令边可路由、提交 visited/region/memory，并把匹配 capability 晋升 verified。
9. Create/Add、填写、保存、打开条目是普通 frontier 动作，中间 Page/Variant 自然登记；遍历不构造“若无资源则创建”的 domain prerequisite 分支，也不调用默认 resolver。M13 仍在能力执行阶段保留独立 prerequisite runtime。
10. 点击导致目标 app 闪退时记录 `app_crash`；确认打开外部 app 时记录 `external_app`。失败、no-effect、blocked 和离场 attempt 均保留在动作边下，但不进入 routing view 或 verified capability。post-click frame 仍先登记、后验收；但若状态控件的源/落地语义 page、完整结构化 state facts、selected modes 与已知 off/on 值都证明未变化，且该落地节点是全新、无已提交拓扑/verified attempt/异常引用的 provisional state，引擎会把未提交 attempt 归一回源节点并原子回收该 provisional state。任何证据缺失、错页、未知值、已提交引用或清理不变量冲突都拒绝回收并保持 fail-closed。
11. 需要返回其他 frontier 时由 `VisualRouter` 在 `routing_graph` 上规划；无可靠路径时 hard reset 到根再路由。
12. 每个 Page@Variant 的整页或稳定 region 滚动范围必须持久化到 `scroll_ledger`，证明 static 或真实到达 bottom，并确认回到 canonical top；短 popup/menu 以 `classification=static, termination=static, steps=0` 明确闭合，而不是向失活背景列表发送 swipe。hit cap、off-app、error、unknown 或恢复失败均不算完整。resume/revisit 会补审缺失或失败的 scope，已完成 shared region 可复用。Android/touch 长图拼接把固定 status/navigation 带作为 sticky 下限，因此动态时钟、信号或 gesture pill 每帧变化也只在 composite 顶/底保留一次；分块感知再按 `y_map` 的源帧行过滤系统带，middle tile 不能把 seam 上的系统 UI 生成为应用元素。
13. 图与节点产物周期性原子保存，可由 `visual_resume.py` 恢复；Page/Variant、capability、ActionEdge attempts、region/异常/scroll 账本和 action counter 一并恢复。
14. `frontier_empty` 只表示调度 frontier 已耗尽，不单独等于遍历完成。CLI 总写 `completion.json`；只有 8 项证书检查全通过才是 `certified`。目标重绑失败、执行异常、uncertain、verification failed 等不能靠异常记录洗成完成；disabled/permission/risk/no-effect/external-app/crash 等明确策略终态只可闭合对应控件。对于同构 navigation group，只有一个真实 `verified_attempt` 代表可以覆盖其余参数化别名；代表自身的 abnormal/no-effect、selected/back 或 inventory 不能替兄弟导航项结案。

正式入口启动 `tools/live_status.py` 时会传入被监督的遍历 PID。监视台不以
“日志静默”猜测结束（单次 grounding 最长可静默 150 秒）；进程真正退出后读取
`graph.json`，输出节点/实测边/已提交动作、最新区块与导航覆盖、停止原因、页面示例，
并汇总离开应用/闪退、Router hard reset、隔离点击/边、VLM/grounding 失败和关键感知
失败。只有同目录 `completion.json` 为 `certified` 才显示“遍历已完成”；`frontier_empty`、预算或异常退出但证书未通过时均显示“遍历已停止”。

`preserve_initial_surface=True` 可把调用方预先打开的模态框直接作为根；默认冷启动仍会先清理干扰弹窗。

## 5. 数据契约

### 5.1 graph.json

当前顶层 `graph_schema_version=3`。NetworkX `nodes/edges` 保存执行节点与紧凑拓扑引用；持久动作真值是 `action_edges[].attempts[]`，页面聚合在 `pages`，在线能力聚合在 `capabilities`，滚动边界证据在 `scroll_ledger[]`。`routing_graph` 是只包含严格 verified landing 的派生视图。v3 不再持久化顶层 `transition_events`；同名属性只是从 nested attempts 生成的只读内存兼容视图。

节点至少包含：

- `state_id`, `state_type="visual"`, `app_name`, `page_id`, `variant_id`, `page_identity_version`
- `screenshot_path`, `visual_fingerprint`, `elements`
- `action_path_from_root`, `visit_count`, `unreachable`, `page_name`
- `variant_signature`, `observed_facts`, `visible_capabilities`

元素可包含 `enabled: true|false|null`、`requires_permission`、`blocked_reason`、`selected`、`region/region_id/region_bbox`、`surface_kind/surface_bbox_xywh/surface_scrollable` 与 `abnormal_reason/abnormal_detail`。surface geometry 只作本次观察和实时重绑的 sidecar 门禁，不进入 portable ActionEdge/capability recipe。旧图缺少 availability/surface 字段时按未知处理，不能由名称猜成显式授权或浮层证据。

`pages` 以稳定 `page_id` 为键，每页包含语义名、`variants` 和 capability 引用；variant 保存 `variant_id/state_ids/variant_signature/observed_facts/visible_capabilities`。`capabilities` 保存 page-level portable 能力及其 `available_when/evidence_variants/source_elements/action_edge_ids/target_pages/target_variants`。

每个 `action_edges[]` 至少包含：

- `action_edge_id`, `source/target`, `source_page_id/source_variant_id`, `target_page_id/target_variant_id`
- `action`：去除坐标/bbox/center 的动作类型、语义 selector 和非几何参数
- `element_id`, `element_label`, `semantic_description`, `region`
- `action_steps`, `action_sequence`, `transition_kind`
- `attempts[]`, `attempt_count`, `routing_verified`

每个 attempt 至少包含 `event_id/action_index/source/target/action`、`outcome/detail`、`landing_verified/target_page_name`、`committed/timestamp/evidence`。成功、失败、no-effect、permission gate、off-app 与 crash 都追加在对应语义动作边下；同一 source/target 的不同按钮或动作拥有不同 `action_edge_id`，不会被 `DiGraph` 覆盖。只有 committed、`landing_verified is True` 且非终态失败 outcome 的 attempt 可令边进入 `routing_graph`。

图顶层还保存 `app_name/action_counter/stop_reason/abnormal_buttons[]`。loader 兼容 NetworkX 的 `edges/links` 与 schema v1/v2；v2 顶层事件迁入 ActionEdge attempts，保存后写 v3 且不再输出 `transition_events`。旧图从未持久化或已被 DiGraph 覆盖的失败/重复语义动作不可恢复，迁移不能据此声称历史完整。

图顶层还保存 `abnormal_buttons[]`：`state_id/element_id/element_uid/element_name`、
`region/region_id`、`reason/detail/action`、首次/末次时间与出现次数。对应源元素写
`abnormal_reason/abnormal_detail` 和 `visited=true`，但 resume 明确不把它恢复为成功点击
账本；共享 region 通过 `(region_id, normalized-name)` 跳过同一异常按钮，无稳定 region
时退化为节点局部 key。异常按钮不产生目标边。

`scroll_ledger[]` 以 `scope_id` 标识 `state:<id>:page` 或稳定 `region:<rid>`，记录关联
`state_ids`、role、`classification=static|scrollable`、termination、bottom/top 证明、steps/max_steps
和 detail。它不保存截图文件名；完成结论由这些结构化边界证据派生。

动作验收前产生的 provisional node 不是独立历史事实。只有上述严格等价门满足时，
`StateGraph.remove_uncommitted_state()` 才允许移除它，同时清理 Page/Variant membership、
capability source、scroll scope 与 node index，并修复 Visual/Region registry；已写诊断图片可保留，
但不再出现在权威 `node_index.json` 或图中。通用 API 遇到同一 semantic edge 同时含 unresolved
历史 attempt 与 provisional-target attempt 时当前会零变更拒绝，不能乐观合并。

每个 traversal 输出目录另写只读派生的 `completion.json`（schema
`gui_rewalk.traversal_completion.v1`）。证书包含 `certified|incomplete`、8 项 checks、逐控件 outcome
与覆盖 Page/Variant、attempt、scroll、capability 的 SHA-256 evidence digest。证书的声明范围仅是
“当前感知、安全策略与环境 fixture 下所有已发现、可达功能面已闭合”，不能证明从未被感知的功能不存在。

### 5.2 node_artifacts

每个视觉节点的核心证据：

```text
node_artifacts/<state_id>/
  screenshot.png
  elements.json
  state_meta.json
  page_capabilities.json     # 可选离线归一/旧图补录
```

`state_meta.json` 同步保存 `page_id/variant_id/page_identity_version/variant_signature/observed_facts/visible_capabilities`。不存在 `a11y.xml`。截图、元素 geometry 与 fingerprint 是当前观察的感知/resume/质检 sidecar；便携动作和 capability 只引用语义 element/region selector，不依赖截图文件名或历史坐标。

### 5.3 capability/instruction

遍历登记每个视觉观察时即时生成 portable capability。稳定 id 由 `page_id + semantic_key` 得到；同一 page 的不同 variant 证据合并，并在 `available_when.variant_ids/observed_facts` 中表达条件。观察期状态只能是 `discovered`；真实动作+明确 target+`landing_verified=True` 才变为 `verified`，并补 `action_edge_ids/effects/target_pages/target_variants`。

下游 `FederatedCapabilityCatalog` 加载 node sidecar 时，以 `app_id::capability_id` 聚合。同一 id 只有在稳定 `page_id` 和 `semantic_key` 均一致时才合并 empty/has-data 等 variant 记录，并对 `evidence_variants/entry_variants/source_elements/action_edge_ids/target_*` 做确定性并集；任一证据为 verified 时结果不降级。variant-specific gate 保存在 `available_when.requires_by_variant`，只有所有 variant requirement 完全相同时才保留兼容 `requires`，否则置空以避免制造全局前置。page 或 semantic identity 冲突、或重复记录缺少稳定 `page_id` 时仍拒绝加载，不能仅凭 id 猜测同义。

Capability recipe 只允许动作类型、视觉语义 selector 和运行时参数槽。输入框用 TYPE+runtime text slot，下拉/combobox 用 CLICK+runtime option，同构列表通过 runtime visible group 参数化；没有语义终点的 slider/drag 不写历史坐标 recipe，并显式写 `execution_support=unsupported`、`unsupported_reason` 与 `availability_status=unsupported`，不能用空 recipe 假装可执行。当前可执行 atom 在旧 `name/region/param/elements/element_map/explain` 之外还包含：

- 身份/入口：`app_id`, `capability_id`, `entry_surfaces`
- 执行契约：`input_slots`, `requires`, `effects`, `success_predicate`, `observables`
- 动作/前置与恢复：`execution_recipe`, `setup_recipe`, `recovery`, `cleanup`
- 状态与成本：`availability_status`, `risk_level`, `action_steps`

`run_capability_synth.py` 是可选归一/旧图入口，不是遍历后的必经阶段；单截图输出默认 `discovered`，旧 artifact 缺状态按 `unknown`，不能凭截图升级 verified。`Capability.from_raw()` 继续兼容历史 `action_recipe/actions`。Instruction refs 记录 app、Page@Variant、能力身份、selector、参数、依赖与执行契约；M13 对 recipe 每一步重新 capture/ground/settle，不把语义多步压成旧坐标动作。

### 5.4 M13 collection

`CollectionWriter.write_visual_episode()` 写 `schema_version="m13.visual_collection.v1"`。episode `meta.json` 至少包含 apps、最终状态、成功标志、GUI 动作/cleanup/切 app 计数、完成/失败 refs 与最终 VLM verdict；`trajectory.json` 另含 capability refs、ref results、graph provenance 和 steps。每步保存 `kind/app_id/ref_id/action_steps/committed`、before/after 截图文件名、节点身份、action spec、实时 grounding、图来源与可选 verification/evidence；dynamic recipe grounding 另保留实际 primitive、逐步 grounding 和失败位置。该 schema 不包含旧 A11y 或 `reverse_*` 字段。

### 5.5 graph quality annotations

`run_graph_quality.py --annotated-dir <dir>` 另写 `gui_rewalk_graph_quality_annotations_v1` manifest，并为每个 ERROR/WARN 尽力生成一个稳定命名 PNG。节点 finding 使用单图（必要时带 peer），边 finding 使用 source/target 并排；未探索控件绿色、source element 黄色、region 青色、实际执行点洋红。manifest 对每个 finding 记录 `generated/skipped`、图片、节点/边、解释和 highlights；缺图/坏图只写 skip reason。输出路径做目录逃逸/symlink 防护，源 graph 与截图只读。

## 6. VLM 调用 workflow

遍历阶段把角色拆开，但通过 `visual_cache.py` 对同帧、同 role、同 prompt 复用结果：grounding、页面身份、落地验收和异常/焦点判定各自拥有更窄的输出契约。拆分没有隐式增加旧 A11y 调用；`GUIGenAgent` 现在只发送文本和截图。

在线 capability discovery 复用已经 grounded 的视觉元素，在节点登记时写 discovered 候选，不新增一个必经的遍历后 VLM 阶段。离线 `CapabilitySynthesizer` 仅用于可选归一/参数化或旧图补录，单截图默认 discovered。真实动作的 effect/landing gate 是晋升 verified 的唯一入口。

`VisualPrerequisiteAgent` 只服务 M13 前置执行：VLM 提供截图语义判断/候选 recipe，严格 schema、资源 binding、登录边界、实时 grounding 和 setup 后复查仍由运行时 fail-closed gate 控制。遍历 CLI 不构造该 resolver。M13 对每个 capability ref 和整条指令各做一次显式截图完成判定；缺少布尔 verdict、解析/transport 失败或未知页面均不能声称完成。

`GraphQualityAgent` 默认只运行确定性规则；`--use-vlm` 才加载 VLM 做节点/边语义裁判。低于 `min_vlm_confidence` 的结果只保留为证据，不能覆盖规则结论；`unsupported` 必须有可见缺失证据，否则降为 `unknown`。质检始终只读源图和截图，报告另写文件；可选 annotation exporter 只在派生副本上画证据。

## 7. M13 视觉采集框架

正式说明见 `design/modules/visual_collection.md`。当前实现遵循：

1. 从 capability-backed instruction 和视觉图开始，不接收旧 Scenario。
2. 每个 app 保持独立 `StateGraph` 与 adapter；跨 app 是显式 1-step boundary，不建立虚构的跨图边，也不合并节点 namespace。
3. 同一 app 内只在 schema v3 的 verified `routing_graph` 上按 edge `action_steps` 求最少 GUI 操作路径；capability 自身成本和 app switch 成本也进入调度。显式依赖与 `fixed_order` 优先于重排优化。
4. 导航/能力/前置动作都使用 `before screenshot → identify → live ground/relocate → execute → settle → identify/verify → commit`；capability `execution_recipe` 的每个 primitive 逐步重新 capture/ground/settle，偏航在预算内从实际落点重规划。
5. 前置条件可先绑定已有资源，或执行最短 setup recipe 后重规划；只清理本轮创建资源。`requires.kind=login`，或 capability name/execution recipe 明确含 sign-in/login 语义时，M13 在 grounding 前直接返回 `needs_user` 与 0 GUI 动作；即使 atom 漏标 login 也不自动登录。
6. 每个 capability ref 必须通过 VLM 可见成功谓词/效果判定，最终 instruction 还需独立完成判定；任何未知/失败都 fail-closed。
7. 采集轨迹只保存截图、视觉 grounding、图节点/边 provenance、动作和模型判断；不保存或请求 UI 树。
8. 当前 `EngineVisualAdapter` 统一桌面/移动视觉动作边界：实时 relocation 后支持 click/right-click/double-click/long-press、语义 drag，以及 type/press/hotkey/scroll/back；移动端另允许 home。drag 必须同时用 `source_selector/target_selector` 定位当前帧可见起终点，持久坐标会被剥离。桌面 back 归一为 `Alt+Left`，桌面方向 scroll 归一为 wheel `dy`。当前不声明自由轨迹、多指手势或不可见拖拽目标已覆盖。
9. `CollectionWriter` 是落盘组件，不是执行器；批量采集仍必须由单写者或可合并分片写 manifest。

## 8. 验证门槛

schema v3、Page/Variant 与 capability-driven traversal 的最小离线门槛：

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
python -B tools/test_traversal_completion_certificate.py
python -B tools/test_traversal_failure_ledger.py
python -B tools/test_live_status_summary.py
python -B tools/test_android_env_log_guard.py
python -B tools/test_architecture_boundaries.py
python -B tools/test_capability_atom_contract.py
python -B tools/test_prerequisite_runtime.py
python -B tools/test_visual_prerequisite_agent.py
python -m pytest -q tools/test_federated_capability_catalog.py tools/test_visual_collection_executor.py --basetemp _scratch/pytest_framework_contracts
python -m compileall -q gui_rewalk/src/core gui_rewalk/env
```

上述基础门槛在 2026-07-11 的已确认离线批次中通过：Router 为 7 passed，`PrerequisiteRuntime` 为 11 tests，`VisualPrerequisiteAgent` 为 12 tests，targeted compile 通过。2026-07-12 另重跑 M13 catalog/executor 合并批次为 22 passed（含同 Page empty/has-data sidecar 合并、blocked/available requirement 隔离与冲突拒绝），M13 CLI、capability atom contract 与相关 `py_compile` 通过。涉及真实遍历还必须检查 schema v3 可 load、Page/Variant 目录非空、ActionEdge attempts 与 verified routing 一致、node sidecar 完整、`stop_reason` 合理，并用调试台/图查看器核对落地和能力晋升。

2026-07-12 完成证书批次另运行 `test_traversal_completion_certificate.py`（happy path、8 类 fail-closed gate、CLI 原子写入）、`test_traversal_failure_ledger.py`（2 项）、`test_live_status_summary.py`、`test_graph_quality_agent.py`、`test_online_capability_discovery.py`、`test_graph_event_ledger.py`、`test_stateful_function_surfaces.py`（9 项）、`test_resume_from_graph.py`、`test_functional_surface_identity.py`、`test_capability_driven_frontier.py`、`test_explorer_done_override.py`、`test_android_env_log_guard.py`（2 项）与 `test_architecture_boundaries.py`，均通过；相关 `py_compile` 与 traversal CLI `--help` 通过。以上仍是离线/纯内存验证，不替代 Settings live 认证。

**本次没有启动 VM、没有连接 Android emulator、没有调用真实 VLM。Clock/Alarm 的 empty → Create → Editor → Save → has_alarm → Detail 尚未 live 验收；离线 stub、旧 schema v2 Settings 产物或 M13 adapter 测试都不能替代该闭环。**

## 9. 已知风险

| 优先级 | 现状 |
|---|---|
| P1 | `visual_engine.py` 仍过大，滚动、frontier 和动作事务需要按稳定边界继续拆分 |
| P1 | schema v3 Page/Variant、在线 discovered→verified、ActionEdge attempts 和 capability-driven frontier 目前只完成离线/纯内存验证；Clock empty→detail、桌面 VMware、Android emulator 与真实 VLM 均未闭环 |
| P1 | 双端 Settings 尚未取得 live `certified`：桌面首轮真实运行因 Bluetooth 状态控件闪退恢复留下 provisional roots 并以 `state_restore_failed` 结束；修复后必须全新复跑。移动旧 bundle 的运行结果也不能替代新代码认证。 |
| P1 | 独立遍历 fresh/resume/off-app 的 data-preserving restart 尚未用普通 Create/Add 资源做专项 live 验证；需要隔离 empty 状态时必须显式 `--clean_start`，且 VMware provider reset 仍会回滚 VM snapshot |
| P1 | M13 虽已离线兼容 schema v3 verified routing，仍依赖图中存在正确、可重放的 app 内路径和 portable capability grounding；图缺 verified edge/错 page identity 会 fail-closed，不能由 executor 猜测补路 |
| P1 | 当前统一动作边界已有可见 source/target 的语义 drag，但不含自由轨迹、多指手势、不可见拖拽目标及所有应用专属复合输入；VS Code 与复杂移动应用仍需 live 验收这些动作缺口 |
| P1 | 工作树包含大量未提交研究与运行改动，跨机器复现仍依赖后续整理提交 |
| P2 | schema v1/v2 可迁移到 v3，但旧图从未保存或被 DiGraph 覆盖的失败/no-effect/off-app/同节点对多动作不可恢复；GraphQuality 会把这种历史标为不完整 |
| P2 | page canonicalization、variant facts、函数集 Jaccard、selected navigation 与 permission VLM 字段尚未在首批五类应用上做统计校准；低置信度应保留独立执行状态或 unknown/conditional，不能强行合并/晋升 |
| P2 | 在线 discovered capability 来自可见控件，仍可能有语义命名、参数化或同义合并误差；只有 verified action evidence 可进入路由，离线 synthesizer 不能补业务验证 |
| P2 | GraphQuality 能发现当前证据内的错误/条件/阻塞，但单靠已采图不能证明应用中“从未被发现”的功能不存在；`unsupported` 需要额外可见证据 |
| P2 | AndroidWorld 构造仍显式传 `install_a11y_forwarding_app=False`，这是阻止上游安装的安全开关，不是 observation 数据通道 |
| P2 | `popup_menu` active-surface 识别和浮层存续重绑已有合成/纯内存回归，但尚未在 Android Notifications 排序 popup 上重新 live 验收；模型漏报 surface 时仍会 fail-closed 或留下未完成证书，不能据离线测试宣称移动 Settings 已修复 |

## 10. 修改记录规则

每次改变框架行为时必须同时：

1. 更新本文“当前现状”对应章节。
2. 更新相关模块文档。
3. 在下方追加 changelog，写明行为、schema/CLI、迁移影响、文件、验证命令和结果。
4. 不得把仅有静态检查写成真机/VLM 已验证。

## 11. 变更日志

### 2026-07-12 / working-tree — Android 临时 popup/menu active-surface 门禁

- Behavior：grounding 顶层新增可选 `surface_kind=page|dialog|popup_menu`、`active_surface` 与 `surface_scrollable`；应用内 dropdown、overflow/context menu 和选项 popup 与功能对话框一样停用背景。active elements 写 `surface_kind/surface_bbox_xywh/surface_scrollable` sidecar，至少 80% bbox 必须位于 active overlay。
- Scroll/click：touch 上短且非 scrollable 的 popup/menu 不再执行 3–6 次整页 swipe/长图拼接，而是写 `static/static/steps=0/top_restored=true` scroll evidence。overlay-bound 控件点击前主动 capture 最新 observation 并强制重新 grounding，要求同类浮层仍活动、surface bbox 与记录至少 60% 小框重叠、live 候选仍在该 bbox 内；浮层消失后页面上的同名排序标签或背景列表行不能被 OCR/template 快捷路径点击。
- Compatibility：不提升 `graph_schema_version`；三个 surface 字段是可选元素 sidecar，旧图可 load。缺少绑定的旧元素不会凭历史几何自动升级，需 fresh/revisit grounding 才获得浮层门禁；portable edge/capability 仍不保存坐标。
- Files：`visual_perception.py`、`visual_engine.py`、`tools/test_popup_surface_guard.py`、`design/modules/visual_traversal.md`、`design/modules/android_support.md` 与本文。
- Verification（本机离线/合成，不是 emulator/VLM live）：`python -B tools/test_popup_surface_guard.py` PASS（structured popup 提升为 active overlay、背景 bbox 过滤、0 swipe/static ledger、同浮层 live rebind、浮层消失/换位拒点）；`test_modal_surface_bbox_filter.py`、`test_graph_quality_guards.py`、`test_scroll_waste.py`、`test_visual_cache.py`、`test_modal_candidate_policy.py`、`test_visual_run_state_machine.py`、`test_architecture_boundaries.py` 均 PASS；targeted `py_compile` PASS。未操作 emulator，尚未重跑 Notifications `Most frequent` live landing。

### 2026-07-12 / working-tree — Android 长图系统栏去重与 tiled provenance 过滤

- Behavior：Android/touch stitch 不再只靠首/尾帧像素相等推断 sticky 边界。Engine 把与感知层一致的固定 status/navigation 像素带传入 `stitch_frames()` 作为最小 sticky 高度；推断仍可从系统带内侧继续扩展到真实 app toolbar。动态时钟/信号/电池/gesture pill 因此不会让 sticky 检测归零，composite 仅保留首帧顶部系统带和末帧底部系统带。
- Tiled grounding：`StitchResult` 单独保存 `system_top_h/system_bot_h`，不把 app sticky chrome 误当系统 UI。`_perceive_tiled()` 在 chunk-local 坐标抬回 composite 后，使用 `y_map -> source in-frame y` 二次拒绝系统带元素；因此即使残留系统栏出现在 middle tile 内部 seam，也不会进入节点元素/能力/frontier。短 composite 同样做 provenance 过滤。
- Compatibility：`stitch_frames()` 的新参数默认为 0，现有通用/桌面调用保持像素推断行为；新字段只存在运行时 `StitchResult`，不改 `graph.json` schema。
- Files：`visual_stitch.py`、`visual_engine.py`、`tools/test_visual_stitch.py`、`tools/test_stitch_node_integration.py`、`design/modules/visual_traversal.md`、`design/modules/android_support.md`、`design/modules/scroll_scheme.md` 与本文。
- Verification（本机离线/合成，不是 emulator/VLM live）：`python -B tools/test_visual_stitch.py` PASS（旧拼接、tiny-overlap offset、6 帧动态 Android 系统栏只保留一份、middle tile provenance 过滤且 app 元素保留）；`python -B tools/test_stitch_node_integration.py` PASS（短 composite 的 arrival+single composite naming，以及 5376px tall composite 的 2-tile merge/坐标回映）；`python -B tools/test_system_ui_band.py` ALL PASS；`python -B tools/test_architecture_boundaries.py` PASS；相关 `py_compile` PASS。本条未启动 Android emulator，未调用真实 VLM，不宣称 live Settings 已认证。

### 2026-07-12 / working-tree — navigation 同构组证书收紧

- Behavior：完成证书仍允许白名单 abnormal/no-effect 退休发生该结果的具体控件，但 navigation group 的参数化 alias 现在只接受具有真实 `verified_attempt` 的代表。异常、无效果、selected/back 或 inventory 代表均不能为未执行的同组导航行背书；混合 category 的误分组也在 alias 侧再次 fail-closed 检查。
- Files：`gui_rewalk/src/core/graph/traversal_completion.py`、`tools/test_traversal_completion_certificate.py`、`design/modules/state_graph.md`、`design/modules/visual_traversal.md` 与本文。
- Verification（本机离线/纯内存）：`python -B tools/test_traversal_completion_certificate.py` 通过，覆盖 verified 代表正常参数化，以及 `external_app`/`no_effect` 代表只能退休自身、导航 alias 保持 unresolved。未启动桌面 VM、Android emulator 或真实 VLM，不是 Settings live 认证。

### 2026-07-12 / working-tree — 状态控件无效果/闪退恢复的 provisional node 回收

- Behavior：post-click/relaunch 仍先登记真实落地观察；仅当结构化 before/after 都是已知 off/on 且相同、semantic `page_id` 相同、完整 `observed_facts.states` 与 selected modes 相同、节点为全新且不存在 committed topology、verified attempt 或 abnormal source 时，才把 attempt target 归一回源并删除 provisional execution node。错页、未知值、真实不一致落地与 restore failure 均保留并 fail-closed。
- Cleanup surface：`StateGraph` 清 Page/Variant、capability source、scroll membership 与未提交引用；`VisualStateRegistry` 清正反向 identity 索引；`RegionRegistry` 清 `seen_on`，避免 alias 误触 shared 阈值；Engine 清 `_state_data`、BFS、失败/隔离索引；`ArtifactWriter` 从 `node_index.json` 移除该节点但保留诊断文件。
- Live evidence：桌面 GNOME Settings 首轮真实运行得到 4 nodes、1 条 verified topology edge、4 次 attempts，最终 `state_restore_failed`，completion 未通过 frontier/scroll/control/reachability；Bluetooth 的 no-effect jitter 与 crash-relaunch recovery 在首轮图上均通过新等价谓词。该结果是失败诊断，不是完成认证；修复后的 VM/VLM 全图复跑尚未在本条记录时结束。
- Files：`visual_engine.py`、`visual_state.py`、`region_registry.py`、`artifacts.py`、`state_graph.py`、对应 state-machine/graph/identity/region/artifact tests 与本模块文档。
- Verification（本机离线/纯内存，不是 VM/VLM）：`python -B tools/test_graph_event_ledger.py`、`test_visual_run_state_machine.py`、`test_functional_surface_identity.py`、`test_region_click_ledger.py`、`test_architecture_boundaries.py`、`test_traversal_completion_certificate.py`、`test_scroll_waste.py`、`test_visual_stitch.py` 均 PASS；targeted `py_compile` 与 `git diff --check` 通过。真实桌面/Android completion certificate 仍待后续 live 结果。

### 2026-07-12 / working-tree — 遍历完成证书、滚动证据与 Settings 双端 runner

- Completion evidence：schema v3 新增 `scroll_ledger[]`，移动整页和桌面稳定 region 持久记录 static/scrollable、termination、bottom、top restore 与步数；resume/revisit 会补审缺失/失败 scope，完整 shared region 可复用。新增纯函数 `evaluate_traversal_completion()`，以 8 项检查从原始账本生成 `certified|incomplete`，证书限定为当前 fixture/感知/安全策略下已发现可达功能面，不宣称不可见功能不存在。
- Completion consumers：traversal CLI 每轮原子写 `completion.json`，`--require_complete` 不再接受单独的 `frontier_empty`；GraphQuality 报告嵌入同一证书，`tools/live_status.py` 只有证书通过才显示完成。桌面/移动 Settings runner 默认预算提高到 300 states / 1200 actions，移动单 app timeout 为 14400 秒，并正确传播 boot/timeout/认证失败。
- Action audit：CLICK 在调用 `env.step()` 前创建 attempt；后端异常更新为 `execution_error`，不会丢失可能已投递的真实操作。重绑失败两次会写节点局部 abnormal outcome 但不进入共享成功覆盖；证书只接受 disabled/permission/risk/no-effect/external-app/crash 等明确终态，target-rebind/action-execution/uncertain/verification-failed 仍阻止认证。状态控件只有结构化 off↔on 变化才打开 mutation，错页或视觉变化不再误报 mutation。
- Portable capability：文本框写 TYPE+runtime text slot，下拉/combobox 写 CLICK+runtime option，普通按钮写语义 CLICK；单控件观察无法确定语义终点的 slider/drag 显式标记 unsupported 并不写历史坐标 recipe。
- Security：Android 第三方 loader 调用期间临时把 absl 日志提高到 WARNING 并在 `finally` 恢复，防止其 INFO 日志输出整个进程环境；历史日志若曾暴露凭据仍需轮换凭据并限制/清理日志。
- Files：`state_graph.py`、`traversal_completion.py`、`visual_engine.py`、`capability_discovery.py`、`android_gui_gen_env.py`、`run_visual_traversal.py`、`graph_quality_agent.py`、`live_status.py`、两个 Settings runner、对应离线测试和模块文档。
- Verification：本机离线通过 `test_traversal_completion_certificate.py`、`test_traversal_failure_ledger.py`、`test_graph_event_ledger.py`、`test_online_capability_discovery.py`、`test_stateful_function_surfaces.py`、`test_resume_from_graph.py`、`test_functional_surface_identity.py`、`test_graph_quality_agent.py`、`test_live_status_summary.py`、`test_capability_driven_frontier.py`、`test_explorer_done_override.py`、`test_android_env_log_guard.py` 与 `test_architecture_boundaries.py`；相关 `py_compile`、CLI `--help`、PowerShell parser 和 `bash -n` 通过。此条先记录离线验证；桌面 VMware 与独立 Android emulator 的 live 结果须在运行结束后另补，不能提前宣称认证通过。

### 2026-07-12 / working-tree — 联邦目录合并 Page@Variant 能力 sidecar

- Behavior：`FederatedCapabilityCatalog` 不再把同一 app 内重复的 page-scoped `capability_id` 一律视为错误；仅当稳定 `page_id` 与 capability `semantic_key` 同时一致时，将 empty/has-data 等 Page@Variant sidecar 确定性合并为一个 atom。variant、source element、action edge、target 与 source path evidence 做排序去重并集，verified evidence 永不被 discovered 记录降级。variant-specific `requires_by_variant` 保留各自 gate；只有全部 variant requirement 完全相同才保留兼容全局 `requires`，blocked+available 并存时置空。跨 page、semantic collision 或缺少稳定 page identity 的重复记录继续 fail-closed。
- Contract：`FederatedCapabilityAtom` 新增 `page_id/semantic_key/source_paths/evidence_variants/entry_variants/source_elements/action_edge_ids/target_pages/target_variants/available_when`，保留单个 representative `node_id/target_node/source_path` 供现有 M13 ref 兼容；状态/动作证据更丰富的 verified variant 被确定性选为 representative，不合并任何 app 状态图。
- Files：`gui_rewalk/src/core/scenario/federated_capability_catalog.py`、`tools/test_federated_capability_catalog.py`、`design/modules/crossapp_composition_design.md` 与本文。
- Verification：本机离线运行 `python -m pytest -q tools/test_federated_capability_catalog.py tools/test_visual_collection_executor.py --basetemp _scratch/pytest_catalog_variant_executor` 为 22 passed；`python -B tools/test_run_visual_collection_cli.py` 与 `python -B tools/test_capability_atom_contract.py` 通过；相关 `py_compile` 通过。未启动 VM/emulator，未调用真实 VLM。

### 2026-07-11 / working-tree — 能力发现驱动遍历、Page/Variant 与 schema v3

- Page/Variant identity：`state_id` 保持 Router 的具体执行节点；新增稳定 `page_id` 聚合同一语义页面，`variant_id` 编码截图可观察的功能条件。Bluetooth off/on 与 Alarm empty/has_alarm 仍拆执行节点但归入同一 page；不同闹钟时间等实例数据不拆详情 variant。
- Online capability：节点登记时由 grounded elements 直接生成 portable `discovered` 能力，按 `page_id+semantic_key` 合并并记录 `available_when`。只有真实动作、明确 target、committed 且 `landing_verified=True` 才补 action edge/effect/target provenance 并晋升 `verified`。截图/geometry 只留 sidecar，recipe 仅保留语义 selector 和运行时参数。
- Graph schema：`graph.json` 升为 `graph_schema_version=3`，新增 `pages/capabilities/action_edges[]`；每条 ActionEdge 自带 append-only `attempts[]`，不同语义动作不再被同一 source→target 的 DiGraph 属性覆盖。顶层 `transition_events` 不再持久化，只保留只读内存兼容视图；v1/v2 可迁移，保存后写 v3。`routing_graph` 只含至少一次 verified landing 的边。
- Capability-driven frontier：遍历 CLI 移除 `--no_discovery_prerequisites` 与默认 resolver；Create/Add/Save/Open 走普通 coverage frontier，中间 Page/Variant 自然登记。Explorer `done` 只是排序意见，不能把账本中的未执行候选标为 visited。M13 的 `PrerequisiteRuntime/VisualPrerequisiteAgent` 保留且继续只清理其拥有的 setup 资源。
- Offline synthesis/quality：`run_capability_synth.py` 降为可选归一/旧图补录，单截图默认 discovered；GraphQuality 新增 Page/Variant、ActionEdge attempts、verified routing、verified capability provenance 与 v3 重复顶层 ledger 检查。
- Verification：本机离线运行 `test_graph_event_ledger.py`、`test_online_capability_discovery.py`、`test_functional_surface_identity.py`、`test_capability_driven_frontier.py`、`test_discovery_seed_runtime.py`、`test_visual_run_state_machine.py`、`test_resume_from_graph.py`、`test_graph_quality_agent.py`、`test_architecture_boundaries.py`、`test_capability_atom_contract.py`，均通过；`pytest tools/test_visual_router.py` 为 7 passed；`test_federated_capability_catalog.py + test_visual_collection_executor.py` 为 18 passed；`test_prerequisite_runtime.py` 为 11 tests，`test_visual_prerequisite_agent.py` 为 12 tests；targeted `compileall` 通过。未启动 VM/emulator，未调用真实 VLM，Clock/Alarm empty→detail 尚未 live 验收。

### 2026-07-11 / working-tree — 功能表面图、前置运行时、图质检与 M13 采集主链

- Functional identity：`VisualStateRegistry` 不再把相同 region-set 无条件合并；相同布局下比较 selected navigation token、页面名辅助证据与可用函数集。蓝牙开/关、空/已有闹钟、同列表选中不同应用等功能面可分裂，纯数据值仍合并。模态元素改为整框 active-surface containment；tab-bar 目标只在同一显式 region 内吸附。
- Availability/safety：`VisualElement` 新增 `enabled/requires_permission/blocked_reason`。明确 disabled、应用登录和未知授权 gate fail-closed 进入异常账本；仅结构化确认的无密码系统 Settings Unlock 可自动探索。`external_app` 与 `app_crash` 均成为一次性终态，不污染目标 app 图边或成功覆盖。
- Event schema：`graph.json` 升为 `graph_schema_version=2`，新增 append-only `transition_events`；DiGraph edge 用 `action_indices/transition_count` 回指同一节点对的所有成功事件，并可保存 `action_steps/action_sequence/transition_kind`。旧图可 load，但只重建幸存成功事件。
- Prerequisites：新增 `PrerequisiteRuntime` 与 `VisualPrerequisiteAgent`，统一 resource/state/authorization/login；优先绑定已有资源，否则选择 GUI 成本最低的可行 recipe。资源 recipe 无 cleanup 时拒绝创建；只跟踪并反向幂等清理本轮创建资源；应用登录及任何登录语义 setup 都要求用户。Engine 新增 seed resolver 注入点与 setup/cleanup 事件；独立遍历默认构造 resolver（`--no_discovery_prerequisites` 可关闭），M13 入口共享同一个 ownership runtime。fresh/resume/off-app 默认使用 data-preserving restart，避免删除已有或刚创建的 fixture；历史清状态行为改为显式 `--clean_start`。
- Capability contract：capability atom 新增 app/稳定 id/entry、inputs、requires/effects/success predicate/observables、execution/setup/recovery/cleanup recipes、availability/risk/action cost；旧 artifact 保持可读。Instruction refs 带 app/图/执行契约与依赖。
- Quality：新增只读 `GraphQualityAgent` 和 `gui_rewalk/run_graph_quality.py`。规则覆盖截图/页面/函数覆盖状态、重复/过合并、边语义/落地/模态/retarget、权限与 action ledger，并核对 control 的 visited flag 是否有 edge/event/terminal outcome 对应；旧图只有字符串启发式的 permission/crash 只给 possible/WARN，避免伪 ERROR。可选 VLM 只在足够置信度时补语义判断，报告不覆盖源图。新增 `graph_quality_annotations.py` 与 `--annotated-dir`：ERROR/WARN 生成节点或 source/target 并排证据 PNG，manifest 逐 finding 记录生成/跳过，且验证源 graph/截图 hash 不变。
- Cross-app/M13：新增 `FederatedCapabilityCatalog`，只联合 app-qualified atom，不合并状态图；新增 `VisualCollectionExecutor`、`EngineVisualAdapter` 与 `gui_rewalk/run_visual_collection.py`。执行器在每个 app 图内按 GUI action steps 求最短路，显式记录 app switch，支持偏航重规划、前置处理、逐 ref/最终 VLM gate 和 cleanup。`execution_recipe` 从 atom 贯穿 ref/catalog，并在实时帧逐步动态 grounding；中途失败保留已执行 primitive 的未提交动作证据。动作包括安全语义 DRAG：只接受当前帧可见的 source/target selector，历史 geometry 被剥离。ref 明示 login 或 name/recipe 带登录语义时，执行器在任何 GUI 动作前返回 `needs_user`。`CollectionWriter.write_visual_episode()` 输出 `m13.visual_collection.v1` 截图轨迹。
- Verification：2026-07-11 本机依次运行 `test_graph_event_ledger.py`、`test_functional_surface_identity.py`、`test_visual_permission_gating.py`、`test_modal_surface_bbox_filter.py`、`test_tabbar_targeting_guard.py`、`test_external_app_terminal.py`、`test_discovery_seed_runtime.py`、`test_app_lifecycle_preserve.py`、`test_capability_atom_contract.py`、`test_prerequisite_runtime.py`（11 tests）、`test_visual_prerequisite_agent.py`（12 tests）、`test_graph_quality_agent.py`、`test_run_graph_quality_cli.py`、`test_graph_quality_annotations.py`、`test_live_visual_collection.py`、`test_visual_collection_writer.py`、`test_run_visual_collection_cli.py`，均以脚本离线通过；`test_federated_capability_catalog.py + test_visual_collection_executor.py` 用 pytest 合并批次为 18 passed。核心 architecture/run-state/router/resume/graph guards/VLM timeout、三个 CLI `--help` 与 active `compileall` 亦通过。未启动 VM/emulator，未调用真实 VLM，未做首批应用 live rollout。

### 2026-07-10 / local deployment entry

- Entry point: 新增 `run_local_visual.ps1`，通过仓库相对路径定位 OSWorld、OmniParser 权重和 VMware `.vmx`；不再包含本机绝对路径或内嵌 API key。
- Distribution: 新增 `DEPLOY_LOCAL.md`，明确代码由 Git 分发，VM 与模型权重由独立制品分发；不把实验产物、凭据或大二进制文件加入仓库。
- Verification: PowerShell AST 语法检查、`run_visual_traversal.py --help`、architecture boundaries、visual run-state、visual router、resume、graph quality guards、VLM timeout、`compileall` 和 `git diff --check` 均通过；未进行 VM/VLM 运行时验证。

### 2026-07-10 / working-tree — 点击导致应用闪退时记录并跳过

- Trigger: Settings 实机续跑中 `Sound` 经每次实时重绑后仍使目标窗口消失，Focus Guard 重启后候选未退休，形成反复 grounding/点击/重启循环。用户随后手动关闭 VM；修复后未再次启动 VM。
- Classification: 复用现有 app-focus VLM 返回新增 `kind`，区分 `target_missing/crash_dialog`、`external_app/system_overlay/unknown`；兼容模型漏字段时从 reason 归一。完整 `(on_app, kind, reason)` 进入同帧 cache，不增加 VLM 调用。
- Transaction: 仅 `target_missing/crash_dialog` 在 relaunch 路径记录 `app_crash`；源元素退休，图顶层写 `abnormal_buttons`，不写语义边、不标成功 region/memory。共享区块在本轮和 resume 后均按 `region_id+name` 跳过，节点局部页面按 `state_id+uid/name` 跳过。
- Observability: live monitor 实时显示 `[异常按钮]`，结束摘要列出异常按钮名称与原因。
- Schema/migration: 新图可含顶层 `abnormal_buttons`，元素可含 `abnormal_reason/abnormal_detail`；旧图缺字段按空账本加载。根据两轮日志中 21 次 Sound→桌面证据，当前 14 节点 Settings 图已回填 `Sound/app_crash/r1`；纯内存真实图 resume 确认 Sound 不进入候选且没有被误计为 region 成功点击。
- Verification: `test_visual_cache.py`、`test_resume_from_graph.py`、`test_visual_run_state_machine.py`、`test_live_status_summary.py`、architecture boundaries、graph quality guards、candidate breakdown、Explorer done、click-effect、`py_compile` 均通过。只验证离线事务与持久化；未宣称修复后真机闭环。

### 2026-07-10 / working-tree — 调试台进程结束摘要

- Observability: `run_visual_traversal.py` 启动 live monitor 时显式传入当前遍历 PID；监视台等待进程真实退出，不使用日志静默超时。
- Final report: 结束时从 `graph.json` 读取节点、边、动作和页面名，并结合最新进度日志报告区块/导航覆盖、停止原因及闪退、hard reset、隔离、VLM/grounding、感知异常计数。`frontier_empty` 与未完成停止使用不同标题。
- Compatibility: 手工运行 `python tools/live_status.py <log>` 仍可用；无 `--pid` 时只有日志明确出现环境关闭信号才退出。已经启动的旧监视台进程不会热加载本次代码，下次启动自动生效。
- Verification: `C:\Users\Admin\miniconda3\envs\guiwalk\python.exe -B tools\test_live_status_summary.py` 通过；`py_compile` 与相关 `git diff --check` 通过。本项为离线/日志级验证，未等待当前真机遍历结束验证新窗口输出。

### 2026-07-10 / working-tree — 退役 A11y 与旧采集运行时

- Behavior: 环境 observation 改为截图/terminal；VLM agent 收敛为 screenshot-only `predict_mm`；StateGraph 收敛为纯视觉持久化并修复 `stop_reason` load。
- Removed: 14k A11y traversal、app_filter/completion/memory/logger/scroll 等旧图模块，ScenarioExecutor 与 atom/chain/generator/supplement 等旧 scenario 模块，random walker/reverse inference，旧 prompts、A11y converter/诊断脚本、旧入口和失效 launcher。
- Retained: visual traversal/router/resume/state、app lifecycle、visual StateGraph、capability synthesis/instruction schema、CollectionWriter、TrajectoryVerifier。
- Collection migration: 旧采集入口不再可用；后续按第 7 节重写 screenshot-only executor。
- Size: 当前 working diff 中 106 个 tracked 文件被删除，合计约 44,742 行；最大删除项是 14,359 行旧 traversal 和 3,403 行旧 executor。
- Verification: 19 个有效离线回归脚本通过，`tools/test_visual_router.py` 为 6 passed；视觉/能力入口 `--help`、active `compileall`、静态退休符号检索和 `git diff --check` 通过。两个 live modal 脚本的旧 env 参数已迁移，但本轮不重跑 VM/VLM，因此不计为真机验证。

### 2026-07-10 / working-tree — Settings 新图短程复测入口

- Security/entry: `run_visual_setting.ps1` 删除源码内嵌 API 值，只接受环境注入的 `DASHSCOPE_API_KEY`，缺失时立即报错。
- Experiment: 新图使用独立 result root、冷启动 Settings、VLM grounding、region dedup、导航落地验收和 live monitor；先以小预算发现结构性问题，再决定是否扩大。
- First-run finding/fix: Background 页 grounding 连续超时暴露统一 75 秒 timeout 对大结构化输出过短，以及 perception retry × transport retry 的放大。现在 grounding 使用单次 150 秒 role timeout（可由 `GUIWALK_GROUNDING_TIMEOUT` 配置），不再嵌套重试；其它 VLM role 仍使用 75 秒与原 retry policy。
- Graph safety: grounding 为空不再注册 `0 elements / EMPTY region_set` 节点。`_register()` 抛出 `PerceptionUnavailable`，主循环保存最后好图、设置 `stop_reason=perception_unavailable` 并保留未 commit 候选供 resume 重试。
- Artifact fix: `state_meta.json` 与 `node_index.json` 新增真实 `page_name`；离线 capability synthesis 不再仅依赖自身推断页面名。
- Observability: startup dismisser 在正常页面返回 `done` 时记录“normal frame confirmed”，不再误写“interruption flagged”。
- Verification: architecture、visual cache、VLM role timeout、modal candidate、visual run-state transaction（含空感知不污染图）、compileall 与 diff check 通过。前两轮真机稳定复现 Background 超过 75 秒；第二轮还定位出空节点污染，修复后等待第三轮验证。
- Third-run result: 单次 150 秒 grounding 下，Background 在约 75.6 秒成功返回（38 elements），证明旧 75 秒阈值会在响应即将完成时误杀。2 动作探针产出 Network/Bluetooth/Background 3 节点、2 条 `transitioned_consistent + landing_verified` 边，graph lint 0 error；`stop_reason=max_actions` 符合探针预算。
- Cost evidence: 17 logical calls / 17 transport attempts / 6 cache hits / 256.0s model latency。grounding 3 calls 占 201.5s（约 79%）和 7,396/8,483 completion tokens；正常吞吐瓶颈是整屏 grounding，不是普通 semantic role 或 retry。

### 2026-07-10 / working-tree — 视觉遍历质量与认知面收敛

- 所有点击改为实时重绑，导航效果/落地验收失败不提交图状态。
- 引入 selected tab 身份、modal 初始表面保留、Router 唯一回退路径、原子 resume、VLM role cache。
- 删除退休 `visual_backtrack.py` 及只覆盖旧回退实现的测试。
