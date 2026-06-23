# scenario_executor.py — 场景执行器

> `gui_rewalk/src/core/scenario/scenario_executor.py`
> Phase 3: 在 VM 中执行场景，采集截图 + 动作轨迹

## 功能

连接 VM，逐步执行 Scenario 中的每个 step，采集 before/after 截图和 VLM 正向/反向推理结果。

### 执行流程 (每一步)

```
1. 正向推理: VLM 看截图 + a11y → 输出 thought + action
2. 执行动作: env.step() → 拿到 after 截图
3. 效果检测: 窗口区域 pixel diff (排除 top 30px taskbar)
   - 强度阈值 30, 最小变化像素 200 (光标噪声)
4. 反向推理: VLM 看 before+after → 语义标注
   - reverse_sub_instruction + reverse_analysis
5. 记录轨迹点
```

### Conditional 场景执行

- 遇到 `decision_point=True` 的步骤时，观察条件结果
- **两个分支都要采集**（不是只走一个）
- 流程: snapshot save → 走分支 A 采集轨迹 → revert → 走分支 B 采集轨迹 → delete snapshot
- VM snapshot save/revert/delete 实现双分支采集

### Snapshot 管理

- `revertToSnapshot` 后必须调用 `_wait_for_ready()` (restart VM + rebuild PythonController)
- PythonController 用 `osworld_reload`，**不是** `OSWorld.desktop_env.controllers.python`

## 修改历史

### Fix 5: float32 JSON 序列化崩溃 (2026-04-19)
- `_NumpyEncoder` 处理 np.floating / np.integer / np.ndarray

### Fix 6: 硬编码 default_app="setting" (2026-04-19)
- 传入 `default_app=graph.app_name` 避免先启动 setting

### Fix 9: SSIM no_effect 误杀 → pixel diff (2026-04-19)
- 问题: 全屏 SSIM > 0.99 误判 55% 步骤为 no_effect
- 方案: 窗口区域 pixel diff，排除 taskbar，强度阈值 30，最小像素 200
- 效果: no_effect 率 55% → 3%

### Fix 10: 反向推理 (2026-04-19)
- 新增 `SYS_REVERSE_INFERENCE` prompt
- `_reverse_inference()`: before+after 截图 → sub_instruction + analysis
- pixel diff 检测到变化时调用

### Fix 11: 采集质量四问题 (2026-06-16) — CAP002/003/004 暴露
复现脚本: `tools/_repro_had_effect.py` / `_repro_crash_detect.py` / `_repro_scroll_point.py`

- **B had_effect 误报 True**: no-change 分支显式写 `reverse_had_effect=False`/`reverse_step_completed=False`;`collection_writer.py` 缺省由 True 改 False,且 `changed_pixels<=200` 时按像素证据强制 had_effect=False(像素证据优先于 VLM 主观)。修正了 CAP004 unlock 没点成功却标"生效"、CAP002 崩溃后空跑全标 True 的问题。
- **A 崩溃检测+重试**: 新增 `_change_ratio()`(变化面积占比)与 `_looks_like_crash()`(剧变 ratio≥0.6 + 实时 a11y 元素≈0 双信号)。执行循环检测到崩溃→`_switch_app` 重启目标 app 重试当前 step(`max_crash_retries=2`),耗尽则标 `crash_aborted` 干净终止,不再空跑。CAP002 step0→step1 实测 ratio=0.954。
- **C 滚动作用点错位**: `_action_from_a11y_response` SCROLL 分支不再用 VLM 选中元素中心(常是顶部标题标签→点落 912,49),改用 `_content_scroll_point()` 取右侧内容面板中心、y 限制在标题栏以下。- **D 早停/完成判定过松**: SCROLL 无变化(滚到底)时调 `_target_visible()` 校验目标控件是否真出现;未找到则标 `target_not_found`、不记为完成,区分"滚到底"与"任务达成"。

### Fix 11+: 主动滚动提示 + 无匹配节点自由发挥 (2026-06-16)
复现脚本: `tools/_repro_scroll_hint.py`

- **主动 off-screen 提示**: `_offscreen_scroll_hint()` — step 开始时若目标不在可见元素、但在匹配节点的 `offscreen_targets` 里,直接在 sub-goal 前注入"目标在屏外,先向 X 滚动约 Npx"。把"agent 失败后自己推断该滚"变成"提前主动告知"。注入点在 `_a11y_step` 构造 prompt 处(`instruction_for_prompt`)。
- **无匹配节点 → 自由发挥**: `match_live_state` 没匹配到节点时,`_build_graph_context` 返回明确提示"无匹配图节点,依据截图和实时元素自行判断";`_build_element_list` 不挂语义注解;滚动提示也不触发。即图信息不可用时不硬塞、不误导,让 agent 基于实机自由决策。
- **元素列表设计说明**: 给 agent 的编号列表始终用**实机当前可见元素**构建,图节点信息仅作 `[semantic=;category=;meaning=]` 注解合并,`[i]` 索引永远指向实机真实元素(坐标实时),避免用过期图坐标。

### Fix C-2: SCROLL 坐标嵌套契约不匹配 (2026-06-16) — 滚错板块的更本质根因
- **现象**: 即便 Fix C 算对了内容区中心,滚动仍可能落在错误板块(如左侧栏)。
- **根因**: executor 的 SCROLL 把坐标放在 `parameters.point.{x,y}`,但两个底层控制器都读**平铺** `parameters.{x,y}`:
  - 桌面 `osworld_reload.execute_gui_action`: `if "x" in parameters: pyautogui.moveTo(x,y)` 再 scroll —— 嵌套导致判 False,**moveTo 被跳过**,滚在光标上次位置。
  - 移动 `android_controller._scroll`: `params.get("x", w//2)` —— 取不到则**回退屏幕中心**。
- **修复**: SCROLL `parameters` 改为平铺 `x`/`y`(保留 `point` 兼容),对齐 traversal 端(traversal.py:10126)一直用的平铺约定。底层本就是"先 moveTo 再 scroll",传对坐标即可,**无需额外 hover**。

### 待改进

- [ ] 反向推理需要实测验证效果
- [ ] 可考虑红框标注点击位置 + 放大裁剪区域
- [ ] Fix 11 A/C/D 需在 js1 服务器跑真实 setting scenario 端到端验证(B 已离线回归通过)

### Fix 12: prompt 元素列表精简 + 坐标区域 grounding (2026-06-17, D22)
配合调试台桌面验证，针对 prompt 噪声 + 重名/无名元素无法 grounding 两个真问题。
- **去掉遍历阶段 category + 模板 meaning**: `_build_element_list` 原把图节点元素的
  `vlm_category`/`vlm_reason` 注入列表。实测 `vlm_reason` 是遍历阶段 VLM 给一批同质
  导航项打的**批量模板**（21 个导航项共用一句 "Navigates to a distinct settings
  page."，来源 `llm_unseen_candidates[].reason`），对执行是纯噪声。现仅保留逐元素的
  `vlm_semantic_name`（且仅当与可见 label 不同时），如 hamburger menu button。
- **去掉 known_node_local_functions**: `_build_graph_context` 删除该块（同样是遍历内部
  信息），只保留 `current_page` 摘要 + `known_navigation_controls`。
- **加坐标 + 区域标签**: `_build_element_list` 每行改为 `[i] role: "name" @(x,y,region)`。
  region = titlebar(cy≤7%H) / sidebar(cx≤18%W) / content。解决两个同名 "Network"
  （`@(1116,49,titlebar)` 页标题 vs `@(205,96,sidebar)` 侧栏项）、三个 "Forward"、
  多个无名按钮无法靠 label 区分的问题。新增可选 `screen_size` 参数（执行器用
  `screen.size` 实测截图分辨率，调试台用截图 size，移动端取不到则只显坐标不显 region）。
- **加坐标动作出路 + 收紧 IMPOSSIBLE**: `SYS_A11Y_ACTION` 开头说明"列表里没有想点的
  元素时，看截图直接用 x/y 坐标动作，不要因为列表缺失就 IMPOSSIBLE"；CLICK 等动作支持
  `element_id` 或 `x`/`y` 二选一。
- **AT-SPI 全 unknown 故障 + revert 修复**: 调试期间 VM 的 a11y 树退化成 2468 个
  `<unknown>`（所有应用 role 解析失败 → `_find_app_subtree` 找不到 setting → 元素/prompt
  全空，图匹配只能视觉回退）。重开应用救不了（服务层故障）。`vmrun revertToSnapshot
  init_state` + 重启 VM 恢复（标签变回 application/panel/label）。记入 debugging.md。

### Fix 13: 采集质量第二轮 — 图软提示/终止步/runtime回填/episode隔离 (2026-06-23, D27)
逐条看 L001-L020 桌面长链轨迹定位 5 组根因。详见 design_decisions.md D27。
- **A 图改软提示, VLM 全决策**: `enable_graph_nav` 默认改 `False`(构造器 + run_capability_collection
  `--enable_graph_replay` opt-in)。退役 `_graph_navigate` 强制确定性点击(产出空 thinking 的
  "导航: 点击 X" 步, L006 连点 Printers 6 次)。图最短路径下一跳改由 `_build_nav_suggestion`
  以软提示注入 prompt(已存在, 与 enable_graph_nav 无关), 并强化措辞: 直接在侧栏找到该元素点击,
  **不要用搜索框找、不要乱逛**(治 L004 乱点 12 步)。每步都由 VLM 出动作 + CoT。
- **B 必须做完 + 显式终止 + 存末帧**: 新增 `_finalize_task`(末子目标后驱动到确定终止态):
  `_verify_task_complete`(VLM 看当前屏判 complete/incomplete/impossible, 强调"到对页≠做完");
  incomplete 则再给至多 `_FINALIZE_MAX_ROUNDS`(=3) 次 VLM 动作收尾; 末了 `_append_terminal`
  追加显式 FINISHED/IMPOSSIBLE 步, 其帧是 settle 后的真·动作后截图 → collection_writer 拷成
  final.png。`execute_scenario` 的 `final_status` 改由终止步判定(FINISHED 且非 uncertain 才
  complete; 否则 incomplete/impossible), 修 L003 假 complete。conditional 路径保持旧逻辑。
- **C runtime 现场选 + 回填指令**: inline 捕获条件放宽(current_value=="<runtime>" 也算);
  新增 `_ensure_runtime_value_resolved`(子目标做完若没捕到值, 单独 VLM prompt 读回屏上具体值,
  如壁纸名/缩放%); collection_writer 把 resolved_value 同时回填 params **和指令文本**, 落盘前
  护栏: 残留 `<runtime>` → `runtime_unresolved=True` + final_status 降级 incomplete。修 L010。
- **E episode 间隔离**: 新增 `reset_environment()`(provider-aware: vmware/virtualbox/docker
  走 `_revert_to_snapshot()`+`_wait_for_ready()`, android no-op)。run_capability_collection 每条
  episode 前 revert 到 init_state(`--no_episode_reset` 关)。修 L12+ "截图过分巨大"真因=L010 开了
  屏幕放大镜(Zoom)泄漏到后续所有 episode(像素仍 1920×1080, 桌面放大渲染)。
- 指令具体化(D 组)在 capability_instruction_gen.py: prompt 要求每子目标含确切页面+操作+取值,
  禁"打开X详细设置界面"含糊动词, 每个 capability_ref 都要有对应可执行子目标(不丢 L003 第三段),
  能事前定的值写死、少用 `<runtime>` 占位符。
- 纯逻辑单测 `tools/test_d27_logic.py`(无需 VM): runtime 回填/护栏/多槽顺序 + `_parse_json_object` 全 PASS。
- **真机验证(2026-06-23 Qwen)**: L001/L008/L012 跑通; A(无空导航步)/B(显式FINISHED+末帧)/E(每条revert)✓。
  C 真机暴露 bug 并修复: capability_ref slot 常为空(slot 名只在 ins.runtime_slots)→ `to_scenarios` 补 slot;
  inline capture 滤导航点击噪声(只认候选值/TYPE); 新增 `_resolve_runtime_on_final`(任务末对最终屏读回
  runtime 值挂 terminal.resolved_runtime); collection_writer 合并。重跑 L012: 光标大小=Default 回填指令+params, 无残留。
- **Qwen 支持配套**: `_a11y_step` 传真实 screen_size 给 `_action_from_a11y_response`(Qwen 0-1000 坐标÷1000×真分辨率);
  run_capability_collection `use_ark` 跟模型(Qwen→DashScope)。查看用 `tools/view_trajectory.py <collection目录>`。
