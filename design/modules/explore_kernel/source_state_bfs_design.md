# 来源 State 优先的 BFS 探索与精确动作回执

最后更新：2026-09-01

状态：2026-09-01 已实现来源 BFS、前置 Region、派生探索 DAG、精确动作回执和双重执行门，并通过离线聚焦回归；新鲜 live Clock 验收待执行。

## 目标

模块化探索在首次离开一个仍有未完成 Operation 的来源 State 后，先清点新 State，再返回较早来源完成同层入口，避免深挖新表面后让旧入口消失。Luna 每轮同时看到当前焦点的精确 Page/State/Region/Element/Operation，以及当前焦点内每个真实动作实际绑定到的 Region/Element/Operation。

## 不新增的内容

- 不建立第二张持久 Operation 拓扑图；
- 不改变 Page、Region、Operation、Task、Attempt 或 Transition schema；
- 不让 Luna 自己填写实际 `operation_ref`；
- 不按应用名、按钮名、坐标或文本相似度判断等价；
- 不改变 Capability、M13、cleanup 或 Seed 合同。

## BFS 调度

复用 `Task.state_id`、`created_seq` 和 verified `Transition`：

1. 当前 State 的 `survey_page` 始终先完成；
2. 从当前 State 沿 Transition 反向求祖先 State；
3. 若 pending/deferred 候选中存在来源为当前或祖先 State 的任务，按 `created_seq` 选择最早任务；
4. 没有祖先 frontier 时，才沿用当前 verified 有向距离选择；
5. active Task 和同一 Region/CanonicalOperation 的当前可执行 binding 仍沿用现有规则。

因此入口探索为：

```text
s1: o1, o6
o1 -> s2
survey s2
返回 s1
执行 o6
s1 frontier 闭合后再深入 s2 的 Operation
```

第一次执行未知入口仍被允许；只有新 State 清点后，调度才要求先闭合祖先 frontier。会改变数据的 Add/Save/Delete 不靠名字硬编码，而由来源 frontier 是否闭合、真实落地和可返回路线共同约束。

## Operation 前置 Region 与探索 DAG

每个本地 Operation 的执行前置由现有来源 State 完整派生：

```text
required_state_ref = Task.state_id
required_region_refs = required_state_ref 当前全部前景 Region
```

不复制到 Operation schema；来源 State、occurrence 和 Region 已是持久真值。任务卡每轮展开这些 refs。

探索 DAG 也从现有任务和 Transition 重算：

- 同一来源 State 中，较早 `created_seq` Task 是较晚 Task 的前驱；
- 祖先 State 中仍开放的 Task 是后代 State Operation 的前驱；
- 只有前驱全部终态，后代 Operation 才可 `execute`；
- survey 当前 State 和返回祖先来源的 Back/verified route 不受阻塞。

若当前已经离开焦点来源且祖先 frontier 仍开放，Luna不能执行当前后代表面的未验证功能 owner；只能使用空 owner 的 Back/recover，或使用已有 verified Transition 明确返回焦点来源的 route。这样最终 Add/Save 不会在同层入口闭合前破坏空列表等前置 Region。

这张 DAG 是可重算的 Scheduler/context view，不是第二份持久语义图。事件、Attempt 和 Transition继续保存实际证据。

## 精确任务卡和动作回执

动态上下文增加一个代码派生的精确任务卡：

- 当前 `task_ref`；
- 目标 `page_ref/state_ref/region_ref/element_ref/operation_ref`；
- 当前 `page_ref/state_ref`；
- 全部精确来源 State；
- 当前是否已经在来源；
- 不在来源时要求返回哪个 State。

当前焦点最近动作改为 Attempt 回执：

- `attempt_ref`；
- 焦点 `operation_ref`；
- 实际 `region_ref/element_ref/operation_ref`；
- source/target State；
- outcome 和 visible result；
- 是否精确完成焦点。

Luna 仍只提交最新截图中的 `owner_ref`。框架解析后才写实际 Operation，并在下一轮回显。

## 非目标 Operation 防重复

同一焦点内，若一个 `actual_operation_ref != focus_operation_ref` 已有一次真实 `success`，再次请求同一个实际 Operation 时，在执行前确定性拒绝，不允许靠换点位、绕一圈或重复进入同一表面规避。Luna必须：

- 返回焦点来源 State 执行精确 Operation；或
- 选择另一个尚未成功的准备/导航 Operation；或
- 如实让当前任务形成 gap。

框架不因为替代操作相似就结算焦点，也不新增模型侧 `task_result`。

## 验收

- 离开 s1 到 s2 并完成 s2 survey 后，较早的 s1 Operation 优先于 s2 新 Operation；
- 不相关且不可达的旧 State 不抢占当前可达任务；
- `o91` 在焦点 `o68` 中成功一次后，第二次执行 `o91` 被拒绝；
- 每张精确任务卡列出 `required_region_refs` 和开放前驱 Operation；
- 祖先 frontier 未闭合时，后代 Operation execute 被拒绝，Back或verified return仍允许；
- Agent上下文同时显示焦点和实际动作的全部精确 refs；
- 现有 current canonical binding、survey优先和 verified route测试保持通过；
- 新鲜桌面 Clock Luna run 不再出现同一焦点下 `o15` 或 `o91/o92` 多次成功执行。
