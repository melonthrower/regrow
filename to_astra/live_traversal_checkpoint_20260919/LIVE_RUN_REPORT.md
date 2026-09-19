# 修复后真实运行报告（2026-09-19）

当前源码 HEAD：`6b06c96348567eb2e399a1482e7b4fff5e7d56d7`。人工 release 保持关闭；三条 lane 均 `user_interventions=0`。

|lane|平台|HTTP|GUI|人工干预|结果|停止原因|关键结论|
|---|---|---:|---:|---:|---|---|---|
|android_markor|android|18|4|0|partial|report_correction_exhausted|a10 success=True；a11 settled=False|
|android_tasks|android|4|1|0|partial|report_correction_exhausted|真实启动与 Reviewer 进入；0 探索 GUI|
|desktop_vlc|desktop|4|0|0|partial|report_correction_exhausted|启动/清单进入真实 Reviewer；0 探索 GUI|

## Markor 原断点

- `a10` 点击 archive 已在本轮真实账本中 `action_settled: success`，目标落点为 `s7`；当前 `new_state` 的空 `state_ref` 通过了准入并继续执行后续 `a11`。
- `a11` 打开 `archive_note.md` 后，Reviewer 三轮指出删除按钮语义错误，最终 `PARTITION_VISUAL_UNCONFIRMED` 耗尽；结果保留为未结算/未知，不改写为成功。

## 环境

- `/data/shenghonghui/android-sdk/platform-tools/adb devices -l` 返回多个 `device`，5690/5692 均 boot 完成并通过写入探针。
- 5006/5007 截图接口和授权容器运行正常；desktop VLC 在清单审核阶段停止，非环境启动失败。
- 根盘仍 0 可用、`/data` 约 26 GB；没有创建新 AVD、没有 kill 共享设备、没有清理旧证据。

## 采集

- 本轮完整业务采集 episode：0；没有把探索动作或历史 Clock episode计入采集。
- 采集闭环仍需先修正/绕过当前清单 Reviewer 纠正耗尽，并确认业务对象写入/清理授权后再运行。
