# 项目目标：能力图驱动的 GUI 轨迹数据生成

这份文档是当前项目的目标说明。后续修改图遍历、能力抽取、任务生成、实机采集或数据导出之前，请先按这份目标对齐。

## 核心定位

我们的项目目标不是直接生成固定任务模板，也不是穷举点击所有 a11y 元素，而是：

```text
GUI 遍历
-> 可信状态图
-> 应用能力图 / capability atom 抽取
-> 参数化跨应用计划生成
-> 实机 rollout 采集
-> 带图上下文的轨迹标注
-> 训练和评测数据
```

图探索产出的是应用能力图，不是具体任务。具体任务里的参数，比如"华盛顿""买伞""去某个公园"，是在后续实机采集时注入的。

当前阶段先不考虑多路解法评测。一个任务先保留一条主执行轨迹，必要时附带错误分支、回溯、scroll 或 impossible 的图证据。

## 1. 遍历图阶段：提取 Capability Atom

遍历图不负责穷举"查华盛顿天气"这种具体任务。它负责发现一个应用有哪些可执行能力、从哪里开始、怎么做、成功状态是什么、能观察到什么、失败后怎么退回。

例子：

```text
Weather app:
- query_weather(location)
- inspect_rain_status()
- inspect_temperature()
- inspect_air_quality()

Shopping app:
- search_product(query)
- inspect_product_detail()
- add_to_cart()
- purchase_or_checkout()

Maps app:
- set_origin(place)
- set_destination(place)
- choose_transport_mode(mode)
- inspect_route()

Notes app:
- create_note()
- type_note(content)
- save_note()
```

一个 atom 不是自然语言模板，而是一个可参数化操作能力：

```json
{
  "atom": "query_weather",
  "app": "weather",
  "slots": ["location"],
  "entry_state": "...",
  "success_state": "...",
  "trajectory_skeleton": ["click search", "type {location}", "submit"],
  "observables": ["rain_status", "temperature", "air_quality"],
  "recovery": ["clear search", "back to home"]
}
```

图的价值是告诉我们：这个 app 能做什么、从哪里开始、怎么做、成功后能观察到什么、失败后如何退回。

## 2. 任务生成阶段：组合 Atoms，不组合固定话术

用户指令应该贴近人的表达方式，但底层不应该是手写自然语言模板，而应该是能力组合计划。

例如：

```text
query_weather(location=A)
if rain_status == raining:
    search_product(product=umbrella)
    add_to_cart_or_purchase()
else:
    search_route(destination=xx park)
record_summary_in_notes()
```

自然语言只是最后的表达层：

```text
帮我看看华盛顿今天会不会下雨。如果下雨，就去购物网站找一把伞；
如果不下雨，就查一下去林肯公园的路线，并把结果记到备忘录里。
```

关键点是：底层不是"天气-购物-地图模板"，而是 capability atoms 的组合。

## 3. 实机采集阶段：用参数实例化并验证

因为遍历时不会直接遍历到"华盛顿天气"，所以后续采集必须是 live rollout。

流程：

1. 从图里选择 atoms，例如天气查询、购物搜索、地图导航、备忘录记录。
2. 注入参数，例如 location=Washington、product=umbrella、destination=xx park。
3. 在 VM 或真实环境里执行 atom 的 trajectory skeleton。
4. 根据真实 UI observation 读取结果，例如是否下雨。
5. 根据 observation 走对应分支。
6. 保存真实线性轨迹，同时记录它来自哪些 graph atoms。

这样采到的是实际轨迹，但轨迹背后有图结构解释。

## 4. 类人试错和回溯

模拟人类试错不应该靠随机乱点，而应该生成图上合理的试错。

例如目标是"买伞"，agent 可能先点进一个看起来合理的类别页，发现不是搜索入口，然后回退，再使用搜索框：

```text
Shopping home
-> click category "Outdoor"
-> product list, not relevant
-> backtrack to Shopping home
-> click search
-> type "umbrella"
-> product results
```

这条轨迹仍然可以是线性的，但监督信号不是简单线性的。每一步可以标注为：

```text
progress
exploration
wrong_branch
backtrack
recovery
evidence_check
impossible_stop
```

对于 wrong_branch，可以额外记录：

```json
{
  "step_type": "wrong_branch",
  "reason": "plausible but not goal-directed",
  "recovery_target": "shopping_home",
  "graph_distance_before": 4,
  "graph_distance_after_recovery": 3
}
```

这样训练到的不是最短路径模仿，而是点错后知道如何恢复的能力。

## 5. 条件分支如何保存

一次真实采集只能走一个分支。例如：

```text
if raining:
    buy umbrella
else:
    search route
```

如果这次观察到没有下雨，executed trace 只会包含地图分支。但数据里仍然可以保存图级 decision trace：

```json
{
  "decision": "rain_status",
  "observed_value": "not_raining",
  "taken_branch": "route_to_park",
  "untaken_branch": "buy_umbrella",
  "untaken_branch_graph_path": ["..."]
}
```

训练时主要使用真实 executed trace；分析和评测时可以用 decision trace 解释为什么走了这个分支，以及未执行分支在图上对应什么能力。

这不是当前阶段要做的多路径解法评测。它只是条件任务的结构化记录。

## 6. 边界动作和 Scroll

很多任务失败是因为目标控件不在当前视口里。我们可以利用 a11y 树和图元数据生成需要 scroll 的轨迹。

典型模式：

```text
target exists in page inventory but is off-screen
-> scroll in the correct direction
-> verify target is visible
-> interact with target
```

scroll 是为了找到目标 UI 组件，不应该因为普通滚动产生大量虚假的功能节点。

## 7. Impossible 任务

项目还应该能生成轨迹级 impossible 任务，让"找不到目标时主动停止并报告"成为正信号，而不是让 agent 继续无效乱试。

这类任务不是简单说"应用做不到"，而是要求 agent 在轨迹中检查相关证据：

```text
inspect plausible pages
-> try relevant branch
-> recover or backtrack
-> inspect enough evidence
-> report task cannot be completed
```

重点是：impossible 轨迹也应该有图证据支撑。

## 核心对象

后续设计里优先使用这些对象，而不是叫 task template：

- CapabilityAtom
- CapabilityGraph
- ParameterizedPlan
- ExecutedTrace
- DecisionTrace
- RecoveryTrace

## 当前工程优先级

1. 先把 state graph 做可信：completion、reachability、executed / inferred edge、node creation gate、candidate filtering、no_explore reason。
2. 从图里抽取 capability atoms。
3. 用 atoms 生成 parameterized plans。
4. 做 live rollout collection，把具体参数注入实机执行。
5. 给 executed trace 加图上下文标注，包括 decision、recovery、scroll 和 impossible evidence。

## 给未来代理的提醒

如果你是 Claude、GPT 或其他在这个仓库工作的代理，请先按这份目标对齐：

- 图负责发现"能做什么"；
- 规划器负责组合"要做什么"；
- 实机采集负责验证"真的能不能做"；
- 数据导出负责保存"执行轨迹 + 图结构解释"。

当前阶段先不要把重点放在多路径解法枚举上。
