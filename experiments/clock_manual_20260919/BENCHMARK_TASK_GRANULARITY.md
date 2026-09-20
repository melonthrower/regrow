# Benchmark指令粒度与本实验的任务能力

2026-09-20。核对官方公开任务列表/源码中的少量代表例，不是全量统计。下述中文均为概述。

| 来源 | 实际任务目的 | 指令中的约束/结束边界 | 对本实验的启示 |
| --- | --- | --- | --- |
| AndroidWorld ClockTimerEntry | 配置一个计时器 | 时、分、秒；不启动 | 配置好但不启动也是完整目的，不能降成“输入数字” |
| AndroidWorld ContactsNewContactDraft | 填写联系人草稿 | 姓名、电话、电话标签；不保存 | 不能一律以保存为完成边界 |
| AndroidWorld SimpleCalendarAddOneEvent | 创建日历事件 | 日期、时间、标题、描述、时长 | 用户目标包含对象及多个可设置约束，不是数个输入框任务 |
| OSWorld VLC最大音量 | 提高播放器最大音量 | 目标200%；评估读取配置 | 单个设置修改也有明确用户目的，不需要凑长轨迹 |
| OSWorld Chrome默认字号 | 放大默认网页字体 | 指令要求最大；实现评估数值范围 | 指令语义和评估实现要分开，不能只照抄评估器阈值作任务定义 |

来源：
- [AndroidWorld官方任务表](https://google-research.github.io/android_world/task_list.html)
- [Clock任务与成功检查](https://github.com/google-research/android_world/blob/main/android_world/task_evals/single/clock.py)
- [VLC最大音量任务JSON](https://github.com/xlang-ai/OSWorld/blob/main/evaluation_examples/examples/vlc/9195653c-f4aa-453d-aa95-787f6ccfaae9.json)
- [Chrome默认字号任务JSON](https://github.com/xlang-ai/OSWorld/blob/main/evaluation_examples/examples/chrome/af630914-714e-4a24-a7bb-f9af687d3b91.json)

Benchmark并非全部都是这种粒度：AndroidWorld也有打开应用的任务和多应用组合任务。上述项目不标注本实验的Region边界；“单区块任务能力”是我们据当前采集目标做的筛选，不是宣称这些benchmark天生是Region任务集。

## 当前采用的登记边界

遍历登记：业务对象、该区块可达成的结果/停止边界、可设置约束及观察值域、关联区块/控件、证据和未知项。之后才选定参数、形成自然语言指令并采集。不会把benchmark的参数范围直接灌入当前应用知识。

例如功能名称“配置计时器”、object“待配置计时器”、completion“时长设置完成且未启动”、约束“时长”，比“输入数字”适合指令重组。闹钟则需区分“配置当前闹钟”和“创建并保存闹钟”，不能只看到时间输入框就声称后者可完成。

一个Region内的任务可以有多个控件及参数弹层；涉及独立业务区块合作的组合任务留到后续重组。框架验证引用、存储及流程，Luna负责语义归纳；本次离线测试不证明模型已能稳定按此粒度登记。
