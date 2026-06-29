# 视觉主导遍历模块 (visual_traversal)

## 功能说明

路 B 视觉主导遍历：输入纯截图，用 VLM + OmniParser 识别并命名按钮，
视觉哈希做状态去重，像素坐标直接点击，**全程不依赖 A11y 树**。

这是与现有 `traversal.py`（a11y 主导）**平行**的独立模块，不修改任何既有文件。

## 设计动机

现有按钮识别完全依赖 A11y：元素提取、`state_id`、`global_uid`、回溯全部扫 a11y 树。
痛点：a11y 里 `name=""` 的哑按钮（toggle、纯图标、Logs 侧栏 label）探不到；
OmniParser/`GUIDecorator` 接线已存在但从未被决策回路调用（空转）。

用户指令：完全摆脱 A11y，改动不影响现有框架，全部落在新建文件。

## 文件结构

```
src/core/visual_traversal/
├── __init__.py            # 导出 VisualPerception/VisualStateRegistry/...
├── visual_perception.py   # 感知层：截图→YOLO→SoM编号→VLM统一命名→VisualElement
├── visual_state.py        # 视觉身份：state_id(pHash+SSIM) + element uid(区域指纹)
├── visual_backtrack.py    # 视觉回溯：Escape → VLM找返回键 → 硬重启回放
├── visual_engine.py       # BFS 主循环（纯视觉）
└── artifacts.py           # 产物写盘（StateGraph 兼容 layout）

run_visual_traversal.py    # 入口（含 --perception-only 单图验证模式）
run_visual_calculator.ps1  # 启动脚本
```

## 复用的现有接口（import-only，不修改）

| 能力 | 来源 |
|---|---|
| YOLO检测/去重叠/caption | `gui_rewalk.env.utils`: `predict_yolo` / `remove_overlap_new` / `get_parsed_content_icon` / `get_yolo_model` |
| 状态图 | `StateGraph.add_state/add_transition/save`（`state_type="visual"`，原生支持 `visual_fingerprint`）|
| 视觉哈希 | `StateGraph.compute_visual_state_id`（pHash）/ `compute_visual_fingerprint` |
| SSIM | `gui_rewalk.src.core.reverse.image_ssim_calculator.get_image_ssim` |
| VLM | `GUIGenAgent.predict_mm(prompt, [ndarray])` |
| VM I/O | `DesktopGUIGenEnv.step(action_dict, pause)` / `_get_obs()` / `controller.get_screenshot()` |

## 关键设计

- **命名 = VLM 统一命名**：检测框画 SoM 编号 → 整图交 VLM → 返回 JSON
  `[{"id","name","type","interactive"}]`；VLM 没覆盖到的框用 Florence-2 caption 兜底。
- **点击 = 像素坐标**：`execute_gui_action` 的 CLICK 直接吃 `(x,y)` 喂 pyautogui，
  执行层本就不经 a11y，这是路 B 成立的基础。
- **状态去重**：pHash 距离 ≤5 视为候选同态，再用 SSIM≥0.85 复核才合并。
- **元素身份**：`compute_element_uid` = 元素区域 pHash + 3×3 网格 zone，替代 a11y `global_uid`。
- **危险元素**：名字含关机/重启/注销/格式化/删除等词的元素跳过点击（`DANGER_WORDS`）。
- **回溯三层**：Escape → 在已命名元素里找 back/返回/关闭控件点击 → 硬重启回放
  `action_path_from_root` 坐标序列；每层后 SSIM 验证是否到达目标态。

## 验证

1. 感知层单测：`--perception-only --image <png>`，看 `som_labeled.png` 框覆盖 + `elements.json` 名字。
2. 纯视觉点击连通性：跑 calculator，`max_states=5`，确认坐标点击真能进子页面（路B成败关键）。
3. 状态去重：检查 graph.json 无同页面重复建节点。
4. 回溯：看日志确认点完一页能返回父页继续 BFS。
5. 产物兼容：用现有 `trajectory_composer` 读 graph.json 跑通。
6. 回归：`git status` 确认现有 traversal.py/app_filter.py/state_graph.py 未改。

## 修改历史

- 初版：建模块骨架，感知/状态/回溯/引擎/产物五件 + 入口脚本文档。VLM统一命名、BFS全覆盖、一步到位完整回路。
- 接入 OCR：`detect()` 由纯 YOLO 改为 YOLO+OCR（对齐官方 OmniParser——官方本体不含 OCR 模型，
  顶部无条件 `import easyocr` + `from paddleocr import PaddleOCR`）。实测设置页 YOLO 56 框 → YOLO+OCR 78 框，
  多出的 22 个是左侧导航菜单这类纯文字入口。去重分析确认无重复/高IoU/嵌套框。
  - OCR 引擎可配：`ocr_engine` = easyocr(默认，对齐官方) / paddleocr；`ocr_languages` 默认 en+ch_sim。
  - 懒加载 reader（比官方模块顶部初始化更克制，不用 OCR 时不占内存）。
  - 命令行：`--no_ocr` 关 OCR、`--ocr_engine`、`--ocr_lang`。
  - 命名兜底链：VLM 统一命名 → OCR content（文字入口）→ Florence-2 caption → 空。
  - 分析脚本：`tools/compare_yolo_vs_omniparser.py`、`tools/analyze_box_dedup.py`。
- 加视觉筛选层 `visual_filter.py`（截图版 app_filter.py），与 a11y 版逐条对齐：
  - ① App 窗口裁剪：VLM 返回主窗口框，中心在框外的（Dock/状态栏/桌面）丢弃。
  - ② 活动表面/模态收窄：VLM 返回 `is_modal` + 模态框 bbox，检测到模态时裁剪用模态框
    （对齐 a11y `_pick_active_surface`：有模态框只探模态框，背后菜单不点）。
  - ③ static 文字过滤：VLM 每元素 `category`，纯展示 `static` 不进 BFS 待点队列。
  - ④ 窗口装饰排除：VLM `category=chrome` + 名字匹配（关闭/最小化/最大化）跳过，避免误点关窗。
  - 全部信号来自**同一次** VLM 命名调用（window+is_modal+modal+category），不增加 API 调用。
  - `detect_and_name(apply_filter=True)` 默认过滤；`=False` 保留全部（标注/检视用）。
  - 标注脚本 `tools/annotate_buttons_on_nodes.py` 用颜色展示过滤决策：
    黄=活动表面框，灰=窗口外，红=chrome，紫=static，绿/蓝=保留(vlm/ocr)。
  - 与 a11y 的本质差异：a11y 靠 `st:modal/active/focusable/sensitive` 语义属性，视觉靠 VLM 判断
    + 几何裁剪（2% margin 容错），非 100% 精确但实测带模态框复杂页行为正确。
- 对齐 a11y 四分类（dangerous/shallow/navigation/display），复用 graph_prompts.py 的权威定义：
  - VLM 命名时为每个元素返回 category（四选一），替代原 control/nav/input/static/chrome。
  - **navigation**=可能开新界面→**点**（唯一可点类，OCR 文字入口默认归此）。
  - **shallow**=页内可预测操作（计算器数字/调值/复制等）→**跳过但记录**为 node_local_functions
    （对齐 a11y，写进 state_meta.json，"只发现功能不执行"）。
  - **dangerous**=关机/重启/注销 + 删除/重置/格式化/安装/保存应用/权限开关→**绝不点**。
  - **display**=纯展示只读→跳过。
  - 名字安全网 `_DANGER_NAMES`：即使 VLM 误判，名字命中删除/清空/格式化/最小化等也强制 dangerous
    （防御纵深）。cancel/取消**故意不在**网内——关对话框是安全的回溯正道。
  - 引擎 `_register` 把 shallow 的 node_local_functions 传给 artifacts 写盘；BFS 只点 navigation。
  - 标注脚本颜色改为四分类：绿=navigation(点)、红=dangerous、橙=shallow(记录)、紫=display、灰=窗口外。
  - 实测 Trash 模态框：Empty Trash 正确标红 dangerous 不点，Cancel 归 navigation 可点关窗，
    背后设置项窗口外变灰——完全符合"只发现页面、不执行危险功能"。

## 2026-06-27 应用焦点守卫 AppFocusGuard（治"离开目标 app 仍记节点"）

**问题**（android_calculator it0 实测）：纯视觉引擎**没有应用焦点保护**。一旦某次点击/崩溃
把画面带出目标 app（安卓桌面/启动器、最近任务、电源菜单、崩溃弹窗、或切到另一个 app），
引擎照样把这些**离 app 画面注册成图节点**继续探索——正是 a11y 遍历产出的那种垃圾节点。
日志现象：注册出 `0 clickable, 0 node-local` 的空节点（桌面/加载页感知不到可点元素），
`landed_on_target_app=false`。app 名写错时还会在桌面乱走（曾观测）。

**修复**（最通用、惠及所有 app，不是单 app hack）：新增第 4 个 in-traversal VLM 角色
`AppFocusGuard`（`visual_agents.py`）——一句 `predict_mm` 判"当前画面是否仍在目标 app 内"。
判离开的情形：启动器主屏 / 最近任务 / 通知栏快捷面板 / 电源菜单 / 崩溃无响应弹窗 /
完全不同的 app；**app 内部子页/设置页/对话框仍算 on_app=true**（不误杀正常深入）。
VLM 出错/不可解析时**fail-open**（默认在 app 内），避免抖动阻断正常探索。

引擎接线（`visual_engine.py`）：
- 新增 `_ensure_on_app(obs) -> (obs, relaunched)`：守卫报告离 app 时调用 `relaunch_fn`
  （android = `startup_reset_app` 重新拉起目标 app）重新观测，最多 `MAX_RELAUNCH_ATTEMPTS=3` 次
  防死循环。**离 app 画面永不进 `_register`，故永不成节点**。
- 三个观测点全部过守卫：初始 obs、每次点击 `env.step` 之后、回溯落地之后。
- 点击/回溯触发 relaunch 后画面回到 **app 根**，那条点击路径已不再通向此处 →
  以空 path 在根注册、**不记误导边**（标注"此按钮退出了 app，恢复回根"语义）。
- 开关 `focus_guard_enabled`（默认 True）；`agent is None` 或无 `relaunch_fn` 时自动旁路。

意义：兼顾**崩溃韧性**（崩了自动重拉接着探）与**节点纯净**（不再混入桌面/别的 app/电源菜单），
对齐 PROJECT_GOAL "no garbage / off-app nodes"。代价：每个观测点多一次 VLM 调用（fail-open）。

### 2026-06-27 — 焦点守卫改 fail-CLOSED：重拉失败时拒绝注册离 app 画面 + 不可拉起即中止

**问题（android_calculator iter2 暴露，环境层根因 + 代码层缺陷）**：
该 AVD 上 **未安装** `com.google.android.calculator`（`pm list packages | grep calc` 空），
`startup_reset_app` 每次都失败（monkey "No activities found", pm clear exit 1），
遍历起步落在 Pixel 启动器主屏。iter1 的 AppFocusGuard **正确**检出 62 次 OFF-APP 并触发重拉，
但 app 根本拉不起来 → 重拉全失败 → 旧的 **fail-OPEN** 路径在 `MAX_RELAUNCH_ATTEMPTS=3` 耗尽后
**照样把离 app 画面注册成节点** → 产出 12 个空 page_name / 0 边 / action_counter=0 的
启动器/拨号垃圾节点，且因每步都重拉失败而空转约 55 分钟才被人工杀掉。

**修复（commit 2ef33641，通用，惠及所有 app 的崩溃/不可拉起场景）**：
- `_ensure_on_app` 返回三元组 `(obs, relaunched, on_app)`。`on_app` = 最终画面是否真的在目标 app 内；
  重拉耗尽后仍离 app → `on_app=False`。
- 三个观测点（初始 / 点击后 / 回溯后）：`on_app=False` 时 **不再 `_register`**（fail-CLOSED，
  彻底杜绝垃圾节点），并累加 `off_app_streak`。
- 初始观测就 `on_app=False` → 直接中止（app 启动即不可达，连一个节点都不建）。
- 连续 `MAX_CONSECUTIVE_OFF_APP=3` 次离 app → 判定"此机上 app 不可拉起"，中止遍历（不再空转 55 分钟）。
- `run_visual_traversal.relaunch_fn` 透传 `startup_reset_app` 的失败并 warning（崩溃/未安装/包名错可见）。
- 避免守卫多花一次 VLM：循环内复用上一次 `on_app(shot)` 结果，`attempts==0`（一进来就在 app 内）零额外开销。

**注意**：android_calculator 在该 AVD 本身的问题是环境层（app 未装），需装 APK 或改指向已装 app
（android_dialer / android_clock / android_contacts）才能真正验证视觉引擎；本次修复让引擎面对
任何"拉不起来的 app"都干净中止而非产垃圾节点。

### 2026-06-27 — 三项通用框架修复：页内滚动聚合 + 广度优先 BFS + 落帧 settle

**动机（android_settings 逐眼评审，惠及所有长列表/多页 app）**：visual 引擎只看**首屏 viewport**，
长列表页（设置/时钟/联系人/短信）折叠线以下的功能行（Display / Sound / Storage / System /
About phone…）永远不进 BFS 队列；且引擎**深度优先**——点开一行就一路钻到底（Apps>App-info>
Permissions>逐 app 权限）才回头，导致 max_states 预算被一个子树吃光，主页广度饿死；另有两个节点
截图卡在键盘滑入/转场，分辨率/清晰度不一致，弱化 pHash state-id。

**修复（全部通用、桌面零影响）**：

1. **页内滚动聚合 `_scroll_aggregate`（visual_engine.py，最高杠杆）**：注册**新**节点时，从首屏起
   向下 swipe、重新感知、用 `ElementMatcher`（visual_state.py 既有，按外观 pHash 近似去重）只累加
   **真正新增**的可点元素，直到 viewport 连续 `SCROLL_PATIENCE=2` 帧不变（到底，吸收单帧抖动）或
   `MAX_SCROLL_STEPS=8` 上限，然后滚回顶部复位。镜像 a11y 的 D18/D20 聚合，但纯视觉。每个折叠线以下
   元素记录 `scroll_steps`（从顶部下滑几次才可见，VisualElement 新增字段）。
   - **可点性闭环**：点这类元素前先 `_scroll_to_steps` 滚回它可见处（其 center 在该滚动位有效），
     并把这些 swipe 记入 `action_path`，使 hard-reset 重放能再次抵达折叠线以下的节点。
   - 仅 `vm_platform=="Android"` 启用（触屏 SWIPE 语义）；桌面滚轮语义不同，路径保持不变。

2. **广度优先 BFS（visual_engine.py 主循环）**：点开子页、记录边后**不再**把 `current_id` 切到子页
   深钻，而是 `backtrack_to` 回父页继续点它**剩余的行**（子页已 enqueue 进 FIFO 前沿，稍后按
   最浅优先出队探索）。直接铲掉评审 #1 根因"深度优先吃光预算"。回溯走既有三层（escape/back/hard-reset），
   多数"开页→返回"在便宜的 tier0/1 解决。父页探尽后才下降/出队。

3. **落帧 settle `_settle`（visual_engine.py）**：动作后轮询截图，直到连续两帧 pHash 稳定
   （Hamming ≤ `VIEW_STABLE_DISTANCE=4`）或 `SETTLE_MAX_POLLS=4` 超时，再把该帧当 canonical 注册。
   清掉键盘滑入/转场的瞬态帧，保证节点截图与 state-id 是稳定、统一分辨率的视图。初始观测与点击后均 settle。

**开关**：`VisualTraversalEngine(scroll_aggregate=True, settle=True)`，`run()` 同名透传；
`scroll_aggregate` 经 `vm_platform` 自动只在 Android 生效。改动文件 visual_engine.py、
visual_perception.py（VisualElement.scroll_steps）。本地 + deploy-asr 双端 ast-parse 通过。

---

## 2026-06-27 — ROUND 0 深层瓶颈修复（backtrack / over-split / focus-guard / launch / tab-bar）

上一轮并行 sweep（budget 50）逐眼复核暴露 5 个深层瓶颈，本轮全部处理（feat/visual-traversal）：

1. **回溯可靠性（最高杠杆，visual_backtrack.py）** — 评审 #1 根因：单次 escape 退不回多层父页 →
   状态被标 unreachable、BFS 前沿早死，settings 卡在 ~18。
   - Tier 0 改为 `_tier_back_stack`：连续按 **BACK 最多 `MAX_BACK_PRESSES=6` 次**，**每按一次就 SSIM 核对到达**，
     沿任意深度返回栈爬回父页（Android 上 escape→KEYCODE_BACK，对应 a11y 的 mobile_ops MAX_BACK_PRESSES）。
     并加 **already-arrived 短路**（self-loop / 幂等回溯时不白按 BACK 退出页面）。
   - Tier 2 hard-reset 改 `_replay_once` + **整段重放最多重试 2 次**（单次瞬态误点/动画可由干净二次 relaunch+replay
     恢复，便宜过整棵子树判 unreachable），到达仍 SSIM 校验。
   - 公共 API 顺序：Tier0 back-stack → Tier1 VLM back 控件 → Tier2 hard-reset。

2. **PageIdentityJudge 过分裂（评审 #2，visual_agents.py + visual_state.py）** — 瞬态浮层/动画帧/弹窗背景变暗
   把同一功能页裂成多个节点、吃预算。
   - `_PAGE_IDENTITY_PROMPT` 显式要求**忽略**：动画中间帧、tooltip/气泡/Toast/筛选 chip/高亮/加载圈、
     **弹窗背后的背景变暗蒙层**、软键盘弹收/光标/滚动条；判定原则=去掉瞬态层后标题+主控件集合+可执行操作一致即 same=true。
   - `VisualStateRegistry.LOOSE_DISTANCE` 18→**28**（背景整体压暗/全宽浮层把 pHash 推到 ~20-26，旧 18 截断使这些重复页
     根本到不了 judge），`LOOSE_TOPK=4` 限制每次最多送 judge 的候选数，避免稠密图每节点一次 VLM。

3. **AppFocusGuard 漏放系统/谷歌屏（评审 #3，visual_agents.py + visual_engine.py）** — OS 权限弹窗、Google/GMS
   登录同意屏被当 app 内对话框登记成节点。
   - `_APP_FOCUS_PROMPT` 新增两类 **off-app**：安卓系统级权限请求弹窗（允许/拒绝/仅这次…）、Google/GMS 账户登录/
     同意屏；并保留例外：app **自己**绘制的子页/对话框仍 on_app=true。
   - `_ensure_on_app` 在重启前先**按一次 BACK 廉价 dismiss** 浮层并复判，成功则原地继续（不丢位置），失败才走 kill+relaunch。

4. **files=0 / messaging 空（评审 #4，env/android_controller.py）** — 根因：`monkey -c LAUNCHER` 对无 launcher
   activity 的包（AOSP DocumentsUI 等）静默失败，旧 `launch_app_android` 恒 return True → 实际停在桌面 →
   focus-guard 0 节点中止。
   - `launch_app_android` 现**核对前台包**（`current_activity` 含 package 才算成功）；失败则 `is_package_installed`
     快速判未安装；已安装但没起来则 `cmd package resolve-activity` 解析真正 launchable 组件并 `start_activity` 重试；
     如实返回成败（未安装/无 launchable activity → 上层报 "not installed/launchable"，不再伪 0 节点）。
   - 新增辅助 `is_package_installed` / `_resolved_launch_activity`。

5. **底部 tab x 偏移（评审 #5，visual_engine.py）** — clock 的 Alarm tab 因 YOLO/OCR box center 横向漂移点偏。
   - 新增 `_tabbar_center`：元素落在底部带（y≥`TABBAR_BAND_FRAC=0.86`H）且同排（y 差≤`TABBAR_ROW_TOL_FRAC=0.06`H）
     有 ≥2 个均布兄弟时，把点击 x **吸附到屏宽均分的 segment 中心**（按 x 排名取第 k 段中心），y 取整排均值；
     吸附位移 >0.18W 则放弃（不信任该排假设，保留原 center）。通用：不含任何 app 专属常量，非 tab 点击为 no-op。
   - 屏幕尺寸由 `_screen_wh` 直接读截图像素（与元素 box 同坐标空间，规避逻辑/物理分辨率不一致）。

**改动文件**：visual_backtrack.py、visual_agents.py、visual_state.py、visual_engine.py、env/android_controller.py。
本地 + deploy-asr 双端 ast-parse 通过。

---

## 2026-06-27 — BFS frontier infinite-loop on unreachable backtrack target (评审 #1 连带 bug)

**现象（android_dialer v0 round 0, console 5578）**：遍历早早探完 dialer 5 个可达页（Favorites/
Recents/Contacts/Dialpad/Search），随后**死循环**：`_dequeue_with_work` 反复回传同一节点
`ab6b6b4b4949494b` → `backtrack_to` 每次失败 → `mark_unreachable` → 下轮再次回传同一节点。约 110s/轮，
把整个 action budget（200）耗在一个不可达节点上，BFS 永不前进、永不自然结束。

**根因**：`_dequeue_with_work()` 只 **peek** `self._bfs_queue[0]`，当该节点仍有 unvisited candidate 时
直接 return 而**不出队**。`mark_unreachable` 仅在 graph node 上置 `unreachable=True`，既不弹出队列、也不把
candidate 标 visited。于是 backtrack 失败后该节点仍居队首且仍有未访问候选 → 被无限重选。

**修复（visual_engine.py，两处）**：
1. backtrack 失败分支：`mark_unreachable(nxt)` 后把该节点**逐出 BFS frontier**（队首则 popleft，否则 remove）。
2. `_dequeue_with_work`：循环里**跳过已标 `unreachable` 的节点**（popleft 后 continue），防止其仍埋在队列深处时被再次 peek。

**改动文件**：visual_engine.py。本地 ast-parse 通过；scp 到 deploy-asr 同路径后再 ast-parse 通过。

---

## 2026-06-27 (round 1) — backtrack arrival robustness + global fail budget + focus-guard overlay tightening

round 0 修了五个已知瓶颈但 by-eye 复查仍不达标：settings 卡 13 节点（backtrack 失败 10 次），
contacts 死循环（56 次 backtrack 失败 / ~60min，graph.json 一字未写）。本轮针对**最高杠杆的
backtrack 可靠性**继续加固，并补两条防线。

1. **backtrack 到达判定语义化（评审 #1 最高杠杆，visual_backtrack.py）** — 真因：父页（如 settings
   主页）登记后其**实时数据已变**（不同的取值、列表多了一行），严格 SSIM≥0.85 永远确认不了到达，
   即使我们其实已经回到该页 → 标 unreachable → frontier 死。
   - `VisualBacktracker` 新增可选 `same_page_fn`（= 引擎的 `PageIdentityJudge.same_page`）。`_arrived`
     在 SSIM 不足时回退到**语义同页判定**：把当前帧与目标截图交给 VLM 判"是否同一功能页"，是则算到达。
     只在 SSIM 临界失败路径上触发，单次 VLM，开销可控。
   - 新增可选 `on_app_fn`（= 焦点守卫 `on_app`）+ `_left_app`。Tier 0 `_tier_back_stack` **越界守卫**：
     某次 BACK 把我们带出 app（桌面/最近任务）立即停止再按 BACK（再按只会更深入系统），改交下一 tier
     （back-control / hard-reset）。避免 Tier 0 越过父页冲进 launcher 后被迫昂贵 hard reset。

2. **全局 backtrack 失败预算 + 卡死即时落盘（visual_engine.py）** — contacts 那种"设备上 app 反复拉
   不起来"会产生无界的慢失败串。
   - 新增 `MAX_BACKTRACK_FAILS=12`：累计失败达阈值即**干净收尾**（不再耗满 wall-clock）。
   - backtrack 失败分支每次都 `graph.save()`：卡死的设备也能产出部分结果（修 contacts "graph.json 一字
     未写"——原 save 只在 action 自增 / 干净结束时触发，而 backtrack 循环二者都不触发）。

3. **焦点守卫收紧系统权限浮层（评审 #3，visual_agents.py）** — dialer 把一帧带系统定位权限弹窗的
   Search 页登记成了节点（`ca6a1235`）。`_APP_FOCUS_PROMPT` 明确：**哪怕目标 app 页面在权限/同意弹窗
   背后隐约可见，只要画面出现系统权限/同意浮层（居中小卡片 + Allow/Deny/While using the app/Dismiss +
   一两句说明），就一律 on_app=false**——该帧被系统浮层污染，引擎先关掉再重新观察底层干净页，绝不登记。

4. **files/messaging launchable 解析回退 MAIN（评审 #4，env/android_controller.py）** —
   `_resolved_launch_activity` 原只 resolve LAUNCHER category。部分 AOSP/Google 包（DocumentsUI "Files"、
   某些 Messaging 构建）只暴露 MAIN activity 无 LAUNCHER → LAUNCHER-only resolve 返回空被误判放弃。
   改为先 LAUNCHER 再退回**无 category 的 MAIN resolve**，recover 这些包。

**改动文件**：visual_backtrack.py、visual_engine.py、visual_agents.py、env/android_controller.py。
本地 + deploy-asr 双端 ast-parse 通过。

## 诊断 (2026-06-27, diag0 run, 小克): broad-but-shallow 真因

诊断对象: result_visual_settings_diag0/android_settings_20260627_193019 (21节点/24边/14死端, 跑到 action 50/180 仍在跑, ~85s/action)。

**根因1 (HIGH) — 滚动后坐标失配, 顶层category点错页**: `_scroll_aggregate` 聚合时把元素 center 记成各 scroll_step 当时的视口像素 y。但「restore canonical top」只回滚 `steps` 次, home 注册期实测 10 次下滑 vs 7 次上滑→页面停在底部 (saved screenshot=顶部 Network@y797, som_labeled=底部 Safety/DigitalWellbeing)。点 "Network & internet"(411,797) 实际打开 Digital Wellbeing(日志 page-identity same=False 实锤)。home 探了~20个category只生成7条边, 标签错乱(grid/Privacy icon/Battery)。→ 顶层category大量点错/自环, 子树never生成。修: 注册的 canonical screenshot 必须是聚合用的同一帧(顶部); 点击 below-fold 元素时用「滚到该元素可见后重新感知拿当前帧坐标」而非回放旧 center; 或干脆放弃 scroll-aggregate 改逐屏注册独立 state。

**根因2 (HIGH) — explorer 过早 done + done 抹掉全部候选**: visual_engine.py:620 `done` 分支把剩余 candidates 全 `visited=True` 永久弃。日志 explorer 在 home 仍有 Safety&emergency/Digital Wellbeing/Google/System/Tips 未探时判 done。这些真category就此 0 边。修: done 不抹候选(只记一次, 下次revisit再问); 或 done 前强制要求 explored 覆盖 candidate 名集合才允许。

**根因3 (MEDIUM) — 跨页 ExplorationMemory 按 name 全局剪枝**: `mem.is_explored(name)` 命中即把所有同名元素标 visited(engine:500)。Settings 大量重复/泛名("Settings"/"Back"/""/icon/"1"), 一处点过→他页同名全剪→子页候选塌缩成死端。修: 全局 dedup 只对真正导航类共享控件(Back/Home)生效, 普通 category 名按 (state,name) per-page 维度。

**根因4 (MEDIUM, 放大器) — 每动作10次VLM, ~85s/action**: 512 次 DashScope / 50 action。scroll-aggregate 每滑一屏 detect_and_name(YOLO+VLM naming), backtrack tier 每次 re-perceive, page-identity 199 次。72分钟才28%预算→死端多半是「已注册未出队」。修: 缓存 perception 结果(同 state 不重 detect); backtrack 优先纯 SSIM/pHash 不调 VLM; scroll-aggregate 上限收紧。

**根因5 (LOW) — relaunch 总失败**: "did not appear within timeout" x58, hard-reset replay 经常落不到 target, 但被 page-identity「same=True(只是滚动位置不同)」放行→回放后页面滚动态错位, 叠加根因1。

## 2026-06-27 — broad-but-shallow 三项治本修复 (根因1/2 HIGH + 根因3 MEDIUM)

针对上面 diag0 诊断的 HIGH/MEDIUM 根因落地修复（全部通用、惠及所有 app，桌面零影响）。
改动文件 `visual_engine.py`、`visual_agents.py`。

**根因1 (HIGH) — 滚动后坐标失配 (visual_engine.py)**：聚合用的 canonical screenshot 是顶部帧，
每个 step-0 元素 center 持有顶部视口 y；但旧「restore top」盲滚 `steps` 次上滑（down/up 单次行程不等→
复位不全），页面停在中部/底部 → 点顶层 category 的 stored center 打到当前 y 处的另一行（实测点
"Network & internet" 打开 Digital Wellbeing）。
- **复位改 pHash 校验**：新增 `_scroll_back_to_top(top_view, down_steps)`——记录注册时的顶部帧 pHash，
  向上滑直到**实时帧 pHash 匹配顶部帧**（预算 `down_steps+3` 有界防挂），而非盲数次数。
- **点击 below-fold 元素改用 live center**：新增 `_live_center_for(elem, obs)`——`_scroll_to_steps` 滚到
  该元素可见后，**重新感知当前帧**并用 `ElementMatcher` 按外观匹配回目标元素，取**当前帧的 box center**
  点击，而非回放在不同滚动位采到的 stored center（匹配失败则回退 stored center，best-effort）。

**根因2 (HIGH) — explorer 过早 done + done 抹掉全部候选 (visual_engine.py + visual_agents.py)**：
旧 done 分支把剩余 candidates 全 `visited=True` 永久弃 → 主页真 category 子树（安全/数字健康/谷歌/
系统/提示）被截肢、0 边。
- **done 永不截肢**：done 时只 `visited=True` 那些**无新功能**的候选（generic/blank 名、或已探索同义），
  若仍有真正的 navigation 候选未探，**覆盖** done 改 click 第一个 nav 候选（新增 `_is_navigation`）。
- **prompt 加硬约束**：`_EXPLORER_PROMPT` 显式禁止——只要列表里还有任何可能开新页/二级页/菜单的
  navigation 候选未探就**绝对不许 done**，必须先 click。

**根因3 (MEDIUM) — 跨页 name 全局剪枝塌缩页面 (visual_engine.py + visual_agents.py)**：
`mem.is_explored(name)` 全局命中即剪所有同名元素 → Settings 大量重复/泛名（'Settings'/'Back'/''/
icon/'1'）一处点过→他页同名全剪→子页候选塌缩成死端。
- **泛名直接丢出候选池**：`_GENERIC_NAMES`（''/icon/grid/'1'…）的元素既不进 BFS 也不进全局 dedup 集
  （`_is_generic_name`），不再毒化。
- **全局 dedup 只对真 chrome 控件**：`_CHROME_NAMES`（Back/Home/Close/返回/主页…，子串匹配）才走全局
  `is_explored`；普通行改 **per-(state,name)** dedup（`ExplorationMemory.is_explored_in_state` 新增 +
  `mark_explored(global_scope=)` 参数；引擎 `mark_explored` 只对 chrome 名传 `global_scope=True`）。

本地 + deploy-asr 双端 ast-parse 通过。

## 2026-06-27 — Settings broad-but-shallow 资深诊断三项治本 (RC1 边界守卫 HIGH + RC2 命名漂移 HIGH + RC3 relaunch 假失败 HIGH)

针对 Settings「广而浅」图的资深工程师诊断（root cause 1/2/3），落地全部 HIGH（+便宜 MEDIUM）修复。全部**通用**、惠及所有 app，桌面零影响。改动文件 `visual_engine.py`、`visual_perception.py`、`mobile_ops.py`、`traversal.py`。

**RC1 (HIGH) — scroll-aggregate 越界滑到桌面把启动器图标当成本节点导航行 (visual_engine.py)**：
`_scroll_aggregate` 滑过 in-app 列表底部 → 越界到 Android 桌面/应用建议条 → 感知到 Phone/Gmail/Camera/Maps/YouTube 等启动器图标 → 当成本节点 navigation 行 append。`added==0` patience 永不触发（每帧越界都露出 NEW off-app 元素），永远撞 `MAX_SCROLL_STEPS=8`。这些幻影行成了 root 的 12 条出边，点了全部 off-app 死端。
- **环内边界守卫**：每次下滑后、append 前先跑 `focus_guard.on_app(frame)`，**一旦判定离开 app 立即 STOP 并丢弃该帧元素**（`steps -= 1` 不计该帧）。这是唯一能挡住「footer 全是新 off-app 图标」的判据（pHash/added 都挡不住）。
- **撞 raw cap 视为可疑**：滑满 `MAX_SCROLL_STEPS` 而 patience/bottom 信号未触发 → `hit_cap=True` → WARNING 日志提示尾部行可能是越界垃圾。

**RC2 (HIGH) — 感知 VLM 的 SoM-id→name 映射在密集截图上漂移，边标签/去重键错乱 (visual_perception.py + visual_engine.py)**：
密集（50+ 框）截图上 VLM 把真实行名**绑到错误的框**（Settings 行上挂了启动器 app 名）。日志实锤：`explorer: click 'YouTube' (点击 'Sound & Vibration' 进入…)`——reason 说对了真行、elem.name 是无关 app 名；graph 边因此标错（c1cc9594→e0380e0f 标 'YouTube'）。
- **OCR 几何回绑 (perception)**：OCR 文本几何绑定到**本框**、不会跨 SoM 映射漂移。当该框有自己的 OCR 文本且 VLM name 与之**零 token 重合**（`_shares_token`，拉丁按词、CJK 按字）→ VLM name 是误绑 → 改用 OCR 标签（`source="ocr_rebind"`）。完全匹配则保留 VLM name。
- **边标签用 explorer 的目标描述 (engine)**：ExplorerAgent 看真截图、reason 描述了真正打开的行，比漂移的感知 name 可靠。`_edge_label(elem, reason)`：name 为泛名/空时用 explorer reason，否则保留具体 name。边 `element_label`/`semantic_description` 都改用它，graph 边反映真实点击目标。

**RC3 (HIGH) — Android relaunch 永远假失败「did not appear」烧光 wall-clock (traversal.py + mobile_ops.py)**：
`wait_for_app` 靠 a11y 树 `filter_nodes_for_app` 非空判定「应用出现」。但纯视觉模拟器 accessibilityforwarder 崩溃 → a11y 树恒空 → 该判据**永远超时** → 每次 relaunch/startup_reset 都误报失败（日志 41 次 "did not appear" 而同轮明明注册了 System/Gestures/Network 深层页）→ 整轮 wall-clock 烧在假失败的 relaunch 超时上，56min 只到 ~25 state。
- **Android 改前台包名判据**：新增 `mobile_ops.wait_for_app`——轮询 `current_activity()`，落在目标包（含同 app 内嵌子包 settings.intelligence）即视为出现，与 a11y 完全解耦。`traversal.wait_for_app` 在 `is_android_env` 时委托它（桌面 a11y 路径不变）。

本地 + deploy-asr 双端 ast-parse 通过。

**运行环境修复 (deploy-asr 服务器, 2026-06-27)**：跑 android_contacts 视觉遍历时 `ImportError: cannot import name 'APP_SEED_FILE' from config`。根因=服务器仓库停在 `feat/aliyun-provider` 分支（非 `feat/visual-traversal`）且带大量未提交改动，其 `traversal.py` 已引用 `APP_SEED_FILE`（line 72 import / 13671 使用）但 `config.py` 缺该定义。修法：在服务器 `config.py` 的 `APP_A11Y_NAME_MAP` 定义前补回 `APP_SEED_FILE` 静态 dict（与本地 visual-traversal 分支一致），未动其它未提交改动。服务器 ast-parse + `from ...config import APP_SEED_FILE` 双验通过，遍历正常启动（VLM page-identity/app-focus/visual_filter/backtrack 各层激活）。

**ZeroDivisionError 修复 (`gui_rewalk/env/utils.py` `remove_overlap_new.is_inside`, 2026-06-27)**：android_messaging 视觉遍历跑到 backtrack 阶段 `detect_and_name → detect → remove_overlap_new → is_inside` 崩 `ZeroDivisionError: float division by zero`（utils.py:249）。根因=退化的零面积框（YOLO/OCR 偶发产出 0 宽或 0 高 bbox）进入 `is_inside`，`intersection / box_area(box1)` 除零；同文件 `IoU` 已对零面积加守卫（line 239），唯独 `is_inside` 漏了。修法：`is_inside` 开头 `a1 = box_area(box1); if a1 <= 0: return False`（零面积框不可能"在任何框内部"，且短路除零）。本地 + deploy-asr 双端 ast-parse 通过。

## 2026-06-28 — VLM 主导五项治本（去硬编码规则，提覆盖/降单步成本/补连通）

针对资深评审 5 项（按优先级），把「人看截图就能判」的脆弱字符串/几何规则换成 VLM-prompt 判断，廉价确定性检查只作 VLM 前的快筛。全部通用、桌面零影响。改动文件 `visual_filter.py`、`visual_perception.py`、`visual_agents.py`、`visual_engine.py`、`visual_backtrack.py`、新增 `visual_cache.py`。离线测试 `tools/test_visual_filter_widen.py`、`test_explorer_done_override.py`、`test_visual_cache.py`、`test_replay_closed_loop.py` 全绿（无需模拟器）。

**P1 (最大覆盖杠杆) — keep/drop 从一次性 category tag 移交 ExplorerAgent 看真截图 + danger 网收窄到"点下立即不可逆"**：
旧路径在感知层**硬丢** display/shallow（Settings 主页只留 2/9、子页 2/10、7/27、1/30，绝大多数真导航行被误标 display 静默丢失，不可恢复），且 `_DANGER_NAMES` 子串网把整个 Reset/Erase/Delete-account 子树在任何 VLM 看之前抹掉（0 行幸存）。
- `visual_filter._DANGER_NAMES` 收窄到 shutdown/reboot/power off/log out/sign out/factory reset（+CJK 关机/重启/注销/登出/恢复出厂）——只留点一下就不可逆落地的。reset/delete/remove/erase/format/uninstall 移出网，交 explorer 判（点进子页探索但不点最终确认）。
- 新增 `is_enqueueable`（只排除 dangerous）+ `candidate_priority`（nav=0 < unknown=0 < shallow=2 < display=3，纯**探索顺序**提示，非 keep/drop）。`VisualElement.priority` 新字段。
- `detect_and_name` 不再硬丢 display/shallow：除 dangerous/越界外全保留交 explorer，shallow 仍记 node-local。
- `_EXPLORER_PROMPT` 扩展：候选带优先级，先点 0/1 导航，再看截图判 2/3 低优先项是否其实开新页；危险确认按钮明确"可点进子页探索、绝不点立即不可逆的最终确认"。`ExplorerAgent.decide` 按 priority 升序展示候选。

**P2 (去禁忌规则) — 删 `_is_navigation` 空类别 done-override，信任 ExplorerAgent 的 done + 一句廉价确认**：
`_is_navigation` 正是 standing directive 禁止的"规则覆盖 VLM"，且在真 app 上灾难：它强点软键盘/输入法键（表情/GIF/语音/?123）——explorer 已正确判为非功能——每次强点 off-app → 慢 hard-reset+replay（calendar 烧光预算、真视图切换抽屉没探）。
- 删 `visual_engine._is_navigation` 及 done-override 块。`_EXPLORER_PROMPT` 改为 done 时由 VLM **自己列出截图上仍可见、未探索的真功能入口**（`unexplored` 字段）+ 一句"软键盘/输入法键永远不是功能入口，只剩这些就 done"。引擎只在 `unexplored` 非空时覆盖 done，且只点 VLM 点名的那些——无字符串白名单。

**P3 (深应用最大限制) — Tier-2 hard-reset replay 改闭环：逐步模板重定位 + 一句 same-page 门，不再盲replay末端才验**：
旧 replay 用另一滚动偏移下抓的像素坐标盲点（`_replay_once`），第 k 步错点、后续连锁，3 分钟后末端才发现（Settings 12 失败丢 142 行/12 节点）。
- `_replay_once` 每个 CLICK 用 `visual_relocate.relocate` 把元素存的外观模板匹配到**实时帧**点实时中心（~80ms，无 VLM）；每步用一句 `PageIdentityJudge.same_page`（存的步后截图 vs 实时帧）当 tripwire，不同页即早停返 `derailed=True`，回退而非跑完已脱轨的链。
- `_relaunch_with_retry`：首次 relaunch 无可用帧时重试一次（"app did not appear"）。
- replay hints 经 `_register(path, replay_hints)` 与 path 平行存（每 CLICK `{template, post_shot, scroll_steps}`，scroll/press 为 None），`backtrack_to(replay_hints=)` 透传；引擎在点击时构建并随 `current_hints` 维护。无 hints 时退化回旧 raw replay（向后兼容）。

**P4 (单步成本即覆盖限制) — 四个 VLM 角色加 pHash 内容寻址缓存 + page-identity 前筛 top-K + 滚动内 on_app 降频**：
单步 ~85s，预算先于 frontier 耗尽。PageIdentityJudge 占全部 VLM 调用 38%（355/921）且零缓存，单次 register 内对错候选连发 6 次；on_app 每次观测含每滚动帧（~296 次）。同 pHash 帧就是同屏，内容寻址缓存是**精确**非近似。
- 新增 `visual_cache.VLMRoleCache`（per-run LRU）：`on_app`/naming 按单帧 pHash 键，`same_page` 按**有序** pHash 对键。引擎构造时建实例并注入 page_judge/focus_guard/perception；引擎 per-app 新建=天然 per-run 清空。
- `PageIdentityJudge`/`AppFocusGuard` 加 `cache=` 走缓存；`VisualPerception._name_with_vlm` 按源帧 pHash 缓存命名结果（YOLO 框确定性重算，id→name 表对同帧仍有效）。
- top-K 前筛已存在（`VisualStateRegistry.LOOSE_TOPK=4`，最近优先，杀 6→1 堆叠）。
- scroll-aggregate 内 `on_app` 只在**揭示了新元素的帧**上跑（越界垃圾只在过了真底部才冒出），不再每个中段滑动都查——省调用又保留越界守卫。

**P5 (图连通) — relaunch 重连孤儿子树：落地页 re-register 到既有 state 时认回其存的父路径，不再用空 path**：
旧码 relaunch 后用**空 path** re-register 落地页并跳过边，Settings 图碎成 4 个 indegree-0 根（System、Network&internet 整条 Hotspot/VPN/SIMs/Data-Saver 分支无入边），对能力图目标不可用。
- 新增 `_register_landed(obs, parent_id, parent_action, parent_label)`：落地页若 re-register 到既有 state_id，**采用其存的 `action_path_from_root`** 而非 []，使从此处建的后代边不悬空；若有在途点击边真实发生则补回 `parent→landed` 边。两处 relaunch 分支（空候选 backtrack / 点击 off-app）改用它（点击 off-app 分支不重连点击边——它确实 off-app 了，但仍认回根路径保连通）。

本地 py_compile 全过；deploy-asr import 验证见部署节。

## 桌面端口适配 (2026-06-30, 小克) — 视觉引擎跑桌面 (run_visual_traversal --vm_provider docker)
视觉引擎 `require_a11y_tree=False` 在桌面端一样成立 → 桌面遍历也 a11y-free(不依赖 AT-SPI,a11y 坏了无影响)。三处平台适配(全 `self._is_touch` 门控,移动端/a11y traversal.py 完全不动):
- **scroll 启用**(原 `_scroll_aggregate_enabled = scroll_aggregate and is_touch` 禁用了桌面):桌面滚轮滚的是**鼠标底下那块**,所以 `_scroll_aggregate` 桌面分支先 `MOVE_TO` 内容区中心(屏幕 1/2 高,避开顶部菜单栏),再每步 `SCROLL {dy:-DESKTOP_WHEEL_CLICKS}`(pyautogui.vscroll 负=下);patience/viewport-unchanged 循环平台无关复用;结束滚轮上滚复位。全 try/except,出错退回顶屏不崩。
- **STITCH 仅移动端**:`stitching = _stitch_node_image and _is_touch`(小swipe overlap 是安卓调的)。
- **状态栏条带桌面禁用**:`run_visual_traversal.py` 桌面分支 `visual_filter.SYSTEM_UI_BAND_ENABLED=False`(桌面顶部是菜单栏=真UI,别裁)。
桌面 SCROLL 走 `osworld_reload.execute_gui_action`(`pyautogui.vscroll(dy)`,需 dy;原 `_scroll_action` 只带方向会报错,故桌面用 dy 动作)。结果存 `vlm_graphs_desktop/`。
