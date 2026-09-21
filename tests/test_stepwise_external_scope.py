from copy import deepcopy
from tests.test_stepwise_region_tasks import tasks,row,proposal
from tests.test_stepwise_resume_route import fixture,ROOT
from tests.test_stepwise_task_correction import saved


def test_scope_review_can_record_external_task_without_erasing_history():
    _,records,_=fixture();m=tasks();r=records['menu']
    m.apply_plan(r,proposal([row()]),'old');r['tasks']['查看内容']['attempts']=['a1']
    old=deepcopy(r['tasks']['查看内容'])
    reply=proposal([{**row(handling='record'),'reason':'入口显示外部网站URL，按范围只记录'}])
    m.apply_plan(r,reply,'review',scope_review=True)
    t=r['tasks']['查看内容']
    assert t['status']=='record_only' and t['attempts']==['a1']
    assert t['scope_history'][0]['status']==old['status']
    assert m.coverage(r)['complete']


def test_known_external_is_skipped_but_ordinary_unknown_task_remains(tmp_path):
    run,q,_=saved(tmp_path);d=tasks().helper('discovery_step');scope=tasks().helper('traversal_scope')
    def seed(records,state,*args):
        r=records['r1'];r['tasks']={
          'policy':{'control':'c1','handling':'explore','status':'pending','attempts':['a1'],'reason':'observe'},
          'settings':{'control':'c2','handling':'explore','status':'pending','attempts':[],'reason':'unknown'}}
        state.update(next_action_mode='explore',active_task={'region':'r1','name':'policy'})
    d.publish(run,'policy-seed',seed)
    before=d.load(run)[1]['r1']['actions']
    assert scope.exclude_known_external(run)
    _,r,s=d.load(run)
    assert r['r1']['tasks']['policy']['status']=='record_only'
    assert r['r1']['tasks']['settings']['status']=='pending'
    assert r['r1']['actions']==before and 'active_task' not in s
    assert not scope.exclude_known_external(run)


def test_visible_completed_work_is_retired(tmp_path,monkeypatch):
    run,q,_=saved(tmp_path);d=tasks().helper('discovery_step');reg=d.registration();orig=reg.sibling
    def seed(records,state,*args):
        r=records['r1'];r['tasks']={};r['controls']={};r['task_inventory']={'inventory':'complete','controls':[]}
        state.update(next_action_mode='explore',working_region='r1',interactive_regions=['r1'])
    d.publish(run,'complete-visible',seed)
    calls=[]
    from types import SimpleNamespace
    monkeypatch.setattr(reg,'sibling',lambda name:SimpleNamespace(advance_unfinished=lambda run:calls.append(run) or {'region':'next'}) if name=='task_deferral' else orig(name))
    monkeypatch.setattr(d,'registration',lambda:reg)
    assert d.retire_completed_goal(run) and calls==[run]
