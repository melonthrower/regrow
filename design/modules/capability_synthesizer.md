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
