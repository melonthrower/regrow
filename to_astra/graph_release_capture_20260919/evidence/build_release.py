import json
from pathlib import Path
from collections import Counter

root = Path('artifacts/coverage100_20260918_01')
out = Path('artifacts/graph_release_capture_20260919')
rows=[]
for result_path in sorted(root.glob('*/result.json')):
    d=json.loads(result_path.read_text())
    status=d.get('status',{}); nested=status.get('result',{}) if isinstance(status,dict) else {}
    stop=d.get('stop_reason') or status.get('reason') or nested.get('stop_reason') or ''
    app=d.get('app', result_path.parent.name)
    platform=status.get('platform', 'android' if result_path.parent.name.startswith('android_') else 'desktop')
    graph=d.get('graph','')
    verified=int(d.get('new_verified_direct_operations') or 0)
    transitions=int(d.get('new_transitions') or 0)
    actions=int(d.get('successful_actions') or 0)
    regions=int(d.get('region_complete') or 0)
    pending=d.get('pending') or status.get('pending') or ''
    if (not (actions or verified or transitions or regions) and ('startup' in str(stop) or 'permission' in str(stop) or 'foreground' in str(stop))): category='initialization_or_authorization_blocked'
    elif actions or verified or transitions or regions: category='navigation_or_partial_graph'
    else: category='needs_exploration_or_blocked'
    rows.append({'app':app,'platform':platform,'category':category,'http':d.get('http',status.get('http',0)),'gui':status.get('gui',0),'successful_actions':actions,'verified_operations':verified,'new_transitions':transitions,'region_complete':regions,'pending':pending,'stop_reason':stop,'graph':str(root / graph) if graph else ''})
index={'source_batch':str(root),'generated_from':'result.json only; historical frozen batch','rows':rows,'counts':dict(Counter(row['category'] for row in rows))}
(out/'GRAPH_INDEX.json').write_text(json.dumps(index,ensure_ascii=False,indent=2)+'\n')
md=['# Regrow 图集首版（2026-09-19）','',f'来源：`{root}` 的历史 coverage100 结果；本轮没有新模型请求、GUI动作或图增长。','', '分类依据：可信成功动作/转移/直属 Region 证据进入局部图；空白首帧、错误前景、仅启动和未确认结果不进入可采集清单。完整业务原子仍需单独证据。','', '|平台|应用|分类|HTTP|GUI|成功动作|新转移|直属完成|停止原因|图|','|---|---|---|---:|---:|---:|---:|---:|---|---|']
for row in rows:
    stop=str(row['stop_reason']).replace('|','/')[:100]
    md.append(f"|{row['platform']}|{row['app']}|{row['category']}|{row['http']}|{row['gui']}|{row['successful_actions']}|{row['new_transitions']}|{row['region_complete']}|{stop}|`{row['graph']}`|")
md += ['', '## 采集资格', '', '- 当前没有新增的完整业务采集 episode。覆盖批次结果中的 `complete_business_functions` 均未构成新的闭环验收。', '- 历史 Android/桌面各有 1 条 4 步 Clock 分段计时 episode，来自此前有监督运行；仅作为格式与吞吐基线，不计入本轮无人值守产出。', '- VS Code 空白启动、Impress 错误前景、pending/uncertain 或仅导航动作不进入可采集清单。', '', '## 当前可继续', '', '- Android：Markor、Joplin、Files、Clock 等已有局部 State/Region/Transition，可从保存账本继续补探；业务写入权限仍需单独确认。', '- Desktop：VLC/Writer/Calc 等已有局部图；Impress 仍被错误前景阻断，不能作为图或采集起点。', '- 初始化：当前 `adb devices` 无设备，系统盘无可用空间；本轮未启动新环境。']
(out/'GRAPH_RELEASE.md').write_text('\n'.join(md)+'\n')
