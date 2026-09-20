import importlib.util
import json
from pathlib import Path
from copy import deepcopy
import pytest

ROOT=Path(__file__).resolve().parents[1]/'experiments/clock_manual_20260919'

def module():
    s=importlib.util.spec_from_file_location('registration',ROOT/'register_update.py')
    m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m

def fixture(tmp_path):
    run=tmp_path/'run';(run/'calls/0001').mkdir(parents=True);(run/'action_attempts/a1').mkdir(parents=True);(run/'graph_snapshots').mkdir()
    region={'id':'r1','proposal':{'name':'Menu','description':'Menu content'}}
    controls=[{'id':'c1','owner_ref':'r1','proposal':{'text':'Policy'}},{'id':'c2','owner_ref':'r1','proposal':{'text':'Settings'}}]
    graph={'regions':[region],'controls':controls,'observations':[{'id':'o1','region_refs':['r1'],'control_refs':['c1','c2']},{'id':'o2','region_refs':[],'control_refs':[]}],
           'action_edges':[{'attempt':'a1','source_region':'r1','source_control':'c1','before_observation':'o1','after_observation':'o2','selection_call':'old','result_call':'old','delivery':'executed_receipt_zero','after_interactive_region_proposals':[],'model_result':{'status':'observed_effect'}}]}
    result={'foreground':{'description':'Browser','evidence':'image','uncertainty':''},'regions':[],'controls':[],'excluded':[],'uncertainties':['policy not seen'],
        'action_result':{'exception':'external_app','description':'Browser opened, policy unconfirmed','evidence':'images'},'previous_regions':[{'name':'Menu','state':'not_visible','evidence':'image'}],
        'working_context':{'region_name':'Menu','preserve_record':True,'reason':'unfinished'},
        'exploration_update':{'entry_name':'Policy','attempt_status':'executed','outcome':'unconfirmed','remaining_entries':['Settings'],'region_completion':'incomplete','evidence':'records'},'handoff_summary':'Menu remains unfinished'}
    for p,d in [('calls/0001/response.json',result),('action_attempts/a1/receipt.json',{'exit_code':0}),('graph_snapshots/0001.json',graph)]:
        (run/p).write_text(json.dumps(d))
    return run,graph,result

def invoke(m,run):return m.commit_update(ROOT,run,'graph_snapshots/0001.json','0001','a1')

def read_region(run,pointer):return json.loads((run/pointer['snapshot']/'regions/r1/region.json').read_text())

def test_external_registers_control_effect_and_preserves_pending(tmp_path):
    m=module();run,g,r=fixture(tmp_path);old=(run/'graph_snapshots/0001.json').read_bytes()
    p=invoke(m,run);region=read_region(run,p)
    assert region['controls']['c1']['action_refs']==['a1']
    assert region['actions']['a1']['result']['exception']=='external_app'
    assert region['transitions']==[]
    assert region['exploration']['entries']['c1']['status']=='attempted'
    assert region['exploration']['remaining_controls']==['c2']
    state=json.loads((run/p['snapshot']/'runtime_state.json').read_text())
    assert state['update_status']=='committed' and state['next_action_mode']=='recover_scope'
    assert state['working_region']=='r1' and state['interactive_regions']==[]
    assert (run/'graph_snapshots/0001.json').read_bytes()==old

def test_duplicate_reopen_does_not_append_action_or_history(tmp_path):
    m=module();run,_,_=fixture(tmp_path)
    p=invoke(m,run);before=(run/'knowledge_current.json').read_bytes()
    again=invoke(m,run)
    assert p==again and (run/'knowledge_current.json').read_bytes()==before
    assert len(read_region(run,p)['actions'])==1
    assert len(list((run/'knowledge_snapshots').iterdir()))==1

@pytest.mark.parametrize('bad',['unknown_entry','ambiguous_name','wrong_attempt','failed_receipt'])
def test_invalid_update_leaves_no_current_pointer(tmp_path,bad):
    m=module();run,g,r=fixture(tmp_path)
    if bad=='unknown_entry':r['exploration_update']['remaining_entries']=['Missing']
    if bad=='ambiguous_name':g['regions'].append({'id':'r2','proposal':{'name':'Menu','description':''}})
    if bad=='wrong_attempt':g['action_edges'][0]['source_control']='missing'
    if bad=='failed_receipt':(run/'action_attempts/a1/receipt.json').write_text('{"exit_code":1}')
    (run/'calls/0001/response.json').write_text(json.dumps(r));(run/'graph_snapshots/0001.json').write_text(json.dumps(g))
    with pytest.raises(ValueError):invoke(m,run)
    assert not (run/'knowledge_current.json').exists()

def test_internal_new_region_creates_source_edge_and_no_reverse(tmp_path):
    m=module();run,g,r=fixture(tmp_path)
    r['action_result']['exception']='none'
    r['regions']=[{'name':'Settings panel','previous_name':'','parent_index':None,'description':'panel','reason':'new','bbox':None}]
    r['controls']=[{'text':'Done','previous_name':'','region_index':0,'icon_appearance':'','state':'visible','possible_operation':'close','uncertainty':'untested','bbox':None,'icon_bbox':None}]
    (run/'calls/0001/response.json').write_text(json.dumps(r))
    p=invoke(m,run);source=read_region(run,p)
    assert source['transitions'][0]['source_control']=='c1'
    target=source['transitions'][0]['target_region']
    dest=json.loads((run/p['snapshot']/f'regions/{target}/region.json').read_text())
    assert dest['reached_by'][0]['source_region']=='r1'
    assert dest['transitions']==[] and len(dest['controls'])==1

def test_write_failure_does_not_publish(tmp_path,monkeypatch):
    m=module();run,_,_=fixture(tmp_path)
    original=m.write_json
    def fail(path,data):
        if path.name=='runtime_state.json':raise OSError('simulated write failure')
        return original(path,data)
    monkeypatch.setattr(m,'write_json',fail)
    with pytest.raises(OSError):invoke(m,run)
    assert not (run/'knowledge_current.json').exists()


def test_pointer_failure_can_finish_publication_on_retry(tmp_path,monkeypatch):
    m=module();run,_,_=fixture(tmp_path);original=m.write_json
    def fail(path,data):
        if path.name=='knowledge_current.pending.json':raise OSError('pointer interrupted')
        return original(path,data)
    monkeypatch.setattr(m,'write_json',fail)
    with pytest.raises(OSError):invoke(m,run)
    assert not (run/'knowledge_current.json').exists()
    monkeypatch.setattr(m,'write_json',original)
    p=invoke(m,run)
    assert json.loads((run/'knowledge_current.json').read_text())==p


def test_reassessment_keeps_one_attempt_and_old_replay_does_not_roll_back(tmp_path):
    m=module();run,_,r=fixture(tmp_path);first=invoke(m,run)
    r['action_result']['description']='Same evidence, refined description'
    (run/'calls/0002').mkdir();(run/'calls/0002/response.json').write_text(json.dumps(r))
    second=m.commit_update(ROOT,run,'graph_snapshots/0001.json','0002','a1')
    assert first!=second
    region=read_region(run,second)
    assert region['controls']['c1']['action_refs']==['a1'] and len(region['actions'])==1
    assert len(region['history']['updates'])==2
    assert invoke(m,run)==first
    assert json.loads((run/'knowledge_current.json').read_text())==second


def test_new_visuals_saved_under_region_with_valid_evidence_paths(tmp_path):
    from PIL import Image
    m=module();run,g,r=fixture(tmp_path)
    Image.new('RGB',(60,60)).save(run/'after.png')
    g['action_edges'][0]['after_image']='after.png'
    (run/'graph_snapshots/0001.json').write_text(json.dumps(g))
    box={'left':1,'top':2,'right':40,'bottom':50}
    r['action_result']['exception']='none'
    r['regions']=[{'name':'New','previous_name':'','parent_index':None,'description':'new','reason':'visible','bbox':box}]
    r['controls']=[{'text':'Done','previous_name':'','region_index':0,'icon_appearance':'dot','state':'visible','possible_operation':'close','uncertainty':'unknown','bbox':box,'icon_bbox':{'left':2,'top':3,'right':8,'bottom':9}}]
    (run/'calls/0001/response.json').write_text(json.dumps(r))
    p=invoke(m,run);base=run/p['snapshot']/'regions/r0002'
    target=json.loads((base/'region.json').read_text())
    control=next(iter(target['controls'].values()))
    for visual in [target['recognition']['visual'],control['visual'],control['icon_visual']]:
        assert (base/visual['image']).is_file() and (base/visual['source_image']).resolve()==(run/'after.png')


def test_new_action_registers_from_binding_and_receipt_without_precreated_edge(tmp_path):
    m=module();run,g,r=fixture(tmp_path);g['action_edges']=[]
    (run/'graph_snapshots/0001.json').write_text(json.dumps(g))
    (run/'action_attempts/a1/binding.json').write_text(json.dumps({'status':'matched','region_ref':'r1','control_ref':'c1','observation_ref':'o1'}))
    (run/'action_attempts/a1/dispatch.json').write_text(json.dumps({'source_region':'r1','source_control':'c1','source_call':'choice'}))
    (run/'calls/0001/request.json').write_text(json.dumps({'screenshots':['before.png','after.png']}))
    for name in ['before.png','after.png']:(run/name).write_bytes(b'evidence reference only')
    p=invoke(m,run);region=read_region(run,p)
    assert region['controls']['c1']['action_refs']==['a1']
    assert region['actions']['a1']['result']['exception']=='external_app'
