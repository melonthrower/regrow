# 视觉遍历文件维护地图

本页是 `gui_rewalk/src/core/visual_traversal/` 的逐文件维护合同。修改框架前先读 `design/CURRENT_FRAMEWORK.md`。

## 改功能去哪里

| 需求 | 首选文件 |
|---|---|
| 启动、resume、根节点采用 | `runtime/bootstrap.py` |
| frontier、无候选、route/backtrack | `runtime/scheduling.py` |
| 候选计划、stateful-before、risk | `runtime/scheduling.py` |
| live bind/scroll、action event、env.step | `runtime/execution.py` |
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
| `agents/explorer.py` | canonical | 单 Region `selected_entry_id` 解析与平台 CLICK 映射 | 最新完整截图 + Region crop + 有序 function_entries → 一个已有 entry_id | runtime/scheduling → Explorer → execution/frontier | test_candidate_identity_and_explorer |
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
| `prompts/exploration.py` | canonical | 从已排序 function_entries 选择一个 entry_id | Region 元数据 + function_entries → selected_entry_id prompt | agents/explorer.py | test_candidate_identity_and_explorer |
| `prompts/navigation.py` | canonical | risk 与 Reverse Edge Explorer 两图 Prompt | A/B 描述、入口、平台 → 可见 CLICK / 平台返回 / null 合同 | `PageIdentityJudge.choose_return()` | test_map_guided_identity；prompt contract tests |
| `region_registry.py` | compatibility shim | 旧 RegionRegistry import → grounding/region/registry.py | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |
| `runtime/__init__.py` | package export | 公共符号 re-export；无业务实现 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/bootstrap.py` | canonical | bootstrap_traversal / BootstrapOutcome：启动、settle、resume/root | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/completion.py` | canonical | finish_traversal：stop reason、持久化、close | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/contracts.py` | canonical | RunCursor、AttemptContext、StageDirective、TraversalRuntimeHost | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/execution.py` | canonical | execute_candidate：live scroll/rebind、IdentityResolver 同页定位失败的普通有界累计、旧非语义路径的一次完整登记恢复、action event、env.step | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_map_guided_identity；test_visual_run_state_machine；test_traversal_failure_ledger |
| `runtime/landing.py` | canonical | process_landing：一次 post-click transition scope、path/hints、register、stateful-after、effect/quarantine、Reverse Edge Explorer 触发与 probe evidence | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → Router/下一阶段 | test_map_guided_identity；test_visual_router；test_visual_run_state_machine |
| `runtime/recovery.py` | canonical | recover_attempt、recover_route_observation、adopt_relaunch_landing：off-app/relaunch/unknown landing；Back 恢复外跳结案且不建边 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces；test_external_app_terminal |
| `runtime/region_observation.py` | canonical | 新 State Region-only 登记、单 Region 入口观察、三次重试与 unresolved ledger | screenshot + State Region ledger → function-entry 元素或合法空完成；不生成 capability | registration/scheduling → block-first perception → graph/artifacts/frontier | test_region_lazy_runtime；test_traversal_completion_certificate |
| `runtime/runner.py` | canonical | run_traversal：RunCursor/StageDirective 主循环；当前 State 首次 scroll audit preflight 先于候选 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/scheduling.py` | canonical | prepare_current_scroll_audit / schedule_frontier / plan_candidate：scroll preflight、frontier、route/backtrack、stateful-before/risk 计划 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `state/__init__.py` | package export | 公共符号 re-export；无业务实现 | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/identity.py` | canonical | compute_page_id、observed_variant_facts、compute_variant_id、signature_names | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/map_guided.py` | canonical | candidate_payloads、confirm_arrival：邻居优先/全局保底的 Page/Variant 去重截图候选编排 | current screenshot + deduplicated registered screenshots → old sid 或显式 NEW/abstention | registration → map-guided → pairwise page judge；不 import Engine | test_map_guided_identity；test_stable_semantic_mapping |
| `state/block_identity.py` | canonical | 新节点 Region mint 与两个已确认节点的一次性 Region 文本表对齐 | 两边已登记 Region 文本表 → request-local 对应关系 → stable rN alias/audit | semantic registration/scroll → Region correspondence → RegionRegistry/frontier | test_semantic_block_identity；test_popup_surface_guard |
| `state/matching.py` | canonical | compute_element_uid、assign_element_uids、ElementMatcher | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/regions.py` | canonical | region_set_verdict、region/button set id、overlap | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/registration.py` | canonical | register_observation：无入口临时提示帧刷新、页面截图选择、new-node Region mint、双节点 Region 对齐、artifact/capability transaction | screenshot + page identity + mapped Region table + path → reused or registered state | runtime → registration ↔ page/Region judges、graph/artifacts/capability | test_map_guided_identity；test_stable_semantic_mapping；test_semantic_inventory_grounding |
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
