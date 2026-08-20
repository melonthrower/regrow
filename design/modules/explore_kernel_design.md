# 模块化探索内核索引

最后更新：2026-08-21

状态：离线闭环、保存截图 Qwen 接口和桌面 Clock 首个真实跳转已验证；桌面端完整遍历和移动端验收尚未完成。

## 目标

新内核位于 `gui_rewalk/src/core/explore/`，通过 `--modular-explore` 显式启用。旧的
guided、`--autonomous-agent` 和页面会话实验均保留，便于对照和回退；新内核不导入旧遍历循环。

本次重构只保留一个核心原则：

> 主 Agent 判断当前截图中的界面语义和下一步；框架提供紧凑状态、投递动作、保存证据并维护可验证的图。

框架不按应用名、按钮名、控件类型、位置或相似度猜测功能。每个模型字段都必须直接服务于页面清点、
区块复用、操作调度、动作结算或错误修正。

## 模块地图

| 要解决的问题 | 代码 | 当前文档 |
|---|---|---|
| 当前是否仍在目标应用、属于哪个页面状态 | `scope.py`、`location.py` | [位置与页面状态](explore_kernel/location.md) |
| 当前页面是否完整登记了区块和操作 | `inventory.py` | [页面清点](explore_kernel/page_inventory.md) |
| 不同页面中的区块是否为同一稳定组件 | `regions.py`、`agent.py` 的批量判断 | [区块身份](explore_kernel/region_identity.md) |
| 下一项做什么、延期和完成如何保存 | `tasks.py` | [操作任务](explore_kernel/operation_tasks.md) |
| 一个动作是否执行、产生什么真实连接 | `actions.py`、`runtime.py` | [动作与连接](explore_kernel/action_transition.md) |
| Agent 每轮看到什么、提示词是否重复 | `status.py`、`prompts.py`、`contracts.py` | [提示词与状态栏](explore_kernel/agent_context.md) |
| 主循环、证据文件、完成结果和正式编译 | `runtime.py`、`artifacts.py`、`bundle.py` | [运行与产物](explore_kernel/runtime_and_artifacts.md) |

## 模块文档规则

根索引只负责路由，详细内容按需读取。每个模块文档随实现同步维护五类事实：责任边界、Agent/框架接口、
持有状态、可观测的失败信号、最小验证与真实运行缺口。只有影响多个模块的选择才写全局索引或架构决策，
不在每个文档重复系统提示和历史过程。

## 当前闭环

```text
最新截图
  -> 系统前景归属
  -> 主 Agent 报告 Page/State
  -> 新 State 先完成整页清点
  -> 批量复用相邻页面的共享区块
  -> 按已验证图距离选择一个操作任务
  -> 主 Agent 自行路由、定位并执行一个动作
  -> 下一轮用动作前后截图结算
  -> 保存真实连接并继续
```

页面清点和操作探索由同一个主 Agent 完成，但由两个任务阶段隔开：首次到达新状态时必须先清点，
清点完成后才能派发操作。区块身份判断是唯一单独的视觉判断调用；它不规划动作、不审核主 Agent，
只批量回答当前完整区块与已知完整区块是否相同。

## Agent 接口

每轮固定报告：

- 当前应用归属；
- 当前 Page/State；
- 一句当前推进思路；
- 若有待结算动作，报告真实可见结果；
- 可选一个动作。

只有页面清点任务或结构确实变化时才提交完整 `page_report`。它列出所有前景目标应用区块，
以及每个区块中的 `动作 + 控件名 + handling`。`handling` 只有：

- `explore`：需要真实执行；
- `record`：对命令有用但功能已清楚，无需专门执行；
- `defer`：当前禁用、遮挡或缺少具体前置。

## 当前未完成项

- 桌面 Clock 已真实执行 World → Alarms 一次跳转，但尚未完成连续遍历；
- 尚未验证桌面端 Clock 的完整页面清点、返回路线和区块复用；
- 尚未验证移动端 Clock 的手势、系统归属和恢复；
- 新账本尚未编译为最终 capability bundle；
- 新账本尚无独立 resume 入口；
- 页面身份当前由主 Agent 直接报告，真实运行若出现歧义再为 `location.py` 增加最小成对视觉判断。

这些缺口必须由后续真实运行逐个定位到所属模块，不能用本轮离线测试替代。
