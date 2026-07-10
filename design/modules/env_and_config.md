# 环境、VLM 与应用生命周期

## 当前 observation

桌面与 Android 环境只返回：

```python
{"screenshot": bytes, "terminal": str | None}
```

环境不请求、不转换、不返回 accessibility tree。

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
