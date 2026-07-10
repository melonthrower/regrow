# 跨应用功能组合设计蓝图 (Cross-App Capability Composition)

> 子代理产出。只读分析 + 设计，不改产品代码。
> 对齐北极星 (PROJECT_GOAL.md)：GUI遍历 → 可信状态图 → capability atom(带slots) →
> **参数化跨应用计划** → 实机rollout采集 → 带图上下文轨迹标注。
> 本文聚焦最后没做的那块：**让 A 应用的输出喂进 B 应用的输入槽**，组合出真实工作流。

---

## TL;DR（给协调者）

- **现有机件能做到哪**：执行层（`scenario_executor`）**已经能跨应用**——`step.app_name` 变化时
  自动 `_switch_app()`，并维护一个 `app_name → StateGraph` 的多图字典 (`supplement.graphs`)。
  单应用 capability **已带 slots**（`Capability.slot` / `param.element_map` / runtime-slot 占位），
  多个 app 的能力图也都已产出（约 20 个 app 各有 `page_capabilities.json`）。
- **最大缺口**：**生成层全程单应用**。`CapabilityInstructionGenerator` 只 `load_capabilities`
  一个 `node_dir`、`to_scenarios(app_name=...)` 把所有 step 钉死成同一个 app，
  `apps_involved=[app_name]`。**没有任何"把 A 的 observable 读出来注入 B 的 slot"的传参机制**——
  runtime-slot 只在**同一条 scenario 的最终屏幕**回读 (`_resolve_runtime_on_final`)，
  读出来只写进数据集元数据，**不会回灌给后续 step 当输入值**。
- **多槽方案要点**：一个 capability 当前只认一个 `slot`/一个值；多槽需把 `_Cap`/`CapabilityRef`
  从"单 slot 单 value"升级成"slots 列表 + values 字典"，instruction 生成 prompt 要求逐槽给值，
  执行后**逐槽**用 `_resolve_runtime_on_final` 的逐 slot 回读循环校验目标态（该循环已存在，只是当前每条只喂一个槽）。
- **推荐首个跨应用 pilot**：**Calculator → Gedit**。Calculator 算出一个数 → 把该数写进 gedit 新文档 → 保存。
  传参路径最干净：从 Calculator 结果显示读一个纯数字（observable），注入 gedit"编辑文本内容"的文本槽。
  备选更简：**Calculator → To Do**（结果写成一条待办，To Do 的"添加待办任务"是干净的 type=string 文本槽）。
- **落地前必须补的 3 件代码**：
  1. **跨应用计划数据结构**：让 `ScenarioStep.app_name` 真正按 ref 所属 app 设置 +
     `apps_involved` 收集所有 app（生成层改造）。
  2. **runtime 值的跨 step 传递总线**：一个 scenario 级 `blackboard: {slot: value}`，
     A 的 observable 回读后写入，B 的 step 取值时优先读它（执行层改造，复用现成回读函数）。
  3. **多图加载装配**：pipeline 入口把"参与的几个 app 的图 + capabilities"一起 load 进
     `supplement.graphs` 和一个**合并能力清单**，供跨应用 planner 选 atom。

---

## 1. 现有机件审计

### 1.1 逐文件总结

| 文件 | 角色 | 跨应用相关现状 |
|---|---|---|
| `capability_synthesizer.py` | 图节点 → `page_capabilities.json`（capability atom 抽取） | 产出 `Capability{name, param_type, slot, values, element_map, source, explain}`。**单 slot**。已支持参数化归并（`slot`+`element_map`）。**纯单应用**：每次喂一个 app 的 node_dir。|
| `capability_instruction_gen.py` | capabilities → 用户指令 → executor Scenario | **整个生成回路的单应用瓶颈**。`load_capabilities()` 只扫一个 `node_dir`；prompt 让 LLM 串 cross_page（**同一 app 内跨页**，不是跨 app）；`to_scenarios(app_name="setting")` 把每个 step 钉死成同一个 app；`apps_involved=[app_name]`。runtime-slot 机制完整（`is_runtime`/`<runtime>`/`runtime_slots`），但只服务于"实机看页面再填值"，**不服务于"从别的 app 读值"**。|
| `command_planner.py` | 自由命令 → VLM 拆功能 → 节点定位 → 拓扑/优先级/最短路调度 | 有 `depends_on`（功能间依赖）+ 最短路贪心排序——**这是最接近"计划"的现成件**。但 `self.gen`（单 generator）、`self.sg`（单 graph）、`_node_dist` 走单图 `shortest_path`。**单应用**。`value` 字段已有 `<runtime>` 概念但无跨 app 传递。|
| `subtask_chain_builder.py` | atoms → 按图边串成多步链 | 沿 `networkx` 单图边走（`predecessors`/`out_edges`/`shortest_path`）。**单图**，跨 app 无边（两个 app 的图是两张独立图）。|
| `task_composer.py` | chains+branches → Scenario（conditional/sequential/impossible/backtrack/scroll） | 全程 `self.app_name` 单值，每个 builder 都 `apps_involved=[self.app_name]`。**完全单应用**。但它的 conditional 结构（`Constraint.observable_condition` + true/false 分支）是北极星 §5 decision trace 的现成骨架。|
| `scenario_executor.py` | Scenario → 实机 rollout | **跨应用执行已实现**：①构造时收一个 `supplement`（`GraphSupplement`，内含 `graphs: Dict[app_name, StateGraph]`）；②`_execute_sequential` 在 `step.app_name != current_app and step.app_name in self.supplement.graphs` 时调 `_switch_app(step.app_name)`，跨 app 时 `prev_state_id=""`（不跨 app 连边）；③`_switch_app` 健壮（launch + 前台校验 + 重试，防 GIMP→Calc 串窗）；④`_resolve_runtime_on_final` 逐 slot 回读最终屏幕的实际值。|
| `graph_supplement.py` | 多图注册/匹配/持久化 | **天然多应用**：`graphs: Dict[app_name, StateGraph]`，`match_current_state(app_name,...)` / `register_*` 全部按 app_name 索引。跨 app 基础设施在这层是齐的。|

### 1.2 跨应用现状结论

- **能不能跨应用组合？** 执行层**能**（`_switch_app` + 多图字典已就位、健壮）；
  生成层**不能**（所有 planner/composer/instruction-gen 都钉死单 `app_name`，
  没有"多 app 合并清单"，没有"跨 app 选 atom"的 planner）。
- **单应用 capability 是否已带 slots？** **是**。`Capability.slot` + `param.element_map`（参数化归并）
  + runtime-slot（`source=discover_at_runtime` / enum 无值 → `<runtime>`）。但**只支持单 slot**。
- **应用间传参有没有机制？** **没有**。runtime-slot 只在同一条 scenario 末尾回读自身屏幕值，
  写进数据集 `resolved_runtime`，**不回灌给后续 step**。A→B 的值传递（A 的 observable → B 的 slot）
  在任何层都没有实现。

### 1.3 缺口清单（按北极星缺口）

| # | 缺口 | 所在层 | 北极星条目 |
|---|---|---|---|
| G1 | **多 app 能力清单**：没有把多个 app 的 `page_capabilities.json` 合并成一份可跨 app 选 atom 的清单 | 生成 | §2 组合 atoms |
| G2 | **跨 app planner**：`command_planner`/`instruction_gen` 不能让一条计划的 step 落在不同 app | 生成 | §2 ParameterizedPlan |
| G3 | **app 间传参总线**：A 的 observable 读出 → 注入 B 的 slot，无任何数据通道 | 执行 | §3 注入参数 / observables |
| G4 | **observable 抽取**：capability atom 有 `param`（输入），但**没有 `observables`（输出读什么）字段**——北极星 atom schema 里有，synthesizer 没产出 | 抽取 | §1 atom schema (`observables`) |
| G5 | **跨 app step 的 app_name 正确标注**：`to_scenarios` 把所有 step 钉死单 app，需按 ref 所属 app 设置 | 生成 | 执行前提 |
| G6 | **跨 app 图上下文标注**：导出/标注层 `apps_involved`、跨 app 边（A 末态→B 初态的"逻辑边"）无记录 | 标注/导出 | §3 步骤6"来自哪些 graph atoms" |
| G7 | **逐槽多参数**：一个 capability 只认单 slot/单值 | 抽取+生成+执行 | 用户明确要的"多参数(多槽)" |

---

## 2. 多参数（多槽）方案

**现状**：`Capability.slot`(单字符串)、`CapabilityRef.value`(单字符串)、`ScenarioStep.current_value`(单值)。
一条指令对一个能力只能填一个值（如 缩放=200%）。

**目标**：一个能力可填多个槽（如"把缩放设 X **且** 把方向设 Y"），执行后**逐槽验证**目标态。

### 2.1 数据结构改动点（只设计）

- `capability_synthesizer.Capability`：新增 `slots: List[SlotSpec]`，
  `SlotSpec{name, param_type, values, element_map, source}`。保留旧 `slot/param_type/values` 做向后兼容
  （单槽 = `slots` 长度 1）。synthesizer 的 prompt 第 3 条"参数化归并"扩成"**一个功能可有多个独立参数维度**，
  每个维度给一个 slot"（如显示页"调分辨率 + 调方向 + 调缩放"可合成多槽或拆多功能——优先拆多功能更稳，
  多槽留给"同一控件组的强耦合维度"）。
- `capability_instruction_gen._Cap` / `CapabilityRef`：`value:str` → `values: Dict[slotname, str]`。
- `ScenarioStep`：`current_value:str` → 增 `slot_values: Dict[str,str]`（保留 `current_value` 向后兼容）。

### 2.2 指令生成改动点 (`capability_instruction_gen`)

- `_inventory_text()`：每个功能列出**所有槽**（`槽1=.. 槽2=..`）。
- `_PROMPT` / `_PROMPT_LONG` 第 4 条参数处理：要求"若功能有多个槽，`params` 里**每个槽都给值**"。
- `_resolve_refs()`：`params` 按 `cap.slots` 逐槽取值填进 `CapabilityRef.values`；
  任一槽是 runtime 就进 `runtime_slots`。
- `to_scenarios()`：把 `ref.values` 整包塞进 `ScenarioStep.slot_values`；`low_level_instruction`
  渲染成 `功能名 → 槽1=v1, 槽2=v2`。

### 2.3 目标态逐槽校验改动点 (`scenario_executor`)

- `_resolve_runtime_on_final()` **已经是逐 slot 循环**（`for slot in todo:` 逐个回读最终屏幕、
  与 UNKNOWN 比对）。多槽下只需：把校验来源从"scenario 级 runtime_slots"扩成"每个 step 的
  `slot_values` 的全部 key"，对**每个槽**问一次 VLM"现在『槽』实际生效的值是多少"，
  与计划值比对 → 逐槽 pass/fail，写进 `resolved_runtime` 和一个新的 `slot_verification: {slot: {planned, observed, ok}}`。
- 执行动作时（`_execute_step` 的 TYPE/CLICK 分支）：从 `slot_values` 而非单 `current_value` 取本步要设的值；
  多槽功能 = 同一页多个子动作（可能展开成多个内部 action），这块复用现有单值回路逐槽循环即可。

> 多槽与跨 app 正交：多槽是"一个 atom 内多维度"，跨 app 是"多个 atom 跨进程"。先做哪个都行；
> 建议**先跨 app pilot**（价值更高、改动更聚焦），多槽随后增量加。

---

## 3. 跨应用组合具体设计

### 3.1 能力图盘点（已确认真有的原子，非假设）

> 下表 capability 名来自实际 `result_*_2606*/**/page_capabilities.json`（已 grep 确认）。

| App | 结果目录 | 关键原子（确认存在） | 角色 |
|---|---|---|---|
| Calculator | `result_calculator_260618` | `输入数字`(enum)、`执行计算`/`得出计算结果`/`执行计算得出结果`(none)、`选择单位转换的源/目标单位`(enum)、`输入角度数值执行单位转换`(continuous) | **值的源**（结果可读） |
| Gedit (文本编辑器) | `result_gedit_260619` | `新建空白文档`/`创建新文档`(none)、`编辑文本内容`(string/continuous)、`保存当前文档`(none)、`设置文档名称`(string) | **文本汇**（写入+保存） |
| To Do | `result_todo_260619` | `添加待办任务`(string)、`输入并添加今日待办任务`(text)、`触发添加任务操作`(none)、`创建新待办清单`(none) | **文本汇**（最干净的输入槽） |
| System Monitor | `result_system_monitor_260618` | `查看进程资源使用信息`(none)、`查看指定进程的详细信息`(enum)、`按指定指标排序进程列表`(enum)、`搜索筛选进程`(string) | **值的源**（读 CPU/内存数值，但读出的是 observable，非现成 slot） |
| Calendar | `result_calendar_260618` | `创建新日历事件`(none)、`查看或编辑指定日期的日历事件`(enum)、`搜索日历事件`(none) | 文本汇（事件标题，需先建事件再输入，链更长） |
| Files | `result_files_260619` | 目录导航/筛选为主 | 保存目标定位（gedit 保存对话框落点） |

**关键判断**：所有这些 app 都**没有显式 `observables` 字段**（G4）——"读 Calculator 结果""读 CPU 占用"
目前只能在执行时用 `_resolve_runtime_on_final` 的"看截图回读一个值"能力**临时**实现。
这正是跨 app 传参要复用的现成钩子。

### 3.2 三条跨应用工作流设计

#### 工作流 A（推荐 pilot）：Calculator → Gedit「算个数→写进笔记→存文件」

- **atoms**：
  - `calculator::输入数字`(slot=操作数) → `calculator::执行计算得出结果`
  - `gedit::新建空白文档` → `gedit::编辑文本内容`(slot=文本) → `gedit::保存当前文档`
- **参数传递**：A 的 observable = Calculator 结果显示区的数字（执行 `执行计算得出结果` 后，
  用 `_resolve_runtime_on_final` 风格的"看截图读结果"问 VLM"计算器当前结果是多少"）→ 写入 blackboard
  `{calc_result: "..."}` → 注入 B 的 `gedit::编辑文本内容` 文本槽（`slot_values["文本"]=calc_result`，
  或 instruction 模板 `把计算结果 {calc_result} 记下来`）。
- **entry**：Calculator 首页（home node）。**success**：gedit 文档内容含该数字且已保存（保存对话框消失/标题无 `*`）。
- **预期步数**：~9-12（Calc 输入几位数字+运算符+= 约 4-6；switch；gedit 新建 1 + 输入 1 + 保存 2）。

#### 工作流 B（备选，最简）：Calculator → To Do「把算出的数记成一条待办」

- **atoms**：`calculator::执行计算得出结果` →（switch）→ `todo::添加待办任务`(slot=任务文本, type=string)。
- **参数传递**：同 A，Calc 结果 observable → blackboard → To Do 的 `添加待办任务` 文本槽。
  **To Do 的输入槽是最干净的 type=string 单文本框**（不像 gedit 还要先新建+后保存），传参点单一明确。
- **entry**：Calculator 首页。**success**：To Do 列表新增一条文本含该数字的待办。
- **预期步数**：~6-8。**是三条里链最短、传参点最少的**。

#### 工作流 C（演示"读数值→记录"，但有难点）：System Monitor → To Do「读 CPU 占用→记一条待办」

- **atoms**：`system_monitor::查看进程资源使用信息`（读 observable）→（switch）→ `todo::添加待办任务`。
- **参数传递**：observable = System Monitor 资源页的某个数字（如总 CPU% 或某进程内存）。
  **难点**：这个值不是某个 slot 的"已选中值"，而是动态读数——`_resolve_runtime_on_final` 的提问要改成
  "看截图读出 CPU 总占用百分比"这类**纯 observable 读取**，且系统监视器数值实时跳动 → 同一任务两次跑值不同
  （北极星可接受：live rollout 本就记录真实观测值）。
- **entry**：System Monitor 资源标签页。**success**：To Do 新增一条含该读数的待办。
- **预期步数**：~5-7。**适合做"读数值→记录"范式的第二个 pilot，但不建议作为首发**（observable 不稳、校验难）。

### 3.3 执行这些需要补的代码（只设计）

1. **跨 app 切换可靠性**：执行层 `_switch_app` 已健壮，**够用**。需补的是**生成层正确标注 `step.app_name`**
   （G5）——否则 `_switch_app` 永远不触发（当前所有 step 同 app）。
2. **app 间 runtime 值传递**（G3，核心）：
   - 在 `scenario_executor` 加一个 scenario 级 `self._blackboard: Dict[str,str]`（每条 scenario 开头清空）。
   - 某 step 标注 `produces_observable: {name, read_prompt}`（A 的"读结果"step）→ 执行后用现成
     "看截图读一个值"逻辑（`_resolve_runtime_on_final` 抽出的单值版）读出 → 存 blackboard。
   - 某 step 标注 `consumes: {slot: blackboard_key}`（B 的"写入"step）→ 取值时优先 `self._blackboard[key]`，
     回退到 `current_value`/`<runtime>`。
   - 生成层在跨 app 计划里把 A 的"读"step 和 B 的"写"step 用同一 blackboard key 关联。
3. **跨 app 图上下文标注**（G6）：导出层（`export_benchmark`/`collection_writer`）记录
   `apps_involved`（多值）、每个 step 的 `app_name` 与 `graph_node_id`、以及一条**逻辑跨 app 边**
   `{from: (appA, A末态node), to: (appB, B初态node), via: blackboard_key}`，
   让轨迹仍能"用图结构解释"（北极星 §3 步骤6）。
4. **多图装配**（G1）：pipeline 入口接受**多个 app 的 result 目录**，分别 load StateGraph 进
   `supplement.graphs`，分别 load capabilities 进一份**带 app 前缀的合并清单**（`app::page::功能名`）。
5. **跨 app planner**（G2）：最务实——**不写新 planner，先用模板**。
   pilot 阶段手写跨 app 计划模板（A 读 + switch + B 写），把 blackboard key 写死。
   验证可靠后再把 `command_planner` 升级成多 generator/多 graph（`depends_on` 已能表达 A 在 B 之前）。

---

## 4. 推荐第一个跨应用 Pilot

### 选 **工作流 B：Calculator → To Do**（首发）；**工作流 A：Calculator → Gedit** 作紧随其后的第二个。

**为什么选 Calculator → To Do 首发**：

1. **传参点唯一且干净**：源是 Calculator 结果显示区一个**纯数字**（最容易让 VLM 看截图读准的 observable）；
   汇是 To Do `添加待办任务` 的**单个 type=string 文本框**（不需要先新建文档、不需要后保存对话框，
   写入即落地）。整条链只有**一个**传参跳转点，最小化失败面。
2. **两个 app 图都已就绪**：`result_calculator_260618`（10 节点）、`result_todo_260619`（5 节点），
   都是小图，switch 后定位目标 atom 的图导航短、不易迷路。
3. **链短**（~6-8 步），长任务可靠性要求最低，最可能一次跑通，适合作为"跨 app 传参机制"本身的验证载体。
4. **复用度最高**：验证通过的 blackboard 传参 + 跨 app step 标注，可**原样**套到工作流 A（只是 B 端换成
   gedit 的"新建→编辑→保存"三步），再套到工作流 C（只是 A 端换成 System Monitor 的 observable 读取）。

**首发 pilot 的最小成功判据**：Calculator 算出 `N` → switch 到 To Do → 列表里出现一条文本含 `N` 的待办；
数据集里该 episode 的 `apps_involved=[calculator, todo]`、含一条 blackboard 传参记录、含跨 app 逻辑边。

---

## 附：落地顺序建议

1. **G4 observable 字段** + **G3 blackboard 传参总线**（执行层，复用 `_resolve_runtime_on_final`）。
2. **G1 多图装配** + **G5 跨 app step 标注**（生成层，pilot 用手写模板，不动 planner）。
3. 跑通 **Pilot B (Calc→To Do)** → 验证传参 → 套 **Pilot A (Calc→Gedit)**。
4. **G6 跨 app 图上下文标注**（导出层）。
5. **G7 多槽** 增量加（与跨 app 正交）。
6. **G2 跨 app planner**（把 `command_planner` 升级成多 app）——最后做，可靠性到位后才值得。
