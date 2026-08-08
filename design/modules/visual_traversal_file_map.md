# 视觉遍历文件维护地图

本页是 `gui_rewalk/src/core/visual_traversal/` 的逐文件维护合同。修改框架前先读 `design/CURRENT_FRAMEWORK.md`。

## 改功能去哪里

| 需求 | 首选文件 |
|---|---|
| 启动、resume、根节点采用 | `runtime/bootstrap.py` |
| frontier、无候选、route/backtrack | `runtime/scheduling.py` |
| 候选计划、stateful-before、risk | `runtime/scheduling.py` |
| live bind/scroll、action event、env.step | `runtime/execution.py` |
| guided 目标 Agent 的按需页面记忆、路线和 Region 工具 | `runtime/agent_tools.py` |
| 独立 autonomous 的主循环、自然页面图、Region/entry 账本与 GUI 工具 | `runtime/autonomous_loop.py`、`runtime/autonomous_protocol.py`、`runtime/autonomous_region_tools.py`、`runtime/autonomous_entry_tools.py`、`runtime/autonomous_action_tools.py` |
| off-app、relaunch、unknown landing 恢复 | `runtime/recovery.py` |
| stateful-after、effect/quarantine、落点 commit | `runtime/landing.py` 与 `state/registration.py` |
| post-click/Router 统一页面身份、旧状态快速继承 | `state/resolver.py`、`navigation/router.py`、`state/registration.py` |
| 新页面 Region 目录、单 Region 定位/清单与重试 | `block_first_inventory.py`、`runtime/region_observation.py` |
| Page/Variant、元素 UID、状态账本 | `state/identity.py`、`state/matching.py`、`state/registry.py` |
| region | `state/regions.py`、`grounding/region/` |
| 通用滚动和长图 | `grounding/scroll.py`、`grounding/stitch.py` |
| Region 长图联合定位与滚动后复核 | `visual_perception.py`、`runtime/execution.py` |
| 候选和路由 | `navigation/frontier.py`、`navigation/router.py` |
| prompt | `prompts/block_inventory.py`、`prompts/grounding.py`、`prompts/navigation.py` |
| Explorer 平台动作空间 | `action_space.py`、`prompts/exploration.py`、`agents/explorer.py` |

## 逐文件合同

| 相对路径 | 边界 | 负责/主要符号 | 输入输出与状态 | 上下游调用 | 对应测试 |
|---|---|---|---|---|---|
| `__init__.py` | package export | 公共符号 re-export；无业务实现 | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `action_space.py` | canonical | AndroidWorld/OSWorld 原生动作 schema 与校验 | 平台 + 原生 action → 规范化 action 或拒绝原因 | Explorer/Reverse Edge Explorer → scheduling/Router execution | test_candidate_identity_and_explorer；test_map_guided_identity |
| `agents/__init__.py` | package export | 公共符号 re-export；无业务实现 | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/common.py` | canonical | agent 共享 image/JSON/name helper | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/diagnostics.py` | canonical | transcript/debug sink | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/effects.py` | canonical | click effect verifier | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/explorer.py` | canonical | `selected_entry_id`/`selected_page_id` 解析、task-local 页面判断与直接动作、一次纠正与可选 Codex CLI Explorer 后端 | 最新完整截图 + 目标/压缩页面图/路线/任务动作历史/剩余动作数 → `CLICK/SCROLL/BACK/WAIT/FINISH/DEFER`；保存 Prompt/原始回复/后端信息 | runtime/scheduling → Explorer/element task → execution/frontier | test_candidate_identity_and_explorer；test_element_agent；test_confirmed_traversal_prompt_contracts |
| `agents/focus.py` | canonical | system app-focus guard | Android Activity/task 或桌面 window/PID/transient → `True|False|None` | engine/scroll runtime → system ownership → recovery/stop | test_desktop_app_focus；test_prompt_catalog |
| `agents/identity.py` | canonical | Page pairwise screenshot judge 与一次性双节点 Region 文本表 correspondence judge | complete screenshots 或两边 request-local Region 表 → same/NEW 或 Region 对应关系 | registration/engine → agent role → identity decision | test_map_guided_identity；test_semantic_block_identity；test_architecture_boundaries |
| `agents/interruption.py` | canonical | interruption/startup judge | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/memory.py` | canonical | page summary/memory agent | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/review.py` | canonical | grounding/region reviewer；Click Reviewer 对照未标注原图与同帧标注图 | original screenshot + annotated screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | test_semantic_inventory_grounding；test_architecture_boundaries |
| `artifacts.py` | canonical | ArtifactWriter：node/screenshot/index 持久化 | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `block_first_inventory.py` | canonical | 单调用 Page map、独立 Region locator 和 Region-local 功能入口观察 | 新页面完整截图或选中 Region → active surface Region 目录/最新 bbox/function_entries | registration/scheduling → Region observation → frontier | test_block_first_inventory；test_region_lazy_runtime |
| `capability_discovery.py` | canonical | discover_capabilities：portable capability candidates | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `grounding/__init__.py` | package export | 公共符号 re-export；无业务实现 | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/locate.py` | canonical | LocateContext/LocateRuntime：region map 构建与伺服定位、OCR/name anchor、closed-loop below-fold locate；SCROLL_MAP 常量 | Engine 显式注入 env/perception 与 5 个回调；读写 region_maps/map_seg_cache/map_anims_off/live-rebind observation | runtime/execution 或 Engine wrapper → LocateRuntime → scroll helper/perception/env | test_scroll_locate；test_live_sidebar_rebind；test_architecture_boundaries |
| `grounding/region/__init__.py` | package export | 公共符号 re-export；无业务实现 | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/region/registry.py` | canonical | RegionRegistry：region identity/shared coverage | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/region/scroll.py` | legacy compatibility | RegionScrollRuntime：调用方注入的旧 Region 分区缓存、稳定与去重；不再拥有 VLM segmentation Prompt | observation/elements/frames → regions、scroll evidence、composite/mapped elements | legacy registration/engine override → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/scroll.py` | canonical | ScrollRuntime：viewport aggregate/restore | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/stitch.py` | canonical | StitchRuntime：composite/tile perception/map-back | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `live_targeting.py` | canonical | LiveTargetingRuntime：fresh-frame rebind/fail-closed gate | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `stateful.py` | canonical | state_key 规范化与 active transaction inverse 匹配 | state_key/active mutation/element → 规范键或恢复候选判断 | perception/live targeting/identity/runtime scheduling | test_stateful_function_surfaces；test_router_confirmed_frontier_refresh |
| `navigation/__init__.py` | package export | 公共符号 re-export；无业务实现 | state/coverage/routing graph → ordered candidate 或 verified route | runtime scheduling ↔ frontier/router ↔ graph | test_explorer_done_override；router/run-state tests |
| `navigation/frontier.py` | canonical | FrontierContext/policy：coverage-ledger ordered candidates | state/coverage/routing graph → ordered candidate 或 verified route | runtime scheduling ↔ frontier/router ↔ graph | test_explorer_done_override；router/run-state tests |
| `navigation/router.py` | canonical | VisualRouter：verified graph route/replay/reset、expected_destinations 与 terminal-action 排除 | state/coverage/routing graph → ordered one-hop candidates 或 verified route；外跳恢复不持久化应用内 hop | runtime scheduling/registration ↔ router ↔ graph | test_map_guided_identity；test_visual_router |
| `prompts/__init__.py` | package export | 公共符号 re-export；无业务实现 | policy constants → effective prompt string | agent roles import；不访问 Engine state | test_architecture_boundaries 与 prompt contract tests |
| `prompts/block_inventory.py` | canonical | 已确认 Page map、Region locator、Region-local function-entry prompt | 完整截图或 Region 上下文 → Region 目录/bbox/function_entries | block_first_inventory.py | test_block_first_inventory；test_semantic_inventory_grounding |
| `prompts/interface_scope.py` | canonical | 仍供旧 correspondence/其他未迁移角色使用的界面定义 | 无运行时状态 → 中文定义字符串 | identity_candidates.py 旧角色 | test_prompt_catalog |
| `prompts/grounding.py` | canonical | target grounding、scroll-map、旧整页 inventory/review prompt 常量；不再含 Region segmentation 或长图入口清单 Prompt | policy constants → effective prompt string | agent roles import；不访问 Engine state | test_architecture_boundaries 与 prompt contract tests |
| `prompts/exploration.py` | canonical | 选择全局探索目标、在短期“探索 X”任务内选择下一动作，或从待办页面选择 page_id | 最新截图 + 全局目标事实，或目标/verified route/任务内动作历史/允许动作 → Explorer prompt | agents/explorer.py | test_candidate_identity_and_explorer；test_element_agent；test_confirmed_traversal_prompt_contracts |
| `prompts/navigation.py` | canonical | risk 与 Reverse Edge Explorer 两图 Prompt | A/B 描述、入口、平台 → 可见 CLICK / 平台返回 / null 合同 | `PageIdentityJudge.choose_return()` | test_map_guided_identity；prompt contract tests |
| `region_registry.py` | compatibility shim | 旧 RegionRegistry import → grounding/region/registry.py | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |
| `runtime/__init__.py` | package export | 公共符号 re-export；无业务实现 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/agent_tools.py` | canonical | 主 Agent 的声明式 `ToolSpec` 注册表、按需证据构建与统一分派；当前提供 `recall_page/find_route/inspect_region` | prompt-local Page/Region ref + `EvidenceMode` 所需图片 → `ToolResult(status/data/observation_changed/ledger_changed)`；原始图片不写入任务记忆，不直接写 Page/Edge | scheduling → Agent tool → existing Region/Router/memory contracts | test_element_agent；test_region_lazy_runtime |
| `runtime/autonomous_loop.py` | canonical independent entry | Qwen API 主 Agent 的完整截图/最小事实循环；按当前 phase 投影图或局部 ledger，生成严格动态 tool schema；阻挡当前任务的临时干扰按需调用独立 Handler 并绑定 `ignore/wait/hover/click/back/unresolved`，同任务最多三轮，Handler click 仍过 Click Reviewer；新 Region/新共享绑定先由独立 Region Reviewer 同时检查整图 coverage、equivalence 与主 Agent reason，通过后才落账，既有 Region 普通更新不增加调用；Reviewer 拒绝后暂存完整提案/裁决/frame/轮次，主 Agent重交完整划分和回应理由，下一轮 Reviewer同时收到 `previous_review`；初审加两次讨论复核最多三次 Reviewer 调用，第三次仍未 approve 则 `region_review_exhausted` 最终拒绝，无主 Agent强制写入旁路；Reviewer 固定真实点击目标，动作后 Agent 只判断结果；Page survey 的 entry 候选先暂存，再由独立 Entry Reviewer 在 `review_entries` 一次批量筛选主要功能入口、检查主 Agent reason、补充明确漏项，并延期视觉证据不足的候选或整个 Region；完整裁决和理由原样投影给下一轮主 Agent；同截图仍有延期项时动态提供 `review_entry_record`，只允许读取或按精确 `(Region,target)` 清除临时延期，不改正式图事实；明确延期绑定当前 frame，同帧不得被后续 Reviewer 波动覆盖，新帧才可复查；保留/补充项才分配 ID 和任务；显式入口在同一 Page 显露新功能表面时只调度一次增量 `record_regions`，不重置旧 Region；阶段变化时先落账并延后旧阶段工具，冻结待结算真实 GUI 动作的首轮 VLM 评估，并保存完整 trace/graph/前后帧；Local HTML 可选单目标边调度只排除非目标任务，不伪造覆盖 | 当前截图 + 当前阶段所需页面图或局部 Region/entry 账本 + 紧凑结果；入口任务另带当前绑定 Page 正式 Entry 的自然语言历史；Region Reviewer 接收整图、主 Agent reason、拟议/既有 Region、被引用候选及上一轮完整裁决；Entry Reviewer 接收整图、主 Agent reason、精确 `(Region,target)` 候选、可用 Region 名和已知入口并返回 keep/add/defer/reason-consistency；Interruption Handler 接收整图、当前任务和主 Agent 阻挡观察；主 Agent 返回 `screen{name,identity}`、可选嵌套 `page_update.regions[].entries`、可选上一动作结果四字段与至多一个工具调用；Region/entry 提交返回 accepted/partial/rejected；目标边以真实 verified 动作和预期落点结案 | CLI `--autonomous-agent` → 默认 Qwen API；可选 Local HTML `--autonomous_test_target_edge`；Page Identity/Region/Entry/Interruption/Click specialist；Codex CLI 仅显式调试；不使用 guided roles | test_autonomous_loop；test_autonomous_tool_integration |
| `runtime/autonomous_protocol.py` | canonical autonomous protocol | 自然语言页面关系图、两类任务短合同、含 `review_entries` 的当前 phase 短合同、共享的 8 个跨平台工具及同截图 Entry Review 临时纠正工具描述、Page Identity specialist 和 pending 规范化 | 当前阶段目标/完成条件 + 按需到达来源/入口/邻接关系 + 自然页面候选/代表图 + resolver → `known/new/uncertain`；候选入口复核只保留会产生独立功能表面的项目；局部干扰不阻挡当前任务时忽略，阻挡时只报告给 Handler；空图根页可按清晰视觉证据返回 new | autonomous_loop → phase-specific main Prompt / Page Identity or Interruption specialist → same main Agent review | test_autonomous_protocol；test_autonomous_loop |
| `runtime/autonomous_region_tools.py` | canonical autonomous ledger/review contract | frame-bound Region ledger、Region 自由文本 `survey_memory`、显式 `coverage_complete` 与可选当前帧 bbox；独立 Region Reviewer 只核验功能组件划分、equivalence 与主 Agent reason，返回 `partition_issues` 而不逐按钮生成 missing Region；支持在同区 entry 拒收后延后完成位 | 主 Agent 新 Region 提案 + 完整截图/理由/候选 → specialist approve/reject/uncertain → 通过后逐项 Region facts/current geometry；既有 Region 普通更新直写 | autonomous_loop → Region Reviewer/ledger → scheduling/completion | test_autonomous_region_tools；test_autonomous_loop；test_autonomous_tool_integration |
| `runtime/autonomous_entry_tools.py` | canonical autonomous ledger | Region-local 入口的 discovered/attempted/verified/unresolved 状态、框架 ID 分配与 current-frame 临时 bbox | 主 Agent `page_update.regions[].entries` 不带新 ID并自动继承父 Region；可引用该共享 Region 暴露的既有 verified 代表，或声明同轮 occurrences；真实动作结果 → entry ledger | page_update/direct click → entry ledger → completion gaps | test_autonomous_entry_tools；test_autonomous_tool_integration |
| `runtime/autonomous_action_tools.py` | canonical autonomous protocol | 最小 `click/hover/scroll/navigate` 参数、框架自动 current-frame 绑定、全屏坐标校验、ActionResult、独立 Interruption Handler 与 Click Reviewer Prompt；Reviewer 忽略真实 cursor/tooltip 的拟点暗示，以不遮中心的四角标局部图固定实际点，同时保留 hover 显露状态；hover 仅桌面并在可见表面停留后重截图，scroll 的自由文本 `container_hint` 不要求已登记 Region | 主 Agent 最小参数或 Handler 精确策略 + 框架当前 frame → validated action；hover/scroll 结果保存前后帧；Handler click 仍交 Click Reviewer | autonomous_loop → specialist/reviewer → exact-point env action → before/after evidence | test_autonomous_action_tools；test_autonomous_tool_integration |
| `runtime/bootstrap.py` | canonical | bootstrap_traversal / BootstrapOutcome：启动、settle、resume/root | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/completion.py` | canonical | finish_traversal：stop reason、持久化、close | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/contracts.py` | canonical | RunCursor、AttemptContext、CandidateContext（含短期探索 task id）、StageDirective、TraversalRuntimeHost | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces；test_element_agent |
| `runtime/element_task.py` | canonical | 单一“探索 X”短期目标、无固定局部步数、压缩 Page 图、动作/工具/落点记忆、客观进展与循环提示、可选返回阶段 | framework-selected goal + stable Page directory + verified route + action/tool outcomes → 下一轮 task context；不持久化为图 schema | scheduling/runner → element task → Explorer prompt | test_element_agent；test_visual_run_state_machine |
| `runtime/execution.py` | canonical | execute_candidate：live scroll/rebind、IdentityResolver 同页定位失败的普通有界累计、旧非语义路径的一次完整登记恢复、action event、env.step | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_map_guided_identity；test_visual_run_state_machine；test_traversal_failure_ledger |
| `runtime/landing.py` | canonical | process_landing：一次 post-click transition scope、path/hints、register、stateful-after、effect/quarantine、Reverse Edge Explorer 触发与 probe evidence | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → Router/下一阶段 | test_map_guided_identity；test_visual_router；test_visual_run_state_machine |
| `runtime/recovery.py` | canonical | recover_attempt、recover_route_observation、adopt_relaunch_landing：off-app/relaunch/unknown landing；Back 恢复外跳结案且不建边 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces；test_external_app_terminal |
| `runtime/region_observation.py` | canonical | 新 State Region-only 登记、单 Region 入口观察、三次重试与 unresolved ledger | screenshot + State Region ledger → function-entry 元素或合法空完成；不生成 capability | registration/scheduling → block-first perception → graph/artifacts/frontier | test_region_lazy_runtime；test_traversal_completion_certificate |
| `runtime/runner.py` | canonical | run_traversal：RunCursor/StageDirective 主循环；当前 State 首次 scroll audit preflight 先于候选；把任务动作后的真实 stage/landing 结果写回短期记忆 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger/task history | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces；test_element_agent |
| `runtime/scheduling.py` | canonical | prepare_current_scroll_audit / schedule_frontier / plan_candidate：scroll preflight、Explorer 目标选择、短期目标任务动作选择、verified route 提示/返回、stateful-before/risk 计划 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger 与 Explorer/task debug evidence | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces；test_candidate_identity_and_explorer；test_element_agent |
| `state/__init__.py` | package export | 公共符号 re-export；无业务实现 | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/identity.py` | canonical | compute_page_id、observed_variant_facts、compute_variant_id、signature_names | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/map_guided.py` | canonical | candidate_payloads、confirm_arrival：邻居优先/全局保底的 Page/Variant 去重截图候选编排 | current screenshot + deduplicated registered screenshots → old sid 或显式 NEW/abstention | registration → map-guided → pairwise page judge；不 import Engine | test_map_guided_identity；test_stable_semantic_mapping |
| `state/block_identity.py` | canonical | 新节点 Region mint 与两个已确认节点的一次性 Region 文本表对齐 | 两边已登记 Region 文本表 → request-local 对应关系 → stable rN alias/audit | semantic registration/scroll → Region correspondence → RegionRegistry/frontier | test_semantic_block_identity；test_popup_surface_guard |
| `state/matching.py` | canonical | compute_element_uid、assign_element_uids、ElementMatcher | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/regions.py` | canonical | region_set_verdict、region/button set id、overlap | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/registration.py` | canonical | register_observation：页面身份、新节点登记、已知状态型落点的可用 live inventory 刷新、Region 对齐、artifact/capability transaction | screenshot + page identity + mapped Region table + path → reused or registered state | runtime → registration ↔ page/Region judges、graph/artifacts/capability | test_map_guided_identity；test_region_lazy_runtime；test_stable_semantic_mapping |
| `state/registry.py` | canonical | VisualStateRegistry：稳定状态身份、严格截图命中和 identity/coverage ledger | explicit preferred/NEW decision + screenshot evidence → state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_stable_semantic_mapping；test_region_set_verdict；test_resume_from_graph |
| `state/resolver.py` | canonical | IdentityResolver：统一 KNOWN/NEW/UNRESOLVED 页面身份入口 | current full screenshot + local/global registered screenshots → structured identity result | registration/Router → pairwise PageIdentityJudge | test_identity_resolver；test_visual_router |
| `visual_agents.py` | compatibility shim | 旧 agent import → agents/ | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |
| `visual_cache.py` | canonical | VLM cache、ledger 与统计 | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `visual_engine.py` | canonical | VisualTraversalEngine：依赖装配、共享能力、薄 wrapper | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `visual_filter.py` | canonical | candidate element filtering | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `visual_perception.py` | canonical | VisualPerception、VisualElement：截图 grounding/name | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `visual_relocate.py` | canonical | template 保存和像素 relocation helpers | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `visual_resume.py` | canonical | VisualResumeRebuilder：graph 原子恢复 | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `visual_router.py` | compatibility shim | 旧 VisualRouter import → navigation/router.py | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |
| `visual_state.py` | compatibility shim | 旧 state public/private import → state/ | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |
| `visual_stitch.py` | compatibility shim | 旧 stitch import → grounding/stitch.py | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |

## 不变量

- canonical runtime/state/grounding/navigation 不得反向 import `visual_engine.py`。
- Runtime 必须经 `host._register`，保留测试和 M13 monkeypatch seam。
- attempted→executed→landing verified→coverage commit、stateful restore、route 延迟下一轮和 stop reason 时序不能因文件移动改变。
- compatibility shim 只维护旧 import identity；新代码使用 canonical package。

## 2026-07-18 responsibility update

- `agents/effects.py` now contains only `StatefulRiskGuard`; click-effect VLM
  verification and its prompt/export were removed.
- `state/map_guided.py` builds text-only candidate payloads. `state/registration.py`
  owns the default-on two-layer identity fallback and semantic NEW-state scroll.
- `navigation/router.py` passes expected/source context into identify/Back;
  Engine callbacks reuse durable state and perform no read-only block alignment.
- `runtime/landing.py` derives click effect from pHash plus registered identity.
## Transition Observer files

- `agents/observer.py`: read-only before/after transition judgment and
  fail-closed response parsing.
- `prompts/observation.py`: compact mode-specific transition prompt; no graph
  identities or global graph context.
- `runtime/landing.py`: passes only the selected target with the two full
  screenshots, maps `relation_to_target` into existing attempt evidence, and
  persists `observed_outcome + relation_to_target`.

## 2026-07-28 prompt-contract update

- `prompts/grounding.py` defines the formal factual inventory fields
  (`purpose`, immediate effect, visible state/evidence, execution safety, and
  whether available controls change). Formal Qwen replies use `areas/controls`;
  legacy `blocks/result/category/group/scope/interaction` remain parser-only.
- `visual_perception.py` projects the factual contract into internal scheduling
  fields, preserves it through grounding/reconciliation, and fails closed on
  missing or unsafe execution evidence.
- `prompts/exploration.py`, `prompts/observation.py`, and
  `prompts/navigation.py` consume factual descriptions instead of exposing
  internal category/group labels. Reverse Edge Explorer uses the same two-image
  contract in Region-lazy and whole-page modes; there is no candidate-table or
  framework-fixed return split.
