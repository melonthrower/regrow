# 操作任务

## 层级

调度层级为：`Page State -> canonical Region -> RegionVariant -> Element/Region -> local Operation`。
ElementOperation 的 owner 是具体 Element；RegionOperation 的 owner 是 Region 整体，当前用于无唯一控件落点的方向滚动。ElementOperation 与会改变功能结构的横向 RegionOperation 是可独立调度和结算的最小本地任务；普通纵向列表的 up/down RegionOperation 由页面调查动作覆盖，保存为 `recorded` 能力而不在清点后重复调度。
Region 能力是对子 ElementOperation 与 RegionOperation 的聚合，不通过复制操作实现。Region 级 `CanonicalOperation`
负责跨 Variant 命令身份和 bundle 去重，不直接持有任务状态。调度器选择下一任务前会检查该 canonical 身份中的本地
Operation：只要已有一个 `verified`，其余开放任务就终止为 `done`，对应本地 Operation 保留为 `recorded`。
框架不复制旧结果，也不把当前 Variant 写成已验证；这是“保留多个出现记录、只执行一次功能”的边界。
同一 State 的多个清点区块若经 Reviewer 证明只是共同重构一个已知完整 Region，会先收束成一个 RegionVariant；其中指向
同一 `CanonicalOperation`、且没有真实动作证据的重复本地 Operation 也只保留一条任务。不同 State Variant 的本地
Operation 仍各自保存，`identity` 配对只让它们共享 canonical 身份。
本地 Task 仍与这些 Operation binding 一一对应，以保存各 State 的可执行位置、状态和失败证据；对外任务计数和
`gaps` 则按 `canonical Region + CanonicalOperation` 聚合为一个逻辑操作任务。任一 binding 已 `verified` 时，
整个逻辑任务完成：其他 Stage 的开放 binding 不再调度，旧 failed binding 仍保留原始证据，但不再单独形成完成 gap。
真实 `route` 动作也可能在当前任务途中顺路回答另一个开放逻辑任务。框架只按本次 Attempt 的精确
`action + target` 召回最多三个非当前 CanonicalOperation；主 Agent 已在同一轮查看前后图，只有 outcome=success 且
直接结果满足候选时才回传候选 ref。runtime 随后关闭该候选组的本地 Task，把开放 binding 记为 `recorded`，并用
`canonical_operation_task_satisfied` 关联 Attempt；原当前任务保持 active，局部 binding 不伪装成 verified。

## 生命周期

- `pending`：已登记且可调度；
- `active`：当前主 Agent 正在路由、定位或执行；
- `deferred`：当前有具体阻挡或前置条件；
- `done / failed / cancelled`：终态；其中 `failed` 仍是完成报告中的显式 gap。

页面清点任务优先于该 State 的操作任务。一个操作任务一旦派发，会跨中间路由、滚动、定位和恢复保持 active，
直到真实执行后结算、明确延期或失败，不会被途中看到的其他按钮抢占。
页面清点任务在观察或恢复动作暂时离开来源 State 后同样保持 active；主 Agent先沿已知连接返回来源 State，
再提交该 State 的完整清单，不能用当前位置的重复清单结算它。
普通操作任务的动态说明会明确“本轮就是页面清单后的执行轮”：任务已经派发，主 Agent不能以等待框架下一轮为由返回空动作。

若最后一次动作已经结算，但后续定位或恢复证据说明当前操作仍有具体阻挡，或多次真实尝试已经证伪，
主 Agent 可用 `current_task_result=deferred/failed` 单独释放当前操作任务。该字段不能把任务无动作结算为成功；
成功仍必须来自精确 `execute` 动作的前后图。
动作结果与探索完成分开记录：`success` 表示出现可见效果，`no_effect` 表示界面无变化；若无变化本身已由前后图回答
当前探索问题，`no_effect + completed` 也可关闭任务，但不会产生状态变化边。落点不确定或仍可能有其他参数时应继续尝试，不能借此假完成。
单个 Operation 累计十二次真实动作仍未结算时，框架以“尝试预算耗尽”记录为 `failed` 并继续调度其他任务。
该终态只说明本轮探索未完成，不推断控件不存在、功能无效或已经覆盖。
真实动作之外，同一操作任务若连续四轮收到框架动作拒绝且没有真实动作或账本进展，也会记录为 `failed` 并继续调度。
不同拒绝原因会在同一 active 任务内累计；任务切换或一次合法动作/账本进展才重置。被拒回复不伪装成真实动作证据。
同一活动任务连续两次真实 `recover` 都以 `no_effect` 结算时，第二次结算后立即将任务和本地 Operation 标为
`failed`，不再投递第三次恢复动作。Scheduler 继续其他 pending 任务；若同一 CanonicalOperation 没有任何
verified binding，failed 逻辑任务保留在 `modular_completion.json.gaps`，运行以 `terminal_gaps/partial` 结束。
另一 Stage 后来验证同一 canonical 身份时，旧 failed binding 只保留为局部证据，不再阻塞逻辑任务完成。

新任务按已验证连接图的最短有向跳数选择；`directed_state_distances` 只沿 Transition 的
`source_state_id -> target_state_id` 前进。当前 State 无法沿有向边到达的来源排在所有可达来源之后，
不能借用反向邻近关系成为可执行路线。`known_graph` 状态栏使用同一结果。Page/State/Region identity
候选召回仍可在自己的边界内查看入边和出边邻近性，但该邻近性不称为可达距离，也不进入 Scheduler。
共享区块中的每个 Variant 本地 Operation 使用自己的来源 State；`reuse_level=result` 可在完整截图证据充分时直接复制候选结果。
`identity` 不复制结果，但同一 canonical 中一条本地 Operation 真正验证后，其他局部任务不再执行。同距离时，当前 State 新显露且尚未在其他 State 出现的 Region
先于仍可见的旧背景 Region；多个新 Region 按当前完整清单顺序，随后才按任务创建顺序。框架不按按钮名、控件类型或主观重要性排序。
图中暂时不连通但仍待办的任务也会被派发，主 Agent 先用 `route` 根据当前截图寻找来源状态，不会把“当前不可直达”误报为“没有任务”。
若 active 任务离开原来源 State，但当前位置已有同一 CanonicalOperation 的 `pending` 本地 Operation/task，
Scheduler 先把远端 task 恢复为 pending，再激活当前本地 task；后续 execute、Attempt 和结算都使用当前本地
`operation_ref`。只有 canonical Region、动作/scope/direction 和当前 State binding 都一致时才切换；当前 binding
为 deferred/不可执行、跨 Region 或 canonical 身份未确认时继续原任务并 `route`，不因 Region 同名直接执行远端 binding。
任务切换时不把上一任务产生的任何纠正带入当前 task；同一任务的纠正继续保留。若当前位置已经是当前 Operation 的来源 State，且模型提出的动作类型
和 target 正好命中该 Operation，runtime 不允许用 `purpose=route` 和空 ref 投递；它要求改为
`purpose=execute + 当前本地 operation_ref`，避免真实功能点击只记成导航而无法结算。

调度器先完成所有 `pending` 任务；之后按同样的图距离依次重新派发 `deferred`。主 Agent 到达来源后若操作已经可用就直接执行；
若仍缺少前置，可用 `route` 完成必要的局部准备，再执行原操作。这样推后不是永久 gap，也不会抢占当前可用任务。
延期任务进入这次最终复查后，若仍确认没有可行路线或前置，主 Agent 必须记录为 `failed` 并释放；不能再次写
`deferred` 形成无新证据的循环。
模态框关闭或前置条件改变时不复制新 Task：Scheduler 继续使用该 logical task 中当前 Stage 已登记的可执行 binding。
一条 binding 验证后，同 canonical 组的其他 deferred binding 不再进入最终复查。
