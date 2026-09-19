import json
from pathlib import Path

roots={
 'android':'artifacts/traversal_goal_20260909/android_sft_verified',
 'desktop':'artifacts/traversal_goal_20260909/desktop_sft_verified',
}
rows=[]
for platform,root in roots.items():
    root=Path(root); stats=json.loads((root/'stats.json').read_text()); audit=json.loads((root/'audit.json').read_text())
    records=[json.loads(line) for line in (root/'train.jsonl').read_text().splitlines() if line.strip()]
    valid=all(set(r)=={'messages','images'} and r['messages'] and r['images'] for r in records)
    rows.append({'platform':platform,'episodes':stats.get('episodes',0),'steps_kept':stats.get('steps_kept',0),'audit_samples':audit.get('samples'),'actual_primitives_exact':audit.get('actual_primitives_exact'),'format_records_checked':len(records),'format_shape_valid':valid,'training_run':audit.get('training_run',False),'provenance':'historical supervised Clock run; not this revision'})
Path('artifacts/graph_release_capture_20260919/CAPTURE_BASELINE.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2)+'\n')
md=['# 采集闭环与吞吐基线（2026-09-19）','', '本轮未启动新桌面或移动环境，因此没有新增 episode、没有新的端到端耗时或合格率。以下是已有历史证据的只读核对，不计入本轮无人值守产出。','', '|平台|历史完整 episode|保留步骤|实际 primitive 精确|格式记录核对|训练运行|边界|','|---|---:|---:|---|---:|---|---|']
for r in rows: md.append(f"|{r['platform']}|{r['episodes']}|{r['steps_kept']}|{r['actual_primitives_exact']}|{r['format_records_checked']}|{r['training_run']}|历史有监督 Clock 分段计时|")
md += ['', '## 产能', '', '- 当前有效尝试数：0；合格 episode：0；实测平均耗时、合格率和每小时产量：未获得。', '- 目标参考为桌面 41.7、移动 83.3 条/小时（48 小时窗口），不能用历史 1 条/平台推算。', '- 当前阻塞：`adb devices` 无设备；系统盘 0 可用；已有桌面容器/旧现场归属与新鲜度未完成确认；保存指令的 source ledger 路径为历史 Windows 反斜杠且源文件当前不存在。', '', '## 格式核对', '', '- 历史 train JSONL 每条包含 `messages` 和 `images`，本地结构核对通过；审计记录 before image 可解码、实际 primitive 精确。', '- 这证明写出格式可读，不证明当前图引导采集闭环已重新运行。']
Path('artifacts/graph_release_capture_20260919/CAPTURE_BASELINE.md').write_text('\n'.join(md)+'\n')
