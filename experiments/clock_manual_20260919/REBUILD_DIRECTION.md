# 新遍历流程的重组方向

这次不是让旧ExplorationRuntime逐步兼容新协议。旧框架副本作为可查来源；新遍历流程只继承已证明需要的部分，不默认接上旧Page/State身份、任务池、路由与多层Reviewer。

## 责任边界

- 基础设施：复用模拟器/虚拟机连接、截图、点击/滑动/按键、模型通信、实际预算与请求日志。它们不解释Region身份或决定探索顺序。
- 遍历流程：首次观察→选择→目标/后果核对与一次投递→前后结果及Region增量→暂停；后续从选择继续。阶段驱动器已存在，实时适配器统一接线尚未完成。
- Region工作记录：每个Region含区块信息、控件、出现记录、背景状态提案、从该区块出发的transitions。目标Region的reached_by只记录来源索引，不等于可执行返回边。
- 原始证据：截图、模型请求/原答、动作投递和前后图保持不可改写；工作记录由其物化。提示词按职责独立维护。

当前没有理由原样继承：独立Page/State身份调用、默认多Reviewer串联、先完成全清单才能继续、每步重登旧内容，以及多种并行探索模式。它们若以后确有作用，应从具体缺陷和对照结果重新引入，而不是默认带入。

明确保留：前景按输入职责定义，系统/被接管背景不当当前功能；独立控件归属；真实操作前后证据；未知与失败记录；Region/控件视觉材料；历史相关内容复用；动作前的目标与后果核对。安全范围、实际预算、证据保存不因精简调用而取消。

## 本次已经落地

stepwise_flow.region_records 从真实graph_snapshots/0002物化region_records/0002/r0001.json等三份文件。r0001.transitions包含c0001/a0001→r0003；r0002只有背景状态提案，无transition；r0003.reached_by引用r0001，transitions为空。图与动作语义未经人工暗改，原模型不确定性保留。

这只是新内核中的工作记录视图和已有阶段顺序，并非已完成新运行内核；模型输入构造、跨轮历史、GUI执行和物化尚未统一到一个实机入口。下一次流程接线以实际3份模型请求/原答及1次动作的基线为准，不能无声明改变模型任务或插入调用。返回、Region复用、滚动等行为等待逐步实走后设计，不先重写庞大调度器。

## 2026-09-20 区块历史请求组装

已实现 `stepwise_flow.assemble_region_choice`，`StepwiseFlow.choose_from_graph` 在选择阶段调用它并保存 choose_request，再进入原 choose。独立入口 `render_region_context.py <graph> <observation> <region> <new-output>` 调用同一个组装函数，离线导出固定片段、动态历史、完整请求、原回复schema、进度、来源图和截图；无API/GUI。本次真实图输出在 records/008_region_context_20260920_01。

固定提示复用证据边界、单步动作建议、选择探索入口，新增独立的历史上下文/区块探索披露.prompt。动态内容来自指定观察的直属控件、截止该观察的动作、进入边、动作结果及不确定性原文。正文用名称，回复引用表仍用现有control_ref/region_ref，不增加别名回复协议。它读取本试验图合同，不支持旧modular账本；未统一实机适配器。

进度只统计本观察已登记入口：有执行回执、有模型可见变化、有未确认尝试、所提供图无记录。不同状态计数可能重叠；重复动作不重复计算入口。动作记录未提供时无记录数为null，无法确定进度。区块完成始终未评估；功能/目标区块完成未实现，不能据计数宣称全覆盖。清单外、其他观察未可见控件不在当前分母。不会替用户虚构三个菜单项已探索的历史。

验证：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest tests/test_region_stepwise_context.py tests/test_region_stepwise_flow.py -q --basetemp artifacts/tmp_tests/region_context_20260920_01/green2`，12 passed。首次测试暴露夹具只增加区块而未声明控件在本次观察可见，修正夹具后通过；保留各轮日志。保存图实际组装得菜单5入口/0有执行回执/5无动作记录。仅离线执行，不是模型效果或实机遍历验收。
