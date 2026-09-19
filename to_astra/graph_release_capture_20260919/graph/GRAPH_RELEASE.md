# Regrow 图集首版（2026-09-19）

来源：`artifacts/coverage100_20260918_01` 的历史 coverage100 结果；本轮没有新模型请求、GUI动作或图增长。

分类依据：可信成功动作/转移/直属 Region 证据进入局部图；空白首帧、错误前景、仅启动和未确认结果不进入可采集清单。完整业务原子仍需单独证据。

|平台|应用|分类|HTTP|GUI|成功动作|新转移|直属完成|停止原因|图|
|---|---|---|---:|---:|---:|---:|---:|---|---|
|android|android_camera|navigation_or_partial_graph|5|2|1|0|0|location_or_foreground_unconfirmed; no blind recovery|`artifacts/coverage100_20260918_01/android_android_camera/explore/modular_graph.json`|
|android|android_clock|navigation_or_partial_graph|7|3|1|1|5|location_or_foreground_unconfirmed; no blind recovery|`artifacts/coverage100_20260918_01/android_android_clock/explore/modular_graph.json`|
|android|android_files|navigation_or_partial_graph|49|12|11|7|4|location_or_foreground_unconfirmed; no blind recovery|`artifacts/coverage100_20260918_01/android_android_files/explore/modular_graph.json`|
|android|android_settings|needs_exploration_or_blocked|4|1|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_android_settings/explore/modular_graph.json`|
|android|audio_recorder|needs_exploration_or_blocked|4|1|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_audio_recorder/explore/modular_graph.json`|
|android|broccoli|navigation_or_partial_graph|69|17|15|15|4|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_broccoli/explore/modular_graph.json`|
|android|clipper|navigation_or_partial_graph|2|1|0|0|1|complete|`artifacts/coverage100_20260918_01/android_clipper/explore/modular_graph.json`|
|android|joplin|navigation_or_partial_graph|31|9|7|6|2|location_or_foreground_unconfirmed; no blind recovery|`artifacts/coverage100_20260918_01/android_joplin/explore/modular_graph.json`|
|android|markor|navigation_or_partial_graph|11|3|1|1|3|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_markor/explore/modular_graph.json`|
|android|miniwob|needs_exploration_or_blocked|18|1|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_miniwob/explore/modular_graph.json`|
|android|opentracks|navigation_or_partial_graph|12|3|1|1|0|action_result_unconfirmed|`artifacts/coverage100_20260918_01/android_opentracks/explore/modular_graph.json`|
|android|osmand|navigation_or_partial_graph|2|1|0|0|1|complete|`artifacts/coverage100_20260918_01/android_osmand/explore/modular_graph.json`|
|android|pro_expense|navigation_or_partial_graph|30|7|5|5|4|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_pro_expense/explore/modular_graph.json`|
|android|retro_music|needs_exploration_or_blocked|9|2|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_retro_music/explore/modular_graph.json`|
|android|simple_calendar_pro|navigation_or_partial_graph|26|6|4|4|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_simple_calendar_pro/explore/modular_graph.json`|
|android|simple_draw_pro|navigation_or_partial_graph|10|3|1|1|1|action_result_unconfirmed|`artifacts/coverage100_20260918_01/android_simple_draw_pro/explore/modular_graph.json`|
|android|simple_gallery_pro|navigation_or_partial_graph|40|12|10|9|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_simple_gallery_pro/explore/modular_graph.json`|
|android|simple_sms_messenger|needs_exploration_or_blocked|0|1|0|0|0|application activation outcome unknown|``|
|android|tasks|needs_exploration_or_blocked|10|2|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_tasks/explore/modular_graph.json`|
|android|vlc|navigation_or_partial_graph|12|2|1|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/android_vlc/explore/modular_graph.json`|
|desktop|files|needs_exploration_or_blocked|4|2|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/desktop_files/explore/modular_graph.json`|
|desktop|GNU image|needs_exploration_or_blocked|4|2|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/desktop_gnu_image/explore/modular_graph.json`|
|desktop|LibreOffice calc|initialization_or_authorization_blocked|0|1|0|0|0|resume_startup_target_unconfirmed; preserve original document and modal state|``|
|desktop|libreoffice impress|initialization_or_authorization_blocked|3|2|0|0|0|startup_blocked: screenshot shows the pre-existing Calc Data Form covering Impress despite active-wi|`artifacts/coverage100_20260918_01/desktop_libreoffice_impress/explore/modular_graph.json`|
|desktop|LibreOffice writer|needs_exploration_or_blocked|5|1|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/desktop_libreoffice_writer/explore/modular_graph.json`|
|desktop|setting|navigation_or_partial_graph|21|5|2|2|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/desktop_setting/explore/modular_graph.json`|
|desktop|terminal|needs_exploration_or_blocked|4|2|0|0|0|report_correction_exhausted|`artifacts/coverage100_20260918_01/desktop_terminal/explore/modular_graph.json`|
|desktop|vlc|navigation_or_partial_graph|58|13|11|11|2|report_correction_exhausted|`artifacts/coverage100_20260918_01/desktop_vlc/explore/modular_graph.json`|
|desktop|vs_code|navigation_or_partial_graph|2|2|0|0|1|native complete; invalid blank startup, NOT accepted as completion|`artifacts/coverage100_20260918_01/desktop_vs_code/explore/modular_graph.json`|

## 采集资格

- 当前没有新增的完整业务采集 episode。覆盖批次结果中的 `complete_business_functions` 均未构成新的闭环验收。
- 历史 Android/桌面各有 1 条 4 步 Clock 分段计时 episode，来自此前有监督运行；仅作为格式与吞吐基线，不计入本轮无人值守产出。
- VS Code 空白启动、Impress 错误前景、pending/uncertain 或仅导航动作不进入可采集清单。

## 当前可继续

- Android：Markor、Joplin、Files、Clock 等已有局部 State/Region/Transition，可从保存账本继续补探；业务写入权限仍需单独确认。
- Desktop：VLC/Writer/Calc 等已有局部图；Impress 仍被错误前景阻断，不能作为图或采集起点。
- 初始化：当前 `adb devices` 无设备，系统盘无可用空间；本轮未启动新环境。
