# 临时逐步遍历器的监督修复闭环

入口：`experiments/clock_manual_20260919/debug_loop.py <apps.json> <output>`，使用现有 guiwalk-android Python。完整当前说明见 [DEBUG_LOOP](../../experiments/clock_manual_20260919/DEBUG_LOOP.md)。这是复制的研究遍历器外围监督，不接入主 `gui_rewalk` 的 Router，也不修改采集模块。

监督器用两个运行槽公平轮转现有 run，每轮复用 `run_progress_session.py step`，同设备互斥、不抢占现有遍历；候选修复串行。STOP请求在当前步骤收尾后生效，取消STOP并重新运行同入口可恢复用户暂停。预算暂停、服务拒绝和needs_attention不自动视为恢复。

框架错误归档后，最多三轮隔离候选：代码/提示修复 → 原版失败与候选通过的行为测试 → 陌生读者独立阅读/意图对照 → 实际Luna保存帧 → 语义复核 → 单轮现场试跑。未结算、repair_pending或同一无进展循环不能推广。候选失败撤回源码选择，保留实际动作与图证据，不倒退图。只对验收应用选择新冻结版本，不热更新其他运行。

HTTP与GUI沿原session_limits跨轮累计；候选Luna HTTP同样入账。Codex开发/审核会话的调用与usage另存，不冒充Luna HTTP数量。截图/设备等待不触发代码修改；原图完成、一个区块完成、暂挂以及应用仍待发现必须分开。

该闭环不保证未知入口穷尽，也不创建缺失VM。两个设备若均长期等待截图，会占满运行槽；需暂停相应等待以腾出槽。实际验证范围见当月日志及 `experiments/clock_manual_20260919/records/debug_loop_20260923`，不得将注入错误测试当成正式图现场修改。
