# 临时逐步遍历器：OSWorld桌面接入

2026-09-22：复用OSWorld /execute与/screenshot接口，在同一run_progress_session→run_task_step→发现/动作/更新流程内切换平台适配器。原Android路径保留；未改原gui_rewalk遍历内核。

manifest.platform=desktop时加载desktop_transport.DesktopRun。desktop提供controller、launch_command、window_class；root/run账本同Android格式，桌面run放desktop_runs，避免Android应用选择器把桌面端当ADB设备。当前启动证据和现有网页入口见records/217_osworld_settings_20260922。网页沿用progress_window及图视图。

支持原八种动作的桌面映射：点击、双击、长按、替换ASCII文本、滚轮、Esc、等待、不投递。坐标为整屏。back仅Esc，不表示任意页面返回；滚动端点表达方向幅度，不拖控件。不扩展hover/任意热键/Unicode输入。输入沿用先聚焦、视觉核对、Ctrl+A、替换及原回执；每个底层命令扣GUI预算，OSWorld非零退出不算成功，投递不自动重试。

截图和X11活动窗口归属用于结果核对；窗口记录不是像素/业务效果证明。异常重启只针对manifest声明的目标应用，不重启VM。平台prompt由transport附加并保存，恢复动态平台由Android改为桌面；公共Android说明改为条件说明。系统设置目标内部设置不因设备级语义自动排除，但关闭远程会话、网络、系统或账号凭据更改仅记录，保护实验现场。

离线30项聚焦测试通过，覆盖桌面命令/非零退出/平台prompt/执行记账与原Android输入恢复，日志artifacts/tmp_tests/desktop_stepwise_20260922/green2.log。初版测试导入路径问题在测试夹具中修正，失败日志保留。四模块语法检查通过。实跑使用217冻结源，现有OSWorld5007，未清理旧窗口、未重置系统设置；是否完成模型动作闭环见运行结果，不能仅凭本页宣称已全应用通过。

实机首段：217的a0001点击搜索图标后搜索框出现，0005更新成功；随后a0002/a0003也已结算，自动继续。首次窗口归属读取因VM无xdotool返回未知（未伪称归属）；当前源码改为xprop读取，独立只读实机探针已得到Settings WM_CLASS并确认匹配。运行中冻结源未热替换，当前段仍保留未知窗口证据，下一段使用修正。修改后仍30项聚焦测试通过，final.log。

2026-09-22 续跑与任务展示：progress把任务reason原文作为purpose展示“探索目的与完成条件”，与受阻原因分开；不生成或补写结束条件。run_manifest.session_limits可为当前run指定每段max_http/max_gui_commands/max_rounds，缺省仍30/30/20；每轮预留6的预算保护不变，预算不进Luna prompt。Settings续段218设120/120/80，保留原图与217冻结证据，新冻结源含xprop修正。14项progress及details测试通过（artifacts/tmp_tests/settings_continue_20260922/green.log）；网页API已读取真实reason。首次续跑截图接口返回非PNG，在GUI投递前停止（1 HTTP、0 GUI）；随后独立读取PNG正常，保留失败并重新开始，最终结果以session账本为准。

2026-09-22 总探索进度：网页复用graph.json中各区块progress.complete，显示已完成/已发现区块；新增区块会增加分母，当前区块任务进度保留。没有改完成判定或遍历流程。修正网页仍写死30次预算的旧文案。14项progress/details检查与浏览器脚本语法通过，实机HTTP读取并验证计数见records/219_region_progress_20260922。仅替换218服务读取的HTML，修改前后副本存219；未热改执行源码或重启运行。
