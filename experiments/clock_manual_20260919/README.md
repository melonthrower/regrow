# Clock 人工引导探索 · 2026-09-19 起

- [PIPELINE_DESIGN.md](PIPELINE_DESIGN.md)：统一设计入口，按存储、历史、发现、动作、更新、异常检测/分派组织，逐项标注实现和验证状态。
- [遍历prompt/](遍历prompt/README.md)：按功能拆分的固定指令与输出schema。
- [REBUILD_DIRECTION.md](REBUILD_DIRECTION.md)：重组实施与验证记录；后续当前设计集中到统一文档。
- [LUNA_RECORDING.md](LUNA_RECORDING.md)：Luna原始输出与Region证据布局，早期停点属于历史。
- [FLOW_BASELINE.md](FLOW_BASELINE.md)：原框架源码副本、阶段驱动器及早期重放。

当前停点：luna_runs/clock_region_20260919_01累计8模型调用、2真实动作。Privacy policy点击进入Chrome欢迎页，call0008以同一动作的前后图验证异常字段及恢复分支候选；尚未返回、未进入下一动作。统一更新已由register_update.py实际提交；恢复执行尚未接线。当前入口为run下knowledge_current.json，下一分支recover_scope尚未执行。现场若继续操作必须重新截图，不能把保存状态当最新界面。

工作目录 /data/shenghonghui/projects/GUI-ReWalk；设备emulator-5690。records/保存人工比较与报告，luna_runs/保存真实请求/回复、截图、动作、图快照及运行元数据；两者不混为模型结果。旧记录不覆盖，运行证据不提交Git。这里是重组实验，不是旧正式框架已完成迁移的声明。

2026-09-20：发现/更新登记与历史读取已统一为名称直达、观察追加的Region结构。控件ID仅作后台引用，给Luna的上下文不含ID。当前记录从knowledge_current.json进入；region_records为旧历史。实际查看[最新菜单记录](luna_runs/clock_region_20260919_01/knowledge_snapshots/a0002-0008-6720f5021216/regions/r0003/region.json)、[框架生成上下文](records/015_region_knowledge_20260920_01/context/dynamic.prompt)和[验证报告](records/015_region_knowledge_20260920_01/REPORT.md)。副本stepwise目录已同步维护源码并用于实际登记；原主框架未改。

最新精简入口：[菜单JSON](luna_runs/clock_region_20260919_01/knowledge_snapshots/a0002-0008-d2131ccb19c3/regions/r0003/region.json)、[上下文](records/016_region_slim_20260920_01/context/dynamic.prompt)、[来源及验证](records/016_region_slim_20260920_01/REPORT.md)。不再保存bbox/icon_bbox或区块history/exploration，按控件图匹配当前所附帧；进度从实际动作推导。0007/0008属于同一次a0002的复核，不增加探索步。
