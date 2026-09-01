# Pending 报告纠正与死锁收束

最后更新：2026-09-01

状态：2026-09-01 已实现结构化 settlement错误、合同纠正卡、两轮上限和保守释放。新鲜 supervised Clock partial run 中2个 settlement错误都在第一轮纠正后正常结算，0次预算耗尽、0次重复GUI动作；运行因另一 ambiguous Timer重复问题被Codex停止，不能替代完整或无监督验收。

## 目标

一个真实 GUI 动作只能投递一次。Luna 对其 before/after 的报告若不符合合同，框架必须指出精确
错误并只让 Luna 修正报告；同一 pending 不得形成无上限模型循环，也不得重复 GUI 动作。

## 结构化错误

settlement 不再只抛自然语言 `ValueError`。错误包含：

```text
code
field_path
expected
received
message
```

典型错误包括 owner 不在来源 Variant、owner/action 不唯一、primitive 不一致、function Region
不属于来源、参数缺少 completed owner、参数信息缺失或冲突。

runtime 将其投影为只读 `合同纠正卡`：

```text
pending_attempt_ref
error_code
field_path
expected
received
accepted_facts
required_change
forbidden
correction_count / correction_limit
```

纠正轮只允许修改 `previous_action`，不执行新 GUI 动作，不重报 Page inventory。

## 两轮上限

- Luna 第一次合法 JSON 报告若 settlement 失败，返回一张精确纠正卡；
- 下一次报告仍失败时，框架不再调用 Luna；
- parser/schema 自身已有一次内部纠正；两次仍无法解析时直接进入相同收束，不启动新的 runtime 轮。

计数绑定 `attempt_ref`，不因 Luna 改写 reason 或错误文字而重置。

## 超限收束

超限后：

1. 保存 Luna 原始回复、结构化错误和 correction count；
2. 丢弃无法安全绑定的 completed/function/parameter 声明；
3. 用前后图现有保守差异把 Attempt 保存为 `no_effect` 或 `uncertain`；
4. 将本次实际 Operation/Task 标为 failed gap，防止相同动作被另一轮重新投递；
5. 清空 pending，下一轮取得 fresh screenshot 并继续其他任务。

框架不从自然语言 reason 判断成功，不伪造 Operation evidence。

## 验收

- 同一错误报告重复二十次的 fake Luna 最多只被消费两轮；
- 始终只有一个 ActionAttempt，不增加 GUI action；
- 第一轮上下文含具体错误码、字段路径、期望和已接受事实；
- 第二轮后 pending 被释放，Attempt证据保留，实际 Operation形成 failed gap；
- 正确的第二轮报告仍能正常结算，不被强制失败；
- 已有动作拒绝、Page冲突、参数no-effect和Region identity上限保持不变。
