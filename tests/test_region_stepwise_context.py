"""Context generation uses synthetic graphs; real Clock evidence is replayed separately."""
from copy import deepcopy
from pathlib import Path
import importlib.util
import pytest

ROOT = Path(__file__).resolve().parents[1] / 'experiments/clock_manual_20260919'

def module():
    spec = importlib.util.spec_from_file_location('flow_context', ROOT / 'stepwise_flow.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

def graph():
    return {'regions':[{'id':'r1','proposal':{'name':'Main'}}, {'id':'r2','proposal':{'name':'Menu'}}],
            'controls':[{'id':'c1','owner_ref':'r1','proposal':{'text':'More'}},
                        {'id':'c2','owner_ref':'r2','proposal':{'text':'Settings'}}],
            'observations':[{'id':'o1','region_refs':['r1'],'control_refs':['c1'],'frame':'before.png'},
                            {'id':'o2','region_refs':['r2'],'control_refs':['c2'],'frame':'after.png',
                             'uncertainties':['Input ownership uncertain']}],
            'action_edges':[{'attempt':'a1','source_region':'r1','source_control':'c1',
                             'before_observation':'o1','after_observation':'o2',
                             'delivery':'executed_receipt_zero',
                             'model_result':{'status':'observed_effect','evidence':'Menu appeared'},
                             'after_interactive_region_proposals':['r2']}]}

def test_local_context_no_fake_history_and_input_unchanged():
    m=module();g=graph();before=deepcopy(g)
    q=m.assemble_region_choice(ROOT,g,'o2','r2')
    assert g==before
    assert q['progress']['controls_with_delivery']==0
    assert q['progress']['controls_without_record']==1
    assert q['progress']['completion']=='not_assessed'
    assert 'Settings：所提供图中无动作记录' in q['dynamic_prompt']
    assert 'Menu appeared' in q['dynamic_prompt']
    assert 'Input ownership uncertain' in q['dynamic_prompt']
    assert q['image_refs']==['after.png']
    assert q['system_prompt'] and q['response_schema']['properties']['control_ref']

@pytest.mark.parametrize('delivery,result,delivered,observed',[
    ('executed_receipt_zero','observed_effect',1,1),
    ('executed_receipt_zero','uncertain',1,0),
    ('delivery_exception','observed_effect',0,0)])
def test_progress_is_not_success_or_completion(delivery,result,delivered,observed):
    m=module();g=graph();a=g['action_edges'][0];a['delivery']=delivery;a['model_result']['status']=result
    g['action_edges'].append(deepcopy(a))  # repeated records do not double count controls
    g['observations'][1]['region_refs'].append('r1')
    g['observations'][1]['control_refs'].append('c1')
    q=m.assemble_region_choice(ROOT,g,'o2','r1')
    assert q['progress']['controls_with_delivery']==delivered
    assert q['progress']['controls_with_observed_effect']==observed
    assert q['progress']['completion']=='not_assessed'
    old=m.assemble_region_choice(ROOT,g,'o1','r1')
    assert old['progress']['controls_with_delivery']==0
    assert 'Menu appeared' not in old['dynamic_prompt']  # future observation must not leak

def test_missing_records_and_dangling_reference():
    m=module();g=graph();del g['action_edges']
    q=m.assemble_region_choice(ROOT,g,'o2','r2')
    assert q['progress']['controls_without_record'] is None
    assert '未提供动作记录' in q['dynamic_prompt']
    g=graph();g['action_edges'][0]['source_control']='missing'
    with pytest.raises(ValueError):m.assemble_region_choice(ROOT,g,'o2','r2')

def test_driver_uses_generated_request_without_gui():
    m=module();seen=[];events=[]
    f=m.StepwiseFlow(lambda role,q:seen.append(q) or {'action':'none'},
                    lambda q:pytest.fail('no GUI expected'),lambda *args:events.append(args))
    f.observe({});f.choose_from_graph(ROOT,graph(),'o2','r2')
    assert seen[-1]['progress']['registered_controls']==1
    assert events[-2][0]=='choose_request'
