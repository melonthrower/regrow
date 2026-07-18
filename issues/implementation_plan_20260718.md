# 实现计划：视觉遍历重构（精确到行）

> 日期：2026-07-18
> 配套设计：`page_identity_rework_design_20260718.md`（D1–D14 + 待判定返回边）
> 本文只讲"怎么改、改哪行、删什么、连带哪些调用/测试"，不重复"为什么"。
> 所有行号基于本次只读研究核实；改动会移动行号，实现时以符号定位为准。

## 0. 删除安全边界（研究核实，务必遵守）

**可安全删除**（重接唯一生产调用点后）：
- `observe_semantic_frame_readonly` + `align_semantic_blocks_readonly`（`block_identity.py:183-282`）— D14
- `ClickEffectVerifier`（`agents/effects.py:21-72`）+ `CLICK_EFFECT_PROMPT`（`prompts/navigation.py:115-132`）— D3

**禁止删除**（其余框架仍依赖）：
- `identify_by_buttons`（`registry.py:697-743`）— `registry.register:602`/`identify:867` 仍用；D12 只删 `registration.py:122` 那个调用
- `region_set_verdict`（`regions.py:46-64`）— 4 处调用（`registry.py:441,492,813`、`visual_engine.py:2465`）；只降级为辅助
- `resolve_semantic_blocks` / `BlockIdentityJudge`（`block_identity.py:285+`）— 真新页登记仍用（`registration.py:182-189`）
- `observed_facts` / `variant_signature` / `page_identity_version` — 有在线消费者（见 D9），非纯元数据

**保留模块**：`effects.py`（还有 `StatefulRiskGuard`）、`block_identity.py`（还有 resolve）。

---

# P0 · 修 Settings 卡死（D14 + D13 + D1 第一层）

## D14 — `_router_identify` 改走文字身份，删区块对齐

**改 `visual_engine.py:1756-1791`**（`_router_identify`）：
- 删语义分支 `L1765-1776`（`observe_semantic_frame_readonly` + `audit.resolved` 判断）。
- 换成 D1 身份判定：当前截图 + 期望邻居文字比对。Back 场景优先用
  `expected_state_id`（父/目标）的文字描述先比对；命中即返回该 id，未命中再进第二层。
- 复用已有 `_node_descriptor`（`visual_engine.py:2160+`）产文字、`which_page`（改文字版，见 D1）。
- 非语义分支 `L1777-1778`（`detect_and_name`）和 `_frame_state_id` 兜底 `L1786` 不动。

**删 `block_identity.py:183-282`**（`observe_semantic_frame_readonly` + `align_semantic_blocks_readonly`）：
- 重接 D14 后二者无生产调用点，一起删。
- **保留** `resolve_semantic_blocks`（L285+）——真新页登记仍用。
- 连带测试：`test_semantic_block_identity.py:15,314,326`（删/改直接调用）、
  `test_semantic_inventory_grounding.py:356-370`（去掉 monkeypatch，改断言走文字路径）。

## D13 — Back 复用上次感知 + 首次记返回边 + 修 `_back_effect_kind`

**改 `visual_engine.py:1845-1901`**（`_router_semantic_back`）：
- 删 `L1858` 的 `semantic_inventory(shot)` 重感知。
- 改为读 `self._state_data[source_id]["elements"]`：
  - 取第一个 `getattr(e,"back",False)` 元素作 back 控件；无则按平台/`surface_kind` 兜底。
  - `surface_kind` 从这些 element 的 `getattr(e,"surface_kind",...)` 取（**不是** node 级 key，
    也不是 `semantic_blocks`——见下方 bug）。
- 删无用局部 `active_overlay`（L1866）。
- 找到控件仍走 `_live_center_for`（L1870）做 grounding+review 后点击；
  无可点控件走 `PRESS`：`"back" if self._is_touch else "esc"`（L1892 逻辑保留）。

**修 `router.py:529-537`**（`_back_effect_kind` 的隐藏 bug）：
- 现读 `block.get("surface_kind")`，但 `semantic_blocks` 块**没有**该 key（块 key 只有
  `local_id/role/note/scrollable/element_ids/element_names`）→ 恒返回 `"return"`。
- 改为读 `data.get("elements")` 里各元素的 `surface_kind`，命中
  `{dialog,popup,menu,overlay,drawer,bottom_sheet}` 才返回 `"dismiss_overlay"`。

**返回边持久化**：`router.py:455-471`（无路径 back-ascent）和 `495-509`（脱轨 back-ascent）
已在落点验证后调 `_persist_verified_hop(...)` 记 `natural_return` 边——**保留不动**，
D13 只是让首次 Back 更省（复用感知）、effect_kind 更准。之后同路径 Back 由
`route_to` 的 `plan_route`→`_run_route` replay 已记边，天然零感知。

## D1 第一层 — 局部邻居文字判定（P0 只做第一层）

**改 `map_guided.py:24-41`**（`candidate_payloads`）：删 `L30-37` 读截图字节，
返回纯文字 `{"sid","descriptor"}`；`limit`/dedup（L29）保留。

**改 `map_guided.py:44-101`**（`confirm_arrival`）：删 `L93-94`
"候选缺截图就弃权"守卫；`judge.which_page`（L95）与 NEW 处理（L97-101）保留。

**改 `agents/identity.py:73-119`**（`which_page`）：
- 删 `L87-96` 对每个候选 `image` 字节的要求，只校验 `sid`。
- `L97-103`：`images` 只放当前帧 `[_img_arr(current_bytes)]`，候选走纯文字。
- JSON 解析 + 选项校验（L108-119）保留。

**改 `prompts/navigation.py:151-178`**（`build_map_guided_identity_prompt`）：
- 重写为"单张图=当前帧 + 候选纯文字列表（sid/title/selected_navigation/
  content_anchors/functions）"；删"Images 2 onward"措辞；`allowed`/输出 JSON 契约（L173-177）保留。

**验证 P0**：跑 Settings 往返场景 + `test_map_guided_identity.py`（其
`identify_by_buttons` monkeypatch 会失效，需改）、`test_semantic_block_identity.py`、
`test_semantic_inventory_grounding.py`。

---

# P1 · 主干重构（D1 全套 + D2 + D12 + D3）

## D1 第二层 + D2 — map-guided 常开、语义走两层、重访不重感知

**改 `registration.py:48-51`**（`_try_map_guided` 里 `GUIWALK_MAP_GUIDED_ID` 开关）：
默认改 `"1"`（或去掉 env 门、只留 `_map_guided_bypass_once`）。`register_observation`
在 `L312` 的调用不变。

**改 `registration.py:112-115`**（语义模式提前截断）：删这个 `return None,None,None`，
让语义模式也走两层文字仲裁。第一层候选来源补上"入边邻居描述"（父节点 +
指向父的源节点，经 router `expected_destinations`/`node_out_edges`）。

**D2 重访不跑 `semantic_inventory`**：两层文字判定命中即继承 id 返回，
`semantic_inventory` + `localize` + 对齐**只在判定为真新页、进登记时**跑一次
（`_register_semantic_observation:166-298` 保持，但仅新页触发）。

## D12 — 全局兜底统一到 page_name + VLM 文字裁决

**改 `registration.py:116-155`**（全局兜底段）：
- 删 `L122-123` 的 `identify_by_buttons(arrival_names)` 检索（**只删这个调用**，
  方法本体保留给 registry）。
- 全局兜底改为：`page_name` 匹配（L127-135 逻辑保留强化）+ 元素名集合重叠为辅 →
  候选交 `candidate_payloads`/`which_page` 文字仲裁（L140-154，已由 D1 转纯文字）。
- 连带：`test_map_guided_identity.py:249` 的 `identify_by_buttons` mock 变死代码，删。

## D3 — 删 `click_verifier`，生效判断并入 pHash+身份三档

**改 `runtime/landing.py:295-312`**：删 `L299` `host.click_verifier.verify(...)`。
`_ce` 改由派生三档产生（`new_id`、`_before_shot`、`_after_shot` 此处已在作用域）：

| 条件 | verdict |
|---|---|
| pHash(before,after)==0 | `no_effect`（不记边）|
| `new_id == current_id` 且 pHash≠0 | 同页局部生效 |
| `new_id != current_id` | 真跳转，记边 |

- 下游 `L313-360` stateful 覆盖（用结构化 `state_value`，**不依赖 VLM verdict**）**保留**。
- `L361-514` 的 quarantine 分支、`commit_landing` 里 `_ce` 读取（`L102,116-117`）
  改为吃派生 verdict。
- `save_click_shots`（L305-308）改为仅在派生 `no_effect`/跳转不一致时留证。

**删除连带**：
- `visual_engine.py:324`（import）、`330-331`（`self.click_verifier` 实例化）。
- `agents/effects.py:21-72`（`ClickEffectVerifier` 整类；**保留** `StatefulRiskGuard` L74-129）。
- `prompts/navigation.py:115-132`（`CLICK_EFFECT_PROMPT`）+ `__all__` L242。
- 导出 shim：`agents/__init__.py:4,14`、`visual_agents.py:6,19`。
- `landing.py`：`LandingCommitContext.click_effect` 字段（L26）、`_ce=context.click_effect`（L85）、
  传参 L517 → 全部改为携带派生 verdict（保留字段名或改名，二选一，别留悬空）。
- 测试：`test_click_effect_verifier.py`（整文件删）、`test_live_sidebar_rebind.py:164`、
  `test_visual_run_state_machine.py:280,402`、`test_live_modal_traversal.py:266`、
  `test_semantic_inventory_grounding.py:451`、`test_agent_transcript.py:6-8`。
- 工具（读持久化事件，非类，优雅退化，顺手清）：`tools/analyze_review_debug.py:42,106,107`、
  `tools/graph_lint.py:87`、`tools/live_status.py:104`。

## region_set 降级（非独立 D，随 D1 落地）

`registry.py::register` 的 `region_set` 分支（L492）降为辅助（继承共享区块用），
不再作唯一合并判据；`region_set_verdict` 本体与 4 处调用**保留**。
明确可退的"抖动补丁层"：`reconcile_verdict`（`visual_engine.py:182+`）+
`_reconcile_position` 的 thrash 仲裁——待 D1 成主路径且稳定后再摘，本期先不动。

---

# P2 · 修 bug / 补齐（D5 滚动 + D6 group prompt）

## D5 — 语义路径补接滚动探索

**改 `registration.py:166-298`**（`_register_semantic_observation`）：接上滚动调用，
对齐旧路径行为（旧路径在 L441/463/473/634/641 调用）：
- 桌面（`not self._is_touch` 且 `self._region_dedup`）：调
  `self._regional_scroll_dedup(obs, elements, state_id)`（`visual_engine.py:865` 转
  `grounding/region/scroll.py:373`）。
- 移动端（`self._scroll_aggregate_enabled`）：调
  `self._scroll_aggregate(obs, elements, state_id=state_id)`（`visual_engine.py:787` 转
  `grounding/scroll.py:193`）。
- 结果写回 `elements`，令 `scroll_ledger` 有记录 → 完成检查
  （`scheduling.py:52-81`）不再恒判 `scroll_incomplete`。
- 滚动逻辑本身不改，只在语义路径**接上调用**。

**注意**：接上后 `scroll_ledger` 会真正产生记录，`scheduling.py:77-81` 的
`scroll_incomplete` hard-abort 会开始对语义模式生效——确保滚动完成时正确置
`complete=True`（沿用旧路径的置位逻辑，别只写不封口，否则从"永不触发"变"永远卡住"）。

## D6 — 改 prompt 根治 group 语义（不重命名字段）

**只改 prompt 文字，不动 `.group` 属性**（重命名会波及 ~40 处含
`artifacts.py:147` 图序列化 key + 十余测试）。

**改 `prompts/grounding.py`**：
- `L120`（group 规则）：判据从"同一种详情结构"细化为"**通向同一详情模板、
  只有数据实例不同**才共用组名；固定功能导航/侧栏/tab 一律留空"。
- `L136-142`（示例 JSON）：闹钟行 `L140/142` **去掉 `category:navigation`**
  （改 `category:"content"` 或留合适类），保留 `group:"alarm_item"`；
  **新增一个反例**：底部导航/tab 标 `group:""` 并注"每个 tab 通向不同页，不可折叠"。
- `L286-287`（`SEMANTIC_INVENTORY_PROMPT` 字段列举）：同步措辞，强调 group 仅重复实例。

**解析/消费不动**：`visual_perception.py:743,1203` 继续读 `item.get("group")`；
`frontier.py` 的 `explored_groups` 折叠逻辑不动。

**`is_peer_navigation_role` 补丁：本期保留，验证后再拆**（降为独立步骤）：
- 现是 5 处调用的安全网（`frontier.py:246,264,323`、`visual_engine.py:1616`、
  `visual_resume.py:290`，def `router.py:63-72`）。
- prompt 根治上线、确认底部导航不再被误折叠后，再删
  `frontier.py:264,323` 的强制清空；`test_capability_driven_frontier.py:149-155`
  （bottom_nav 回归）作为验收门槛，绿了才拆。

**验证 D6**：`test_group_fold_identity.py`、`test_capability_driven_frontier.py`、
`test_functional_surface_identity.py`、`test_traversal_completion_certificate.py:451-453`
（prompt 改动不改字段，测试应仍绿；若断言依赖旧示例语义则更新）。

---

# P3 · 简化清理（D4 + D7 + D11 + D8 + D9）

## D4 — app 焦点检查按平台分流

**改 `visual_engine.py:2036-2153`**（`_ensure_on_app`），调用点 L2073/2095/2121/2148：
- 安卓（`self._is_touch`）：新增 `dumpsys window`/`dumpsys activity` 读前台
  package/activity 判定，插在 `focus_guard.on_app(shot)`（L2073）之前作为主判据。
  adb 管线在 `gui_rewalk/env/android_controller.py`（已有 adb 基建），需加一个
  foreground-package 帮助函数并接进来。
- 桌面：保留现有 VLM `focus_guard.on_app`。
- VLM 仅兜底（dumpsys 不可用/异常）。`focus.py` 的 `APP_FOCUS_PROMPT` 保留（桌面用）。

## D7 — 重启恢复走文字比对（复用 D1）

**改 `runtime/recovery.py:25-63`**（`adopt_relaunch_landing`，真正逻辑所在；
`visual_engine.py:2434-2440` 只是 wrapper，`_router_hard_reset_root` 在 `1903-1916` 调它）：
- `L41` 现调 `host._router_identify(obs)`——D14 改造后它已走文字身份，D7 自动获益。
- 确认根页比对用"当前截图 vs 根页文字/截图"即可，不再依赖区块对齐（随 D14 一并解决）。
- 未知落点仍 `state_restore_failed` 停机（L42-49 保留，fail-closed 正确）。
- 无需额外改动，D7 基本是 D14 的下游受益项；仅需验证重启路径。

## D11 — 打断：删旧路径感知，复用免费标记

**改 `visual_engine.py:657-729`**（`_dismiss_interruptions`）：
- 删 `L683` `self.perception.detect_and_name(shot)`（旧 YOLO+OCR 路径）。
- 语义模式下 `is_interruption`/`surface_kind` 已由 `semantic_inventory` 免费产出
  （`visual_perception.py:704-709`）；读 `last_is_interruption`（L687 逻辑保留）。
- 喂给 `interruption.decide`（L692）的 `els` 改用 `semantic_inventory` 的元素
  （复用最近一次感知结果，不新调 detect_and_name）。
- `interruption.decide`（`agents/interruption.py:36`）签名不变；唯一生产调用点
  就是这里，`bootstrap.py:50` 是唯一入口。

## D8 — 清语义模式空跑的 SoM 质检

**改 `registration.py:363-387` + `479-490` + `603-606`**：
- 这套 `GUIWALK_MERGED_QA` / `review_with_regions` 全在 legacy `register_observation`
  内，语义模式 `L318-320` 已提前 return **根本不进**，`last_som_image` 恒 None → 死码。
- **本期低优先**：可加注释标注"语义模式不达"，或把 SoM 分支收拢隔离；
  真正删除需确认旧路径彻底退役后再做，避免误伤仍在跑的非语义路径。
- `review_with_regions`（`agents/review.py:101`）唯一调用点 `registration.py:369`；
  `review`（`review.py:36`）在 `L606` 仍用，**不删 review.py**。

## D9 — 清遗留字段（分两批，避免误伤在线消费）

**批一（安全，本期做）**：删 `geometry_mode`（写-only，无在线读者）。
- `registration.py:250,261,274,293` 停写；`state_graph.py`/`artifacts.py` 的
  kwarg 保留默认值（向后兼容旧图），不必强改。

**批二（需先退在线消费者，本期只登记不删）**：
`observed_facts` / `variant_signature` / `page_identity_version` 有在线消费：
- `observed_facts`：`capability_discovery.py:231`、`visual_engine.py:1445-1446`（边比较）、
  `visual_resume.py:189`。
- `variant_signature`：`visual_engine.py:1324`。
- `page_identity_version`：`visual_resume.py:186`（strict-resume 门）、
  `state_graph.py:1779-1780`（图迁移）。
- 结论：这三个要删须**先退能力在线发现 + 边比较 + resume 门**，属独立较大工程，
  本期不动，仅在设计文档标注依赖链。`discover_capabilities`（`registration.py:239`）
  同理暂留。

---

# 实现顺序与验证

| 批次 | 内容 | 验证 |
|---|---|---|
| P0 | D14 + D13 + D1 第一层 + `_back_effect_kind` bug | Settings 往返跑通；上列身份/块测试 |
| P1 | D1 全套 + D2 + D12 + D3 + region_set 降级 | 全量遍历若干 app；landing/identity 测试 |
| P2 | D5 滚动接线 + D6 prompt 根治 | scroll_ledger 正常封口；group/frontier 测试 |
| P3 | D4 dumpsys + D7 验证 + D11 + D8 隔离 + D9 批一 | 安卓/桌面 off-app；打断；重启 |
| 后续 | is_peer_navigation_role 拆除 + D9 批二 + region_set 补丁层退役 | 回归门槛绿灯后再动 |

每批完成后跑 `pytest tests/`，确认无回归再进下一批。删除类改动务必先重接调用点、
再删本体、最后清测试与导出 shim，顺序不可颠倒。
