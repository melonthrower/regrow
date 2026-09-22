"""Read-only history: select related evidence, project provenance, render it.
No visibility inference, task mutation or navigation scheduling belongs here.
"""
import json
import importlib.util
from pathlib import Path

def sibling(name):
    spec=importlib.util.spec_from_file_location(name,Path(__file__).with_name(name+'.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def attempts(task, records):
    attempts = list(dict.fromkeys(task.get('attempts', [])))
    outcome = task.get('result_evidence')
    if task.get('status') == 'done':
        destinations=task.get('completion_basis',{}).get('destination_regions',[])
        if destinations:
            return ['历史结果：该入口当时打开'+ '、'.join('「'+records[r]['name']+'」' for r in destinations if r in records)+'。']
        return ['历史结算（当时的判断，不是本轮指令）：'+(outcome or '任务已登记完成，未提供结果说明')]
    if not attempts:
        return ['当前图中尚未执行此任务的动作']
    lines = []
    for ref in attempts:
        matches = [(r, r['actions'][ref]) for r in records.values() if ref in r.get('actions', {})]
        if len(matches) != 1:
            lines.append('已关联一次尝试，但动作记录缺失或不唯一，不能确认执行情况')
            continue
        region, action = matches[0]
        target = region.get('controls', {}).get(action.get('control'), {}).get('name', region.get('name', ''))
        delivery = '已执行' if action.get('delivery') == 'executed_receipt_zero' else '执行情况未确认'
        result = action.get('result', {}).get('description') or '尚无已登记的观察结果'
        if action.get('text_delivered') is False:result='文字尚未发送；'+result
        lines.append(f"{delivery} {action.get('operation') or '动作类型未登记'}「{target}」；观察：{result}")
    if outcome:
        lines.append('任务判断：' + outcome)
    return lines


def findings(records,state,task_region,name,task):
    candidates=[(task_region,name,task)]
    if task.get('control'):
        candidates.extend((task_region,n,t) for n,t in records[task_region].get('tasks',{}).items()
                          if n!=name and t.get('control')==task['control'])
    lines=[];refs=[]
    for rid,n,t in candidates:
        for key,fact in t.get('findings',{}).items():
            import json
            detail={'说明':fact.get('description',''),'已见取值':fact.get('domain',{}),
                    '适用条件':fact.get('conditions',[])}
            lines.append(f"- {records[rid]['name']} / {n} / {key}："+json.dumps(detail,ensure_ascii=False))
            refs.append({'region':rid,'task':n,'finding':key})
    return lines,refs



def identity_candidates(records,state,binding,visual_hits):
    """Disclose local identity context; backend matching still sees all records."""
    anchors={binding.get('region_ref'),binding.get('working_region'),binding.get('task_region'),
             *state.get('interactive_regions',[]),*state.get('region_path',[])[-1:]}
    selected=set(anchors)
    for rid in anchors:
        for action in records.get(rid,{}).get('actions',{}).values():
            if rid!=binding.get('region_ref') or action.get('control')!=binding.get('control_ref'):continue
            selected.update(action.get('interactive_regions',[]))
    names={h['name'] for h in visual_hits}
    def reasons(rid,r):
        why=[]
        if rid==binding.get('region_ref'):why.append('动作前来源')
        if rid in (binding.get('working_region'),binding.get('task_region')):why.append('未完成工作所属区块')
        if rid in state.get('interactive_regions',[]):why.append('动作前观察中的区块')
        if r['name'] in names:why.append('截图外观匹配候选（不等于前景）')
        return why or ['相关历史去向或返回路径']
    return [{'name':r['name'],'description':r['description'],'提供原因':reasons(rid,r),'当前状态':'未由这份历史记录确认',
             'controls':[{'name':c['name']} for c in r['controls'].values()]}
            for rid,r in records.items() if rid in selected or r['name'] in names]



def disclose(region,control,records):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('shared_controls',Path(__file__).with_name('shared_controls.py'))
    shared=importlib.util.module_from_spec(spec);spec.loader.exec_module(shared)
    hits=sibling('entry_evidence').known_entries(region,control,'click')
    return [{'已观察结果':h['description'],'已知目的区块':records.get(h['destination_region'],{}).get('name',h['destination_region']),
             '用途':'此入口无需重新验证；如需进入目的区块，应作为已知导航。'} for h in hits[-2:]]+shared.disclose(records,region['id'],control)


def related(region,control,records):
    """Recall same-name entry evidence for interpretation, never transfer status."""
    name=region['controls'][control]['name'].strip().casefold()
    if not name:return []
    rows=[]
    for other in records.values():
        if other.get('id')==region['id']:continue
        for cid,c in other.get('controls',{}).items():
            if c['name'].strip().casefold()!=name:continue
            for hit in sibling('entry_evidence').known_entries(other,cid,'click'):
                row={'来源区块':other['name'],'来源区块描述':other.get('description',''),
                     '入口':c['name'],'已观察结果':hit['description'],
                     '已知目的区块':records.get(hit['destination_region'],{}).get('name',hit['destination_region']),
                     '适用性':'同名召回，不是同一控件的证明；结合当前截图和用途判断，不转移执行记录。'}
                if row not in rows:rows.append(row)
    return rows


def task_goal(task):
    """Project the recorded goal and prior judgment; never infer completion."""
    result={'type':task.get('task_type'),'reason':task['reason'],'已有参数发现':task.get('findings',{})}
    if task.get('result_evidence'):result['原任务已有判断']=task['result_evidence']
    return result


def action_context(records,state,task_region,name,task):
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
    facts,evidence['known_findings']=findings(records,state,task_region,name,task)
    if facts:
        lines+=['已登记的相关属性（历史观察，不代表完整范围；用于判断还有什么新信息需要探索）：',*facts]
    lines.append('尚未完成：'+name if task.get('status')=='pending' else '任务登记状态：'+task.get('status','未提供'))
    if task_region not in state.get('interactive_regions',[]) and task.get('attempts'):
        lines.append('任务仍归原区块记录，但不要求返回原区块。依据已有结果从当前截图继续核验；不要为再次操作原入口而自动返回。')
    lines.append('请根据当前截图选择下一步动作。可以先进行必要的准备操作；每轮只执行一步，再依据结果继续。')
    return '\n'.join(lines),evidence
