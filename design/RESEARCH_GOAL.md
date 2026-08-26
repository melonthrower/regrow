# GUI Agent 轨迹构造全局研究目标

最后更新：2026-08-26

本文是本项目当前研究方向、贡献边界和验收目标的唯一真值。它回答“我们要验证什么”，
不替代 `design/CURRENT_FRAMEWORK.md` 和 `design/modules/*.md` 中的当前实现合同。
未勾选内容均为目标或待验证设计，不能写成已经实现的框架能力或实验结论。

## 1. 北极星目标

本项目研究一种**能力图支撑的目标先行 GUI 轨迹构造方法**：先通过黑盒视觉探索理解
应用实际具备的功能，再从经过真实效果验证的能力中提出有意义、可实现且可观察验证的
用户目标；随后选择共同服务于该目标的必要能力，规划实机执行路线，重新采集并验证
对应轨迹。

核心研究问题是：

> 能否将黑盒 GUI 探索得到的 Page/State、Region、Operation 和真实效果组织为可复用的
> 应用能力图，并由能力图生成比 Screen/trajectory-first 方法更自然、更可执行、更少
> 无效组合且最终结果可验证的任务与实机轨迹？

“能力先行”和“目标先行”描述不同阶段：

- 整体数据构造先探索并验证应用能力，因此是 capability-first；
- 单次任务合成先确定有意义的最终目标，再反推必要能力，因此是 goal-first；
- 指令是目标和能力计划的自然语言表达，不是任意 Operation 列表的事后包装。

## 2. 当前目标方法链

```text
真实 GUI 视觉探索
  -> Page / State 身份与真实状态连接
  -> canonical Region / RegionVariant / local Operation
  -> before / action / after 与业务效果证据
  -> evidence-backed Capability Graph
  -> 从可实现效果中提出有意义的最终目标
  -> 按 precondition / effect / object binding 选择必要 Capability
  -> 过滤撤销、冲突、冗余和无共同用户目的的组合
  -> 生成自然用户指令
  -> 将 Capability 映射到可执行 State，规划已验证最短跨状态路线
  -> 在实机重新 grounding、执行并采集新轨迹
  -> 用 success predicate / desired outcome 验证最终结果
  -> 任务成功后独立执行 cleanup；cleanup 不进入用户指令或训练轨迹
```

最短路径只用于已知 State 之间的导航，不等于最少总 GUI 动作，也不能替代功能前置条件、
效果兼容性或对象绑定判断。

## 3. 当前已验证基础

- [x] 模块化探索账本具有 `Page State -> canonical Region -> RegionVariant ->
  Element/Region Operation -> local Operation` 的持久结构。
- [x] Region 身份、Operation 身份和 Operation 结果复用分别判断；Region 相同不自动复用
  其中全部操作或结果。
- [x] 桌面与移动 Clock 已有连续真实遍历闭合证据，可作为单应用双端 pilot；它不构成
  多应用探索成本或 Region 准确率证明。
- [x] ActionAttempt 保存真实动作及 before/after/observed outcome，显式 effect observation
  可离线归纳独立 Capability Graph。
- [x] 当前 task bridge 能从一个已有 Capability 建立不可篡改骨架，并让模型只负责将该
  骨架润色成自然指令。
- [x] 当前实现会拒绝把任意相邻按钮级 Capability 自动拼成多能力用户任务；这避免把
  结构可连通但语义不成立的组合伪装成自然目标。

## 4. 当前研究目标与状态

### 4.1 Region-centered 低冗余探索

- [ ] 在多应用动态 State 序列上建立 Region / Operation 身份人工真值。
- [ ] 证明 Page + Region + Operation 复用在相同独立功能覆盖下减少真实动作、模型调用、
  token、时间或费用。
- [ ] 报告 Region false merge/split、Operation 错误复用、遗漏功能和重复探索。
- [ ] 与 occurrence-level 全量探索、Screen-only 去重以及 SEE 式候选排序/Screen 图比较。

### 4.2 目标先行任务合成

- [ ] 从 effect-verified / composable Capability 的可观察效果中提出最终目标，而不是先
  随机抽取 Operation。
- [ ] 每个目标具有明确的 success predicate，并描述一个有持续用户价值的最终状态。
- [ ] 每个被选 Capability 都对最终目标有必要的因果贡献。
- [ ] 拒绝立即撤销整个目标的组合，例如“创建后立刻删除”“开启后立刻关闭”。
- [ ] 将 cleanup / 环境复原标为独立执行阶段，不进入用户指令和训练轨迹。
- [ ] 使用前置条件、效果兼容性、参数与对象绑定约束多 Capability 组合。
- [ ] 支持同一对象上的多能力单目标组合；例如创建工作日闹钟并设置时间、标签和铃声。
- [ ] 在上述合同稳定后，再评估并列目标、条件目标和跨应用目标，不提前声明支持。

### 4.3 实机轨迹采集与验证

- [ ] 将选定 Capability 绑定到当前可执行 State / RegionVariant / local Operation。
- [ ] 使用已验证 StateGraph 路线定位各 Capability；缺少路线时保持不可执行，不猜测边。
- [ ] 在真实 GUI 环境重新 grounding 和执行，不直接把历史坐标或旧截图路径当作新轨迹。
- [ ] 保存任务动作、路线动作、实际落地 State、对象绑定和最终业务效果。
- [ ] 只有最终 success predicate / desired outcome 得到可见证据时才接受轨迹。
- [ ] cleanup 单独执行、单独审计；cleanup 失败不改写已采集任务的业务结果。

### 4.4 多目标重组

- [ ] 第一阶段只允许多个 Capability 共同服务于一个统一最终目标。
- [ ] 并列目标必须具有同一用户场景，不能只是两个可达 Operation 的随机拼接。
- [ ] 条件目标必须保存条件观察、实际分支、未选分支和结果证据。
- [ ] 多目标重组必须检查目标间冲突、共享对象、执行顺序和最终可验证性。

## 5. 任务质量门

一个任务骨架只有同时满足下列条件才可交给模型润色：

1. **有意义**：目标对应用户可理解且有持续价值的最终结果；
2. **有依据**：每个 Capability 都具有允许进入任务合成的验证级别和完整 recipe；
3. **有贡献**：每个 Operation 都是达成最终目标所必需，导航和 cleanup 不写入指令；
4. **无冲突**：前置条件、效果、参数和对象绑定相容，最终目标未被后续操作撤销；
5. **可到达**：存在已验证 State 路线和当前 Variant 的可执行 binding；
6. **可验证**：最终结果具有可观察 success predicate / desired outcome；
7. **安全**：只使用允许采集和重新执行的功能，敏感或不可逆目标不进入自动合成。

模型只负责把框架批准的目标和能力计划表达成自然指令，不能新增、删除、替换 Capability，
也不能修改参数或对象绑定。

## 6. 相关工作边界

- **OS-Genesis**：trajectory-first / reverse task synthesis；先交互，再从轨迹反向生成任务。
- **SEE**：screen-first；先从 Screen-Element 图采样候选 Screen，生成有序 subgoals 和高层
  指令，再用 BFS 连接 Screen，并在图路径上生成低层描述。
- **BAGEL / instruction-first 方法**：先从初始 observation 或 action space 提出指令，
  但目标不一定由已验证应用能力和效果约束。
- **本项目目标**：capability-graph-grounded goal-first；先从黑盒探索归纳的已验证能力中
  选择有意义的最终目标，再进行约束组合、实机采集和结果验证。

不得仅以“有图”“先有指令”“存在拓扑关系”或“使用最短路径”声明创新。目标贡献是上述
表示、约束合成与实机验证闭环；是否具有充分新颖性必须通过完整相关工作审计和实验决定。

## 7. 关键实验与验收

至少比较以下四种任务生成方法：

1. Screen 采样 + 图路径生成；
2. LLM 对 Capability 自由组合；
3. 随机 Capability 组合 + 仅可达性过滤；
4. 完整的目标先行、证据约束 Capability 组合。

至少报告：

- 指令自然性与用户目标合理性；
- 无效、冲突、撤销和无共同目的组合比例；
- Capability / 参数 / 对象绑定准确率；
- 实机可执行率、最终业务效果成功率和 cleanup 成功率；
- 新组合比例、功能覆盖、真实动作、模型调用、token、时间和费用；
- Region identity、负证据、约束组合和最终验证的消融结果。

## 8. 当前最近任务

- [ ] 定义目标候选 schema：最终效果、success predicate、用户价值和安全范围。
- [ ] 将 `cleanup_cycle` 从用户任务候选中分离为 out-of-band cleanup。
- [ ] 在按钮级 Capability 之上建立 evidence-backed business Capability regrouping。
- [ ] 实现多 Capability 单目标的前置条件、效果和对象绑定检查。
- [ ] 生成首批目标先行指令并在实机重新采集，保存成功与失败证据。
- [ ] 建立与 SEE 式 Screen 采样及 LLM 自由组合的同预算比较。

## 9. 维护规则

- 本文只保留当前研究目标、仍有效的设计和证据边界。
- 只有实现与要求的验证均完成后，才把 `[ ]` 改为 `[x]`；设计完成、代码存在或单个样例
  成功均不足以勾选需要多应用或端到端证据的目标。
- 目标被否决、替代或证伪后，直接从本文删除；不要保留“废弃”“旧方案”章节。
- 历史通过 Git 和 `design/changelog/` 追溯，不把历史讨论重新复制到本文。
- 修改研究问题、贡献主张、任务合成链、Capability schema、实验验收或相关工作边界时，
  必须在同一任务中同步更新本文。
- `design/CURRENT_FRAMEWORK.md` 与模块文档始终是当前可执行框架真值；本文中的未勾选目标
  不能覆盖它们。
