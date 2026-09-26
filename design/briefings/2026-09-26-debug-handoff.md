# 框架 debug 交接包

- [阅读入口](../../to_astra/framework_debug_handoff_20260926_01/START_HERE.md)
- [源码导航](../../to_astra/framework_debug_handoff_20260926_01/DEBUG_MAP.md)
- [环境与检查命令](../../to_astra/framework_debug_handoff_20260926_01/ENVIRONMENT.md)
- [源码清单](../../to_astra/framework_debug_handoff_20260926_01/SOURCE_MANIFEST.json)
- [完整 ZIP](../../to_astra/framework_debug_handoff_20260926_01.zip)

打包当前 Region 逐步遍历实验源码、公共导入依赖、固定提示、相关测试及 Clock/VLC 带图报告。源码是含既有未提交修改的工作区快照，以文件哈希标识，不是仅由 Git HEAD 重建的干净版本。源码和历史证据分别保存；实际凭据、完整运行库和虚拟机依赖不随包提供。

包的源码哈希、Python 语法、主要文档链接和核心入口导入已检查。三组现有离线测试 25 通过、2 失败；原工作区也复现同样的测试替身字段缺失错误，日志保留，框架代码和测试未修改。这是待检查快照，不是已接受的行为基线；未运行全回归、模型或 GUI。

学长从 START_HERE.md 进入即可。包内说明可运行的离线命令，以及真实设备运行仍缺少的配置和路径适配；不承诺开箱即用或历史运行完整重放。本次维护的提交只保存这份交接索引，不把既有未验证源码作为已通过修改提交。
