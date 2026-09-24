# 临时逐步遍历器：共享区块的行为分离

仅适用于 `experiments/clock_manual_20260919`，不修改主框架或采集器。

- 更新步通过 `region_behavior_split.history` 提供来源入口的真实历史结果，优先当前目标，再补其他来源结果。模型比较动作前上下文、历史及动作后截图，不用计划意图代替实测。
- `source_region_split=null` 表示无需分离；确认不同功能职责时，填写新来源、旧/新上下文、差异依据、图1的来源区块和控件、实际动作控件。普通 `regions/controls` 仍只属于图2。开关值、数据内容、上下文返回目的地变化不触发分离。
- `register_update.commit_update` 在同一快照事务里新建来源，保存图1裁图，将本次真实动作与落点归到它。新控件不复制任务完成、功能或旧边；未执行控件通过正常任务提出环节继续。旧任务不因本次分离而完成，原始请求、投递和旧快照保持不变。
- 双向 `distinct_regions` 保存差异证据，`behavior_context` 披露适用上下文。外观自动身份归一化不能覆盖这些证据；显式合并也不能合并互相分离的对象。第三对象合并保留并重写关系。
- 当图1和图2共用调用编号时，当前控件必须属于动作后的 observation，或重新在图2匹配。图1裁图与图2裁图分目录保存。

入口：`region_behavior_split.py`、`run_task_step.build_attempt_update`、`update_step.build_update_request`、`register_update.commit_update`。固定说明：`遍历prompt/共享/行为差异分离.prompt`。验证结果及边界见本月日志；保存帧模型验证不代表重新执行GUI。

## 拆分后缺少整区裁图的候选召回（2026-09-24）

`visual_region_locator.plan` 的重定位候选排序同时考虑独立控件锚点数量与匹配分数，不再把无整区裁图的拆分目标按缺失 whole.score 排到末尾。相同位置的多个模板命中只计一个锚点；仍最多8个候选，原focus优先。缺少整区边界时仍strong=false、relocate，由模型核对身份，不自动合并或放宽行为差异保护。

显式区块合并同步改写partition_children，避免拆分父区块指向已合并身份。历史重复仍须逐对确认区块/控件和任务目标；参数及实例状态不得因共享导航而相互套用。该修复解决已复现的候选截断，不宣称已解决所有动态内容造成的重复登记。

Terminal原0408保存帧：旧标签栏已存在且三锚点命中，却被第8候选上限排除；修后实际Luna选择same，隔离完整登记23→23、旧控件和任务保留。24项聚焦离线测试通过；保存帧验证0新GUI，所有遍历保持暂停。证据：experiments/clock_manual_20260919/records/identity_pause_20260924。

正式维护结果：Terminal显式合并r0023→r0024及五对控件，43→42区块；保留10项任务、11笔动作与全部旧快照，仅原done且目标已核对的四对入口建立equivalent关系，不新增完成状态。16路各自冻结源仅移植本次两文件三处修改，各3项定向测试通过（共48项）；队列source及运行framework_source已指向新副本，STOP/pending/计数/状态保留，未恢复GUI。Retro/Writer的其他疑似重复尚未批量合并，不能称全图去重完成。

## 来源动作候选与单张历史区块裁图（2026-09-24）

正常更新由 `source_region_candidates` 提取同一已确认control+同operation最近3笔已执行历史，排除本次/后续动作；历史可交互落点只是候选，变化区域优先，不断言都是该动作新打开。全图视觉命中及动作前区块保留，支持不同控件到达同一目的区块。

在既有更新调用末尾最多附1张身份参考裁图，不增加模型调用。来源裁图核对历史result_call与after_observation；跨入口参考使用实际匹配的历史观察。有匹配成功的跨入口候选时，不由失败的来源匹配占据唯一裁图；低分本身不拒绝候选。参考图使用本轮完整名称标签，与登记region_names一致。任务历史图保留，当前画面始终为图2。

固定手册 `共享/来源动作与区块对照.prompt` 要求整体职责范围对应、区分历史/当前状态，未知旧身份使用既有uncertain；不同入口的动作分别登记，目的区块可复用，不自动并记录、继承实例参数或完成其他入口任务。入口：run_task_step.build_attempt_update → source_region_candidates → update_step，登记仍走原previous_name/commit_update。

24项聚焦检查通过；16个旧运行副本移植本次增量，并复用既有历史附图合同（至少2图、更新取第2图），各11项通过。3次实际Luna保存帧调用中，首份Terminal回复有历史焦点串入和未知身份误激活；补明确规则后复测及读者审核通过。最终Terminal/Clock完整隔离登记43→43、10→10；Clock验证不同入口到旧区块。0新GUI、正式图不改、全部暂停。证据在 records/source_identity_integration_20260924；不代表长期实机或全应用验证。尚未刷新已缓存的旧pending请求，之后新构建的更新请求生效。
