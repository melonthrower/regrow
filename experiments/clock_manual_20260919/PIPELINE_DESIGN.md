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

## 4. 发现与识别步（含登记）

### 4.1 当前入口与已有证据

**当前入口**：discovery_step.request_from_run / run_stage，接收运行状态及当前帧，由程序视觉匹配决定局部定位或区块重定位；复用通用前景、分区与裁剪规则，任务prompt按两种范围分开。assemble.py保留首次实验输入的历史来源，当前恢复不再走先枚举全屏控件再文字召回的路径。

前景按能否直接执行自身功能定义，不凭变暗、面积或弹层存在猜输入归属。系统和其他应用不登记为目标应用Region。Luna提议区块/控件，程序保存候选和真实裁剪；单图不能验证持久性或跨图身份。首次Clock产生2区块/7控件，之后菜单新增1区块/5控件，图像证据均保留。


### 4.2 工作区块优先，失去位置时扩大识别（已实现，保存帧验证）

2026-09-20当前实现：发现阶段主要识别区块，不要求Luna一次输出整屏全部控件。先定位当前工作区块及其局部控件；不能可靠定位时，才扩大到当前画面的区块。这里“页面”仅指当前截图，不引入Page身份。已替换固定的“整屏控件发现→文字候选复核”两调用路径；一次局部定位可直接登记，扩大重定位后再按需核对局部控件。

**模式一：工作区块局部定位。** 输入当前截图、保留的working_region、该区块的历史代表图/控件图和本轮任务。程序先匹配区块外观、少量有区分力的控件锚点及组合布局；定位后，只在该区块范围内核对当前任务需要的控件。不要每轮匹配全应用控件，也不要求所有旧控件同时命中才认为区块存在。滚动、状态变化、遮挡和相似图标可能导致漏匹配；单个图标命中也不能证明整个区块身份或可交互性。匹配结果作为发现prompt的候选证据，由观察确认或纠正。

**模式二：当前画面的区块重定位。** 没有已知工作区块（首次进入）、已确认工作区块不在当前可交互表面，或局部定位仍不确定时进入。程序扩大检索已有区块的代表图与精简控件锚点，召回当前画面的区块候选；Luna确认当前区块组成并补充未命中的新区块。全面指覆盖当前画面的区块，不是遍历整个应用的所有控件模板。无匹配不能直接登记为新区块；未确定落点时不计算可执行返回路线。

工作区块的定位结论应区分“已确认可交互”“当前不可交互/未显示”“尚不能确定”。程序未匹配到只是证据不足，不直接等于区块不存在。已知区块只有少量控件变化时优先局部补充，不自动升级为全屏重发现。

**落点与任务分开。** 重定位只更新当前可交互区块集合，不改变未完成的working_region。落点确认后，从当前区块沿已记录正向动作关系计算前往工作区块的最短已知路径；没有路径就保留任务与缺口，不猜反向边。导航时只定位下一步实际要操作的控件；执行一步后走更新步核对落点，进入原区块后恢复模式一。

**区块与控件分层披露。** 全屏发现只输出区块描述、范围、身份/可交互判断及必要定位锚点，不递归展开每个区块的全部控件。选定工作区块后，再识别、比对和增量登记区块内控件。桌面上的大型区块仍可按可见范围和本轮子任务分批处理；保留未检查范围，不把单轮输出结束、空列表或输出截断视为清点完成。未检查、当前未显示、确实不存在必须分开。

**模块交接。** 程序视觉匹配输出候选及匹配证据；发现prompt输出确认的区块/局部控件与不确定事项；登记模块更新现有记录；路径模块读取确认落点与原任务。两种模式属于同一发现与识别步的不同输入范围，共用匹配和登记能力，不各自维护一套知识。

**耗时与验证边界。** 全控件模板逐一匹配的成本会随模板数量增长，不设为每轮默认操作。已有Clock试验12模板约4.18秒、7个可见控件均命中、5个不可见菜单项均拒绝，仅是单帧证据，不能外推桌面大库的准确率或耗时。后续需验证局部定位能否少查模板、错误定位能否触发重定位，以及桌面大量控件时是否只披露区块和必要控件；本轮73项聚焦离线测试通过，新增2次Luna保存帧调用、0GUI。call0012只登记主体区块、controls为空；call0013只登记菜单按钮，原菜单任务保留，后续动作请求可生成。原导航区块仍保留，但0012未单独列为当前区块，不据此声称整屏识别完整。详见records/022_local_region_discovery_20260920_01。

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

发现统一调用discovery_step.run_stage，内部按§4.2选择范围。visual_region_locator复用image_match的原边缘匹配；先匹配工作区块代表图，必要时最多3个控件锚点。两个以上锚点须命中不同位置、相对历史布局的位移一致，才作为局部定位候选。区块范围确认后，本轮控件匹配只在对应图像范围内进行；路径指定控件优先，否则每批最多8个。

局部定位不可靠时扩大检索区块图和少量锚点，送给模型的区块候选最多8个，不展开其完整控件表。局部模型否定或不能确认时，保持同一帧交回重定位；全局身份不确定不发布。程序匹配仅是证据，最终前景及身份由当前图的模型观察判断。输入不包含API/GUI剩余额度。

重定位controls强制为空。登记确认落点后，shortest_known_path可仅规划正向已知路线；这不意味着可以投递。随后进入路线首步来源区块的局部识别，只有必要控件得到当前观察确认，才允许动作组装的原严格绑定。无路径/必要控件未确认保留review_result。controls批次进度存在运行状态control_scan，区块清单始终标记partial，不持久宣称完整。

匹配、发现prompt、登记和路径计算保持独立函数，区块/控件登记及裁剪继续与普通更新共享。废弃的文字召回适配模块已从维护入口移除，旧源码在副本source_history及Git保留，不删除历史实验记录。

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

### 2026-09-20 局部发现验证与纠错

records/020保留之前文字召回适配的73项离线及保存结构回放证据，不代表当前实现；records/021为原图像匹配器的12模板单帧试验。当前实现和验证见§4.2及records/022。

首次新重定位call0012成功后，路径模块因旧a0001记录缺operation而暂停；此前仅动作上下文读取器从dispatch补齐。现将该逻辑提取为resolve_action_operations，两处共用，来源区块/控件必须对应真实dispatch。修复后用已提交观察重新计算路线，不重复模型、不新增观察或图边；call0013完成局部控件确认。失败日志、修复前源码和后续证据均保留。

### 2026-09-20 动作步：任务相对探索树

沿用原框架 `gui_rewalk/src/core/explore/region_work.py:environment_view` 的工作范围与当前前景分离、局部展开和分支折叠设计。实验侧由 `stepwise_flow.render_exploration_tree` 直接读取当前 Region records/state，接入唯一 `assemble_context`；不调用模型、不新增持久树、不引入旧 Page/State 账本、不改变候选绑定或动作回复合同。原框架不改。

动态探索树仅在确认工作区块已到达后展示区块名、最多8个控件的最近尝试结果及可靠正向跳转；不披露当前定位/可交互标签。未到达只提供任务及路线；优先本观察控件，再优先无动作记录的控件。其他区块不展开控件，超额控件明确折叠，不推断覆盖完成。包含关系只来自parent_region；跳转单独标注并折叠落点，循环不递归展开。外部异常仅为控件结果，不生成外部区块。完整历史仍在Region JSON；原有逐项历史列表合并进树，避免双份披露；到达路径和动作来源说明继续保留。

固定解释独立放在 `遍历prompt/历史上下文/探索树阅读.prompt`，由 `流程/02_动作选择.json` 组合。每次请求保存 `exploration_tree` 及完整动态prompt供核对，后台编号不进入树的结构标签。调用方仍须检查当前截图，不以历史位置保证实时位置。

验证命令：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_stepwise_exploration_tree.py tests/test_region_stepwise_context.py tests/test_stepwise_resume_route.py tests/test_region_stepwise_flow.py -q --basetemp artifacts/tmp_tests/stepwise_tree_20260920_01/verified`。25项离线通过；覆盖任务/落点分离、外部结果不成为内部边、未知历史、折叠、方向与不重复展开。初次测试导入路径错误已改为tests包路径，失败日志保留。实际副本从call0015提交的Clock快照生成请求，见 `records/024_action_tree_20260920_01/generated`；0新模型、0GUI，不声明Luna已验证新树。旧副本源文件及哈希清单保存在source_history/before_action_tree_20260920_01。


### 2026-09-20 探索树简写与Luna选择

无动作记录且历史完整时写“尚未点击”；历史缺失写“未提供动作历史”。实际尝试按已登记operation显示动作（未知操作类型不猜点击），并摘录结果描述首句，最多80字符加省略号；不再展开Chrome欢迎页按钮等详细证据。此为原文摘录，不是语义摘要，可能仍保留动作前缀；详细记录未修改。结果待确认和投递未确认不伪装成功。未到达工作区块返回空树，保留原到达路线；已到达树内去掉位置/定位/交互状态标签。

验证：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_stepwise_exploration_tree.py tests/test_region_stepwise_context.py tests/test_stepwise_resume_route.py tests/test_region_stepwise_flow.py -q --basetemp artifacts/tmp_tests/compact_tree_20260920_01/final`，25项通过。初次旧文案断言失败，按新合同更新后通过；未改变历史缺失语义。实际副本读取最新已提交菜单观察，附最新设备截图调用Luna call0016，选择Settings、tap(638,519)，名称与控件图唯一匹配通过。1模型、0GUI投递，未观察设置页面。请求/回复/截图/预算及执行脚本保存在records/025_compact_tree_choice_20260920_01；没有验证包。

### 2026-09-20 动作回复收敛为五字段

动作步唯一回复格式为target、action、x、y、reason；删除必填expected_change/data_effect/uncertainty。固定单步建议与任务prompt同步删除预测要求。影响决策的不确定性写入reason；无法定位返回none及null坐标。executed属于程序执行记录，不进入模型回复。发现/更新中的观察不确定性字段不受此变更影响，历史calls使用各自保存的schema，不改旧回复。

验证：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_region_stepwise_context.py tests/test_region_stepwise_flow.py tests/test_stepwise_resume_route.py tests/test_region_registration.py -q --basetemp artifacts/tmp_tests/minimal_action_20260920_01/green`，45项通过。新增tap/none五字段验证和多余字段拒绝；现有绑定/执行/登记通过。副本已同步，完整组装请求见records/026_minimal_action_20260920_01/generated/request.json，固定prompt、动态prompt、schema分别保存。0模型、0GUI；call0016仍是旧八字段的真实证据，Settings建议尚未执行。

### 2026-09-20 动作prompt去重

保留system/user职责和模块化来源。动作流程不再引用共享证据边界及旧区块披露模块，改用动作专属观察与历史规则，避免影响发现/更新。system由四个小模块拼接，保留截图证据、历史未确认、单步/原样目标/none规则及导航范围。已到达工作区块时user只包含任务与探索树；不再重复进入路径、到达动作全文和本帧泛化不确定事项。原观察仍完整保存在快照；执行候选匹配和未到达时的路径逻辑不变。dynamic_prompt别名与fixed_parts调试记录本次保留，不重复发送。

实际Clock文本：system 1086→299字符，user 660→194字符（含换行，不是token）。副本生成文件见records/027_short_action_prompt_20260920_01/generated；截图/schema独立传入。0模型、0GUI，尚未验证精简后Luna行为。
验证：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_region_stepwise_context.py tests/test_stepwise_exploration_tree.py tests/test_stepwise_resume_route.py tests/test_region_stepwise_flow.py -q --basetemp artifacts/tmp_tests/short_action_prompt_20260920_01/final`，27项通过；测试明确旧落点描述不再披露、动作历史与绑定仍有效、未到达保留路线。

### 2026-09-20 动作后截图等待

按用户要求，普通StepwiseFlow.execute在成功回执保存后等待2秒才返回，调用方随后获取更新截图；今后实机适配脚本不额外添加原来的1秒等待。恢复执行原有2秒等待保持不变。失败/未知回执不通过等待冒充成功。历史执行脚本和截图不改；a0005的一秒后截图不能据此称为两秒后验证，也不能仅凭后来的画面断定当时未加载。

验证：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_region_stepwise_flow.py tests/test_region_stepwise_context.py -q --basetemp artifacts/tmp_tests/action_wait_20260920_01/test`，22项通过；覆盖成功后等待再交给截图适配器，以及失败/未知不等待的顺序。0新增模型、0GUI，未做新的实机加载验证。既有副本已同步，原框架未改。

## 9. 区块任务清点、完成判定与普通返回（2026-09-20）

职责：发现/更新登记区块和控件；Luna在独立task_proposal调用中登记操作任务及清点依据；框架从任务状态派生完成，不接受模型直接设置Region完成。当前快照入口assemble_current_context统一接region_tasks.attach。维护执行入口run_task_step.py每轮最多6HTTP/1GUI，完成一动作更新或遇到缺口即暂停；预算不进入prompt。虚拟机和模型传输复用既有适配器，原gui_rewalk/ops/tools不改。

存储仍是一Region一个JSON：tasks按任务名保存control、action、handling、reason、equivalent_to、status、source_call、attempts；control.task_refs反向关联。task_inventory保存清点范围、完整性及证据。coverage纯读取：清点complete、未出现未纳入的新控件、所有explore及其等价任务done才结束本区。record_only为有依据排除的探索义务，不算执行成功；defer/blocked/pending均阻止完成。实际动作历史不因清点被伪造或覆盖。

沿用原core/explore/contracts.HANDLING_GUIDANCE、region_work.region_coverage及operation_tasks的原则，适配到当前Region记录，不导入原Page/State账本。已选中/已显示的重复导航、明确基础操作、退出等服务动作可record；未知设置/参数入口不可仅凭名称跳过。相同功能对象、操作与效果才允许同区equivalent，指向一个直接explore任务，无链式/循环等价；当前等价入口可服务共享任务，但其余入口不会新增假执行。危险对外发送仅记录限制，禁用/前置缺口defer。本轮动作类型仍限tap/back，不支持的手势不能借任务清点声称已覆盖。

动作步保留五字段，action增加back；系统返回target为“系统返回”，坐标null，仅返回任务或已验证返回路线允许。任务执行时后台绑定精确task_name及真实控件；更新请求增加对应task_result（name/status/evidence），无任务的服务动作不增加此字段。Luna登记目标实际达到情况；框架验证匹配任务及异常一致性后写入。未确认结果不完成；已登记任务不可通过重提案改为record绕过。

区块任务完成且原工作区块未恢复时，沿普通动作步提出退出/系统返回，无须预造返回边。返回归属当前区块、control=null；成功回执后等2秒截图，更新实际落点，再形成正向边，可用于已有路线。无变化/未知返回不盲重试。原工作区块保留；有待探索任务时优先本区，不因已有返回路径提前离开。

任务清点发现未登记控件、覆盖不全或前景不确定时，保留partial/uncertain和raw提案，返回发现步。未登记入口不会凭名字直接物化成控件。重定位已确认单一区块但无返回路径时先局部识别该区块；局部零控件进入任务清点，不能直接判完成。系统前景导致目标区块为空时仍进入review_result，不自动返回。

验证命令：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_stepwise_region_tasks.py tests/test_region_registration.py tests/test_region_stepwise_context.py tests/test_stepwise_resume_route.py tests/test_region_stepwise_flow.py tests/test_stepwise_update_exception.py tests/test_local_region_discovery.py tests/test_recovery_discovery.py -q --basetemp artifacts/tmp_tests/region_tasks_20260920_01/verified`。结果见records/031验证日志。离线涵盖清点不全、空任务、遗漏、新控件、等价共享、延期、任务结果、无控件返回登记、回放不重复、返回路线复用及本区优先。修正了新动作来源优先当前已提交观察的问题，避免旧导入graph同名观察覆盖新观察；旧graph用于历史动作重放。

实机：call0019发现Viewing full screen/Got it，正确返回partial；首次登记因未知控件报错，随后修复为发现衔接，用原0019回复登记，没有重调模型或GUI。call0020识别系统提示覆盖目标应用，返回空目标区块，停在review_result。本次共2模型调用、0GUI，没有屏保完成或返回成功的实机声明。预算、失败日志、源码版本、修复和续行分别保存在records/031、032、033。新任务结算及back真实执行目前只有离线验证；系统提示层的进一步处理未执行。

## 10. 路由任务与功能目录（2026-09-20纠正）

当前完整设计见[REGION_DESIGN.md](REGION_DESIGN.md)。路由任务在发现与登记步提出，在动作步逐步执行，在更新步结算；基础探索完成后回到第一步整理Region.functions（功能、可设置约束、所在区块/控件及证据）。这不是新的GUI分支，也不生成具体复杂任务或选取目标值。指令重组和采集留在遍历之后。按实际进入链恢复父区，取代固定工作区块作为全部返回目标。参数输入/区块滚动按当前任务开放，取代§9旧tap/back限制。

## 11. 当前动作与异常合同

以REGION_DESIGN.md §8为准：普通探索与恢复共用Android动作schema和action_commands.execute；恢复期间观察→动作→新截图循环，不登记业务Region。具体异常与交接来自发现/更新，恢复结束回第一步；重启是独立框架工具。此前外部恢复专用动作枚举及tap-only限制已撤下，历史调用保留。

## 12. 遍历进度与运行窗口

`progress_window.py <run目录> <本机投屏地址>`启动本机窗口，显示三步阶段、单独的异常恢复状态、工作区块、最近观察到的可交互区块、当前任务、任务进度及原始动作结果。页面读取正式knowledge_current快照；未清点不计算百分比，沿用region_tasks.coverage判断任务完成，record不计探索分母，受阻不算完成。入口有动作结果另行计数，描述及未确认内容直接来自账本，不调用模型改写。

运行按钮：连续遍历、只执行下一步、暂停。run_progress_session.py复用原run_task_step，不另造遍历流程。连续模式仅在updated或恢复后发现成功时进入下一轮，其余状态停止待检查；暂停在当前轮完成登记后生效，异常中断不重试。一次连续启动最多30HTTP/30GUI命令、20轮，每轮仍按原6/6额度，开始下一轮前预留其完整额度，不把预算传入prompt。GUI按底层命令计数，与逻辑动作数不同。

启动及每轮日志、budget、结果统一保存run/step_rounds/<时间-唯一后缀>/，session.json累计实际预算；失败回合也扣除已开始调用。服务端锁和子进程检查拦截重复启动。POST要求本页令牌；窗口不开放直接点击/任意命令接口。投屏及状态轮询本身不调用模型、不执行GUI。

progress.py只记录真实阶段和投递/暂停状态：run/progress_current.json、progress_events/<round>.jsonl；不写Region知识或Luna上下文。已停止阶段不高亮为正在执行，旧回合无事件时显示等待。来源模型回复、观察结果及工作区块/当前画面区块明确分开。

实现与验证见records/041_progress_window_20260920_01。本次只检查窗口和模拟运行控制，没有新增真实遍历动作或模型调用。

2026-09-20任务清点接口修正：call0028因operations.items声明了findings但未列入required，被结构化输出接口以400拒绝。新模型请求必填findings，无事实返回[]；本地校验继续读取旧证据中缺省findings，不改已有登记。47项局部离线检查通过，未重新调用Luna或执行GUI；失败请求1HTTP/0GUI保持原记录，见records/042_task_schema_20260920_01。

2026-09-20清点范围修正：call0032把底部导航纳入Clock内容区，登记拒绝未知owner。任务提案按当前区块控件名称约束control枚举，动态说明其他区块不在清点范围；固定规则区分“清单列齐”和“任务执行完成”。无已知参数仍返回findings=[]。48项离线检查通过；真实call0036只返回两个本区块控件、inventory=complete，登记通过（此前0033仍混淆清点/执行，已据实保留）。当前后续为task_blocked：最新观察只定位菜单入口，待探索加号未在control_refs，尚未接入补定位。未跳过该门禁、未点击设备，不能称完整动作轮已验收。详情见records/043_task_scope_20260920_01。

## 13. 应用启动入口与阻塞原因

终端执行本目录`启动遍历.sh`，调用现用stepwise副本的launch_traversal.py。窗口固定本机39595端口；重复执行识别已有服务，重新打开地址，不另开遍历。优先调用系统浏览器；无图形桌面的远程终端只能打印地址，由客户端端口转发/浏览器打开。复用android_web_mirror基础设施，设备来自当前实验已配置记录；当前为emulator-5690，不操作其他模拟器。

ApplicationHub按设备启动器查询可启动应用，列出同应用/同设备的独立run。选择“继续”先打开应用、等2秒截图，保留知识并回发现步；“新开”创建空Region快照，不导入Clock历史、不清应用数据。初始化打开应用单独保存1条命令额度/回执到luna_runs/launcher_events；探索仍使用原连续/单轮入口和预算。新run保存通用call_once.py，不再依赖固定目录层级；新动作更新从当前知识及实际投递登记，不读取Clock旧0003图。历史回放仍可显式提供旧graph文件。

progress.blocker给出阻塞类型、区块、任务、原因与建议：例如任务已登记但控件未定位、观察待复核、执行中断。中断原因只披露预设说明/HTTP状态，不回显凭据或原始错误body。当前加号补定位缺口仍未修复，仅明确显示；不是看到任务清点complete就允许盲点。

验证：88项局部检查通过；新Clock记录以真实Luna进行2次发现，登记2个区块/2个控件，0GUI，无旧历史导入。窗口实拍、33个应用目录、旧/新记录选择与脚本重复启动均检查。应用切换及resume的程序行为使用模拟设备验证，未声称33应用完整实跑。记录见records/044_launcher_20260920_01。

## 13. 共用步骤纠错与待处理步骤（2026-09-20）

入口为 `step_repair.Runner`，由 `run_task_step` 调用。`repair_stages` 分别适配发现登记、任务登记、功能登记、动作绑定和结果更新；原登记器仍负责判断与原子快照提交。不增加常规 reviewer，不按报错字符串猜路由。正常轮只调用原模型；失败才调用纠错 Luna。

固定 prompt：`遍历prompt/纠错/步骤纠正.prompt`。动态输入为失败步骤、原任务/上下文、相关区块控件任务、被拒回复、校验错误、执行状态、修复历史与补充观察。输出 `reason / resolution / proposal / record_edit`，resolution 为 revise、observe、edit_record、defer、blocked；仅对应能力的内容非 null。调用共享现有 HTTP 预算，不向模型提供额度计数。

### 13.1 保存、恢复和继续位置

每个待接受步骤保存 `repair_episodes/<id>/episode.json`，`pending_step.json` 指向当前步骤；包含原请求、动作编号（如已执行）、最近回复、次数、阶段及补观察证据。此信息属于运行断点，不是新的区块或动作。成功后移除 pending 指针，保留 episode 和所有原 calls。停止/重启不重置本次两次纠错上限；重复同一证据下的拒绝提案提前停止，最多补观察一次。预算不足暂停到下一轮；无进展或能力不足保留缺口，不声明完成；符合13.5局部隔离条件时暂挂并继续其他任务。

执行前另写 `execution_pending.json`。恢复入口先结算待登记动作，再调度新任务；有投递记录但缺结算证据时不重做点击。启动窗口继续含 pending 的运行时，不先激活应用或重置观察，避免改变未结算现场。结果更新已执行的动作不因模型/校验失败而重投。

### 13.2 补观察回原步骤

补观察复用发现 prompt 和 schema，在独立截图上回答具体问题。发现步补观察刷新当前待识别帧，随后回发现登记；任务/动作/功能阶段补观察沿发现登记保存当前观察，再刷新同一区块/任务的输入，不允许换成另一个任务。

更新步补观察只附加证据，不抢先发布落点：原 before/after 图、绑定和回执保留，后来截图单独标注，回原更新校验后才统一登记；新图不能证明原动作因果。补观察的请求、回复、截图均保存，不登记为GUI动作。一次补观察仍不能定位原任务时保留缺口，不能强行换区块继续。

### 13.3 受限记录修订

第一批只允许相关区块 description、其唯一控件 name。使用原值、新值和证据进行检查，拒绝范围外目标、原值变化、重复名称、其他字段。原子发布新快照并保存 `record_revision.json`；控件ID、任务引用、动作、跳转、回执与原图不改写。修订后刷新原请求的名称清单/上下文，再修复原提案。控件迁移、对象合并、任务归属与完成状态修订尚未开放；这类问题只能补观察或保留缺口。

### 13.4 验证边界

相关离线测试覆盖五个入口、真实文件快照登记、补观察回原更新、轮次入口恢复且0GUI、错误次数跨恢复保持、记录修订后重新提交、原证据不变，以及启动器保留pending。真实 Luna 保存帧注入错误的单例结果单独记录于 `records/046_shared_repair_20260920_01/REPORT.md`；不能据此宣称各种异常都能自主修复。服务失败和程序异常保留断点并报告，不用修改知识记录掩盖。

### 13.5 暂挂局部错误，继续独立任务（2026-09-20）

`defer`复用任务已有受阻语义：原 handling=explore 保留，status 改为 blocked，deferral 保存原因、观察与纠错episode；不改为record，不计完成。纠错Luna可主动返回defer；次数耗尽、重复无进展也调用同一 `task_deferral.defer`。任务控件缺少定位时也先进入纠错Luna，由其选择定向补观察或暂挂；次数耗尽才自动保底。模型不能任意指定下一个控件。

仅当前可信可交互区块、同一已登记观察、未执行动作的已绑定任务可局部隔离。任务/功能登记失败没有可靠任务绑定时，在区块 registration_gaps 保存原episode和原因，不从失败提案虚构控件或任务。清点缺口不算清点完成；已有可靠任务仍可执行。发现位置失败、投递前画面变化尚未补观察、更新待结算或存在execution_pending时仍暂停，不借暂挂绕过原门禁。

选择顺序为当前区块内其他可定位且独立的待探索任务，再按真实已登记正向边的最短路径到其他有待办的区块。受阻控件上的其他任务及经过该控件的路线均不立即重试。没有可靠候选时保存局部缺口并暂停，解除已隔离问题的全局pending指针；不自动宣布区块完成。导航期间保留目标区块，原区块的blocked任务仍在原记录中。

普通重启或新一轮不解除blocked。发现步重新确认控件并实际保存本次定位裁剪后，才将本机制暂挂的explore任务恢复pending并记录resumed_by；清点缺口在新局部控件观察后可重新清点，成功登记后移除当前缺口。过去快照和纠错episode保留。旧handling=defer（禁用/缺前提）不会被此次自动恢复规则改成explore。

自动模式遇到task_deferred继续下一轮；单步模式仍暂停便于检查。进度窗口披露任务暂挂原因及区块登记缺口。验证与限制见 `records/047_task_deferral_20260920_01/REPORT.md`：仅离线/假设备案例，本次没有新增模型或模拟器动作。

### 13.6 纠错与暂挂的进度显示（2026-09-20）

`progress_details.py`只读汇总所有区块的受阻任务与登记缺口，披露原因、重试条件，以及最近暂挂时选中的下一任务。历史调度不冒充当前执行。局部暂挂不再产生全局阻塞；pending步骤仅在有错误或已发生纠错时显示纠错卡片，普通待接受回复不算纠错。连续会话读取最后一轮实际结果，区分区块完成、没有可靠候选而暂停与其他暂停。

验证：19项进度/启动器离线测试通过；浏览器三种合成状态检查和真实连续启动/停止页面检查无脚本错误。真实会话 `20260920T182845-9909109d` 跑两轮、2次HTTP、0条GUI，因加号未定位而暂挂，无其他已登记可调度候选后自动暂停，并未跑通连续动作探索。具体证据见 `records/048_progress_continuous_20260920_01/REPORT.md`。

当前已知缺口：补定位沿用扫描游标且清除required_control，可能给发现请求提供空局部控件表与泛化问题。本次call0037未获得明确的加号目标上下文，并重复登记菜单控件；call0038清点后仍无加号定位。尚未清点任务的区块也不是当前暂挂调度器的候选。本次仅修正显示并实跑，未修改这些遍历策略或人工修订历史图。

### 13.7 定位缺口接回纠错（2026-09-20）

动作步的needs_task_inspection直接进入同一个持久纠错Runner，不再走“普通补观察后自动暂挂”的旁路。动态输入明确原任务名、缺少当前定位登记的前置条件：改坐标或名称不能补齐定位，observe才会回发现登记。定向观察根据原任务的control传required_control，覆盖批量扫描游标选择，不重置全局扫描。定位成功后由新裁剪唤醒原任务，刷新同一任务请求并附上本次观察截图，回普通动作选择。修复次数和补观察次数保留，不重做原GUI动作。

实跑首次纠错暴露前置条件反馈不清，模型两次改点击描述；补明后模型选择observe，格式混填经同一纠错自行修正。后续补定位成功，刷新请求漏screenshots导致调用前中断，已修复截图传递。call0044在HTTP前失败但现有账本仍保守计入调用额度，不修改旧账本。验证与监督运行最终结果见records/049_repair_wiring_20260920_01/REPORT.md。

### 13.8 多候选图片定位消歧（2026-09-21）

原唯一图片匹配保持优先。image_match额外返回经过原外观质量阈值筛选、按位置去重的候选，不因歧义降低外观阈值。仅动作纠错请求由visual_choices提供候选坐标及原控件描述；固定说明独立放在遍历prompt/纠错/控件候选消歧.prompt，动态内容为本轮匹配结果。Luna沿原revise格式返回原控件名、候选内坐标和区分依据，不增加模型编号字段。

绑定器只接受已向模型披露且本轮重新匹配仍存在的候选，坐标须落入其中唯一一个；任意坐标、改名、未披露歧义均拒绝。投递前复用同一核验；候选消失或移动需重新纠错。选定框随动作binding保存为本轮证据，不写入Region永久bbox。模型的语义判断仍可能出错，几何校验不能证明它选对了控件。

61项聚焦离线测试通过。城市搜索保存帧：旧0050正确顶部提案由原拒绝变为新规则接受；完整框架上下文的一次真实Luna调用选顶部(330,225)，实际accept通过。另两次简化上下文探针误判中部，全部保留。共3次HTTP、0GUI，未声称新策略已通过实际点击/投递前动态页面验证。见records/050_visual_choices_20260921_01/REPORT.md。

### 13.9 按失败任务披露纠错上下文（2026-09-21）

动作阶段通过原请求source.region/task_region/task_name及任务control引用确定失败范围，不从报错文本猜控件。已绑定任务只披露所属区块描述、目标控件视觉描述及动作计数、该任务目的/状态/动作类型和本轮约束；后台候选也限制到该入口。普通同区块动作请求不再把整棵探索树复制进纠错user_prompt，原请求仍保存在original_request供原校验器使用。导航涉及不同来源/目标时保留两端任务依赖及原路由说明，不能把导航错误当成目标控件错误。

任务/功能清点只展开请求所属区块；未绑定具体任务时不强行缩到单控件。发现、结果更新继续保留其原有候选/动作证据范围，本次没有为未确定的对象猜测精确身份。记录修订范围跟随披露对象，但控件改名冲突仍检查整个区块，不能因裁剪上下文漏掉重名。缺少截图时不生成图片候选，修复原候选准备器对None路径的报错。

42项聚焦测试通过。框架实际组装的城市搜索保存帧请求仅含1区块/1任务/1控件；真实Luna一次返回顶部(300,225)，原accept绑定通过，0GUI。证据见records/051_scoped_repair_20260921_01；这是单例验证，不是稳定成功率或新的实机遍历。

### 13.11 探索树与纠错共享尝试事实（2026-09-21）

region_tasks.render 与 repair_stages.context 共用 task_attempt_context.describe，只读 task.attempts 关联的现有区块动作记录；动作可实际发生在子区块，不局限于任务所属区块。未完成任务披露动作、目标名称、执行回执、观察结果与任务判断；无关联尝试不宣称执行过，关联记录缺失明确保留缺口。已完成任务仅披露结果说明。后台编号不进入该历史文本，不复制无关任务或整个子区块进纠错输入。

复用已有持久事实，不新增历史账本，不推断语义成功，不改调度、任务结算或重试策略。旧观察中的键盘/输入框判断按历史原文披露，不当作当前事实或新判据。参数动作的完整命令/取值仍在原动作证据中，本次没有新增命令取值抽取。

验证：45项聚焦离线检查通过（attempt_disclosure、repair_scope、region_tasks、exploration_tree、deferral）；原0058调用前的a0007快照重放已生成实际探索树与完整动态user_prompt，见records/054_attempt_disclosure_20260921_01。0模型调用、0GUI，本次不宣称Luna已避免重复点击。测试日志：artifacts/tmp_tests/attempt_disclosure_20260921/final.log。初次测试目录缺少父目录、调用未安装的python别名均已纠正，后续使用环境绝对Python路径。

### 13.12 文本框不单独派发聚焦点击任务（2026-09-21）

任务/区块探索任务.prompt明确input_text已包含聚焦点击：可编辑文本框直接提出parameter/input_text任务，观察输入反馈，不额外新建仅聚焦、激活或等键盘的click任务。独立打开输入界面或选择器的按钮仍可探索点击效果。既有点击历史保留，本次不迁移或结算旧任务。

验证：任务提案及输入正例的聚焦离线测试通过；实际plan_request组装包含该固定规则，动作翻译仍为tap后输入。未调用Luna或操作设备，不声明模型遵循效果已实测。证据：artifacts/tmp_tests/input_focus_rule_20260921/。

### 13.13 发现候选统一整屏坐标与身份/功能分离（2026-09-21）

visual_region_locator.matcher在内部裁剪匹配出口一次性将主框及所有候选框映射到整屏；后续发现/动作/纠错直接使用整屏坐标，不再次加减区块偏移。原实现仅转换主框，导致候选保留局部坐标；合成非零横纵偏移、多候选测试已复现并修复。

发现输入为当前局部控件补充已有observations中的最近历史外观，明确其不是当前功能结论。工作区块定位prompt区分可见对象身份和未验证操作效果；多个匹配候选是同一对象的备选位置，不要求全数登记；同一previous_name不重复绑定。位置/身份仍不确定时如实报告，未放宽准入。

21项聚焦离线测试通过，命令及日志见artifacts/tmp_tests/screen_coordinates_20260921。保存城市搜索截图的3次真实Luna调用0078–0080，0GUI：首次重复报uncertain候选，第二次漏目标，第三次补充历史外观后将顶部目标识别same，功能仍未确认。第三次回复在隔离副本通过完整发现登记，目标c0015可见且进入explore；未提交正式图、解除旧pending或验证输入搜索。源与请求证据见records/056_screen_coordinates_20260921_01。

### 13.14 发现与识别改为模块化操作手册（2026-09-21）

发现步system按顺序组装：任务/工作区块定位或当前区块重定位、发现手册/前景与区块、身份核对、证据与坐标、输出填写。每部分说明操作目的、判断方式及相关正反例；输出字段逐项解释，保留原schema、身份校验、前景/异常/局部上限合同。原公共prompt仍供其他环节使用，发现步唯一入口改读手册文件。

动态上下文由match_context只读投影：历史描述明确标为历史，控件保留历史外观和去重后的整屏候选位置，用文字披露程序是否确认唯一外观匹配；不向模型传score/scale/gap/halves/accepted等内部指标，原visual_plan仍保存在后台discovery_context。待继续任务字段改称待继续的工作区块，避免将区块名误认成动作任务。

21项聚焦离线检查通过，日志见artifacts/tmp_tests/discovery_manual_20260921/green.log。相同保存截图的Luna调用0081一次返回顶部旧控件same、输入功能未知；隔离副本完整发现登记通过。1HTTP、0GUI，正式图及pending未改变，不能代表总体识别率或输入功能验证。返回箭头仍被模型报new（局部候选未披露其旧身份），该既有局部清单问题保留。完整真实system/user prompt、回复、冻结源与核验记录见records/057_discovery_manual_20260921_01。

### 13.15 发现目标观察传入动作与纠错（2026-09-21）

target_observation.describe从原控件observations按请求observation引用读取文字、外观、可见状态、功能推测与疑问；更早非空外观单列历史参考，不把空图标等同于无描述，也不读取该观察之后的外观充当过去依据。没有对应观察时明确标注历史。assemble_current_context在任务筛选后仅向backend_candidates绑定对象附加同一投影，动态动作prompt展示目标卡，当前截图重匹配位置仅作候选；不持久化坐标，不放宽绑定及投递前检查。

repair_stages.context和visual_choices.describe披露同一目标观察；正常动作与动作纠错共用动作/目标观察阅读.prompt，说明不得将目标换成同名对象，功能未知不等于身份未知。回复schema、图和任务完成状态不改。

34项聚焦离线检查通过，日志见artifacts/tmp_tests/target_handoff_20260921/final.log。原0083保存帧重放2HTTP、0GUI：0087普通动作仍错误选择中部坐标，被原绑定器拒绝；0088纠错明确读到顶部登记目标，但因可编辑性未确认选择observe，未得到修正动作，不能宣称遍历阻塞已解除。输入披露链路已验证，模型动作效果未通过；正式图/当前暂挂任务未改。证据见records/059_target_handoff_20260921_01。

### 13.16 输入探索不以前置可编辑证明为条件（2026-09-21）

任务生成及动作/纠错共享阅读规则明确：有上下文依据的输入候选，在身份与位置确认、任务允许输入时，可通过一次input_text验证是否可编辑；不要求先看到光标/键盘或获得输入成功证据。功能不明和位置不明分开；不扩展成随意向任意同名对象输入，原禁用/发送/破坏性限制保留。实际输入及反馈仍由动作/更新步骤登记。

按用户指令，通过原publish路径仅修订城市搜索“确认城市名称输入及搜索反馈”的reason，去掉“先确认可编辑”；旧快照及前后任务保存于records/060_editability_goal_20260921_01。任务状态、历史尝试及其他字段逐项核对未变，本次没有解除暂挂或执行输入。

17项聚焦离线检查通过；0HTTP、0GUI，尚未实测新目标下的模型决策。当前输入正例文件仍属于此前未提交的输入探索工作，修订后的完整运行源与清单另保存于记录目录。

### 13.17 三步与恢复/纠错统一为模块化手册（2026-09-21）

保留发现手册；动作按任务、目标观察、探索树、通用探索原则、共享动作空间、提交核对组织。更新按结果证据、区块增量及字段、异常分类、条件任务结果模块组织。异常恢复按目标、分类、策略、共享动作、回复填写组织；流程纠错独立说明冲突、能力、执行证据及输出，候选消歧单列。动作/动作空间与字段由普通动作和恢复共同读取；通用/探索验证原则由动作和纠错共同读取，删除解释旧任务措辞的补丁。

当前组装入口见遍历prompt/README.md。只重组固定指令及模块引用，不改变动作空间、输出schema、登记路由、预算或回执边界。初次assemble/01清单是历史实验入口，当前发现由discovery_step驱动；旧片段和用户未提交改动不擅自删除。任务提出及功能目录仍为已有独立调用，本次不重写它们的接口。

47项聚焦离线测试通过，包含动作目标、更新异常路由、恢复、纠错和发现相邻合同；两处Python入口静态编译通过。用0082/0087/0060/0025/0088保存请求组装五份完整阅读稿，schema逐一相同。0新增HTTP、0GUI，未声称模型遵循或当前阻塞已解决。日志见artifacts/tmp_tests/all_manual_20260921/final.log；实际组装稿、schema对照、冻结源及说明见records/061_pipeline_manuals_20260921_01。


## 发现后异常分流修正（2026-09-21）

四应用批次063中，Markor首次发现正确登记blocking_popup且无业务区块，但run_task_step只在发现之前检查恢复状态，随后组装普通动作上下文，触发records[None]。运行器现在复用同一恢复分流函数，在首次发现及任务清点触发的补发现结束后重新检查已提交的next_action_mode；recover/recover_scope/review_result交给已有恢复循环，普通动作不抢先组装。恢复后的重新发现及原单轮预算沿用现有实现。

验证：test_stepwise_discovery_dispatch.py四个用例在修正前均因错误组装普通上下文失败；修正后连同test_recovery_discovery.py、test_unified_stepwise_recovery.py共19项通过。日志：artifacts/tmp_tests/discovery_recovery_20260921/。仅离线验证，未新增模型调用或设备动作；063现场及冻结源保持原样。


## 导航路线作为建议（2026-09-21）

已知图的最短路径仅供参考，不代表全局最短，不再限制动作只能选择第一条边。目标区块当前不可交互时，即使无已知路线，也向Luna提供正常动作请求、当前已登记可定位控件及系统返回；固定模块“动作/探索导航路线.prompt”鼓励尝试更直接路线，仍保持单步、当前定位及执行后核验。未知/未定位入口不得猜坐标。没有已确认可交互区块时不凭空开放导航。

跨当前区块的控件候选携带后台owner，视觉绑定成功后使用实际owner登记动作，工作目标保持不变。return_to为尝试返回的目标，不是已到达事实；边仍只由更新步观察产生。局部任务继续逻辑保留，本次不新增列表去重/记录合并能力。

验证：56项相关离线测试通过，覆盖路径不存在、可偏离推荐路径、跨区控件实际归属、未知目标拒绝、系统返回及登记相邻合同。用063的Broccoli原账本生成请求，stage从region_history变成action_selection，7个当前候选、allow_back=true；没有调用模型或执行GUI。请求及日志：artifacts/tmp_tests/route_advice_20260921/。063冻结源和历史记录不改。


## 已知路线自动视觉回溯（2026-09-21）

visual_backtrack.py接入同一run_task_step入口。导航请求存在已验证click/back路线时，每轮自动走一条边，连续会话衔接后续边，不调用模型；原当前区块待办仍优先，已经开始的回溯才持续沿路。入口外观结合历史相对整屏位置消歧；来源及预期落点采用完整历史截图匹配（双半区边缘一致性至少0.85），模糊/缺图转Luna，不降低阈值。此实现偏保守，布局或动态数据变化可能提前交接。

普通回溯记录在run/navigation_replays，计入单轮GUI预算及actual_navigation_actions；不新增Region、控件、任务、动作或跳转边。只发布运行位置快照及临时定位映射，控件当前观察仅在组装请求时内存投影。动作后仍等待2秒截图。visual_navigation_pending.json在投递前落盘；中断续接先观察交接，不重放，也不允许启动器先激活其他应用改变未确认现场。

失败保存目标、历史边、回执、截图和原因，下一轮进入发现与登记，原目标保留；失败边不立即自动重试。Luna接管可选择其他入口；报告none且说明未知入口时转发现，再由普通动作/更新链登记新控件和真实跳转。普通回放与接管后的新探索不共用图写入路径。没有图中路线直接沿已有Luna导航流程，不猜反向边。

验证：82项相邻离线测试通过；补充导航none交接及最终局部检查通过（8项视觉回溯、4项发现分流）。覆盖零模型调用的自动执行路由、图记录不变、实际匹配拒绝变化画面、同图标位置消歧、落点失败交接、投递中断不重放、未知入口先发现。Broccoli保存帧检查来源/落点自匹配成功，错误落点被拒。日志及命令对应测试文件在artifacts/tmp_tests/visual_backtrack_20260921/。未新增实机动作或模型调用；尚未验证实机连续回溯及Luna接管全链效果。
