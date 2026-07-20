# GUI-ReWalk 当前框架索引

最后更新：2026-07-20

本文只保存跨模块的当前真值和文档入口，不保存逐次实验历史。修改代码时先读本文，
然后只读“模块文档地图”中与改动相关的文档。历史证据位于 `design/changelog/`；除非
需要追溯旧决策或回归原因，否则不要求读取。

## 1. 当前主链

GUI-ReWalk 当前使用截图/VLM 主导的视觉路径：

```text
环境截图
  -> 当前 App / active surface 检查
  -> 页面区块与元素感知
  -> Page@Variant 登记与滚动覆盖
  -> 框架去重后的 source-local frontier -> VLM Explorer 选择平台动作
  -> 实时目标重绑定与动作执行
  -> 实际落地页面识别与 ActionEdge attempt
  -> verified routing graph / Router 恢复
  -> completion.json 完成证书
  -> 可选 capability synthesis 与 M13 visual collection
```

旧 A11y 图遍历、随机游走、ScenarioExecutor 和旧 scenario/atom/chain 运行主链已经退役。
环境 observation 以截图为主，动作仍由桌面输入或 ADB 执行。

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

Android 环境在目标 serial 不在线时会先重建本机 ADB daemon；实时截图失败时只执行一次有界的
`kill-server -> start-server -> 等目标重连 -> 重连 controller -> 重试截图`。该恢复不重置宿主机
网卡、DNS、代理或模型 HTTP 连接；目标已经在线时启动阶段不会例行重启 ADB。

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
  durable element ledger 与 landing live inventory 是两个合同，动作验证只读后者。
- 模型回复中的数组顺序、临时元素编号、`category` 和 UI `type` 都是本轮观察结果，不是
  持久身份。稳定元素 ID 由框架按 Page/surface、Region、规范化名称、group 和 state key
  对齐后分配；重访时分类或类型抖动只能更新同一个元素，不能制造新元素。capability 只引用
  对齐后的 canonical element ledger，不能引用模型本轮的临时编号。
- 正式 semantic inventory 只要求当前 Page/surface、block role 和每个可操作目标的简短名称；
  不要求模型输出持久 ID、类型、类别、enabled、风险或预测目的地。历史/fixture 可保留这些
  可选字段，但不能让它们改变由框架冻结的元素身份。
- 单目标点击前 review 只检查当前完整截图上的实际点击像素，确认它位于目标中能够触发目标动作
  的区域；不再复核或回写 `enabled`、权限、风险、类别和类型。首次拒绝仍把简短原因交给
  grounding 重定位一次。真实效果由点击后的 fresh landing 证据负责。
- 框架负责记录、稳定身份、source-local 覆盖、去重、Router 和完成证据；Explorer VLM 根据
  当前截图和“已探索/待探索/实际结果”的简单清单自由选择下一步。框架不根据 `type`、
  `category`、`enabled`、selected 或 group 猜测哪些普通目标值得点击，只保留明确的不可逆/
  会话破坏安全 veto。
- 共享菜单、对话框等 surface 可以复用同一个 Region/功能定义；当最前景界面提供自己的一组
  功能入口时，以该活跃界面自身命名并登记为独立 Page@Variant 点。依赖进入路径的返回目标由
  source-local attempt/route context 保存，不把不可操作背景写入活跃界面身份。
- semantic inventory 必须先直接从整张实时截图确定最前景、当前可操作的 active surface，再在
  该 surface 内划分 block 和枚举元素；小面积 popup/dialog 也优先于大面积背景页。背景只可用于
  理解宿主页，不得进入本轮 block/元素清单。若回复仍出现顶层 surface 与 block 内容自相矛盾，
  框架用同一整图要求模型重新作一次 active-surface-first 判断；仍矛盾则丢弃本帧，不根据 block
  角色提升、裁剪或登记 surface。
- 只有真实动作、明确 target、`committed=True` 且 `landing_verified=True` 的 attempt
  才能进入 verified routing view，并把 capability 从 `discovered` 晋升为 `verified`。

### 4.2 遍历与恢复

- frontier 只删除框架可证明已经完成的 source-local occurrence、已有 verified direct edge 的
  occurrence、终止失败项和明确不可逆/会话破坏项；其余目标交给 Explorer VLM 选择。
- 每次 pointer action 都必须在当前帧重新绑定目标；缺失、歧义、越界或复核失败时
  fail closed。
- Router 重放语义控件时，若当前 State 刚完成实时登记，必须从该帧的元素集合选目标而不是
  节点累计的历史元素集合；稳定 Region 命中优先，Region 映射抖动时只允许使用当前帧唯一同名
  控件，再由 grounding 证明实时点击位置。
- Router 沿 verified 边和从同一共享 Region 得到的唯一目标预测做等步数规划；预测边可执行，
  但在当前来源/进入上下文真实点击并验收前不算 verified。每一跳都独立识别实际落地页面。页面身份回调接收
  当前 observation 和 source 上下文，但不接收最终导航目标；先判断 source 本身及其全部
  verified 前驱/后继，配不上再扩展为所有已登记页面。候选先按稳定 Variant 去重，再只保留与
  当前 VLM 页面名称相同的候选；名称唯一时才把该候选完整截图与当前完整截图交给页面裁判。
  页面候选不再制作 atlas，也不向裁判暴露页面名、区块、元素列表、持久 ID 或动作预期。
  新界面与旧界面撞名时，单独以两张完整截图重写两者的可读功能名称；内部 Page/Variant/State
  身份保持不变。后续感知会收到已登记可读名称并优先原样复用。只有规范化像素严格相同且唯一的
  截图哈希匹配才可直接命中，pHash 不参与候选排序、筛选或合并。两图裁判围绕最前景活跃界面及其
  功能入口判断；临时消息、动态内容、时间、数据和轻微视觉差异不影响页面匹配。
  候选仍未命中，Router 会把同一张实时 on-app 截图交给普通登记路径；登记成功后的实际 State
  才是该动作的落点，并据此修正边和重规划。只有动作未投递、画面 off-app/缺失或登记感知失败
  才保留为路由失败。
- Back 是平台级虚拟导航动作，不是伪造的 Region 元素；只有实时落点被识别或成功登记后才记录
  return/dismiss-overlay 边。
- Router 返回结构化的 `RouteResult`（状态、实际落点、失败类型和是否投递动作）。单次路由
  失败只把目标加入本轮临时冷却；新图证据会清空冷却。仍有冷却目标时必须以
  `routing_incomplete` 停止，不能伪报 `frontier_empty` 或永久标记节点不可达。
- 若硬重启已确认真实根节点，但重放目标在当前帧缺失而没有执行，`RouteResult` 必须保留该根节点
  作为实际落点；上层从真实根节点继续并冷却目标，不能把“目标未点”误写成“页面未知”。
- 普通安全点击首次到达新 Page 后，默认把前一页截图、当前页截图、刚执行的动作以及当前页
  有界安全控件交给页面身份模型。模型只能选择平台 `BACK`、点击某个候选控件或 `DEFER`；
  Router 只在实际落点通过身份确认后记录 return 边，再沿 verified 图恢复到新页。被选中的返回
  控件也只有在返回验证成功后才计入覆盖。表单、输入、拖拽、状态开关、restore 和高风险动作
  延期验证。
- 恢复到被探测页面后必须用当前截图刷新正式 registration，不能让刚才 return 落点的旧 Region
  证据进入下一轮 reconcile。return 边已验证但目标恢复失败时，从已确认的实际 State 继续并
  临时冷却目标；只有实际落点仍未知或动作投递不确定时才停止。
- 返回探测在点击前定位失败属于 `not_attempted`：当前目标页没有改变，框架不建边、延期该探测
  并继续；它不与已投递但身份未知的动作混为一类。
- 若模型选择平台 `BACK`，但动作已投递、身份确认仍停在当前目标页，且候选清单中只有一个
  与来源页语义一致的可见返回控件，Router 可改用该控件再验证一次。若 Back 落到第三页、候选
  不唯一或目标语义冲突，则不得盲点回退控件。
- 按钮集合的快速页面匹配会尊重显式 `selected:*` 主导航状态；两个候选同时存在选中态且值
  不同时不得仅凭共享导航按钮合并，避免 Explore/Me 一类页面串页。
- relaunch/hard reset 必须采用实际 on-app 截图：候选身份未命中时走普通实时登记，能合并则采用
  旧 State，不能合并则建立真实恢复起点。off-app、画面缺失或实时登记失败仍然失败关闭；状态型
  动作的变更结果未知时继续使用独立的 fail-closed 事务约束。
- `frontier_empty` 只是调度停止原因，不等于完成。只有 `completion.json` 的全部检查通过
  才能称为 `certified`。
- Region、元素 UID 和全局 memory 只用于识别“这是同一种控件”，不能替代来源状态上的动作
  证据。共享控件必须在当前来源状态存在 verified direct edge 后才算该来源已覆盖；resume
  同样只从 `action_edges` 恢复 visited，不能把另一状态的同 UID 成功传播过来。
- Router 重放长页面中的控件时会先把当前落点恢复到 canonical top，再把已记录步数作为深度提示
  重放；若实时帧仍未出现目标，只允许有界追加滚动并逐帧重新定位，不使用历史坐标。overlay
  发起的返回若真实落到同一 `page_id` 的裸宿主页，可把该实际宿主页记为返回落点，再从那里恢复
  overlay；不能伪装成返回到了原 overlay State。模型选择的专用
  返回控件若命名了别的目标页（例如当前来源不是 Home 却选择 `Back to home`），必须延期而
  不能伪造返回边；通用 Back/Close/Cancel 仍可正常验证。
- 滚动深度由发现时实际使用的平台滚动原语定义；桌面发现、恢复和回放统一使用 OSWorld
  wheel step，移动端统一使用触摸 swipe，不能用另一平台的距离解释同一个 `scroll_steps`。
- active surface 明确报告 `surface_scrollable=false` 时不得发送探测滚动。允许滚动的 surface
  每次滑动后必须先用新截图重新确认 page、surface kind 和选中主导航仍属于原 surface，再合并
  元素或长图帧；身份变化的帧立即丢弃，记录 `surface_changed` 且不得在新页面执行反向滚动。
- stateful 动作的 `before_value` 在点击前冻结为本次事务快照；落地登记可以用实时观察刷新
  canonical element 的当前值，但不能反向覆盖该事务的 before 基线。效果判断、mutation ledger
  和 restore 必须比较冻结的 before 与 fresh landing 的 after。

### 4.3 数据与输出

- 权威图格式为 `graph_schema_version=3`。动作事实保存在
  `action_edges[].attempts[]`；`routing_graph` 是 verified attempts 的派生只读视图。
- 节点证据位于 `node_artifacts/<state_id>/`，核心文件为 `screenshot.png`、
  `elements.json`、`state_meta.json`，可带 capability 和 Region 图像 sidecar。
- 滚动完整性由 `scroll_ledger` 的 static/bottom/top 证据表达；预算耗尽、unknown、
  off-app、`surface_changed` 或恢复失败不能算完整。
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

- 正式遍历只使用 Qwen bbox-free semantic inventory，点击时再做单目标 grounding；入口不再
  暴露 YOLO/OmniParser、SoM 或一次性名称+坐标 inventory 模式，也不会向它们回退。

- `--vm_provider local_html --html_path <file>`：无 VM/AVD 的固定视口截图与像素动作后端。
- `--fixture_oracle_inventory on|off`：仅限 Local HTML，跳过 inventory/block 相关模型步骤。
- `--fixture_oracle_grounding on|off`：仅限 Local HTML，跳过目标 grounding/review。
- `--vlm_response_cache <dir>`：默认关闭；仅在角色、模型设置、prompt 和图像内容完全一致
  时复用原始模型回复。
- `--no_return_path_verify`：调试时关闭安全新页面的模型引导 return-and-restore 返回路径验证；
  默认开启。
- block-first inventory 仍是 perception-only、显式启用的研究实验，不改变默认遍历。
- `--inventory_repair_from <elements.json>`：perception-only 漏项补审实验；把保存的首次清单和
  同一截图交给模型，只输出缺失或被次要状态文字错误命名的可见控件，不改变默认遍历。

这些开关可以隔离遍历逻辑、感知和 grounding，但 fixture/offline 结果不能写成 Android、
真实设备或真实 VLM 的 live 验收。

## 6. 当前全局风险

- `visual_engine.py` 仍是大型编排器；继续拆分时必须保持动作事务、Page/Variant、Router、
  resume 和 completion 合同一致。
- 页面身份仍依赖模型判断；局部邻居无法匹配时会扩大到所有已登记页面，最终仍可返回
  `NEW`/未知并 fail closed。
- verified 图不完整时，Router 会尝试 Back、重规划和 relaunch，但不能凭猜测补边。
- 当前工作树包含较多研究改动；跨机器复现仍依赖有意识的提交整理。
- fixture、离线测试和保存截图只能验证各自范围；桌面 VM、Android、真实模型和完整遍历
  需要分别报告证据。
- 最小 inventory 不提供通用风险判断；当前只保留框架已有的明确不可逆/会话破坏 veto。
  对真实应用的高风险自由探索仍需要单独的安全策略，Local HTML fixture 的 certified 结果
  不能替代这项 live 安全验收。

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
- Verified native return recipes are persisted on the edge and are replayable by
  Router. A predicted source mismatch updates the edge to the recognized actual
  landing. If candidate identity returns unknown, the same fresh on-app frame is
  passed through ordinary registration and the resulting actual State corrects
  the edge. A no-effect, off-app, missing, or unregistrable landing does not
  invent a return edge.
- Semantic inventory for a new landing receives the factual source page,
  opening control, and bounded predecessor transition chain. This context only
  disambiguates sparse frames; the current screenshot remains primary.
- Proactive return verification skips a newly registered State only when both
  `page_id` and `surface_kind` match the source. Same-page banners, filters, and
  local content variants receive no automatic return action; page-to-popup or
  page-to-dialog transitions remain independently verified even when the
  overlay inherits its host `page_id`.
