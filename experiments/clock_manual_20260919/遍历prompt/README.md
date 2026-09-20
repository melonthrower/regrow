# 可独立编辑的提示词

区块识别/区块控件识别.prompt 只负责控件识别语义；历史读取、坐标规则、任务范围和输出字段分别维护，不混进该文件。流程/01_发现.json 明确首屏观察组合顺序，assemble.py 按该清单加载。输出格式/首屏观察.schema 单独提供 API 响应 Schema，不在任务指令里重复写输出顺序。其他功能片段按后续轮次选择，本轮未启用。

动态输入不使用自由填写的自然语言首屏模板。assemble() 从实际 PNG 读取尺寸和哈希；调用者显式传入截图来源和本轮记录集。None 表示未提供，[] 表示所提供集合为空；不能推断无历史操作。命令回执作为记录保留，当前页面/默认状态/前景归属由模型看图判断。

每轮保存所有实际片段及哈希、system/user/schema、原图、原答和人工比较。旧 prompt 已冻结在 records/002_prompt_separation/previous_prompt，Git 亦保留历史，不再维护两套入口。

本组装器是独立试验入口，尚未接入正式框架的 live ledger；调用者负责选择和提供真实记录，不能伪造来源。测试分别验证组装合同和保存帧模型质量。

首轮启用当前确认的前景/分区/控件指令；未启用独立历史读取或身份比较片段。输出已改为结构化Region/控件数组及独立排除项，以本轮数组索引表达归属，程序分配记录ID。首轮为1次Clock现场观察，不是多应用准确率验证。

## 按流程调试

- 流程/01_发现.json：发现区块/控件，只观察建档；assemble.py读取。
- 流程/02_动作选择.json：读取区块历史，选择一个动作；stepwise_flow.assemble_current_context读取当前已提交记录后组装；assemble_region_choice只作保存图重放。没有分区/控件清单识别指令，不要求control_ref或region_ref。
- 程序执行：没有模型prompt；检查目标和后果后投递一次，保存回执与前后截图。
- 流程/03_结果核对.json：动作前后比较、结果与Region增量；由update_step.build_update_request读取；固定指令已切换为当前更新prompt，统一登记已实现，实机恢复仍待接线。复用识别片段仅用于新出现/变化内容，不是重新做整屏发现。当前更新以名称关联候选，持久编号留在后台。

上述JSON只组织固定片段和schema；历史、截图等动态内容单独组装。内部请求的backend_candidates用于后台关联，不包含在模型user/system输入中。坐标与描述不唯一匹配时保持unresolved；不凭旧框保证当前身份或自动执行。

更新步当前使用动作后更新.schema，action_result仅包含exception、description、evidence，不再输出独立范围字段或goal_status。exception为none/external_app/uncertain；none不是成功。03清单是当前唯一更新组装清单，旧实际请求保留原schema快照。update_step.route_update产生分支候选，由register_update.commit_update完成正式提交；恢复执行仍待接线。

当前区块不在可交互清单或有待处理分支时，生成region_history且不组装动作prompt/schema。内部ID仅供后台关联；名称不是持久身份，改名保留引用，同名不猜。

2026-09-20：更新schema取消remaining_entries/region_completion；不要求模型重列未探索控件或判断整区完成。动作历史由已登记尝试派生，复核不算新动作。原始bbox仍用于当轮裁剪，长期Region记录只留图像及来源；动作后台改用控件图与所附帧匹配。旧调用使用其冻结schema验原答，新schema本轮只离线验证，未新增模型调用。

异常恢复：异常处理/返回目标应用.prompt为唯一固定恢复指令，recovery.build_request动态拼接本次异常动作历史；recovery.SCHEMA输出back/restart_app/none。后续仍调用03正常更新清单，不增加恢复专用观察prompt。call0009/call0010已实测一次返回成功；重启保底仅离线验证。
