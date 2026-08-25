# 提示词与状态栏

## 静态系统提示

主 Agent 系统提示只说明最终产物、页面清点顺序、Region/Element 边界、ElementOperation/RegionOperation owner、三种处理方式、动作证据和安全边界，
附短正反例。另有两个窄角色：纯文字 Page Resolver 只比较来源/邻居/全局 PageCard 与当前落地事实；Region Reviewer
把稳定的身份与操作复用原则放在自己的系统提示中，用户消息只传本轮 shortlist 区块数据。
三个角色都不写应用、页面或具体控件专用规则。输出 JSON Schema 随各自静态前缀发送，便于复用缓存。Region Reviewer 同时看到
当前/候选 Variant 编号、本 Variant 的本地 Operation 和两张完整截图。候选 Operation 另有最小的 `verified_result`：
只在候选代表 State 的真实成功动作已由前后图结算时出现。它是 `reuse_level=result` 的必要证据，但不是
`reuse_level=identity` 的前置条件，也不是主 Agent 每轮上下文的一部分。
Reviewer 对 Operation 先建立“owner scope + 动作 + direction + 作用对象 + 直接效果”的语义签名；ElementOperation 不与 RegionOperation 配对。业务变更命令的对象不同就不配对，不能把不同
对象的 Add/Save/Delete 抽象成通用确认；只关闭当前同层表面的 Cancel/Close/Back 在直接效果一致时可以共享。
常规 Region 判断只有一次批量 Reviewer，不再追加窄审计调用。主 Agent 和 Reviewer 都把 Region 定义为共享局部上下文和变化边界的功能组件；
控件数量不是边界判据，因此单按钮主要表面可以是完整 Region，而无独立边界的重复列表成员仍只是列表 Region 的 Element。Reviewer 同时输出组件关系与显露因果，runtime 对二者组合做原子校验。
Page Resolver 完全不收截图或 Region 编号，只看紧凑文字事实并输出 `same_page/different_page/uncertain`；它不做动作规划、
成功审核或 Region 合并。共享应用外壳不是同页证据，主要功能对象与核心工作才是 Page 边界。
主 Agent 若偶发把实际回答包在 `type=object + properties` 外壳中，适配器解开一层后仍调用完全相同的
`parse_turn` 合同；只有内层本身是完整合法回答才接受。真正的字段定义 Schema、缺字段对象或错误动作不会被宽松修复。

Resume 的 Page/State 两阶段各有一个只看当前图和紧凑文字卡的 candidate shortlist，输出最多两个已有 ref；它们不做
identity。Page 阶段随后复用已有 Page-only Identity specialist，只接收 shortlist 的最多两个代表截图；known 映射到既有
`page_ref`，new 交给普通登记，uncertain fail closed。State locator 同样只接收 shortlist 的最多两个 State 截图并返回
`known state_ref|unresolved`。这些启动调用不接收当前任务、动作历史或路由，也不进入普通每轮 Prompt。

## 动态输入

每轮用户消息只包含：

- 最新截图；有待结算动作时再加动作前截图；
- 代码生成的状态栏；
- 当前任务；
- 当前页面已登记内容；
- 已知 Page/State 身份；只在当前任务不在来源 State、确实需要路由时才附带页面连接；
- 当前任务最近六条已结算动作；
- 有待结算动作时，按该 Attempt 精确 `action + target` 召回的最多三个其他开放 CanonicalOperation（若有）；
- 上一轮一个具体合同错误（若有）。

完整页面清单保存在账本，不在每轮重复输出。待结算动作单独展示，也不进入最近动作造成重复。
主 Agent 不消费 Region Reviewer 的候选卡片，因此该数据不再每轮发送；Region 复用仍由独立 Reviewer 负责。页面滚动调查在首帧后只补报增量结构，避免为离屏事实重复生成 token。
同一 known State 一旦 `survey_complete=true`，后续回访只补充新事实，不能改回 false；框架会保留完成状态并继续原 Operation。
操作任务的当前位置只增加来源 State 及其所属 Page 的编号和名称，供主 Agent 路由和回填已知状态；不复制来源页清单。
派发目标不仅要在最新截图中可见，还必须能直接接收交互；打开的菜单或模态弹层仍在前景时，即使背景控件未被几何遮挡，
主 Agent 也先以 `recover` 和空 Operation 编号关闭临时层，原任务保持未结算，下一轮再执行。
主 Agent 的页面清单不含持久区块编号；Region、Variant、本地 Operation 和 canonical Operation 编号由框架分配，
跨页复用由区块身份模块单独判断。当前页面回显同时给出 `variant_ref`、本地 `operation_ref` 和
`canonical_operation_ref`，但主 Agent 执行动作仍只引用当前任务的本地 `operation_ref`。
顺路候选不改变这一执行绑定：主 Agent 只在 `previous_action.satisfied_operation_refs` 中引用框架当轮给出的 canonical ref；
runtime 要求真实 Attempt success、target 未更正且 ref 属于候选，再关闭候选逻辑任务。没有候选或没有直接前后图证据时
该数组为空；这不增加模型调用，也不切换当前任务。
Codex 结构化输出的严格 Schema 要求每个 object property 都列入 `required`，且不接受数组上的
`uniqueItems`。因此 Codex adapter 只在深拷贝的主 Schema 中把 `corrected_target` 与
`satisfied_operation_refs` 补为 required；共享 Qwen Schema 继续允许两者省略。数组最多三项和
去重仍由 `parse_turn()` 确定性校验，不依赖传输层 Schema 放宽语义合同。
除操作 target 保留截图原文和区分功能所需的最小上下文外，名称、摘要、策略和理由用中文。
创建、提交、保存、删除或修改业务对象时，target 必须同时写出动作和作用对象；通用按钮原文不能替代功能语义。
静态提示明确滚动 `direction` 是要查看的内容方向：`down` 查看下方内容，`up` 查看上方内容，不使用手指滑动方向解释。
所有直接作用于当前界面的 click、input、hover、long press 和 scroll 都必须携带最新截图中的 `point_1000`；
只有不需要视觉落点的 Back/Wait 可以为空。RegionOperation scroll 也不能因 owner 是 Region 而省略调查区域落点。
普通纵向列表的 RegionOperation 以 `record` 登记；清点阶段需要的滚动由 `purpose=survey` 和空 `operation_ref` 执行，
避免清点完成后再次调度相同 up/down 能力。会改变功能结构的横向翻卡/分页仍可 `explore`。
`handling=survey` 是把动作 purpose 混入 Operation 分类的常见错误；合同层只对普通纵向 Region scroll 将其窄归一为
`record`，横向 scroll 和其他非法 handling 仍拒绝，避免吞掉有功能结构意义的模型判断。
survey scroll 只有在最新截图存在内容截断、滚动条、连续内容延伸或部分相邻内容证据时才允许；完整静态视图首帧
直接 `survey_complete=true`，不为了猜测隐藏交互执行探测动作。完成清点的同轮 `action=null`；未完成时只附带有截图
证据的 `survey/recover`，不猜测功能操作。
若模型仍在 `survey_complete=true` 的报告上附带动作，Qwen 适配器保留调试记录中的原始回复，但在解析前把动作归一为
`null`。该互斥分支不触发格式重试，猜测动作也不会进入运行时或设备。
系统提示中的“已知页面”只以本轮输入的页面图为准，不允许主 Agent 用应用常识把尚未登记的主要页面导航
降为 `record`；目标 Page 不在图中时必须保留为 `explore`。系统提示用一个与目标应用无关的短主导航正例
区分“当前已登记页面”和“模型知道但图中尚未登记的页面”，不新增应用专用规则。

## 状态栏

状态栏不是历史副本，只保存会直接约束下一步的控制量：当前位置、系统前景判断、当前任务、主 Agent 最新一句策略、
当前任务尝试次数、待结算动作和一个具体纠正。策略覆盖旧策略，不累积成长文。
runtime 记录上一轮模型上下文的 `task_id`；Scheduler 切换到另一个本地 canonical binding、其他任务或无任务阶段后，
上一任务产生的任何“必须修正”及动作拒绝计数都会清除。同一 task 连续轮次的纠正继续保留。拒绝预算释放任务时，
失败原因保留在 event/gap，不作为下一任务的纠正。
Task-scoped 的策略、最近动作/结果、pending action 和拒绝只投影当前 task；当前截图位置、已登记 Page/State/Region/Operation
及 verified 有向图仍是共享事实。尚未存在 task 时产生的初始化/Scope/首次 survey 纠正属于当前屏幕阶段，可传给随后创建的
首个 survey task，不视为旧任务历史。
每轮另用一行状态相关合同明确：`app_scope=target_app` 时 `screen` 必须非空并描述最新截图；有待结算动作时
`previous_action` 必须结算该精确编号，没有待结算动作时必须为 `null`。该行不复制历史，只消除模型在两个互斥分支间猜测。
同一操作任务连续收到动作拒绝时，状态栏另显示当前次数和四次上限；拒绝原因变化不重置，任务切换或一次合法动作/账本
进展才重新计数。该数字由代码维护，不要求主 Agent 回顾历史统计。
页面调查若连续三次同方向滚动都为 `no_effect`，状态栏用一次具体纠正要求换方向、换区域或完成清点；第 4 个同方向动作
不会投递，因此也不会生成伪动作证据或继续消耗真实调查预算。
若操作任务所在的已知 State 已完成清点，模型仍重复提交同一 `page_report` 且 `action=null`，状态栏明确说明该清单已忽略，
并要求立即执行当前 Operation、先 route/recover 解除实际阻挡，或如实延期/失败；不能再声称等待“下一轮派发”。
更一般地，活动 Operation 的一轮若既未结算前一动作、未登记新页面事实、未执行 GUI 动作，也未结算任务，状态栏统一
标记为无进展并给出同样三种收束选择；该判断不依赖模型理由中的措辞。
待结算动作被报告为 `no_effect`、但两张图有大面积可见变化时，状态栏明确要求重新比较图1/图2并改填
`success`、`failed` 或 `uncertain`；待结算动作保持不变，不能在同轮投递下一动作。
若上一真实动作已结算为 `no_effect`、但操作任务仍为 active，状态栏临时说明该任务尚未结束，并只列出继续当前
操作或显式延期/失败两种收束方式；任务离开该状态后这行立即消失，不把普通动作历史重复写入状态栏。
若页面清点任务尚未完成但当前位置已经离开其来源 State，状态栏改为显示“先导航回待清点状态”，当前任务说明
要求 `page_report=null` 并沿已知页面图执行 `route`；`screen` 仍按最新截图报告当前已知 Page/State。
它不重复展示当前位置的已完成清单，也不把其他 State 的清单误作当前任务进度。
待结算动作只增加一个精确编号；主 Agent 在 `previous_action.attempt_ref` 原样回填，避免把更早动作的可见结果套到最新动作。
`outcome` 只描述界面是否变化，`task_result` 描述当前探索问题是否已经得到答案。精确动作的前后图若证明
`no_effect` 本身就是结论，例如内容已经到边界，主 Agent 可将该任务 `completed`；这类完成不生成状态变化连接。

Operation 的 `handling` 以是否服务用户任务为边界，而不是以点击后是否出现新视觉结构为边界。菜单容器可以真实打开一次以
清点稳定入口；只提供帮助、快捷键说明、About/版本、许可证、Credits/致谢等参考或元数据的入口，以及只在这些内容内部
搜索、筛选、展开或切换显示的操作，均登记为 `record` 而不递归探索。设置、偏好、账户、权限、同步等会改变应用行为的
配置表面仍可 `explore`；普通同质数据筛选只有在解锁新的提交、开始或继续控件时才成为探索前置。该规则没有新增字段，
Scheduler 继续只消费既有 `explore/record/defer`。
若动作真实落点证明派发目标的名称错误，`previous_action.corrected_target` 可携带一次证据支持的语义更正；无更正时不发送。
框架只把它应用到本次真实执行所在的 Operation occurrence，避免同一共享区块其他状态中的同位置控件被一并改名。
若动作已经结算，而当前操作经过后续定位或恢复仍需延期或判定失败，主 Agent 只填短字段
`current_task_result=deferred/failed`，理由复用本轮 `reason`；它不复制动作历史，也不表示整个遍历结束。
若模型误把实际回答包进 JSON Schema 的 `type/properties` 外壳，纠正只点明删除该外壳并直接输出其中对象；
框架不把外壳静默解释为有效回答，也不把这一偶发格式错误扩写进静态系统提示。
若模型尝试用 `current_task_result=completed` 事后结算成功，纠正会明确要求：先前 `route` 即使碰巧完成目标，
也要用当前精确 Operation 再执行一次 `purpose=execute`，由该动作的前后图结算；不能再执行时只能如实 `failed`。
若待结算动作已经在 `previous_action.task_result` 中写明 `deferred/failed`，模型又把同一终态重复写入
`current_task_result`，解析器只保留带前后图的动作结算；两处结果不同、同时提出新动作或同时结束遍历时仍拒绝。
