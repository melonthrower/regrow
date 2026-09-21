"""Share one observed action across explicitly verified local single-action tasks."""


def candidates(region,control,operation,current_task):
    if not control or operation not in ('click','tap'):return []
    return [{'name':name,'reason':t.get('reason','')} for name,t in region.get('tasks',{}).items()
            if name!=current_task and t.get('control')==control and t.get('handling')=='explore'
            and t.get('status')=='pending' and t.get('task_type')=='single_action'
            and t.get('action') in ('click','tap')]


def apply(region,binding,reply,attempt,call,allowed):
    items=reply.get('related_task_results',[])
    if items and reply['action_result']['exception']!='none':raise ValueError('异常结果不能完成关联任务')
    seen=set()
    for item in items:
        name=item['name'];task=region.get('tasks',{}).get(name,{})
        if (name not in allowed or name in seen or not item['evidence'].strip()
                or task.get('control')!=binding.get('control_ref') or task.get('handling')!='explore'
                or task.get('task_type')!='single_action' or task.get('action') not in ('click','tap')):
            raise ValueError('关联任务必须来自本次实际控件的候选清单，并有明确观察证据')
        seen.add(name)
    for item in items:
        task=region['tasks'][item['name']]
        task.update(status='done',result_evidence=item['evidence'],completion_basis={
            'rule':'same_action_observed_goal','attempt':attempt,'source_call':call})
        task['attempts']=list(dict.fromkeys(task.get('attempts',[])+[attempt]))
