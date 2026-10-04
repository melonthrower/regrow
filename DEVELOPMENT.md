# 本地开发入口

当前逐步遍历器的开发源码与模块文档在[活动开发checkout](artifacts/tmp_tests/clock_continue_20261003_01/docs-worktree/DEVELOPMENT.md)。

- [按三步主流程、异常处理与共享能力找代码和prompt](artifacts/tmp_tests/clock_continue_20261003_01/docs-worktree/design/modules/stepwise/README.md)
- [修改时核对跨步连接](artifacts/tmp_tests/clock_continue_20261003_01/docs-worktree/DEVELOPMENT.md#change-connections)
- [按流程和模块找测试](artifacts/tmp_tests/clock_continue_20261003_01/docs-worktree/tests/STEPWISE_INDEX.md)
- [任务规划：现行实现与待实现方案](artifacts/tmp_tests/clock_continue_20261003_01/docs-worktree/design/modules/stepwise/tasks.md)

本根目录保留原GUI-ReWalk仓库、历史代码、依赖和实验原件；它的逐步源码比活动checkout少了地图/历史投影等文件。修改当前逐步框架时先进入上述checkout，不在两个位置交替修改同一功能。其他框架工作按根目录原模块文档定位。

活动checkout虽位于历史临时目录下，却是有效Git worktree，并有未提交候选源码；不得按临时测试输出删除。当前地图修复候选仍未通过完整语义验收。查看该checkout的Git状态与模块记录，不能把工作树内容全部视为已验证。

真实实验保留原run位置；新记录集中在本工作区的 `artifacts/runs/`，导航检查按批次保存在 `artifacts/tmp_tests/<唯一批次>/`，审阅包保存在 `to_astra/<唯一批次>/`。具体批次与验证结论见活动checkout的月度变更记录，旧包不覆盖。冻结运行以其run_manifest中的源码为准，不受checkout新修改自动影响。

导航整理保留源码、测试和运行证据原位置。将来迁移活动checkout到长期目录时，必须一并更新本页和引用它的工作方式，并核对旧运行的源码引用；不能只复制目录再维护两份。
