"""Render an exploration goal and recorded attempts, without prescribing a solution."""

def known_findings(records,state,task_region,name,task):
    candidates=[(task_region,name,task)]
    candidates.extend((rid,n,t) for rid in state.get('interactive_regions',[])
                      for n,t in records.get(rid,{}).get('tasks',{}).items()
                      if (rid,n)!=(task_region,name))
    lines=[];refs=[]
    for rid,n,t in candidates:
        for key,fact in t.get('findings',{}).items():
            import json
            detail={'说明':fact.get('description',''),'已见取值':fact.get('domain',{}),
                    '适用条件':fact.get('conditions',[])}
            lines.append(f"- {records[rid]['name']} / {n} / {key}："+json.dumps(detail,ensure_ascii=False))
            refs.append({'region':rid,'task':n,'finding':key})
    return lines,refs


def build(records,state,task_region,name,task):
    lines=['当前目标：'+name,'任务建立时的记录（历史，不代表当前状态）：'+task['reason']]
    owner=records[task_region]
    history=[a for a in owner.get('actions',{}).values() if a.get('control')==task.get('control') and a.get('delivery')=='executed_receipt_zero']
    if history:
        lines.append('同一入口已有动作记录（不因新任务名称而清空）：')
        lines.extend('- '+a.get('result',{}).get('description','未提供结果') for a in history[-3:])
    resolved=[item for item in task.get('blocker_history',[]) if item.get('resolved_by')]
    if resolved and not task.get('blocker'):
        lines.append('历史阻塞已在后续观察中解除；当前是否可操作仍以截图为准。')
    ref=state.get('last_action_result') or {}
    recent=records.get(ref.get('region'),{}).get('actions',{}).get(ref.get('action'))
    evidence={'task':{'region':task_region,'name':name},'recent_action':None,'resolved_blockers':resolved}
    if recent:
        source=records[ref['region']]
        target=source.get('controls',{}).get(recent.get('control'),{}).get('name',source['name'])
        delivery='已执行' if recent.get('delivery')=='executed_receipt_zero' else '投递未确认'
        result=recent.get('result',{}).get('description') or '尚无已登记的观察结果'
        lines+=['最近已登记的尝试：',f"- {delivery} {recent.get('operation','动作')}「{target}」；观察：{result}"]
        evidence['recent_action']=dict(ref)
    else:lines.append('最近已登记的尝试：未提供关联的最近动作记录。')
    if task.get('result_evidence'):lines.append('原任务已有判断：'+task['result_evidence'])
    facts,evidence['known_findings']=known_findings(records,state,task_region,name,task)
    if facts:
        lines+=['已登记的相关属性（历史观察，不代表完整范围；用于判断还有什么新信息需要探索）：',*facts]
    lines.append('尚未完成：'+name if task.get('status')=='pending' else '任务登记状态：'+task.get('status','未提供'))
    if task_region not in state.get('interactive_regions',[]) and task.get('attempts'):
        lines.append('任务仍归原区块记录，但不要求返回原区块。依据已有结果从当前截图继续核验；不要为再次操作原入口而自动返回。')
    lines.append('请根据当前截图选择下一步动作。可以先进行必要的准备操作；每轮只执行一步，再依据结果继续。')
    return '\n'.join(lines),evidence
