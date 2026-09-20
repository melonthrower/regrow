from pathlib import Path
import importlib.util
import pytest
ROOT=Path(__file__).resolve().parents[1]/'experiments/clock_manual_20260919'
def module():
    path=ROOT/'recovery.py'
    assert path.exists(), 'recovery branch not implemented'
    spec=importlib.util.spec_from_file_location('recovery_test',path)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def episode():return {'trigger_attempt':'a1','working_region':'r1','actions':[]}
def outcome(op,exception='external_app',delivery='executed_receipt_zero'):
    return {'operation':op,'delivery':delivery,'result':{'exception':exception,'description':'observed'},'interactive_regions':['r1'] if exception=='none' else []}

def test_agent_can_restart_before_return_limit_and_fallback_needs_updates():
    m=module();e=episode()
    assert m.next_mode(e)=='agent'
    assert m.select(e,{'foreground':'external_app','action':'restart_app','reason':'back unsuitable','expected_change':'Clock','uncertainty':''})['action']=='restart_app'
    e['actions']=[outcome('back')];assert m.next_mode(e)=='agent'
    e['actions'].append(outcome('back'));assert m.next_mode(e)=='automatic_restart'
    assert m.select(e,None)['action']=='restart_app'
    e['actions'].append(outcome('restart_app'));assert m.next_mode(e)=='paused'

@pytest.mark.parametrize('exception,expected',[('none','discover'),('uncertain','review_result')])
def test_update_decides_recovery_outcome(exception,expected):
    m=module();e=episode();e['actions']=[outcome('back',exception)]
    assert m.next_mode(e)==expected

def test_unconfirmed_delivery_never_triggers_restart():
    m=module();e=episode();e['actions']=[outcome('back',delivery='delivery_exception')]
    assert m.next_mode(e)=='review_execution'


def test_same_fixed_prompt_and_only_this_episode_history():
    m=module();e=episode()
    first=m.build_request(ROOT,e,'Clock','Menu','opened Chrome','frame.png')
    e['actions']=[outcome('back')]
    second=m.build_request(ROOT,e,'Clock','Menu','opened Chrome','next.png')
    assert first['system_prompt']==second['system_prompt']
    assert 'observed' in second['user_prompt'] and 'observed' not in first['user_prompt']
    assert 'a1' not in second['user_prompt'] and 'remaining_budget' not in second['user_prompt']
    assert second['screenshots']==['next.png']


def test_restart_commands_only_target_app_and_never_clear_data():
    m=module()
    commands=m.commands('restart_app','com.example.clock','com.example.clock/.Main')
    assert commands==[['shell','am','force-stop','com.example.clock'],['shell','am','start','-W','-n','com.example.clock/.Main']]
    assert m.commands('back','com.example.clock',None)==[['shell','input','keyevent','4']]
    with pytest.raises(ValueError):m.commands('tap','com.example.clock',None)
