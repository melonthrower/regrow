from copy import deepcopy
import importlib.util
import json
from tests.test_stepwise_region_tasks import tasks, row, proposal
from tests.test_stepwise_resume_route import fixture, ROOT


def load():
    spec=importlib.util.spec_from_file_location('task_correction',ROOT/'task_correction.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def setup(monkeypatch,tmp_path):
    m=load();_,records,state=fixture();state['interactive_regions']=['menu']
    q=tasks().plan_request(ROOT,records,state,'menu')
    region=records['menu'];accepted=[]
    def commit(root,run,ref):
        request=json.loads((run/'calls'/ref/'request.json').read_text())
        response=json.loads((run/'calls'/ref/'response.json').read_text())
        if request.get('role')=='task_correction':response=response['proposal']
        copy=deepcopy(region);tasks().apply_plan(copy,response,ref)
        region.clear();region.update(copy);accepted.append(ref)
    monkeypatch.setattr(m,'commit_plan',commit)
    return m,q,region,accepted


def caller(tmp_path,replies,requests):
    def call(q):
        ref=str(len(requests)+1);requests.append(q)
        folder=tmp_path/'calls'/ref;folder.mkdir(parents=True)
        response=replies.pop(0)
        (folder/'request.json').write_text(json.dumps(q));(folder/'response.json').write_text(json.dumps(response))
        return ref,response
    return call


def test_invalid_owner_repaired_without_rewriting_original(monkeypatch,tmp_path):
    m,q,r,accepted=setup(monkeypatch,tmp_path);requests=[]
    good=proposal([{**row(),'findings':[]}]);bad=proposal([row(control='未登记按钮')])
    result=m.run(ROOT,tmp_path,q,caller(tmp_path,[bad,{'reason':'名称不一致','resolution':'revise','proposal':good}],requests),tmp_path/'audit.json')
    assert result=='registered' and accepted==['2']
    assert requests[1]['role']=='task_correction'
    assert '未登记按钮' in requests[1]['user_prompt']
    assert json.loads((tmp_path/'calls/1/response.json').read_text())==bad
    assert r['tasks']['查看内容']['status']=='pending'


def test_repeated_invalid_candidate_stops_without_commit(monkeypatch,tmp_path):
    m,q,r,accepted=setup(monkeypatch,tmp_path);original=deepcopy(r);requests=[]
    bad=proposal([{**row(control='未登记按钮'),'findings':[]}])
    result=m.run(ROOT,tmp_path,q,caller(tmp_path,[bad,{'reason':'重试','resolution':'revise','proposal':bad}],requests),tmp_path/'audit.json')
    assert result=='correction_blocked' and not accepted and r==original and len(requests)==2


def test_discovery_request_preserves_tasks(monkeypatch,tmp_path):
    m,q,r,accepted=setup(monkeypatch,tmp_path);requests=[];handoffs=[];original=deepcopy(r)
    monkeypatch.setattr(m,'rediscover',lambda *args:handoffs.append(args) or True)
    result=m.run(ROOT,tmp_path,q,caller(tmp_path,[proposal([row(control='新控件')]),{'reason':'图中存在漏登记入口','resolution':'rediscover','proposal':None}],requests),tmp_path/'audit.json')
    assert result=='rediscover' and handoffs and not accepted and r==original


def test_transport_failure_is_not_model_repair(monkeypatch,tmp_path):
    import pytest
    m,q,r,_=setup(monkeypatch,tmp_path)
    with pytest.raises(OSError):m.run(ROOT,tmp_path,q,lambda q:(_ for _ in ()).throw(OSError('transport')),tmp_path/'audit.json')


def test_real_atomic_commit_of_correction(tmp_path):
    from tests.test_region_registration import fixture as saved_fixture, module, invoke
    reg=module();run,g,reply=saved_fixture(tmp_path);p=invoke(reg,run)
    statefile=run/p['snapshot']/'runtime_state.json';state=json.loads(statefile.read_text())
    state.update(next_action_mode='explore',interactive_regions=['r1']);statefile.write_text(json.dumps(state))
    original=statefile.read_bytes()
    region=json.loads((run/p['snapshot']/'regions/r1/region.json').read_text())
    q=tasks().plan_request(ROOT,{'r1':region},state,'r1');requests=[]
    good=proposal([{**row(name=c['name'],control=c['name']),'findings':[]} for c in region['controls'].values()])
    result=load().run(ROOT,run,q,caller(run,[proposal([row(control='错误名称')]),{'reason':'按已登记控件名修正','resolution':'revise','proposal':good}],requests),tmp_path/'audit.json')
    assert result=='registered'
    new=json.loads((run/'knowledge_current.json').read_text())
    registered=json.loads((run/new['snapshot']/'regions/r1/region.json').read_text())
    assert all(t['source_call']=='2' for t in registered['tasks'].values())
    assert statefile.read_bytes()==original


def test_reinspection_is_bounded_and_retains_work(tmp_path):
    from tests.test_region_registration import fixture as saved_fixture, module, invoke
    reg=module();run,g,reply=saved_fixture(tmp_path);p=invoke(reg,run)
    m=load();frame=tmp_path/'frame.png';frame.write_bytes(b'saved test frame')
    q={'source':{'region':'r1'},'screenshots':[str(frame)]}
    assert m.rediscover(run,q,'检查漏登记控件')
    assert not m.rediscover(run,q,'同一画面重复请求')
    _,records,state=m._tasks.helper('discovery_step').load(run)
    assert state['working_region']=='r1' and state['inspection_region']=='r1'
    assert state['next_action_mode']=='discover' and state['correction_context']=='检查漏登记控件'


def test_missing_task_control_requests_inspection():
    flow,r,s=fixture();s['interactive_regions']=['menu'];s['observation']['control_refs']=[]
    tasks().apply_plan(r['menu'],proposal([row()]),'1')
    q=tasks().attach(ROOT,r,s,'menu',flow.assemble_context(ROOT,r,s,'menu'))
    assert q['needs_task_inspection'] and not q['action_ready']


def test_distinct_failures_exhaust_two_corrections(monkeypatch,tmp_path):
    m,q,r,accepted=setup(monkeypatch,tmp_path);original=deepcopy(r);requests=[]
    replies=[proposal([row(control='不存在')])]
    replies += [{'reason':'尝试修正','resolution':'revise','proposal':proposal([{**row(control=c),'findings':[]}])} for c in ('不存在二','不存在三')]
    assert m.run(ROOT,tmp_path,q,caller(tmp_path,replies,requests),tmp_path/'audit.json')=='correction_blocked'
    assert len(requests)==3 and not accepted and r==original
