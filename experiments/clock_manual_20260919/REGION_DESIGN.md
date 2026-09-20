# 区块、路由任务与复杂任务设计

本文件维护Clock逐步实验的当前设计；实现只在本实验及既有framework_copies副本中，不替代原gui_rewalk框架。入口为run_task_step.py，整体流程见[PIPELINE_DESIGN.md](PIPELINE_DESIGN.md)。

## 1. 为什么菜单和子区块使用同一个返回规则

进入新区块不等于立即返回。菜单有待探索入口时继续菜单；子区块的基础探索完成后恢复来源区块；菜单完成后才恢复主页。

```text
主页 --点击菜单--> 菜单 --入口动作--> 子区块
                    ↑                │
                    └--完成后尝试退出─┘
主页 <---菜单完成后尝试退出--- 菜单
```

运行状态region_path保存实际进入链。更新后只有一个已确认落点时，进入新落点追加，落到链中已有区块截回该处。首次读取旧记录时，沿有真实回执的reached_by恢复来源；不从名称或视觉包含关系猜父子。该链是任务恢复依据，不是返回路线证据；Back执行后更新才能登记真实返回边。多前景/未知位置不擅自选一个父区块。

working_region保留既有工作标记，调度不再把它当所有子区块唯一返回目标。实际来源父区块由task_routing.parent_region计算，因此菜单本身是working_region也仍可在完成后返回主页。

## 2. 路由任务的三种基础目标

路由任务是调度单位，挂在Region.tasks下，由Luna提出、框架验证和派发。task_type区分：

| 类型 | 归属 | 完成依据 |
| --- | --- | --- |
| single_action | 控件 | 执行一次指定操作并观察目标结果；投递回执不直接完成任务 |
| parameter | 控件/该功能的来源区块 | 获得目标所需选项、输入范围或条件，允许跨子区块多步，不穷举组合 |
| scroll | 区块，control=null | 调查指定范围未见内容并登记结果；滑动成功不代表调查完成 |

导航是到达任务位置的服务动作，不是第四种功能。active_task保存原任务区块和名称；参数/滚动任务跨区块后继续原目标，不为每个落点复制同一任务。执行binding分开保存实际region_ref/control_ref与task_region/task_name。更新把真实动作登记在实际来源，参数知识和任务结果登记在原任务。

沿用原框架的handling与canonical-operation原则：已显示的同目标入口、明确基础操作可record；含义不明的设置/菜单不可因外观常见而跳过。只有相同对象、操作、类型和效果有依据才equivalent；共享任务结果，不伪造其他入口的执行记录。defer/blocked保留缺口，不能作为完成。

任务清点complete、没有遗漏的新控件、全部探索任务done，才判定本区基础探索完成。部分清点或任务发现未登记控件时回到发现步。此完成只覆盖已声明的任务范围，不表示证明应用没有其他功能。

## 3. 三步流程中的触发位置

| 环节 | 路由任务 | 功能登记 |
| --- | --- | --- |
| 发现与登记 | 先确认区块及当前控件；任务清单缺失或出现新控件时，task_proposal提出single_action / parameter / scroll任务并去重。当前有跨区任务时继续原目标，不把落点自动变成新业务目标。 | 直接可见的参数可随任务findings登记。基础任务全部完成且功能依据尚未整理时，function_registration整理功能目录。它是第一步的登记子环节，无GUI动作。 |
| 动作 | 从待办中派发一个基础任务，必要时导航；每轮仅执行一步。 | 功能目录不进入动作队列，不执行组合功能，不挑选具体目标值。 |
| 更新 | 根据真实前后图登记效果、参数发现和pending / done / blocked；框架重新计算探索进度。 | 新事实使原功能目录摘要过期，下一轮第一步重新整理；不每个动作额外调用功能整理。 |

运行入口run_task_step.py依次处理必要的发现、任务清点、功能整理，再执行至多一个动作并更新后暂停。三步请求以pipeline_step=discovery / action / update标识；stage区分其内部子环节。位置未知或有异常时，先处理原发现/异常分支，不能越过门禁整理或执行。更新已登记且可信的区块清单不必再次拍图重报。

发现与登记的两个子调用不强制同时发生：有待办就直接进入动作；任务全部完成才整理功能。纯导航区可以登记空functions并写明依据；完全没有任务的区块不为凑目录发模型调用。相同依据不重复整理，之后按实际来源链恢复待办。没有把功能目录缺失解释为需要创建一个业务实例来验证。

## 4. 物理存储：参数事实与区块功能

仍为每区一个region.json：

```text
region.json
  controls[控件].task_refs
  tasks[路由任务名]
    task_type / control / handling / status / reason
    attempts / visited_regions
    findings[参数名]
      description / domain / conditions
      source / sources
  functions[功能名称]
    description / object / completion / region / task_refs
    locations: [{region, control}]
    constraints[任务名 / 参数名]
      name / description / domain / conditions
      locations: [{region, control}]
      sources
    unconfirmed / source_call
  function_inventory: evidence / evidence_digest / source_call
```

findings由两种已有观察取得：任务清点时的截图直接观察，或更新步的task_result.findings。前者引用source_call，不生成attempt；后者引用实际动作及所在区块/控件。两者共用参数校验，不能从名称推断范围。类型支持enum、integer、time（已观察HH:MM输入能力）、text。同条件枚举分批合并并保留来源，不同类型/条件要求分别命名。

Luna整理functions时，输出功能名称、描述、作用对象object、完成边界completion、支持它的任务名、参数事实名、未确认事项。框架从引用复制约束的类型/值域/条件和来源，生成真实所在区块/控件索引；禁止未知引用，不要求模型重写ID或值域。支持同一功能关联多个控件以及参数位于子区块。明确可见而handling=record的能力也可入功能目录，不需要先执行。record表示直接观察，不等于效果验证。

功能目录保存可组合的材料，没有goal、选定value、待执行status或复杂任务队列。依据摘要包含任务及参数记录，新增事实后必须重新整理才可把目录当作当前版本读取；旧快照、请求/回复仍保留。图的跳转边依然只来自真实动作更新，功能整理不新增边。

## 5. 单区块任务粒度与之后的指令重组、采集的边界

一般规则及成对正反例见[BENCHMARK_TASK_GRANULARITY.md](BENCHMARK_TASK_GRANULARITY.md#通用判定规则与正反例)，同文保留Benchmark来源。功能登记专用的判定规则prompt采用相同六条规则：用户结果、单区块完整目的、完成边界、约束槽位、与步骤数无关、证据边界。当前functions的单位是一个功能区块中可实现的用户任务能力，有明确对象和结果；不是“输入文本”“点击按钮”等通用技能。一项设置修改可以是完整任务，不以动作数量决定粒度。参数弹层位置可关联，但不把多个独立业务区块协作称为单区块任务。

object和completion是Luna基于已有证据登记的语义描述，框架检查非空及任务/参数引用，不用关键词黑名单声称已经证明任务语义正确。缺少结果依据保留unconfirmed或不登记该功能；当前尚无新版prompt的Luna实测。

遍历记录“设置闹钟”及其可设置约束：

| 约束 | 本阶段保存 | 所在位置 |
| --- | --- | --- |
| 时间 | 输入类型、已观察格式/范围 | 实际时间设置区块与控件 |
| 周期 | 已观察周期选项 | 实际周期选择区块与控件 |
| 振动 | 已观察开关选项及条件 | 振动控件所在区块 |
| 标签 | 已观察文本输入能力 | 标签编辑区块与控件 |

上表说明结构，不是本轮Clock实测数据。遍历阶段不构造“每周六07:00振动闹钟，标签早饭”。后续指令重组才选择目标及合法约束值、组合功能；采集再使用所在区块和真实图关系定位，执行具体任务。参数可设置不证明组合兼容或业务已生效，unconfirmed保留提交行为、条件等缺口。

沿用原记录的分层：design/modules/region_function_collection_research.md的功能目录与FunctionInstructionDesigner相互分离；当前原实现region_function_inventory也包含未执行操作的parameter_information、结果和locations。本实验复用这一语义边界，不移植原Page/State账本或启动下游生成器。此次纠正撤下上一轮具体复杂任务生成代码与prompt；历史副本与Git保留。

## 6. 动作边界和实现

普通tap/back/none保持五字段；参数输入才增加text，滚动才增加end_x/end_y。动作后等2秒截图，ASCII输入限制不变。功能目录的文本能力记录不等于执行适配器已支持所有文字，也不需要为登记而实际输入。

- region_tasks.py：任务清点、续接、覆盖计算、参数事实；按进度触发功能登记。
- region_functions.py：引用已有任务/参数整理functions，附上位置及来源；不生成指令。
- task_routing.py：实际进入链，分开任务所属与实际动作区块。
- run_task_step.py：将task_proposal / function_registration接入第一步，后续仍为动作和更新。
- 固定prompt：任务/区块探索任务.prompt、任务/任务结果核对.prompt、任务/区块功能登记.prompt；参数发现.schema作为独立格式片段复用。

验证及合成记录见records/035_function_inventory_20260920_01/REPORT.md。本轮只进行离线合同与模拟运行入口验证，没有Luna/设备执行，不宣称已获得Clock闹钟功能目录。

## 7. 两类登记的独立prompt与调用时机

路由任务：识别区块/控件后，task_proposal仅加载任务/区块探索任务.prompt，在动作前登记；动作后的更新步结算任务并积累参数事实。新控件使清点不完整时先补路由任务，保留旧功能记录作为历史。

功能任务能力：基础探索完成且依据未整理时，function_registration顺序加载任务/区块功能登记.prompt（职责/字段）、功能识别/单区块任务判定规则.prompt、功能识别/单区块任务正反例.prompt，组合为本次system_prompt；区块实际知识进入user_prompt，输出结构仍用区块功能登记.schema。fixed_parts保存实际加载路径和文本，便于检查。路由清点和动作请求均不加载功能规则与正反例。

两个登记都是第一步的子环节，但位于探索前后不同时间。request和register均要求基础探索完整，pending、blocked、部分清点、未覆盖新控件均不能提前整理。无待办的明确record项可直接进入功能整理，不为了凑动作而执行。依据不变不重复调用。本次接线检查见records/037_registration_timing_20260920_01/REPORT.md。
