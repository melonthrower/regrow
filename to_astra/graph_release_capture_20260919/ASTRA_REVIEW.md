# 本轮回报：图集首版与采集闭环阻塞

## 结论

本轮完成同版本跨应用保存输入核对，并生成基于历史 coverage100 结果的可信局部图索引。Markor 修复不再只看单个应用：Joplin、Files、Broccoli、VLC、Writer 等存在 `new_state + state_ref=""` 保存输入；Android Settings、Pro Expense、Retro Music、Gallery、GNU Image、Writer、桌面 VLC 的 edits 保存输入均按当前 parser 和 JSON Pointer 合同应用成功。

本轮没有新的模型请求、GUI 动作、图增长或完整业务 episode。Android 与桌面各 1 条历史 4 步 Clock episode 仅作为格式基线，来自此前有监督运行，不计入本轮无人值守产出。

## 图集

`GRAPH_RELEASE.md` 和 `GRAPH_INDEX.json` 按应用分开记录：可信局部图、只有导航/部分图、需要补探、初始化/授权阻塞；保留图路径、HTTP/GUI、成功动作、新转移、直属完成和停止原因。空白启动、错误前景、pending/uncertain 不进入可采集清单。

## 跨应用核对

|样本|结果|边界|
|---|---|---|
|Markor a10|已有三份同一 a10 报告继续通过|不是三个应用，不是完整 runtime/实机闭环|
|Joplin 新 State|保存输入确认来源动作、动作因果和空 `state_ref` 形态|没有对应新版实机结算证据|
|Android Settings / Pro Expense / Retro Music / Gallery|edits 解析和应用成功|未发新模型请求|
|GNU Image / Writer / 桌面 VLC|edits 解析和应用成功；Writer 空 State 无 previous action，标为非本补丁范围|未启动桌面实机|

## 采集与吞吐

当前新尝试数、合格 episode、端到端耗时、合格率、每小时产量均为 0/未获得。已有历史数据格式核对通过：Android 1 episode/4 steps，桌面 1 episode/4 steps，`actual_primitives_exact=true`，但 `training_run=false` 且有监督。

## 当前阻塞

- `adb devices` 没有可用设备。
- `/` 系统盘可用空间为 0；`/data` 约剩 26 GB。没有启动新 AVD 或写入系统盘。
- 旧桌面容器很多，但没有完成一个明确独占、起点可信且可写证据的现场确认；不复用未知归属窗口。
- 现有历史采集指令引用 Windows 反斜杠路径，且对应 source ledger 已不在当前工作树，`--validate-only` 无法直接复核。

## 下一步

先恢复一个授权 Android 设备和一个独占桌面现场，保存启动命令、退出状态、stdout/stderr 和起始截图；再从已有成熟局部各跑一个完整业务闭环，随后用同一批任务测尝试数、合格率和耗时。当前没有依据承诺 9 月 20–21 日 2,000+4,000 条目标。
