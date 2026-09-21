from copy import deepcopy
import json
import pytest
from tests.test_stepwise_visual_backtrack import setup
from tests.test_stepwise_task_correction import saved, repair, Calls, answer
from tests.test_recovery_discovery import mod, ROOT


def test_completed_region_return_changes_work_goal(tmp_path,monkeypatch):
    m,run,records,state,t,q=setup(tmp_path,monkeypatch)
    state['working_region']='a'
    q['source'].update(working_region='a',return_to='b')
    before=deepcopy(records)
    assert m.try_step(t,q,run/'current.png')['navigation']=='confirmed'
    assert state['working_region']=='b' and records==before


def test_observation_allows_one_fresh_proposal_even_after_last_repair(tmp_path,monkeypatch):
    run,q,good=saved(tmp_path);m=repair()
    job={'path':'repair_episodes/test/episode.json','stage':'action','status':'observe',
         'request':q,'attempt':None,'repairs':2,'observations':0,'history':[],'seen':[],'supplements':[]}
    m.atomic(run/job['path'],job);m.atomic(run/'pending_step.json',{'episode':job['path']})
    calls=Calls(run,[{'action':'back'}]);runner=m.Runner(ROOT,run,calls,None,lambda:6)
    def observe(r,j):j['observations']+=1;j['request']['action_ready']=True
    monkeypatch.setattr(runner.adapters,'observe',observe)
    monkeypatch.setattr(runner.adapters,'accept',lambda *args:{'accepted':True})
    result=runner.perform('action')
    assert result['repairs']==2 and result['observations']==1 and len(calls.requests)==1
    assert result['status']=='complete'


def test_blocked_unexecuted_job_reenters_discovery_without_losing_audit(tmp_path):
    run,q,good=saved(tmp_path);m=repair();frame=run/'fresh.png';frame.write_bytes(b'frame')
    job={'path':'repair_episodes/test/episode.json','stage':'action','status':'blocked',
         'request':q,'attempt':None,'repairs':2,'history':[{'error':'old binding failure'}]}
    m.atomic(run/job['path'],job);m.atomic(run/'pending_step.json',{'episode':job['path']})
    assert m.reopen_blocked(run,frame)
    old=m.read(run/job['path'])
    assert old['repairs']==2 and old['history']==job['history']
    assert old['status']=='superseded_by_observation' and m.pending(run) is None
    assert mod('discovery_step').load(run)[2]['next_action_mode']=='discover'
    assert not m.reopen_blocked(run,frame)


@pytest.mark.parametrize('marker',['execution_pending.json','visual_navigation_pending.json'])
def test_dispatched_actions_cannot_be_reopened(tmp_path,marker):
    run,q,good=saved(tmp_path);m=repair()
    job={'path':'repair_episodes/test/episode.json','stage':'action','status':'blocked','attempt':None}
    m.atomic(run/job['path'],job);m.atomic(run/'pending_step.json',{'episode':job['path']});m.atomic(run/marker,{})
    assert not m.reopen_blocked(run,run/'fresh.png')
    assert m.pending(run)['status']=='blocked'


def test_target_only_match_restores_candidate_with_current_evidence(tmp_path,monkeypatch):
    from tests.test_stepwise_deferral import setup as seed
    run,q,d=seed(tmp_path)
    snapshot,records,state=d.load(run)
    rid=q['source']['region'];cid=next(iter(records[rid]['controls']))
    # Save a real observation with a candidate deliberately absent from current refs.
    def hide(records,state,*args):
        state['observation']['control_refs']=[]
        records[rid]['controls'][cid]['observations'][-1]['image']='test-crop.png'
    d.publish(run,'hide-for-test',hide)
    snapshot,records,state=d.load(run)
    control=records[rid]['controls'][cid]
    row=control['observations'][-1]
    image=snapshot/'regions'/rid/row['image'];image.parent.mkdir(parents=True,exist_ok=True)
    image.write_bytes(b'crop')
    q['source'].update(task_control=cid,task_region=rid)
    original=d.registration
    reg=original();sibling=reg.sibling;matched=[]
    from types import SimpleNamespace
    def locate(template,frame):matched.append((template,frame));return {'accepted':True,'box':[1,2,3,4]}
    monkeypatch.setattr(reg,'sibling',lambda name:SimpleNamespace(locate=locate) if name=='image_match' else sibling(name))
    monkeypatch.setattr(d,'registration',lambda:reg)
    assert d.locate_task_control(run,q,run/'current.png')
    new=d.load(run)[2]
    assert new['observation']['control_refs']==[cid] and len(matched)==1
    assert new['visual_navigation']['controls']=={cid:rid}
    assert not d.locate_task_control(run,q,run/'current.png')


def test_wrong_group_can_be_cleared_without_removing_control(tmp_path):
    run,q,good=saved(tmp_path);d=mod('discovery_step');adapter=mod('repair_stages')
    snapshot,records,state=d.load(run);rid=q['source']['region'];cid=next(iter(records[rid]['controls']))
    def group(records,state,*args):records[rid]['controls'][cid]['list_group']='功能菜单'
    d.publish(run,'wrong-group',group)
    records=d.load(run)[1];r=records[rid];c=r['controls'][cid]
    job={'request':{**q,'screenshots':['current.png']},'stage':'task_proposal','call':'test'}
    before=deepcopy(c)
    adapter.edit_record(ROOT,run,job,{'region':r['name'],'control':c['name'],'field':'list_group','before':'功能菜单','after':'','evidence':'入口具有不同功能'})
    after=d.load(run)[1][rid]['controls'][cid]
    assert after=={**before,'list_group':''}
