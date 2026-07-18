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
| post-click 地图候选身份、旧状态快速继承 | `navigation/router.py`、`state/map_guided.py`、`state/registration.py` |
| Page/Variant、元素 UID、状态账本 | `state/identity.py`、`state/matching.py`、`state/registry.py` |
| region | `state/regions.py`、`grounding/region/` |
| 通用滚动和长图 | `grounding/scroll.py`、`grounding/stitch.py` |
| below-fold map、OCR 锚定、滚动后定位 | `grounding/locate.py` |
| 候选和路由 | `navigation/frontier.py`、`navigation/router.py` |
| prompt | `prompts/grounding.py`、`prompts/navigation.py` |

## 逐文件合同

| 相对路径 | 边界 | 负责/主要符号 | 输入输出与状态 | 上下游调用 | 对应测试 |
|---|---|---|---|---|---|
| `__init__.py` | package export | 公共符号 re-export；无业务实现 | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `agents/__init__.py` | package export | 公共符号 re-export；无业务实现 | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/common.py` | canonical | agent 共享 image/JSON/name helper | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/diagnostics.py` | canonical | transcript/debug sink | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/effects.py` | canonical | click effect verifier | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/focus.py` | canonical | app/focus judge | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/identity.py` | canonical | Page same/which_page 与一次性 block crop-atlas alignment judge | screenshot/候选图/descriptor → supplied sid/concept 或 NEW/debug record | registration/engine → agent role → identity decision | test_map_guided_identity；test_semantic_block_identity；test_architecture_boundaries |
| `agents/interruption.py` | canonical | interruption/startup judge | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/memory.py` | canonical | page summary/memory agent | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `agents/review.py` | canonical | grounding/region reviewer | screenshot/SoM/metadata → structured VLM verdict/debug record | perception/engine → agent role → runtime decision | agent 同名离线测试；test_architecture_boundaries |
| `artifacts.py` | canonical | ArtifactWriter：node/screenshot/index 持久化 | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `capability_discovery.py` | canonical | discover_capabilities：portable capability candidates | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `grounding/__init__.py` | package export | 公共符号 re-export；无业务实现 | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/locate.py` | canonical | LocateContext/LocateRuntime：region map 构建与伺服定位、OCR/name anchor、closed-loop below-fold locate；SCROLL_MAP 常量 | Engine 显式注入 env/perception 与 5 个回调；读写 region_maps/map_seg_cache/map_anims_off/live-rebind observation | runtime/execution 或 Engine wrapper → LocateRuntime → scroll helper/perception/env | test_scroll_locate；test_live_sidebar_rebind；test_architecture_boundaries |
| `grounding/region/__init__.py` | package export | 公共符号 re-export；无业务实现 | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/region/registry.py` | canonical | RegionRegistry：region identity/shared coverage | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/region/scroll.py` | canonical | RegionScrollRuntime：segmentation/stabilize/aggregate/dedup | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/scroll.py` | canonical | ScrollRuntime：viewport aggregate/restore | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `grounding/stitch.py` | canonical | StitchRuntime：composite/tile perception/map-back | observation/elements/frames → regions、scroll evidence、composite/mapped elements | registration/engine → grounding runtime → registry/artifact | test_scroll_waste；test_list_content_merge；test_visual_stitch；test_stitch_node_integration |
| `live_targeting.py` | canonical | LiveTargetingRuntime：fresh-frame rebind/fail-closed gate | 见主要符号；读写显式 collaborator/graph/artifact | CLI/scenario → engine/perception → runtime/state | test_architecture_boundaries 及对应功能测试 |
| `navigation/__init__.py` | package export | 公共符号 re-export；无业务实现 | state/coverage/routing graph → ordered candidate 或 verified route | runtime scheduling ↔ frontier/router ↔ graph | test_explorer_done_override；router/run-state tests |
| `navigation/frontier.py` | canonical | FrontierContext/policy：coverage-ledger ordered candidates | state/coverage/routing graph → ordered candidate 或 verified route | runtime scheduling ↔ frontier/router ↔ graph | test_explorer_done_override；router/run-state tests |
| `navigation/router.py` | canonical | VisualRouter：verified graph route/replay/reset 与 expected_destinations | state/coverage/routing graph → ordered one-hop candidates 或 verified route | runtime scheduling/registration ↔ router ↔ graph | test_map_guided_identity；test_visual_router |
| `prompts/__init__.py` | package export | 公共符号 re-export；无业务实现 | policy constants → effective prompt string | agent roles import；不访问 Engine state | test_architecture_boundaries 与 prompt contract tests |
| `prompts/grounding.py` | canonical | grounding/name/block/review prompt 常量 | policy constants → effective prompt string | agent roles import；不访问 Engine state | test_architecture_boundaries 与 prompt contract tests |
| `prompts/navigation.py` | canonical | identity/focus/effect/risk prompt 常量 | policy constants → effective prompt string | agent roles import；不访问 Engine state | test_architecture_boundaries 与 prompt contract tests |
| `region_registry.py` | compatibility shim | 旧 RegionRegistry import → grounding/region/registry.py | 旧 import → canonical object identity；无独立状态 | legacy caller → shim → canonical package | test_architecture_boundaries identity assertions |
| `runtime/__init__.py` | package export | 公共符号 re-export；无业务实现 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/bootstrap.py` | canonical | bootstrap_traversal / BootstrapOutcome：启动、settle、resume/root | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/completion.py` | canonical | finish_traversal：stop reason、持久化、close | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/contracts.py` | canonical | RunCursor、AttemptContext、StageDirective、TraversalRuntimeHost | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/execution.py` | canonical | execute_candidate：live scroll/rebind、继承态一次完整登记安全恢复、action event、env.step | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_map_guided_identity；test_visual_run_state_machine |
| `runtime/landing.py` | canonical | process_landing：一次 post-click transition scope、path/hints、register、stateful-after、effect/quarantine 与 verified commit | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_map_guided_identity；test_visual_run_state_machine |
| `runtime/recovery.py` | canonical | recover_attempt、recover_route_observation、adopt_relaunch_landing：off-app/relaunch/unknown landing | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/runner.py` | canonical | run_traversal：RunCursor/StageDirective 主循环，串联全部阶段 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `runtime/scheduling.py` | canonical | schedule_frontier / plan_candidate：frontier、scroll audit、route/backtrack、stateful-before/risk 计划 | Engine host + observation/cursor → stage outcome；更新 graph/action/scroll ledger | visual_engine.run → runner → 本阶段/下一阶段 | test_visual_run_state_machine；test_stateful_function_surfaces |
| `state/__init__.py` | package export | 公共符号 re-export；无业务实现 | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/identity.py` | canonical | compute_page_id、observed_variant_facts、compute_variant_id、signature_names | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/map_guided.py` | canonical | candidate_payloads、confirm_arrival：判别模板过滤/唯一匹配与多候选 VLM fallback | durable elements + candidate ids + screenshot → old sid 或显式 abstention reason | registration → map-guided → relocate/page judge；不 import Engine | test_map_guided_identity；test_architecture_boundaries |
| `state/block_identity.py` | canonical | bbox-free semantic block 的 transient crop、bounded candidate atlas、在线 concept resolve | local bN blocks + transient localization + crop judge → stable registry rN ids/audit | semantic registration → block resolver → RegionRegistry/frontier | test_semantic_block_identity；test_semantic_inventory_grounding |
| `state/matching.py` | canonical | compute_element_uid、assign_element_uids、ElementMatcher | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/regions.py` | canonical | region_set_verdict、region/button set id、overlap | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
| `state/registration.py` | canonical | register_observation：flag-gated map fast path、global fallback、new/revisit artifact/capability transaction | screenshot/elements/path/one-call transition → reused or registered state | runtime → registration ↔ map-guided/graph/artifacts/capability | test_map_guided_identity；test_functional_surface_identity；test_resume_from_graph |
| `state/registry.py` | canonical | VisualStateRegistry：去重和 identity/coverage ledger | screenshot/elements/path → UID、Page/Variant、state_id 或 registry mutation | registration/runtime/resume ↔ graph/artifacts/capability | test_functional_surface_identity；test_region_set_verdict；test_overlay_split；test_resume_from_graph |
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
