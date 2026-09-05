# Region 遍历、经验复用与图指导采集：设计对齐及代码位置

日期：2026-09-05。代码核对基线：`8d18dd2a`。

本文整理本轮用户已确认的设计思路，回答框架想做什么，以及相关功能目前在哪里。
研究目标仍以 [RESEARCH_GOAL.md](RESEARCH_GOAL.md) 为总入口；当前实现索引为
[CURRENT_FRAMEWORK.md](CURRENT_FRAMEWORK.md)。本文的目标描述不表示已经实现或实机验证。
代码位置表区分已有机制、部分实现、离线原型和缺口；行号按上述基线核对，后续优先按函数名定位。
Gmail 场景是简化示例，不假定产品固定布局，也不是应用专用规则。

## 1. 整体目标与职责

通过低重复的 GUI 探索尽量发现不同功能，以 Region 及动作造成的 Region 变化组织图，
积累功能、可达关系和经验；根据发现的功能生成用户目标，再指导 Agent 到达功能区块，
由 Agent 根据实时界面完成目标并采集新轨迹。

```text
观察界面、发现功能与 Region
  -> 对未知功能结构做必要探索
  -> 判断组件身份和动作因果，复用已知部分、补充差异
  -> 保存图、证据和有用经验
  -> 根据功能目录设计指令及条件分支
  -> 图指导到达相关 Region
  -> Agent 根据实时截图完成具体任务
  -> 保存实际分支、动作、截图和结果，验证本次任务
```

- Luna 判断界面语义、组件身份、操作职责、变化原因以及值得继续探索的内容。
- 框架分配稳定引用、绑定当前 owner、执行动作、维护事实和待办，保存真实证据并检查结果。
- 图提供功能分布、到达关系和相关经验，不要求列出未来任务的所有按钮步骤或截图状态。
- 不把应用名、按钮名、坐标、某个反例的处理步骤写成通用判定规则。
- 本文不是新增 Prompt 字段、Schema、模型角色、重试计数器或记忆系统的要求。优先复用现有机制。

## 2. 发现完整功能，省略重复执行

| 内容 | 预期处理 |
| --- | --- |
| 语义明确的输入框、简单操作 | 记录功能及可见参数，不为了验证存在而执行 |
| 内部功能未知的菜单、选择器、设置入口 | 打开观察，补充隐藏信息 |
| 同一操作模式的重复数据项 | 选代表；不逐项执行，不把不同功能误当同类 |
| 普通参数值 | 记录形式、当前值或代表值，不穷举组合 |
| 会显露不同功能结构的特殊分支 | 单独探索 |
| 已确认的共享 Region | 复用已知知识，补充当前新增功能、限制或差异 |

省略点击不等于删除功能目录。一次成功探索可供后续任务参考；发现功能也可以直接设计指令，
不要求先执行或收集两份匹配效果。未执行的预期不能标为实测结果。

完整遍历针对本次可探索范围内的独立功能、Region 和必要关系，不针对所有数据实例、参数组合或像素画面。
未知结构应探索或保留明确缺口；不能因为任务队列暂时为空，就宣称任意应用的全部功能已经发现。

## 3. Region、共享组件与页面去重

Region 是共享局部交互上下文、具有共同变化边界的功能组件，不按面积、边框或控件数量划分。
共同编辑并提交一个对象的字段可属于一个 Region；同质列表成员通常不是各自独立的 Region。
列表成员打开的完整编辑面板若有独立交互边界，则与来源列表分开，通过动作关系连接。

判断同一组件时，Luna 比较功能职责、作用对象或对象类别、交互上下文、组件边界及差异性质。
同名、同图标、同位置和相似布局仅能帮助寻找候选，不能由代码直接证明身份相同。
共同显隐帮助判断边界，但整页一起消失的不同组件不能据此合并。不确定时不强行共享。

```text
Network 页面：导航 r1 + Network 内容 r2
Sound 页面：  导航 r1 + Sound 内容 r3
```

两页引用同一个 r1，复用功能与经验，同时保留 r1 在当前页面出现以及当前可用控件的事实。
当前选中项、数据和控件位置可不同；不能把各历史版本的控件并集当成当前可点集合。
共享导航可以作为当前路线起点，不必绕回第一次发现它的页面。

| 去重层次 | 合并或复用什么 | 不能丢失什么 |
| --- | --- | --- |
| Page / State | 已知主要功能目的地及符合当前结构的状态 | 当前新结构、遗漏功能、真实进入关系 |
| Region | 跨页面的稳定功能组件身份和知识 | 当前形态、出现位置、可用操作与上下文差异 |
| 同类项 / Operation | 相同模式、已确认的命令职责和适用经验 | 不同对象范围、例外和实际结果 |

Page 组织主要功能目的地；State 记录观察时的区块组合和功能结构。截图变了不等于新 Page；
页面已知也不等于里面所有功能都探索过。不同页面允许局部 Region 共享。

## 4. 按钮功能与带上下文的 Region 变化

按钮不是一个图标字符串加一个固定目标页面。要理解它属于哪个 Region、作用于什么对象或范围、
承担什么职责，以及已观察结果适用于什么上下文。具体任务对象和落点由实时界面确定。

例如列表工具区的归档作用于选中邮件，阅读区的归档作用于当前邮件；不能因图标相同就直接共享全部绑定与结果。
同一返回职责也不能固定成“永远回收件箱”：从搜索结果打开邮件后返回，可能恢复搜索结果列表；
二级设置的箭头还可能只恢复上级导航，而不改变右侧内容。必要进入历史是判断依据，
但不能把“返回一定沿最近来路逆走”写成通用规则。

```text
来源 Region 中的 owner + 动作 + 必要上下文
  -> 动作导致哪些 Region 出现
  -> 动作导致哪些 Region 消失
  -> 哪些已有 Region 保留或内部内容发生变化
```

前后截图保存证据，局部 Region 变化描述图中的动作作用。出现可以是已知 Region 再次显露，
不代表必须创建新 Region 或重新探索全部功能。

仅比较 Region 集合差还不够：搜索前后同一个邮件列表可能只是换成搜索结果，
打开另一封邮件可能只是替换阅读区的对象。应保留“搜索影响列表”“打开所选对象”这类功能和经验，
不按每个搜索词、邮件标题或普通字段值建立全局 Region，也不强行制造显露/隐藏边。
如何用已有操作结果、memory 和图关系表达这类更新仍需实现对齐，本文不预设新的持久字段。

## 5. 动作效果与外部事件必须分开

| 点击编辑后的观察 | 应如何处理 |
| --- | --- |
| 编辑面板出现 | 确认由点击造成后写入动作边 |
| 闹钟提醒同时出现 | 若是独立定时事件，不写成编辑按钮效果 |
| 原内容被提醒遮挡 | 遮挡变化归因于提醒，不能归因给编辑 |
| 编辑结果被挡住，看不清 | 保持不确定，处理干扰后继续观察，避免直接重做动作 |

同一 after 图可以同时包含动作效果、独立事件和不确定变化。
Luna 根据实际动作、前后图和必要近期上下文判断因果；同一个应用内部也可能发生与本次动作无关的事件。
观察记录与可复用动作关系分开：有变化不等于有该按钮的因果边。

待对齐细节：背景仍可见但被模态阻止交互时，“保留”“不可交互”和“消失”不能未经定义就混用。
当前清点偏向 active surface，本轮没有确定新的表示或改动该合同。

## 6. 经验怎样改变后续探索

循环是：实际观察 -> 总结有用结论 -> 在相关情境取出 -> 改变探索选择 -> 根据新证据修正。

| 观察 | 有用经验 | 后续方向 |
| --- | --- | --- |
| 普通邮件采用相同阅读结构 | 同类实例可复用 | 不逐封打开，寻找未覆盖功能 |
| 带附件邮件多出独立操作区 | 存在原代表未覆盖的结构 | 探索附件区 |
| 某次点击只出现 tooltip | 尚未取得预期结果，原因未定 | 重新观察目标，不把它当成功或永久禁用 |
| 返回恢复搜索结果列表 | 结果依赖进入上下文 | 不推广为固定回收件箱 |
| 闹钟遮挡动作结果 | 独立事件干扰了观察 | 恢复后再结算原动作 |

经验区分 Region 可共享知识、特定上下文的操作结果、原因未明的单次观察。
一次失败不等于功能不可用；一次代表成功不证明不存在例外。新证据可缩小或修正旧结论，原动作证据保留。

优先使用现有 Region memory、Attempt/History、策略与错误反馈：在原有结算轮更新真正新增的经验；
选择动作时提供当前/目标 Region 的相关知识、必要近期动作和未解决问题，不每轮回放全图日志。
暂不增加每步独立反思调用、第二份经验数据库或运行时修改模型权重。

经验必须实际影响“跳过什么、探索哪个差异、补什么前置、怎样恢复、何时转移区块”。
若 scheduler 始终锁定原任务，即使 memory 正确也可能继续空转；有字段不等于已经形成有效经验学习。

## 7. Gmail 分支指令与实时采集示例

假设图已发现搜索、邮件列表、阅读/附件、回复、标签和归档功能，且“报表待核对”标签已经存在。
目标是处理财务月报并整理到后续核对的位置。不要悄悄增加创建标签或其他无依据的子任务。

| 逻辑节点 | 内容 |
| --- | --- |
| A | 目标邮件是否包含附件 |
| B：A 成立 | 回复“已收到附件，谢谢。” |
| C：A 不成立 | 回复“邮件中没有看到附件，请补发，谢谢。” |
| D：共同后续 | 添加“报表待核对”标签 |
| E：共同后续 | 归档 |

共五个逻辑节点，每条实际路径是条件观察和三个业务操作，不按鼠标点击数计子操作。
指令示例：找到财务发来的、主题为“六月报表”的邮件；有附件则执行 B，否则执行 C，然后 D、E。
生成阶段检查功能依据、共同目标、对象一致、分支互斥和后续依赖；不提前决定真实分支。

图指导到达搜索区、列表、阅读区、回复区和标签区。采集时根据最新截图判断 A：
没加载完或看不清不是 false；可以继续观察。B、C 只执行一条，D、E 针对同一目标邮件。
回复框已展开时不必重复打开；发送后若回到列表，重新核对任务对象；未知中间状态本身不构成失败。
到达 Region 只是这一段导航完成，Agent 仍须完成具体任务并核对对象、参数和前置条件。
记录条件依据、所选分支、真实动作和最终结果，未执行分支不能伪造成功或失败证据。

## 8. 当前实现对照

以下链接给出文件和函数，已有代码不等于已通过新设计的实机验收。

| 功能 | 文件位置与符号 | 当前状态 / 差距 |
| --- | --- | --- |
| 图的数据对象 | [explore/models.py](../gui_rewalk/src/core/explore/models.py#L37) 第 37 行，`Region` | 已有 Region/Variant/Occurrence/Element/CanonicalOperation/Transition；这些是记录基础，不代表身份判断一定正确。 |
| 编号与事件 | [explore/ledger.py](../gui_rewalk/src/core/explore/ledger.py#L31) 第 31 行，`ExplorationLedger` | 已有唯一账本和事件记录，避免第二份图真值。 |
| 页面与状态 | [explore/location.py](../gui_rewalk/src/core/explore/location.py#L26) 第 26 行，`bind_screen` | 已有位置报告绑定和引用校验；页面语义由主 Agent 判断。 |
| 清点与省略 | [explore/inventory.py](../gui_rewalk/src/core/explore/inventory.py#L286) 第 286 行，`apply_page_report` | 已有功能登记、handling、参数、memory 和增量合并；只记录功能不必执行。 |
| 主 Agent 指导 | [explore/prompts.py](../gui_rewalk/src/core/explore/prompts.py#L1) 第 1 行 | 现有主提示包含 Region 边界、同类代表和探索范围；尚未按本文全部对齐。 |
| 身份审核提示 | [explore/agent.py](../gui_rewalk/src/core/explore/agent.py#L1) 第 1 行 | REGION_IDENTITY_PROMPT / OPERATION_IDENTITY_PROMPT；模型判断组件、操作和因果，不能当成确定性真值。 |
| 候选与截图 | [explore/region_review.py](../gui_rewalk/src/core/explore/region_review.py#L94) 第 94 行，`build_region_identity_payload` | 已有相关旧 Region、来源动作和观察截图输入；shortlist 不证明相同。 |
| 组件与因果判断落账 | [explore/region_review.py](../gui_rewalk/src/core/explore/region_review.py#L673) 第 673 行，`apply_region_identity_result` | 已有明确身份配对及 known_operation_reveals_current；不等于每个显隐变化都经过因果过滤。 |
| 共享身份合并 | [explore/regions.py](../gui_rewalk/src/core/explore/regions.py#L473) 第 473 行，`merge_region_identity` | 已有共享 Region/操作处理及当前局部记录保留；同一组件不自动继承全部结果。 |
| 同 State 重复区块 | [explore/regions.py](../gui_rewalk/src/core/explore/regions.py#L439) 第 439 行，`coalesce_complete_region_occurrences` | 已有经审核的 occurrence 收束，不按名字自动合并。 |
| 当前动作 owner | [explore/settlement.py](../gui_rewalk/src/core/explore/settlement.py#L118) 第 118 行，`resolve_action_operation` | 已有当前 Variant 的 owner/action 绑定；避免名称或旧坐标替代身份。 |
| 结果与经验写入 | [explore/settlement.py](../gui_rewalk/src/core/explore/settlement.py#L216) 第 216 行，`settle_completed_actions` | 已有完成动作、参数和 Region memory 更新；memory 仍依赖模型报告质量。 |
| 显隐集合差：已确认偏差 | [explore/region_routes.py](../gui_rewalk/src/core/explore/region_routes.py#L13) 第 13 行，`refresh_transition_region_effects` | 代码仍把 source/target 区块集合差补为显露/隐藏；不能据此排除闹钟等独立原因。 |
| Region 路线 | [explore/region_routes.py](../gui_rewalk/src/core/explore/region_routes.py#L141) 第 141 行，`plan_region_route` | 已有目标 Region/操作路线，精确上下文或明确结果复用；不是对任意新情境的通用保证。 |
| 代表项 | [explore/tasks.py](../gui_rewalk/src/core/explore/tasks.py#L14) 第 14 行，`register_representative_probe` | 已有明确同类成员和代表机制；不要求所有普通功能做两次。 |
| 探索方向 | [explore/tasks.py](../gui_rewalk/src/core/explore/tasks.py#L285) 第 285 行，`TaskScheduler.choose` | 已有当前任务、清点、祖先来源与距离等调度；仍偏固定任务，经验驱动改向尚未充分接通。 |
| 完成与缺口 | [explore/tasks.py](../gui_rewalk/src/core/explore/tasks.py#L442) 第 442 行，`TaskScheduler.gaps` | 已有失败及参数缺口；逻辑闭合不证明任意应用全覆盖。 |
| 取出 Region 经验 | [explore/status.py](../gui_rewalk/src/core/explore/status.py#L234) 第 234 行，`semantic_exploration_focus` | 已有焦点及同 Page 的 Region memory 投影；不是完整的相关经验选择与验证机制。 |
| 近期操作经验 | [explore/status.py](../gui_rewalk/src/core/explore/status.py#L379) 第 379 行，`recent_actions` | 已有当前焦点近期结果和真实 owner；不能凭有限回执推断所有历史已覆盖。 |
| 组装 Luna 上下文 | [explore/status.py](../gui_rewalk/src/core/explore/status.py#L644) 第 644 行，`build_agent_context` | 已有截图以外的任务、图、路由和反馈输入；可复用，不必新建记忆系统。 |
| 动作、观察、恢复协调 | [explore/runtime.py](../gui_rewalk/src/core/explore/runtime.py#L1728) 第 1728 行，`ExplorationRuntime.run` | 现有主循环、pending、预算与纠正；本轮不改固定次数和动作边界。 |
| 证据文件 | [explore/artifacts.py](../gui_rewalk/src/core/explore/artifacts.py#L13) 第 13 行，`ArtifactStore` | 已有截图、Attempt 前后帧、checkpoint 和 completion 落盘。 |
| 导出采集资料 | [explore/bundle.py](../gui_rewalk/src/core/explore/bundle.py#L393) 第 393 行，`compile_modular_bundle` | 已有 State 图、Region/操作及路线侧文件、能力图输出；不等于已接通 Region 自主采集。 |
| 从效果归纳能力 | [scenario/capability_induction.py](../gui_rewalk/src/core/scenario/capability_induction.py#L1166) 第 1166 行，`induce_capability_graph` | 当前由 probe/effect 归纳，仍记录两份匹配证据的晋升等级；零动作 Operation 自动成为候选尚未接通。 |
| 主线指令骨架 | [scenario/capability_task_synthesis.py](../gui_rewalk/src/core/scenario/capability_task_synthesis.py#L387) 第 387 行，`synthesize_single_capability_instructions` | 8d18dd2a 已允许 discovered/executable；主要是单能力骨架，仍要求 recipe 等信息。 |
| 指令文案与按需上下文 | [scenario/capability_task_synthesis.py](../gui_rewalk/src/core/scenario/capability_task_synthesis.py#L155) 第 155 行，`compose_instruction_drafts` | 模型润色固定骨架；同文件 selected_capability_context 只取已选功能信息，不是完整分支生成采集。 |
| Region 功能提取原型 | [scenario/region_function_research.py](../gui_rewalk/src/core/scenario/region_function_research.py#L202) 第 202 行，`RegionFunctionExtractor` | 离线原型：从 Region 图像和成员信息提取功能；没有自动接入 modular 主链。 |
| 条件任务原型 | [scenario/function_collection_research.py](../gui_rewalk/src/core/scenario/function_collection_research.py#L291) 第 291 行，`FunctionInstructionDesigner.select` | 离线原型支持条件描述，但要求调用方提供 branch_taken；未实现采集时看图决定分支的完整流程。 |
| 到达后自由执行原型 | [scenario/function_collection_research.py](../gui_rewalk/src/core/scenario/function_collection_research.py#L413) 第 413 行，`FunctionCollectionCoordinator` | 离线协调器到达后撤掉 navigation_guidance；仍按目标节点截图判断到达，多功能之间要求已知节点，无完整 GUI 驱动。 |
| 旧采集控制 | [scenario/visual_collection_executor.py](../gui_rewalk/src/core/scenario/visual_collection_executor.py#L1364) 第 1364 行，`VisualCollectionExecutor._plan_route` | 现役 M13 按 State 最短路径和 recipe 执行，非直接消费探索内核 Region 路由。 |
| 轨迹保存 | [scenario/collection_writer.py](../gui_rewalk/src/core/scenario/collection_writer.py#L390) 第 390 行，`CollectionWriter.write_visual_episode` | 已有实际步骤、截图和结果落盘，可作为后续采集基础。 |
| 正式采集入口 | [gui_rewalk/run_visual_collection.py](../gui_rewalk/run_visual_collection.py#L776) 第 776 行，`prepare_collection` | discovery 状态已放开；图绑定、recipe、参数样例等旧限制仍在，成功还需本次结果验证。 |

## 9. 尚未对齐的重点，不在本轮顺手实现

1. 动作因果：显隐集合差不能自动归给最近按钮；现有 Reviewer 因果报告与统一建边仍有偏差。
2. 区块内部变化：搜索替换列表、切换邮件对象如何被复用，需要在现有结果与经验中表达，避免状态膨胀。
3. 发现到指令：解除发现状态门槛后，零动作功能候选和入口投影仍有衔接缺口。
4. 采集控制：图应指导到 Region，Agent 允许处理未知中间状态；旧 M13 的固定步骤/已知 State 约束尚未统一。
5. 条件分支：离线原型的调用方 branch_taken 不能冒充 Agent 在实机上根据 A 选分支。
6. 经验使用：已有 memory 和近期记录，但“适用范围、例外修正、相关取用、改变方向”的闭环仍需最小真实验证。

本文只标注方向和位置，不批准一次性实现以上全部改造。验证应直接检查当前目标是否实现，
不堆叠生产级抽象和边缘测试，也不因为旧代码或旧测试存在就默认其规则合理。

## 10. 相关当前模块文档

- [页面清点与探索范围](modules/explore_kernel/page_inventory.md)
- [Region 和操作身份](modules/explore_kernel/region_identity.md)
- [位置与页面状态](modules/explore_kernel/location.md)
- [Region 关系与路线](modules/explore_kernel/region_routing_design.md)
- [探索任务与调度](modules/explore_kernel/operation_tasks.md)
- [Luna 上下文及 Region memory](modules/explore_kernel/agent_context.md)
- [现役 M13 采集](modules/visual_collection.md)
- [Region-function 离线原型](modules/region_function_collection_research.md)

本轮核验为只读代码定位和文档检查。没有运行 VM、模型 API 或 GUI 实验；不据此新增任何 live 成功声明。
