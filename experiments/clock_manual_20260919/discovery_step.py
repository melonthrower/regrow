"""First-stage observation and registration, also used after recovery.

No action effects or graph edges are created by this stage. Image persistence and
Region/control materialization are shared with ordinary action updates.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import jsonschema


def registration():
    import importlib.util
    spec=importlib.util.spec_from_file_location('discovery_registration',Path(__file__).with_name('register_update.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def schema(root):
    props={}
    for key,index in [('regions','region_index'),('controls','control_index')]:
        fields={index:{'type':'integer','minimum':0},'identity':{'type':'string','enum':['same','new','uncertain']},
                'previous_name':{'type':['string','null']},'identity_evidence':{'type':'string'}}
        props[key]={'type':'array','items':{'type':'object','properties':fields,'required':list(fields),'additionalProperties':False}}
    return {'type':'object','properties':props,'required':list(props),'additionalProperties':False}


def _build_review_request(root, records, working_name, screenshot):
    pr=Path(root)/'遍历prompt'
    parts=[{'path':p,'text':(pr/p).read_text()} for p in ('通用/证据边界.prompt','身份比较/区块与控件复认.prompt')]
    images=[screenshot];history=[]
    for r in records.values():
        item={'名称':r['name'],'描述':r['description'],'控件':[]}
        appearances=[v for v in r['observations'] if v.get('image')]
        if appearances:
            images.append(appearances[-1]['image']);item['代表图']=f'历史参考图{len(images)}'
        for c in r['controls'].values():
            v=c['observations'][-1]
            item['控件'].append({'名称':c['name'],'图标':v.get('icon_description','')})
            if not appearances and v.get('image'):
                images.append(v['image']);item['控件'][-1]['代表图']=f'历史参考图{len(images)}'
        history.append(item)
    dynamic={'本轮任务':'复核已发现区块与召回候选的身份；不重新划分、不选择动作。',
             '待继续探索区块':working_name,'当前截图':'图1；仅此图表示当前观察。',
             '已知区块':history,'历史图说明':'图2及以后只作身份参考，不证明当前可见或可交互。'}
    return {'role':'observation','stage':'discovery','system_prompt':'\n\n'.join(p['text'] for p in parts),
            'user_prompt':json.dumps(dynamic,ensure_ascii=False,indent=2),'screenshots':images,
            'response_schema':schema(root),'fixed_parts':parts}


def build_request(root, records, working_name, screenshot):
    """Observe first; never expose the whole historical library to the model."""
    pr=Path(root)/'遍历prompt';stage=json.loads((pr/'流程/01_发现.json').read_text())
    parts=[{'path':p,'text':(pr/p).read_text()} for p in stage['parts']]
    return {'role':'observation','stage':'discovery','system_prompt':'\n\n'.join(p['text'] for p in parts),
            'user_prompt':json.dumps({'本轮任务':'仅发现当前截图的可交互区块和控件；随后由框架召回历史候选。','待继续探索区块':working_name},ensure_ascii=False),
            'screenshots':[screenshot],'response_schema':json.loads((pr/stage['schema']).read_text()),'fixed_parts':parts}


def build_identity_request(root, run, observation_call):
    reg=registration();run=Path(run).resolve();prior,records,state=load(run)
    observed=reg.read(run/'calls'/observation_call/'response.json')
    initial=reg.read(run/'calls'/observation_call/'request.json')
    if initial['stage']!='discovery':raise ValueError('expected current discovery observation')
    jsonschema.validate(observed,initial['response_schema'])
    if (run/initial['screenshots'][0]).resolve()!=(run/state['pending_frame']).resolve():raise ValueError('observation frame changed')
    import importlib.util
    spec=importlib.util.spec_from_file_location('region_recall',Path(__file__).with_name('region_recall.py'))
    recall=importlib.util.module_from_spec(spec);spec.loader.exec_module(recall)
    working=state['working_region'];neighbors={working}
    for rid,r in records.items():
        for edge in r['transitions']:
            if rid==working:neighbors.add(edge['target_region'])
            if edge['target_region']==working:neighbors.add(rid)
    candidates=recall.shortlist(records,observed,neighbors)
    def has_visual(rid):
        r=records[rid]
        visuals=r['observations']+[v for c in r['controls'].values() for v in c['observations']]
        return any(v.get('image') and (prior/'regions'/rid/v['image']).is_file() for v in visuals)
    candidates={i:[rid for rid in ids if has_visual(rid)] for i,ids in candidates.items()}
    selected={rid:deepcopy(records[rid]) for ids in candidates.values() for rid in ids}
    # Human names are local handles; keep an exact per-request mapping in the backend.
    name_map={};control_map={}
    for index,(rid,r) in enumerate(selected.items(),1):
        original=r['name'];display=original
        if sum(x['name']==original for x in selected.values())>1:display=f'{original}（候选{index}）'
        r['name']=display;name_map[display]=rid
        control_map[display]={}
        for ci,(cid,c) in enumerate(r['controls'].items(),1):
            label=c['name']
            if sum(x['name']==label for x in records[rid]['controls'].values())>1:label=f'{label}（候选{ci}）'
            c['name']=label;control_map[display][label]=cid
        for v in r['observations']+[v for c in r['controls'].values() for v in c['observations']]:
            if v.get('image'):v['image']=str((prior/'regions'/rid/v['image']).resolve())
    q=_build_review_request(root,selected,records[working]['name'],initial['screenshots'][0])
    q['stage']='discovery_identity'
    dynamic=json.loads(q['user_prompt']);dynamic['本轮已发现']=observed
    dynamic['逐区候选']=[{'当前区块':observed['regions'][i]['name'],'历史候选':[selected[r]['name'] for r in ids]} for i,ids in candidates.items()]
    dynamic['复核约束']='只返回身份判断；region_index和control_index分别引用本轮已发现数组的0起始行号，每行恰好一次，不重写观察内容。候选是召回结果，不表示相同。没有合适候选可以为new；证据不足为uncertain。'
    q['user_prompt']=json.dumps(dynamic,ensure_ascii=False,indent=2)
    q['identity_context']={'observation_call':observation_call,'candidates':candidates,'region_names':name_map,'control_names':control_map}
    return q


def validate_review(request, reply, records, observed):
    """Names are only round-local selectors; never resolve against the whole library."""
    ctx=request['identity_context']
    if len(reply['regions'])!=len(observed['regions']) or len(reply['controls'])!=len(observed['controls']):raise ValueError('identity review changed discovery inventory')
    result=deepcopy(observed)
    for key,index in [('regions','region_index'),('controls','control_index')]:
        if sorted(item[index] for item in reply[key])!=list(range(len(observed[key]))):raise ValueError('identity review omitted or duplicated rows')
        for item in reply[key]:
            result[key][item[index]].update({k:v for k,v in item.items() if k!=index})
    for i,r in enumerate(result['regions']):
        if r['identity']=='same':
            rid=ctx['region_names'].get(r['previous_name'])
            allowed=ctx['candidates'].get(str(i),ctx['candidates'].get(i,[]))
            if rid not in allowed:raise ValueError('identity outside shortlisted candidates')
            r['previous_name']=records[rid]['name'];r['_matched_id']=rid
    for c in result['controls']:
        if c['identity']=='same':
            rid=result['regions'][c['region_index']].get('_matched_id')
            owner=next((n for n,r in ctx['region_names'].items() if r==rid),None)
            cid=ctx['control_names'].get(owner,{}).get(c['previous_name'])
            if not rid or cid not in records[rid]['controls']:raise ValueError('unknown control in candidate Region')
            c['previous_name']=records[rid]['controls'][cid]['name'];c['_matched_id']=cid

    return result


def validate_identity(reply):
    for item in reply['regions']+reply['controls']:
        if item['identity']=='uncertain' or (item['identity']=='same')!=bool(item['previous_name']):
            raise ValueError('unresolved or inconsistent identity; discovery must be reviewed')


def load(run):
    reg=registration();run=Path(run);snapshot=run/reg.read(run/'knowledge_current.json')['snapshot']
    records={p.parent.name:reg.read(p) for p in (snapshot/'regions').glob('*/region.json')}
    return snapshot,records,reg.read(snapshot/'runtime_state.json')


def request_from_run(root, run):
    snapshot,records,state=load(run)
    if state.get('next_action_mode')!='discover':raise ValueError('not awaiting discovery')
    return build_request(root,records,records[state['working_region']]['name'],str(Path(run).resolve()/state['pending_frame']))


def publish(run, tag, mutate):
    """Atomic read-modify-publish; old evidence and snapshots remain immutable."""
    reg=registration();run=Path(run).resolve();prior,records,state=load(run)
    digest=hashlib.sha256((str(prior)+tag).encode()).hexdigest()
    relative=f'knowledge_snapshots/{tag}-{digest[:12]}';snapshot=run/relative
    if snapshot.exists():raise ValueError('checkpoint already exists; do not replay publication')
    records={rid:reg.rebase(r,prior/'regions'/rid,snapshot/'regions'/rid) for rid,r in records.items()}
    temp=Path(tempfile.mkdtemp(prefix='.pending-',dir=snapshot.parent))
    try:
        mutate(records,state,snapshot,temp)
        state.update(update_digest=digest,update_status='committed')
        for rid,r in records.items():reg.write_json(temp/'regions'/rid/'region.json',r)
        reg.write_json(temp/'runtime_state.json',state)
        # Preserve old audit references without creating new recovery knowledge.
        if (prior/'recovery.json').exists():reg.write_json(temp/'recovery.json',reg.rebase(reg.read(prior/'recovery.json'),prior,snapshot))
        reg.write_json(temp/'source.json',{'record_format':'region_image_knowledge','parent_snapshot':str(prior.relative_to(run)),'digest':digest,'stage':tag})
        os.replace(temp,snapshot)
        pointer={'snapshot':relative,'sha256':digest};reg.write_json(run/'knowledge_current.pending.json',pointer)
        os.replace(run/'knowledge_current.pending.json',run/'knowledge_current.json');return pointer
    except BaseException:
        if temp.exists():shutil.rmtree(temp)
        raise


def await_discovery(run, frame, evidence):
    """Recovery exit: retain work, invalidate old location; register no Regions."""
    if not (Path(run)/frame).is_file():raise ValueError('missing recovery frame')
    def mutate(records,state,snapshot,temp):
        state.update(next_action_mode='discover',phase='awaiting_discovery',interactive_regions=[],
                     observation=None,pending_frame=frame,discovery_trigger=evidence,
                     reason='recovery_finished_discovery_required',handoff_summary='已回到目标应用；当前区块身份待发现步确认。')
    return publish(run,'await-discovery-'+evidence,mutate)


def commit(root, run, call_ref):
    reg=registration();run=Path(run).resolve();call=run/'calls'/call_ref
    request=reg.read(call/'request.json');reply=reg.read(call/'response.json')
    if request['stage']!='discovery_identity':raise ValueError('identity review required before registration')
    jsonschema.validate(reply,schema(root));validate_identity(reply)
    _,records,current=load(run)
    observed=reg.read(run/'calls'/request['identity_context']['observation_call']/'response.json')
    reply=validate_review(request,reply,records,observed)
    if current.get('next_action_mode')!='discover':raise ValueError('not awaiting discovery')
    frame=current['pending_frame']
    if (run/request['screenshots'][0]).resolve()!=(run/frame).resolve():raise ValueError('discovery screenshot differs from pending observation')
    def mutate(records,state,snapshot,temp):
        obs='discovery:'+call_ref
        refs=reg.materialize_regions(records,reply,call_ref,obs)
        reg.save_region_images(records,refs,reply,call_ref,run,frame,snapshot,temp)
        state.update(source_call=call_ref,update_status='committed',interactive_regions=refs,
            next_action_mode='explore' if refs else 'review_result',phase='ready_for_next_action' if refs else 'review_result',
            observation={'id':obs,'image':frame,'control_refs':[cid for rid in refs for cid,c in records[rid]['controls'].items() if c['observations'][-1]['evidence'].get('source_call')==call_ref],
                         'foreground':reply['foreground'],'uncertainties':reply['uncertainties']})
        state.update(reason='discovery_complete' if refs else 'empty_inventory',handoff_summary=reply['foreground']['description'])
        state.pop('pending_frame',None)
    return publish(run,'discovery-'+call_ref,mutate)
