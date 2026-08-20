# 运行与产物

## 主循环职责

`runtime.py` 只编排固定顺序：前景检查、选择任务、调用主 Agent、绑定 Page/State、结算上一动作、写页面清单、
按需调用区块身份判断、验证并投递一个动作、保存 checkpoint。语义判断不散落在循环分支中。

## 当前产物

- `exploration_ledger.json`：页面、状态、区块 occurrence、规范区块、操作、任务、动作和连接；
- `events.jsonl`：按序保存结构更新、动作和恢复事实；
- `screenshots/`：每轮完整截图；
- `action_attempts/<attempt>/before.png|after.png`：动作证据；
- `_modular_debug.jsonl`：Qwen 输入、原始输出和 token 使用；
- `modular_completion.json`：完成状态、数量、gap 和 bundle 状态。

当前完成报告只证明新账本闭合，不冒充旧 `completion.json`。`bundle_status` 仍为 `not_compiled`，直到新增明确的
新账本到 capability bundle 编译接口并通过桌面、移动端 Clock 真实验收。
