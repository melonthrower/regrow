# GUI-ReWalk 当前框架（权威现状）

最后更新：2026-07-10（working tree）

本文只描述当前可维护、可继续演进的框架。带日期的实验/评审文档是历史证据，不能覆盖本文。

## 1. 当前结论

框架现已统一为纯截图/VLM 路线：

```text
截图观察
  → 视觉感知与语义 grounding
  → 视觉状态身份与区域/元素账本
  → VisualTraversalEngine + VisualRouter
  → graph.json + node_artifacts
  → capability synthesis
  → capability-backed instructions
  → [待实现] visual collection executor
  → CollectionWriter + TrajectoryVerifier
```

旧 A11y 图遍历、旧随机游走、`ScenarioExecutor`、旧 scenario/atom/chain pipeline 及其运行入口已经删除，不再提供兼容层。环境 observation 只包含截图和可选 terminal；动作仍通过 pyautogui/ADB 执行。

## 2. 当前入口

| 入口 | 状态 | 作用 |
|---|---|---|
| `gui_rewalk/run_visual_traversal.py` | 当前主入口 | 桌面/Android 纯视觉遍历；也支持单图 perception-only |
| `gui_rewalk/run_capability_synth.py` | 当前离线入口 | 从视觉节点产物合成 `page_capabilities.json` |
| `run_local_visual.ps1` | 本地部署入口 | 以仓库相对路径启动 VMware 桌面视觉遍历；凭据只从环境变量读取 |
| visual collection runner | 尚未实现 | 必须按第 7 节契约重写，不能恢复旧执行器 |

所有指向 `run_random_walker.py`、`run_scenario_pipeline.py`、`run_capability_collection.py`、`run_parallel_collect.py` 的旧脚本已退役。

## 3. 活跃模块边界

### 3.1 环境与 VLM

- `env/desktop_gui_gen_env.py`：桌面 VM/容器 reset、截图、terminal、动作与录屏。
- `env/android_gui_gen_env.py`：Android emulator 生命周期、截图、terminal 与动作。
- `env/android_controller.py`：ADB/AndroidWorld 截图、动作、应用生命周期。
- `env/osworld_reload.py`：桌面 guest HTTP 控制；不再请求 `/accessibility`。
- `env/gui_gen_agent.py`：220 行截图-only VLM transport，只保留 `predict_mm`、超时/重试、JSON 解析与 reset。
- `src/core/app_lifecycle.py`：跨平台启动、重置、窗口聚焦与裁剪；不解析 UI 树。

### 3.2 图遍历

- `src/core/visual_traversal/visual_engine.py`：主循环、frontier、滚动聚合、动作事务和落地验收。
- `visual_perception.py`：截图 grounding、命名和候选构建。
- `visual_state.py`：页面身份与元素身份。
- `region_registry.py`：node → region → element 的覆盖账本。
- `visual_router.py`：图内恢复/返回目标节点。
- `visual_resume.py`：从持久化图原子恢复运行态。
- `visual_cache.py` / `visual_agents.py`：按角色缓存 VLM 结果并提供语义判定器。
- `graph/state_graph.py`：纯视觉图存储；只负责节点/边、异常按钮记录、视觉 fingerprint、原子保存和加载。
- `graph/mobile_ops.py`：Android lifecycle/foreground 工具。

`visual_engine.py` 仍约 4,760 行，是下一轮结构性拆分的主要对象；但不能以破坏动作事务或 Router 状态一致性为代价机械切文件。

### 3.3 能力、指令和采集支撑

- `scenario/capability_synthesizer.py`：只读 `screenshot.png`、视觉 `elements.json` 和节点元数据。
- `scenario/capability_instruction_gen.py`：从 capability 生成带 grounding refs 的指令数据，不再转换为旧 Scenario。
- `scenario/collection_writer.py`：保留为视觉 rollout 的落盘与图距离标注组件，目前没有正式执行入口。
- `scenario/trajectory_verifier.py`：规则质检与可选 VLM 质检。

## 4. 当前遍历工作流

1. 环境取得截图并确认目标应用处于前台。
2. 感知层输出视觉元素：稳定 ID、名称、类型、category、bbox/center、region、selected/modal/back 等属性。
3. `VisualStateRegistry` 用截图证据、语义 region-set 和选中页签形成状态身份；例如 IPv4/IPv6 由 `tab_selected:<name>` 分离。
4. 引擎登记节点、筛选可探索候选、按 node/region/element 账本避免重复。
5. 点击前必须对实时帧重新 grounding/绑定；历史坐标不能直接作为执行坐标。
6. 动作后 settle，运行效果和落地页验收；只有成功动作才提交 visited/region/edge/memory。
7. 若点击后 Focus Guard 确认目标窗口消失或出现崩溃对话框，按钮以 `app_crash` 记入异常账本并终止重试；不写边、不写成功 region/memory 覆盖。外部应用/系统浮层不使用该判据。
8. 需要返回其他 frontier 时由 `VisualRouter` 规划；无可靠路径时 hard reset 到根再路由。
9. 图与节点产物周期性原子保存，可由 `visual_resume.py` 恢复。

正式入口启动 `tools/live_status.py` 时会传入被监督的遍历 PID。监视台不以
“日志静默”猜测结束（单次 grounding 最长可静默 150 秒）；进程真正退出后读取
`graph.json`，输出节点/实测边/已提交动作、最新区块与导航覆盖、停止原因、页面示例，
并汇总离开应用/闪退、Router hard reset、隔离点击/边、VLM/grounding 失败和关键感知
失败。只有 `frontier_empty` 显示“遍历已完成”，预算或异常退出均显示“遍历已停止”。

`preserve_initial_surface=True` 可把调用方预先打开的模态框直接作为根；默认冷启动仍会先清理干扰弹窗。

## 5. 数据契约

### 5.1 graph.json

节点至少包含：

- `state_id`, `state_type="visual"`, `app_name`
- `screenshot_path`, `visual_fingerprint`, `elements`
- `action_path_from_root`, `visit_count`, `unreachable`, `page_name`

边至少包含：

- `source`, `target`, `action`, `element_id`, `element_label`, `region`
- `semantic_description`, `effect_verdict`, `effect_note`
- `landing_verified`, `target_page_name`, `timestamp`, `action_index`

图顶层保存 `app_name`、`action_counter`、`stop_reason`。loader 同时兼容 NetworkX 的 `edges` 与历史 `links` 键，并恢复 `stop_reason`。

图顶层还保存 `abnormal_buttons[]`：`state_id/element_id/element_uid/element_name`、
`region/region_id`、`reason/detail/action`、首次/末次时间与出现次数。对应源元素写
`abnormal_reason/abnormal_detail` 和 `visited=true`，但 resume 明确不把它恢复为成功点击
账本；共享 region 通过 `(region_id, normalized-name)` 跳过同一异常按钮，无稳定 region
时退化为节点局部 key。异常按钮不产生目标边。

### 5.2 node_artifacts

每个视觉节点的核心证据：

```text
node_artifacts/<state_id>/
  screenshot.png
  elements.json
  state_meta.json
  page_capabilities.json     # capability synthesis 后生成
```

不存在 `a11y.xml`。下游只能引用视觉 element id 和截图证据。

### 5.3 capability/instruction

Capability 必须回指视觉 `elements` 或 `element_map`；没有可靠视觉元素时可保留描述，但执行器必须在实时截图重新 grounding。Instruction 通过 `capability_refs` 记录 `node_id`、`target_node`、元素引用、参数值和 runtime slot。

## 6. VLM 调用 workflow

遍历阶段把角色拆开，但通过 `visual_cache.py` 对同帧、同 role、同 prompt 复用结果：grounding、页面身份、落地验收和异常/焦点判定各自拥有更窄的输出契约。拆分没有隐式增加旧 A11y 调用；`GUIGenAgent` 现在只发送文本和截图。

能力合成是遍历后的独立 VLM 步骤，不修改遍历图。后续采集允许为任务决策/完成判定调用 VLM，但应优先复用图中的语义、节点截图与当前帧 grounding，不能重复做已经缓存且仍有效的识别。

## 7. 新视觉采集框架的硬性契约

正式设计见 `design/modules/visual_collection.md`。核心要求：

1. 从 capability-backed instruction 和视觉图开始，不接收旧 Scenario。
2. 导航复用 `VisualRouter`、`VisualStateRegistry` 与实时 element relocation；不能另写一套页面匹配。
3. 每个动作遵循 `before screenshot → ground → execute → settle → effect/landing verify → identify state → commit`。
4. 失败必须 fail-closed：不写语义边、不提交 visited、不伪造 step completion。
5. 采集轨迹只保存截图、视觉 grounding、图节点/边和模型判断；不保存或请求 UI 树。
6. `CollectionWriter` 是落盘组件，不是执行器；旧 `reverse_*` 输入字段将在新执行器接入时统一为视觉 verifier 命名。
7. 批量采集必须由单写者或可合并分片写 manifest，不能恢复旧的“多个进程覆盖同一批级 JSON”。

## 8. 验证门槛

最小离线门槛：

```powershell
python -B tools/test_architecture_boundaries.py
python -B tools/test_visual_run_state_machine.py
python -B tools/test_visual_router.py
python -B tools/test_resume_from_graph.py
python -B tools/test_graph_quality_guards.py
python -B tools/test_vlm_timeout.py
python -m compileall -q gui_rewalk/src/core gui_rewalk/env
```

涉及真实遍历时还必须检查 graph 可 load、节点/边非零、node artifacts 完整、`stop_reason` 合理，并用调试台/图查看器核对落地边。当前这轮退役工作只做了离线验证，没有启动 VM 或调用 VLM。

## 9. 已知风险

| 优先级 | 现状 |
|---|---|
| P1 | `visual_engine.py` 仍过大，滚动、frontier 和动作事务需要按稳定边界继续拆分 |
| P1 | 新视觉 collection executor 尚未实现，当前不能进行正式采集 |
| P1 | 部分旧 collection schema 字段仍叫 `reverse_*`，接入新执行器时需迁移并保留显式版本号 |
| P1 | 工作树包含大量未提交研究与运行改动，跨机器复现仍依赖后续整理提交 |
| P2 | AndroidWorld 构造仍显式传 `install_a11y_forwarding_app=False`，这是阻止上游安装的安全开关，不是 observation 数据通道 |

## 10. 修改记录规则

每次改变框架行为时必须同时：

1. 更新本文“当前现状”对应章节。
2. 更新相关模块文档。
3. 在下方追加 changelog，写明行为、schema/CLI、迁移影响、文件、验证命令和结果。
4. 不得把仅有静态检查写成真机/VLM 已验证。

## 11. 变更日志

### 2026-07-10 / local deployment entry

- Entry point: 新增 `run_local_visual.ps1`，通过仓库相对路径定位 OSWorld、OmniParser 权重和 VMware `.vmx`；不再包含本机绝对路径或内嵌 API key。
- Distribution: 新增 `DEPLOY_LOCAL.md`，明确代码由 Git 分发，VM 与模型权重由独立制品分发；不把实验产物、凭据或大二进制文件加入仓库。
- Verification: PowerShell AST 语法检查、`run_visual_traversal.py --help`、architecture boundaries、visual run-state、visual router、resume、graph quality guards、VLM timeout、`compileall` 和 `git diff --check` 均通过；未进行 VM/VLM 运行时验证。

### 2026-07-10 / working-tree — 点击导致应用闪退时记录并跳过

- Trigger: Settings 实机续跑中 `Sound` 经每次实时重绑后仍使目标窗口消失，Focus Guard 重启后候选未退休，形成反复 grounding/点击/重启循环。用户随后手动关闭 VM；修复后未再次启动 VM。
- Classification: 复用现有 app-focus VLM 返回新增 `kind`，区分 `target_missing/crash_dialog`、`external_app/system_overlay/unknown`；兼容模型漏字段时从 reason 归一。完整 `(on_app, kind, reason)` 进入同帧 cache，不增加 VLM 调用。
- Transaction: 仅 `target_missing/crash_dialog` 在 relaunch 路径记录 `app_crash`；源元素退休，图顶层写 `abnormal_buttons`，不写语义边、不标成功 region/memory。共享区块在本轮和 resume 后均按 `region_id+name` 跳过，节点局部页面按 `state_id+uid/name` 跳过。
- Observability: live monitor 实时显示 `[异常按钮]`，结束摘要列出异常按钮名称与原因。
- Schema/migration: 新图可含顶层 `abnormal_buttons`，元素可含 `abnormal_reason/abnormal_detail`；旧图缺字段按空账本加载。根据两轮日志中 21 次 Sound→桌面证据，当前 14 节点 Settings 图已回填 `Sound/app_crash/r1`；纯内存真实图 resume 确认 Sound 不进入候选且没有被误计为 region 成功点击。
- Verification: `test_visual_cache.py`、`test_resume_from_graph.py`、`test_visual_run_state_machine.py`、`test_live_status_summary.py`、architecture boundaries、graph quality guards、candidate breakdown、Explorer done、click-effect、`py_compile` 均通过。只验证离线事务与持久化；未宣称修复后真机闭环。

### 2026-07-10 / working-tree — 调试台进程结束摘要

- Observability: `run_visual_traversal.py` 启动 live monitor 时显式传入当前遍历 PID；监视台等待进程真实退出，不使用日志静默超时。
- Final report: 结束时从 `graph.json` 读取节点、边、动作和页面名，并结合最新进度日志报告区块/导航覆盖、停止原因及闪退、hard reset、隔离、VLM/grounding、感知异常计数。`frontier_empty` 与未完成停止使用不同标题。
- Compatibility: 手工运行 `python tools/live_status.py <log>` 仍可用；无 `--pid` 时只有日志明确出现环境关闭信号才退出。已经启动的旧监视台进程不会热加载本次代码，下次启动自动生效。
- Verification: `C:\Users\Admin\miniconda3\envs\guiwalk\python.exe -B tools\test_live_status_summary.py` 通过；`py_compile` 与相关 `git diff --check` 通过。本项为离线/日志级验证，未等待当前真机遍历结束验证新窗口输出。

### 2026-07-10 / working-tree — 退役 A11y 与旧采集运行时

- Behavior: 环境 observation 改为截图/terminal；VLM agent 收敛为 screenshot-only `predict_mm`；StateGraph 收敛为纯视觉持久化并修复 `stop_reason` load。
- Removed: 14k A11y traversal、app_filter/completion/memory/logger/scroll 等旧图模块，ScenarioExecutor 与 atom/chain/generator/supplement 等旧 scenario 模块，random walker/reverse inference，旧 prompts、A11y converter/诊断脚本、旧入口和失效 launcher。
- Retained: visual traversal/router/resume/state、app lifecycle、visual StateGraph、capability synthesis/instruction schema、CollectionWriter、TrajectoryVerifier。
- Collection migration: 旧采集入口不再可用；后续按第 7 节重写 screenshot-only executor。
- Size: 当前 working diff 中 106 个 tracked 文件被删除，合计约 44,742 行；最大删除项是 14,359 行旧 traversal 和 3,403 行旧 executor。
- Verification: 19 个有效离线回归脚本通过，`tools/test_visual_router.py` 为 6 passed；视觉/能力入口 `--help`、active `compileall`、静态退休符号检索和 `git diff --check` 通过。两个 live modal 脚本的旧 env 参数已迁移，但本轮不重跑 VM/VLM，因此不计为真机验证。

### 2026-07-10 / working-tree — Settings 新图短程复测入口

- Security/entry: `run_visual_setting.ps1` 删除源码内嵌 API 值，只接受环境注入的 `DASHSCOPE_API_KEY`，缺失时立即报错。
- Experiment: 新图使用独立 result root、冷启动 Settings、VLM grounding、region dedup、导航落地验收和 live monitor；先以小预算发现结构性问题，再决定是否扩大。
- First-run finding/fix: Background 页 grounding 连续超时暴露统一 75 秒 timeout 对大结构化输出过短，以及 perception retry × transport retry 的放大。现在 grounding 使用单次 150 秒 role timeout（可由 `GUIWALK_GROUNDING_TIMEOUT` 配置），不再嵌套重试；其它 VLM role 仍使用 75 秒与原 retry policy。
- Graph safety: grounding 为空不再注册 `0 elements / EMPTY region_set` 节点。`_register()` 抛出 `PerceptionUnavailable`，主循环保存最后好图、设置 `stop_reason=perception_unavailable` 并保留未 commit 候选供 resume 重试。
- Artifact fix: `state_meta.json` 与 `node_index.json` 新增真实 `page_name`；离线 capability synthesis 不再仅依赖自身推断页面名。
- Observability: startup dismisser 在正常页面返回 `done` 时记录“normal frame confirmed”，不再误写“interruption flagged”。
- Verification: architecture、visual cache、VLM role timeout、modal candidate、visual run-state transaction（含空感知不污染图）、compileall 与 diff check 通过。前两轮真机稳定复现 Background 超过 75 秒；第二轮还定位出空节点污染，修复后等待第三轮验证。
- Third-run result: 单次 150 秒 grounding 下，Background 在约 75.6 秒成功返回（38 elements），证明旧 75 秒阈值会在响应即将完成时误杀。2 动作探针产出 Network/Bluetooth/Background 3 节点、2 条 `transitioned_consistent + landing_verified` 边，graph lint 0 error；`stop_reason=max_actions` 符合探针预算。
- Cost evidence: 17 logical calls / 17 transport attempts / 6 cache hits / 256.0s model latency。grounding 3 calls 占 201.5s（约 79%）和 7,396/8,483 completion tokens；正常吞吐瓶颈是整屏 grounding，不是普通 semantic role 或 retry。

### 2026-07-10 / working-tree — 视觉遍历质量与认知面收敛

- 所有点击改为实时重绑，导航效果/落地验收失败不提交图状态。
- 引入 selected tab 身份、modal 初始表面保留、Router 唯一回退路径、原子 resume、VLM role cache。
- 删除退休 `visual_backtrack.py` 及只覆盖旧回退实现的测试。
