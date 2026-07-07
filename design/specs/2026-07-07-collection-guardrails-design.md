# 采集执行器三层防线设计（2026-07-07，方案 A）

状态：6 组件设计已由用户确认（2026-07-07）；随后用户决定**采集端彻底抛弃 a11y**（不留双轨），导航指引以**图边语义**为主（组件 0），第 8 节按此改写，待用户复审。

## 1. 背景与症状

采集（指令→实机轨迹）持续出现三类质量问题：**重复动作**、**不观察按钮状态**、**误操作**。两轮质量审查（`design/modules/collection_quality_review_260628.md`、`collection_review2_260628fix.md`）与本地轨迹证据：

- 桌面 260623sc 批次人工冗余率 51.2%，三项护栏（noop 熔断/分辨率断言/FINISHED 前置校验）落地后 260628fix 批次降到 31%，但审查明确列出三个遗留项：①无效后换目标而非重试同一控件；②据图早判 impossible；③断网类指令隔离。
- 移动 `_mobile50`（6/25 采，早于上述修复）50 条中 23 条 ≥40% 无效动作。典型：CAP0455 连续 11 次无效滚动（坐标在 (540,1344)/(540,1536) 间交替 → 循环检测签名不同抓不到）；CAP0658 连点 checkbox 三次全无效；CAP0579 连点加号三次无效、开关状态判断与实际相反（thinking 认为 toggle 是 ON 实际已 OFF）。
- 根因侧写（第二轮审查结论）：grounding 坐标基本全对，**瓶颈在决策与止损**——D28 改为纯截图坐标流后 VLM 看不到 a11y 里现成的控件状态（checked/enabled）；noop 熔断只会"放弃该步"而非"换目标"；提示"换个方式"无效，VLM 仍复点。

## 2. 目标与成功标准

- 人工冗余率：桌面 31% / 移动 ~50% → **<15%**。
- 假 complete = 0（沿用 FINISHED 前置校验，不回退）。
- 真 impossible 的中位放弃步数 ≤3（现在 4~9 步空转）。
- 不误伤：不把本可完成的任务误杀（第二轮审查口径复核）。

## 3. 范围

只动采集链路，移动/桌面共用路径一次改两端：

- `gui_rewalk/src/core/scenario/scenario_executor.py`：`_a11y_step`、步循环（no_effect 熔断、loop 检测、search-exhaustion）。
- `SYS_A11Y_ACTION` prompt 模板（新增槽位与规则）。
- 指令生成端（capability→instruction）过滤危险指令。
- **不碰**遍历引擎（visual_traversal / traversal.py）。

## 4. 组件设计

> ⚠️ 组件 1/2 的状态**来源**已被第 8 节取代（a11y → VLM 视觉观察 + 裁剪复核）；本节保留其目标与拦截逻辑，来源描述以第 8 节为准。

### 组件 1：控件状态表（治"不观察按钮状态"）
`_a11y_step` 中 `filter_nodes_for_app` 解析出的 `elements` 目前只用于图匹配。新增提取器：对**有状态语义的可见控件**（switch/toggle/checkbox/radio + 任何 disabled 控件）输出紧凑状态表，每行 `名称 | 角色 | ON/OFF(或 checked/unchecked) | enabled/disabled | bbox(0-1000)`，上限 15 行防 prompt 膨胀，注入 prompt 新槽 `{control_states}`。
prompt 规则新增三条：点开关前先对状态表；控件已是目标态就不点；disabled 控件不点，找解锁路径（如 Unlock）或判 IMPOSSIBLE。
数据来源：Android a11y 有 checked/enabled；桌面 AT-SPI 有 STATE_CHECKED/SENSITIVE。若 `UIElement` 未透传这两个属性则在 `app_filter.py` 补透传。
降级：a11y 不可得时该段留空，其余防线不受影响；提取异常 try/except 降级为空，不阻塞采集。

### 组件 2：事前状态门（治"误操作"）
对称于已有的 FINISHED 事后校验。解析出 CLICK 且 grounding 命中有状态控件时：
- 控件当前态 == 子任务期望态 → **不发送点击**，记 `step_type=already_satisfied`，走 reverse 校验推进子任务；
- 命中 `enabled=False` 控件 → 不发送，把"该控件禁用"反馈进下一轮 prompt 并计入组件 3 黑名单。
期望态来源：优先取 ScenarioStep / capability_ref 的结构化字段（value、subtask checklist 目标值），无结构化值时不做自然语言猜测。期望态解析不出来时放行——保守设计，防误伤正常点击。

### 组件 3：无效动作黑名单（治"重复动作"·决策侧）
按子任务维护 eff=False 动作记录 `[(action, coord/element_name, 次数)]`。出现 noop 后把黑名单**点名列进 prompt**（例："以下动作已试且无效，禁止重复：CLICK(784,35)×2"），坐标匹配 ±30px 容差。两轮审查证明泛泛提示无效，必须点名坐标。
熔断改造：现行"连续 2 次 noop → 放弃该步"改为：第 2 次时给一次**强制换目标**机会（黑名单 + 要求选择黑名单外元素），第 3 次仍无效才放弃。

### 组件 4：滚动签名归一化（治"重复动作"·护栏侧）
循环检测签名归一化：SCROLL → `SCROLL|方向`（丢坐标）；CLICK → 坐标格子化（//40）。使交替坐标滚动（CAP0455 模式）也命中"3 连同签名 → abort"。
补充：px=0 的无效 SCROLL 直接计入 scroll_no_new（没滚动=必然无新内容）；search-exhaustion 提示在移动端复测生效性。

### 组件 5：目标可用性预检（早判 impossible）
**每个子任务（scenario step）的第一次动作调用**里（以子任务切换为触发点，不依赖图匹配成功），要求 VLM 在响应 JSON 中多输出 `target_assessment: present_usable / present_disabled / not_found`（label 化，符合"VLM 出 label、代码只消费"原则，**不增加额外 VLM 调用**）。
- `present_disabled` 且无解锁路径 → 早判 impossible；
- `not_found` 且滚动穷尽（组件 4 信号）→ 早判 impossible。
消灭 CAP001（找不存在的 Appearance 耗 8 步）、CAP003（蓝牙无硬件耗 5 步）类空转。

### 组件 6：危险指令过滤（小项）
断网（disable wifi/ethernet/断开有线）、重启、注销、关机、改分辨率等会切断控制通道或摧毁会话的指令（CAP005 事故：关 Wired 后 controller 断联 11 步 WAIT），在指令生成端按关键词 + capability label 标 dangerous 不采。沿用已有 dangerous 分类雏形。

## 5. 数据流与交互

每步顺序：截图 + a11y 解析 →（组件 1）状态表注入 prompt →（组件 5，仅落地首步）target_assessment → VLM 出动作 →（组件 2）事前状态门放行/拦截 → 执行 → 像素 diff →（组件 3/4）noop 记账、签名归一循环检测、滚动穷尽 → reverse 校验。
黑名单/状态表均为 per-sub-task 生命周期，子任务切换时重置。

## 6. 验收

1. **无 key 单测**（仿 `tools/test_d18_aggregation.py` 风格）：状态表提取（含降级）、黑名单渲染与容差匹配、签名归一化（交替坐标滚动命中）、事前门（期望态命中/解析不出放行/disabled 拦截）。
2. **端到端**：桌面 10 条 + 移动 10-20 条重采，用已有审查口径（annotation.had_effect 机器信号 + 人工抽帧）算冗余率，对照第 2 节四项标准。

## 7. 风险与权衡

- 事前门误伤：期望态解析错误可能跳过必要点击 → 以"解析不出即放行"兜底，且 already_satisfied 步保留 reverse 校验复核。
- 状态表噪声：a11y 状态与真实 UI 不同步（动画/延迟）→ 状态表仅作 VLM 参考与事前门证据，FINISHED 事后校验仍是最终裁判。
- prompt 膨胀：状态表限 15 行、黑名单只列本子任务、穷尽提示单次注入（已有模式）。

## 8. 纯视觉采集（a11y 全部移除 + 图边语义主导，2026-07-07 定稿）

背景与决定：遍历侧已完全脱离 a11y（feat/visual-traversal）；用户决定采集端**彻底抛弃 a11y，不留双轨**。采集端 VLM 本已不看 a11y（D28 坐标流），移除的是全部幕后用途。连带约束：**采集只消费视觉遍历产出的图；旧 a11y 图批次不再支持，桌面端需用视觉遍历重新出图**。

### 8.0 组件 0：图边语义导航（主指引，新增）
诊断依据："强模型犯低级错"的主因之一是其世界先验压过弱观察（如坚信流量警告在 app 列表下方而反复滚动）。图是实测地图，用它替代先验猜测。
- 每步注入：当前页（视觉指纹匹配）→ 目标页 → **完整路径计划**，格式如"你在 [Settings 主页]；到目标 [Data warning & limit] 的路线：点『Network & internet』→ [Network 页] → 点『Internet』→ …"。按钮名与 bbox 取自图节点的 region 数据（视觉遍历图自带按钮名+框+点击边），不查任何活树。
- 现 `_build_nav_suggestion`（单跳 + a11y bbox）升级为多跳路径 + 图内 bbox。
- VLM 自由决策收窄到：图未覆盖的最后一跳、页内操作（设值/开关/输入）、路径失效时的就地恢复。导航段变成读地图。
- 路径失效处理：按路线点击后落地页与图预期不符（视觉指纹不匹配）→ 重新匹配当前页并重算路径；连续 2 次失配 → 放弃图导航，交回 VLM 自由决策并记 `graph_nav_lost`。

### 8.1 a11y 用途替换表（全部替换，无降级路径）
| 原 a11y 用途 | 视觉替代（复用 visual_traversal 栈） |
|---|---|
| 图状态匹配 match_live_state(elements) | 视觉指纹/visual_state 匹配（D15 分层匹配的视觉层转正为唯一路径） |
| 导航建议 bbox / 图回放按语义名定位活树元素 | **组件 0**：图内 region 数据直接给名字+框；图外元素用 VLM grounding（名字+类型+框） |
| 桌面窗口自愈（数 a11y 元素） | VLM 在动作调用中顺带出 `app_window: present/missing` label，missing 时走既有 maximize/relaunch 流程 |
| 滚动穷尽 `_visible_content_keys` | OCR 文本行集合作为内容键（视觉栈已有 OCR），逻辑不变只换键源 |
| 目标可见性检查 `_target_visible` | 组件 5 的 `target_assessment` label 已覆盖，删除 a11y 版本 |
| 组件 1 控件状态表（a11y checked/enabled） | 动作 JSON 强制多报 `target_state_observed: on/off/checked/unchecked/disabled/na`——VLM 必须先观察再动手；不再单独渲染状态表 |
| 组件 2 事前状态门（a11y 断言） | 比对 `target_state_observed` 与结构化期望态；已满足/禁用 → 拦截。**关键拦截前加裁剪复核**：把目标控件 bbox 裁小图单独问一次状态（防 CAP0579 式整屏看反），复核不一致以裁剪结果为准 |
| FINISHED 前置校验（a11y 状态断言） | 视觉版：对 checklist 各目标控件裁剪问状态，全绿才放行 FINISHED |
| 效果判定（像素 diff） | 保留像素 diff 作廉价初筛；复用 ClickEffectVerifier 判"效果是否符合意图"（抓像素变了但只是动画/无关变化的假有效） |

代码处置：`scenario_executor.py` 中 `filter_nodes_for_app` 等全部 a11y 调用点**删除**（非置空），`_a11y_step` 更名为 `_visual_step`；组件 3/4/5/6 本就不依赖 a11y，不受影响。

### 8.2 "辅助强模型少犯低级错"的设计原则（本节为全 spec 的统领）
模型犯低级错的根因是感知结构缺失，不是智力缺失。对应三维补齐 + 硬护栏兜尾：
1. **时间维**（它看不到上一帧）：每轮把上一动作的效果事实注入 prompt——"上一动作 CLICK(x,y) 无任何画面变化"、黑名单（组件 3）、滚动穷尽（组件 4）。
2. **空间维**（整屏看不清 toggle）：裁剪复核（组件 2）、`target_state_observed` 强制观察（组件 1）。
3. **地图维**（先验压过观察）：图边语义导航（组件 0）、目标可用性预检（组件 5）。
4. **概率尾**（非确定性）：签名归一循环检测、熔断换目标（组件 3/4）。
纠错信息必须是**点名的事实**（坐标、次数、路线），不是泛泛建议——两轮审查证明后者无效。

### 8.3 验收（替换第 6 节端到端部分）
- 无 key 单测增补：组件 0 路径计划渲染 + 失配重算、裁剪复核、OCR 内容键。
- 端到端：视觉图 + 纯视觉采集跑桌面 10 条 + 移动 10-20 条，指标同第 2 节（冗余率 <15%、假 complete=0、真 impossible 中位放弃步数 ≤3）；另记 `graph_nav_lost` 率（预期 <20%，过高说明图质量或指纹匹配需先修）。

### 8.4 风险
- VLM 状态误读：裁剪复核兜底；FINISHED 视觉校验仍是最终裁判。
- VLM 调用量上升：`target_state_observed`/`app_window` 并入现有动作调用零成本；裁剪复核仅在事前门要拦截与 FINISHED 校验时触发（低频）。
- 图覆盖不全/过时：组件 0 的失配重算 + `graph_nav_lost` 交回自由决策，采集不因图缺边而卡死。
- 旧 a11y 图不再可用：桌面批次需视觉遍历重新出图（用户已知悉此连带成本）。
