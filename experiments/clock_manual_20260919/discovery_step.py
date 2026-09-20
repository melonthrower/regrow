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
    value=json.loads((Path(root)/'遍历prompt/输出格式/首屏观察.schema').read_text())
    for key in ('regions','controls'):
        item=value['properties'][key]['items']
        item['properties'].update(previous_name={'type':['string','null']},
            identity={'type':'string','enum':['same','new','uncertain']},identity_evidence={'type':'string'})
        item['required']+=['previous_name','identity','identity_evidence']
    return value


def build_request(root, records, working_name, screenshot):
    pr=Path(root)/'遍历prompt';stage=json.loads((pr/'流程/01_发现.json').read_text())
    parts=[{'path':p,'text':(pr/p).read_text()} for p in stage['parts']]
    parts.append({'path':'身份比较/区块与控件复认.prompt','text':(pr/'身份比较/区块与控件复认.prompt').read_text()})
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
    dynamic={'本轮任务':'发现当前可交互区块，和已有记录比较身份；只观察，不选择动作。',
             '待继续探索区块':working_name,'当前截图':'图1；仅此图表示当前观察。',
             '已知区块':history,'历史图说明':'图2及以后只作身份参考，不证明当前可见或可交互。'}
    return {'role':'observation','stage':'discovery','system_prompt':'\n\n'.join(p['text'] for p in parts),
            'user_prompt':json.dumps(dynamic,ensure_ascii=False,indent=2),'screenshots':images,
            'response_schema':schema(root),'fixed_parts':parts}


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
    for rid,r in records.items():
        for v in r['observations']+[v for c in r['controls'].values() for v in c['observations']]:
            if v.get('image'):v['image']=str((snapshot/'regions'/rid/v['image']).resolve())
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
    if request['stage']!='discovery':raise ValueError('not a discovery reply')
    jsonschema.validate(reply,schema(root));validate_identity(reply)
    _,_,current=load(run)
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
