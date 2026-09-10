"""Reject semantic partition defects before publishing a new inventory."""
import pytest
from gui_rewalk.src.core.explore.partition_review import verify_partition
from gui_rewalk.src.core.explore.contracts import parse_turn
from .explore_fixtures import _turn, _known_screen, _report


def report():
    return parse_turn(_turn(screen=_known_screen(),page_report=_report()),has_pending_action=False).page_report


class Reviewer:
    def __init__(self,decision):self.decision=decision;self.calls=[]
    def review_partition(self,**kwargs):
        self.calls.append(kwargs)
        return {'decision':self.decision,'reason':'A collection was represented as one physical control'}


def test_rejected_partition_returns_concrete_feedback_and_caches_verdict():
    reviewer=Reviewer('different');cache={}
    for _ in range(2):
        with pytest.raises(ValueError,match='page_report') as error:
            verify_partition(reviewer,report=report(),screenshot=b'frame',cache=cache)
        assert 'physical control' in str(error.value)
    assert len(reviewer.calls)==1


def test_accepted_partition_requires_no_repeat_review_for_identical_proposal():
    reviewer=Reviewer('same');cache={}
    verify_partition(reviewer,report=report(),screenshot=b'frame',cache=cache)
    verify_partition(reviewer,report=report(),screenshot=b'frame',cache=cache)
    assert len(reviewer.calls)==1
    verify_partition(reviewer,report=report(),screenshot=b'new frame',cache=cache)
    assert len(reviewer.calls)==2


def test_region_only_confirmation_is_not_a_new_partition():
    from dataclasses import replace
    r=report();r=replace(r,regions=[replace(r.regions[0],region_ref='r1',elements=[],region_operations=[])])
    reviewer=Reviewer('different')
    verify_partition(reviewer,report=r,screenshot=b'frame',cache={})
    verify_partition(reviewer,report=None,screenshot=b'frame',cache={})
    assert not reviewer.calls


def test_runtime_checks_new_partition_before_creating_state(tmp_path):
    from .explore_fixtures import _Agent,_Env,_png,_new_screen
    from gui_rewalk.src.core.explore.runtime import ExplorationRuntime
    class Agent(_Agent):
        def review_partition(self,**kwargs):
            return {'decision':'different','reason':'Background control in foreground inventory'}
    env=_Env(_png('white'),_png('white'))
    agent=Agent([(_turn(screen=_new_screen(),page_report=_report()),False)])
    runtime=ExplorationRuntime(env=env,app_name='sample',platform='desktop',output_root=str(tmp_path),agent=agent,max_actions=1)
    runtime.max_turns=1
    runtime.run(env._get_obs())
    assert not runtime.ledger.states
    assert not runtime.ledger.regions
    assert not env.actions
    assert any(e['kind']=='partition_visual_review_rejected' for e in runtime.ledger.events)


def test_partition_correction_cannot_regress_same_frame_location(tmp_path):
    from dataclasses import replace
    from .explore_fixtures import _Agent,_Env,_png,_new_screen
    from gui_rewalk.src.core.explore.runtime import ExplorationRuntime
    first=_turn(screen=_new_screen(),page_report=_report())
    second=_turn(screen={**_known_screen(),'page_ref':'p404','state_ref':'s404'},page_report=_report())
    second['page_report']['regions'][0]['elements'][0]['name']='Corrected concrete control'
    class Agent(_Agent):
        checks=0
        def review_partition(self,**kwargs):
            self.checks+=1
            return {'decision':'different' if self.checks==1 else 'same','reason':'Partition correction'}
    agent=Agent([(first,False),(second,False)])
    env=_Env(_png('white'),_png('white'))
    runtime=ExplorationRuntime(env=env,app_name='sample',platform='desktop',output_root=str(tmp_path),agent=agent,max_actions=1)
    runtime.max_turns=2
    runtime.run(env._get_obs())
    assert runtime.ledger.current_state_id=='s1'
    assert runtime.ledger.pages['p1'].name=='Stopwatch'
    assert not env.actions
    assert '保留的合法位置提议' in agent.contexts[1]
    assert any(e['kind']=='partition_correction_screen_retained' for e in runtime.ledger.events)


@pytest.mark.parametrize('attempt,frame',[('a2',b'old'),('a1',b'new')])
def test_retained_location_does_not_cross_attempt_or_frame(attempt,frame):
    from gui_rewalk.src.core.explore.runtime import ExplorationRuntime
    runtime=object.__new__(ExplorationRuntime)
    runtime.pending_attempt_id=attempt
    runtime.retained_partition_screen=('a1',b'old',object())
    assert runtime._partition_screen_for_frame(frame) is None
    assert runtime.retained_partition_screen is None


def test_parser_failure_also_retains_legal_location_for_runtime_correction(tmp_path):
    from .explore_fixtures import _Env,_png,_new_screen
    from gui_rewalk.src.core.explore.agent import QwenExplorerAgent
    from gui_rewalk.src.core.explore.runtime import ExplorationRuntime
    first=_turn(screen=_new_screen(),page_report=_report())
    first['page_report']['regions'][0]['elements'][0]['operations']=[]
    second=_turn(screen={**_known_screen(),'page_ref':'p404','state_ref':'s404'},page_report=_report())
    replies=iter([first,second]);main_inputs=[]
    agent=object.__new__(QwenExplorerAgent)
    def call(**kwargs):
        if kwargs['role']=='modular_main_agent':
            main_inputs.append(kwargs['user_prompt'])
            return next(replies)
        return {'decision':'same','reason':'Valid concrete inventory'}
    agent._call=call
    env=_Env(_png('white'),_png('white'))
    runtime=ExplorationRuntime(env=env,app_name='sample',platform='desktop',output_root=str(tmp_path),agent=agent,max_actions=1)
    runtime.max_turns=2
    runtime.run(env._get_obs())
    assert runtime.ledger.current_state_id=='s1'
    assert '保留的合法位置提议' in main_inputs[1]
    assert not env.actions


def test_repair_candidate_cannot_skip_review_by_removing_new_controls():
    from dataclasses import replace
    original=report()
    reduced=replace(original,regions=[replace(original.regions[0],region_ref='r1',elements=[],region_operations=[])])
    reviewer=Reviewer('different')
    with pytest.raises(ValueError,match='page_report'):
        verify_partition(reviewer,report=reduced,screenshot=b'frame',cache={},force=True)
    assert len(reviewer.calls)==1
