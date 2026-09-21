"""Repeated unsuccessful task attempts enter the existing correction boundary."""
import json
from pathlib import Path


class RepeatedAttempt(ValueError):
    defer_task=True


def check(run, records, binding, proposal, frame=None):
    # Repeated input is only comparable on the same visible surface.
    if proposal.get('action') not in ('input_text','click','tap','double_click') or not frame:return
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
        same_action=(old.get('action')==proposal['action'] or {old.get('action'),proposal['action']}<= {'click','tap','double_click'})
        if same_action and (owner.get('region_ref'),owner.get('control_ref'),old.get('text'))==(binding['region_ref'],binding.get('control_ref'),proposal.get('text')):
            if same_surface(folder/'before.png',frame):
                if proposal['action']=='input_text' or same_surface(folder/'after.png',frame):repeated.append(attempt)
    if len(repeated)>=2:
        raise RepeatedAttempt('同一未完成任务在相同界面已重复尝试同一入口，未取得目标进展：'+', '.join(repeated)+
            '。换同一控件内的点击位置不构成新依据。禁止原样再试；请observe确认新界面的实际目标，改用有新依据的入口/参数，或defer暂挂。命令成功不等于任务有进展。')
