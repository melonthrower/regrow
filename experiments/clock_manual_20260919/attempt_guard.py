"""Repeated unsuccessful task attempts enter the existing correction boundary."""
import json
from pathlib import Path


def check(run, records, binding, proposal, frame=None):
    # Repeated input is only comparable on the same visible surface.
    if proposal.get('action')!='input_text' or not frame:return
    from visual_backtrack import same_surface
    rid=binding.get('task_region',binding['region_ref']);name=binding.get('task_name')
    task=records.get(rid,{}).get('tasks',{}).get(name)
    if not task or task.get('status')!='pending':return
    repeated=[]
    for attempt in task.get('attempts',[]):
        folder=Path(run)/'action_attempts'/attempt
        try:
            old=json.loads((folder/'proposal.json').read_text());owner=json.loads((folder/'binding.json').read_text())
        except (OSError,ValueError):continue
        if (owner.get('region_ref'),owner.get('control_ref'),old.get('action'),old.get('text'))==(binding['region_ref'],binding.get('control_ref'),proposal['action'],proposal.get('text')):
            if same_surface(folder/'before.png',frame):repeated.append(attempt)
    if len(repeated)>=2:
        raise ValueError('同一未完成任务已重复执行相同入口和参数而未完成：'+', '.join(repeated)+
            '。禁止原样再试；请observe确认新界面的实际目标，改用有新依据的入口/参数，或defer暂挂。命令成功不等于任务有进展。')
