# 临时逐步遍历器：共享区块的行为分离

仅适用于 `experiments/clock_manual_20260919`，不修改主框架或采集器。

- 更新步通过 `region_behavior_split.history` 提供来源入口的真实历史结果，优先当前目标，再补其他来源结果。模型比较动作前上下文、历史及动作后截图，不用计划意图代替实测。
- `source_region_split=null` 表示无需分离；确认不同功能职责时，填写新来源、旧/新上下文、差异依据、图1的来源区块和控件、实际动作控件。普通 `regions/controls` 仍只属于图2。开关值、数据内容、上下文返回目的地变化不触发分离。
- `register_update.commit_update` 在同一快照事务里新建来源，保存图1裁图，将本次真实动作与落点归到它。新控件不复制任务完成、功能或旧边；未执行控件通过正常任务提出环节继续。旧任务不因本次分离而完成，原始请求、投递和旧快照保持不变。
- 双向 `distinct_regions` 保存差异证据，`behavior_context` 披露适用上下文。外观自动身份归一化不能覆盖这些证据；显式合并也不能合并互相分离的对象。第三对象合并保留并重写关系。
- 当图1和图2共用调用编号时，当前控件必须属于动作后的 observation，或重新在图2匹配。图1裁图与图2裁图分目录保存。

入口：`region_behavior_split.py`、`run_task_step.build_attempt_update`、`update_step.build_update_request`、`register_update.commit_update`。固定说明：`遍历prompt/共享/行为差异分离.prompt`。验证结果及边界见本月日志；保存帧模型验证不代表重新执行GUI。
