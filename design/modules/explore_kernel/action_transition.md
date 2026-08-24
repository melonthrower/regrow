# 动作与连接

## 动作

主 Agent 每轮最多提出一个动作，点位使用最新完整截图的 `point_1000`。桌面支持点击、双击、右击、悬停、
输入、滚动、返回和等待；Android 支持点击、长按、输入、滚动、返回和等待。空输入字符串是合法合同值。

`purpose` 分为：

- `survey`：页面清点所需滚动或非功能性观察；
- `execute`：执行当前精确 Operation；
- `route`：寻找当前 Operation 的已知来源状态；
- `recover`：处理遮挡或恢复目标应用。

未完成的页面清点任务若暂时离开来源 State，也可用 `route` 返回待清点状态；在其他 State 继续 `survey`
或重复提交页面清单会被拒绝。页面清点任务的 `survey / recover / route` 均不绑定 Operation，`operation_ref` 必须留空；
该路由只恢复调查位置，不结算任何 Operation。

`execute` 必须绑定当前状态栏给出的 `operation_ref`，且动作类型必须与该 Operation 的清单一致。
聚焦、定位或导航等准备步骤使用 `purpose=route`，保持原任务 active；框架不另设点击语义复核器。
若主 Agent 试图用另一动作类型替换当前 Operation，纠正会明确要求按已登记的动作类型和编号执行；若最新截图已证明
登记语义错误，则把当前任务记为 `failed`。不会再含混地把另一种功能操作称为当前任务的“准备动作”。
若主 Agent为当前任务点击另一个已登记操作作为前置，却误用 `execute`，拒绝信息会明确要求改为 `purpose=route`；
这不会切换或结算被借用的另一个操作任务。若上一尝试已结算为 `unchanged`，反馈还会明确旧任务仍未结束：
主 Agent只能继续当前精确操作、用 `route` 创造前置，或令 `action=null` 后显式延期/失败，不能直接执行下一项。
若当前不在该 Operation 的任一已登记来源 State，状态栏保留原任务。当前 State 不含所属规范 Region 时要求先执行 `route`；
若同一规范 Region 在当前 State 已有同一 CanonicalOperation 的可执行本地 binding，Scheduler 会改派该本地 task，
Agent 随后只用当前本地 `operation_ref` 执行；远端 binding 不会写进本地 Attempt。没有这样的 pending 本地 task、
binding 已 deferred/不可执行或 canonical 身份未确认时继续 `route/recover`，不能只凭 Region 可见执行远端 Operation。
路由成功只更新位置与连接，不结算或替换原当前 Operation 任务。若该真实动作的精确 `action + target` 同时命中另一个
开放 CanonicalOperation，框架会把它作为最多三个“可能顺路完成”候选交给正在结算前后图的主 Agent；只有 success、
未更正 target 且 Agent 引用当轮候选时，才关闭那个其他逻辑任务。一次 Attempt 因而可同时建立 route Transition 和
提供另一任务的覆盖证据，但不能靠当前截图、模糊名称或候选外编号记功。
若已位于来源 State，并以当前 `operation_ref` 和相同动作类型操作派发目标，不能再标为 `route`；框架给出具体纠正，
要求用 `execute` 结算。这样主导航操作不会因被误标为中间路线而到达目标页后仍保持 active。
同一操作任务若连续三次以完全相同参数执行且前后图均为 `no_effect`，无论是目标动作还是导航、前置动作，
框架都拒绝第四次原样投递，并要求主 Agent改变点位、方向或幅度等可验证参数，或用
`current_task_result=failed` 保存证据后释放任务。框架不据此猜测成功。
`recover` 使用更窄的语义预算：同一任务连续两次真实恢复动作均为 `no_effect` 时，无论目标文字和点位是否变化，
第二次结算后都停止该恢复链并留下 failed gap。该规则只计数 Agent 已报告的恢复结果，不读取像素、不判断菜单是否
实际关闭，也不把恢复动作写成 Operation 或 Transition。
若同一 Operation 通过改变参数绕开精确重复闸门，但累计十二次真实动作仍未结算，动作结算后会记录
`operation_attempt_budget_exhausted` 并把任务置为 `failed`；其余任务继续，不消耗剩余全局预算追逐单一目标。

## 前后证据

动作执行前保存 `before.png`，下一轮把动作前图和最新图同时交给主 Agent。主 Agent报告可见结果、
是否需要重试/延期/完成和具体依据。`previous_action.attempt_ref` 必须精确回填状态栏中的待结算动作编号；
若仍在描述更早的动作，框架返回当前编号并重新请求，不写结算、任务终态或图边。图边只在动作已投递、结果为成功、
当前落地 State 已确定且来源与目标不同后写入。
`task_result=completed` 只接受 `outcome=success`；`no_effect`、`failed` 或 `uncertain` 不能同时把任务结算为完成，
必须按真实情况改为重试、延期、失败或不改变任务。该约束只检查模型自身报告的一致性，不猜测界面效果。

若执行落点直接证明原 Operation 的语义控件名错误，主 Agent 可在同一结算中给出 `corrected_target`。框架保留原始 attempt，
但用更正后的名称记录功能连接；若原 Operation 已在共享 Region 的其他 State 出现，则先按 occurrence 拆开，避免把其他状态中的
同位置控件一起改名。没有真实成功落点时不应用更正。

## 已验证点击锚点

有坐标的点击在投递前会从当前 before 图裁出一块局部 `anchor.png`，同时在 ActionAttempt 保存点击相对裁图的像素偏移。
空白、低纹理、过小或状态栏锚点不保存；失败动作即使留下候选图，也不会成为路线重放证据。后续只对已经产生成功
Transition 的点击使用该锚点。

程序重放只处理一条已验证有向路线的首个普通点击，并同时要求：当前完整截图与上一轮 VLM 确认该 State 时的 PNG 字节
完全相同；当前 State 不已包含待探索 Operation 的规范 Region；锚点在最新图上的灰度与边缘峰值都超过门槛，且各自与
第二名有足够差距。满足后 runtime 用新匹配点生成 `purpose=route` 动作；不满足时不执行历史坐标，照常让主 Agent 根据
最新截图定位。重放后的 before/after、页面身份和动作结果仍走原结算合同，因此锚点没有授权跳过前景、Page 或效果验证。

外部应用画面是真实动作结果：若前一动作待结算，主 Agent先依据前后图报告其可见效果，框架保存结算但不把外部界面登记为 State。
随后 Android 先执行一次不记图边的返回，未回到目标应用才重新唤起；桌面直接激活或唤起原应用。即使系统任务栈把委托界面
归为目标流程，只要当前 Activity 的真实包名不同，框架仍采用同一处理；包名不可得时，主 Agent根据截图明确报告
`external_app` 也采用同一处理。
