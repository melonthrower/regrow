# Region 遍历：统一设计与实现状态

更新：2026-09-20。本文件统一维护本次逐步探索的设计，按模块更新；实验过程和验证日志仍保留在各轮 records/ 与 calls/，不复制成另一套当前设计。本文是重组方案，不替代旧框架的 design/CURRENT_FRAMEWORK.md。

环境：/data/shenghonghui/projects/GUI-ReWalk；实验根 experiments/clock_manual_20260919；证据运行 luna_runs/clock_region_20260919_01。复用模拟器、截图、输入、模型通信和预算设施；不默认继承 Page/State 身份与多层审核。

状态标记：**已实现**指当前代码可执行；**样例通过**仅指所列验证；**已讨论待接线**指设计已讨论但未实现；**本轮提议**等待后续验证，不能当作框架已有行为。

## 1. Pipeline 与职责

设计主循环：发现与登记 → 动作 → 观察与更新 → 动作；应用外异常 → 恢复确认 → 发现与登记 → 动作。恢复确认只判断目标应用前景，清空旧可交互落点并保留工作区块，禁止直接跳过发现进入动作。

- Luna：视觉识别、动作建议、结果及知识增量提议；不承担持久ID分配或预算计数。
- 程序：组织输入、分配/关联记录、投递、持久化及根据已接受状态选择下一动作模式。
- 动作选择与程序执行是一个动作步的内部环节；不额外调用模型批准其自己的建议。人工停在建议后只属本次调试停点。
- 更新必须完成校验和登记后才能交接下一动作；模型回复落盘不等于更新已提交。

**已实现部分**：stepwise_flow.py 有 observe/choose/execute/settle 顺序驱动、请求组装和后台关联。**已接通登记入口**：register_update.commit_update将已校验结果持久化并发布运行交接。普通探索的统一实机循环仍未完成；异常恢复已有独立可执行入口recover_external.py，恢复后暂停。不能因函数已有阶段名就称闭环已接通。

## 2. Region 知识与物理存储

### 2.1 一区块一份 JSON（本次已实现登记）

```text
run/
├── knowledge_current.json       # 当前已完整提交的快照入口
├── knowledge_snapshots/<更新>/
│   ├── regions/r0001/region.json # 内嵌控件、动作、关系、探索、历史
│   ├── regions/r0001/images/     # 本次新增/变化的视觉裁剪
│   └── runtime_state.json       # 工作区块、当前区块、下一分支
├── action_attempts/              # 实际动作回执和前后图
├── calls/                        # 原始请求/回复
└── graph_snapshots/              # 原探索证据，不覆盖
```

region.json 内嵌 name、description、observations、controls、functions、actions、transitions、reached_by；不为每个紧密关联的小对象再建一份JSON。内部ID只用于关联，文件路径相对其所在JSON。图片与原始执行证据另存，引用不复制整份目标Region。

- 控件属于Region，保存文字/图标外观及各观察时的状态和图像；外观变化不覆盖旧观察。
- 功能属于Region，通过ID关联可能参与的多个控件和动作证据；功能不等于一个按钮。
- 动作归来源Region，可影响多个Region。实际证据只有一份；不能从返回索引虚构已走过的反向边。
- 当前可见/可操作状态与持久区块知识分开；不可见不删除控件或功能。
- 入口尝试、功能验证、目标区块探索、整区完成是不同含义。

**当前读取入口**为knowledge_current.json指向的完整快照，首次从旧图导入已有区块/控件/动作；后续在当前记录上更新。图片路径相对所在region.json，旧图片直接引用，新可靠框生成裁剪。所有原始证据及旧region_records保留。动作按attempt编号唯一存储，控件action_refs可直接检索效果；同一次动作的新评估保留历史版本，不新增点击。functions当前为空，不编造尚未登记的功能。

### 2.2 统一登记字段与编号

- 区块名称、描述直接放顶层；控件以内部ID为字典键，内部只有name、observations、action_refs，不再重复id/owner或包一层proposal。
- observations逐次保存当时文字、图标外观、状态、图像及evidence来源，不保存bbox/icon_bbox。原始识别框仅供当轮裁剪，继续保留在原始调用证据中。当前可交互清单放runtime_state，不把旧“可见”描述当当前状态。更新已知控件追加观察，名称变化保留身份和动作引用。
- actions以实际attempt为键；control、operation、purpose、delivery、result、region_changes、interactive_regions与evidence归同一条动作。新评估整组替换结果及区块变化，旧评估保留在不可变快照；不把旧变化标上新调用来源。
- 不再保存区块顶层history/exploration。控件尝试情况从action_refs和actions按需计算；无尝试记录与结果未确认分开，不持久列remaining_controls，不判断整区完成。动作的region_changes保留一次当前采用的评估；not_visible仅表示动作后图未见该区块，不表示删除或探索完成。functions无证据时保持空。
- 内部ID不具有决策含义，只保持改名/同名时引用稳定。名称用于阅读和模型回答；同名不自动合并，动作按名称与位置唯一关联，更新的纯名称映射有歧义就拒绝，不猜对象。观察编号仅属于证据引用。
- commit_discovery将已有发现证据登记为上述结构；commit_update在同一结构上更新。旧格式实验显式从保存图重建一次，新快照不会被旧发现覆盖。原region_records只作历史，不再作为当前读取入口。

## 3. 历史上下文披露

**已实现/保存证据验证**：assemble_current_context从knowledge_current.json读取当前已提交Region及runtime_state，生成区块进度、进入路径、产生本次观察的动作及不确定事项。assemble_region_choice仅作为旧图离线重放适配器，也经过相同记录结构和同一渲染器；不再维护两套历史解释规则。默认只披露本区及必要来源，不展开目标子区内部全部历史。更多控件的摘要压缩/按需读取仍待设计。

当前不可交互或存在待处理分支时，只输出region_history，不加载动作固定prompt/schema，不允许choose_from_run进入普通点击。恢复动作改由独立的异常恢复prompt组装，不走普通点击schema。

固定prompt解释任务和证据边界；动态部分由程序选取记录、保留来源标签及描述。缺记录不改写成“从未操作”，回执成功不改写成功能成功，模型判断不冒充程序事实；缺引用不猜对象。

正文使用名称，不发送内部编号表。后台候选/来源ID单独保存，不包含在模型输入中。状态字段缺失与明确空列表有不同含义。进度覆盖该区块已登记控件，不暗示清单完整；当前不可交互时明确标为历史，不提供旧坐标候选。

## 4. 发现与登记步

**已实现/首轮样例通过**：assemble.py读取[发现清单](遍历prompt/流程/01_发现.json)。固定片段分开维护前景、区块划分、控件识别、图像定位、任务及schema。

前景按能否直接执行自身功能定义，不凭变暗、面积或弹层存在猜输入归属。系统和其他应用不登记为目标应用Region。Luna提议区块/控件，程序保存候选和真实裁剪；单图不能验证持久性或跨图身份。首次Clock产生2区块/7控件，之后菜单新增1区块/5控件，图像证据均保留。

## 5. 动作步（暂保留当前版本）

**已实现/文字菜单样例通过**：[动作清单](遍历prompt/流程/02_动作选择.json)加载证据边界、局部历史、单步动作、选择探索入口。不拼接完整发现任务。

有文字入口要求target原样输出文字，不翻译改写；仅图标入口描述外观。输出目标、操作、坐标、理由、预期与不确定性，不要求control_ref/region_ref。后台用当前工作区候选和位置关联，原答不被追加ID冒充模型输出。

当前bind_action_target按名称筛选控件，再把已保存的control图匹配到所附截图，以新匹配位置核对点击。复用副本evidence_explore/reidentify.py的边缘一致性与唯一性算法，独立保存在image_match.py；不读取持久旧框，不依赖原框架运行时。缺图、重复图案或描述/位置不一致均unresolved。匹配位置只属当轮证据，不写Region JSON。匹配不是实时身份保证，执行前仍需最新图核对。本次人工核对属于实验监督，不冒称无人监督。

call0005原样返回Privacy policy，后台关联r0003/c0010；a0002经StepwiseFlow.execute实际点击一次。普通动作schema仅tap/none；恢复动作schema独立支持back/restart_app/none。同名但外观不同的后台关联、控件移动、重复外观拒绝已离线验证；纯图标、同名控件的实模型泛化和整行空白点击未验证。

## 6. 更新步

### 6.1 当前prompt与输出

**已实现普通动作的组装与登记；恢复后改接发现步**：[update_step.py](update_step.py)的build_update_request读取[03结果/更新清单](遍历prompt/流程/03_结果核对.json)，复用识别规则和[更新固定片段](遍历prompt/更新/动作后观察与状态更新.prompt)。本轮输出使用[动作后更新.schema](遍历prompt/输出格式/动作后更新.schema)，旧call快照不改写。

输入：目标应用、此前工作区块与局部历史、实际动作、回执、前后图。输出：观察结果、区块/控件变化、工作上下文、探索更新与交接摘要。更新步不建议下一动作。

动作结果统一为：

```json
{
  "action_result": {
    "exception": "external_app",
    "description": "点击 Privacy policy 后显示 Chrome 欢迎页；未看到隐私政策正文。",
    "evidence": "动作前为 Clock 菜单，动作后为 Welcome to Chrome。"
  }
}
```

不再单独输出current_context.scope/kind、goal_status或重复的可见结果status。实际变化和仍未确认的内容写description，依据写evidence；执行是否投递仍读取程序回执。没有功能验收条件时不让模型再猜一个“目标是否完成”的枚举。

异常枚举的当前边界：

| exception | 含义 | 不意味着 |
|---|---|---|
| none | 未观察到已定义异常 | 动作成功、功能完成、区块完成 |
| external_app | 动作后进入目标应用外 | 功能失败或隐私政策已显示 |
| uncertain | 证据不足，无法确定异常情况 | 可以当作none继续操作 |

没有可见变化先写事实，不自动增加异常类型；系统界面不全部当external_app，不能判断时写uncertain。混合窗口、其他异常和恢复策略按真实案例补充，不宣称三值覆盖所有场景。

### 6.2 如果发现到了应用外了，框架如何处理、登记？

来源Region保留本次动作，result引用上述exception/description/evidence；不创建Chrome作为Clock节点，不伪造内部跳转边。例：

```json
{
  "controls": {
    "c0010": {"name": "Privacy policy", "action_refs": ["a0002"]}
  },
  "actions": {
    "a0002": {
      "control": "c0010",
      "operation": "tap",
      "delivery": "executed_receipt_zero",
      "result": {
        "exception": "external_app",
        "description": "出现 Chrome 欢迎页，隐私政策正文未确认。",
        "evidence": "本次动作前后截图"
      },
      "interactive_regions": [],
      "evidence": {"result_call": "0008"}
    }
  },
  "transitions": []
}
```

这是简化示意；实际新快照已按一个Region一份JSON组织。运行状态保留工作Region和最后已接受更新的引用，从对应action_result读取异常，不再另存一份同义scope判断。当前可见目标区块可为空，历史工作区块及控件仍保留；4个无尝试记录的入口由程序即时计算。首次发现没有动作，不制造action_result。

### 6.3 校验与提交边界

**已实现** route_update：schema校验、确认执行回执、模型尝试状态与回执一致、纯外部前景不能同时登记目标应用当前区块。格式无效抛出具体错误，不补默认none；回执未确认进入程序执行核对，不让模型的external_app掩盖投递问题。程序检查不保证所有视觉判断正确。

**已实现** register_update.commit_update：按真实动作来源关联控件，名称必须唯一对应；登记效果和区块变化，计算控件action_refs与区块探索进度，不保存整体完成提议。新/变化的应用内区块与控件登记为候选；产生目标的观察候选边，目标仅存到达索引，不推导反向可执行边。对未变的同屏背景不另建跳转。应用外结果保存在动作中，不建应用内目标节点。

全部文件先写入本次临时目录，完成后发布不可变快照并替换当前指针。写入失败不把半成品交给动作步；发布指针中断可重试。重复相同提交不改内容，旧提交重放不回滚新入口。此为串行实验写入，不是并发数据库。原始证据不覆盖。

## 7. 更新后的异常检测与分派

### 7.1 检测与分支候选（已实现）

程序读取action_result.exception，不搜索“Chrome”等关键词、不凭regions为空猜应用外。分支规则在update_step.route_update：

| 情况 | next_action_mode | 处理边界 |
|---|---|---|
| 更新格式/字段矛盾 | 不产生有效候选 | 留在更新纠正 |
| 实际回执未确认执行 | review_execution | 保留程序执行问题，不擅自重投 |
| external_app | recover_scope | 保留工作区，下一动作目标为恢复 |
| uncertain | review_result | 补充观察核对，不自动Back |
| none且有目标应用区块 | explore | 可进入普通动作决策，不等于完成 |
| none但没有可用目标区块 | review_result | 空清单不是完成或可执行证据 |

输出例：

```json
{
  "status": "validated_candidate",
  "next_action_mode": "recover_scope",
  "reason": "external_app"
}
```

### 7.2 异常处理出口统一接发现与登记（已实现）

异常处理沿用一个固定prompt，每次输入当前截图和本次处理历史。Luna输出foreground=target_app/external_app/uncertain以及back/restart_app/none；target_app必须配none，停止恢复并交接发现。未返回时继续处理，两次已观察无效的back后程序覆盖下一动作使用restart_app；重启仅停止/启动目标包，不清数据，最多一次。执行未知或前景不明时暂停。无须额外调用普通更新模型枚举区块。

恢复动作和判断保存在执行账本及原始调用证据；不新增区块、控件观察或图边，不改写触发控件的external_app结果。新发布的运行检查点保留working_region，清空interactive_regions，next_action_mode=discover，pending_frame指向返回后的目标应用截图。历史快照和旧recovery.json仅为旧证据保留。

发现与登记内部沿用原框架“当前观察→控件锚点召回→少量候选视觉复核→登记”。第一次模型调用只看当前截图，以01发现prompt/schema生成临时区块和控件，尚不写正式图。程序使用从副本core/explore/regions.py原样提取的评分函数：区块名5%、描述20%、控件锚点75%；多个控件至少匹配2个并覆盖较大集合一半，单控件按原单锚点规则；阈值0.32。保留邻接候选优先，每个当前区块最多2个候选。

无Page实验适配只使用区块图邻接，不带回旧Page/State身份或“最多两个State”限制；历史库扫描在程序内完成，候选图文量随当前区块数限制，不随全部历史区块增长。当前记录缺少原Operation类型/方向字段，召回只用控件名称/图标锚点，不编造动作语义；因此这是沿用原评分和模式的Region适配，不是原ledger全栈。

第二次调用只复核逐区入选候选，提供当前图、已发现结构和入选候选代表图，不重复生成bbox和控件描述。没有视觉证据的候选不提供复用。same需本轮候选名称及视觉依据；new明确新发现；uncertain不发布。名称通过本轮映射关联内部ID，不全库同名合并；不得引用本区候选列表之外的对象。历史同名候选用本轮消歧标签区分。发现与普通更新仍共用materialize_regions及save_region_images，不产生伪造动作或跳转边。

发现提交后才写入当前可交互集合，工作区块保持不变。动作上下文默认从working_region读取目标；导航绑定保留目标区块，效果仍归属实际点击控件的来源区块。旧图/旧落点不是当前可交互证据。

恢复runner调用确认后自动接发现并登记，随后暂停供逐步检查。预算仍为6HTTP/4GUI命令，在发起前登记，不披露给Luna。当前不是任意中断自动续跑器。入口、确认、发现、登记及动作组装各有独立函数；模拟器/模型通信沿用原适配器。

验证：68项离线测试通过，假设备完整顺序为恢复选择→恢复确认→发现；登记后工作目标保留且没有新动作边。真实Luna call0011使用上次已返回截图和3张历史区块图，识别2个已有区块及7个已有控件，保留3区块/12控件/2探索动作。新增1模型调用、0GUI；不是新恢复实机验收。call0009/0010的旧返回实机证据不改写。见records/019_recovery_discovery_20260920_01。

## 8. 验证与当前停点

- call0005/a0002：文字原样输出、后台关联及实际点击正例。没有验证同名/图标泛化。
- call0007：旧更新字段的保存图样例，只作历史证据；当前合同以本文件及新schema为准。
- 异常合同与分支函数：20项聚焦离线测试通过，覆盖三种异常、缺字段/非法值、旧合同拒绝、矛盾清单、未确认回执和none空清单。
- 新版Luna验证的请求与结果保存于calls/0008，仍使用a0002已有截图；没有重放点击、返回或生成第二条动作边。实际返回external_app，程序生成validated_candidate/recover_scope；所有校验通过。新增1调用、0GUI，累计8调用/2动作；不把保存图验证当实时恢复。
- 上轮登记：38项聚焦离线测试通过；现有call0008/a0002实际登记并重读验证，3区块/12控件/2动作，原内部边保留、无新内部边；重复提交字节不变、图片引用可读。新增0模型/0GUI。外部结果进入提交状态，但恢复未执行。
- 上轮统一结构：46项聚焦离线测试通过；框架副本入口重建3区块/12控件/2动作，37个图片引用可读，初次发现重放2区块/7控件；原始证据及旧快照未改，重复提交不变。当时历史读取call0008结果且不披露ID，不可交互区块不产生动作请求。0模型/0GUI。报告见records/015_region_knowledge_20260920_01/REPORT.md。
- 当前精简：48项聚焦离线测试通过；副本入口重建3区块/12控件/2动作，37图片引用有效，5个菜单控件图均匹配保存菜单帧，在Chrome保存帧均拒绝匹配。0模型/0GUI，不属于实时执行验收。详见records/016_region_slim_20260920_01/REPORT.md。
- 当前恢复实测：56项聚焦测试通过；2新模型调用、1实际返回，Clock主界面恢复成功。3区块/12控件/2探索动作/1恢复动作，原菜单工作保留。报告见records/017_external_recovery_20260920_01/REPORT.md。
- 下一步：根据当前Clock主体及菜单原任务继续逐步探索，不能拿旧菜单框直接点击。
- 复现登记：`python register_update.py <run> graph_snapshots/0003.json 0008 a0002`。新动作可从已有binding/dispatch/receipt及更新请求前后图登记，无需先造图边；如来源观察/控件无法核对则停止。已有图边走原来源，不改旧图。
- [重组实施记录](REBUILD_DIRECTION.md)保留具体测试命令；[Luna证据说明](LUNA_RECORDING.md)说明原始证据布局。后续当前设计集中修改本文。

当前实验源码维护在本目录；已同步至先前副本framework_copies/region_stepwise_20260919_01/stepwise，实际重建通过该副本入口执行。副本原stepwise文件保留在source_history/各次更新前目录，current_source.json记录当前文件哈希；原始gui_rewalk/ops/tools/design未修改。

当前历史命令：`python render_region_context.py <run> r0003 <新的输出目录>`。旧命令直接传graph/observation的形式不再维护，历史调用快照不改。

### 当前逐步运行与复核的边界

本run只包含本次逐步Clock实验。0006是a0002点击后的结果观察；0007/0008复用a0002同一前后图做更新prompt复核，source_evidence明确same_attempt=a0002/new_observation=false。它们不是额外遍历动作。当前知识按a0001/a0002两次真实动作组织；a0002采用0008评估，旧复核留在calls/及旧快照，不追加为区块历史。调用编号属于证据定位，不表示探索步数；详见records/016_region_slim_20260920_01/call_provenance.json。

当前更新schema不再要求remaining_entries/region_completion，prompt不要求枚举其他待探索入口或判定整区完成。导入已有调用时按该调用保存的response.schema.json验证原答，不篡改0008回复以假装新schema已实测。普通更新新schema已由call0010实际验证；恢复出口的发现/复认prompt由call0011保存帧验证。

### 2026-09-20 动作步：从当前落点继续未完成区块

`assemble_context`将工作区块和第一步动作来源分开。工作区块不可交互但运行分支允许探索时，从当前可交互区块做多源广度优先搜索，只使用有执行回执、确定应用内结果、来源控件及tap操作的已登记正向边。当前第一步必须有本观察的控件图片；最少动作步数不代表实时保证可达。无路径不生成点击请求，不根据reached_by倒推反向边。

动态上下文依次披露任务、当前落点、工作区块入口记录、编号的最短已知路径及仅执行第一步的边界。固定prompt继续复用02动作流程，补充到达任务区块的规则。后台source.region是首步控件真实所属区块，source.working_region保留待继续任务；绑定候选仅包含首步入口，不泄露后台ID给模型。到达后的更新与后续动作沿用原三环节，无额外模型调用。

首次手工动作a0001旧知识缺operation，读取该动作dispatch中匹配来源区块/控件的真实kind补入请求内存，不改旧快照、不从自然语言猜操作。当前恢复快照仍沿用此前保存形式；本次只改上下文，不迁移恢复存储或补做GUI。

验证：60项聚焦离线测试通过，覆盖最短/多步/方向/失败边/缺失当前控件/异常分支/任务保持。副本render_region_context入口读取真实Clock快照，生成1步主体→菜单路径；0模型/0GUI。产物与复现命令见records/018_region_resume_20260920_01，原框架不变。

### 2026-09-20 区块复认对齐原框架

已撤去将全部历史区块交给Luna的实现。代码：original_region_recall.py（原评分函数）、region_recall.py（当前记录适配及限量召回）、discovery_step.py（观察/复核/登记接线）。73项离线测试通过，包括评分AST与副本一致、100个无关候选、改名同控件、同名异控件、邻接优先、越界引用拒绝。使用0011的已有观察结构回放，主体仅召回原主体，导航仅召回原导航，菜单未入选；0新模型/0GUI。0011是上版全部候选输入的模型结果，不是本版两次调用链的模型验收；新复核schema尚未实调。证据见records/020_region_identity_alignment_20260920_01。
