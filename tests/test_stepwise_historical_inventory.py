from copy import deepcopy
from tests.test_stepwise_region_tasks import tasks, ROOT, fixture
from tests.test_recovery_discovery import mod


def test_parameter_continuation_still_inventories_new_region():
    flow,records,state=fixture();m=tasks()
    state['interactive_regions']=['middle'];state['active_task']={'region':'menu','name':'配置'}
    records['menu']['tasks']={'配置':{'status':'pending','task_type':'parameter','control':'open','handling':'explore','action':'click','reason':'test'}}
    q=m.attach(ROOT,records,state,'menu',flow.assemble_context(ROOT,records,state,'menu'))
    assert q['stage']=='task_proposal'
    assert q['source']['region']=='middle'


def test_historical_plan_uses_saved_frame_and_does_not_change_current(tmp_path):
    m=mod('historical_inventory');_,records,state=fixture();rid='menu'
    frame=tmp_path/'frame.png';frame.write_bytes(b'image')
    records[rid]['observations']=[{'source_image':str(frame),'controls_complete':True,'evidence':{'observation':'old'}}]
    records[rid]['actions']['prior']={'result':{'description':'closed'}}
    state['working_region']=rid;state['interactive_regions']=['middle']
    before=deepcopy(state)
    q=m.request(ROOT,tmp_path,records,state)
    assert q['screenshots']==[str(frame)]
    assert q['historical_inventory']['evidence_digest']==m.digest(records[rid])
    assert '历史截图' in q['user_prompt']
    assert state==before
    records[rid]['task_inventory']={'inventory':'partial'}
    assert m.request(ROOT,tmp_path,records,state) is None


def test_historical_validation_rejects_changed_record():
    import pytest
    m=mod('historical_inventory');region={'description':'observed'}
    q={'historical_inventory':{'evidence_digest':m.digest(region)}}
    m.validate(region,q)
    region['description']='changed'
    with pytest.raises(ValueError,match='记录已变化'):m.validate(region,q)


def test_historical_commit_does_not_require_current_observation(tmp_path):
    import json
    from tests.test_stepwise_task_correction import saved,Calls
    run,q,reply=saved(tmp_path);d=mod('discovery_step');m=mod('historical_inventory')
    snapshot,records,state=d.load(run)
    state['observation']=None;state['interactive_regions']=[]
    (snapshot/'runtime_state.json').write_text(json.dumps(state))
    q['historical_inventory']={'evidence_digest':m.digest(records[q['source']['region']])}
    ref,_=Calls(run,[reply])(q)
    tasks().commit_plan(ROOT,run,ref)
    _,registered,after=d.load(run)
    assert registered[q['source']['region']]['task_inventory']['inventory']=='complete'
    assert after['observation'] is None and after['interactive_regions']==[]


def test_complete_saved_region_needs_no_prior_action_to_plan(tmp_path):
    m=mod('historical_inventory');_,records,state=fixture();rid='menu'
    frame=tmp_path/'frame.png';frame.write_bytes(b'image')
    records[rid]['actions']={}
    records[rid]['observations']=[{'source_image':str(frame),'controls_complete':True,'evidence':{'observation':'old'}}]
    state['working_region']=rid;state['interactive_regions']=['middle']
    before=deepcopy(state)
    q=m.request(ROOT,tmp_path,records,state)
    assert q is not None and q['stage']=='task_proposal'
    assert q['screenshots']==[str(frame)] and state==before
    records[rid]['observations'][0]['controls_complete']=False
    assert m.request(ROOT,tmp_path,records,state) is None
