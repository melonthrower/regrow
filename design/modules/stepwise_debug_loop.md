# 临时逐步遍历器的监督修复闭环

入口：`experiments/clock_manual_20260919/debug_loop.py <apps.json> <output>`，使用现有 guiwalk-android Python。完整当前说明见 [DEBUG_LOOP](../../experiments/clock_manual_20260919/DEBUG_LOOP.md)。这是复制的研究遍历器外围监督，不接入主 `gui_rewalk` 的 Router，也不修改采集模块。

监督器用两个运行槽公平轮转现有 run，每轮复用 `run_progress_session.py step`，同设备互斥、不抢占现有遍历；候选修复串行。STOP请求在当前步骤收尾后生效，取消STOP并重新运行同入口可恢复用户暂停。预算暂停、服务拒绝和needs_attention不自动视为恢复。

框架错误归档后，每应用每 kind＋stage 累计最多三轮隔离候选：代码/提示修复 → 原版失败与候选通过的行为测试 → 陌生读者独立阅读/意图对照 → 实际Luna保存帧 → 语义复核 → 单轮现场试跑。未结算、repair_pending或同一无进展循环不能推广。候选失败撤回源码选择，保留实际动作与图证据，不倒退图。只对验收应用选择新冻结版本，不热更新其他运行。

HTTP与GUI沿原session_limits跨轮累计；候选Luna HTTP同样入账。Codex开发/审核会话的调用与usage另存，不冒充Luna HTTP数量。截图/设备等待不触发代码修改；原图完成、一个区块完成、暂挂以及应用仍待发现必须分开。

该闭环不保证未知入口穷尽，也不创建缺失VM。两个设备若均长期等待截图，会占满运行槽；需暂停相应等待以腾出槽。实际验证范围见当月日志及 `experiments/clock_manual_20260919/records/debug_loop_20260923`，不得将注入错误测试当成正式图现场修改。

本轮修正：错误额度按每应用的 kind＋stage 累计三次，解释措辞变化不另开额度；旧问题计数恢复时合并保留，不清零。进度摘要加入功能复核有效性，并移入 debug_progress.py，由所选候选动态加载。旧冻结版本无此文件时使用监督器模块、仍读取旧任务实现。停滞验收用候选算法同时计算试跑前后，算法改变本身不算进展。常驻 debug_loop.py/debug_candidate.py 不允许自动候选修改，需外部验收重启。保存帧调用显式定位仓库导入依赖。

系统无响应提示按blocking_popup处理，不登记业务区块/控件或任务依赖；Wait后复发且标题确认是非目标系统组件时，可关闭该组件，动作后新图确认再回发现步，不据此声明永久恢复。此次Markor/Tasks各1次GUI恢复、合计4次实际Luna调用，10项恢复邻接测试通过。历史误登记保留供后续审计，未自动清除。
