# Android 纯视觉适配

Android 与桌面共享视觉遍历、视觉 StateGraph、Router、capability 和未来 collection 契约。

## 当前组件

| 模块 | 职责 |
|---|---|
| `env/android_gui_gen_env.py` | AVD 生命周期、snapshot、截图/terminal observation |
| `env/android_controller.py` | AndroidWorld/ADB 截图、点击、滑动、按键、文本、应用生命周期 |
| `graph/mobile_ops.py` | package/activity 映射、foreground/reset/launch 工具 |

不再存在 Android UI-tree converter 或 tree observation。`AndroidWorldController(..., install_a11y_forwarding_app=False)` 是显式禁止上游安装辅助 app 的构造开关。

## 状态与动作

- 状态：截图 fingerprint + visual region-set/selected tab。
- 元素：VLM/OCR grounding 的像素 bbox/center。
- 点击/滑动：ADB/AndroidWorld action。
- 应用出现判定：foreground activity/package。
- 系统栏：使用固定 status/navigation crop，不参与页面 hash。

## 验证

离线边界由 `tools/test_architecture_boundaries.py` 覆盖；真机修改还需在调试台核对 screenshot、grounding、动作、落地状态与 commit。
