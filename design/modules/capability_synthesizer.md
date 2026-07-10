# capability_synthesizer.py — 视觉页面能力合成

路径：`gui_rewalk/src/core/scenario/capability_synthesizer.py`

遍历结束后，对每个视觉节点做一次独立 VLM 合成：

```text
screenshot.png + elements.json + state_meta.json
  → page name / page breakdown
  → capabilities[]
  → page_capabilities.json
```

每个 capability 包含 name、region、参数类型/current/values/source/slot，以及回指视觉 element id 的 `elements` 或 `element_map`。输出中出现不存在的 element id 会被过滤。

该步骤不启动 VM、不修改图、不调用旧 extractor，也不消费 UI 树。入口是 `gui_rewalk/run_capability_synth.py`，只处理 `state_type` 为 visual 的节点。

后续 `capability_instruction_gen.py` 可把能力组合成带 `capability_refs`、`target_node` 和 runtime slots 的指令，但当前没有正式 rollout executor。

## 2026-07-10 修改

删除 `TaskAtomExtractor` 依赖和旧 Scenario 转换桥；元素表只从视觉 `elements.json` 建立。
