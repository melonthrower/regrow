"""No known return route is ordinary incomplete knowledge, not an exception."""
from copy import deepcopy
from tests.test_stepwise_resume_route import fixture,ROOT
from tests.test_recovery_discovery import mod


def test_multiple_visible_regions_without_route_stay_in_discovery():
    flow,records,state=fixture();d=mod('discovery_step')
    records['main']['transitions']=[];records['middle']['transitions']=[]
    state.update(interactive_regions=['main','middle'],required_control='stale',pending_frame='current.png')
    before=deepcopy(records)
    d.schedule_local_inspection(records,state)
    assert state['next_action_mode']=='discover' and state['inspection_region']=='main'
    assert state['working_region']=='menu' and 'required_control' not in state
    assert state['pending_frame']=='current.png' and records==before


def test_stage_driver_reaches_local_discovery_then_normal_action_without_recovery(monkeypatch):
    flow,records,state=fixture();d=mod('discovery_step')
    records['main']['transitions']=[];records['middle']['transitions']=[]
    state.update(interactive_regions=['main','middle'],next_action_mode='discover',pending_frame='current.png')
    monkeypatch.setattr(d,'load',lambda run:(None,records,state))
    modes=[]
    def request(root,run):
        mode='local' if state.get('inspection_region') else 'relocate'
        modes.append(mode);return {'mode':mode}
    monkeypatch.setattr(d,'request_from_run',request)
    def commit(root,run,ref):
        if ref=='relocate':d.schedule_local_inspection(records,state)
        else:
            state.update(next_action_mode='explore',interactive_regions=['main'])
            state.pop('inspection_region',None)
        return {'snapshot':ref}
    monkeypatch.setattr(d,'commit',commit)
    d.run_stage(ROOT,'run',lambda q:(q['mode'],{}))
    assert modes==['relocate','local']
    q=flow.assemble_context(ROOT,records,state,'menu')
    assert q['action_ready'] and q['stage']=='action_selection' and q['allow_back']
    assert q['navigation_path'] is None and '自行寻找入口' in q['user_prompt']
    assert state['working_region']=='menu'
