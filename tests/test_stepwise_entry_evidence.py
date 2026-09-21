from copy import deepcopy
from tests.test_recovery_discovery import mod


def region():
    return {'id':'menu','actions':{'old':{'control':'entry','operation':'tap','delivery':'executed_receipt_zero',
      'interactive_regions':['screen'],'result':{'exception':'none','description':'已打开屏保；退出未探索'}}},
      'tasks':{'不同名称的入口任务':{'task_type':'single_action','handling':'explore','status':'pending','control':'entry','action':'click','attempts':[]}}}


def test_new_task_name_does_not_erase_verified_entry():
    r=region();old=deepcopy(r['actions'])
    mod('entry_evidence').reuse(r)
    t=r['tasks']['不同名称的入口任务']
    assert t['status']=='done' and t['attempts']==['old'] and r['actions']==old
    assert '退出未探索' in t['result_evidence']


def test_parameters_unconfirmed_effects_and_variable_destinations_not_completed():
    for case in ['parameter','unconfirmed','external','return','multiple']:
        r=region();a=r['actions']['old']
        if case=='parameter':r['tasks']['不同名称的入口任务']['task_type']='parameter'
        if case=='unconfirmed':a['delivery']='unknown'
        if case=='external':a['result']['exception']='external_app'
        if case=='return':a['result']['returns_to_previous']=True
        if case=='multiple':r['actions']['other']={**deepcopy(a),'interactive_regions':['different']}
        assert mod('entry_evidence').reuse(r)==[]
        assert r['tasks']['不同名称的入口任务']['status']=='pending'


def test_action_context_shows_entry_history_even_for_unlinked_new_task():
    r=region();r['tasks']['不同名称的入口任务']['reason']='检查入口'
    text,_=mod('task_action_context').build({'menu':r},{},'menu','不同名称的入口任务',r['tasks']['不同名称的入口任务'])
    assert '已打开屏保' in text
