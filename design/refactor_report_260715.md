# 框架重构执行与独立审查报告（2026-07-15）

本文记录 [框架重构后续拆分方案](refactor_plan_260715.md) 的实际执行结果，供 Claude
或其他审查者在不依赖本次对话的情况下复核。此次工作包含 A、C、B 三个串行工作包：
拆分 GraphQuality 巨型函数、增加函数长度技术债棘轮，以及迁移视觉引擎中的
below-fold map/OCR 定位职责。

## 1. 结论与范围

本轮完成了三个维护性目标，同时保持既有行为合同：

- `GraphQualityAgent.evaluate_data` 从 1,163 行降为 64 行编排壳；
- graph/scenario 新增默认单函数 `<250` 行的防回归棘轮；
- `visual_engine.py` 从 3,257 行降为 2,653 行，below-fold 定位进入
  `grounding/locate.py`。

本轮没有修改 graph schema、finding code/severity、评分公式、VLM prompt、CLI 默认值、
遍历策略或 live 点击合同。所有验证均为本机静态、离线或合成测试；没有启动 VM 或
emulator，没有调用真实 VLM，也没有执行 live rollout，因此本文不宣称 live 验收通过。

## 2. 工作包 A：GraphQuality 确定性审计拆分

### 2.1 结果与规模

目标文件：`gui_rewalk/src/core/graph/graph_quality_agent.py`。

| 指标 | 拆分前 | 拆分后 |
|---|---:|---:|
| `GraphQualityAgent.evaluate_data` | 1,163 行 | 64 行 |
| 模块物理行数 | — | 2,488 行 |
| 最大新 helper | — | `_audit_edge`，243 行 |

`evaluate_data` 现在只负责深拷贝只读输入、建立索引、按原顺序编排确定性审计、调用可选
VLM review，以及汇总报告。VLM 相关逻辑保留为短实例方法 `_apply_vlm_review`；确定性阶段
拆成以下 19 个同文件模块级 helper：

- finding/schema：`_append_report_finding`、`_schema_v3_catalogs`、
  `_check_schema_v3_pages`、`_check_schema_v3_action_edges`；
- capability/schema 汇合：`_matches_capability`、
  `_check_schema_v3_routes_and_capabilities`、`_check_schema_v3_invariants`；
- state/shared control：`_check_open_stateful_mutations`、
  `_check_pending_shared_controls`、`_is_non_owner_shared_control`、
  `_control_outcome_scope`、`_control_has_outcome`、
  `_collapsed_group_has_representative`；
- node/edge：`_audit_nodes`、`_audit_cross_node_duplicates`、
  `_build_edge_report`、`_audit_edge`、`_audit_edges`；
- 汇总：`_summarise_findings`。

审查重点不是 helper 数量本身，而是确定性检查的调用顺序、finding 追加顺序和报告汇总
是否与拆分前完全一致。

### 2.2 三图等价证据

等价检查关闭 VLM，仅比较 deterministic report。对相同 graph 输入，将
`json.dumps(report, sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 的结果
计算 SHA-256；拆分前后
下表哈希完全一致：

| graph 输入 | canonical report SHA-256 |
|---|---|
| `artifacts/runs/legacy/result_visual_setting_v2_smoke_retry_20260711_121136/20260711/setting/graph.json` | `61d0c679603e90228b33a0738c8e1494e69b544c084d1dab0ad76fb8a5330a6f` |
| `artifacts/runs/legacy/result_visual_vscode_20260713/20260713/vs_code/graph.json` | `b6388489450c4a0e57541312feb1530089196cb302c723427d575d25de29773a` |
| `artifacts/runs/legacy/result_settings_acceptance_resume_smoke_20260713_final/setting/graph.json` | `71260988d5f6df3b2b8ebd0fe5756b7e91d9e1918c84da6cd9b5a7e314d9e624` |

这三组证据只证明关闭 VLM 时的确定性报告等价，不代表真实 VLM 或 live 图质量已验收。

## 3. 工作包 C：函数长度技术债棘轮

`tests/test_architecture_boundaries.py` 现在使用 AST 遍历 `graph/` 与 `scenario/` 下全部
`FunctionDef`/`AsyncFunctionDef`。新函数默认必须严格小于 250 行；不设置文件总行数上限。

仅有三个历史债函数采用“冻结、不增长”的 legacy budget：

| 文件 | 函数 | 当前/最大允许行数 |
|---|---|---:|
| `traversal_completion.py` | `evaluate_traversal_completion` | 1,267 |
| `live_visual_collection.py` | `_ground_prerequisite_action` | 260 |
| `prerequisite_runtime.py` | `_resolve_one` | 254 |

棘轮语义如下：

- legacy 函数只能缩短，任何增长都会失败；
- 某个 legacy 函数被拆到默认阈值以下后，白名单项必须删除；陈旧白名单会令测试失败；
- `GraphQualityAgent.evaluate_data` 明确禁止加入白名单，必须永久满足默认门槛；
- 不允许通过新增白名单掩盖新产生的巨型函数。

## 4. 工作包 B：below-fold map/OCR 定位模块化

### 4.1 结果与规模

| 指标 | 拆分前 | 拆分后 |
|---|---:|---:|
| `visual_engine.py` 物理行数 | 3,257 | 2,653 |
| `grounding/locate.py` 物理行数 | 不存在 | 788 |
| locate 最大函数 | — | `_map_goto_once`，135 行 |

### 4.2 迁移的 18 个方法

以下 18 个方法从 Engine 迁入 `LocateRuntime`，Engine 保留同名薄 wrapper：

- map frame/region：`_map_frame`、`_map_segments_cached`、
  `_map_region_candidates`、`_map_park`、`_map_wheel`、`_map_settle_crop`；
- map lifecycle：`_map_disable_animations`、`_map_to_top`、`_map_build`；
- OCR/map resolve：`_map_name_index`、`_map_resolve_name`、`_map_localize`；
- goto/locate：`_map_goto`、`_map_goto_once`、`_scroll_locate`、
  `_ocr_text_at`、`_vlm_locate_by_name`、`_ocr_live_center_by_name`。

`_map_goto`、`_scroll_locate` 的 Engine 入口签名与返回值保持不变。内部 runtime 调用直接在
同一个 `LocateRuntime` 上完成，不通过 Engine wrapper 反复构造 runtime。

### 4.3 `LocateContext` 与状态合同

依赖采用 `Engine -> LocateContext(dataclass) -> LocateRuntime`，runtime 不持有整个 Engine，
也不反向 import `visual_engine.py`。

`LocateContext` 的显式依赖为：

- 对象：`env`、`perception`；
- 回调：`segment_regions`、`screen_wh`、`ensure_on_app`、
  `best_live_rebind_match`、`is_explicit_noninteractive`；
- 状态：`region_maps`、`map_seg_cache`、`map_anims_off`、
  `last_live_rebind_observation`。

四项状态均采用 seed-in + sync-back：

| Context/runtime 状态 | Engine 属性 | 同步目的 |
|---|---|---|
| `region_maps` | `_region_maps` | 保留跨调用 map 缓存及 relaunch 后清理语义 |
| `map_seg_cache` | `_map_seg_cache` | 保留窗口分割缓存与清空语义 |
| `map_anims_off` | `_map_anims_off` | 避免每次 runtime 重复关闭动画 |
| `last_live_rebind_observation` | `_last_live_rebind_observation` | 保留 noninteractive/live-rebind 诊断观察 |

依赖审计后没有把未使用的 `focus_guard`、`is_touch` 或整个 Engine 塞入 Context。

### 4.4 兼容边界

- Engine 保留 18 个同名薄 wrapper，并在调用结束时同步 runtime 状态；
- `SCROLL_MAP_ENABLED`、`SCROLL_MAP_WHEEL_STEP`、`SCROLL_MAP_MAX_FRAMES`、
  `SCROLL_MAP_SERVO_BUDGET`、`SCROLL_MAP_STRIP_SCORE`、`SCROLL_MAP_STRIPS_AGREE`
  的 canonical 定义进入 `grounding/locate.py`，数值不变，Engine 继续兼容导出；
- `ScrollRuntime` 的 `map_to_top=self._map_to_top` seam 保持不变；
- 扩大回归曾发现旧测试从 `visual_engine._reloc` monkeypatch relocation 模块；Engine 已恢复
  `_reloc=visual_relocate` 兼容别名，指定回归修复后通过；
- canonical `grounding/locate.py` 不反向 import Engine。

## 5. 修改文件与职责

下表只列 A/C/B 及本报告直接涉及的文件，不代表原本很脏的工作树中只有这些变更。

| 文件 | 本轮职责 |
|---|---|
| `gui_rewalk/src/core/graph/graph_quality_agent.py` | A：拆分 deterministic audit，保留短 `evaluate_data` 编排壳及 VLM review 实例边界 |
| `gui_rewalk/src/core/visual_traversal/grounding/locate.py` | B：canonical region map、map servo、OCR/name anchor、closed-loop below-fold locate |
| `gui_rewalk/src/core/visual_traversal/visual_engine.py` | B：LocateContext 装配、状态同步、薄 wrapper、常量及 `_reloc` 兼容导出 |
| `tests/test_architecture_boundaries.py` | C：graph/scenario 函数长度棘轮；B：locate 边界、薄 wrapper、文件图守卫 |
| `tests/test_scroll_locate.py` | B：直接构造 LocateRuntime 的合成 closed-loop 定位回归 |
| `design/modules/graph_quality_agent.md` | A：GraphQuality 当前结构、helper 边界和等价证据 |
| `design/modules/visual_traversal.md` | B：四个 grounding canonical 模块的职责和 locate 状态合同 |
| `design/modules/visual_traversal_file_map.md` | B：逐文件维护入口、输入输出、上下游与测试合同 |
| `design/CURRENT_FRAMEWORK.md` | A/C/B：当前架构和按工作包记录的验证日志 |
| `design/refactor_plan_260715.md` | 执行计划、完成状态及本报告入口 |
| `design/refactor_report_260715.md` | 面向独立审查者的执行证据、限制和 checklist |

## 6. 根侧最终验证记录

以下结果按根侧最终记录原样汇总；除明确注明外，均为离线/静态/合成验证：

| 验证项 | 结果 |
|---|---|
| graph + visual `compileall` | exit 0 |
| `test_graph_quality_agent` | PASS |
| visual core | 58 passed, 1 skipped |
| grounding | 14 passed；4 个 `PytestReturnNotNoneWarning` |
| architecture + run-state | 32 passed |
| `test_scroll_locate.py` | ALL PASS |
| `test_scroll_waste.py` | ALL PASS |
| explorer override | ALL PASS |
| `_reloc` 指定兼容回归 | 1 passed |
| `test_graph_quality_guards.py` | 9 passed, 1 failed |

`test_graph_quality_guards.py` 唯一失败为
`test_data_controls_are_node_local`：实际结果 `['Videos', 'Bookmarks']`，预期结果
`['Bookmarks']`。该 data-control 候选过滤问题在本次重构前已经存在，不经过本轮
GraphQuality 拆分逻辑，也不属于 A/C/B 的允许修复范围，因此本轮明确隔离并未修复。

`_reloc` 兼容问题则是扩大回归在本轮发现的真实迁移兼容回归：恢复 Engine 模块别名后，
`test_qwen_center_is_only_click_coordinate` 指定单测为 1 passed。

## 7. 未执行的验证

本轮没有执行 VMware/其他桌面 VM traversal、Android emulator traversal、真实 VLM
请求或语义对照、live sidebar/真实点击/完整图 rollout，也没有做 live completion
certificate 验收。

因此离线测试通过不能外推为真实环境定位、VLM 语义或全图覆盖已经认证。

## 8. 给 Claude 的 review checklist

建议按以下顺序审查，不要只看行数变化：

- [ ] A 的确定性判定逻辑、阈值、finding code/severity、finding 追加顺序、评分和
  confidence 是否改变；三图关闭 VLM 的 SHA-256 是否能支持“行为等价”结论。
- [ ] `evaluate_data` 是否保持输入只读、签名和报告 schema，VLM review 是否仍只通过原实例依赖执行。
- [ ] B 的四项状态是否完整 seed-in + sync-back，尤其 bool `_map_anims_off` 和
  `_last_live_rebind_observation` 是否会跨调用丢失。
- [ ] 18 个 Engine wrapper 的签名、参数默认值、返回值和异常时同步行为是否保持不变；
  runtime 内部是否避免重新走 wrapper。
- [ ] `SCROLL_MAP_*`、`map_to_top` seam、`visual_engine._reloc` 是否保持；locate 是否只依赖显式 Context/相邻 helper，且不反向 import Engine。
- [ ] C 的 `<250` 默认门槛、三项 legacy budget、stale whitelist 检查和
  `evaluate_data` 禁止入白名单是否严密；是否存在通过新增白名单绕过棘轮的空间。
- [ ] [视觉遍历文件地图](modules/visual_traversal_file_map.md) 是否覆盖新增文件，职责、调用链和测试是否准确。
- [ ] 已知 `test_data_controls_are_node_local` 失败是否被正确隔离，且没有被误写为本轮
  新回归或已修复问题。
- [ ] 文档是否明确区分离线验证与未执行的 VM/emulator/VLM/live 验收。

## 9. 工作树与交付状态

开始前工作树已有大量用户修改，许多目标文件本来就是未追踪状态。本轮没有创建 commit、
没有暂存，也没有重置或清理其他改动。审查时应按本报告所列文件核对实际 diff，不应把
整个 working tree 都归因于 A/C/B。

本文不包含 API key、token、密码或私有端点。
