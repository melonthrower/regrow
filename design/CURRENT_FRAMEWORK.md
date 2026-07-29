# GUI-ReWalk 当前框架索引

最后更新：2026-07-28

本文只保存跨模块的当前真值和文档入口，不保存逐次实验历史。修改代码时先读本文，
然后只读“模块文档地图”中与改动相关的文档。历史证据位于 `design/changelog/`；除非
需要追溯旧决策或回归原因，否则不要求读取。

## 1. 当前主链

GUI-ReWalk 当前使用截图/VLM 主导的视觉路径：

```text
环境截图
  -> 当前 App / active surface 检查
  -> IdentityResolver: KNOWN | SAME_PAGE_VARIANT | NEW | UNRESOLVED
  -> KNOWN 复用账本 / SAME_PAGE_VARIANT 与 NEW 登记并映射 Region 目录
  -> 单 Region 定位与按需控件清单
  -> 框架去重后的 source-local frontier -> VLM Explorer 选择平台动作
  -> 实时目标重绑定与动作执行
  -> 实际落地页面识别与 ActionEdge attempt
  -> verified routing graph / Router 恢复
  -> completion.json 完成证书
  -> 可选 capability synthesis 与 M13 visual collection
```

旧 A11y 图遍历、随机游走、ScenarioExecutor 和旧 scenario/atom/chain 运行主链已经退役。
环境 observation 以截图为主，动作仍由桌面输入或 ADB 执行。

### 1.1 身份优先与 Region 按需观察

- 每张由点击、Router hop、Back、recovery 或 relaunch 产生的新截图，先经过唯一的
  `IdentityResolver`。结果为 `KNOWN(state_id)`、`SAME_PAGE_VARIANT(state_id)`、
  `NEW` 或 `UNRESOLVED`。`SAME_PAGE_VARIANT` 表示页面身份不变，但持久数据实例、
  功能区块或可操作结构确实发生变化；它创建新的可执行 State，并继承来源 `page_id`。
  规范化像素严格相同且唯一时直接命中；否则先比较 source-local 图邻居，再扩展到全部
  已登记 State，并且最终判断只比较两张完整截图。
- 页面身份发生在整页语义观察之前。身份阶段不再为了生成文字 shortlist 调用
  `semantic_inventory`；模型调用失败、返回结构无效或候选截图缺失属于
  `UNRESOLVED`，不能降级成 `NEW`。
- `KNOWN` 直接复用该 State 已持久化的 Region/控件账本，并把本次截图保留给
  Observer、Grounder 和后续 Region-local 工作；普通重访不再重做整页控件清单。
- `NEW` 默认只运行 Page map，按预计共同呈现的内容划分当前操作界面的 Region，并登记
  Region 名称、可见内容范围和呈现关系，不枚举按钮或输出坐标。Page map 返回多个候选
  Region 时，同一完整截图会追加一次轻量 active-region filter，按共享的“最前方、实际接收
  下一步操作”定义只保留当前操作界面的 Region；单候选结果不追加该调用。筛选回复无效时
  本轮 Page map 失败关闭并进入既有有界重试，不登记未确认分区。调度器一次选择一个仍待观察的 Region，先在完整截图中定位
  该 Region，再用“完整截图上下文 + Region crop”只发现该区控件；该区控件先交给
  Explorer 处理，耗尽后才进入下一个 Region。
- 只有 `same_page_variant` 的新 State 才会将 Page map 与 Page 身份阶段确认过的候选
  稳定 Region 目录做集合映射，允许一对一、一对多、多对一和多对多。若 source-local
  候选与全局候选都被 Page VLM 判为同页变体，Region VLM 分别比较这些候选，框架采用
  unresolved 最少且持久对应最多的映射；不按 Region 名称、role 或布局猜参照。映射调用
  接收动作前后完整截图和触发动作；映射后的稳定 Region 被复用，真正新增、消失和无法确认
  的 Region 分开保存。
  `different_page` 的 Region 身份按 Page 隔离，当前目录全部登记为新 Region，不跨 Page
  继承区块或元素。若同页新变体由真实动作产生，新增 Region 还会绑定到该
  `ActionEdge attempt`，供 capability 与 M13 recipe 以运行时结果引用。
- Region 定位/清单最多尝试三次。持续失败的 Region 保存为 `unresolved`，框架继续探索
  其他 Region 和其他 State，但最终必须以 `region_observation_unresolved` 停止，不能写成
  `frontier_empty`。完成证书也会拒绝任何 `region_lazy` 节点中的未完成 Region。
- `GUIWALK_REGION_LAZY_INVENTORY=0` 仅用于回退旧整页 semantic inventory 路径；正式
  semantic traversal 的当前默认值为 Region-lazy。fixture oracle 继续走确定性 fixture
  清单，不伪装成真实 VLM Region 观察。

## 2. 当前入口

| 入口 | 当前职责 |
|---|---|
| `gui_rewalk/run_visual_traversal.py` | 桌面、Android、Local HTML 的视觉遍历与单图 perception-only |
| `gui_rewalk/run_capability_synth.py` | 可选离线 capability 归一或旧图补录；不能替代真实动作验证 |
| `gui_rewalk/run_graph_quality.py` | 只读图质量检查与可选证据标注 |
| `gui_rewalk/run_visual_collection.py` | M13 capability-backed 视觉轨迹执行与落盘 |
| `run_local_visual.ps1` | 本地 VMware 桌面遍历入口 |

当前支持 VMware/桌面、Android/ADB、Docker/OSWorld 相关桌面路径，以及用于快速诊断的
`local_html`。Dayline 与 Mingle 是仓库自带确定性 fixture，不是生产 App adapter。

桌面前台归属不依赖 accessibility tree：应用启动时绑定本次实际拉起的 X11 窗口 ID/PID，
遍历期通过 `_NET_ACTIVE_WINDOW`、`WM_CLASS`、PID 和 `WM_TRANSIENT_FOR` 判断当前窗口是否
仍属于目标应用。窗口管理器证据不可用或启动窗口无法可靠绑定时才回退截图 VLM `app_focus`；
首次绑定先进行最多 3 次系统轮询，覆盖窗口出现和 active-window 更新竞态。普通页面、同进程
窗口和目标窗口的 transient dialog 不产生该 VLM 调用。

Android 环境在目标 serial 不在线时会先重建本机 ADB daemon；实时截图失败时只执行一次有界的
`kill-server -> start-server -> 等目标重连 -> 重连 controller -> 重试截图`。该恢复不重置宿主机
网卡、DNS、代理或模型 HTTP 连接；目标已经在线时启动阶段不会例行重启 ADB。
Android 前台归属先检查顶部 Activity；若功能流委托给另一系统 Activity，则只在该 Activity 仍位于
以目标应用为 affinity/root 的当前前台 task 时继续。切换到另一个 task 才视为离开应用，不维护
应用或系统组件白名单。
动作后仍无截图不再直接等同于应用崩溃：运行时先执行一次平台返回并重新观察；若恢复到目标应用，
只把该来源入口记为 `unobservable_surface` 并继续其他 frontier，若仍不可观察才进入既有有界
relaunch/失败关闭路径。空帧本身永不登记为 State。

## 3. 模块文档地图

| 改动范围 | 修改前必须读取 |
|---|---|
| `gui_rewalk/src/core/visual_traversal/**`、视觉遍历 CLI | `design/modules/visual_traversal.md`；文件职责再查 `visual_traversal_file_map.md` |
| `graph/state_graph.py`、schema v3、attempt、resume 数据 | `design/modules/state_graph.md` |
| completion certificate | `design/modules/state_graph.md` 的完成证书章节 |
| 环境、provider、VLM transport、生命周期、fixture | `design/modules/env_and_config.md` |
| capability synthesis | `design/modules/capability_synthesizer.md` |
| M13 collection | `design/modules/visual_collection.md` |
| graph quality | `design/modules/graph_quality_agent.md` |
| Region-function 研究原型 | `design/modules/region_function_collection_research.md` |
| 跨 App 组合 | `design/modules/crossapp_composition_design.md` |
| `gui_rewalk/src/core/explore/**`（新探索内核，待实现） | `design/modules/explore_kernel_design.md` |

新探索内核与本文档描述的 `visual_traversal` 并存且互不 import。本文档 §4 的不变量适用于
`visual_traversal`；新内核只承接其中经真机验证的最小子集，见 `explore_kernel_design.md` §9。

`design/modules/README.md` 是完整模块索引。历史实现记录、旧实验结果和原超长文档快照
位于 `design/changelog/`，不属于默认阅读集合。

## 4. 跨模块不变量

### 4.1 页面、元素与动作

- `state_id` 是 Router 可执行的具体 Page@Variant 节点；稳定 `page_id` 聚合同一语义页面，
  `variant_id` 保存可观察的功能或状态条件。
- 已分配的 Page 身份不会因为后续 Region、元素或截图变化而重算；新证据可以丰富节点，
  不能静默改写已冻结 Page。
- 截图、bbox、center、模板和 visual fingerprint 是观察 sidecar。持久 ActionEdge 和
  capability recipe 只依赖可重新定位的语义 selector，不把历史坐标当执行真值。
- 已知 Page/Variant 的身份、稳定语义和历史功能描述可以复用，但每次动作后的截图、当前
  元素状态、可见/可用集合、active surface 和定位几何必须来自本次实时观察。重访节点的
  durable element ledger 与 landing live inventory 是两个合同，动作验证只读后者。durable
  ledger 中登记在首屏的功能目标不会因为一次整页 live inventory 漏掉图标或只输出其父行而退出
  frontier；Explorer 选择后仍必须由单目标定位在当前截图确认。历史明确位于折叠下方的目标只有在
  对应 Region 长图完整时才开放，而且这个条件对当前和远程 State 一致，避免路由到达后候选消失。
  live inventory 的唯一同名项仍可提供当前 enabled/state value，不能凭“未列出”证明目标不存在。
  已知 State 的普通重访不按实时区块数量向 durable ledger 追加目标；实时别名只用于本帧候选
  对应，不改变首次登记的稳定目标集合。动作后真正出现的新功能界面必须由通用 Page/Variant/State
  身份合同承载，不能靠单区块或其他布局捷径塞回旧 State。resume 必须恢复持久
  `semantic_blocks`，不得让一次重访把 Region 表清空。
- 模型回复中的数组顺序、临时元素编号、block role、目标措辞、`category` 和 UI `type` 都是
  本轮观察结果，不是持久身份。页面身份由完整截图确认；页面确认后，VLM 比较两个页面各自的
  已登记 Region 文本表，输出哪些 Region 属于同一个区域。框架只记录映射后的 Region、目标、
  截图证据和图关系。未经映射的原始措辞不能参与去重、路由、页面合并或覆盖传播。
- 稳定映射遵守四条统一规则：
  1. **身份归框架。** Page、Region、target 和 ActionEdge 的稳定身份由框架分配并保存；VLM 只在
     本次请求的候选截图之间作映射，不生成或改写持久 ID。
  2. **视觉与语义各司其职。** 页面身份使用完整实时截图；Region 在页面身份确定后使用两边的
     已登记文本表做一次成对映射。历史坐标不能代替实时定位，Region 文本也不能反过来判页面。
  3. **先映射再使用。** raw page name、block role、target wording 和临时编号只用于本次候选提示；
     映射成功后才允许去重、合并、路由、覆盖传播和 capability 登记，映射失败则 fail closed。
  4. **实际落点修正图。** Router 只执行图中已映射的 canonical action，并在当前截图重新定位；
     动作后的实时页面是边的实际目标，若与预测不一致则记录并修正后重规划，不能拿预测覆盖现实。
- 仅在 `GUIWALK_REGION_LAZY_INVENTORY=0` 的旧整页回退中，semantic inventory 一次输出临时
  `interface_summary`、当前 surface、surface/area 是否可滚动、
  每个 area 的 `bbox_1000`、可读 area 名称和 `context_labels`，以及当前可直接触发控件的
  `name/purpose/expected_immediate_effect/visible_state/evidence/selected/enabled`、
  `execution_safety=safe|do_not_execute|uncertain` 和
  `changes_available_controls=true|false|null`。离散状态控件才附加共享设置名 `state_axis`、`state` 与
  `state_effect=controls|value|outside|unclear`。框架从这些事实字段投影内部兼容的
  `category/risk/stateful/state_key/state_value/effect_scope/reversible`；同一互斥选择集使用相同
  `state_axis`，框架将其映射为共同 `state_key`。模型不输出 `group`、
  `result`、内部类别、持久 ID、目标框、类型或预测目的地。`enabled` 只记录
  当前画面明确可操作、明确灰置或不确定的视觉事实，`false` 作为节点局部 `disabled` 终态证据而不进入定位。
  block 按可见容器边界和共同移动关系划分：同一容器内会一起滚动的标题、分隔线和语义小节仍属于
  同一 block；围绕移动内容视口保持固定的交互框架属于独立 block。若顶层明确可滚动、但所有子 block
  都明确不可滚动，框架只追加一次 movement-only 结构复核：只定位父滚动视口，并新增一个不拥有元素的
  `scroll_viewport` Region；原功能 block、元素归属和悬浮控件均保持不变。复核失败保留为滚动感知不足，
  不得认证为 static。复核输入只显示首次登记的 active blocks，区块外背景被遮蔽且不能作为滚动证据。
  该判断不使用屏幕位置或宽高比规则。
  `display` 表示 UI 中帮助理解界面的只读功能标签或图形，
  不可点击且不会显露新功能。框架不再追加一次独立 block-localization 调用。
  无操作入口的信息提示浮层不登记为 Page/Region/按钮；提示浮层含真实入口时只登记该入口。
  semantic inventory 另以 `passive_feedback_present` 明确报告当前帧是否仍被无入口临时提示遮挡；
  登记层遇到该标记时不使用这张截图做 Page/Variant 身份，而是有界地重新抓取稳定帧并强制刷新清单。
  两次刷新后仍未消失则感知失败关闭，不把提示遮挡造成的元素差异登记成新状态。
  正式 prompt 直接要求只列当前最前景 surface 上“下一次点击会触发其自身功能”的控件；点击会先
  被前景层接管的背景控件不进入回复。模型不再做应用归属或 `scope/interaction` 分类。旧缓存和
  fixture 的 `blocks/scope/interaction/result/category/group` 只在兼容解析中保留，不能进入新的
  模型提示，也不能改变由框架冻结的元素身份。
- 单目标 grounding 必须返回 `found=true`、规范化坐标系、合法正面积目标框，以及框内点击点；
  目标框不得把遮挡目标的前景内容并入目标，点击点必须位于当前可见、无遮挡且能触发该目标的部分；
  无法确认这样的点时返回 `found=false`。
  解析或几何合同不合法时 fail closed。合同合法时框架直接采用该当前帧点击点，不再为每次点击追加
  target Reviewer 模型调用。红色目标框和黑色点击十字仍保存在诊断 artifact 中；真实效果由点击后的
  fresh landing 证据负责。
- 框架负责记录、稳定身份、覆盖来源、去重、Router 和完成证据；Explorer VLM 根据
  当前截图和“已探索/待探索/实际结果”的简单清单自由选择下一步。除明确的
  `enabled=false` 直接形成节点局部 `disabled` 终态外，框架不根据 `type`、availability 或
  selected 猜测哪些普通目标值得点击；同一 State、同一稳定 Region 的非 stateful、可执行、无风险
  同组项只有在其中已有 source-local landing-verified CLICK 后，才由框架把剩余项结案为该代表的
  `covered`。`category=display` 由框架直接结案为
  `semantic_only`，`category=dangerous` 或任何非 `none` 风险形成执行前安全 veto，不再按控件
  名称硬编码。唯一剩余候选若是 return-path judge 已确认并延后的 `deferred_return`，框架直接执行
  该已判定返回控件并验证实际落地，不再让 Explorer 重复决定；普通候选不使用这一捷径。
- 共享菜单、对话框等 surface 可以复用同一个 Region/功能定义；当最前景界面提供自己的一组
  功能入口时，以该活跃界面自身命名并登记为独立 Page@Variant 点。依赖进入路径的返回目标由
  source-local attempt/route context 保存，不把不可操作背景写入活跃界面身份。
- semantic inventory 必须先直接从整张实时截图确定最前景、当前可操作的 active surface，再在
  该 surface 内划分 block 和枚举元素；小面积 popup/dialog 也优先于大面积背景页。背景只可用于
  理解宿主页，不得进入本轮 block/元素清单。顶层 `surface_kind` 是本轮整图判断的唯一结构化
  结论；block role 只组织该 surface 内的内容，框架不再用 role 的词形或别名反推、否定或重判
  active surface。每个 block 的 `interaction` 另行声明它当前是否直接接收输入，不依赖 role、尺寸
  或位置；只有 `direct` block 能进入 Region/元素登记。
- Region 表示当前操作界面中预计共同呈现的一组内容，其中可以包含不同功能和只读信息；
  可独立出现、消失或被替换的部分分别登记。只有 Region 内本帧可直接接收操作的控件进入
  Explorer 候选；前景层接管操作后，底层可见内容只作为截图上下文，不进入当前 Region 表。
- 只有真实动作、明确 target、`committed=True` 且 `landing_verified=True` 的 attempt
  才能进入 verified routing view，并把 capability 从 `discovered` 晋升为 `verified`。

### 4.2 遍历与恢复

- 正式 Region Inventory 只登记所选 Region 中语义可区分、当前可见的操作入口，输出
  `id/name/description/interaction/enabled/execution_safety/state`。它不判断探索优先级、
  `navigation`、`shallow`、`group` 或能力是否完成。仅由连续序号或坐标区分的重复目标
  压缩成代表项；可见名称表示不同对象、内容或目的地时分别保留。其他 Region 的名称和
  描述只作为语义归属参照，避免同一控件跨区重复登记。
- frontier 只删除 source-local 的 `complete|covered|semantic_only|terminal` occurrence。当前
  Explorer 动作空间只开放 CLICK，因此同一来源控件已有 landing-verified CLICK 时，框架直接标记
  `complete`，不再交给 VLM；以后重新开放多动作时必须恢复按动作分别结案，不能沿用这一单动作推论。
- 控件 occurrence 全部保留在 State inventory 中。正式 inventory 不再生成 `group`，也不调用
  group-review；重复数据只在首轮截图足以证明同一交互模板时压缩为一个代表控件。旧缓存和 fixture
  中已有的 group 仍可为兼容性保留原 source-local 覆盖行为，但不会反馈给正式 prompt 或产生新的
  模型分组。
- Frontier 的最终候选必须经过 stateful transaction scope。`function_set` 控件点击前冻结宿主状态的
  控件语义集合；变更后只允许探索该宿主状态中新出现的控件，其他状态不开放候选。新增控件耗尽后，
  框架直接选择同一 `state_key` 的 inverse CLICK 并在当前帧重新定位，不再把恢复动作交给 Explorer。
  `data_only` 控件不建立功能集合事务。
  `state_key` 比较统一折叠大小写、空白、下划线和连字符。恢复阶段以原安全 probe 保存的精确
  inverse selector 为主；同一反向控件在变更后被实时感知成 `data_only`，或 Router 落到包含该
  反向控件的另一实时 Variant，都不会迫使框架绕回旧 State，但仍须满足当前值明确、可逆、无风险、
  无权限阻塞的恢复证据。selector 保持名称、控件类型和规范化 group 一致，但不把
  observation-local Region role 或 VLM 本轮改写的 `state_key` 措辞当作状态控件身份；唯一 selector
  命中后仍必须从当前帧取得明确值，selector 歧义则失败关闭。resume 有未闭合事务时即使 durable ledger
  只保存 before 值，也会先路由到 mutation host、刷新 live inventory，再从当前帧取得 inverse。
- Explorer 每次只接收当前 Region 的人类可读名称/描述、待判断控件的名称、语义描述、
  可见状态、执行安全性和失败历史，以及当前界面所有 Region 和同一稳定 Region
  其他界面中的 verified 按钮/实际边简表，不接收 Region 持久 ID。跨界面记录只是证据，是否覆盖
  当前按钮仍由 Explorer 结合实时截图判断；框架不按临时按钮名称自动传播。每个 `covered`、
  `semantic_only` 和 `next_action` 都必须说明理由；VLM 不返回
  `DONE`，框架在当前区全部按钮被 verified CLICK、covered 或 semantic_only 解释后自行结案。
- Region Inventory 元素携带该 Region 的实时像素 bbox。单目标 Grounder 同时看到 Region
  名称、同区 sibling 和规范化 Region bbox；默认先使用带少量上下文的 Region 裁图。裁图结果
  越界时只用整图和同一 Region bbox 重试一次；最终返回点即使几何格式合法，只要仍越出所属
  Region，就以 `region_mismatch` 失败关闭，不允许点击背景中的同名或相似入口。
- Explorer 的 `covered` 比较动作造成的界面/状态变化和后续功能空间；仅参数值或数据实例不同、
  而功能机制与后续功能空间相同时，可以复用 verified 代表。跨 State 代表只从同一稳定 Region
  提供，并且每项覆盖都需只读 Observer 根据当前截图和代表的真实结果返回 `same_result`。
  覆盖只关闭探索 occurrence，不生成当前 State 的 verified attempt、ActionEdge 或 route
  evidence；Router 仍只相信 source-local 真实动作。框架同时校验代表引用存在、不能自覆盖、
  分类不重复、候选均来自当前输入且理由非空。共享位置、同一 area 或相似措辞都不能替代真实结果。
  `semantic_only` 不再按内部 navigation/shallow 类别硬拒绝；只有截图和用途/效果描述已经证明
  执行不会显露、改变或确认目标应用功能时才能结案，例如重选已显示界面或只改变窗口布局。
  无效分类会被丢弃，但同一
  回复中独立合法的 CLICK 或分类仍可生效。若局部纠正仍无法给出合法动作，框架只暂缓当前
  State/Region，继续同页其他 Region 和其他 State；其余 frontier 耗尽后再重试该区。重试仍失败
  才以 `explorer_unavailable` 保留未完成证书，不能把该区按钮伪装成已覆盖、缺失或 terminal。
- VLM 回复若包含多段完整 fenced JSON，公共解析边界采用最后一段可解析结果，再交给各角色原有
  合同校验；这允许模型明确推翻前面的草稿，但不放宽 choice、证据、动作或完成规则。
  首次回复结构或证据不合法时，只携带未解决按钮、已验证边和具体错误，用同一截图局部纠正一次。
- 每次 pointer action 都必须在当前帧重新绑定目标；缺失、歧义、越界或坐标合同非法时
  fail closed。
- Router 重放语义控件时只从图中读取已经映射过的稳定 Region 与 canonical action 描述。只有该
  Region 的 `scroll_ledger` 已完整且存在对应 Region 长图时，当前完整截图与长图才一起交给单目标 VLM；否则
  只允许在当前帧实时定位。不得先枚举当前 raw inventory 再做字符串同名匹配，也不得按历史
  `scroll_steps` 重放固定滚动次数；历史坐标永不执行。
- Router 沿 verified 边和从同一共享 Region 得到的唯一目标预测做等步数规划；状态型控件的
  临时变更/恢复事务不能继承为 Router 中转边。其余预测边可执行，
  但在当前来源/进入上下文真实点击并验收前不算 verified。每一跳都独立识别实际落地页面。页面身份回调接收
  当前 observation 和 source 上下文，但不接收最终导航目标；先判断 source 本身及其全部
  verified 前驱/后继，配不上再扩展为所有已登记页面。候选先按稳定 Variant 去重，不使用当前
  VLM 的临时页面名称做严格相等筛选。存在多个候选时，先根据各节点已登记的可分性文本描述选择
  一个可能项，再把它的登记完整截图与当前完整截图交给页面裁判；若不匹配则继续剩余候选，直到
  命中或全部排除，不能因名称抖动、候选不唯一或首选错误直接返回 `NEW`。
  页面候选不再制作 atlas，也不向裁判暴露页面名、区块、元素列表、持久 ID 或动作预期。
  新界面与旧界面撞名时，所有同名节点先逐张与当前完整截图比较；命中就复用已有稳定 State，不能
  再走普通新建。全部不同才以两张完整截图重写可读功能名称；若新名称又与旧名称碰撞，就重复同一
  视觉比较。名称只用于检索和图可读性，内部 Page/Variant/State 身份保持不变。只有规范化像素严格相同且唯一的
  截图哈希匹配才可直接命中，pHash 不参与候选排序、筛选或合并。两图裁判围绕最前景活跃界面及其
  功能入口判断；临时消息、动态内容、时间、数据和轻微视觉差异不影响页面匹配。同一页面或同一
  独立滚动容器的不同视口位置仍是同一 operable interface，即使两图当前显示的是不相交条目子集；
  裁判比较持久页面/容器组织，而不是要求当前可见行相等。只有能由同一容器内滚动解释的差异适用
  该规则，新增前景 surface 或真正改变功能组织仍判为不同界面。
  Page 命中不再无条件复用同一个执行 State：对 Router 的前向进入，候选 State 的首次 verified
  前向宿主 Page 必须与当前来源 Page 一致；若同一外观/功能 Page 由另一宿主进入，则保留同一
  `page_id`，但用当前实时 inventory 新建一个 source-local 执行 State。return、dismiss 和
  shared peer-navigation 仍按已验证进入上下文复用原 State。元素账本中明确 `back=true` 的可见
  控件落地边持久化为 `return_via_control`；旧图缺少该字段时 Router 先由同一元素身份补回返回
  语义。若旧元素也缺少该标记，但一条已验证点击在当前 route context 中落回本次进入来源或实时
  导航栈中的更早祖先，Router 只对该上下文把它解释为 `return_via_control`，因此多层 flow 一次
  关闭多层时也不会靠控件名称猜测，或把真实返回落点误当成新的前向宿主。
  实时 route context 按导航栈保存：前向进入记录父 State；从嵌套子页返回时恢复目标 State 原有
  父上下文，不能把刚弹出的子页改写成新的入口来源。若同一 source→target 已有 landing-verified
  平台返回边，落到同一 target 的控件点击也按 `return_via_control` 处理；该判断只使用动作/边
  证据，不匹配控件名称。应用 hard reset 后清空这段仅属于当前实时栈的上下文。
  若一次实时落点把旧预测修正到另一 State，canonical action ledger 保留两条边用于审计。普通
  前向动作的纠正对该 source-local canonical action 全局生效，不会因后来从另一入口到达来源 State
  而让旧目标复活；只有明确依赖导航栈的 Back/return 动作仍按 `route_context` 选择实际目标。
  若当前 State 的真实落点就是实时导航栈中已记录的入口父节点，即使本次控件元数据漏标
  Back/return，Router 也按结构证据处理为返回并恢复父节点原有的进入来源，不把刚关闭的子界面
  反写成父节点的新入口。
  候选仍未命中，Router 会把同一张实时 on-app 截图交给普通登记路径；登记成功后的实际 State
  才是该动作的落点，并据此修正边和重规划。只有动作未投递、画面 off-app/缺失或登记感知失败
  才保留为路由失败。
- Back 是平台级虚拟导航动作，不是伪造的 Region 元素；只有实时落点被识别或成功登记后才记录
  return/dismiss-overlay 边。
- Router 返回结构化的 `RouteResult`（状态、实际落点、失败类型和是否投递动作）。只要失败后的
  实际画面被确认是另一个已知 State，调度器先检查该实时 State 是否包含目标的同一稳定 Region
  与同名语义控件；若存在，按实时 State 继续定位和探索，不要求精确回到历史 `state_id`。
  同一稳定 Region 中已有 landing-verified CLICK 的同名非 stateful 控件可结案其历史 occurrence，
  但 Region 名称相同不能建立这种关系。若实时落点没有目标 Region/控件，目标先临时冷却；没有
  其他可执行工作时再重试一次。两次仍
  无法回到目标，框架把该历史 State 的剩余 occurrence 记为本次运行 `route_unavailable`，
  不声称控件不存在、已点击或共享覆盖。该计数按目标 State 独立维护；不同目标的失败不能累加后
  终止整次遍历。结案会持续读取并关闭该 State 随后才释放的 source-local 候选，例如其他候选
  结案后才开放的 deferred return；不能留下已达失败上限但永远不再调度的 occurrence。若 Router
  的最终身份暂时未知，但返回截图经统一焦点恢复和正式登记后落到已知 State，调度器使用该实际
  落点而不是继续按 unknown 记账。新图证据会在第二次失败前清空冷却和计数。恢复后仍无法确认
  任何已知落点，或 stateful restore 失败，仍以
  `routing_incomplete`/`state_restore_failed` fail closed。
- source-local 异常账本是终态的持久证据。保存时元素状态优先按 source-local `uid` 回填；`uid`
  缺失时可在同一 State 内按唯一元素编号回填，不能跨 State 传播。resume 会用有效异常账本补正
  落后的节点元素快照；缺少所需结构化证据的有界失败记录仍重新开放。
- 若硬重启已确认真实根节点，但重放目标在当前帧缺失而没有执行，`RouteResult` 必须保留该根节点
  作为实际落点；上层从真实根节点继续并冷却目标，不能把“目标未点”误写成“页面未知”。
- 普通安全动作首次到达新 Page 后，默认把前一页截图、当前页截图、刚执行的动作以及当前页
  有界安全控件交给页面身份模型。模型可选择一个平台原生动作、`NO_ACTION` 或 `DEFER`；
  `NO_ACTION` 表示刚观察到的动作本身已经完成了返回/关闭，不应再执行一次反向动作。若开页动作
  本身就是可见 Back，框架直接跳过主动返回探测，避免连续 Back 退出应用；
  Router 只在实际落点通过身份确认后记录 return 边，再沿 verified 图恢复到新页。被选中的返回
  控件也只有在返回验证成功后才计入覆盖。框架内部候选表保留安全的 `navigation` 与 `shallow` 控件，
  但模型只看到 request-local choice、名称、用途、即时效果和可见状态，不看到内部类别或元素 ID。
  dangerous、display、disabled、permission-gated 和数据输入控件仍在调用前排除。表单、输入、拖拽、
  状态开关、restore 和高风险开页动作延期验证。
- 恢复到被探测页面后必须用当前截图刷新正式 registration，不能让刚才 return 落点的旧 Region
  证据进入下一轮 reconcile。return 探测失败时先做一次有界 on-app 恢复；只要恢复画面能正式
  登记，就从该实际 State 继续。只有恢复后仍 off-app、无截图或无法登记时才停止。
- 返回探测在点击前定位失败属于 `not_attempted`：当前目标页没有改变，框架不建边、延期该探测
  并继续；它不与已投递但身份未知的动作混为一类。
- 若模型选择平台 `BACK`，但动作已投递、身份确认仍停在当前目标页，且候选清单中只有一个
  与来源页语义一致的可见返回控件，Router 可改用该控件再验证一次。若 Back 落到第三页、候选
  不唯一或目标语义冲突，则不得盲点回退控件。
- 页面身份正式路径不使用按钮集合、Region 集合、block role 或元素描述做匹配；这些信息只在
  页面已经由完整截图/VLM 确认后描述其内部结构。已确认的目标 State 优先于截图哈希和后续
  registration 启发式，不能再被普通注册函数覆盖。
- relaunch/hard reset 必须采用实际 on-app 截图：候选身份未命中时走普通实时登记，能合并则采用
  旧 State，不能合并则建立真实恢复起点。off-app、画面缺失或实时登记失败仍然失败关闭；状态型
  动作的变更结果未知时继续使用独立的 fail-closed 事务约束。
- 明确离开目标应用的来源控件只结案当前 occurrence，不建立目标应用内 verified edge。Android
  前台活动检测的 `different_app` 与 VLM focus 的 `external_app` 在该边界统一记录为
  `external_app`，避免恢复后重复执行同一外跳控件。若 focus guard 通过真实 Back 恢复到目标
  应用，该 Back 只是外跳恢复证据，恢复后的页面不能被记录成该控件的应用内落点；持久化 terminal
  证据的动作也不会进入 Router 的直接边重放或共享目标推断。
- pointer action 后的 VLM focus 判断同时接收已确认的动作前目标应用截图、动作后截图、来源界面和
  被激活控件；常见/系统应用的视觉风格本身不是外跳证据。普通独立观测仍使用单帧缓存，带动作上下文
  的判断不复用只按动作后帧建立的缓存，也不向模型暴露图 ID 或全局图。
- `frontier_empty` 只是调度停止原因，不等于完成。只有 `completion.json` 的全部检查通过
  才能称为 `certified`。
- Region、元素 UID 和全局 memory 只用于稳定映射，不能替代来源状态上的动作证据或 Explorer
  结案。resume 恢复 `complete|covered|semantic_only|terminal`；旧图中只有 `visited=true` 或只有
  verified edge、但没有明确结案状态的控件会重新开放，不能把另一状态的同 UID 成功传播过来。
- `selected` 只是当前帧高亮/激活观察，不再由 Region 登记或完成证书自动解释为已结案。当前按钮
  若已不需要执行，必须由 Explorer 根据截图和事实描述明确返回 `semantic_only`；框架不再用
  selected 或内部类别替模型建立硬边界。若引用另一界面的实际结果，则记录
  `covered_by_state + covered_by`，但不伪造当前来源的 verified attempt 或路由边。
- terminal/abnormal 结果同样是 source-local：共享 Region 或同名控件可以复用结构和路由知识，
  但一个来源上的定位失败、外跳、崩溃或其他终态不能关闭另一来源的 occurrence。旧图中由共享
  Region 污染生成的 `terminal_observed_outcome` 不是实际观察证据，resume 会把它重新开放。
- 两次 source-local 定位、执行或普通动作验证失败，只有持久化结构化的失败类型和尝试次数后才可
  作为本轮终态；历史图里缺少该证据的同名终态在 resume 时重新开放。stateful 验证仍不适用此
  结案规则。
- 可滚动 Region 在首次登记时直接使用 semantic inventory 给出的 `bbox_1000`。后续滚动循环只在
  该框内发送滚动、裁剪像素、判断移动/到底和拼接，不再逐帧调用 semantic inventory、页面裁判或
  Region 对应模型。若首滑后该语义框失去纵向连续性，框架只用首滑前后像素检查与其纵向相邻的
  上方 Region；只有更大的候选框恢复可信共同位移时，才把它作为本次物理滚动视口继续采集。
  若语义框把固定的顶部/底部交互框架与内部移动内容一起包入，框架同样只用首滑前后像素识别固定
  边带；仅当去除边带后的内容恢复强纵向位移时，才把该内部范围作为物理滚动视口。
  拼接完成后会按首次语义边界裁回目标 Region，因此相邻标题/功能区不会进入该 Region 的长图或
  元素账本。固定 Region 保留首屏裁剪；可滚动 Region 复用 `stitch_region_crops()` 生成长图，
  未经运动证据确认的整屏 composite、固定侧栏和相邻区块不能作为 Region 图像来源。
  真实 Android 截图先按框架已知的状态栏/导航栏边界收紧 Region crop，系统手势条不得进入拼接序列。
  每个明确 `scrollable=true` 且已定位的 Region 按区块逐一滚到底、恢复该区顶部并独立拼图；一个
  页面可登记多个互不相同的可滚动 Region。完成的 Region 长图先切成有重叠的连续视图，每次最多
  4 张交给一次 inventory VLM；短图仍只需一次调用，超长图按顺序分批并在框架侧合并去重。任一
  批请求失败或输出无效时，整张长图登记为 `perception_unavailable`，不得用已返回的局部批次完成
  该 Region。各批次只按规范化名称在框架侧去重，不再传递或生成 group；密集重复实例压缩遵循
  与首屏相同的“截图证明确为同一交互模板”规则。若区块
  自身不能保持可信的纵向内容连续性、未到底、未恢复顶部或没有形成更高的有效 composite，则不
  保存该区首屏 crop 或伪完整长图并 fail closed，不影响其他已恢复顶部的 Region，也不回退历史
  滚动次数。
- 首次登记把每个稳定 Region 的本轮屏幕位置另存为 `semantic_blocks[].viewport_bbox_1000`；
  它只是滚动复核所需的观察几何，不参与 Page/Region 身份，也不是以后点击的历史坐标。当前 State
  的首次滚动审计不完整时，runner 只刷新截图并复用这张稳定 Region 表：先用连续反向手势没有可信
  纵向位移来确认物理上界，再重新采集，不重新调用整页 semantic inventory 或 registration。
  动态文字或数值持续变动不阻止上界确认；补审成功生成的新长图会覆盖持久化的首屏 Region crop，
  未完成的 ledger 禁止把首屏 crop 当成长图使用。首次登记没有稳定位置的旧节点在该复核路径 fail closed。
- Region 内采集手势的跨度按该 Region 物理视口高度计算，而不是固定按整屏高度计算；因此全屏与
  小型独立滚动视口都保留相同比例的前后帧重叠。正常结束由连续稳定帧证明物理边界；统一的高步数
  上限只是异常页面的紧急保护，不用于估算内容长度，也不因 Region 大小提前截断正常长列表。
- 以后定位该 Region 的待选控件，把当前完整截图和对应 Region 长图联合交给单目标 VLM：判断当前
  可见、位于上方/下方、长图中不存在或地图不匹配；方向明确时只执行一个区块内滚动段，随后立刻
  用新当前截图和同一长图重新判断，直到目标可见、画面停止移动、模型无法对齐或达到与长图登记
  相同的安全上限。`absent` 只有长图也不包含目标时成立；长图缺失、`map_mismatch` 或 `uncertain`
  都不得猜测滚动深度，当前 occurrence 记录定位失败后继续调度其他候选。滚动段是否真实移动按
  该稳定 Region 当前裁图的像素变化判断；整屏 pHash 只在缺少稳定 Region 几何时作为兜底。
- Region 长图联合定位中的 `visible` 要求完整操作框严格位于当前 Region 的纵向可见边界内；
  操作框接触上/下边界时分别按 `above`/`below` 继续区块内滚动，不能因只露出文字就点击。
  runtime 对 VLM 返回的 bbox 执行同一几何校验并使用 Region 中心作为滚动锚点，不新增模型调用。
  该执行滚动与采集长图使用同一个按 Region 物理视口高度缩放的手势比例。
- overlay 发起的返回若真实落到同一 `page_id` 的裸宿主页，可把该实际宿主页记为返回落点，再从那里恢复
  overlay；不能伪装成返回到了原 overlay State。模型选择的专用
  返回控件若命名了别的目标页（例如当前来源不是 Home 却选择 `Back to home`），必须延期而
  不能伪造返回边；通用 Back/Close/Cancel 仍可正常验证。
- semantic inventory 的 block 级 `scrollable=true` 是滚动触发证据；顶层 `surface_scrollable`
  只描述整个 active surface，不得覆盖一个明确可独立滚动的内部 Region。没有任何明确可滚动 block
  时不猜测滚动；若顶层不是 `true` 且所有 block 都明确为 `scrollable=false`，该 State 直接登记为
  static 并完成滚动审计。若顶层为 `true`，movement-only 复核只新增一个不拥有功能元素的父级
  `scroll_viewport` Region，不合并或改写既有 block；复核不确定、block 缺少判断或可滚动 block
  缺少定位时都记为感知不足。滚动期间只以
  区块自身的像素移动和相邻裁图纵向连续性作有界守卫；语义框和经运动证据扩展的物理视口都不能
  形成可信纵向对齐时，先等待界面稳定并重新截图；稳定帧仍无法对齐时才记录 `surface_changed`，
  不得把该帧拼入长图，也不得在未确认的页面执行反向滚动。固定外层界面的视觉响应不能单独否定
  区块内的连贯滚动。滚动补审把请求局部 `bN`
  重新绑定到该 State 已登记的稳定 `rN`，`scroll_ledger` 不持久化局部 block id。
- stateful 动作的 `before_value` 在点击前冻结为本次事务快照；落地登记可以用实时观察刷新
  canonical element 的当前值，但不能反向覆盖该事务的 before 基线。效果判断、mutation ledger
  和 restore 必须比较冻结的 before 与 fresh landing 的 after。
- bbox-free 首屏 semantic inventory 与 Region 长图 inventory 都保留离散状态控件的
  最小 `state/state_effect` 观察；框架将 `controls|value` 投影为可逆的
  `function_set|data_only`，将 `outside|unclear` 投影为 `dangerous/unknown`，
  普通目标仍为 `stateful=false`。旧缓存/fixture 的完整内部字段继续兼容。
- stateful probe 同时冻结执行器保存的真实 pre-click 整屏 pHash。restore 的 fresh
  `state_value` 等于事务 before 时直接结案；若模型暂时返回 `unknown`，只有恢复帧精确回到
  pre-click 基线时才可用该视觉回环证明恢复。结构化值和基线图都不能证明恢复时停止并保留
  未闭合事务，禁止重复点击非幂等状态控件。
- 安全可逆的 stateful probe 若得到 fresh landing、整屏像素已经变化，但结构化状态仍与
  before 冲突，则不能按普通 `uncertain` 失败继续遍历。框架把 after 降为 `unknown`，立即冻结为
  待恢复事务，禁用局部功能探索和原控件重试，并优先执行原始 restore selector；未提交的该类
  attempt 也会在 resume 时重建事务。这个规则只依赖事务和观测证据，不依赖应用、页面或控件名称。
- stateful 控件若先打开确认界面，事务可暂时保留 `after_value=unknown`。随后由普通
  deny/dismiss/back 动作回到事务源 State 时，只有 fresh inventory 明确观察到同一
  `state_key` 已等于冻结的恢复候选基线值，才能把该事务结为“未提交/已恢复”；此时不得再点击
  原状态控件。互斥选项组的恢复候选基线与 probe 候选的 before 分别保存；旧事务没有该字段时
  先从 source State 已登记的精确恢复候选推导，再回退 probe before。未观察到基线则继续
  fail closed。经 fresh baseline return 关闭事务时，恢复证据会合并进触发该真实落地的最新
  committed、landing-verified action attempt；resume 和 completion 因而不会把已经恢复的事务
  重建成 open mutation。
- 可复用确认界面的 dismiss/return 控件即使已因先前探索标为 `complete`，也可在 pending
  mutation 下作为一次执行副本重新开放，但仅限 Router 已有 landing-verified CLICK，且按当前
  到达上下文解析后明确返回该事务源 State 或其当前 live navigation stack 上的祖先 State。
  执行前仍须在当前截图重新定位，落地仍须重新验证；该副本不受普通“历史 CLICK 已覆盖”
  结案路径拦截，原控件的 durable completion 不被改写。目标不在当前 live stack 或没有这类
  图证据时继续 fail closed。
- pending mutation 的恢复路由先回到事务冻结的 `source_state`，再从该来源进入
  `mutated_state`；不能只按共享对话框或复用页面的目标画面选择另一条入口。回到来源后先用
  fresh inventory 判断基线是否已经恢复；事务仍未关闭时冻结来源页的普通候选，再进入变更页
  执行恢复。来源或变更页任一不可达都 fail closed，不把其普通控件结为不可达。
- 同一 `group` 中互斥且可逆的状态选项会同时冻结本次 probe 选项与原选中选项；恢复必须重新选择
  原选项，不能把“再点一次 probe 选项”误当成通用逆操作。长图 inventory 与首屏 inventory
  使用相同的 group 合同：仅把功能相同、只因数据值不同的重复备选项归为一组。
- completion 对 `function_set` stateful 控件要求带 `mutation_id` 的 probe/restore 事务证据；
  `data_only` stateful 控件可由 committed、landing-verified 的本地变化 attempt 结案，不能因为它没有
  功能集合 mutation 而误判为无执行结果。

### 4.3 数据与输出

- 权威图格式为 `graph_schema_version=3`。动作事实保存在
  `action_edges[].attempts[]`；`routing_graph` 是 verified attempts 的派生只读视图。
- 节点证据位于 `node_artifacts/<state_id>/`，核心文件为 `screenshot.png`、
  `elements.json`、`state_meta.json`，可带 capability 和 Region 图像 sidecar。
- `graph.json` 是恢复时的权威状态集合。登记结果相对权威图为新 State 时，
  `screenshots/<state_id>.png` 必须覆盖同 ID 的中断孤儿文件；已知 State 的普通重访仍保留
  原 canonical screenshot，不能用当前帧悄悄改写历史身份锚点。
- 滚动完整性由稳定 Region 的 `scroll_ledger` static/bottom/top 证据表达；同一 Region
  的一次完整审计可供包含它的多个 Variant 复用。新 Region 首次观察后做一次有界行为审计；
  普通回溯不会为了精确旧 State 或空 ledger 逐节点重滚，只有已声明可滚或已开始审计的 scope
  缺少完成证据时才阻塞。预算耗尽、unknown、off-app、`surface_changed` 或恢复失败不能算完整。
- resume/load 以 capability 的 `source_elements[].state_id` 重新投影
  `entry_variants/evidence_variants/available_when.variant_ids`，因此某能力只登记在实际观察到它的
  Variant；多个 Variant 都有来源证据时才同时登记，旧 Variant 引用不能继续悬空。
- 每轮遍历写 `completion.json`。它只证明当前感知、安全策略和环境范围内的已发现功能
  已闭合，不证明从未被感知的功能不存在。
- completion 检查 capability 的来源元素时，稳定 ID/UID 命中仍必须与持久标签一致；同一 ID
  被临时回复错误复用于另一个标签时 fail closed，不能把错误引用当作完整证据。
- `tools/transition_viewer.py` 从 canonical `action_edges[]` 展示 source-local verified 动作，保留
  同一来源/目标之间的多个按钮；紧凑 `edges[]` 仅作旧图回退。group-once 等策略覆盖、禁用、
  当前选中和非导航控件不会显示为“待补点”，同名按钮也不跨 State 推导跳转。
- 新运行默认写入 `artifacts/runs/`；导入数据与评测数据分别位于 `data/imported/`、
  `data/evaluation/`。
- M13 state-setting capability refs may declare an explicit
  `desired_outcome` without creating a Page/Variant. Screenshot verification
  must then return `observed_outcome`; missing or inverted results fail closed.
  Episode `meta.json` and `trajectory.json` persist the resulting
  `agent_audit`, and applicable steps persist their desired/observed `effect`.
- M13 collection checks every graph hop against a fresh post-action identity. A
  mismatch corrects the map with predicted/actual/context evidence and taints the
  whole collection attempt. The attempt may continue to expose further route
  errors, but its trajectory is discarded; collection then restarts and only an
  untainted attempt is returned. Predicted and verified edges have no artificial
  trust-cost difference in route length.

## 5. 当前调试开关

- 正式遍历默认使用 Qwen Page map + Region-local inventory，点击时再做单目标 grounding；
  `GUIWALK_REGION_LAZY_INVENTORY=0` 才使用旧 bbox-free whole-page semantic inventory；入口不再
  暴露 YOLO/OmniParser、SoM 或一次性名称+坐标 inventory 模式，也不会向它们回退。

- `--vm_provider local_html --html_path <file>`：无 VM/AVD 的固定视口截图与像素动作后端。
- `--fixture_oracle_inventory on|off`：仅限 Local HTML，跳过 inventory/block 相关模型步骤。
- `--fixture_oracle_grounding on|off`：仅限 Local HTML，跳过目标 grounding/review。
- `--vlm_response_cache <dir>`：默认关闭；仅在角色、模型设置、prompt 和图像内容完全一致
  时复用原始模型回复。
- `--no_return_path_verify`：调试时关闭安全新页面的模型引导 return-and-restore 返回路径验证；
  默认开启。
- block-first inventory 仍是 perception-only、显式启用的研究实验，不改变默认遍历。当前实验先用
  无几何 Page map 登记 Region 名称/描述，再对显式选择的 Region 单独定位 bbox/可滚动性，最后只用
  Region crop 登记紧凑元素语义；三类请求分别记账，非法 category/risk 元素拒绝进入实验清单。
- `--inventory_repair_from <elements.json>`：perception-only 漏项补审实验；把保存的首次清单和
  同一截图交给模型，只输出缺失或被次要状态文字错误命名的可见控件，不改变默认遍历。

这些开关可以隔离遍历逻辑、感知和 grounding，但 fixture/offline 结果不能写成 Android、
真实设备或真实 VLM 的 live 验收。

## 6. 当前全局风险

- `visual_engine.py` 仍是大型编排器；继续拆分时必须保持动作事务、Page/Variant、Router、
  resume 和 completion 合同一致。
- 页面身份仍依赖模型判断；局部邻居无法匹配时会扩大到所有已登记页面，最终仍可返回
  `NEW`/未知并 fail closed。
- 2026-07-29 的真实桌面 Clock 第 4/5 次运行确认，`same_state` 优先于暂定
  `same_page_variant` 后，World、Alarms、Stopwatch 和 Timer 的往返会复用已有 State，
  不再生成 `World-2/World-3`。完整 Clock 验收仍未通过：创建闹钟后再次打开 New Alarm
  对话框时，模型仅因不可操作背景从空列表变成含一个闹钟而输出 `same_page_variant`，
  生成第二个对话框 State。该剩余风险仍属于 Page identity 对 active interaction surface
  的执行一致性；本轮没有改写已冻结的页面识别或 Region 合同。
- verified 图不完整时，Router 会尝试 Back、重规划和 relaunch，但不能凭猜测补边。
- 可逆状态事务不会把历史 State 中保存的按钮对象借给当前 State。恢复候选必须是当前已登记
  Variant 自己的元素，并与事务冻结的控件身份、状态轴和安全证据一致；若 Router 纠错后只有
  另一个等价 live Variant 可达，该 Variant 可以承接恢复。对同一 toggle，当前值还必须是
  变更后的值，不能在已经回到 baseline 的历史 Variant 上再次点击。
- 当前工作树包含较多研究改动；跨机器复现仍依赖有意识的提交整理。
- fixture、离线测试和保存截图只能验证各自范围；桌面 VM、Android、真实模型和完整遍历
  需要分别报告证据。
- 保存截图复测中，纯图标入口仍可能被首轮 semantic inventory 漏掉；当前 prompt 已要求每个可见
  图标 affordance，但框架没有默认追加一次全页漏项复核。`--inventory_repair_from` 仍仅是隔离
  实验，不能把其结果写成正式遍历完整性证据。
- semantic inventory 由 VLM 描述一次点击的用途、即时效果、安全性和是否改变可用控件。框架只做
  保守投影：`safe + changes_available_controls=true` 为内部 `navigation/none`，
  `safe + false|null` 为 `shallow/none`；`do_not_execute|uncertain`、缺失/非法安全值，以及有意义
  离散状态上的 `state_effect=outside|unclear` 都映射为 `dangerous/unknown` 失败关闭。
  进入普通可观察、可控制的中间界面仍属于安全导航；若一次点击会
  开始高风险流程并进入 OS 保护或其他不可观察界面，则该入口本身属于 `dangerous`，认证相关入口
  使用 `authentication`。该合同按后果而非控件名称判断，仍依赖 VLM 对当前 active surface 的语义
  判断，离线测试不能替代真实应用中的安全验收。
- 对既有 Android Settings 截图的真实 Qwen 复放中，确认弹窗的 `Disable app` 已正确输出
  `dangerous/destructive`，但首层 `Disable` 输出为 `dangerous/unknown`。因此当前策略不会执行危险
  操作，但会过早拦截入口，尚未实现该实例所需的两阶段探索覆盖。
  对真实应用的高风险自由探索仍需要单独的安全策略，Local HTML fixture 的 certified 结果
  不能替代这项 live 安全验收。
- 真实桌面 Clock 遍历已观察到两个独立于 inventory 分组的缺口：窗口最小化/最大化等宿主窗口动作
  仍可能被登记为应用功能和 Router 中转边；外部 Help 窗口又会被 Clocks 的动作前聚焦/最大化覆盖，
  导致 Help 内控件无法重新绑定。`frontier_empty` 可在这些 occurrence 被失败退役后出现，因此仍须
  以 `completion.json` 的权威 outcome 覆盖检查为准。

## 7. 验证策略

按 `AGENTS.md` 选择最小充分层级：

- Tier 1：文档或非行为变更，做链接、结构、diff 和适用静态检查。
- Tier 2：模块局部行为，跑聚焦行为测试、相邻合同测试和语法检查。
- Tier 3：共享入口、schema、Router、resume、completion 或跨模块合同，跑受影响共享合同
  与必要相邻测试。

只有用户明确要求，或发布、基线、认证、正式外部结果时，才运行全框架回归门。任何验证
都必须区分 offline/static、fixture、真实模型、VM/emulator 和真实设备。

## 8. 文档维护

- 模块当前行为写入对应 `design/modules/*.md`。
- 跨模块入口、默认值、共享合同、输出布局、支持平台或全局风险变化时更新本文。
- 每次行为改动把变更范围、文件、验证命令与结果追加到
  `design/changelog/YYYY-MM.md`。
- 历史快照只作证据，不覆盖当前文档；不需要为普通模块改动完整读取。

## 9. Current native return-action contract (2026-07-19)

- Proactive return verification is no longer limited to framework-local
  `BACK|CLICK|DEFER`. The VLM chooses one atomic native platform action or
  defers: Android uses AndroidWorld JSONAction names, while desktop uses
  OSWorld `computer_13` names.
- Control-targeted native actions still bind through the durable semantic
  element and are relocated against the current screenshot. Gesture, keyboard,
  scroll, and other non-control actions are sent as native recipes. Every result
  is identified from a fresh post-action screenshot before an edge is trusted.
- When a model-selected visible return control carries `explore_on_verify`, a
  committed, landing-verified return action also closes that exact source-local
  control occurrence and persists its `complete` status. Virtual platform Back
  has no control occurrence to close.
- Verified native return recipes are persisted on the edge and are replayable by
  Router. A predicted source mismatch updates the edge to the recognized actual
  landing. If candidate identity returns unknown, the same fresh on-app frame is
  passed through ordinary registration and the resulting actual State corrects
  the edge. A no-effect, off-app, missing, or unregistrable landing does not
  invent a return edge. When the probe restores the newly discovered target, it
  routes from the verified return landing under that landing's real live entry
  context; the target is not injected as a fictitious arrival source. This keeps
  a source-local Back edge from being mispredicted as the target-restoration
  action.
- Semantic inventory for a new landing receives the factual source page,
  opening control, and bounded predecessor transition chain. This context only
  disambiguates sparse frames; the current screenshot remains primary.
- Proactive return verification skips a newly registered State only when both
  `page_id` and `surface_kind` match the source. Same-page banners, filters, and
  local content variants receive no automatic return action; page-to-popup or
  page-to-dialog transitions remain independently verified even when the
  overlay inherits its host `page_id`.
- When the return judge identifies a visible exit control on a newly discovered
  State that still has other unresolved local controls, the framework persists
  that exit as `deferred_return` instead of executing it immediately. Frontier
  scheduling withholds it until the other local controls are resolved, then
  releases it as the final local candidate. This prevents return verification
  from consuming a non-reproducible functional surface.
## Current post-action semantic verification

For a visually changed, non-stateful frontier action, the default
`verify_navigation_effect=True` path now asks a read-only transition Observer to
compare the fresh before/after screenshots.  The Observer receives only the
activated control, fallible source/landing page labels, bounded control names
from the source Region and landing, and no graph ids or global graph
description.  Its `matched|mismatched|blocked|no_effect|uncertain` result is
mapped into the existing action-attempt outcome contract and persisted under
`evidence.transition_observer`.  Pixel change and destination State identity no
longer prove semantic success by themselves.  Stateful transactions continue
to use their structured before/after value and restoration contract.

The transition Observer performs at most three read-only judgments over the
same before/after screenshots; retries bypass the first response cache and do
not repeat the GUI action. If all three remain `uncertain`, the framework keeps
the attempt uncommitted, adopts the freshly observed landing as the live cursor,
and continues exploring that real surface. The source occurrence remains pending
but is withheld for the rest of that run, so it is neither immediately re-clicked
nor falsely retired. Exhausting all other work produces
`stop_reason=observer_unresolved`, not `frontier_empty`. This behavior uses
runtime scheduling state only and adds no VLM-facing field.
