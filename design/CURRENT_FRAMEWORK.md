# GUI-ReWalk 当前框架索引

最后更新：2026-08-02

本文只保存跨模块的当前真值和文档入口，不保存逐次实验历史。修改代码时先读本文，
然后只读“模块文档地图”中与改动相关的文档。历史证据位于 `design/changelog/`；除非
需要追溯旧决策或回归原因，否则不要求读取。

## 1. 当前主链

GUI-ReWalk 当前使用截图/VLM 主导的视觉路径：

```text
环境截图
  -> 当前 App / active surface 检查
  -> IdentityResolver: KNOWN | NEW | UNRESOLVED
  -> KNOWN 复用账本 / NEW 登记并映射 Region 目录
  -> 当前 active surface 的 Region 逐一定位与 function-entry 观察
  -> VLM Explorer 查看整页待选入口与框架反馈，自主选择一个 entry_id
  -> 实时目标重绑定 -> 独立 Click Reviewer -> 动作执行
  -> 实际落地页面识别、目标语义复核与 ActionEdge attempt
  -> VLM Explorer 选择下一处已知待办页面 -> verified Router 执行与反馈
  -> completion.json 完成证书
  -> 可选 capability synthesis 与 M13 visual collection
```

旧 A11y 图遍历、随机游走、ScenarioExecutor 和旧 scenario/atom/chain 运行主链已经退役。
环境 observation 以截图为主，动作仍由桌面输入或 ADB 执行。

### 1.1 身份优先与 Region 按需观察

- 新遍历只有在图中还没有任何节点时，才在根页面登记前执行一次有界 interruption 检测；命中后
  复用现有 InterruptionDismisser，关闭并重新截图。已有节点的 resume 与 hard reset 不重复执行
  这次启动检测，继续由正常 Page Identity 处理当前截图。
- 每张由点击、Router hop、Back、recovery 或 relaunch 产生的新截图，先经过唯一的
  `IdentityResolver`。结果为 `KNOWN(state_id)`、`NEW` 或 `UNRESOLVED`。
  规范化像素严格相同且唯一时直接命中；否则先把全部已登记 State 按稳定 `page_id`
  去重为 Page，使用当前完整截图、可用时的来源截图与点击入口，以及各 Page 已保存的
  名称和 Region 描述，一次筛出最多两个候选。来源截图只解释到达上下文，不参与身份匹配。
  每个候选随后仍由“登记完整截图 + 当前完整截图”的二分类裁判逐一确认。裁判先检查当前截图
  是否有不属于目标应用的临时前景内容；若有，返回 `is_interruption=true` 且不判断页面，框架
  立即调用现有 InterruptionDismisser，重新截图并从 Page Identity 重新开始。只有
  `is_interruption=false` 时，裁判才按共享“当前操作界面”定义分别识别各图最前方、实际接收操作的
  界面，只比较这两个界面本身并返回 `same_page=true|false`。两图共同可见的背景只作上下文，不能
  单独作为同页依据。该调用固定开启 thinking，其他 VLM 角色不随之开启。
  `same_page=true` 直接复用该候选 State；框架不再用 pHash、
  像素差、Region 数量或新的 Page map 二次否决。只有候选全部返回 false 时才登记 `NEW`。
- 页面身份发生在当前截图的整页语义观察之前。候选筛选只读取历史 Page 已保存的名称和
  Region 描述，不为当前截图先调用 `semantic_inventory`。筛选失败时只允许对一个有序
  兜底候选做二分类确认；若该确认也为 false，则结果为 `UNRESOLVED`，不能直接登记 `NEW`。
  有效 shortlist 中的候选全部被二分类排除后，才允许登记新 Page，并使用筛选同时给出的
  备用名称。备用名称应与已登记 Page 名称有清楚差异，但名称不是身份键；框架不按自然语言
  字符串是否完全相同追加截图复核或决定合并。
  模型调用失败、返回结构无效或候选截图缺失同样属于 `UNRESOLVED`。
- `KNOWN` 直接复用该 State 已持久化的 Region/控件账本，并把本次截图保留给
  Observer、Grounder 和后续 Region-local 工作；普通重访不再重做整页控件清单。
- `NEW` 默认只运行一次 Page map；该调用选择唯一 active interaction surface，并在其中
  划分候选 Region，登记名称和描述，不枚举按钮或输出坐标。不再追加
  `semantic_active_region_filter`。调度器基于最新完整截图逐一观察当前 active surface 中仍待观察的
  截图重新定位 bbox，再用“完整截图上下文 + Region crop”只发现
  `function_entries[{entry_id,target}]`；合法空数组同样完成该 Region observation。
- Page Identity 判定为同页后不会重新运行 Page map，也不会因为后续 Region 观察多发现一个
  区块而创建新 State。Region-local 观察只补充该已知 State 的入口账本，不能推翻页面身份。
- Region 定位/清单最多尝试三次。持续失败的 Region 保存为 `unresolved`，框架继续探索
  其他 Region 和其他 State，但最终必须以 `region_observation_unresolved` 停止，不能写成
  `frontier_empty`。完成证书也会拒绝任何 `region_lazy` 节点中的未完成 Region。
- `GUIWALK_REGION_LAZY_INVENTORY=0` 仅用于回退旧整页 semantic inventory 路径；正式
  semantic traversal 的当前默认值为 Region-lazy。fixture oracle 继续走确定性 fixture
  清单，不伪装成真实 VLM Region 观察。
- Region-local 只发现进入、切换、展开或解除限制的功能入口，不创建 capability，也不枚举
  已直接呈现功能中的字段、选项或执行控件。功能组合观察位于 `completion.json` 之后的可选
  capability enrichment；真实动作、结果验证、恢复和 `verified` 晋升属于采集/M13。
- 可滚动 Region 成功形成完整长图后，长图切片继续调用同一个
  `semantic_region_inventory` Region-local Prompt，并返回同一个
  `function_entries[{entry_id,target}]` 合同；不存在独立的长图控件语义 Prompt 或 VLM role。

## 2. 当前入口

| 入口 | 当前职责 |
|---|---|
| `gui_rewalk/run_visual_traversal.py` | 桌面、Android、Local HTML 的视觉遍历与单图 perception-only |
| `gui_rewalk/run_capability_synth.py` | 可选离线 capability 归一或旧图补录；不能替代真实动作验证 |
| `gui_rewalk/run_graph_quality.py` | 只读图质量检查与可选证据标注 |
| `gui_rewalk/run_visual_collection.py` | M13 capability-backed 视觉轨迹执行与落盘 |
| `run_local_visual.ps1` | 本地 VMware 桌面遍历入口 |
| `ops/pull_remote_run_evidence.ps1` | 白名单回收远端结果/日志；拒绝符号链接、超限证据与 `repo/OSWorld` |

当前支持 VMware/桌面、Android/ADB、Docker/OSWorld 相关桌面路径，以及用于快速诊断的
`local_html`。Dayline 与 Mingle 是仓库自带确定性 fixture，不是生产 App adapter。

桌面前台归属不依赖 accessibility tree：应用启动时绑定本次实际拉起的 X11 窗口 ID/PID，
遍历期通过 `_NET_ACTIVE_WINDOW`、`WM_CLASS`、PID 和 `WM_TRANSIENT_FOR` 判断当前窗口是否
仍属于目标应用。首次绑定在启动超时内进行有界系统轮询，覆盖窗口出现和 active-window 更新竞态。
前台归属不再回退截图 VLM。系统归属证据暂时不可用时，框架等待稳定后重读一次；仍不可用则
以 `focus_unknown` 失败关闭，不登记当前画面，也不据此执行 Back 或 relaunch。`local_html`
诊断环境没有独立应用窗口归属，因此显式关闭该检查。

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
| 跨阶段延期事项 | `design/GLOBAL_TODO.md` |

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
  解析或几何合同不合法时 fail closed。合同合法后，独立 Click Reviewer 同时接收未标注的当前
  完整截图和以候选点击点为正中心的固定大小干净局部图；局部图不画框或十字，边缘不足部分用
  中性灰补齐，中心像素始终表示实际候选点击点。Reviewer 从完整截图理解位置和页面上下文，从
  局部图确认中心点是否位于目标控件内。红框/点击十字只保留为供人排查的诊断 artifact，不发送给 Reviewer。
  只有 `accepted=true` 才能点击。
  Reviewer 明确拒绝时带其原因强制重新 grounding 一次并再次复核；Reviewer 不可用、回复非法或
  第二次仍拒绝都停止该动作。fixture oracle 等确定性定位不调用 Reviewer。点击后的 fresh landing
  仍独立验证真实效果，不能由点击前复核替代。
- 框架负责记录、稳定身份、覆盖来源、去重、Router、动作核验和完成证据；Explorer VLM 根据
  当前完整截图、当前 active surface 的全部待选入口，以及每个入口此前的定位/Reviewer/执行/落点
  反馈自由选择下一步，不再被要求按 Region 顺序或列表首项执行。框架先校验回复合同；无效引用或
  首次返回 null 时把具体问题反馈给同一个 Explorer 纠正一次，不替模型选择备用入口。有效选择仍须
  经过实时 Grounder、Click Reviewer 和 Transition Observer。除明确的
  `enabled=false` 直接形成节点局部 `disabled` 终态外，框架不根据 `type`、availability 或
  selected 猜测哪些普通目标值得点击；同一 State、同一稳定 Region 的非 stateful、可执行、无风险
  同组项只有在其中已有 source-local landing-verified CLICK 后，才由框架把剩余项结案为该代表的
  `covered`。`category=display` 由框架直接结案为
  `semantic_only`，`category=dangerous` 或任何非 `none` 风险形成执行前安全 veto，不再按控件
  名称硬编码。反向边探索不从完整 element candidate 表筛选或延后某个 `deferred_return`
  occurrence，而是直接在当前完整截图中提出一个可见目标或平台返回动作。当前页面本地入口处理完后，
  Explorer 还会从所有仍有待办的已知页面中选择下一处；Router 只负责按 verified 图执行这项选择，
  并把实际落点或失败事实留给后续判断。stateful 恢复、安全 veto、预算和失败关闭仍由框架强制执行。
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
- 非 stateful 动作发生可见变化后，Transition Observer 还会基于同一组动作前后截图返回最终
  `target`。名称准确或证据不足时必须原样返回；只有截图明确证明原名称错误时，框架才在提交前
  同步更新该 source element、Region/State 名称账本、portable selector 和这次未提交 attempt。
  原名称保存在 `evidence.transition_observer.original_target`，已经 committed 的 attempt 不允许改名。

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
- Explorer 每次接收最新完整截图、当前 active surface 中所有已观察 Region 的待选
  `function_entries`、各入口所在区域，以及此前的真实动作结果和框架失败反馈；只返回输入中已有的
  `selected_entry_id` 或明确的 null，并必须给出理由。Prompt-local `eN` 跨 Region 唯一，不复用
  Region-local 临时编号。是否已有完成证据由框架在调用前过滤；Explorer 不再输出
  `covered`、`semantic_only`、坐标、动作成功结论或完成结论。
- Region function-entry 元素携带 locator 在最新完整截图上重新绑定的实时 bbox。单目标 Grounder
  始终接收最新完整截图、选中 entry 的 `target` 和整图规范化 Region bbox，并始终返回相对完整截图的
  `0..1000` 坐标；不再裁剪 Region 或回映裁图坐标。Region bbox 只作为近似搜索提示，不是点击合法性
  边界。第一次定位回复被格式、坐标、目标确认或前景 surface 检查拒绝时，框架把具体状态、原因和
  已有原坐标反馈给 Grounder，绕过缓存用新的完整截图纠正一次；坐标越出 `0..1000`
  时不会调用 Reviewer。纠正结果几何合法后仍必须通过独立 Reviewer，Region 外的合法候选不再单独拒绝。
- Explorer 返回无效或未知 entry_id 时，框架把允许值和具体合同错误反馈给同一截图上的第二次判断；
  首次返回 null 时同样指出仍有待选入口，并允许模型根据前景遮挡或清单失真继续坚持 null。第二次仍
  没有可执行意见时，框架暂缓当前 State 的这些 Region，继续其他 State；其余 frontier 耗尽后再
  重试。重试仍失败才以 `explorer_unavailable` 保留未完成证书，不能把按钮伪装成已覆盖、缺失或 terminal。
- 当前页面没有本地候选后，Explorer 接收所有已知待办页面的人类可读名称、待办入口/Region 和既有
  route 失败事实，返回一个 prompt-local `pN`。Router 只执行该选择并报告真实落点；正常 live 路径
  不再由框架的“最近节点”决定探索方向。没有 Explorer route chooser 的确定性 fixture/兼容调用才
  回退旧 nearest 选择。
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
  Page 名称由候选筛选根据全部已登记 Page 描述生成有区分度的备用名称；框架不按名称字符串
  是否完全相等追加候选、复核截图、合并 Page 或重写旧名称。统一 IdentityResolver 的候选描述与
  成对完整截图裁判才决定是否复用已有身份。只有规范化像素严格
  相同且唯一的截图哈希匹配才可直接命中，pHash 不参与候选排序、筛选或合并。两图裁判围绕最前景活跃界面及其
  功能入口判断；临时消息、动态内容、时间、数据和轻微视觉差异不影响页面匹配。同一页面或同一
  独立滚动容器的不同视口位置仍是同一 operable interface，即使两图当前显示的是不相交条目子集；
  裁判比较持久页面/容器组织，而不是要求当前可见行相等。只有能由同一容器内滚动解释的差异适用
  该规则，新增前景 surface 或真正改变功能组织仍判为不同界面。
  Page Identity 返回 `same_page=true` 后直接复用该候选 State，不再用 Router 的 expected
  destination、首次进入来源 Page 或 route context 二次否决并拆出另一个执行 State。进入来源只
  属于边和实时导航栈，不参与改写视觉身份。元素账本中明确 `back=true` 的可见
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
- 已验证真实正向 `A→B` 后，只要没有与本次进入上下文兼容的 verified 直接 `B→A`，
  Reverse Edge Explorer 就在普通 frontier 之前调用一次。已有间接 `B→…→A` route 不能替代
  直接边。该中文两图 Prompt 同时接收 A/B 完整截图、两页自然语言描述、刚执行的可见入口和平台，
  只输出一个 `action` 或 `null`：优先选择图2中的可见 CLICK 目标；没有合适可见入口时才可选择
  Android `navigate_back` 或桌面 `PRESS Esc`。安全性不确定、可能提交/破坏状态或产生不可逆影响时
  返回 `null`；没有独立 Safety Agent，也不从完整 element candidate 表构造 `choice_id`。
- 可见目标由 latest-frame semantic Grounder 定位后 CLICK；平台动作直接投递。动作后统一走 fresh
  Page Identity。Reverse probe 会先把动作后的实时截图与触发本次 `A→B` 的精确操作前截图比较；
  `same_page=true` 时直接复用 A，不拿 A 的 canonical/首屏截图重新否决。未命中时再走普通
  IdentityResolver 识别实际落点。真实落到 A 写普通 `B→A`，落到 C 写普通 `B→C`；`reverse_probe` 只是
  provenance/evidence，不产生 ReturnEdge/RecoveryEdge 类型。`effect_kind` 继续使用正式的
  `peer_navigation|return|dismiss_overlay` 与必要的 `route_context`。
- 可见反向目标一旦 landing-verified，就结清 B 上唯一同名的 source-local 控件 occurrence。
  若 Region-local observation 在 probe 之后才发现该控件，调度阶段从同一条 committed、
  landing-verified reverse attempt 补做结清；不会再把它送给普通 Explorer 或建立第二条重复边。
  平台 Back/Esc 没有可见控件 occurrence，只保留普通边。
- Prompt 返回 `null` 时，只在触发它的 forward attempt 的 `evidence.reverse_probe` 记录
  `candidate_not_found`。一旦接受具体 B 上动作，框架在 grounding/`env.step()` 前建立
  `B→unknown` probe attempt，并以 `trigger_forward_attempt_id/intended_target` 关联 forward
  attempt。grounding failure、dispatch unknown、no-effect、身份未知和实际落点都原地更新该
  attempt；只有 committed 且 landing-verified 的真实转移进入 `routing_graph`。
- 恢复到被探测页面后必须用当前截图刷新正式 registration，不能让刚才反向落点的旧 Region
  证据进入下一轮 reconcile。return 探测失败时先做一次有界 on-app 恢复；只要恢复画面能正式
  登记，就从该实际 State 继续。只有恢复后仍 off-app、无截图或无法登记时才停止。
- 反向可见目标定位失败记为 probe attempt 的 `grounding_failed`，当前 B 未改变且不建 topology；
  `dispatch_unknown` 表示动作可能已经投递，禁止补偿点击或平台 Back。fresh identity 仍为 B 时
  记 `no_effect`；身份未知时不伪造来源落点。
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
  Region 对应模型，也不为每次滚动建立 ActionEdge attempt 或动作截图目录。若首滑后该语义框失去纵向连续性，框架只用首滑前后像素检查与其纵向相邻的
  上方 Region；只有更大的候选框恢复可信共同位移时，才把它作为本次物理滚动视口继续采集。
  若语义框把固定的顶部/底部交互框架与内部移动内容一起包入，框架同样只用首滑前后像素识别固定
  边带；仅当去除边带后的内容恢复强纵向位移时，才把该内部范围作为物理滚动视口。
  拼接完成后会按首次语义边界裁回目标 Region，因此相邻标题/功能区不会进入该 Region 的长图或
  元素账本。固定 Region 保留首屏裁剪；可滚动 Region 复用 `stitch_region_crops()` 生成长图，
  未经运动证据确认的整屏 composite、固定侧栏和相邻区块不能作为 Region 图像来源。
  真实 Android 截图先按框架已知的状态栏/导航栏边界收紧 Region crop，系统手势条不得进入拼接序列。
  每个明确 `scrollable=true` 且已定位的 Region 按区块逐一滚到底、恢复该区顶部并独立拼图；一个
  页面可登记多个互不相同的可滚动 Region。完成的 Region 长图先切成有重叠的连续视图，每次最多
  4 张交给同一个 Region-local inventory VLM；短图仍只需一次调用，超长图按顺序分批并在框架侧
  按 `target` 合并去重。每批仍只返回 `function_entries[{entry_id,target}]`，不枚举所有控件或
  预测用途、效果、状态和安全分类。任一
  批请求失败或输出无效时，整张长图登记为 `perception_unavailable`，不得用已返回的局部批次完成
  该 Region。各批次不传递或生成 group；密集重复实例压缩遵循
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
- `retry_semantic_scroll_audit()` 只用 incomplete Region 子集执行补审，写回时按稳定 `region_id`
  替换这些 Region 的 block、元素和长图；未参与补审的 Region、元素和 `observation_status` 原样
  保留。整页元素重新编号后，所有 Region 的 `element_ids/element_names` 一并刷新，避免局部更新后
  留下悬空引用。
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
- 正式 Region-local 首屏观察和长图观察都只发现功能入口，不枚举当前功能内部的状态控件，
  因而不输出 `state/state_effect`。旧整页 semantic inventory、旧缓存和 fixture 的完整状态字段
  继续兼容，但不改变正式 Region-lazy 合同。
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
- 旧整页回退中，同一 `group` 内互斥且可逆的状态选项会同时冻结本次 probe 选项与原选中选项；
  恢复必须重新选择原选项，不能把“再点一次 probe 选项”误当成通用逆操作。正式 Region-local
  首屏与长图观察均不生成 group。
- completion 对 `function_set` stateful 控件要求带 `mutation_id` 的 probe/restore 事务证据；
  `data_only` stateful 控件可由 committed、landing-verified 的本地变化 attempt 结案，不能因为它没有
  功能集合 mutation 而误判为无执行结果。

### 4.3 数据与输出

- 权威图格式为 `graph_schema_version=3`。动作事实保存在
  `action_edges[].attempts[]`；`routing_graph` 是 verified attempts 的派生只读视图。
- 节点证据位于 `node_artifacts/<state_id>/`，核心文件为 `screenshot.png`、
  `elements.json`、`state_meta.json`，可带 capability 和 Region 图像 sidecar。
- 每个真正投递的语义动作 attempt 保存操作前后的完整截图，路径为
  `action_attempts/<页面描述>__state_<短ID>/<区块描述>__region_<id>/<元素描述>__element_<id>/<attempt_id>/{before,after}.png`；
  相对路径写入对应 `action_edges[].attempts[].evidence.screenshots`。目标定位前若发生内部滚动，
  `before.png` 取滚动完成后的实际点击前画面；滚动手势本身不产生这里的 attempt。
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
  当前选中和非导航控件不会显示为“待补点”，同名按钮也不跨 State 推导跳转。Region-lazy
  元素没有持久 bbox 时，Viewer 只从同一运行已接受的 target-grounding 证据恢复元素框；
  reverse probe 等没有 durable element 的 verified action 仍按来源 State 显示，并直接标出
  同名 verified 边数量。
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
- `--no_return_path_verify`：调试时关闭已验证正向边后的 Reverse Edge Explorer 与恢复；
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
- Page Identity 的二分类结果现在直接决定是否复用 State：`same_page=true` 不再经过
  Region 或像素启发式二次判定。这会主动折叠同一可操作页面上的持久内容变化；是否需要
  独立 Variant 只能由未来明确的 State 身份合同重新引入，当前遍历不会自行猜测。
- 2026-08-01 的真实 Calendar 运行曾出现 Page Identity 把日历管理下拉菜单与应用主菜单判为
  `same_page`：模型明确看见两个前景操作界面不同，却按共同月历背景合并。两图裁判现已直接复用
  共享“当前操作界面”定义，明确只比较两个操作界面本身；相同背景不能单独作为同页依据。原错误
  截图上的真实 `qwen3.7-plus` 独立回放已连续 3 次返回 `same_page=false`。重新部署后的 Calendar
  运行在到达这组菜单前即因另一项 Grounder crop 坐标换算错误停止，因此尚无该场景的实时验收；
  不能用 Region、菜单名称或固定位置硬编码兜底。
- 2026-08-02 Calendar 实时运行曾因 Grounder 不遵守 crop 坐标基准而误点 GNOME 顶栏。对同一截图、
  同一 `+` 目标进行 3+3 次真实 `qwen3.7-plus` A/B 后，Region 裁图为 1/3，完整截图为 3/3；当前
  Grounder 已删除裁图和坐标回映，统一使用整图坐标。重新部署后的 Calendar 运行中，月视图 `+`
  以整图 `[96,50]`、周视图 `+` 以整图 `[95,49]` 正确打开 New Event Dialog，Reviewer 均接受，
  证明本次整图坐标修复在真实遍历入口上生效；该运行随后因下述 Page 候选问题停止，未形成完成证书。
- Page 候选仍按由页面名称生成的 `page_id` 合并为一份代表截图。2026-08-02 Calendar 运行时，候选
  Prompt 曾明确允许备用名称重复，提醒时间下拉层与 New Event Dialog 因而都被命名为
  `New Event Dialog`；候选阶段丢掉了已登记对话框截图，随后重复登记
  `882567677772705a-2`。当前 Prompt 已恢复“备用名称应与已登记 Page 有清楚差异”，且不恢复依赖
  自然语言字符串完全相同的事后检测。重新部署后的 Calendar 遍历在进入候选阶段前因下述清障
  错误停止，因此尚未取得真实命名结果。
- Page Identity 发现应用外横幅后调用 InterruptionDismisser 时，原横幅可能已自然消失。2026-08-02
  Calendar 运行中，清障的新截图只剩应用自己的 New Event Dialog，Dismisser 却继续把它当临时层并
  点击 `Cancel`，关闭了刚打开的真实功能页面。运行已立即停止；当前清障路径还缺少“最新截图中原
  interruption 是否仍存在”的重新确认，不能把这次运行算作 Page 候选或命名修复验收。
- verified 图不完整时，Router 会尝试 Back、重规划和 relaunch，但不能凭猜测补边。
- 可逆状态事务不会把历史 State 中保存的按钮对象借给当前 State。恢复候选必须是当前已登记
  Variant 自己的元素，并与事务冻结的控件身份、状态轴和安全证据一致；若 Router 纠错后只有
  另一个等价 live Variant 可达，该 Variant 可以承接恢复。对同一 toggle，当前值还必须是
  变更后的值，不能在已经回到 baseline 的历史 Variant 上再次点击。
- 旧的框架主线已保存为提交 `77ea54ed`；Qwen 主导入口与目标页面选择的当前改动位于
  `codex/qwen-led-exploration`。这一阶段仍由上游 Region 观察决定候选范围，Qwen 不能自行提出清单外
  的可见目标；同时 Reverse Edge Explorer 仍是正向边后的独立流程。两项是否继续合并到同一个自主
  判断循环，需要真实遍历证据，当前离线合同测试不能视为 live 验收。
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
- 2026-08-02 Qwen 主导 Calendar 运行已验证全页入口选择、失败反馈输入和跨页方向选择进入真实主链，
  但在 Week 长图入口合并后暴露 Variant 更新顺序问题：registration 先直接把 graph node 改成新的
  Variant，live-sync 因而看不到 old→new 变化，既有 action edge 仍保存旧 target Variant，最终被
  一致性断言拒绝并以退出码 `1` 停止。该错误没有造成误点，唯一运行容器已释放；修复前不能把本阶段
  表述为完整遍历通过，证据位于 `artifacts/qwen_led_calendar_live_20260802_153821/`。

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

## 9. Reverse Edge Explorer 合同（2026-07-30）

- Reverse Edge Explorer 是 forward attempt 触发的高优先图补全策略，不是特殊返回边。
  它只面向本次来源 A 探查一个直接 `B→A` 动作；已有间接 route 仍需探查，已有上下文兼容的
  verified 直接边才跳过。
- 一个中文两图 Prompt 在当前截图中优先选择可见 CLICK 目标，没有合适可见入口时才可选择当前
  平台返回动作；无法可靠执行时返回 `action=null`。Region-lazy 与旧整页感知共用这一合同，
  不再存在固定 Back/Esc、完整候选表、`choice_id`、`NO_ACTION/DEFER` 或 `deferred_return` 分支。
- 具体动作在执行前建立 `B→unknown` attempt。CLICK 仍需 latest-frame grounding；所有动作都由
  fresh identity 确定实际落点。反向动作返回后的截图先与 forward attempt 的精确操作前截图做
  Page Identity；命中便复用 A，未命中再进入普通候选识别。图只保存普通 verified ActionEdge，
  失败只保留 attempt evidence。
## Current post-action semantic verification

For a visually changed, non-stateful frontier action, the default
`verify_navigation_effect=True` path now asks a read-only transition Observer to
compare the fresh before/after screenshots.  The Observer receives only the
selected visible `target`; it does not receive source/landing summaries,
`control_purpose`, `expected_immediate_effect`, graph ids or global graph
description. It returns the final visible `target`, `observed_outcome` and
`relation_to_target=related|unrelated|no_relevant_change|uncertain`, which are
mapped into the existing action-attempt evidence and persisted under
`evidence.transition_observer`. The Observer must echo the original target when
the name is accurate or the screenshots do not prove a better one. A proven
correction replaces the source element and uncommitted ActionEdge selector before
commit; the original name remains in the attempt evidence. Pixel change and
destination State identity no longer prove semantic success by themselves.
Stateful transactions continue to use their structured before/after value and
restoration contract.

The transition Observer performs at most three read-only judgments over the
same before/after screenshots; retries bypass the first response cache and do
not repeat the GUI action. If all three remain `uncertain`, the framework keeps
the attempt uncommitted, adopts the freshly observed landing as the live cursor,
and continues exploring that real surface. The source occurrence remains pending
but is withheld for the rest of that run, so it is neither immediately re-clicked
nor falsely retired. Exhausting all other work produces
`stop_reason=observer_unresolved`, not `frontier_empty`.
