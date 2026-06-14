# Android（手机端）遍历支持

> 复用桌面端遍历引擎（traversal.py / state_graph.py / app_filter.py 不动核心逻辑），
> 通过适配层把 Android 模拟器接入同一套 5 接口边界。

## 架构

```
traversal.py (共享，零桌面逻辑改动)
  ├─ env.controller.get_screenshot()         → AndroidController: adb exec-out screencap
  ├─ env.controller.get_accessibility_tree() → a11y forest → AT-SPI 风格 XML
  ├─ env.controller.execute_gui_action(dict) → tap/swipe/keyevent/type_text
  ├─ env._get_obs() / env.reset()            → AndroidGUIGenEnv (gym 接口同桌面)
  └─ 应用生命周期（launch/kill/focus/...）    → mobile_ops.py（一行委托）
```

控制栈：**android_world**（AndroidEnv + gRPC a11y forwarder），模拟器为 AVD。

## 文件清单

| 文件 | 职责 |
|------|------|
| `gui_rewalk/env/android_a11y_converter.py` | a11y forest protobuf → AT-SPI 风格 XML |
| `gui_rewalk/env/android_controller.py` | PythonController 同接口的 Android 控制器 |
| `gui_rewalk/env/android_gui_gen_env.py` | 环境（模拟器启动/AVD 快照/gym 接口） |
| `gui_rewalk/src/core/graph/mobile_ops.py` | 移动端生命周期操作（与桌面端分离） |
| `test_android_smoke.py` | 全链路冒烟测试（不依赖 LLM） |
| `run_graph_android_settings.ps1` | 冒烟级图遍历（AOSP 设置） |
| `run_graph_taobao.ps1` | 淘宝图遍历（需先登录+存快照） |

## 关键设计

### 1. XML 转换（android_a11y_converter.py）
- Android class → AT-SPI tag 映射（`Button→push-button`、`EditText→entry`、
  `TextView→label`、`RecyclerView→list`、可点击布局容器→`list-item`）
- `is_clickable` → `st:sensitive`（这是 judge_node 放行可点击 label 的关键）
- **可点击容器 name 继承**：Settings 行等容器自身无文本、标题在子 label 上，
  转换时把第一个后代文本提升为容器 name（对齐 GTK 行为，否则 judge_node
  因 name 空拒掉整行）
- 每个 window → `<application name=包名别名><frame>`，包名→逻辑名映射来自
  `APP_PACKAGE_MAP`（config.py），`_find_app_subtree` 无需改动

### 2. mobile_ops.py（与桌面端分离的平台操作）
traversal.py 每个平台耦合函数只在开头加一行
`if mobile_ops.is_android_env(env): return mobile_ops.xxx(...)`：

| 桌面 | Android |
|------|---------|
| pkill -f | am force-stop |
| Activities 搜索启动 | monkey / am start |
| wmctrl 聚焦 | dumpsys 查前台 activity，不对则重拉 |
| dconf 清缓存 | 白名单内才 pm clear（国内 App 清数据=丢登录态，默认跳过）|
| 最大化窗口 | no-op（天然全屏）|

### 3. BACK 键回溯层（手机端核心加速）
`_hard_reset_and_replay` 开头插入：Android 先按 BACK 最多 5 次，每次比对
state_id / 视觉模糊匹配，命中目标即免去 kill+重启+重放；BACK 把应用退出
则立刻交还 hard-reset。

### 4. 状态签名适配
`state_graph.set_visual_crop(top, bottom)`：Android 裁顶部状态栏 80px
（时钟/电量动态内容）+ 底部手势条 48px。入口 `get_desktop_env` 的 android
分支调用。

### 5. AVD 快照
`AndroidVirtualDeviceProvider`：`adb emu avd snapshot save/load`，对齐
OSWorld provider 接口（save_state / revert_to_snapshot），场景管线的双分支
采集可复用。快照 load 后 gRPC 断连，`_wait_for_ready()` 重建 controller。

## Windows 环境的坑（已解决）

1. **android_world 要 Python ≥3.11** → 独立 conda 环境 `guiwalk-android`（3.11）
2. **android_env a11y_grpc_wrapper `import urllib` bug + Windows 证书 ssl 错误 +
   NamedTemporaryFile 句柄问题** → 不走它的 APK 安装路径：我们用 requests 下载
   缓存到 `~/.cache/android_env/`，预先 `adb install`，controller 传
   `install_a11y_forwarding_app=False`
3. **`adb shell screencap` 在 Windows 会 CRLF 转换破坏 PNG** → 用 `adb exec-out`
4. **env_launcher import 链经 task_evals 依赖未编译 proto** → 直接构建
   AndroidWorldController（android_gui_gen_env._connect_controller 内联 config）

## 运行

```powershell
# 模拟器（首次手动起，之后环境会自动拉起）
emulator -avd Small_Phone -port 5554 -grpc 8554 -no-audio

# 冒烟（不依赖 LLM）
$env:PYTHONPATH="."; C:\Users\Admin\miniconda3\envs\guiwalk-android\python.exe test_android_smoke.py

# 图遍历
.\run_graph_android_settings.ps1   # AOSP 设置冒烟
.\run_graph_taobao.ps1             # 淘宝（先装 ARM64 APK + 登录 + 存 init_state 快照）
```

## 淘宝注意事项
- x86_64 AVD 跑 ARM64 APK 需要系统镜像支持 ARM 转译（API 30+ google_apis 镜像）
- 登录后必须 `adb -s emulator-5554 emu avd snapshot save init_state`
- 不要把淘宝加进 `ANDROID_CLEAR_DATA_APPS`（pm clear 会清登录态）
- 首页 feed 动态内容多，骨架哈希的 `_SKELETON_DUP_CAP` 桶机制可吸收一部分；
  建议先从"我的淘宝"等静态页面开始探索

## 修改历史
- 2026-06-10/11: 初版。冒烟测试全绿（截图/26K XML/7 元素提取/点击/BACK）。
  模型配置用 Qwen（DashScope）。遗留：完整图遍历跑通待全量依赖装完后验证；
  中文输入依赖 android_world type_text（ASCII），中文场景需后续接 ADBKeyboard。
- 2026-06-14: 修复 Settings 列表项漏遍历。根因=`_first_descendant_name`
  取「第一个有名子孙」把行名取成 "icon frame"，导致 global_uid 塌缩、
  Connected devices/Battery 被当重复跳过。改为三级取名（优先 :id/title →
  非结构容器 label → 原行为），只取 title 不拼 summary。离线回归：97 个
  list-item 全部取到真实标题，dfc53e48 由 2→7 个唯一 uid，PASS。详见
  `fix_20260614_settings_listitem_naming.md`。后续待办：物理滚动发现
  （屏外元素，与本修复正交，需开 AVD 验证）。
