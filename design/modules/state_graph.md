# state_graph.py — 纯视觉图存储

路径：`gui_rewalk/src/core/graph/state_graph.py`

该模块只负责视觉图数据与 JSON 持久化，不负责页面匹配、导航或元素解析。

## 接口

- `set_visual_crop(top_px, bottom_px)`：配置截图 hash 的系统栏裁剪。
- `compute_visual_state_id(bytes)`：裁剪后 pHash。
- `compute_visual_fingerprint(bytes)`：pHash/dHash/aHash、尺寸和裁剪元数据。
- `add_state(...)`：登记 visual node；重复节点只增加 visit count/补证据。
- `add_transition(...)`：登记已执行并验收的视觉边。
- `mark_unreachable(state_id)`：标记不可达。
- `save(path)`：临时文件 + `os.replace` 原子写入。
- `load(path)`：兼容 NetworkX `edges`/`links`，恢复 app/action counter/stop reason。

## 边界

- 不包含 A11y state id、UIElement、live tree matching 或路径规划。
- 状态身份属于 `visual_state.py`，路由属于 `visual_router.py`。
- 默认 `state_type` 为 `visual`。

## 2026-07-10 修改

删除旧 UI-tree hash/match/serializer/path helper，文件由约 950 行缩至 211 行；同时修复 load 未恢复 `stop_reason`。`tools/test_architecture_boundaries.py` 覆盖 round-trip。
