# Android 纯视觉适配

Android 与桌面共享视觉遍历、视觉 StateGraph、Router、capability 和未来 collection 契约。

## 当前组件

| 模块 | 职责 |
|---|---|
| `env/android_gui_gen_env.py` | AVD 生命周期、snapshot、截图/terminal observation |
| `env/android_controller.py` | AndroidWorld/ADB 截图、点击、滑动、按键、文本、应用生命周期 |
| `graph/mobile_ops.py` | package/activity 映射、foreground/reset/launch 工具 |
| `ops/run_mobile_queue_traverse.sh` | seeded AVD 并发队列 runner；每 app 独立恢复、预算/超时覆盖、完成证书与失败汇总 |

不再存在 Android UI-tree converter 或 tree observation。`AndroidWorldController(..., install_a11y_forwarding_app=False)` 是显式禁止上游安装辅助 app 的构造开关。

## 状态与动作

- 状态：截图 fingerprint + visual region-set/selected tab。
- 元素：VLM/OCR grounding 的像素 bbox/center。
- 点击/滑动：ADB/AndroidWorld action。
- 应用出现判定：foreground activity/package。
- 系统栏：使用固定 status/navigation crop，不参与页面 hash。touch 长图拼接也把这两个 crop 作为最小 sticky 带，使每帧变化的时钟/信号/gesture pill 只在 composite 外缘出现一次；tiled grounding 按 stitch `y_map` 的源帧行再过滤，middle tile 不能产生系统 UI 元素。推断出的 app toolbar sticky 高度与固定 system band 分开保存，不会把真实 app chrome 剪掉。
- 临时浮层：dropdown/overflow/context menu/选项 popup 使用 `surface_kind=popup_menu` 与 active surface bbox；短非滚动 popup 记 static、0 swipe。其元素点击前主动 capture 最新 observation 并确认同一 overlay 仍存在，不能在 popup 消失后点击背景列表的同名/同位置项。

## Settings/批量 runner 边界

`ops/run_mobile_queue_traverse.sh` 默认每 app 使用 300 states、1200 actions 和 14400 秒 wall-clock
预算，可由 `GUIWALK_MOBILE_*`、兼容旧环境变量或命令行参数覆盖。每个 app 必须传
`--require_complete`；boot 失败、timeout 或 `completion.json` 未认证都会令对应 worker 及总进程非零。
脚本只有所有 app 都通过时输出 `[ALL CERTIFIED]`，失败汇总只能输出 `[ALL INCOMPLETE]`，不能把
“队列已取空”描述成“遍历完整”。并发实例使用 5612 起的独立偶数端口，不应杀死或复用未纳入本轮的
emulator。

Android controller 连接时，第三方 loader 的 INFO 日志不得输出整个进程环境。当前 env guard 在
`loader.load(config)` 期间临时把 absl verbosity 提升到 WARNING，并在 `finally` 恢复；历史日志若已
暴露凭据仍需轮换凭据并限制/清理日志。

## 验证

离线边界由 `tools/test_architecture_boundaries.py` 覆盖；loader 日志 guard 由
`python -B tools/test_android_env_log_guard.py` 覆盖（2 tests，OK）。2026-07-12 对 queue runner 运行
`bash -n ops/run_mobile_queue_traverse.sh` 通过；这只是静态语法验证。真机修改还需在调试台核对
screenshot、grounding、动作、落地状态、attempt、commit 与完成证书。

2026-07-12 另运行 `python -B tools/test_visual_stitch.py`，合成回归证明 6 帧动态 Android 系统栏只保留一个 top 和一个 bottom copy、composite seam 中系统 provenance 行为 0，且 middle tile 的人造系统元素被全部过滤而三个 app 元素全保留；`python -B tools/test_stitch_node_integration.py` 也 PASS，覆盖 short/tall 引擎接线、tiled merge 和 viewport 坐标回映。`test_system_ui_band.py`、`test_architecture_boundaries.py` 和相关 `py_compile` 同样通过。以上均是本机离线/合成验证，未启动 emulator 或真实 VLM，不能替代 Android Settings live 认证。

2026-07-12 popup 门禁离线运行 `python -B tools/test_popup_surface_guard.py` 通过，覆盖 active-surface 解析/元素绑定、0 swipe static ledger 和点击前 overlay 存续核对；相关 modal/rebind/run-state 测试亦通过。本批次没有操作 emulator，也没有调用真实 VLM，不能替代 Notifications 排序菜单的 live 复测。
