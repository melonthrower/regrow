# Clock 人工引导探索 · 2026-09-19

- [遍历prompt/](遍历prompt/README.md)：按功能拆分的固定指令、独立输出 Schema。
- [assemble.py](assemble.py)：从截图和显式提供记录组装动态上下文，不推断页面内容。
- [LUNA_RECORDING.md](LUNA_RECORDING.md)：独立 Luna 输出及 Region 图证据目录 `luna_runs/clock_region_20260919_01/`，已准备、未运行。
- records/000_environment/：启动与清理证据副本，原件保留。
- records/001_first_screen/：原计划首屏实机观察，尚未执行。
- records/002_prompt_separation/：此次拆分、保存帧测试和人工核对。

每轮记录原图/裁剪、完整请求/原答、prompt 快照与哈希、人工比较、动作结果和记忆增量。修正追加，不能覆盖模型原答或历史图。维护文件提交 Git，研究证据 records/ 不提交。

工作目录 /data/shenghonghui/projects/GUI-ReWalk，设备 emulator-5690。清理后独立建账；历史保存帧仅用于 prompt 测试，不能作为当前设备状态或新遍历成果。这里是试验方案，不是正式框架当前合同。

首轮实机观察：luna_runs/clock_region_20260919_01 已停在1次Luna回复，2 Region/7控件候选、0 GUI；原图/控件图/图标图及图快照已保存，人工检查见 records/003_clock_first_luna/REPORT.md。

首次动作已执行：Luna自主选择三点菜单，1次tap后新增溢出菜单Region及5入口；本运行累计3模型请求/1GUI，停在菜单。人工核对见records/004_clock_first_action/REPORT.md，背景交互范围仍未验证。

[FLOW_BASELINE.md](FLOW_BASELINE.md)：框架源码副本、与当前手动过程一致的阶段驱动器及离线重放。显式Region跳转视图见records/005_framework_copy/region_transitions.json；实时适配器统一接线尚未完成。

[REBUILD_DIRECTION.md](REBUILD_DIRECTION.md)：复用基础设施、重新组织遍历流程；实际按Region组织的工作记录位于luna_runs/clock_region_20260919_01/region_records/0002/。
