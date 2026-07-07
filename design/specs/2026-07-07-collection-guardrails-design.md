# 采集执行器三层防线设计（2026-07-07，方案 A）

状态：设计已由用户确认（2026-07-07），待实现计划。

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
