# 任务提出与结算机制候选

状态：待用户确认，未实施、未调用 Luna。依据为本次引用讨论的完整五轮，后两轮已撤回“只允许三类任务”的封闭分类。目标是让任务出生时就有边界，同时保留意外问题的表达空间。

当前代码让 Luna 自由写 completion_condition；后续保存并读取它的链路已经存在。拟将常见问题改为“Luna 选择问法和具体范围，框架生成终点”，复用现有任务记录、执行与结算，不增加另一任务清单或执行器。

## 提出什么问题

|具体未知|Luna 提供|框架生成的终点|
|---|---|---|
|入口内容|entry + 原控件|已打开并看清直接内容；内部未知另提题。允许真实观察推翻入口假设，见下文。|
|有限候选|choices + 候选范围 question|原范围候选收齐并登记，不逐值应用。|
|填写规则|input + 尚未知的规则 question|所问规则已明确并登记，不穷举取值。|
|直接功能|effect + 原控件|直接作用明确并登记，不要求完成业务流程。|
|区块未见内容|content + 实际范围 question + 线索 reason|范围已查看，发现的信息按所属对象登记；同类实例复用共同用法。|
|默认问法不适用|custom + question + completion_condition|保存同样具体的自拟问题和终点。|

前三个常见探索方向中，参数分成有限候选和填写规则两个分支。content 保留现有 region_content，并非新增“第四类控件”；custom 是开放问法，不成为新的长期 task_type。问法不保证应用覆盖完整，也不强制每个控件轮流提出所有模板。

新 operations 保留 control、task_type、可选 reason，增加仅供立题的 template；默认问法可选 condition，仅限定实际必要的适用条件；question 只在 choices/input/content/custom 必填。entry/effect 不允许 question，只有 custom 允许模型提供 completion_condition。用条件 schema 拒绝额外尾句。task_type 沿用 function/parameter/region_content，并校验与模板对应；custom 仍按原问题选择这三个已有类型之一。

例如（具名引用仅作通用格式示意；只有实际必要的条件才填 condition）：

```json
{"control":"样式入口","task_type":"function","template":"entry","condition":"图形编辑模式"}
{"control":"样式选择器","task_type":"parameter","template":"choices","question":"该选择器提供的全部样式候选"}
{"control":"数值输入框","task_type":"parameter","template":"input","question":"显示单位及修改后的提交方式"}
{"control":"开关","task_type":"function","template":"custom","question":"点击后是切换当前状态还是设为指定状态","completion_condition":"已明确该控件的状态改变方式"}
```

question 约束的是本题缺口和范围，不是动作步骤。Luna 负责识别缺什么、判断范围是否合理、处理语义重复和证据充分性；框架只限制结构、生成已约定终点并保存。custom 仍可能写宽，不能声称模板机械解决全部语义问题。

## 生成与保存

拟新增一个负责模板 schema 和展开的 records/task_goals.py。入口是 operation_schema() 与 normalize(operation, control_name, region_name)，由公共 task_plans.schema/apply 调用；名称来自已接受的对象绑定，局部观察先登记对象再展开。没有第二处模板字符串维护来源。

规范化输出仍是现有任务字段：control、task_type、completion_condition、原有 reason。若提供 condition，将“在「具体条件」条件下：”前缀写入这份固定原题；同一控件新模式的问题因此能与旧终点区分，既有精确去重仍可复用。Luna 仍须说明实际差异，不因新实例或措辞变化新建同题。template/question/condition 只保存在原始请求与原答，不在长期 Task 中再维护一份分类和终点。custom 的 question 与终点合成一次性保存文本；reason 如有则保持其未知依据，不用新进展覆盖。

展开文本固定为以下形式，括号内为实际对象或 question：

- entry：查看「对象」打开的直接内容。完成：入口已打开且直接内容已看清；若真实观察明确该控件不打开内容，则已说明实际直接作用和推翻入口假设的依据。
- choices：查看并登记「候选范围」。完成：该范围内有限候选已收齐并登记，不要求逐个应用。
- input：弄清「所问填写规则」。完成：所问规则已明确并登记，不要求穷举取值或测试未问边界。
- effect：弄清「对象」直接执行的功能。完成：直接作用已明确并登记，不要求完成所属业务流程。
- content：查看「未见范围」。完成：该范围已查看，发现的信息按所属对象登记；同类业务实例复用共同用法。
- custom：「具体问题」。完成：「自拟终点」。

入口模板从一开始就包含“入口假设被真实观察推翻”这一回答分支。例如原以为按钮打开面板，实际观察明确它切换显示状态，可记录依据后回答原问题；仅点击无响应不构成推翻。旧题没有该分支时，不事后降低旧条件：说明矛盾、保留未完成，需显式讨论修订。这个分支是本次拟议语义，需随候选确认。

## 终点如何贯穿后续

|调用阶段及现有入口|需要的行为|本次拟改|
|---|---|---|
|独立提出 task_proposer.plan_request → task_plans.context/schema/apply|判断允许的旧题，再提独立新题；展开终点后登记|公共 schema 和规范化接入模板；保留旧题局部接收、原来源和对象绑定。|
|局部观察 locator.prepare → discovery_step → task_plans.apply_observation|同答新对象先接受、按真实名称绑定，再提出任务|复用同一 schema/展开，不能只修独立提出入口。|
|旧范围复核 traversal_scope.review_request|复核旧终点，需要时提出独立新题|旧题只读；仅新 operations 用模板。|
|动作选择 work_context / history_context|读取固定问题、进展和必要证据|exploration_goal 对已有条件直接给原条件，并保留 content.reason 的实际立题线索；移除 action_context 的宽泛“任务”标题及非动作工作卡重复的类型“所需信息”，不再给第二份较宽目标。准备及旧无条件任务沿原合同。|
|结果更新 result_updater / task_updates.catalog|保存真实动作、知识和原题判断|同一 exploration_goal；不携带立题模板表。|
|无动作复核 task_result_review.request|已有适用证据可回答，缺口仍属于原题|同一 exploration_goal，保留真实阻塞与产物检查。|
|共享任务 shared_tasks.automatic_tasks / completion_condition|引用唯一来源条件，执行事实仍归实际对象|复用现有来源读取，不给共享副本另造终点。|

这张表是对共享 exploration_goal 改动的调用全貌，待本候选确认后实施。remaining_question 只记原题剩余部分，不能把“有哪些候选”换成“是否还有候选”，也不能用内部新问题延长入口题。

模板说明只在新 operations 合同实际开放 template 时出现。共有 task.definition 保持短定义，task.update 只说明怎样对照原终点。旧已保存请求按其实际 schema/fixed_parts 接续，旧 Task 不批量补写，不新增 CLI 切换。

## 认识、动作和访问关系

明确用途直接进入控件 knowledge，参数归其 constraints，局部配合归 local_knowledge。未实测不等于应另建验证任务；实际执行只改变原地状态时保存动作及变化，有真实访问效果才保存访问关系。无明确反馈保留未知，不冒充成功。

本批复用上述现有记录路径，不另改图结构、身份、点击框或执行准入。已有真实阻塞和执行归属检查保留，不用模板越过它们，也不新增 inventory 完成门槛。

后续生成组合功能、参数和具体对象；采集执行并验证业务结果。本批不修改生成/采集，也不研究实例级文字选择、精确定位技巧或自动素材准备；这些动作可服务当前任务，不能据此扩成新的技能研究任务。

## 小范围验收

确认后先用两个完整真实记录窗口：Writer0024 局部观察检查新对象、未知选择框任务及模板展开，Writer0173 结果更新检查原候选未齐仍继续，并核对原地记录。材料来源沿前批报告定位，不重新审计已确立的失败。

用既有入口重建真实 task/history/scope/截图，新 Luna 原答不改，沿正常校验、纠错、登记检查 identities/tasks/images。若两个窗口未实际覆盖入口打开后的结算、明确功能不因缺点击重立题或入口假设推翻，仅为缺失的分支补一份直接相关真实窗口，不把缺覆盖写成已通过。每轮保存全部失败及纠错，并打包给 Astra。

v2 已按陌生读者首读补充必要条件限定、保留 content 依据、清除双重目标的拟改点，并统一 input 只排除未问边界测试；同时让 task.type 三行继续作为旧目标读取，不含 template 字段说明。第一版及首读保留。

本候选当前只做文本/合同静态审阅，0 Luna、0 GUI；不代表任务语义已验收。设计与完整 Prompt/差异位于既有工作台的 submissions/task-goals-20261105-v2。源码行锚点与验收映射见配套 CHANGE_MAP。
