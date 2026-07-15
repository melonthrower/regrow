# 框架重构后续拆分方案（2026-07-15）

> **执行状态：已完成。** 实际改动、验证证据、已知失败与独立审查清单见
> [重构执行与审查报告](refactor_report_260715.md)。

面向执行者（codex）。目标：消除重构后残留的两处真实热点，并加一道**防回归棘轮**。
所有改动均为**纯机械抽取/迁移，行为零变化**；不改判定逻辑、阈值、finding
severity/code、评分公式、prompt、schema、CLI 默认或遍历策略。

## 总原则

- 行数不是硬尺。文件长（如 `state_graph.py` 1981 行 / 47 个各司其职的方法）是健康的，
  不拆。真正的坏味道是**单个巨型函数**——它意味着关注点没分离、无法局部 debug。
  因此护栏只管**单函数长度**，不设文件级行数门。
- 执行顺序：**A → C → B**（串行）。A、B 理论不冲突，但都会改框架文档与架构测试，
  当前工作区较脏，串行更安全。三个独立 commit，**精确暂存**，不要把工作区既有改动混入。

---

## 任务 A —— 拆分 `graph_quality_agent.evaluate_data` 巨型方法

**文件**：`gui_rewalk/src/core/graph/graph_quality_agent.py`
**问题**：`GraphQualityAgent.evaluate_data`（约 692–1855 行，**约 1163 行**），内嵌 6 个闭包。
全仓最难维护的一块。
**目标**：压到 <150 行的编排壳，各**确定性检查维度**抽成模块级纯函数。

### 抽取边界（按内部注释块，天然分界）
1. `# Schema-v3 capability graph invariants`（最大块，近 300 行）→ `_check_schema_v3_invariants(...)`；
   内部 pages/capabilities/action_edges 子结构可再分 2–3 个子函数。
2. `# A functional-state probe is only safe/complete...` → `_check_open_stateful_mutations(ledger_events, ...)`。
3. `# Region ids are stable across surfaces only for shared regions` → `_check_pending_shared_controls(nodes, ...)`。
4. `# First pass: evidence and node-local deterministic rules`（for node 大循环）→
   `_audit_nodes(nodes, ...)`，返回 `node_reports`。
5. `# Cross-node duplicate evidence` → `_audit_cross_node_duplicates(node_reports, by_sha, ...)`。
6. `# Edge-level audit`（for edge 大循环）→ `_audit_edges(edges, ...)`，返回 `edge_reports`。
7. 末尾评分汇总（`severity = Counter(...)` → `return {...}`）→ `_summarise_findings(findings)`。

### 约束
- 抽出的确定性检查放**同文件模块级**（与现有 `_nodes`/`_functional_signature`/`_jaccard`
  等并列），优先同文件、减少 import 面。
- 每个抽出函数签名**显式接收**所需数据（`nodes`/`edges`/`by_id`/`incoming`/`outgoing`/
  `data`/`findings` 等），不靠闭包捕获。`findings` 统一用"传入 list 追加"或"返回后 caller
  append"二选一，全程一致。
- 内部 6 个闭包：`is_non_owner_shared_control`/`control_outcome_scope`/`control_has_outcome`/
  `collapsed_group_has_representative` 只被 edge/control 审计用，随对应函数提到模块级；
  `add_node`/`add_edge` 用统一 append 约定替代。

### 例外（重要）：VLM review 不做成纯函数
`# Apply optional structured semantic review` 段天然依赖 `self.vlm_judge`、
`self.min_vlm_confidence`、`_node_vlm_request`、`_edge_vlm_request`、`_apply_vlm`，**不是纯函数**。
- **所有 deterministic checks** → 模块级纯函数（见上）。
- **VLM review** → 保留为一个**较短的实例方法** `_apply_vlm_review(self, node_reports, edge_reports, ...)`，
  不要为了凑"纯函数"制造复杂回调接口。

### 行为等价验收（硬门）——多图，非单图
拆分前后各跑一次，比较必须完全一致。方法：关闭 VLM（只跑 deterministic），相同输入路径，
输出 `json.dumps(report, sort_keys=True, ensure_ascii=False)` 后比 **SHA-256**，避免格式差异误报。
覆盖至少三类图（`artifacts/runs/legacy/` 下有现成 `graph.json`）：
- 一个 legacy / schema-v2 graph
- 一个 schema-v3 capability graph
- 一个含 action ledger / stateful mutation 的 graph

### 文档同步（每次改框架的硬规则）
- `design/modules/graph_quality_agent.md`（更新结构说明与修改历史）
- `design/CURRENT_FRAMEWORK.md` §11 追加 changelog

### 验证命令
```bash
python -m compileall -q gui_rewalk/src/core/graph/graph_quality_agent.py
python -B tests/test_graph_quality_agent.py
python -m pytest -q tests/test_graph_quality_guards.py
```

---

## 任务 C —— 函数长度技术债棘轮（紧接 A，锁住成果）

**文件**：`tests/test_architecture_boundaries.py`
**定位**：不是"行数上限硬尺"，而是**防止已修复的巨型函数重新长回去**的棘轮。
只管**单函数长度**（AST `end_lineno - lineno + 1`），**不新增文件级行数门**到 graph/scenario。

### 做法
新增一个测试，遍历 `graph/` 与 `scenario/` 包所有 `.py` 的 `FunctionDef`/`AsyncFunctionDef`：
- 默认阈值 **< 250 行**。
- 白名单内的历史债函数：**只能等于或小于**记录值，增长即 fail（棘轮语义）。
- 照抄该测试已有的 `execution.py` AST 写法（`node.end_lineno - node.lineno + 1`）。

```python
# 技术债棘轮：这些函数是重构前遗留的巨型函数。
# 值 = 当前行数，只能缩小不能增长；每消除一项就删一行。
# evaluate_data 不进白名单——任务 A 后它必须永久 < 250。
LEGACY_FUNCTION_BUDGETS = {
    ("traversal_completion.py", "evaluate_traversal_completion"): 1267,
    ("live_visual_collection.py", "_ground_prerequisite_action"): 260,
    ("prerequisite_runtime.py", "_resolve_one"): 254,
}
```

### 时序
本条断言在**任务 A 完成后**加入（那时 `evaluate_data` 已降到壳）。若想先落测试，
可临时把 `evaluate_data` 也放白名单，A 完成后再删除该行——但**不建议**，直接 A 后再加更干净。

### 验证命令
```bash
python -m pytest -q tests/test_architecture_boundaries.py
```

---

## 任务 B —— 迁移 map/OCR below-fold 定位段到独立 runtime

**文件**：`gui_rewalk/src/core/visual_traversal/visual_engine.py`
**问题**：文档 §9 已列 P1。`_map_frame`（908）→ `_ocr_live_center_by_name`（1607）约 **700 行**
是 below-fold 地图定位 + 模板/OCR/VLM 命中，是真逻辑不是 wrapper。
**目标**：新建 `gui_rewalk/src/core/visual_traversal/grounding/locate.py`，Engine 只留薄 wrapper。

### 委托模式（必须照抄现有 scroll 三段式，勿发明新写法）
现有链路是 **Engine → ScrollContext（显式依赖+回调的 dataclass）→ ScrollRuntime**，
不是 Runtime 直接持有 Engine。新模块同样：

```
Engine → LocateContext → LocateRuntime
```

- `LocateContext` 是 dataclass，显式列出 env / perception / focus_guard / is_touch /
  frame_phash / screen_wh / 及所需回调（如 `record_scroll_evidence`、map_* 用到的 engine 方法）。
  **LocateRuntime 不得直接拿整个 Engine**，也**不得 `import visual_engine`**
  （架构测试断言 `"visual_engine" not in ...`）。

### 要搬的方法
`_map_frame` `_map_segments_cached` `_map_region_candidates` `_map_park` `_map_wheel`
`_map_settle_crop` `_map_disable_animations` `_map_to_top` `_map_build` `_map_name_index`
`_map_resolve_name` `_map_localize` `_map_goto` `_map_goto_once` `_scroll_locate`
`_ocr_text_at` `_vlm_locate_by_name` `_ocr_live_center_by_name`。

### 持久状态必须 seed-in + sync-back（否则隐蔽行为变化）
这三个缓存靠跨调用存活，若 runtime 每次新建而缓存只在 runtime 内，会改变行为：
- `_region_maps`（dict，会 `.clear()` 和重建）
- `_map_seg_cache`（dict）
- `_map_anims_off`（bool，一次性置位——若不同步会每次重新关动画）

照抄 `_new_scroll_runtime`（从 engine 属性 seed 进 Context）+ `_sync_scroll_runtime`
（写回 engine）的模式，把这三个也纳入 seed/sync。

### wrapper 入口签名不可变
`runtime/execution.py:67,73` 通过 `host._map_goto(...)` / `host._scroll_locate(...)` 调用，
这两个 Engine wrapper 的签名与返回值**绝不能变**。

### 文档同步
- `design/modules/visual_traversal.md`（结构说明 + 修改历史）
- `design/modules/visual_traversal_file_map.md`（新增 locate.py 行；架构测试断言每个 `.py`
  都在 file_map 且 `|` ≥ 7）
- `design/CURRENT_FRAMEWORK.md` §11 追加 changelog

### 验证命令（离线静态/行为，勿启 VM/真实 VLM，勿宣称 live 认证）
```bash
python -m compileall -q gui_rewalk/src/core/visual_traversal
python -m pytest -q tests/test_architecture_boundaries.py tests/test_visual_run_state_machine.py tests/test_scroll_locate.py
```
之后另行跑视觉遍历回归。

---

## 不要动的文件（本轮）
- `state_graph.py`（1981 行但 47 个方法各司其职，结构良好）
- `traversal_completion.py` / `visual_collection_executor.py` / `visual_perception.py`
  （偏大但无待拆的巨型函数；其历史债函数已入 C 白名单，仅棘轮不主动拆）
