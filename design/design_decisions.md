# 设计决策记录

> 记录用户的设计指令和关键判断，以后修改时参考。

---

### D1: 不要用启发式修复，要找根因 (2026-04-23)

**背景**: 小克提出用 `_is_hash_name()` 和 `_is_non_interactive_name()` 过滤坏名称。

**用户指令**: "你这个改动太启发式了，不一定有泛化性，我们应该知道为什么这个问题会出现，然后去修改"

**结论**: 不加启发式 filter，而是追溯到根因——`TaskAtomExtractor` 没有使用遍历阶段已有的 VLM 结果。

---

### D2: 页内理解应复用遍历阶段 VLM 结果 (2026-04-23)

**背景**: 小克提出在场景生成阶段为每个节点重新调用 VLM 做页内理解。

**用户指令**: "这个页内理解不应该在图遍历就做好了吗"

**结论**:
- 遍历阶段的 `llm_unseen_candidates.json` 已经包含了完整的页内理解（element_name, category, page_summary）
- 场景生成直接复用，不重复调用
- 只对缺失的节点补生成

---

### D3: VLM 负责页内理解，图边负责跨页组合 (2026-04-23)

**背景**: 讨论如何让各个节点的信息形成完整轨迹。

**结论**: 两层架构
- **VLM 层**: 每个页面内的元素命名、交互类型、是否可操作 → 原子任务
- **图边层**: 页面之间的导航关系 → 子任务链组合
- 不需要把整个图输入 VLM

---

### D4: Conditional 场景两个分支都要采集 (2026-04-23)

**背景**: 小克误记为"应根据条件只走一个分支"。

**用户纠正**: "哪里说只走一个分支了？我之前不是说要两个吗"

**结论**: Conditional 场景用 VM snapshot 实现双分支采集:
1. Save snapshot at decision point
2. Execute branch A → collect trajectory
3. Revert to snapshot
4. Execute branch B → collect trajectory
5. Delete snapshot

---

### D5: 加 label 质量门槛没用 (2026-04-23)

**背景**: 小克提出在 `_infer_name()` 中加入字母数字检查过滤 "∶" 等无意义 label。

**用户指令**: "加label质量门槛没什么用吧，为什么不直接把信息输入给VLM，让VLM来设计任务？"

**结论**: 用 VLM 的 element_name 和 category 替代所有启发式名称推断。

---

### D6: 图遍历是跨页优先的，这是设计意图 (2026-04-23)

**背景**: 小克分析场景多样性不足时，误以为是图遍历没有探索 Timer 预设按钮、Stopwatch Start 等元素。

**用户指令**: "我的图遍历就是按照优先查找跨页关系的不是吗？你可以先整体看看我的项目代码，然后总结一下各个部分，我感觉你对项目了解不够"

**结论**:
- 图遍历的 VLM 将元素分为 navigation / shallow / display / dangerous
- shallow 元素（toggle, spin-button, 预设按钮）**故意不点击**，因为不产生新页面
- 但 shallow 元素的信息完整记录在 `llm_unseen_candidates.json` 中
- **多样性问题在场景生成（Phase 2），不在图遍历（Phase 1）**
- Phase 2 应该利用 VLM 报告中的 shallow 元素作为原子任务来源

---

### D7: 模块文档必须留痕 (2026-04-23)

**用户指令**: "你给我拆成每个模块吧...记住以后改什么就往文件里面写，要留痕"

**结论**:
- `design/modules/` 下每个模块独立 md 文件
- 每次改代码必须更新对应模块文档的「修改历史」
- 查看历史也从这里查

---

### D8: action space 需要新增 Hover，click 保持不变 (2026-05-28)

**背景**: 跑完 calculator/clocks 完整遍历后，复盘 3 条 `Mismatch accepted by fact` 边时，用户指出 GTK 单位转换菜单（Angle / Length / Speed / ... / Currency / Digital Storage 等）是 **hover-driven**：光标移上去就自动展开子菜单 + 触发主菜单 auto-scroll，**不需要点击**。当前 BFS 把这些条目当成 menu-item 去 click，结果：

- state_change 确实发生（fa530e10 → 0e909752 等），fact-gating 接受了 edge
- 但因果错位：状态变化是**光标移动**触发的 hover-leave + auto-scroll，**click 只是顺带发生**
- 写入图的 edge label `Click menu: menu item: Area` 在因果上是伪 edge —— 用图组装轨迹时会误导下游

另外两条 mismatch（用户复核后修正）：
- Case 1（Memory vs x）：**'Memory' 和 'x' 是同一个按钮**，不是两个元素。GTK accessible-name 属性写的是 `Memory`（hover tooltip 的内容），屏幕渲染的字符是 `x`。a11y 始终能拿到 name=Memory（不需要 hover）。VLM 看截图认 'x'。这是 **label 来源选择问题**，不是覆盖率问题，更不是 phantom 元素。
- Case 3（Degrees → Angle category）：点 Degrees 弹出的层级菜单第一栏视觉重叠到 Angle，VLM 把对的标签"纠正"成错的，写入图的 label 被污染

**用户指令**: "写进项目note吧，我们该如何引入hover呢？click倒不需要修改，是gui agent benchmark中常见的动作"

**结论**:

1. **保留 click**: click 是 OSWorld / VAB / ScreenSpot 等 GUI-agent benchmark 的核心 primitive，不动。
2. **新增 hover 作为独立 action 类型**:
   - action_type: `HOVER`，payload: `{x, y, dwell_ms}`，默认 dwell 600-800ms（覆盖 GTK menu pop-open 延迟）
   - 不带 button down/up；用 `pyautogui.moveTo` 或 OSWorld `mouseMove`
3. **元素侧需要新增 trigger 标记**:
   - a11y 层：menu / menu-item / popup-menu 这类容器子项，默认 `interaction_kind="hover"`，普通 button / toggle-button 保持 `"click"`
   - VLM 层：在 unseen_candidates 输出里新增字段 `interaction_kind ∈ {click, hover, both}`，作为 LLM 对元素的判断（已经在分类 navigation/shallow 等，多一个维度成本低）
   - 优先取 VLM 判断；fallback 用 a11y tag 推断
4. **BFS 调度调整**:
   - 一个元素如果 `interaction_kind=hover`，对应的 action 就是 `HOVER(x,y)` 而不是 `CLICK(x,y)`
   - hover-then-state-change → edge label 改成 `Hover menu: Area`（更接近因果真相）
   - 如果元素 `interaction_kind=both`（罕见，如 split-button），先 hover 再 click，分别记录两条 transition
5. **edge 因果检查**（防止 case 2 类污染）:
   - 在 action 执行前后记录鼠标坐标的"移动路径"（多个中转坐标）
   - 如果 BEFORE 帧光标位置 ≠ click 坐标，且事件序列里有 cursor move → 这是 hover-driven，应当用 HOVER 重写动作
6. **回放**: trajectory_composer 在生成轨迹时，hover 动作输出为单独的 step 类型，下游训练数据按 click/hover 分桶

**不在本次改动里**:
- drag、scroll、type 等其它动作类型保持现状
- 不引入 mouse-move-only（无 dwell）变种，避免冲淡 hover 的语义

**触及的模块**:
- `traversal.py`: 动作分派、edge label、fact-gating 边写入
- `state_graph.py`: edge schema 增加 `action_type` 区分
- `app_filter.py` / VLM prompt: 元素的 `interaction_kind` 字段
- `trajectory_composer.py`: 输出格式扩展 hover step
- design/modules/traversal.md + state_graph.md 同步留痕

**A11y 可见性补充**（澄清 hover 真正解决的是哪类问题）:

| 类型 | 例子 | a11y 是否始终可见 | hover 的作用 |
|---|---|---|---|
| A. accessible-name 覆盖 | 'x' 按钮的 Memory tooltip | ✅ 始终可见 | 只是给人看；a11y 不需要 hover |
| B. realized-on-hover 子项 | submenu items（Hectares/Acres）、popover 内容 | ❌ 不 hover 看不到 | **必须 hover 才能让子项进入 a11y 树 + 才能交互** |

引入 hover primitive 真正解决的是 **B 类**：让 BFS 能主动 hover 父项 → 子项出现在下一帧 a11y 树 → 可枚举可交互。A 类不依赖 hover，是 D9 要解决的 label 来源策略问题。

**Hover 实现细节**:
- **瞬移**: `pyautogui.moveTo(x, y, duration=0)` 一步到位，避免动画移动经过中间菜单项触发误 hover。OSWorld `mouseMove` 同理，要确认是瞬移而非动画化。
- **Dwell**: 移动后 `time.sleep(600~800ms)` 等 GTK menu pop-open；之后才抓 a11y/screenshot
- **失败退化**: hover 后 a11y 树无新增子项且截图无显著变化 → 退化成 click，edge 直接记 `Click`，**不要**写成 `Hover→Click` 复合（避免噪声）
- **复合保留**: 真正的 hover→submenu→click subitem 路径（B 类），两段都要保留为独立 transition

---

### D9: edge label 优先用 VLM 已有的 `vlm_actual_function` (2026-05-28)

**背景**: 复盘 case 1 发现，'x' 按钮的 VLM 字段其实判断接近正确：
```
vlm_actual_function: 'Select variable or memory-related options for calculations'
vlm_semantic_name:   'combo-box: x'
semantic_repair_label: 'Click toggle-button: combo-box: x'   <-- 这个被写进 edge
```
真正问题：**VLM 判断里最有价值的 `vlm_actual_function` 字段在 edge 写入时被丢弃了**，edge 用的是更浅的名字字段，导致图里 edge label 是 `combo-box: x` 而不是 "Select variable or memory-related options for calculations"。

**回填方案被砍**: 一开始想用 dst 节点的 `page_description` / `visible_content_summary` 反向回填 src 的功能描述（`tools/refine_element_semantics.py` Lite 版已实现），跑 calculator 47 / clocks 11 个元素验证后发现：
- 回填出的 v2 文本均值 347 字符 vs 原 `vlm_actual_function` 62 字符，6× 体量
- dst 描述里裹了大量背景元素（"Degrees/Radians 仍可见"之类），稀释功能信号
- 而 VLM 初见时给的 `vlm_actual_function` 已经够用，差的只是写 edge 时没用上

**用户指令**: "要不就不要回填功能了，反正记录下来之前VLM的那个详细一些的功能语义就好" / "语义回填脚本可以试试"（先验证）→ 验证后撤回

**结论**:

**1. 不做语义回填（Lite 和 Pro 都砍）**:
- `tools/refine_element_semantics.py` 保留为一次性验证脚本（已 archive 用途），不进 pipeline
- 不做 Pro 回填（不需要额外 LLM 调用）

**2. edge label 来源策略**（D9 唯一保留项，独立小修，影响所有 edge）:
- 当前 edge label 来源：`semantic_repair_label` / `element_label`（壳名，如 `Click toggle-button: combo-box: x`）
- 改为：优先 `vlm_actual_function`（真功能）→ fallback `semantic_repair_label` → fallback a11y name
- 影响范围：所有写入 edge 的位置（`traversal.py` 中 fact-gating 接受 transition 时）
- 一行级修改，能把图 edge 的 label 质量整体提一档

**3. VLM prompt 不改**:
- 原计划加 `is_entrypoint` / `provisional_semantic` 字段是为支撑回填脚本的优先级筛选
- 既然砍了回填，这两个字段也不需要了
- VLM 初见 prompt 维持现状

**触及的模块**:
- `traversal.py`：edge 写入时的 label 来源策略改为优先 `vlm_actual_function`
- `state_graph.py`：edge schema 不需要新增字段（`vlm_actual_function` 已经是元素现有字段，edge 直接引用）
- `tools/refine_element_semantics.py`：保留作为历史验证脚本，不再迭代
- design/modules/traversal.md 同步留痕

---

### D10: scroll 显式入图 (2026-05-28)

**背景**: 用户问"scroll 动作为什么不在我们的遍历图里"。复查发现 scroll **被引入了，但只在两个辅助路径里使用，从不写 edge**:
1. `scroll_discovery.py`：元素发现预处理（a11y `include_offscreen=True` 优先；fallback 物理滚动逐页发现，**完成后滚回顶部**）—— 不留 edge
2. `_ensure_element_visible_for_click`（traversal.py）：点击前把目标 scroll 到可见 —— 作为导航辅助，不算独立 transition，不写 edge

calculator graph 118 条边里：49 个显式 CLICK，68 个未标 action_type，1 个是 list-of-actions（SCROLL+SCROLL+PRESS+CLICK 复合 —— 唯一一条 scroll 进入 edge action 序列的）。

**用户指令**: "scroll 动作为什么不在我们的遍历图里，有没有必要引入一下？"

**结论**: **有限引入，分两步走**:

| 场景 | 当前怎么处理 | 该不该建 scroll edge |
|---|---|---|
| a11y 已能 include_offscreen 拿全 | scroll_discovery 已覆盖 | 不需要（scroll 只是"看见"，不改 app state） |
| 滚动后 viewport 内容变化但应用语义不变（长列表翻页） | 不建 edge | 不需要（viewport 操作 ≠ state transition；建了图会爆炸） |
| 滚动触发 lazy-load / 数据更新（无限滚动、地图缩放、Web IntersectionObserver） | 不建 edge，会漏 | **需要**（真正的 state-change action） |
| 滚动后才能点中目标元素 | `_ensure_element_visible_for_click` 已处理，scroll 作为前置步骤被记到 click edge 的 action 序列 | 半需要（已被记下，但应显式拆出来）|

**Step 1（轻量，立做）—— scroll 显式入 edge.action 序列**:
- 把 `_ensure_element_visible_for_click` 里的 scroll 步骤显式 append 到 edge.action 列表
- edge.action 从单 dict 升级为 list-of-dicts（已经有 1 条这样的边，schema 兼容）
- 下游解析时能把 `Scroll → Click` 拆成双步，训练数据完整性提高
- 不改 BFS 调度逻辑

**Step 2（延后，需 Web 类应用样本）—— SCROLL 作为独立 edge 类型**:
- 判据：物理滚动 N 次后 a11y 树元素总数**持续增长**（不是简单平移），判定为 lazy-load
- 这种情况下注册 SCROLL 为独立 edge，dst 是滚动后聚合的 macro-state
- 触发时机：扩展到 Web 应用 / 长列表 lazy-load 应用时再做

**当前阶段先做 Step 1**：因为 traversal 主要跑 GTK 桌面应用，长列表都是 a11y 完整可见的（scroll_discovery 已 cover），lazy-load 集中在 Web。

**触及的模块**:
- `traversal.py`：`_ensure_element_visible_for_click` 把 scroll 步骤 append 到 action list
- `state_graph.py`：edge schema 文档化 `action: list-of-dicts` 形态
- `trajectory_composer.py`：已经支持复合 action？需要确认
- design/modules/traversal.md 同步留痕

---

### D11: SCROLL 作为发现型 action，创建新 macro-state (2026-05-28)

**背景**: 用户设想"scroll 应该作为一个动作创建出新的状态，然后在这个状态里再去探索之前没见过的按钮"。这是把 scroll 从"viewport 调整辅助"提升成"状态发现的一等公民"，与 D10（辅助型 scroll 记入 edge.action）**并存但独立**：

- **D10 辅助型 scroll**：点击前置步骤，记到 edge.action 序列，不建新 state
- **D11 发现型 scroll**：作为独立 edge，dst 是新 macro-state，BFS 继续在 dst 上探索

**陷阱**：朴素实现（每次 scroll → 新 state）会让长列表变成线性深度的链，下游能力图读不动。

**用户指令**: "我设想里scroll应该作为一个动作创建出新的状态，然后在这个状态里再去探索之前没见过的按钮" / "单开D11吧"

**结论**:

**1. 三档判据**（滚动后什么时候建新 state）:

| 滚动后变化 | 例子 | 建新 state? | 处理 |
|---|---|---|---|
| A. 仅 viewport 平移（元素集合不变） | a11y `include_offscreen=True` 已覆盖的列表 | ❌ | scroll_discovery 现有行为 |
| B. 出现新元素（元素集真增加） | 货币列表向下滚出新单位、Web 无限滚动 | ✅ macro-state | SCROLL_DISCOVERY edge |
| C. 整个 layout 切换（不是滚动是状态跳变） | 滚到底触发 footer 折叠、parallax | ✅ 普通 state | 现有 fact-gating 处理 |

**2. State hash 策略**:
- **不能**用截图像素或 a11y 全树（viewport 一动 hash 就变）
- **要**用元素签名集：`state_sig = hash(frozenset(elem.global_uid for elem in interactive_elements_visible_or_offscreen))`
- A 类：元素集相同 → hash 相同 → 不建 state
- B 类：元素集 ⊋ 之前 → hash 变 → 建新 state
- 滚到底再滚回来：元素集是 union 之后稳定 → 收敛到一个 macro-state（不来回反复建）

**3. 元素归属（选项 1：归到 dst）**:
- `src --SCROLL_DISCOVERY--> dst {has new elements}`
- dst 节点 elements 列表反映滚动后真实视口
- 同一个按钮在多个 macro-state 出现时用 global_uid 去重
- 替代方案"归到 src 但标 requires_scroll: true" 被否决，因为 edge 复杂、不符合"scroll 是真 transition"的语义

**4. BFS 调度**:
1. 从 src 执行 SCROLL_DISCOVERY → dst（含新元素）
2. dst 入 BFS 队列，作为普通节点参与探索
3. 在 dst 上探索某按钮 → 引出 dst' （常规链）
4. 在 dst 上继续 SCROLL 仍出新元素 → 又一个 macro-state dst''
5. 在 dst 上继续 SCROLL 不出新元素 → 收敛，停止滚动分支

**SCROLL 链最长** = "凑齐这条列表所有 unique 元素"的步数，不是物理滚动次数。

**5. VLM prompt 配套**:
- 在 `page_summary` 输出加字段 `has_scrollable_content_remaining: bool`
- 几何判断（元素集是否还在增长）易误判（底部已到但元素总数仍变化是别的原因）→ 用 VLM 信号兜底

**6. 落地步骤**:

**Step 1（探针，先不写 edge）**:
- 在 calculator currency 列表 / Files 应用长列表上采样
- 滚 N 次，记录每次 a11y 元素集大小，画曲线
- 确认 macro-state 收敛阈值（典型值：连续 2 次滚动元素集不增长 = 收敛）

**Step 2（最小实现）**:
- 新增 action_type `SCROLL_DISCOVERY`，参数 `{x, y, direction, amount}`
- BFS 选元素阶段加分支：当前 state 如果有 scrollable container（VLM 或 a11y 标记），且元素集未收敛 → SCROLL 入候选 action 池
- 执行 SCROLL → 抓 a11y → diff 元素集 → 满足 B 类则建新 macro-state
- edge label: `Scroll down in <container_name> (revealed N new items)`

**Step 3（VLM 标记 + 收敛信号）**:
- VLM page-level 输出 `has_scrollable_content_remaining`
- 元素集收敛 AND VLM 说无更多内容 → 停止 SCROLL 分支

**与 D10 的关系**:
- **D10 辅助型**: click 前置 scroll，记到 edge.action 列表（数据完整性，~100 行修改）
- **D11 发现型**: 独立 edge + 新 macro-state（BFS 调度策略，涉及 state hash / 队列 / 收敛判据）
- 二者并存，互不冲突

**触及的模块**:
- `traversal.py`: SCROLL_DISCOVERY action 分派、BFS 候选注入、收敛判据
- `state_graph.py`: macro-state hash 算法、edge schema 加 `SCROLL_DISCOVERY` 类型
- `scroll_discovery.py`: 从"预处理工具"升级为"发现型动作执行器"（保留现有 a11y 短路）
- VLM prompt: `has_scrollable_content_remaining` 字段
- `trajectory_composer.py`: 输出 scroll step 类型
- design/modules/traversal.md + state_graph.md + scroll_discovery.md（新建？）同步留痕

**优先级**: 在 D9（语义回填）和 D10（scroll 入 edge.action）之后做。D11 工程量最大，涉及 BFS 调度逻辑改动，需要先把更轻的修复落地观察一轮。

---

### D12: 页面功能合成（Capability Synthesis）作为独立 Phase 2 步骤 (2026-06-14)

**背景**: 用户对现有 `task_atom_extractor` 的产出不满意。复盘最新可信图（`result_setting_qwen_0603_noopfix`）的 Sound 节点，抽出的 26 条原子有约一半是脏的：

- `Toggle "toggle-button"` / `Adjust "slider" slider` —— shallow 控件丢弃了已有的 control_label（"System Volume"），description 退化成 tag 名，candidate_values 甚至是 `['slider']`
- 同一个 Input Device 下拉被抽成两条互相矛盾的原子（一条 executable=True navigation，一条 executable=False setting_option）
- 纯 label（Sound/Balance/Volume 分区小标题）被当成可点击原子
- 长 combo 值（`Analog Output - ES1371/...`）原样塞进描述，臃肿

**用户核心诉求**: 产出要"模拟人类探索的思路"——看到一个功能块，提炼出有名字的功能（"调节系统音量""打开音量超限增益"），标注参数（滑块=连续、开关=布尔、下拉=枚举），参数可以"采集到具体页面再确认"（不必采集前定死所有枚举值）。而且用户用 VLM 直接看截图能得到很好的、带详尽副作用解释的模块化拆解。

**验证过程**（离线探针，不碰 VM、复用遍历产物）:
- 方案2（页面级 VLM 功能合成）在 Sound/Accessibility/Search/Notifications 四种形态上验证：26→13、28→17、24→17、41→21，块分组准、参数类型全对、element_id 映射完整
- v2 加入「参数化归并 + rich explain」后：Notifications 21→4（"切换应用通知权限"一个参数化功能 slot=app_name 囊括18个app，element_map完整；免打扰/锁屏/恢复默认三个语义不同的没被错误并入）；Sound 仍13条（没过度归并），散文解释丰富度对标用户手写版

**用户指令**: "先做方向2吧，多拿几个形态跑" / "A吧"（选参数化归并）/ 担心"这部分修改影响图遍历吗" → 确认不影响后 "行，动手吧"

**结论**:

**1. 采用方案 X：capability 合成完全独立于遍历，作为 Phase 2 的独立步骤**
- 遍历阶段（`traversal.py` 的 `_maybe_generate_llm_unseen_candidates_report`）**一字不改**。该函数返回的 11 个值（vlm_skip_uids/nav_scores/discovered/has_modal…）深度参与 BFS 决策，碰它有遍历回归风险，明确不动。
- capability 合成读遍历已存好的产物（screenshot.png + elements + llm_unseen_candidates.json），遍历结束后独立调一次 VLM，产出 `page_capabilities.json`。
- 对遍历零影响（代码/行为/token 都不变）。代价是每节点多一次 VLM 调用，但发生在遍历之后、不阻塞遍历。
- 等成熟后若要省调用，再考虑合进遍历那次调用（方案 Y，需回归测试），当前不做。

**2. 正式 schema（PageCapabilities）**:
```
node_id, page_name
page_breakdown: str            # 给人看的模块化散文（rich，可写副作用/使用场景）
capabilities: [
  name: str                    # 动词短语
  param: {type, current?, values?, source?, slot?}
                               # type: continuous/boolean/enum/none
                               # enum 选项需点开才知 → source="discover_at_runtime"
                               # 参数化归并 → slot 填对象语义名
  elements: [id] | element_map: {对象名: [id...]}   # 接地层；参数化时用 element_map
  explain: str                 # 详细说明
]
```

**3. 参数化归并规则（方案 A）**:
- 结构完全相同、仅对象不同的重复功能 → 合并成一个带 slot 的参数化功能 + values + element_map
- 语义不同的功能绝不合并（防止 Sound 页"系统音量"和"系统提示音量"被并掉）
- 由 VLM 在 prompt 内直接完成（符合 D5：让 VLM 设计，不靠后处理启发式）

**4. 两层架构（呼应 D3）**:
- **功能层**（capability）：人类视角的"能做什么"，VLM 合成
- **接地层**（grounding）：element_id → 坐标/tag，回答"怎么执行"
- 功能通过 element_id/element_map 引用接地层，既语义清晰又可执行

**触及的模块**:
- 新建 `gui_rewalk/src/core/scenario/capability_synthesizer.py`（合成器）
- `task_atom_extractor.py`：优先消费 `page_capabilities.json`，无则 fallback 现逻辑
- `run_scenario_pipeline.py`：抽取前调用合成器
- design/modules 下新建 capability_synthesizer.md + 更新 task_atom_extractor.md 留痕

**不在本次**:
- 不动遍历（方案 Y 延后）
- 不做自然语言指令的"用户口吻"改写（那是再下一层，功能层只提供原材料）
- success_state / observables 暂不强加（PROJECT_GOAL 提到但本轮用户未强调，schema 预留扩展位）

---

### D13: 最短链指令生成 + 规模化采集落盘规范 (2026-06-14)

**背景**: capability 合成跑通后，用户要求"直接合成指令后执行，不需要先前的 TaskComposer/ScenarioGenerator 两条管道"，并问指令是否支持"空缺参数、实机采集时再填"。随后明确大规模采集的目录/标注规范。

**用户指令**: "我们不需要先前的路径了，直接合成指令后执行就好" / "我们现在的指令有没有空缺参数，等实机采集的时候再填的这种" / "叫 collections 吧，后面跟平台名/采集日期" / "图片一步保存一张就好" / "a11y树/按钮含义保存在遍历图中就好" / "通过图距离计算操作的合理性"

**结论**:

**1. 最短链指令生成器** `capability_instruction_gen.py`:
- 直接读 page_capabilities.json → LLM 组合指令，绕过旧两条管道（旧管道保留不动）
- 参数两类：编译期已知（enum 有 values）直接填值；运行时（`source=discover_at_runtime`）留 `<runtime>` 占位 + 记入 `runtime_slots`，实机打开页面看到真实选项再填（PROJECT_GOAL §3）
- 指令携带 capability_refs + element_map/elements 接地，可转 Scenario 执行
- `long_chain=True` 生成 4-6 个跨页功能串联的复杂指令（实测 19-21 步）
- `to_scenarios()` 转成 executor 认的 Scenario：runtime ref 标 exploration_needed=True

**2. 采集落盘规范** `collection_writer.py`，目录 `collections/<platform>/<date>/<app>/`:
- 一步一张决策帧（before），step_i 的 after = step_{i+1} 的 before，存 N 张决策帧 + 1 张 final（无损减半）
- a11y 树/按钮含义/capability 是**状态属性**存图里，轨迹每步只记 `arrived_node_id` 引用；仅当 off-graph（实机新页面，图里没有）才存当前帧 a11y 快照
- 批次级存 capability 快照（capabilities/）做溯源 + instructions.json + manifest.json（step_type 分布统计）

**3. 图距离判操作合理性**（PROJECT_GOAL §4）:
- 目标节点 = capability_ref 的 node_id（最后一个 ref = 最终子目标）
- 当前节点 = executor `_try_match_state` 匹配回的图节点
- `nx.shortest_path_length(G, curr, target)` 有向距离，每步算 d_before/d_after
- step_type 判据：delta<0=progress，>0=wrong_branch，revisit=backtrack，不可达=recovery，无节点变化=page_local（靠 reverse_step_completed 判），off_graph=未映射
- **图距离负责跨页导航合理性，页内参数操作靠 reverse_step_completed，二者互补**

**验证**: CAP001(鼠标主按钮→右键)实机采集跑通，step0=progress(dist 1→0)、step1=page_local(dist 0→0,completed)，落盘结构 + 标注全部正确。

**触及的模块**:
- 新建 `capability_instruction_gen.py`、`collection_writer.py`、`run_capability_collection.py`
- design/modules 下对应留痕

**不在本次**: step_type 的 exploration/evidence_check/impossible_stop 细分先留基础判据，复杂 recovery 轨迹的精细标注后续按真实采集数据迭代。

---

### D13.1: 图感知指令生成 + 关键图结构事实 (2026-06-14)

**背景**: 长链实机采集 CAP002 判 impossible。用户质疑"功能都来自图里真实页面，自由组合为何会 impossible"。排查发现：

**关键图结构事实（重要，后续都要用）**:
- 真正的根是 **`d4bfd9a817093f91`**（Settings 主页，out=24, in=1），从它出发 49 节点中 45-46 个可达。
- **`b4546bc95bc084c0` 不是主菜单**，是叶子（out=0, in=1），但 capability 合成给它起了 "切换系统设置分类" 这种误导名。早期误把它当主菜单 → "从主菜单 0/49 可达"的假象。
- 仅 3 个节点从根不可达（`80017c7c`/`76a72251`/`2f9bc0bd`，疑似搜索/动态实例页）。

**CAP002 impossible 三层原因**:
1. 不是图不连通——夜灯页在图里、可达，组合合法。
2. 真卡点在**实机执行层**：到显示页要切 Night Light 标签页，那帧 a11y/OCR 没捕获标签控件 → 判 impossible（GUI agent 执行层常见：标签/自定义 widget a11y 不可见）。
3. pipeline 缺口：生成器没用图可达性约束，capability 自由组合不保证连通。

**轨迹质量验证调研**（GUI-ReWalk 2509.15738 / OS-Genesis ACL2025 / NaturalGAIA）: LLM 过滤+打分、Trajectory Reward Model、稀疏成功奖励（到达目标状态）、终端 benchmark+人工评估。我们独有优势：可信状态图 → 图距离做客观每步 progress 验证。

**结论 — 图感知指令生成**（`capability_instruction_gen.py`）:
1. 生成器接 `graph` 参数，`_init_graph()` 自动识别根（max out-degree）+ 算可达集
2. `load_capabilities()` 过滤不可达节点功能（226→203）
3. 验证：图感知生成 4 条长链，62 个功能引用 0 不可达，相邻跳转通过 root 全连通
4. 待改进：`b4546bc9` 类语义错误叶子（可达，过滤不掉）需"噪声节点"识别；实机标签控件 a11y 不可见需 OCR fallback / hover 触发

**触及模块**: `capability_instruction_gen.py`、`run_capability_collection.py`

---

## D14：发现阶段不操作输入框（安全护栏）

日期：2026-06-14

**用户指令**：遍历的目标是"只发现功能页面，不实现功能"。碰到非搜索的
输入框（重命名、表单等），**完全不碰**——既不输入也不点击，只标记"已发现"。

**背景（真实事故）**：Android Settings 遍历进入"设备名称"页后，遍历**真的
往重命名输入框里输入了文本**（`sdk_gphone64_x86_64` → `...xhello86_64`），
执行了修改性操作，违反上述原则。

**根因**：`_build_action`（traversal.py）里 `if element.get("is_input_field"):`
是一条**短路**——只要 a11y 提取阶段按 `editable` 属性标了 `is_input_field`，
就**无条件**生成 `[CLICK, TYPE]` 复合动作，**绕过了**下方的 VLM
`interaction_kind` 判断和 skip gate。普通元素都听 VLM（click/hover/right_click/
no_op），唯独输入框走短路、VLM 全程没参与。

**决策（用户拍板"听 VLM 判断" + "完全不碰"）**：输入框纳入授权制。只有
VLM 明确授权才输入，否则返回 `None`（调用方标记已发现并跳过，连点击都不做）：
- **搜索探针**（`_is_search_probe_element`：input + is_search_probe_candidate +
  query_candidates）→ 保留 Type（受控查询，用于*发现*更多页面，由
  `_execute_search_probe_action` 专门路径执行）
- **VLM 显式给了 `vlm_input_text`** → 听 VLM，输入
- **其余**（重命名/表单，VLM 未授权）→ 返回 `None`，完全不碰

**验证（离线，用 `result_android_probe_20260614` 存档）**：4 个真实输入框
（含被改名的设备名框）的 VLM 授权字段全空 → 新逻辑全部判定 `None（不碰）`；
旧逻辑则全部会 Type（执行改名）。Settings 搜索栏是 `list-item` 而非 `entry`
（`is_input_field=False`），不受影响，照常导航进搜索页。

**触及的模块**：`gui_rewalk/src/core/graph/traversal.py` 的 `_build_action`。
调用方（~1402）本就处理 `action is None`（标记 visited + mark_explored +
continue），无需改动。

---

## D15：移动端物理滚动发现（屏外元素覆盖）

日期：2026-06-14

**背景**：完整遍历（result_android_full2）80 个动作里 SCROLL=0，从不滚动。
Settings 主页只发现 7 个元素（第一屏），屏外的"系统/安全/位置/存储/关于手机"
等永远进不了 a11y 树，导致大量功能页未被探索（66 状态里 12 个 a11y 叶子页
0 children、209 元素只探了 72 个）。

**根因（四处叠加，真机 dump 逐一确证）**：
1. **总开关失效**：`_has_scrollbar(elements)` 在已过滤的*可交互*元素里找 tag
   含 "scroll"。但 Android 的 ScrollView/RecyclerView 是**非交互容器**，被
   `filter_nodes_for_app` 过滤掉，不在 elements 里 → 永远 False，物理滚动逻辑
   从不触发。（转换后 XML 里确有 2 个 `scroll-pane scrollable="true"`，只是
   没进 elements 列表。）
2. **a11y 捷径无效**：`include_offscreen=True` 假设 a11y 树含屏外元素，但
   uiautomator dump **只导出当前视口**，屏外行根本不在树里。
3. **物理滚动是 no-op**：`_scroll` 只认 `dy/dx`，scroll_discovery 发的
   `direction/amount` 进来后 dy=dx=0 → 直接 return，swipe 不执行。
4. （`_scroll_to_top` 用桌面 Ctrl+Home，Android 无映射——本次用反向 swipe 回顶。）

**修复（三处代码）**：
- `android_controller._scroll`：新增 `direction`("up/down/left/right") +
  `amount` 解析，翻译成 finger swipe（露出下方内容 = 手指上滑）；保留原
  `dy/dx` 路径。
- `traversal._register_state`：滚动总开关对 Android 改为直接查
  `a11y_xml` 是否含 `scrollable="true"`（绕过被过滤的容器问题）。
- `traversal._android_scroll_aggregate_elements`（新增）：Android 走物理滚动
  聚合——下滑→重新 dump→按 tag/name/text 去重合并→连续无新增或达 8 次上限
  停止→反向 swipe 回顶（保证注册帧坐标与初始一致）。桌面端仍走 a11y 捷径。

**真机验证**：Settings 主页 **7 → 21 元素（4 次 swipe）**，屏外功能项被滚出
并发现。SCROLL 动作正式进入遍历。

**与既有修复正交**：不影响 D14 输入框护栏（滚动是发现，不操作）、不影响
命名修复。回顶用反向 swipe 而非 hard reset，避免打断 backtrack。

---

## D16：结构化元素身份（global_uid 去坐标化）—— 滚动导致同页分裂的根因

日期：2026-06-15
分支：`feat/aliyun-provider`
状态：**根因已用真实数据证实，方案已验证，代码改动待落地（先移动端）**

**背景**：整夜那轮（`result_android_overnight_20260615`）Android Settings 主页
出现"只探一个"。复盘图发现主页被注册成 **3 个互不相连的根节点**
（in 度全为 0）：`4ea30233`(8元素,out=1)、`a8a82dd7`(21元素,out=7)、
`aa5854c6`(网络偏好子页被误当根)。`a8a82dd7` 才是滚动聚合后被充分探索的
主页（D15 的 7→21 生效），`4ea30233` 是滚动前的孤立快照，点了 1 个就转移、
再没回来 —— 这就是"主页只探一个"的来源。**不是漏探（内部入口在 21 元素版
全覆盖），是同一个主页分裂成了多个 state。**

**根因（代码 + 数据双重证实）**：
`compute_global_uid`（exploration_memory.py:53）把**身份**和**屏幕坐标**焊死：
- 有 name 的元素：`raw = app_name|role|identity|z{zone}`，zone 是 `_compute_coarse_zone`
  算的 **3×3 屏幕网格行列**。
- `_register_state`（traversal.py:3731-3781）虽然用滚动前的 `id_elements`
  冻结骨架算签名（注释明说是为了"防止主页 hash 成两个 id"），但 zone 含
  纵向行分量 → 当顶部插入 search bar / Google 把整列表下推时，**同一行跨过
  网格行边界 → uid 漂移 → 骨架 hash 变 → 分裂**。

**真实数据（4ea30233 vs a8a82dd7 同名行 uid 对比）**：

| 行 | 坐标 uid(8元素) | 坐标 uid(21元素) | 结构 sig(两态) |
|---|---|---|---|
| 网络和互联网 | a70b0d9d | 47ebe079 ❌变 | 1ff40721 = 1ff40721 ✅ |
| 应用 | c8ab84b6 | cf84e421 ❌变 | e049d8c2 = e049d8c2 ✅ |
| 已连接的设备 | bc21f505 | bc21f505 | 0fa44f26 ✅ |
| 通知 | 870c56ee | 870c56ee | 760d7830 ✅ |

**关键纠正：这不是移动端专属问题，桌面端同样中招。**
最初以为桌面端没事（GNOME Settings 存档 1427 元素 0 撞 uid）——那是因为
GNOME Settings 用分页/侧边栏导航、**几乎不滚动**。换成真正会滚动的桌面应用
（VS Code：Extensions / Keybindings / 编辑器都是长滚动列表），
`tools/probe_desktop_split.py` 实测 **27 节点里 34 对疑似同页分裂**，
其中 `258f89a0` vs `cc03107a` 元素名集合 **jaccard=0.99**（几乎完全相同却是
两个 state id）。**坐标身份 + 滚动 = 同页分裂，是桌面/移动通病。**

**验证脚本（全部 read-only，存 `tools/`）**：
- `probe_structural_identity.py`：证实"容器链 + name"结构 sig 对滚动免疫
- `probe_structural_identity_v2.py`：同名同容器撞 sig 实测 7 组（T-Mobile×2、
  Google Play 商店×2、settingslib main switch×2 等）→ 纯 `容器+name` 会撞
- `probe_desktop_split.py`：桌面端 VS Code 34 对分裂、jaccard 0.99
- index 方案**被证伪**：给 sig 加"容器内序号"后，滚动顶部插入元素使全体序号
  整体 +1（网络 i0→i1、应用 i2→i3）→ indexed-sig 全变，index 引入了和坐标
  一样的滚动漂移。**不能用绝对 index。**

**两端结构锚不同（实测）**：

| | Android(uiautomator) | 桌面(GTK / VS Code) |
|---|---|---|
| resource-id | **有**（com.android.settings:id/...） | **无（全 0）** |
| 可用锚 | resource-id 容器链 | **命名容器 tag+name**（list=Extensions、tool-bar、page-tab-list） |
| 实测分裂 | 主页 8/21 三根 | 34 对，jaccard≤0.99 |

**方案（先不动手，已与用户确认"先改移动端，桌面之后再说"）**：
1. **桌面端维持现状不动**（GNOME Settings 零问题；VS Code 虽有分裂但锚不同、
   需单独验证 fallback 锚的滚动稳定性）—— 列为待解决，见
   `design/modules/open_issue_desktop_scroll_identity.md`。
2. **移动端**：`compute_global_uid` 对**可滚动容器内**的命名元素改用
   **结构身份**：`app_name|role|容器resource-id链[-2:]|name`，去掉 zone 纵向
   分量 → 对任意方向滚动免疫（不只竖滑，横滑/缩放同样无关，因为根本不引用坐标）。
3. **同名兜底**：仅当结构 sig 在**同一帧内**撞车（实测那 7 组同名控件，且都不在
   主滚动列表）时，才回退坐标 zone 做二次区分 —— 滚动稳定的行永不碰坐标，
   真同名靠坐标分开。**分层：先结构身份，撞车才加坐标。**

**数据管线缺口（落地前必处理）**：序列化后的元素（elements.json）**不带
resource-id、不带容器链** —— `filter_nodes_for_app` 算了 `actionable_ancestor_*`
但没存容器 resource-id 链，UIElement 也无此字段。需在 `filter_nodes_for_app`
新增"容器 resource-id 链"提取并挂到 UIElement，`compute_global_uid` 才拿得到。

**触及模块（落地时）**：
- `app_filter.py`：UIElement 加 `container_chain` 字段；`filter_nodes_for_app`
  提取祖先 resource-id 链（Android）/ 命名容器 tag+name（桌面，延后）
- `exploration_memory.py`：`compute_global_uid` 加结构身份分支 + 同名坐标兜底
- `traversal.py`：`_register_state` 确认 id_elements 用新 uid
- design/modules/exploration_memory.md（或新建）同步留痕

**blast radius 警告（沿用 fix_20260614 顾虑）**：改 uid 会让历史 run 的
explored 记录全失配。分流到"仅移动端 + 仅可滚动容器内"把影响面压到最小，
且移动端遍历尚在早期（整夜那轮即验证轮），历史包袱小。

**不在本次**：桌面端结构身份（命名容器锚）、D11 发现型 SCROLL 建 macro-state
（需先有稳定 uid 才能做收敛，是 D16 的下游）。

---

## D17：发现阶段关闭搜索框文字探索（D14 延伸）

日期：2026-06-15
分支：`feat/aliyun-provider`

**背景**：D16 服务器验证遍历（result_android_d16_server，50 states/51 edges）
跑通后，用图数据复盘主页 `b11052d6`：18 个导航元素全部 `visited=T`，但**只有
5 条出边**（Search/Network/Connected devices/Apps/Notifications），其余 13 个
分支（Battery/Storage/Security/Privacy/Location/...）没探到。

**用数据排除了"搜索框吃光预算"的猜测**：各分支子树大小相当
（Search=9、Network=11、Connected=11、Apps=11、Notifications=7），搜索子树
甚至不是最大的。**主页只探 5/18 的真因是深度优先吃光 50 states 预算**——5 条
分支各自深探到底就撑满上限，剩 13 个分支没轮到（被收尾逻辑标 visited）。

**两件独立的事，分别处理**：

**1. 主页广度未覆盖（调度问题，本次不改代码）**：
- 真因 = `_try_direct_continue` 就近深探使 BFS 退化偏 DFS + 50 states 太小
  （Settings 17 分支 × 每分支 ~10 节点 ≈ 需 150-170 states）
- 解法是调大 `max_graph_states` 或给"根的直接子项"更高 BFS 优先级
- **不是 bug，是预算/调度策略**，按原框架继续遍历，下一轮调大上限验证

**2. 搜索框不再输入文字（本次改动，用户拍板）**：
- **用户指令**："搜索框我还是原先的意见：不要输入文字试探索了"
- 理由：搜索结果页是 query 动态生成的，不是 app 固有功能页面；采集进图既
  偏离"发现固有功能页"目标，又引入 query 相关噪声（那 9 个搜索子树节点是
  "display" 搜出来的）。这是 D14"只发现功能页面，不实现功能"原则的延伸——
  把"不碰非搜索输入框"扩展到"也不往搜索框打字"。
- **改动（traversal.py，最小可逆）**：
  - 新增模块级开关 `SEARCH_PROBE_ENABLED = False`
  - `_is_search_probe_element`：开关关时恒返回 False → 搜索框落入 D14 输入框
    护栏的"discover-only, not operated"分支（发现+标 visited，不点不输入）
  - `_build_action` 护栏：搜索框候选（is_search_probe_candidate）即使 VLM 给了
    `vlm_input_text` 也不输入；**非搜索输入框的 VLM 授权输入路径（D14 合法）
    保持不变**
- **离线验证**：搜索框（探针候选 / 带 vlm_input_text）→ 均判 None（不碰）；
  非搜索授权输入框 → 仍 TYPE（D14 未破坏）；普通无授权输入 → None。四种全对。

**触及模块**：`gui_rewalk/src/core/graph/traversal.py`
（`SEARCH_PROBE_ENABLED`、`_is_search_probe_element`、`_build_action` 护栏）。

**遗留（独立待办）**：主页广度覆盖（调大 states 上限 / BFS 根子项优先级），
以及 50-states 上限时残留未探元素被标 visited 是否污染 visited 语义（待查）。

---

## D18：滚动发现不确定性 = 覆盖不全 + state_id 不稳 + 孤儿节点的共同根因（待修，新开对话解决）

日期：2026-06-15
状态：**根因已用真实数据完整定位，方案未实现，下个对话专门解决**

**怎么查到的**：D16/D17 落地后，在 js1 服务器跑大预算遍历验证（result_android_d17_bigbudget，先 150 states→resume 到 1000/3000）。从"主页只探一个"一路复盘到最深根因。

**实验结论（逐条数据支撑）**：

1. **大预算无效**：上限给到 3000 actions，实际只跑 184 actions 就 `Exploration finished`（BFS 队列空了，非预算耗尽）。**排除了"预算不足"假说**——主页广度差不是预算造成的。

2. **主页广度仍差**：最终 117 节点的大图里，主页 `b11052d6` 还是只有 8 条出边（Search/Network/Connected/Apps/Notifications/Battery/Storage/Sound），**System/About/Tips/Wallpaper/Accessibility/Security/Privacy/Location/Passwords/Digital Wellbeing/Google 这 13 个分支从主页一个都没探出**。它们被标 visited 却从未产生 Step（"假性探完"，进不了 BFS 队列）。

3. **孤儿节点**：最终图 6 个根（in=0），13 个节点不可达。5 个孤儿全是 resume 后产生、且都带 "Navigate up"（子页）。

4. **孤儿根因（代码+日志双重定位）**：
   - 日志链：点到外部应用入口（Google→nexuslauncher 等）→ BACK 退出 app → `Hard reset mismatch: expected=c2ad6d49, got=93273a2c` → backtrack 判失败 → `_resync_current_state` → `New state 93273a2c (孤儿)`
   - 代码：`_resync_current_state`（traversal.py:3080）调 `_register_state` 时传 **`action_path=[]`** 且**不写任何边**——resync 是"迷路后重新定位"，无源状态概念，故注册的节点天然零入边 = 孤儿。孤儿还会成为 current 继续探出子树 → 整片不可达。

5. **最深根因——滚动发现不确定性（核心病灶）**：
   - Wi-Fi 页在图里有**两个节点**：`c2ad6d49`（10 元素，正常入边）和 `93273a2c`（6 元素，孤儿）。
   - 两者的 Wi-Fi/Network preferences/Saved networks/Non-carrier 4 个元素 **global_uid 逐字节相同**（D16 元素身份判断正确，确属同一页）。
   - 但 **state_id 不同**（`compute_a11y_state_id` 基于全元素集合，10≠6）→ 没合并。
   - 元素数为何 10 vs 6？**滚动聚合不确定**（`_android_scroll_aggregate_elements` 每次滑动距离/dump 时机有差异，停在不同元素数）——D15/D16 已知此不确定性。
   - **因果闭环**：滚动不确定 → 同页两次元素集不同 → state_id 不稳 → ①同页未合并 ②resync 时算不出"已存在的页"故抢注成孤儿 ③主页 18 vs 21 元素两次跑覆盖不同（漏 System/About 真功能页）。

**核心洞察**：**滚动发现不确定性是一个比 D16 更底层的病灶**。D16 解决了"坐标导致 uid 漂移"，并用"主页签名只取首屏骨架"绕过了它对主页 id 的影响；但**子页 state_id 用全元素集，仍受滚动不确定性之害** → 覆盖不全 + state_id 不稳 + 孤儿，三个表象同源。

**修法方向（下个对话设计，均未实现）**：
1. **滚动发现确定化**（治本）：要么"滚到底再算 state_id"（保证元素集完整稳定），要么 **state_id 也只取稳定骨架/元素 uid 集合的稳定子集**而非全集 + 当前 viewport。后者风险低，能让同页两次算出相同 state_id。
2. **resync 补边**（治标，低风险）：`_resync_current_state` 注册节点后，从"resync 前的 current_state"补一条 `edge_type=recovery` 边，避免纯孤儿。需把前状态传进函数。
3. **主页广度 / visited 误标**（独立）：13 个主页元素标 visited 却无 Step，需查 visited 标记路径（是不是上限/收尾时误标），以及 BFS 根子项优先级。
4. **上游减少外部应用入口**（触发源）：更严格 foreign-app 预过滤，点击前跳过会跳出 app 的入口——但碰 backtrack/foreign 敏感区，慎改。

**已确认无关 / 已排除**：
- 不是预算问题（184/3000 就停）
- 不是 D16 的问题（D16 元素身份判断正确，两个 Wi-Fi 页元素 uid 相同证明这点）
- 不是 resume 重建丢边（孤儿是 resume 后正常探索时 resync 产生的，时间戳证实）
- 不是搜索框（D17 已关；各分支子树大小相当，搜索非元凶）

**触及模块（下次）**：`traversal.py`（`_register_state` 的 state_id 计算 / `_android_scroll_aggregate_elements` / `_resync_current_state`）、`state_graph.py`（`compute_a11y_state_id`）。属高风险区（动 state 签名 + backtrack/resync），**必须先复现再改、小步验证**。

---

### D18 复现阶段结论（2026-06-16，小克）

**已复现**（脚本 `tools/repro_d18_state_id.py`，read-only）：
- `compute_a11y_state_id` 复算存档节点 c2ad6d49 = 存储值，逐字节匹配 → 算法可复现。
- 同页 10 元素 vs 模拟 6 元素子集 → 两个不同 state_id（不合并）。骨架子集 → 相同 id。

**诊断修正（重要，与原 D18 方向1不同）**：
1. **"滚动发现元素不进哈希"早已实现**：`_register_state` traversal.py:3751 `id_elements = list(elements)` 在滚动聚合**之前**快照，3792 行 state_id 用的就是滚动前首屏集。D16 落地时已加此防线。
2. **真病根 = 首屏 a11y dump 本身就抖动**：不是滚动聚合步骤。uiautomator 每次 dump 只给当前 viewport，BACK 返回/dump 时机让同一页首屏停在不同滚动位 → 首屏元素集本身 6 vs 10。现有防线挡不住。

**真实样本（脚本 `tools/probe_d18_scroll_split.py`）**：本地 12 个 android 存档扫出 **23 对**"同页不同元素数"（global_uid 高重合、state_id 不同）。最强样本 App 列表页 `038fee21`(26els) vs `94c6caffad68`(25els)，23 共享，差异落在滚动容器 `main_content>apps_list` + `pinned_header`。

**方案探索（脚本 `tools/validate_d18_fix.py`，三个候选全部在真实样本上验证）**：
- 候选A「滚动容器内容计数桶模糊化」→ **0/5 合并失败**。
- 候选B「容器存在性集合（不计数）」→ **0/5 合并失败**。
- 失败根因：**容器层级的"出现与否"本身也随滚动抖动**（A 没 dump 到 `pinned_header` 容器，B 有）。**没有"从单视图可算 + 滚动稳定"的元素级骨架特征**——因为签名的输入（单次 dump 元素集）本身不确定。
- 子集分析：15 对里 **9 对是纯子集关系，6 对非子集**（各有独占项，如 filter spinner）。"取并集做规范页"对子集可行、对非子集不行。

**结论**：原 D18 修法方向1后半句"state_id 只取稳定骨架"**被数据证伪**——无稳定骨架可取。可行方向收窄为：
- **方向1前半句「滚到底再算 state_id」**（治本，让首屏元素集完整且稳定后再哈希；但要解决"滚到底"的判定与回滚定位）。
- **方向2「resync 补 recovery 边」**（治标低风险，消除孤儿，不解决合并）。
- **新方向：跨访问 uid 并集合并**（在 add_state 时，若新节点 uid 集与已有节点高 jaccard 则 merge 到已有 id；对 9/15 子集情形有效，对非子集需阈值合并）。
属高风险区，下一步应由用户在「滚到底」vs「resync补边」vs「uid并集合并」间拍板再实现。

---

### D18 落地（2026-06-16，小克）——用户选定「滚到底再算 state_id」（治本）

**核心思路**：原方向1后半句"取稳定骨架"已被证伪（无稳定骨架可取）。改走前半句——既然首屏 dump 抖动是病根，就让滚动聚合**确定性地滚到底**，再用**聚合后的完整集**算 state_id。完整集稳定 → 同页每次访问算出相同 id。D16 当初用首屏快照正是因为聚合不稳，现在聚合稳了，完整集反而成了稳定的那个。

**改动（commit `92e4b82` + `6d8e663`，均在 `traversal.py`）**：
1. **聚合确定性收敛** `_android_scroll_aggregate_elements`：终止条件从"第一次 added==0 就停"改为"连续 `_SCROLL_NO_NEW_PATIENCE`(=2) 次无新增才停"，吸收单次 dump 抖动（某次 swipe 漏行、下次又出现 → 不再提前停丢尾行，正是 26-vs-25 分裂的根因）。
2. **id 用聚合集** `_register_state`：新增 `used_android_aggregate` 标志，Android 物理滚动路径用聚合后的完整 `elements` 算 id；桌面 `include_offscreen` 路径**不变**（仍用 D16 首屏快照 `id_elements`）。改动面仅限 Android 滚动页，可回退。

**中途修掉一个自己引入的 bug**：第一版（92e4b82）加了"两次相同 viewport=到底"的提前停，**单元测试当场抓到**它与抖动撞车——抖动导致 viewport 重复时被误判到底、反而漏尾行（jitter case 只聚合到 ABCD，漏 EF）。6d8e663 改为**纯 patience 终止**（去掉 viewport-identity 判断）。

**验证**：
- `tools/test_d18_aggregation.py`（无需 key/模拟器，本地+服务器均 PASS）：clean / jitter / true-bottom 三 case，jitter==clean 证明确定性收敛，true-bottom 证明正常终止。
- `tools/repro_d18_state_id.py`：c2ad6d49 逐字节复算成功。
- 离线逻辑：8/8 子集分裂对在"聚合到底"假设下收敛到同一 id。
- **真机遍历**（1000 states/2000 actions，result_android_d18_verify）：主页一进来 `9 -> 21 elements (4 swipes)` 直接收敛到 **21 元素完整集**（含 System/About/Tips，即 MEMORY 记的"21 那次多出的真功能页"），主页 state `12a60ce3` 一次到位。**结果待跑完用 probe 脚本确认分裂对清零**。

**已知限制**：连续两次抖动空 dump 与真到底在 patience=2 下不可区分（固有权衡）。单次抖动（最常见）已吸收；如发现仍漏尾行可调大 `_SCROLL_NO_NEW_PATIENCE`。

**未做（留给后续）**：方向2「resync 补 recovery 边」消除孤儿（治标，本次未碰 backtrack/resync）；非子集分裂（filter spinner 这类 pinned_header 抖动）若聚合到底后仍存在，需再看真机数据。

---

## D19：执行回路分层状态匹配（实机画面 ↔ 图节点）(2026-06-16)

**背景**：capability→指令→采集链路打通后，采集质量受限于一个地基问题——**实机当前画面匹配不上遍历图节点**。读代码确认：执行时图匹配只用 a11y skeleton 精确 hash（`compute_a11y_state_id`），要求当前页面元素 `(tag,name,text)` 排序后 hash 与图节点完全相等。两处都用它：`_a11y_step`（取图上下文做决策）和 `_try_match_state`（采集后记路径）。精确 hash 极脆弱，实机与遍历差一个元素 hash 就变，匹配失败 → 图语义（page_summary/已知功能/导航控件）全丢，agent 盲看截图决策。

**用户指令**："首先要进行图匹配，如何让实机的图片和遍历图中的图片对应起来，从而利用本地图的语义信息" / "先只做匹配，不做导航" / "试着实现，实机采集截图看能否和虚拟机中的对上"。

**方案 — `StateGraph.match_live_state(elements, screenshot_bytes)` 三层回退**：
1. **精确 a11y hash**：`compute_a11y_state_id` 命中图节点 → 返回（置信度 exact）。
2. **内容元素 Jaccard**：排除导航 chrome 后，按 `(tag,name)` 集合重合度匹配（置信度 jaccard）。
3. **视觉指纹近邻**：`compare_visual_fingerprints` pHash/dHash/aHash 加权，超阈值返回（置信度 visual）。
返回 `(node_id, confidence)`，全失败才是 none（真 off-graph）。

**关键修正 — 排除导航 chrome**：GNOME 设置页共享整个左侧导航栏，原始 Jaccard 让 861 对节点里 398 对（46%）可混淆（最极端一对 J=1.00）。`_nav_chrome_pairs()` 识别出现在 ≥30% 节点的元素（27 个，即左栏导航），算 Jaccard 时排除 → 混淆对降到 13（−97%）。复用了 task_atom_extractor 的 >30% 导航识别思路。

**实测验证**：
- 离线自匹配：内容元素能唯一区分 31/36 节点（86%）；剩余 5 个是结构等价页（任何方法难分）。
- 模拟漂移（删25%元素+噪声）：精确 hash 0/42 全失效（印证实机情况），内容 Jaccard 救回多数。
- **实机主页**（startup_reset_app 重置后）：精确 hash 直接命中 d4bfd9a8（exact），内容 Jaccard=0.75（远超阈值 0.5）。
- 重要发现：**应用重置（startup_reset_app）工作正常**，干净重置后实机 a11y 与遍历一致、精确可命中。之前"实机 0/5 匹配"是验证脚本用固定坐标点歪导航、停在过渡页所致，非匹配算法问题。CAP002/003 接地丢失是执行中途误关窗口/点歪导致状态漂移——而 Jaccard+视觉兜底正是为这种漂移设计的恢复手段。

**接入**：`scenario_executor.py` 的 `_a11y_step`（决策取图上下文）和 `_try_match_state`（记录路径）都改用 `match_live_state`；visual 置信度匹配会 log。`compute_a11y_state_id` 需 UIElement（有 `.is_anchor`），图节点存的是 dict——精确层只对实机 live elements（UIElement）算 hash 查图，不对图节点 dict 重算，规避形态不一致。

**触及模块**：`gui_rewalk/src/core/graph/state_graph.py`（`match_live_state` + `_nav_chrome_pairs`）、`gui_rewalk/src/core/scenario/scenario_executor.py`（两处匹配接入）。

**阈值**：visual_min_score=0.82，jaccard_min=0.5，nav chrome 阈值 30%。

**未做（留给后续）**：图引导导航（用 shortest_path 把下一跳导航元素注入 prompt）——用户明确本次只做匹配地基，导航等匹配验证可靠后单独开。agent 误关应用窗口的修复、VM snapshot 回滚另议。

---

### D19：D18 解锁离屏分支后暴露的连带问题——离屏元素点击前未先滚动（待修，2026-06-16，小克）

**怎么发现的**：D18 修复后跑 result_android_d18_verify 真机遍历，主页 `12a60ce3` 稳定收敛 21 元素完整集，**MEMORY 记录的"以前从主页一个都没探出的 13 个真功能分支"（Passwords & accounts / Digital Wellbeing / Google / About emulated device / Tips & support 等）终于进入 BFS 队列**——这证明 D18 state_id 修复奏效（主页不再分裂、离屏分支可入队）。

**但这些分支探索失败**，日志：
```
Coord refresh: no match for list-item 'Passwords & accounts' in fresh a11y tree
Coord refresh still failed after hard reset ... (2/2)
Coord refresh failure limit reached ... marking stale element explored
```
此刻主页只 dump 出 6 元素（`Total elements: 6`），注册时是 21——这些项**在当前首屏 viewport 不可见**（在列表下方，要滚动才出现）。

**根因（代码定位）**：`traversal.py` 主循环里 `_refresh_element_coords`（line 1281）在 `_ensure_element_visible_for_click`（line 1378）**之前**执行。对靠滚动才可见的下方元素：进页面首屏 a11y 树没有它们 → 坐标刷新找不到 → 触发 hard reset → 仍找不到 → 标记 explored 放弃。**那个本来会滚动到可见的 visibility 函数根本没机会跑**。

`_ensure_element_visible_for_click`（line 10137）本身有完整能力：用 element 注册时的 bbox（滚到底时记录的坐标）算滚动方向、滚到目标进 viewport、滚后再刷新坐标。问题纯粹是**调用顺序反了**。

**修法方向（未实现，属 coord-refresh/hard-reset 敏感区，先复现再改）**：
- 对"首屏坐标刷新失败"的元素，在判失败、hard reset 之前，先尝试 `_ensure_element_visible_for_click`（用注册 bbox 滚动到可见），滚到后再刷新坐标。
- 或：坐标刷新失败时，若 element 有有效注册 bbox 且页面可滚动，优先走 visibility-scroll 路径而非直接 hard reset。
- 风险点：不能让"滚动找元素"和 backtrack/hard-reset/resync 互相打架；需保证滚动后回得到原状态。

**与 D18 的关系**：独立问题，但被 D18 解锁。D18 让离屏分支可入队（state_id 稳定），D19 让离屏分支可点击（滚到可见再点）。两者都解决，主页 13 个真功能分支才能真正被探索。

---

### D20：滚动聚合改双向（先上到顶再下到底）——D18 的另一半（已落地，2026-06-16，小克）

**用户提问**：「我们滚动是只向下滚动发现元素还是也会向上滚动？假如说初状态在中间，可能滚动采集到的不全」

**确认是真 bug**（代码 + 测试双重）：
- `_android_scroll_aggregate_elements` 原本**只向下滚**（循环里只有 `direction:"down"`）；结束后的向上滚仅为**复位**（不采集）。
- `mobile_ops.py` 里**没有任何"进页面复位滚动位置到顶部"的机制**——BACK 返回某页时停在上次离开的位置。
- 因果：若初始 viewport 停在列表中间 → 向下只采到中间到底部 → **初始位置以上的行永久漏采**，且聚合集**依赖进入位置**（从 index 3 进 vs index 5 进 → 采集集不同）→ 又一个 state_id 不稳定源。**这是 D18 没堵死的另一半**（D18 解决了向下到底的确定性，没管"顶部在哪"）。
- 单元测试复现：A..H 从 index 3 进只得 D-H、从 index 5 进只得 F-H，两次不一致。

**修法（同一函数内，已落地 commit f4afac0）**：
1. **向上 sweep 先行**：进函数先向上滚到顶（边滚边采，jitter 容忍同样用 `_SCROLL_NO_NEW_PATIENCE`），再走原向下 sweep。无论初始在哪都覆盖整列。
2. **向下终止信号改为"viewport 连续不变"**：双向后，向下 sweep 初期会重走向上时已采的行（`added==0` 但远未到底），旧的 added-based 终止会**提前退出**。改用"viewport 连续 `patience` 次不变"= 真到底；单次 jitter 重复被 patience 吸收。（注：这推翻了 D18 当时"identity 检测与 jitter 撞车故弃用"的结论——区别在于现在用 patience 包裹 viewport-unchanged，单次抖动不再误判，连续不变才停。）
3. **复位到顶部**（确定帧），不是进入位置。离屏行点击时由 `_ensure_element_visible_for_click` 滚动重定位（与 D19 衔接）。

**验证**：`tools/test_d18_aggregation.py` 新增 mid-start case：A..H 从 index 3 / index 5 进都得完整集且 **start-offset 不变**；clean/jitter/true-bottom 无回归。真机待这轮遍历后看日志 `%d up + %d down swipes`。

**与 D18/D19 的关系**：D18 让向下到底确定收敛；D20 补全"向上到顶"，使聚合集与进入位置无关（彻底消除滚动位置引起的 state_id 不稳）；D19（离屏点击需先滚）仍待修。三者合起来才让滚动页的身份与覆盖都稳。

### D19 补充（2026-06-16，实机验证后）

实机手动测试发现两个真问题并修复：

**1. 子集覆盖判据**：实机窗口未最大化/未滚到底时，a11y 元素是图节点的子集（如 Notifications 实机8元素 ⊂ 图17元素，Jaccard=0.47 漏匹配但覆盖率=1.0）。Layer 2 改为 `max(jaccard, coverage)`，coverage=交集/实机内容数（要求交集≥3）。子集召回测试 18/22。

**2. 窗口最大化是右侧内容进 a11y 的前提（关键根因）**：
- 实机复现确认：GTK 设置页**右侧内容区（Hot Corner/Active Screen/Workspace 等）只在窗口最大化时才上报进 a11y**。小窗口下原始 a11y XML 里完全没有这些词（24万字符全文搜不到），与等待时长无关（0s 和 8s 一样）。
- 对照：遍历时 `startup_reset_app` 最大化 → a11y 有右侧内容；手动小窗 → 没有；脚本 reset 最大化 → 0秒就有。
- 影响：小窗口下排除导航 chrome 后内容元素=0，Jaccard/coverage 层无米下锅，所有设置页 a11y 看起来都只剩左栏导航、无法区分。
- 正式采集走 `startup_reset_app`（已最大化）本身没问题（CAP001 精确命中主页为证）；问题出在 agent 执行中途误关/最小化窗口（CAP002 接地序列 [1,0,0,0,0,0]）。
- **修复**：`_a11y_step` 加窗口自愈——元素数 <5 时调 `_maximize_app_window` 重新聚焦最大化并重抓一次，恢复后用新 a11y+截图。针对 CAP002 类窗口崩溃自愈。

**接地抖动 vs 窗口崩溃区分**（260614d 数据）：CAP001/003/004 接地序列含孤立 0 但会恢复（a11y 单步偶发抖动，非窗口问题）；只有 CAP002 全程 0 不恢复（窗口性崩溃，自愈针对此类）。

---

### D18 真机验证结果 + D20 重跑（2026-06-16，小克）

**D18 单向遍历结果**（result_android_d18_verify，113 节点 / 124 边，189 actions 自然结束，代码 6d8e663 不含 D20）：
- probe 脚本原默认全扫 `result_android*/` → 把服务器旧 d16/d17 存档混入，误报 34 对分裂。**已修**：`probe_d18_scroll_split.py` 接受单图/run 路径参数（commit 1f9df8d6），只扫指定图。
- **只扫本轮**：8 对 jaccard≥0.5，逐对人工判断后：
  - **3 对真分裂**：App info 长页（707d67 9els vs c4bd79 14els shared=8；78308b 16els vs c4bd79 shared=10，差异 = Force stop / Open / Disable / Alarms & reminders 等滚动才出现的权限项）；DND 页（ebe1ba 8els vs ce2eea 7els，差异 Priority conversations / Allow repeat callers）。
  - **5 对误报**：2-3 元素过场页，共享通用 chrome（switch bar / Navigate up），jaccard 0.5 是小页假阳性。
- **判定**：D18 单向**有效**——真分裂从历史 ~23 对量级降到 3 对；主页稳定收敛 21 元素（含 System/About/Tips）。**但未清零**，剩余 3 对正是**非子集 / 长页型**——与本地预测一致（D18 解决子集型，非子集需 D20）。

**D20 双向重跑**（result_android_d20_verify，代码含 D20 f4afac0，进行中）：
- 日志确认双向生效：`9 -> 21 elements (2 up + 4 down swipes)`、`8 -> 23 (2 up + 8 down)`——向上 sweep 先到顶再向下到底。
- **待验证**：D20 双向能否消除上述 3 对真分裂。跑完用 `probe_d18_scroll_split.py result_android_d20_verify/gen_data/Qwen/graphs/0_graph.json` 看。

**附带发现**：foreign-app 防护工作正常——遍历探到 deskclock/nexuslauncher 等出口时，BACK 回溯检测到离开 app 即放弃（mobile_ops.py:161），前向点击则标 foreign 叶节点（traversal.py:1563）+ foreign 边，不从外部页继续探。用户在 viewer 看到的 Nexus/deskclock 节点 = 正确标记的叶节点，非失控越界。

---

### D21 重跑结果 + D22 新问题：动态状态文本（2026-06-16，小克）

**D21 遍历（result_android_d21_verify，D18+D19+D20 全部修复）跑完，116 节点 / 139 边，自然结束。**

**确定的硬进步（用最初问题主角直接对照）**：
- **卡死解决（D19）**：D20 那轮卡死 36 节点；D21 跑到 116 节点自然结束。`D19 coord recovery` 生效 45 次。mismatch 119 次但都靠 D19 恢复/正常退路走通，不再卡死。
- **主页分裂解决（D18 核心病灶）**：D21 图里**主页只有 1 个变体**（12a60ce3）。这是 D18 最初"主页分裂成多个"病灶的彻底修复。
- **双向滚动生效（D20）**：日志全程 `N up + M down swipes`。

**未解决 + 根因升级（D22）**：
- **Wi-Fi 页仍分裂成 4 个变体**（443076ab/c2ad6d49/9603e939/fa178410，元素数 10/10/11/10）。
- 关键观察：4 个里 3 个都是 **10 元素**——所以**不是元素数量差异（D18/滚动的锅）**，而是那 10 个元素里有 **name 在变**：`AndroidWifi,Connected` vs `,Saved` vs `,Checking for internet access...` vs `,Limited connection`——**同一个 Wi-Fi 在不同连接状态下文案变化** → name 变 → state_id 变。
- **这是动态内容问题，不是滚动问题**。D18/D19/D20 全是滚动相关，碰不到这个。

**probe 判据的局限（教训）**：`probe_d18_scroll_split.py` 用 jaccard 判"同页"，**区分不了三类**：①真滚动分裂 ②同模板不同实例页（不同 app 的 App info 页，菜单项相同 uid 也相同→误判同页）③动态文本分裂。D21 报"22 对"含大量②类误报。**不能用单一 jaccard 数字判 D18 是否清零**；用"最初问题主角（主页/Wi-Fi）的变体数"对照更可信。

**D22（新问题，待修）：动态状态文本导致 state_id 不稳**
- 现象：列表项 name 内嵌易变状态（Wi-Fi 的 Connected/Saved/Checking/Limited；可能还有电量百分比、时间等）→ 进入 state_id 哈希 → 同页多变体。
- 方向（未实现，需先复现确认）：state_id 计算时对已知易变状态文本做归一化/剥离（如 Wi-Fi 项只取 SSID 部分，剥离连接状态后缀），或识别"同 uid 不同 name"时按 uid 而非 name 入哈希。属 state 签名敏感区，先复现再改。
- 与 D18 关系：D18 解决"元素集大小不稳"(滚动)，D22 解决"元素 name 不稳"(动态文本)，正交的两类 state_id 不稳。

**阶段进展（项目目标流水线）**：阶段1(可信图)——卡死+主页分裂已解决，Wi-Fi类动态文本分裂(D22)待修；阶段2(能力合成)+阶段3(参数化指令生成)移动端首次打通；阶段4-5(实机采集+数据导出)待做。

**D22 状态更新 (2026-06-16)**: 用户判断动态文本分裂影响面小(仅Wi-Fi类状态页,不阻塞主线)+归一化基于现有样本太脆(name段数都在变,Saved by <pkg>少一段),**主动搁置D22,优先推进阶段4指令采集**。Wi-Fi项无resource_id(resid空),container_chain都是 list_container>recycler_view(同容器区分不了同列表内多项),故结构身份也救不了——需更多真机多网络数据才能设计稳健归一化。留待后续。

---

## D23 交互式采集调试台 + 命令规划 + prompt 精简 (2026-06-17, 小克)

桌面调试台 (`_debug_server.py`) 实测驱动的一组改进。用户看不到实机画面时用网页逐步调试。

**① 实机截图直接操控**：调试台 ① 区块的截图现可直接交互——点击=CLICK、滚轮=SCROLL、
输入框=TYPE，前端按 `naturalSize/displaySize` 把网页坐标换算回 VM 真实屏幕坐标
（analyze 返回 `screen_w/h`）。`/act` 新增 `tap`/`scroll`/`type` 三种 type。桌面/移动端
动作格式统一（CLICK/SCROLL/TYPE 的 action_type+参数名两端一致，已查 osworld_reload +
android_controller 确认）。

**② 导航建议改纯动作链**：图导航建议从截断 hex（`d4bfd9a8→f6240536`）改成
`点击【Sound】→点击【Input Device】(共2步)`，用每条边的 `_edge_target_name` 抽语义名。
体现用户核心理念"导航就是一串点击"，无需节点名/hex。

**③ 命令规划（新模块 command_planner.py）**：用户自由命令 → VLM 拆功能（带 priority +
depends_on）→ 功能名解析回节点 → 拓扑+优先级+最短路径调度 → 有序子目标链。用户决策：
"VLM 确定多个目标节点 + 判断拓扑顺序，同优先级按总最短路径，不同优先级先做高优先级"。
- 调度：优先级分层(high先) → 层内拓扑(depends_on先行) → 层内贪心最近未访问节点。
- **导航功能过滤（关键）**：合成清单约 10% 是泛化导航功能（"切换系统设置页面"等）。
  不过滤时 VLM 把"打开蓝牙"（无对应具体功能）错套到它们上（实测落到 Keyboard
  Shortcuts）。`_filtered_inventory_text` 剔除导航功能 + prompt 叮嘱"找不到就忽略不要
  勉强套" → 错配消失。`_resolve_cap` 同时收紧（精确优先，模糊需≥0.6 重叠，否则 None）。
- 实测：「调音量再静音」→ 正确两步 + 依赖；「换音频+打开蓝牙」→ 仅音频，蓝牙正确忽略。
- 详见 `design/modules/command_planner.md`。

**④ prompt 元素列表精简 + 坐标区域 grounding**：见 `scenario_executor.md` Fix 12。
去 category + 模板 meaning（遍历阶段批量分类，对执行是噪声）、去
known_node_local_functions、加 `@(x,y,region)` 坐标区域（解决重名/无名元素 grounding）、
加坐标动作出路 + 收紧 IMPOSSIBLE。

**⑤ AT-SPI 全 unknown 环境故障**：VM a11y 树退化成 2468 个 `<unknown>`（应用 role 全解析
失败），重开应用无效，`vmrun revertToSnapshot init_state` + 重启 VM 恢复。诊断脚本与调试台
**同连一个 VM 会互相干扰**，排查时只走调试台单一连接。

---

## D24 capability 合成：视觉优先 + 活跃表面约束 (2026-06-17, 小克)

调试台实测合成节点暴露：①`23ba9e54`(Sound+下拉框展开死胡同, 仅4个下拉项)却合成12个功能
——VLM 把背景被盖住的音量/静音控件也提了，还编造清单外 id；②`4f8360a21f`(Displays页)6个
功能里5个是导航/chrome(侧栏24项+汉堡菜单+搜索+Restore+页签)，而 Displays 核心控件(分辨率/
方向/缩放下拉框)因 GTK combo a11y 不暴露**根本没进 elements.json**。

**用户洞察**：功能提取要尊重"活跃表面"(同遍历 `_pick_active_surface` 原则)——展开下拉框的
节点只应提"选输入设备"(背景音量等不算)；且"设置输入设备"的目标节点该选下拉框展开的
`23ba9e54`(列表活跃)而非上层 `f6240536`。导航栏是每页都有的通用边缘元素，不是本页功能。

**用户定方案：纯视觉判断**（不靠不稳定 a11y 做硬规则）。重写 `_PROMPT_TEMPLATE` 三步：①判活跃
表面(有弹层锁弹层)②区分"通用边缘元素"(导航/chrome/页签,排除) vs "本页特有功能"③只从特有提取。
a11y 元素表降为**可选接地底料**：匹配到真实 id 就填，匹配不上留空 + explain 记视觉位置，绝不编造。
`_filter_hallucinated` 改为只剥离编造 id、保留无 id 的视觉功能。

**实测**：23ba9e54 12→1(切换音频输入设备,真实id+map)；4f8360a21f "5导航+1内容"→4个纯 Displays
内容功能(其中3个 a11y 缺失的下拉框靠视觉保留)。详见 `design/modules/capability_synthesizer.md`。
**存量 page_capabilities.json 需 force=True 全图重跑才生效。**

---

## D25 工程铁律：同一时刻只允许一个 env 连接同一个 VM (2026-06-17, 小克)

**铁律**：任何时刻，**一个 VM/模拟器只能被一个 env 连接**。调试台(`_debug_server.py`)、
采集(`run_capability_collection.py`)、临时诊断脚本——这些各自会 `DesktopGUIGenEnv(...)`/
`AndroidGUIGenEnv(...)` 建立到同一 VM 的 controller 连接。**两个同时连会互相抢连接**，
表现为：抓帧/a11y 请求排队、超时、`/state` 从正常 9s 飙到 100s+ 甚至卡死。

**已两次踩坑**：
1. 排查 a11y 全 unknown 时，开诊断脚本和调试台同连 → 抓帧异常，误判为 VM 故障(实为干扰)。
2. 桌面调试台 `/state?vlm=0` 跳过了 VLM 却仍 100s 超时 → 真因是我并行跑了个"直接连 VM 测
   抓帧"的诊断脚本抢连接；脚本一退，`/state` 立刻回到 9s。**vlm=0 已排除 VLM，慢就一定是
   抓帧层被抢。**

**操作规范**：
- 要查 VM 相关状态(画面/元素/a11y/匹配)，**只走当前在跑的那个 env 的接口**(调试台的
  `/state`、采集的日志)，**不要另开 python 直接 `env.step` 诊断**。
- 跑采集前先停调试台(反之亦然)，确保同一 VM 只有一个 env。
- 排查"服务变慢/卡死"先查：是不是有第二个进程连了同一 VM(`Get-Process python` 看有几个)。
- 桌面 VLM hang 已用线程超时(40s)隔离(见 `_debug_server.py` analyze with_vlm)，
  但抓帧层的抢连接超时无法靠超时救——只能靠"单 env"纪律避免。

---

## D26 采集质量:CLICK坐标bug(真因) + runtime回填 + 可观测性 (2026-06-21, 小克)

逐条看轨迹+读代码定位采集质量(桌面长链均值0.66)根因,最关键是个**执行层bug**:

**真因:CLICK分支忽略坐标 + fallback eid=0**(`_action_from_a11y_response`)。旧代码
`eid=resp.get("element_id",0); if 无效: eid=0` —— ①prompt允许坐标动作(给无a11y id的视觉
目标),但CLICK分支只读element_id不读x/y,VLM给的坐标被忽略;②element_id无效/越界时默默
fallback到eid=0,**点列表第0个元素**(常是顶栏Keyboard Shortcuts等)。CAP001"想点Unlock点成
Keyboard Shortcuts"实锤:VLM thinking点Unlock,坐标却落(288,111)=列表第0个→触发帮助弹窗→
后续5步卡死关弹窗。这一个bug可能解释大量"莫名点错/脱轨"。

**修复**(commit 45fba406):
1. CLICK/HOVER/DRAG: 优先element_id→其次VLM的x/y坐标→都无效返回WAIT no-op(取消eid=0瞎点)。
2. runtime回填: `_build_value_hint`对`<runtime>`/exploration_needed步引导VLM看页面选真实值;
   TYPE不再输入"<runtime>"字面;step_data记resolved_value;collection_writer按slot回填meta.params。
3. prompt加"最少操作"原则: 多路径达标时选总操作最少的(数值差1-2步点+/-,差很多直接输入)。
4. 可观测性: step_data记vlm_action_raw(原始element_id/x/y)+grounding_source(by_element_id/
   by_coord/failed),"为什么点这"从轨迹直接可查,不靠thinking猜。
另: 图导航步(_graph_navigate)补存决策帧截图(之前frame空→轨迹空白帧)。

**验证**: 音频输出任务0.78/flags清空, resolved_value=真实设备名"Analog Output...", 所有步
grounding_source=by_element_id。三台已同步45fba406。
**注意**: 用户决策——不写"spinbutton必须点按钮"硬规则, 用"最少操作"通用原则; 弹窗问题根因
是点错(eid=0)非弹窗关不掉, 修复1解决后不需额外过滤Keyboard Shortcuts。

## D27 采集质量第二轮:图改软提示 + 必须做完设置 + 运行时参数回填 + 指令具体化 + episode隔离 (2026-06-23, 小克, 已落地待真机验证)

用户逐条看 `collections/OS/260622local/setting/episodes/L001-L020` 桌面长链轨迹后给出 9 条反馈,
读代码定位为 5 组根因。**本条是设计决策,代码待实施**(实施计划另出)。

**问题→根因映射(读代码确认)**:
1. **图强制点击步无意义、无思维链**(L001 step0-1 / L008 step0 / L010 step0): `_execute_sequential`
   (scenario_executor.py:333-348)每步前调 `_graph_navigate`(:439-536),沿最短路径**确定性点击、
   不调VLM、thinking空**,产出 `"导航: 点击 X"` 步。
2. **L006 连点 Printers 6 次**: 同 `_graph_navigate` 的 max_hops=6 循环,在页内动作前空转。
3. **L004 乱点 12 步**: 反向失败——图没命中 Appearance,VLM 盲搜搜不到反复乱点。图知道
   Background 在哪却没告诉 VLM。
4. **没做完设置/无显式终止/末帧可疑**(L003 第三段代理never执行却标complete; L008): 子任务靠
   `reverse_step_completed` 启发式结束,可能在生效前判完;全任务无显式 FINISHED/IMPOSSIBLE 步;
   `final.png`=末步 screen_after(collection_writer.py:309)。
5. **L010 `<runtime>` 没换成实际数字**: 运行时回填(collection_writer.py:328-343)依赖 VLM 写
   resolved_value,本轮没写→params 留字面 `<runtime>`。
6. **L003 指令太含糊**("打开网络代理的详细设置界面"): capability_instruction_gen.py 产出泛化子目标。
7. **L12 之后截图"过分巨大"**: **真因=屏幕放大镜(Accessibility→Zoom)被 L010 开启后泄漏到后续
   所有 episode**(像素仍 1920×1080,但桌面放大渲染;L013 step00 实证只剩巨大的"Network Proxy")。
   run 循环(run_capability_collection.py:179-181)`execute_scenario` 背靠背跑,**episode 间零重置**,
   设置改动累积污染后续——这也是 L004 乱点(残留搜索框/页面)的助因。

**5 组改法(用户已确认全部一起做一个完整设计)**:
- **A 图作为软提示,VLM 全决策**(治1/3/4/6,用户拍板"对,软提示+VLM全决策"): 退役强制点击回放
  (`enable_graph_nav` 默认关);新增 `_compute_graph_hint(target_node,obs,app)` 算最短路径下一跳元素名+
  目标页名,作为**软提示**注入 VLM prompt("图建议:目标在X页,下一步可点Y,仅供参考可自行判断")。
  每步都由 VLM 出动作+CoT,无空 thinking 导航步。图把 Background 直接指给 VLM(治L004)但不替它点。
  图匹配仍用于状态跟踪/标注。
- **B 必须做完 + 显式终止 + 存做完后帧**(治4/L008): ①生效确认(changed_pixels阈值/a11y状态变化)后
  才推进子目标;②最后一个子目标后强制再走一次 VLM turn,只允 FINISHED/IMPOSSIBLE 并采集动作后的帧;
  ③确认 `_execute_step` 末次 env.step 后重截图,final.png 拷已生效帧;④只有 FINISHED+效果确认才标
  complete,否则 incomplete/impossible(修 L003 假 complete)。用户取舍:接受额外一次终止 turn 的开销。
- **C 运行时参数现场选并回填指令**(治5,用户说明:如壁纸文件名事前给不了,选择时才看到具体文件名):
  到 runtime_slot 步时**单独 prompt** 让 VLM 枚举屏上可见选项、选一个具体值→记 resolved_value;
  该步采完把具体值**同时回填 params 和指令文本**(扩展 collection_writer 也改写 meta.instruction);
  落盘前护栏:仍残留 `<runtime>` 则告警+据此标 final_status。**铁律:整条轨迹存完指令里不能还有参数占位符**。
- **D 指令具体、可执行、子目标不丢**(治3): 改 capability_instruction_gen.py prompt——每子目标含确切
  目标页/区域+具体参数值(仅真运行时才知的才留 `<runtime>`)+禁"打开…详细设置界面"类含糊动词;
  保证执行步数与子目标数对应(L003 别再丢第三段)。
- **E episode 间重置环境**(治7放大泄漏,顺带助A/B): run 循环每条 episode 开始前 revert VM 到
  `init_state` 快照(VMware revertToSnapshot+`_wait_for_ready`;docker provider 重启容器走 overlay 回
  init_state)再重启 app。配 `--reset-between-episodes`(默认开)。用户取舍:用 revert 快照(彻底)而非
  逐项复位脚本(易漏)。**截图问题不需改查看器**,纯靠 E 消除 Zoom 泄漏。

**关键用户决策留痕**: 图只辅助不强制(软提示);运行时参数现场选定后必须把指令里的占位符换成实际值再落盘;
episode 间用快照 revert 做隔离;9 条一次性纳入一个完整设计。
涉及文件: scenario_executor.py(A/B/C)、collection_writer.py(B/C)、capability_instruction_gen.py(D)、
command_planner.py(D)、run_capability_collection.py(A开关/E重置)。模块文档已同步: design/modules/
scenario_executor.md Fix 13。

**落地实现(2026-06-23)**:
- A: 构造器 `enable_graph_nav=False` 默认; run 加 `--enable_graph_replay` opt-in(deprecated `--no_graph_nav`);
  `_build_nav_suggestion` 强化措辞(直接点侧栏元素、别用搜索别乱逛)。
- B: 新增 `_finalize_task`/`_verify_task_complete`/`_append_terminal`/`_parse_json_object` +
  `SYS_TASK_VERIFY` prompt + `_FINALIZE_MAX_ROUNDS=3`; `_execute_sequential` 末尾调 finalize;
  `execute_scenario` final_status 改由终止步判定(conditional 保旧逻辑)。
- C: inline 捕获放宽 + 新增 `_ensure_runtime_value_resolved`(读回屏上具体值);
  collection_writer 回填 params+指令文本 + `<runtime>` 残留护栏(runtime_unresolved + 降级)。
- E: 新增 `reset_environment()`(provider-aware revert); run 循环每条 episode 前调; `--no_episode_reset` 关。
- D: capability_instruction_gen.py `_PROMPT`/`_PROMPT_LONG` 加具体化+不丢子目标+少用占位符要求。
- 单测 `tools/test_d27_logic.py` 全 PASS(纯逻辑, 无需 VM)。

**真机验证 (2026-06-23, Qwen/DashScope, 本机 VMware)**: 跑 L001/L008/L012(均 single→sequential)。
- A ✓: L001 三步全 `by_element_id`+有思维链, 空 thinking 的"导航:点击X"步消失(对比原 L001 step0/1)。
- B ✓: L001/L008/L012 末步都是显式 FINISHED(`任务终止(finalize)`)+ final.png 存在; L008 finalize 补了一步收尾(原 2 步"没做完"→现 3 步 complete)。
- E ✓: 每条 episode 前都打印 `reset_environment: reverting VM to snapshot 'init_state'`。
- C: **真机暴露并修复一个 bug**——L012 首跑 incomplete+护栏报 runtime_unresolved。根因: capability_ref `runtime=True 但 slot=''`(slot 名只在 instruction.runtime_slots), 且 inline capture 把导航点击"Accessibility"误记为值。**修复(小修, 用户同意保留)**: ①`to_scenarios` r.slot 空时从 ins.runtime_slots 顺序补; ②inline capture 只认命中候选值的点击或 TYPE(滤导航噪声); ③新增 `_resolve_runtime_on_final` 任务结束对最终屏读回每个未解析 slot 值挂 terminal 的 `resolved_runtime`; ④collection_writer 合并 resolved_runtime。**重跑 L012 ✓**: instruction="...光标大小为Default", params={光标大小:Default}, 无 <runtime> 残留, runtime_unresolved=None, complete。

**配套修复 (Qwen 支持)**: ①`run_capability_collection` `use_ark` 改跟模型走(Qwen→DashScope use_ark=False, 原按平台→桌面选Qwen会错走ARK); ②`_a11y_step` 把真实 screen_size 传给 `_action_from_a11y_response`(Qwen 输出 0-1000 归一坐标, ÷1000×真实分辨率反归一; 原默认写死1920×1080)。Qwen 需 env 有 DASHSCOPE_API_KEY。

**C 二次修复 (2026-06-23, 用户在查看器里抓到)**: L012修复版记录"Default"但实机实际设成"Largest"——**值不符**。
根因: inline **click** capture 在 step0 早早抓了个候选名"Default", 写进 resolved_value → `already` 含该 slot →
`_resolve_runtime_on_final` 跳过 → 最终屏真实值没读到。**再修(小修)**: ①inline capture 只保留 TYPE(点击不再当值,
点击型一律靠最终屏读回); ②删掉中途 `_ensure_runtime_value_resolved`(会提前抓+遮蔽最终读回); ③最终读回 prompt
改问"当前**被选中/高亮/已生效**的那一项, 不是默认项也不是随便一项"。重跑: `resolved on final -> 'Large'`,
params/指令=Large, final.png 右栏"Cursor Size: Large"一致 ✓。(注: 该轮 final_status=incomplete, 因对话框
没关+B verify 保守; 值已正确写入, 只是没判定为 complete——是否把"值已设"也算完成待定。)

**查看**: `tools/view_trajectory.py <collection目录>` 生成自含 HTML; 或 `_trajectory_viewer.py`(交互网页:5008, 读 collections/)。

**B 终止态改二元 (2026-06-23, 用户规则)**: 用户明确"只有值对+指令完成+FINISHED/IMPOSSIBLE 才算完成,
incomplete 不是完整轨迹、不能当独立动作"。故去掉 incomplete 终止态: ①finalize 预算耗尽 →
emit IMPOSSIBLE(不再 uncertain-FINISHED); ②finalize 每轮把 verify 的"还差什么"反馈进下一步指令
(常见: 值选好了但对话框还开着 → 让它关掉收尾); ③`execute_scenario` sequential final_status 只剩
complete(末步FINISHED)/impossible(其它); ④collection_writer `<runtime>`残留护栏 complete→impossible
(不再 incomplete)。verify 内部的 "incomplete" 仅作中间判定驱动继续操作, 不是终止状态。
单测 test_d27_logic 同步(unresolved→impossible)。

**D 验证 (2026-06-23, --generate_only --long_chain --model Qwen, 5条)**: 全部具体可执行——每子目标含
确切页面+操作+取值(如"主题切深色/配色青蓝色/桌面图标调大一级/Dock图标64/位置底部"), 每个 capability_ref
都在指令文本里有对应子目标(不丢段), 含糊动词("详细设置界面/看看/配置一下")命中=0, 具体值写死、
runtime 占位符只留真运行时项。对比旧 L003"打开网络代理的详细设置界面"已消除。存 _instructions_260623dgen.json。
(D 仅做了生成级验证, 未实机跑这 5 条。)
已生成 collections/OS/260623qwen/setting/trajectory_view.html(L001/L008/L012旧) 和 260623l012(L012修复版)。
**接续点**: D 组(指令具体化)未单独真机验证(复用了旧 _instructions, 未重新生成指令); 要验 D 需 `--long_chain` 重新生成几条看子目标是否具体不丢。conditional 路径(_execute_conditional)未加 finalize, 暂沿用旧逻辑。

## D28 执行接地转向坐标/视觉主导, a11y 退后台 (2026-06-23, 小克, 已落地待真机验证)

**起因**: D27 五组落地后实机跑 5 条 D 组长链(CAP001-005)全 impossible。逐帧诊断+离线对照实验
(`tools/test_som_grounding.py` / `tools/test_coord_grounding.py`)定位到**执行层接地方式**才是大多数翻车的根:
- CAP001 一直点 spinbutton 中心(无效)。查图节点 06b0eb0e5f70a8a8: 该 spin-button `name='4' sem=''`,
  **图和运行时都无语义**;喂给 VLM 的是**原图 + 半残文字元素表(1/3 无名)、无视觉编号锚点**。
- 对照实验铁证: 同一页"设工作区=6", **a11y element_id 模式**选错(spinbutton 空点);**纯坐标模式** Qwen
  直接点中"Fixed number of workspaces"单选(837,689≈真值839,694)且推理正确; SoM 编号框能锁定元素但
  spinbutton 仍 click-not-type。结论: **Qwen 原生视觉坐标定位强, a11y"从编号列表选"的间接反而拖后腿**。

**用户拍板的新架构**: 执行接地从 a11y element_id 改成**坐标/视觉主导**, a11y 退到后台只做状态匹配。
- ①**纯坐标输出**: VLM 只看截图, 按 0-1000 归一化坐标动作; **去掉元素编号列表和 element_id**。
- ②**a11y 留后台**: match_live_state / 完成判定 / reverse 仍用 a11y+截图, 不再当动作菜单。
- ③**图建议出 bbox**: `_build_nav_suggestion` 在 live a11y 找到下一跳元素, 输出其 0-1000 坐标(不是编号)。
- ④**操作纪律(prompt)**: TYPE 前必须先 CLICK 文本框聚焦; SCROLL 前先 HOVER 到要滚的内容区(否则滚侧栏);
  spin-button 设数值用 CLICK 聚焦+TYPE; 已完成则 FINISHED 不空点。

**落地**(scenario_executor.py): 重写 `SYS_A11Y_ACTION`(纯坐标+四条纪律); `_action_from_a11y_response`
坐标优先(CLICK/HOVER/SCROLL/DRAG 全用 VLM 的 x,y de-norm, 去 element_id; SCROLL 用 VLM 坐标回退
content_scroll_point; DRAG 用坐标救滑条 CAP004); `_build_nav_suggestion` 加 elements+screen_size 出 bbox;
`_a11y_step` 去掉 element_list、给 nav_suggestion 传 elements; coord-mode 用执行像素回填 element_center
(保 grounded 检查+查看器红点)。`_action_from_a11y_response` chosen_element 恒 None。
离线实验脚本 `tools/test_som_grounding.py`(SoM对照)、`tools/test_coord_grounding.py`(坐标打红点, 3目标全准)。
**接续点**: 实机重跑 CAP001(看 spinbutton 能否 CLICK 聚焦→TYPE 6)及 CAP003/004; conditional 路径未改。

### D28 续: 坐标主导真机验证 + 连带修复 (2026-06-23, 小克)
实机验证坐标主导(CAP001/CAP001M), 暴露并修掉若干连带问题, 并按用户要求加完成表闸门。
- **CAP001 原版(260623d28→d28b)**: a11y模式 impossible → 坐标模式 complete; spinbutton 数值用
  `CLICK字段→ctrl+a→TYPE 6` 真设上, final.png 5/5 全对(Hot Corner/Active Edges/Fixed/数量6/全显示器)。
- **完成表闸门(用户规则: 所有子任务完成才算 FINISH)**: `SYS_TASK_VERIFY` 改成喂子任务清单, VLM 逐项判,
  返回 `remaining`(未满足子任务序号); `_verify_task_complete(scenario,obs,app)` 返回 remaining;
  `_finalize_task` 取**最早一个未满足**子任务来做(按序), remaining 空才 FINISHED, 预算耗尽仍有剩→IMPOSSIBLE。
  去掉"holistic 单判"。`_FINALIZE_MAX_ROUNDS` 3→5。
- **thought 精简**: prompt 要求 thought 一句话(≤25词), 不写长推理(治 max_tokens 截断, 不靠加大 token)。
- **子任务顺序**: 确认=指令生成的 capability_refs 顺序(非图最短路径); 主循环+finalize 都按序执行。
- **CAP001M(翻转目标版, 强制多操作: 关HotCorner/开ActiveEdges/Fixed/数量3/仅主屏)** 跑出两个坐标主导连带bug:
  - **坐标 JSON 崩坏**(m1 abort): 模型偶尔写 `"x":711,151`(漏y键裸数)或 `"x":711,342]}`(多余括号)→
    parse 失败→WAIT→abort。**修**: `_parse_a11y_response` 加第三层兜底, 从崩坏JSON抢救 action+x/y
    (含"x后裸数当y"), prompt 加"x/y都要带键名"。单测 `test_parse_a11y_malformed_coords`。
  - **数值 append**(m2 impossible): TYPE 进数字框旧值还在→'4'+'3'='43'+...='433'。**修**: `_a11y_step`
    TYPE 前自动 `ctrl+a` 全选, 输入即覆盖(空字段无害), 不单独记步。
  - **m3 验证**: 全修后 complete 7步, 数量干净设3, 5/5 全对。完成表闸门在 m2 正确判 impossible 不假完成。
- **调试台 `_debug_server.py`**: 评估=可用无需大改(VLM分支本就de-norm坐标); 小修=nav建议传elements显bbox、
  去掉失效的 element_list 参数。已编译通过。
**接续点**: 跑完整 5 条原版看真实分布; 或多操作翻转压测 CAP003/004。

## D30 VLM 自报应用异常 → 接入崩溃重试循环 (2026-06-24, 小克)

**起因**: 当前应用崩溃/异常关闭只靠**启发式** `_looks_like_crash`(截图变化率≥0.6 **且** 该app live a11y 元素
<5)。盲区: ①崩溃但截图没大变(崩溃/错误对话框、卡死灰屏, ratio<0.6); ②崩溃但 a11y 仍≥5(崩溃报告窗自带元素);
③被别的应用顶替(错app)。用户提议: 在 prompt 里让 VLM 发现"应用异常"时输出标记, 捕获后触发对应用重采集。

**先验证信号质量再接(用户选"先写脚本试是否误判")**——两轮离线探针:
- **第一轮 wrong_app 轴** (`tools/probe_crash_vlm.py`): 用 Qwen 对 20 条已完成桌面 episode 的 132 帧跑"应用异常自检"
  prompt。结果 **51 帧标异常, 100% 都是 `wrong_app`**(零 crash_dialog/desktop_blank 误报)。抽查 4 帧实图
  (GNU image→Calc、setting→Inkscape、vlc→设置隐私页、transmission 正常)**4/4 与真相一致, 无幻觉**。本批本就是
  之前查出的"错app"脏数据, 故 51 个异常全是真错app, **假阳≈0**。
- **第二轮 crash_dialog + desktop_blank 轴** (`tools/capture_abnormal_frames.py` 真机造帧 +
  `tools/make_synth_crash_dialogs.py` 合成崩溃框 + `tools/probe_abnormal_axis.py` 打分): 6 帧带标注——真实裸桌面×2
  (关所有窗口 / GIMP 用着被 kill)、合成崩溃框×2、正常 GIMP×1、**evince 弹真实"无法打开文档"错误框×1(应用还活着)**。
  结果 **6/6 全对: 灵敏度 4/4(崩溃/裸桌面都抓到)、特异度 2/2**。关键: **应用内错误对话框被正确判 normal**——
  这正是"会不会误判"最硬的那条线(in-app 对话框 ≠ 崩溃), 扛住了。
- **合并结论**: 信号跨三轴(wrong_app / desktop_blank / crash_dialog)都不误判, 假阳≈0, **可安全接入**。

**改动(全在 `scenario_executor.py`, 零额外 API 成本——复用每步那次 action 调用)**:
1. **`SYS_A11Y_ACTION` 加 `ABNORMAL` 自检动作**: 动作菜单加
   `{"action":"ABNORMAL","reason":"目标app窗口消失/崩溃对话框/前台是别的应用"}`;
   加规则界定边界(崩溃/关闭/被别app或裸桌面顶替→ABNORMAL; 应用内对话框或页面大跳转→不是异常), 并说明
   "报 ABNORMAL 会自动重拉应用"(免得它自己违反"别重启应用"纪律)。
2. **`_execute_step` 捕获 ABNORMAL**: 在 FINISHED/IMPOSSIBLE 分支前加一段, 遇 ABNORMAL 不执行任何 env 动作,
   返回带 `vlm_abnormal=True` + `marker_only=True` 的标记步, `done=False`。该标记步只触发恢复, 会被重试结果
   覆盖、**不进数据集**。
3. **`_looks_like_crash` 顶部 OR 进 VLM 信号**: `last=step_traj[-1]` 之后、WAIT/FINISHED/IMPOSSIBLE 早退守卫之前,
   加 `if last.get("vlm_abnormal"): return True`(必须在 WAIT 守卫前, 因为标记步 action=WAIT 否则会被跳过)。

接入后**完全复用现成崩溃重试循环**(traversal `_switch_app` 重拉+重跑该步, `max_crash_retries=2` 仍异常→
`crash_aborted`→episode 干净 IMPOSSIBLE "App crashed during the task"), 循环一行不用改。Android 同执行器, 改动无害
(移动端极少崩到桌面; 若 VLM 报异常, `_switch_app` 在 android 也走重拉路径)。

**验证脚本(均无需占模拟器或仅一次性造帧)**: `tools/probe_crash_vlm.py`(wrong_app 轴, 132帧)、
`tools/capture_abnormal_frames.py`(真机造裸桌面/被kill帧)、`tools/make_synth_crash_dialogs.py`(合成崩溃框)、
`tools/probe_abnormal_axis.py`(崩溃+裸桌面轴打分, 6/6)。
**接续点**: 全量重采(D22, recycle_every=1 + 前台闸门 + 本 D30 异常自检)跑一轮, 看 `crash_aborted` 的 episode
是否都是真崩溃(而非误杀正常长跳转)。

## D31 并行采集截图串号 (共享临时目录) — 根因+修复 (2026-06-24, 小克)

**发现**: 交互式查看器看 260624m, CAP0038 thinking 全程 Wi-Fi 但截图在 Chrome App info/通知/就寝日程间乱跳。

**诊断 (判别式 QC + 全量哈希)**: 新建 `tools/trajectory_qc.py`(离线: thinking+action+前后存盘帧喂 VLM 判
`transition_plausible`/`screen_matches_intent`/`intent_achieved`/`click_hits_intended_target`)。本地20条判废
15-19/20。全943 episode/9828帧 md5: CAP0038 多帧与**同一时间窗(13:55-13:58)并发跑的别的 episode 字节相同**
(`_mobile_sample20/_server_dupscan.py`) + 物理不可能跳转 + **reverse 当时 analysis 描述 Wi-Fi 但存盘帧是 Chrome**。

**根因 (确诊)**: `run_capability_collection.py` 用**共享**临时目录 `collections/_tmp_screens`, `save_image` 按
`{i}_before.png`(`i`=`ScenarioExecutor._global_step_id`, 每进程从0递增), **延迟拷贝**(episode 结束 writer 才
`shutil.copy` 到各自 `screenshots/`)。并行多进程同名 `{step}_before.png` 写同一目录互相覆盖→拷出别人的帧。
**trajectory.json 元数据对**(各进程内存独立+目录带随机uid), 只截图被串; **单进程不串, 仅并行发作**。
`run_random_walker` 每任务独立 dir 不共享→**不受影响**; 仅 capability 批(含260624m及任何 parallel>1 桌面 capability 批)中招→重采。

**修复 (最小)**: `ss_tmp` 改 `f"_tmp_screens_{os.getpid()}"` + 进程末 `shutil.rmtree`。不动 executor/writer。py_compile 通过。

**连带纠正**: 一度疑"第二个 grounding bug(de-norm 用(1080,2400)但截图1080x1920)"=**误判**; 实际 de-norm
(`scenario_executor.py:2008`)用 `screen.size`=真实截图尺寸, 反归一化对的。故 QC 测的 ~62% `grounding_miss`
**极可能全是污染假象**(红点=正确坐标画在被覆盖的错帧上)。**大概率只一个根因, 修了串号+grounding_miss 一起消失。**

**验证计划**: 服务器开12路并行每路2条(24条), 跑 `trajectory_qc.py` → 预期 contamination=0 且 grounding_miss→近0。

## D32 (c) 出区块点击守卫: 区块 bbox 判界(否决列判界) + DRAG 实机验证 (2026-07-06, 小克)

**背景**: foldcheck5 点飞链(见 memory visual-traversal-overnight-260706): below-fold retarget 误匹配远处
look-alike(`Color [187,761]->[1123,48]` 撞上 "Network" 标题)→点飞→边 dst 记错→8节点早停。三层防线中
(c) 外层原定"列判界"(垂直滚 x 列不变, 落点 x 出元素 bbox 列范围就 fail-closed)。

**用户拍板(本条核心)**: 列判界**否决**——横向可拖列表(轮播/横向卡片流)拖动后 x 合法大幅变化, 列约束会误杀。
改为**区块判界**: 元素只可能在自己所属区块内移动(区块 bbox 同时约束纵滚与横拖), `live_center` 出
`elem.region_bbox` 即 mis-locate → 丢弃 → 走既有 fail-closed 跳点击(不点飞、不记脏边)。无 region_bbox
的元素不设防(零误伤)。

**落地**: 判断抽成模块级 `_region_guard_reject(elem, live_center)`(visual_engine.py, `_click_action` 旁),
主循环 ~3320 调用; `region_bbox` 在 `_regional_scroll_dedup` 两处(首屏 1132/滚后 1216)打标, 点击时 elem 为
同轮内存对象、动态属性可达(遍历无 resume, 不经序列化)。TDD: `tools/test_region_click_guard.py` 6用例
(含 foldcheck5 真实飞点、横向大位移区块内放行、无标不设防、边界含端点) 全 PASS。

**DRAG 现状(用户问, 已查+实测)**: env 层桌面 `DRAG`/`DRAG_TO`(pyautogui.dragTo)+`SCROLL left/right`(hscroll)
齐备, android DRAG 早修(CAP004); **遍历引擎层从不发 DRAG/横向滚**——横向列表是探索盲区(待办能力, 非 bug)。
实机验证: `_scratch/verify_drag.py` v2(计算器 TYPE 数字→diff 最大连通域定位数字区→DRAG 横扫选中→选中反色
97.33% 像素变化) **PASS**。v1 教训: 全屏 diff bbox 会吞顶栏/壁纸噪点, 拖点落 GNOME 顶栏——定位要用最大连通域
且别拖 headerbar(易按到按钮)。

**接续点**: 短验证跑 `result_foldcheck6 --max_states 20 --max_actions 60` 验点击准确性(侧栏页各成独立节点、
无 retarget 飞点、节点数 >> 8、不早停)。

## D33 身份诊断攻坚: region-集合身份 + 标签拆分 + app外通知过滤 (2026-07-06 通宵, 小克+用户)

**debug agent 全套落地后**(D32), 用它在真机遍历(foldcheck6-10)上诊断身份问题, 逐个攻破:

**① 标签拆分 (已提交 c834d2b)**: PageIdentityJudge 把对话框标签(Details/Identity/IPv4/IPv6/
Security)当"同页视图切换"合并, 丢各标签独有功能。转录抓到判官原话"内容区控件变了但同对话框→
same"。改 prompt: 内容区被替换成另一套功能=different(新节点), 滚动续接同面=same。存档帧 VLM
验证 3/3(Identity vs IPv4→different, 两轮同页→same)。

**② region-集合身份 (已验证, 待实现入 register)**: 用户洞察——页面身份=它含的区块 id 集合,
区块共享也计入。框架已有 `RegionRegistry`(role+名字集 0.6 重叠→稳定 rid, 跨节点共享)。
在 foldcheck7(9节点)+foldcheck10(17节点)上验: **两两 region 集合全不同, 0 假合并**。治好了
扁平按钮阈值的假合并(8003097e Thunderbolt vs 80031a6c FileHistory 共享 Privacy 子侧栏 r9 但
content rid 不同→不同)。主侧栏=同一个 r3 被 ~14 节点共享(正是"a/b 侧栏是同一区块")。比频率法
common 去除通用(子侧栏只在2节点出现、频率法漏, region 结构直接认)。工具: `verify_region_set_identity.py`
/ `verify_signature_identity.py` / `viz_node_regions.py`(左截图标区块框+右列区块内容)/ `signature_verdict`
双阈值三分器(visual_state.py, VLM 只兜中间带)。

**③ app 外通知过滤 (已改+已验证)**: foldcheck10 出垃圾节点 8003071f(1元素="Ubuntu Software
Software is ready" toast)+ 假边 Privacy→它。真相: 那帧是**完整 Privacy→Connectivity 页**, 但
Ubuntu Software 系统 toast 压顶部**劫持了 grounding**(只吐 toast、漏了整个真页面)。修: grounding
prompt 加排除"不属于当前应用窗口的系统级浮层/通知(app名+就绪/完成/已安装, 几何压在窗口顶但语义在
app外)"。实测(`verify_toast_filter.py`): toast 元素 0, 真页面元素(Connectivity/Thunderbolt/
Connectivity Checking…)11 个浮现→该帧改注册成真 Privacy 页、边正确。**不需空壳过滤**(用户: app外
提示框在过滤阶段丢掉即可)——治本在源头。

**接续**: region-集合身份实现入 `register`(高置信快路径: 集合等→same/共享但content rid异→different/
差一个模糊区块→VLM), 真机重验。
