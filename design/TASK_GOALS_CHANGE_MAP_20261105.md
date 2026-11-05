# 任务终点候选改动表

全部为拟议改动，活动源码尚未实施。公开导出定位固定为 [364bbe8866ce9ad2d3cf571bcadeaaec70d936b0](https://github.com/melonthrower/regrow/commit/364bbe8866ce9ad2d3cf571bcadeaaec70d936b0)，不是本候选的提交。当前工作树包含未接受的前批依赖，不能用公开提交冒充当前代码。

以下锚点以工作台 submissions/task-goals-20261105-v2/source_snapshot 的本地源码为准，AST 已核对函数起止；Prompt 的完整 before/candidate 和 prompt-changes.patch 同目录保留。公开提交的文件位置统一加 src/，不将本地锚点冒称 GitHub 同行。

|仓库相对路径及函数|当前本地行|当前行为 → 拟改|验收|
|---|---|---|---|
|src/regrow/records/task_goals.py|新文件，无既有行号|新增 operation_schema()/normalize()，唯一负责模板合同及展开，必要适用条件写入唯一原题。|同一个原答经正常独立/局部入口登记得到固定终点，不写第二份长期分类。|
|src/regrow/records/task_plans.py::schema|20–36|自由 completion_condition → 新题模板合同；task_update 属性先于 operations。|模板与已有 task_type 对应，必要 question 不漏，常规模板拒绝自拟终点。|
|同文件 ::context|46–91|被拒任务只取 completion_condition → 展示原答 question/对象或实际展开条件。|失败条目可读，原始回复和错误均保留。|
|同文件 ::apply|94–214|原答直接写 Task → 完成既有 schema/对象校验后统一展开，再进行现有去重/登记。|同答新对象绑定正确；原题和旧状态不重写。|
|同文件 ::apply_observation|217–236|已接受对象名绑定后共用 apply，入口保持。|Writer0024 正常局部同答路径，不能仅独立提出生效。|
|src/regrow/records/task_settlement.py::exploration_goal|40–49|类型宽目标前置、附加原条件 → 普通有条件任务直接给固定原题；content 保留原 reason 线索，旧无条件任务及准备沿原目标。|动作、更新、复核及共享读取相同原终点，remaining_question 不覆盖。|
|src/regrow/records/history_context.py::action_context|330–373|有固定原条件时移除重复的宽泛类型目标，旧任务和必要证据保持。|所问填写规则仅为单位时，不再被另一个标题扩大为所有输入和取值调查。|
|src/regrow/traversal/work_context.py::describe|71–95|有固定原条件时移除重复的宽泛类型目标，旧任务和必要证据保持。|所问填写规则仅为单位时，不再被另一个标题扩大为所有输入和取值调查。|
|src/regrow/records/task_settlement.py::completion_condition|30–37|共享读规范来源，保持。|共享知识不成为虚构的本地执行。|
|src/regrow/prompts/compose.py::render|246–334|task_proposal 材料先新题后旧题 → 有旧题时先旧题后独立新题。|完整材料不减，其他 role 不借此改序。|
|src/regrow/prompts/对象/任务.prompt::task.definition/completion_condition/type/operations/update；新增 task.goal_template|完整 before/candidate 各块标记；新增块无旧行|将自由终点改成默认问法和开放 custom；旧题不按新模板降标准。|入口、候选、填写规则、功能、区块内容及意外反证按设计处理；模板只在立题可用。|
|src/regrow/prompts/流程/调用组成.json::calls.observation/task_proposal.field_sections.outputs|完整 JSON before/candidate|task_update 先 operations；仅 operations.template 开放时显示 task.goal_template。|普通动作/更新不重复出现立题表；旧保存合同不要求新字段。|
|src/regrow/prompts/发现手册/列表代表项.prompt|末段，完整前后文件|组名不同不直接证明共同用法不同。|用途已有认识不因换实例/组名重复立题；独立功能仍可提出。|
|src/regrow/prompts/对象/区块.prompt::region.exception_registration|174–176|清除普通异常说明残留 function_updates=[]。|保持前批已拟议的目录解耦，不扩展本次目录工作。|
|src/regrow/records/task_assessments.py::rejected|52–75|补 template/question 的具名字段说明。|新合同错误指明对象和本次问题；底层路径留日志。|

task_plans.py 属于前批本地新增、未提交文件，已存在于当前工作树，非本候选新建；本批模板 helper 才是新文件。旧六文件语义稿的顺序、同类复用和异常残句修改作为本候选组成保留，未自动应用旧稿。

直接相邻但拟保持的负责人：task_updates.decide(97–139) 检查真实阻塞及产物后发布状态；task_proposer.proposal_schema/plan_request(7–71)、region_tasks.apply_plan(11–28)、traversal_scope.review_request(21–37) 复用公共合同；task_result_review.request(186–259) 复用真实证据入口。source_snapshot 包含这些文件和 exploration_goal 全部调用点所在文件。

完整 Prompt 候选是审阅稿，新的运行 schema/normalize 尚未写；不能把单独的 candidate 目录当可运行源码。确认后须同时接入合同、展开和 Prompt，再做原生验收。禁止仅套用 Prompt 后沿旧自由字符串 schema 运行。

设计：[任务提出与结算机制候选](TASK_GOALS_PROPOSAL_20261105.md)。当前验证范围：Tier 1 文本/合同静态检查与陌生读者审阅；不做或宣称 Luna/GUI 验收。后续真实窗口按设计的小范围顺序验证，不运行全框架门禁。

## 完整候选的行锚点

任务块位于 src/regrow/prompts/对象/任务.prompt，JSON 行依次对应 observation、task_proposal。锚点仅指本包 before/candidate。

|块|before 行|candidate 行|
|---|---|---|
|task.definition|13–20|13–16|
|task.goal_template|新增，无旧行|18–29|
|task.completion_condition|22–30|31–34|
|task.type|32–41|36–42|
|task.operations|43–52|44–53|
|task.update|54–64|55–63|
|调用组成.json / task.update|820、1077、1484、1728|806、1067、1492、1736|
|调用组成.json / task.operations|806、1063|835、1096|
|调用组成.json / task.goal_template|新增，无旧行|844、1105|
