"""Region-owned task proposals, deterministic coverage and ordinary return work.

Adapts original canonical-operation/handling semantics without importing Page/State.
"""
import json
from pathlib import Path


def helper(name):
    import importlib.util
    spec=importlib.util.spec_from_file_location(name,Path(__file__).with_name(name+'.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def proposal_schema():
    return json.loads((Path(__file__).parent/'遍历prompt/输出格式/区块探索任务.schema').read_text())


def coverage(region):
    plan=region.get('task_inventory')
    tasks=region.get('tasks',{})
    missing=set(region['controls'])-set((plan or {}).get('controls',[]))
    complete=bool(plan and plan['inventory']=='complete' and not missing)
    pending=[];blocked=[];done=[];recorded=[]
    for name,t in tasks.items():
        if t['handling']=='record':recorded.append(name);continue
        canonical=tasks.get(t['equivalent_to']) if t['handling']=='equivalent' else t
        status=canonical.get('status') if canonical else 'pending'
        if status=='done':done.append(name)
        elif status=='blocked':blocked.append(name)
        else:pending.append(name)
    return {'inventory_complete':complete,'complete':complete and not pending and not blocked,
            'pending':pending,'blocked':blocked,'done':done,'record_only':recorded}


def plan_request(root,records,state,rid):
    region=records[rid];p=Path(root)/'遍历prompt/任务/区块探索任务.prompt'
    dynamic={'区块':region['name'],'描述':region['description'],
        '控件':[{'name':c['name'],'已登记动作':[region['actions'][a]['result'] for a in c['action_refs']]} for c in region['controls'].values()],
        '已有任务':region.get('tasks',{}),
        '说明':'逐个覆盖已登记控件；截图中还有未登记入口或未检查内容时，inventory不能为complete。空任务不自动表示清点完成。'}
    # Backend control IDs are absent from the model's task catalog.
    dynamic['已有任务']=[{'name':n,'control':region['controls'][t['control']]['name'],
                         'handling':t['handling'],'status':t['status'],'reason':t['reason']}
                        for n,t in region.get('tasks',{}).items()]
    return {'stage':'task_proposal','role':'task_proposal','action_ready':False,
        'system_prompt':p.read_text(),'user_prompt':json.dumps(dynamic,ensure_ascii=False,indent=2),
        'dynamic_prompt':json.dumps(dynamic,ensure_ascii=False,indent=2),
        'screenshots':[state['observation']['image']],'image_refs':[state['observation']['image']],
        'response_schema':proposal_schema(),'fixed_parts':[{'path':'任务/区块探索任务.prompt','text':p.read_text()}],
        'source':{'region':rid,'observation':state['observation']['id']}}


def apply_plan(region,reply,call):
    import jsonschema
    jsonschema.validate(reply,proposal_schema())
    if not reply['evidence'].strip():raise ValueError('inventory needs evidence')
    old=region.get('tasks',{});tasks=dict(old);seen=set();covered=set()
    for row in reply['operations']:
        names=[cid for cid,c in region['controls'].items() if c['name']==row['control']]
        if len(names)!=1:
            if reply['inventory']!='complete' and not names:continue
            raise ValueError('task owner ambiguous or missing')
        name=row['name'].strip();cid=names[0]
        if not name or name in seen or not row['reason'].strip():raise ValueError('task name/reason missing or repeated')
        seen.add(name);covered.add(cid)
        t={**row,'control':cid,'status':'pending','source_call':call,'attempts':[]}
        if row['handling']=='record':t['status']='record_only'
        if row['handling']=='defer':t['status']='blocked'
        if name in old:
            prior=old[name]
            if any(prior[k]!=t[k] for k in ('control','action','handling','equivalent_to')):
                raise ValueError('cannot erase or reclassify existing task')
            t=prior
        tasks[name]=t
    for name,t in tasks.items():
        if t['handling']=='equivalent':
            canonical=tasks.get(t['equivalent_to'])
            if not canonical or canonical['handling']!='explore' or canonical['action']!=t['action'] or name==t['equivalent_to']:
                raise ValueError('equivalence must name a direct same-action exploration task')
        elif t['equivalent_to']:raise ValueError('unexpected equivalence')
    if reply['inventory']=='complete' and covered!=set(region['controls']):
        raise ValueError('complete inventory omitted registered controls')
    region['tasks']=tasks
    for cid,control in region['controls'].items():
        control['task_refs']=[n for n,t in tasks.items() if t['control']==cid]
    region['task_inventory']={'inventory':reply['inventory'],'evidence':reply['evidence'],
                              'controls':sorted(covered),'source_call':call}


def commit_plan(root,run,call):
    reg=helper('register_update');discovery=helper('discovery_step')
    q=reg.read(Path(run)/f'calls/{call}/request.json');reply=reg.read(Path(run)/f'calls/{call}/response.json')
    rid=q['source']['region']
    def mutate(records,state,snapshot,temp):
        if state['observation']['id']!=q['source']['observation'] or rid not in state['interactive_regions']:
            raise ValueError('task inventory belongs to an old observation')
        apply_plan(records[rid],reply,call)
        if reply['inventory']!='complete':
            state.update(next_action_mode='discover',phase='awaiting_discovery',interactive_regions=[],observation=None,
                pending_frame=q['screenshots'][0],discovery_mode='relocate',reason='task_inventory_incomplete')
            state.pop('inspection_region',None);state.pop('required_control',None)
    return discovery.publish(run,'task-plan-'+call,mutate)


def attach(root,records,state,working,base):
    """Choose currently observed work before route restoration; never infer back edges."""
    if state.get('next_action_mode')!='explore':return base
    refs=state['interactive_regions']
    rid=working if working in refs else (refs[0] if len(refs)==1 else None)
    if rid is None:return base
    region=records[rid];progress=coverage(region)
    if working not in refs and base.get('action_ready') and (not region.get('task_inventory') or progress['complete']):return base
    if not region.get('task_inventory') or not progress['inventory_complete']:
        q=plan_request(root,records,state,rid)
        q['progress']=base.get('progress',{})
        return q
    flow=helper('stepwise_flow')
    q=flow._assemble_local_context(root,records,state,rid)
    q['source']['working_region']=working
    if progress['pending']:
        visible=set(state['observation']['control_refs'])
        names=[n for n in progress['pending'] if region['tasks'][n]['handling'] in ('explore','equivalent')
               and region['tasks'][n]['control'] in visible]
        if not names:
            q.update(action_ready=False,stage='task_blocked');return q
        name=names[0];task=region['tasks'][name];cid=task['control']
        if task['handling']=='equivalent':name=task['equivalent_to'];task=region['tasks'][name]
        q['backend_candidates']=[c for c in q['backend_candidates'] if c['id']==cid]
        q['source']['task_name']=name
        text=f"本轮任务：{name}\n区块：{region['name']}\n入口：{region['controls'][cid]['name']}\n目的：{task['reason']}"
        text+='\n\n'+render(region)
    elif progress['complete'] and rid!=working:
        # No-change/uncertain back is not an invitation to blindly retry it.
        previous=[a for a in region['actions'].values() if a.get('operation')=='back']
        if previous and (not previous[-1].get('interactive_regions') or rid in previous[-1]['interactive_regions']):
            q.update(action_ready=False,stage='return_blocked');return q
        q['source']['return_to']=working;q['allow_back']=True
        text=f"本轮任务：退出「{region['name']}」，继续「{records[working]['name']}」的探索。\n本区块已清点，探索任务全部完成。可选择可见退出入口；没有明确退出控件时可尝试系统返回。返回后的实际落点需更新确认。"
    else:
        q.update(action_ready=False,stage='region_complete' if progress['complete'] else 'task_blocked');return q
    q['user_prompt']=q['dynamic_prompt']=text
    q['task_progress']=progress
    return q


def render(region):
    lines=[region['name']+'：探索任务']
    c=coverage(region)
    for name in region.get('tasks',{}):
        status='已完成' if name in c['done'] else '仅记录' if name in c['record_only'] else '受阻' if name in c['blocked'] else '待完成'
        lines.append(f'- {name}：{status}')
    return '\n'.join(lines)


def settle_task(owner,binding,reply,attempt):
    name=binding.get('task_name')
    if not name:return
    task=owner['tasks'][name];assessment=reply.get('task_result')
    if not assessment or assessment['name']!=name or not assessment['evidence'].strip():
        raise ValueError('missing actual task outcome')
    if assessment['status']=='done' and reply['action_result']['exception']!='none':
        raise ValueError('exception cannot verify task completion')
    task.update(status=assessment['status'],result_evidence=assessment['evidence'])
    if attempt not in task['attempts']:task['attempts'].append(attempt)
