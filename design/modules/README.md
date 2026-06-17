# 模块文档索引

> 每次修改代码后，在对应模块文件的「修改历史」追加记录。

## Phase 1: 图探索

| 文件 | 模块 | 文档 |
|------|------|------|
| `gui_rewalk/src/core/graph/traversal.py` | BFS 探索引擎 | [traversal.md](traversal.md) |
| `gui_rewalk/src/core/graph/state_graph.py` | 状态图数据结构 | [state_graph.md](state_graph.md) |
| `gui_rewalk/src/core/graph/exploration_memory.py` | 探索记忆 | [exploration_memory.md](exploration_memory.md) |
| `gui_rewalk/src/core/graph/app_filter.py` | a11y 元素过滤 | [app_filter.md](app_filter.md) |
| `gui_rewalk/src/core/graph/trajectory_composer.py` | 轨迹组合 | [trajectory_composer.md](trajectory_composer.md) |
| exploration_logger / cost_tracker / scroll_discovery | 支撑模块 | [phase1_support.md](phase1_support.md) |

## Phase 2: 场景生成

| 文件 | 模块 | 文档 |
|------|------|------|
| `task_atom_extractor.py` | Step 1: 原子任务提取 | [task_atom_extractor.md](task_atom_extractor.md) |
| `capability_synthesizer.py` | Step 0: 页面功能合成 (D12) | [capability_synthesizer.md](capability_synthesizer.md) |
| `subtask_chain_builder.py` | Step 2: 子任务链构建 | [subtask_chain_builder.md](subtask_chain_builder.md) |
| `branch_node_finder.py` | Step 3: 分支点发现 | [branch_node_finder.md](branch_node_finder.md) |
| `task_composer.py` | Step 4: 任务组合 | [task_composer.md](task_composer.md) |

> Phase 2 文件均在 `gui_rewalk/src/core/scenario/` 下

## Phase 3: 轨迹采集与导出

| 文件 | 模块 | 文档 |
|------|------|------|
| `scenario_executor.py` | 场景执行器 | [scenario_executor.md](scenario_executor.md) |
| `command_planner.py` | 命令规划器(命令→VLM拆功能→多目标拓扑/优先级调度, D23) | [command_planner.md](command_planner.md) |
| `export_benchmark.py` | 导出器 | [export_benchmark.md](export_benchmark.md) |
| `feature_inventory.py` | 特征清单 | [feature_inventory.md](feature_inventory.md) |
| graph_supplement / graph_enricher / frontier_predictor / scenario_generator | 支撑模块 | [phase3_support.md](phase3_support.md) |
| `_debug_server.py` | 交互式采集调试台(桌面/移动端, D23) | [mobile_collection_debug.md](mobile_collection_debug.md) |

## 环境与配置

| 文件 | 模块 | 文档 |
|------|------|------|
| gui_gen_agent / desktop_gui_gen_env / gui_detector / osworld_reload | 环境层 | [env_and_config.md](env_and_config.md) |
| config.py / prompt.py | 配置与 Prompt | [env_and_config.md](env_and_config.md) |
| run_scenario_pipeline.py / run_random_walker.py | 运行入口 | [env_and_config.md](env_and_config.md) |

## Android（手机端）

| 文件 | 模块 | 文档 |
|------|------|------|
| android_a11y_converter / android_controller / android_gui_gen_env / mobile_ops | 手机端适配层 | [android_support.md](android_support.md) |
