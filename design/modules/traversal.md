# traversal.py — BFS 图探索引擎

> `gui_rewalk/src/core/graph/traversal.py` (~4350 lines)
> Phase 1 核心，整个系统最大的单文件

## 功能

BFS 主循环驱动 GUI 应用探索：注册状态 → 选元素 → 执行动作 → 分析结果 → 回溯导航。

**入口**: `execute_graph_exploration(agent, env, ...)`

### 关键子功能

| 函数 | 功能 |
|------|------|
| `execute_graph_exploration()` | BFS 主循环 |
| `_backtrack_to_state()` | 多级回溯 (Tier 0-3) |
| `_try_known_transition_nav()` | Tier 0.75: 利用已知转移导航 |
| `_detect_foreign_app()` | 检测是否跳转到外部应用 |
| `_dismiss_foreign_window()` | 关闭外部窗口 |
| `_learn_a11y_app_names()` | 运行时学习 a11y 应用名 |
| `_maybe_generate_llm_unseen_candidates_report()` | VLM 页内理解 (元素分类 + page_summary) |
| `_dedupe_framework_unseen_candidates()` | 元素去重 (global_uid / bbox IOU) |
| `_map_llm_candidates_to_framework()` | VLM 结果映射回 framework 元素 |
| `_safe_parse_json_response()` | LLM JSON 解析 + 截断恢复 |
| `_save_unseen_annotated_screenshot()` | 标注截图保存 |

### VLM 页内理解输出

`_maybe_generate_llm_unseen_candidates_report()` 为每个新发现的状态生成 `llm_unseen_candidates.json`:
- `page_summary`: 页面描述
- `possible_tasks`: 可执行任务列表
- `llm_unseen_candidates_mapped`: 每个元素的 VLM 分析 (element_name, category, action, reason)
- `duplicate_groups`: 被去重的元素组
- `framework_unseen_candidates`: 原始元素列表

**category 分类及其对探索行为的影响**:

| Category | 探索阶段行为 | 对 exploration_memory 的影响 |
|----------|-------------|----------------------------|
| `navigation` | 保留 + 按 `likely_new_page_score` 排序优先点击 | 不做特殊标记 |
| `shallow` | `mark_explored()` + 从 actionable 移除 → 不点击 | 全局标记已探索 |
| `display` | 同 shallow | 全局标记已探索 |
| `dangerous` | 同 shallow | 全局标记已探索 |

**关键设计**: shallow 元素（toggle, spin-button, input, 预设按钮等）在探索阶段被跳过（因为不产生新页面），但其信息完整保存在 VLM 报告中，供 Phase 2 场景生成使用。

### VLM 对探索优先级的影响

```python
# 1. 过滤: 移除 skip 类元素
actionable = [e for e in actionable if e.uid not in vlm_skip_uids]

# 2. 排序: navigation 元素按 likely_new_page_score 降序
actionable.sort(key=lambda e: vlm_nav_scores.get(e.uid, 0.5), reverse=True)

# 3. 选择: 取第一个 (得分最高的 navigation 元素)
element = actionable[0]
```

## 修改历史

### Fix 1: BFS 出队到达验证 + 连续失败升级 (2026-03-28)
- 问题: BFS dequeue 后 lazy_path_semantic 到达错误状态，resync 后又 dequeue 同一个 → 无限循环
- 方案: `consecutive_arrival_mismatches` 计数器；连续 2 次失败 → hard reset；hard reset 也失败 → 标记 unreachable

### Fix 2: 到达验证中的 visual fallback (2026-03-28)
- 问题: skeleton hash 不完全匹配时误判为 mismatch
- 方案: `graph.visual_state_matches()` 作为 fallback

### Feature: DFS → BFS 探索策略改造 (2026-03-28)
- 问题: DFS 深度优先导致被死状态（浮窗）阻塞，浪费全部 action
- 方案: 改为 BFS 广度优先 + `bfs_queue` + `bfs_enqueued`

### Feature: Backtrack Tier 0.5 — Escape 键 (2026-03-28)
- 在 Tier 0 和 Tier 1 之间新增 Escape 键尝试，廉价处理浮窗回退

### Feature: Tier 0.75 — Known-transition navigation (2026-03-28)
- 利用 `memory.uid_transition_map` 在当前 a11y 树中找到目标状态的导航元素直接点击
- 适用于侧边栏、标签页、面包屑等持久导航

### Feature: Runtime a11y app name learning (2026-03-28)
- 问题: `gnome-control-center` 有时 a11y 名为 `gjs`，被误判 foreign app
- 方案: 启动时自动从初始 a11y 树学习应用名

### Feature: D12 v3 — dead-state early backtrack (2026-03-28)
- 浮窗状态 unseen 全部 self-loop 后，跳过 seen_unexplored 并回退
- 替代了 v1 (连续 self-loop 阈值) 和 v2 (proactive Escape)

### Feature: VLM scroll hint (2026-04-24)
- **问题**: scroll discovery 仅靠 `_has_scrollbar()` 检测 scrollbar tag 触发，很多可滚动页面没有显式 scrollbar tag
- **方案**: 在现有 VLM prompt (`STATE_UNSEEN_CANDIDATES_PROMPT`) 中增加 `needs_scroll` 字段，VLM 视觉判断页面是否有截断内容
- **实现**:
  1. prompt.py: 增加 goal 6 (判断页面滚动需求) + JSON 增加 `needs_scroll` 字段
  2. `_maybe_generate_llm_unseen_candidates_report()`: 提取 `needs_scroll`，返回给调用方
  3. 新增 `_vlm_scroll_expand()`: VLM 报告 needs_scroll=true 时，用 `include_offscreen=True` 重解析 a11y 树，将新发现的 offscreen 元素合并到 graph 节点
- **优点**: 零额外 VLM 调用（复用已有调用），仅在 prompt 里多问一个问题

### Feature: VLM external content detection (2026-04-24)
- **问题**: Setting 应用里 Microsoft 登录 WebView 被 VLM 分类为 navigation（按钮确实会跳转新页面），BFS 浪费 ~2 小时尝试探索死胡同
- **根因**: VLM prompt 没有"外部/第三方内容"的概念，navigation 定义太宽泛
- **方案**: 在 VLM prompt 中增加 goal 7 + `is_external_content` 字段，判断页面是否嵌入了第三方服务（OAuth 登录、嵌入浏览器等）
- **实现**:
  1. prompt.py: 增加 goal 7 (判断外部内容) + JSON 增加 `is_external_content` 字段
  2. `_maybe_generate_llm_unseen_candidates_report()`: 提取 `is_external_content`，作为第 6 个返回值
  3. BFS 主循环: `vlm_is_external=True` 时，标记该状态所有元素为已探索，清空 actionable，直接 continue（回溯）
- **效果**: 节点信息完整保留（截图、元素、VLM 报告），但不浪费 action budget 去点击外部内容
- **优点**: 零额外 VLM 调用，通用性强（不限于特定第三方服务名）

### Feature: VLM modal dialog detection (2026-04-25)
- **问题**: 模态对话框（弹窗、浮层）遮挡主 UI，BFS 取到的 unseen 元素实际被遮挡无法交互
- **方案**: VLM prompt 增加 goal 8 + `has_modal_dialog` 字段，检测是否有模态对话框覆盖
- **实现**:
  1. prompt.py: 增加 goal 8 (模态对话框判断) + JSON 增加 `has_modal_dialog` 字段（regular + browser 两个 prompt 都加了）
  2. `_maybe_generate_llm_unseen_candidates_report()`: 提取 `has_modal_dialog`，作为第 7 个返回值
  3. BFS 主循环: `vlm_has_modal=True` 时，按 Escape 尝试关闭对话框，然后 continue 重新观测
- **设计**: 不标记底层元素为已探索（它们属于主 UI，不是模态的），关闭模态后重新进入观测循环
- **优点**: 零额外 VLM 调用

### Feature: Activities search 启动应用 (2026-04-25)
- **问题**: `launch_app` 通过 HTTP server (`/execute`) 调用 subprocess 启动应用，进程缺少桌面会话环境变量 (`XDG_SESSION_TYPE`, `XDG_CURRENT_DESKTOP` 等)，导致 gnome-control-center Sound 面板 segfault
- **方案**: 改用 GNOME Activities 搜索启动：Super 键 → 输入应用名 → Enter
- **实现**: `_APP_SEARCH_NAME` 映射表 + `launch_app()` 重写为 PRESS(win) → TYPE(name) → PRESS(enter)
- **效果**: 进程继承完整桌面会话环境，Sound 面板不再崩溃

### Fix: Displays 被误分类为 dangerous (2026-04-25)
- **问题**: VLM prompt 的 dangerous 分类列表包含 "Change Resolution"，导致 Displays 页面的分辨率相关元素被跳过
- **方案**: 从 dangerous 列表中移除 "Change Resolution"（在 VM 中改分辨率是无害且可逆的）

### Fix: 回溯重放改为 live-first（实时定位按钮再点）(2026-06-05)
- **问题**: VS Code 遍历覆盖率低（1168 个可交互元素只探索 282 个 = 24%，33 节点里 19 个被标记 `bfs_backtrack_failed` 弃掉）。根因：被弃页面的入边几乎全是 `menu-item`（Command Palette、Import/Export Profile、Color Theme 等），是 Manage 齿轮菜单/命令面板弹出的浮层项，只在父菜单打开时才进 a11y 树。
- **旧逻辑缺陷**:
  - `_backtrack_to_state` Tier 0 对全 executed 边走 `if not has_inferred:` 纯坐标盲重放（hop 间只 `sleep(REPLAY_WAIT_S=1.0)`，不校验中间状态）。浮层弹出时机/位置漂移 → 坐标点空 → `Hard reset mismatch`。
  - 语义重放 `_semantic_replay_to_target` 点触发器后立即在 a11y 树找 menu-item，菜单还没弹出 → 找不到 → 直接 return False。
- **方案（两个方向）**:
  1. **浮层稳定轮询**: 新增 `_wait_for_replay_hop_element()`，hop 间不再盲 sleep，轮询 a11y 树最多 `REPLAY_POPUP_SETTLE_MAX_S=5.0s`（间隔 `REPLAY_POPUP_POLL_INTERVAL_S=0.4s`）等目标元素出现。语义重放 `match is None` 分支接入该轮询后再放弃。
  2. **live-first 重放 + 逐 hop 校验**: 新增 `_build_replay_hop()` / `_replay_hop_live_first()`。Tier 0 lazy_path 统一为：每个 click hop 优先在**当前 live a11y 树**按 name/role 重新定位元素并点击（含浮层轮询），坐标仅作 label 缺失时兜底；每 hop 后校验是否到达 expected 中间状态，漂移则放弃 lazy path 交给上层 tier（escape/VLM back/hard reset）。
- **关键改动**: traversal.py 常量区新增 3 个常量；`_backtrack_to_state` Tier 0 两分支合并为单 live-first 循环；新增 3 个 helper 置于 `_semantic_replay_to_target` 前。
- **预期**: menu-item 类浮层页面可被稳定二次返回深挖，VS Code 覆盖率提升。待验证（result_vscode_0604 为修复前 baseline）。
- **设计依据**: 用户指出"不能通过之前回放的按钮，回溯时实时点击当前按钮来回放吗" —— live-first 正是此思路；与既有 hover 菜单处理（design_decisions.md L94-149）同源但 VS Code 是 click-driven。

### Fix: portal/clutter 模态对话框漏判为 foreign (2026-06-11)
- **问题**: VS Code 点 Open Folder / Save As 等弹出的 GTK 文件选择器，由 `xdg-desktop-portal-gtk` 独立进程渲染，只通过 gnome-shell 合成器的 clutter 镜像暴露，**自身不暴露 `active=true` 的 `<frame>`**。`_detect_foreign_app()` 原逻辑只遍历找 `active=true` 的 frame 判归属，遇到这种对话框时全树 0 个 active frame → 落到末尾 `return False` 漏判 → BFS 以为还在 VS Code → 后续点击全打在盖过来的对话框上 → 状态污染/饿死。
- **诊断依据（探针实测，VM 192.168.190.129）**:
  - 点击执行层无罪：12/12 push-button 裸点击都生效，moveTo 无增益（推翻旧记忆"点击不稳定"判断）。
  - 干净 VS Code 页：`code` frame `active=true`（全树 1 个 active frame）；对话框打开时 `code` frame `active=false`，**全树 0 个 active frame**，gnome-shell window `focused=true`（两种状态下都 true，故 focused 不可用作判据）。
  - 唯一干净判据：**全树是否存在 active=true frame**。
- **方案**: `_detect_foreign_app()` 末尾兜底分支（无 active frame）改为：若目标 app 仍有 `showing=true` 的 frame 但无任何 active frame，判定有外部模态浮层抢占前台 → `return True`。要求目标 frame showing 以排除 mid-launch 瞬态（无 frame → 仍返回 False 保持 ambiguous）。
- **关键改动**: 仅 `_detect_foreign_app()` 末尾 `return False` 一段，隔离改动。检测后复用既有 foreign 处理链（记录 foreign leaf → `_dismiss_foreign_window` Alt+F4 关闭 → 回父页）。
- **验证**: 三份真实 a11y 树回归（对话框→True、干净页→False、菜单弹出 Manage/Accounts→`code` 仍 active=true 不误判）；端到端实测点 Open Folder→检测 True→dismiss→稳定回 151 元素 VS Code 页→foreign False。注意 a11y 树切换后有 148→10→151 的瞬态抖动，采样需 poll 等稳定（≥100 元素）。

### Fix: D18 滚动稳定 state_id —— 聚合确定性收敛 (2026-06-16)
- **问题**: 同一滚动页面（如 Wi-Fi 页、App 列表页）跨访问算出不同 state_id，未合并 → 覆盖不全（漏 System/About/Tips）、孤儿节点、主页"假性探完"。根因诊断见 design_decisions.md D18。
- **诊断修正**: "滚动发现元素不进哈希"在 D16 已实现（`id_elements = list(elements)` 在聚合前快照）。真病根是**首屏 a11y dump 本身就抖动**——uiautomator 每次只 dump 当前 viewport，BACK 返回/dump 时机让同一页首屏停在不同滚动位（6 vs 10 元素），现有首屏快照防线挡不住。原方向"取稳定骨架"被真实数据证伪（连容器层级出现与否都随滚动抖动，`tools/validate_d18_fix.py` 三候选 0/5）。
- **方案（用户选定治本「滚到底再算 id」）**:
  1. **聚合确定性收敛** `_android_scroll_aggregate_elements`：终止从"第一次 added==0 就停"改为"连续 `_SCROLL_NO_NEW_PATIENCE`(=2) 次无新增才停"，吸收单次 dump 抖动（漏行→下次又出现→不提前停丢尾行，正是 26-vs-25 分裂根因）。
  2. **id 用聚合集** `_register_state`：新增 `used_android_aggregate` 标志，Android 物理滚动路径用聚合后完整 `elements` 算 id；桌面 `include_offscreen` 路径不变（仍 D16 首屏快照），改动面隔离可回退。
- **中途自纠 bug**: 第一版（commit 92e4b82）加了"两次相同 viewport=到底"提前停，单元测试抓到它与抖动撞车（viewport 重复被误判到底→漏尾行）。commit 6d8e663 改为纯 patience 终止。
- **关键改动**: 常量区新增 `_SCROLL_NO_NEW_PATIENCE=2`；聚合函数循环终止逻辑；`_register_state` 的 `id_source` 选择。
- **验证**: `tools/test_d18_aggregation.py`（无需 key，clean/jitter/true-bottom 三 case PASS，jitter==clean 证确定性）；真机遍历 result_android_d18_verify 主页一进来 `9->21 elements` 直接收敛完整集（含 System/About/Tips）。分裂对清零待跑完用 `tools/probe_d18_scroll_split.py` 确认。
- **已知限制**: 连续两次抖动空 dump 与真到底在 patience=2 下不可区分；如仍漏尾行可调大该常量。

### Fix: D20 滚动聚合改双向 (2026-06-16)
- **问题（用户提问触发）**: `_android_scroll_aggregate_elements` 原本只向下滚采集，结束后向上滚仅复位（不采集）。而 mobile_ops 无"进页面复位到顶"机制，BACK 返回停在上次位置。初始 viewport 在列表中间时，向下只采中间到底部，**初始以上的行永久漏采**，且聚合集依赖进入位置 → state_id 不稳（D18 没堵死的另一半）。
- **方案（commit f4afac0）**: ①进函数先向上 sweep 到顶（边滚边采，patience 容忍 jitter），再走向下 sweep；②向下终止信号从 `added==0` 改为"viewport 连续 `_SCROLL_NO_NEW_PATIENCE` 次不变"（双向后向下初期重走已采区，added-based 会提前退；viewport-unchanged 才是真到底，patience 吸收单次 jitter 重复）；③复位到顶部（确定帧）。
- **验证**: `tools/test_d18_aggregation.py` 新增 mid-start case（A..H 从 index 3/5 进都得完整集且 start-offset 不变），clean/jitter/true-bottom 无回归。
- **关系**: D18 向下到底确定收敛；D20 补全向上到顶（聚合集与进入位置无关）；D19（离屏点击需先滚）待修。
