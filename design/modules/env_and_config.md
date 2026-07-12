# 环境、VLM 与应用生命周期

## 当前 observation

桌面与 Android 环境只返回：

```python
{"screenshot": bytes, "terminal": str | None}
```

环境不请求、不转换、不返回 accessibility tree。

### Android loader 日志安全边界

第三方 `android_env.loader` 不得通过 INFO 日志输出整个进程环境；进程环境可能包含 API key、token、
密码或私有端点，不能把上游日志实现视为可信的凭据边界。`AndroidGUIGenEnv._connect_controller()`
在调用 `loader.load(config)` 期间临时把 `absl.logging` verbosity 提升到 `WARNING`，并在 `finally`
中恢复进入 loader 前的原始 verbosity；因此正常返回和 loader 抛出异常两条路径都不会遗留全局日志级别修改。
该 guard 只保护当前及后续受控运行，不会追溯清除已经写入的历史日志。若历史运行曾记录进程环境，
必须轮换可能暴露的凭据，并限制相关日志访问、按组织的数据保留规则清理副本。

## 桌面截图传输完整性

`env/osworld_reload.py` 不再把任意 HTTP 200 当成可用截图。每次响应先用 PIL `Image.verify()`
验证 payload 是完整可解码图像；空响应、HTML、截断 PNG 或其他损坏内容会在既有重试预算内重取，
只有有效图才更新连接成功状态。全部失败时返回 `None`，上层以 `perception_unavailable` fail-closed，
不得把坏 payload 注册成空页面或伪造边。日志只写 attempt、字节数和 content-type，不写 payload。

现场根因是 guest `/screenshot` 使用固定 PNG 文件，并发请求可能在写入尚未完成时读取。controller
校验解决的是恢复与隔离，不等于消除 guest 端竞争；同一 VM 上仍应避免遍历和人工监控并发抓图。
`tools/test_screenshot_payload_recovery.py` 覆盖 valid、empty/HTML/truncated、corrupt→valid 重试和全坏返回 `None`。

## gui_gen_agent.py

当前是约 220 行 screenshot-only VLM transport：

- `predict_mm(text, images)`
- `predict_mm_with_policy(text, images, max_attempts, timeout_seconds)`：按角色设置尝试数与 timeout；grounding 当前为单次 150 秒，普通语义 role 保持默认 75 秒
- 每请求显式 timeout，client 内部 retry 关闭，由外层做 3s/6s 有界退避
- Ark 与 DashScope-compatible backend
- `parse_json()` 与 `reset()`

旧 screenshot+A11y/A11y-only/SoM observation 分支和对应 prompts 已删除。凭据只从环境变量读取；源码没有可用默认 key。

## app_lifecycle.py

提供桌面/Android 统一的 launch、wait、reset、foreground、window bbox、cache clear。桌面聚焦使用 `wmctrl` 和截图 appear checker，Android 使用 foreground activity；不解析 UI 树。

启动语义必须区分：

- `startup_reset_app()`：kill + 清缓存/应用状态 + launch；只在全新遍历显式传 `--clean_start` 时使用。
- `restart_app_preserving_data()`：kill + launch，不调用 cache clear；用于 `--resume`、Focus Guard/off-app 恢复和 Router hard reset，保留当前 run 中普通 Create/Add/Save 动作产生的数据，使后续 Page/Variant 仍可到达。

独立遍历不再构造 domain prerequisite resolver，也没有 `--no_discovery_prerequisites` 开关。Create/Add 是普通 frontier 控件，创建、编辑、保存和删除等中间页面逐个登记；遍历不会预先生成“若资源不存在则创建”的任务分支。`--clean_start` 只控制 fresh traversal 是否先清目标 app 数据，默认保留已有数据以暴露更多页面变体。

M13 app switch 也只 launch/foreground，不清应用数据。M13 仍保留独立的 `PrerequisiteRuntime`/`VisualPrerequisiteAgent`，可为待执行 capability 绑定或创建前置资源并只清理本轮拥有的资源；这不是遍历 CLI 的默认行为。

### VMware provider 生命周期边界

应用级 `data-preserving restart` 与 VM provider reset 是两层语义。当前正式桌面入口每次 fresh/resume
都会执行 `env.reset()`；VMware provider 对已使用环境先回滚 `init_state` 快照，然后才做保留 app data 的
kill/launch。入口 `finally` 调用 `env.close()` 并停止 VM。`--clean_start` 只决定回滚后的 app cache/data
是否清理，不控制快照回滚；当前没有 `--no-revert` 或 `--keep-vm-running` CLI。因此不能把“保留 app data”
描述成跨独立 CLI 调用保留 VM 当前 delta。Router/focus 在同一 run 内的 restart 才共享该 run 的状态。

## config.py

保留应用二进制、窗口别名、Android package/activity、裁剪和种子数据配置。`APP_WINDOW_NAME_MAP` 只表示桌面窗口/进程别名。

## Local deployment entry

`run_local_visual.ps1` is the portable Windows launcher for the active desktop
visual traversal. It derives the repository, OSWorld, OmniParser, and VM paths
relative to itself; it requires `DASHSCOPE_API_KEY` from the current process
environment and has no credential or machine-specific path default. The VM and
model weights remain external artifacts; see `DEPLOY_LOCAL.md`.

## 2026-07-10 修改

- 从旧 traversal 抽出 lifecycle 后，进一步删除兼容 re-export 和所有 UI-tree fallback。
- 删除 Android tree converter/forwarder 安装逻辑；AndroidWorld 上游构造显式传 `install_a11y_forwarding_app=False`，用于阻止安装。
- `tools/test_architecture_boundaries.py` 检查 active env 源码没有 `accessibility_tree/get_accessibility_tree`。

## 2026-07-11 修改

新增 data-preserving restart，并将独立遍历的 fresh/resume/异常恢复与 M13 app activation 从“可能清状态”的 reset 语义分离。`run_visual_traversal.py` 默认保留已有资源，只有 `--clean_start` 显式清 app state。离线 `python -B tools/test_app_lifecycle_preserve.py` 验证调用顺序只有 kill/sleep/launch/wait/maximize。

同日补充 HTTP-200 截图内容校验与恢复测试，并真实运行 Settings fresh/resume 小预算遍历。现场确认 provider 会回滚 `init_state` 且 CLI 结束停 VM；app-preserving restart 本身尚未做“预置资源跨 relaunch 保留”的独立专项 live 验收，Android 生命周期也仍待 live 验证。

## 2026-07-11 修改

- 遍历 CLI 移除 discovery prerequisite flag 和默认 resolver；Create/Add 改为普通能力覆盖 frontier。M13 的 prerequisite runtime 保持独立并继续可用。
- `--clean_start` 帮助文本改为“显式清 app 数据；默认保留已有数据以观察额外 Page/Variant”，不再暗示遍历会执行任务式 prerequisite recipe。
- 离线运行 `python -B tools/test_capability_driven_frontier.py`、`python -B tools/test_discovery_seed_runtime.py`、`python -B tools/test_architecture_boundaries.py`、`python -B tools/test_prerequisite_runtime.py` 与 `python -B tools/test_visual_prerequisite_agent.py`，均通过；后两者分别为 11 tests 和 12 tests。
- 本次未启动 VM、Android emulator 或真实 VLM；普通 Create/Add 资源跨 relaunch 的 Clock/Alarm live 验收尚未完成。

## 2026-07-12 修改

- 为 Android controller 连接增加第三方 loader 日志 guard：`loader.load(config)` 期间临时将
  `absl.logging` verbosity 提升到 `WARNING`，并通过 `finally` 恢复原值，禁止上游 INFO 日志泄露整个进程环境。
- 离线运行 `python -B tools/test_android_env_log_guard.py`，共 2 tests，结果 `OK`；另以
  `python -m py_compile gui_rewalk/env/android_gui_gen_env.py tools/test_android_env_log_guard.py`
  完成静态语法验证并通过。
- 本轮没有启动 Android emulator、真实 Android Settings 或 VLM，以上结果不是 live/runtime 验收；
  历史日志若曾暴露凭据，仍需轮换凭据并限制访问、清理日志副本。
