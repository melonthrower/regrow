"""Post-exploration goal candidates with individually traceable constraints."""
import json
import re
import hashlib
from pathlib import Path


def task_module():
    import importlib.util
    spec=importlib.util.spec_from_file_location('region_tasks',Path(__file__).with_name('region_tasks.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def catalog(region):
    return {task_name+' / '+name:fact for task_name,task in region.get('tasks',{}).items() if task['status']=='done'
            for name,fact in task.get('findings',{}).items()}


def signature(region):
    return hashlib.sha256(json.dumps(catalog(region),sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def review_current(region):
    return region.get('complex_task_review',{}).get('facts_digest')==signature(region)


def value_supported(domain,value):
    kind=domain['type']
    if kind=='enum':return value in domain['values']
    if kind=='text':return isinstance(value,str) and bool(value)
    if kind=='time':return isinstance(value,str) and bool(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value))
    if kind=='integer':
        return isinstance(value,int) and not isinstance(value,bool) and domain['min'] is not None and domain['max'] is not None and domain['min']<=value<=domain['max']
    return False


def register(region,reply,call):
    from copy import deepcopy
    if not task_module().coverage(region)['complete']:raise ValueError('Region exploration is not complete')
    facts=catalog(region);result={}
    for proposed in reply['tasks']:
        name=proposed['name']
        if not name or name in result or not proposed['constraints'] or not proposed['goal'].strip():raise ValueError('invalid complex goal')
        constraints=[];seen=set()
        for constraint in proposed['constraints']:
            key=constraint['fact'];fact=facts.get(key)
            if key in seen or not fact or not value_supported(fact['domain'],constraint['value']):
                raise ValueError('constraint lacks an explored parameter or violates its domain')
            seen.add(key)
            constraints.append({**deepcopy(constraint),'source':deepcopy(fact['source']),'supporting_sources':deepcopy(fact.get('sources',[fact['source']])),
                                'observed_conditions':list(fact.get('conditions',[]))})
        result[name]={'goal':proposed['goal'],'constraints':constraints,'status':'candidate',
                      'source_call':call,'verification':'Combination and final result have not been executed or verified'}
    region['complex_tasks']=result
    region['complex_task_review']={'source_call':call,'evidence':reply['evidence'],'status':'proposed','facts_digest':signature(region)}


def request(root,region,state):
    pr=Path(root)/'遍历prompt';text=(pr/'任务/复杂功能任务.prompt').read_text()
    schema=json.loads((pr/'输出格式/复杂功能任务.schema').read_text())
    user={'区块':region['name'],'已探索参数':{name:{k:v for k,v in fact.items() if k not in ('source','sources')} for name,fact in catalog(region).items()},
          '已探索功能':[{'任务':n,'目标':t['reason'],'结果':t.get('result_evidence','')} for n,t in region.get('tasks',{}).items() if t['status']=='done'],
          '要求':'只提出候选，不执行。每项具体约束引用一个参数事实；没有完整业务功能依据时返回空tasks并说明缺口。'}
    return {'stage':'complex_task_proposal','role':'complex_task_proposal','action_ready':False,
        'system_prompt':text,'user_prompt':json.dumps(user,ensure_ascii=False,indent=2),
        'dynamic_prompt':json.dumps(user,ensure_ascii=False,indent=2),'screenshots':[],'image_refs':[],'fixed_parts':[{'path':'任务/复杂功能任务.prompt','text':text}],
        'response_schema':schema,'source':{'region':region['id'],'observation':state['observation']['id'],'facts_digest':signature(region)}}


def commit(root,run,call):
    import jsonschema
    import importlib.util
    spec=importlib.util.spec_from_file_location('region_tasks',Path(__file__).with_name('region_tasks.py'))
    tasks=importlib.util.module_from_spec(spec);spec.loader.exec_module(tasks)
    helper,coverage=tasks.helper,tasks.coverage
    reg=helper('register_update');discovery=helper('discovery_step')
    q=reg.read(Path(run)/f'calls/{call}/request.json');reply=reg.read(Path(run)/f'calls/{call}/response.json')
    jsonschema.validate(reply,q['response_schema']);rid=q['source']['region']
    def mutate(records,state,snapshot,temp):
        if signature(records[rid])!=q['source']['facts_digest']:raise ValueError('parameter facts changed since request')
        if not coverage(records[rid])['complete']:raise ValueError('Region still has exploration obligations')
        register(records[rid],reply,call)
    return discovery.publish(run,'complex-tasks-'+call,mutate)
