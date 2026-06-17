# capability_synthesizer.py — 页面功能合成器

> `gui_rewalk/src/core/scenario/capability_synthesizer.py`
> Phase 2 Step 0（在 task_atom_extractor 之前）：把图节点的元素合成为人类视角的功能（capability）

## 设计依据

见 `design/design_decisions.md` D12。核心：方案 X（独立于遍历）+ 方案 A（参数化归并）+ rich explain。

## 功能

读单个图节点的产物（screenshot + elements + llm_unseen_candidates.json），调一次 VLM，
产出该页面的 `PageCapabilities`：一段给人读的模块化散文 + 一组结构化功能（带参数规格、接地映射）。

不碰 VM、不改遍历。是遍历结束后的独立步骤。

## 数据结构

```python
@dataclass
class Capability:
    name: str                    # 动词短语，如 "调节系统音量"
    param_type: str              # continuous / boolean / enum / none
    current: str = ""            # boolean 的 on/off，或 enum 当前值
    values: List[str] = []       # enum 可见选项
    source: str = ""             # "discover_at_runtime" 表示选项需运行时点开才知
    slot: str = ""               # 参数化归并时的对象语义名，如 "app_name"
    elements: List[str] = []     # 接地：element_id 列表（非参数化）
    element_map: Dict[str, List[str]] = {}  # 接地：{对象名: [element_id]}（参数化）
    explain: str = ""            # 详细说明（含副作用/使用场景）

@dataclass
class PageCapabilities:
    node_id: str
    page_name: str
    page_breakdown: str          # 模块化散文
    capabilities: List[Capability]
```

## 核心流程

```
synthesize_node(node_id):
  1. 读 node 的 elements（经 TaskAtomExtractor 提供的接地底料：control_label + element_id + tag + 当前值 + 候选值）
  2. 读 screenshot.png
  3. 构建 prompt（页面散文 + 结构化功能 + 参数化归并规则）
  4. agent.predict_mm(prompt, [screenshot]) → JSON
  5. 解析为 PageCapabilities，存 page_capabilities.json
  缓存：page_capabilities.json 已存在则直接读（与 llm_unseen_candidates 同款缓存策略）

synthesize_all(): 对全图节点跑 synthesize_node
```

## 参数化归并规则（prompt 内）

- 结构相同、仅对象不同的重复功能 → 一个带 slot 的功能 + values + element_map
- 语义不同的功能绝不合并
- enum 选项需点开下拉才知 → source="discover_at_runtime"，不强行枚举

## 验证结果（探针阶段，2026-06-14）

| 页面 | 形态 | 元素→功能 | 验证点 |
|------|------|----------|--------|
| Sound | 混合 | 26→13 | 不过度归并，散文解释丰富 |
| Accessibility | 开关密集 | 28→17 | Seeing/Hearing/Typing/Pointing 分组 |
| Search | 重复列表 | 24→17 | 每行拆"启用搜索"+"打开菜单" |
| Notifications | 超长列表 | 41→4 | 18 app 归并成 1 个参数化功能 |

## 外部依赖

- `GUIGenAgent.predict_mm(text, [np.ndarray])` — VLM 调用
- `TaskAtomExtractor`（或等价逻辑）— 提供 element_id + control_label 接地底料
- 节点产物 `screenshot.png`

## 修改历史

### 初版 (2026-06-14)
- 按 D12 方案 X 新建。prompt + schema 从离线探针 `_probe_capability_v2.py` 固化。
- 已知小瑕疵：喂给 VLM 的元素表若含旧 extractor 合成的占位 id（如 `<node>:setting:16:0`），VLM 可能把它当真实元素。
  接入时用真实 a11y element_id 作底料即可规避。

### 接入正式流程 (2026-06-14)
- `run_scenario_pipeline.py`：在 `ext.extract_all()` 后新增 Phase 2b（Capability Synthesis），
  `--skip_capability_synthesis` 可关。产出 `page_capabilities.json` 缓存。
- `feature_inventory.py`：新增 `_load_capabilities()`，`_build_app_features` 优先消费
  capability 填 possible_tasks（功能名）/ task_affordances（带参数规格，如 `切换系统主题 [theme_type: Light, Dark]`、`(current: on)`）/ page_name；无 capability 时回退旧的 llm_unseen_candidates 视图。
- `run_scenario_pipeline.py` 的 ArkLLM `max_tokens` 4000→8000，避免中文指令/长功能列表被截断。
- 指令生成链路（capability → FeatureInventory → ScenarioGenerator → 自然语言指令）验证通过：
  单功能 / 跨页组合 / 条件分支三类指令均可生成。

### D24 视觉优先 + 活跃表面约束 (2026-06-17, 小克)
调试台实测暴露两个真问题，统一用"视觉优先"prompt 解决。
- **问题1 背景幻觉**：`23ba9e54`(Sound页+Input Device下拉框展开的死胡同, elements.json
  只有4个下拉项)却合成了12个功能——VLM 无视元素表，看截图把**背景被下拉框盖住的**音量/
  静音等控件也提成功能，还编造了 `system_volume_slider` 这类清单外 id。
- **问题2 导航污染 + 内容缺失**：`4f8360a21f`(Displays页)合成6个功能，其中5个是
  导航/chrome(汉堡菜单/搜索/Restore/标签/24项侧栏导航)，只有1个是本页内容；而 Displays
  真正的核心控件(方向/分辨率/缩放下拉框)因 GTK combo a11y 不暴露**根本没进 elements.json**。
- **根因**：合成既依赖不稳定的 a11y 元素表，又没约束 VLM "只看活跃表面 + 本页特有功能"。
- **方案（用户定：纯视觉判断）**：重写 `_PROMPT_TEMPLATE` 为三步——①判断当前活跃表面
  (有弹层就锁弹层，背景不活跃)；②区分"通用边缘元素"(每页都有的导航栏/窗口chrome/页签，
  排除)与"本页特有功能"(只在本页操作设置的开关/滑块/下拉/输入框)；③只从本页特有提取。
  **a11y 元素表降为可选接地底料**(不稳定/不全，以截图为准)：能匹配到真实 id 就填 elements，
  匹配不上就留空、在 explain 里写视觉位置，**绝不编造 id**。
- **`_build_element_table`** 改返回 `(text, valid_ids)`；**`_filter_hallucinated`** 改为
  "只剥离编造 id、保留无 id 的视觉功能"(不再因无 id 丢弃功能)。
- **实测对比**：23ba9e54 从12→只剩"切换音频输入设备"(真实id+element_map)；4f8360a21f
  从"5导航+1内容"→4个纯 Displays 内容功能(方向/分辨率/缩放/Fractional Scaling)，其中3个
  a11y 缺失的下拉框靠视觉提取保留(elements 空 + explain 记位置)。导航污染、背景幻觉、
  内容缺失三个问题被同一设计一起解决。
- **注意**：存量 page_capabilities.json 仍是旧数据，需 `force=True` 全图重跑合成才生效。

### D24 后续：屏下(below-fold)功能补全 + 功能合成查看器 (2026-06-17, 小克)
- **问题**：视觉优先 prompt 以截图为准，但截图只有首屏(y≤屏高)。长页(如 Multitasking)
  滚动线以下的真功能控件(8个 radio @ y=1295~1491)截图拍不到 → VLM 漏提。而 elements.json
  **有**这些屏下元素(GTK a11y 暴露 viewport 外元素带真实坐标)。
- **修复**：`_build_element_table` fallback 分支读截图高度，给 `screen_y >= 屏高` 的元素标
  `[屏幕下方-需滚动才可见]` + 标 y 坐标；prompt 加说明"标了屏幕下方的元素截图看不到但确实
  存在，是本页内容功能就也提取、用 id 接地、explain 注明需滚动"。
- **实测**：Multitasking 节点合成6个功能全是本页内容(无导航污染)，最后一个"选择多显示器
  高级多任务设置选项"正是屏下8个radio，被正确提取+8个真实id接地+标注"需向下滚动可见"。
- **配套工具 `_capability_viewer.py`**(网页,端口5007,不连VM)：下拉选节点→看截图+元素清单
  (含屏下标注)+完整prompt→点「跑VLM合成」实时看提取的功能(name/param/id或"无id视觉提取"/
  explain)。打开时若有缓存显示旧结果标(缓存)，跑合成用新prompt并 force 覆写。参考
  transition_viewer 的换节点浏览思路，但为 Web 形态(对齐 _debug_server)。

## 待解决方向

- **纯 VLM 功能提取(遍历时边滚边提)**：当前 D24 是"视觉优先 + a11y 辅助屏下"的折中，
  屏下功能仍依赖 a11y 暴露。治本路线是遍历滚动聚合时每滚一屏调 VLM 提功能、多屏去重合并，
  完全不依赖 a11y。详见 [open_issue_pure_visual_capability.md](open_issue_pure_visual_capability.md)。
