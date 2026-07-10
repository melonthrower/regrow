# 视觉采集框架契约（待实现）

## 定位

旧 `ScenarioExecutor` 已删除。新采集框架必须是视觉遍历的 rollout 模式，而不是另建一套页面识别、定位和回退系统。

## 输入

- visual `graph.json`
- `node_artifacts/<state_id>/{screenshot.png,elements.json,state_meta.json,page_capabilities.json}`
- capability-backed instruction：自然语言、capability refs、node/target node、视觉 element refs、参数/runtime slots

## 共享运行组件

- `app_lifecycle.py`：episode reset/launch/foreground
- `VisualStateRegistry`：实时页面身份
- `VisualRouter`：到达目标节点/恢复
- `VisualPerception` 与现有 relocation/region 逻辑：实时 grounding
- traversal 的 settle、effect verifier、landing verifier 语义
- `CollectionWriter`：episode 落盘
- `TrajectoryVerifier`：规则/VLM 质检

共享优先采用可复用组件或抽取公共 service，禁止从 4,760 行 engine 复制私有函数形成第二份漂移实现。

## 单步事务

```text
capture before
  → identify current visual state
  → choose instruction sub-goal
  → route if needed
  → ground target on live screenshot
  → execute pixel/keyboard action
  → settle
  → verify visual effect and task progress
  → identify arrived state
  → commit trajectory + graph references
```

任何 grounding、effect 或 landing 失败都必须 fail-closed：记录失败证据但不声称完成、不提交伪边、不污染共享 visited/region 账本。

## 输出

```text
collections/<platform>/<date>/<app>/
  manifest.json
  instructions.json
  capabilities/
  episodes/<instruction_id>_<uid>/
    meta.json
    trajectory.json
    screenshots/stepNN.png
```

每一步保存 decision frame、视觉 element grounding、context/arrived node、动作、效果证据、完成判断和模型原始输出。不存在 A11y 快照目录。

## 并行与版本

- 每个 worker 写独立 shard；批级 manifest 由单写者合并。
- trajectory/meta 必须包含 schema version 与 executor version。
- runtime slot 的解析结果同时写结构化字段和最终用户指令。
- collection writer 现有 `reverse_*` 输入字段在实现新执行器时迁移为 `verifier_*`，必要时提供显式 schema adapter，而非保留旧执行器。

## 首批验收

1. 单节点 page-local toggle/enum。
2. 两节点导航 + 参数动作。
3. modal/tab（含 IPv4/IPv6）定位与返回。
4. 无 tab 页面：以页面 region-set/视觉身份工作，不要求人为制造 tab。
5. 联系人/消息类动态列表：内容实例归一化，导航语义与实体参数分离，避免按联系人重复扩图。
6. VM 调试台同步显示 before、grounding、action、after、state match、verdict 与 commit 状态。
