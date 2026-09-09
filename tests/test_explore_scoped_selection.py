"""A finite goal keeps the graph but does not inherit automatic operation focus."""
import json
import pytest
from gui_rewalk.src.core.explore.runtime import ExplorationRuntime
from gui_rewalk.src.core.explore.tasks import TaskScheduler
from .explore_fixtures import _seed_ledger, _Agent, _Env, _png, _turn, _known_screen


def test_scoped_scheduler_preserves_pending_work_without_auto_selecting_it():
    ledger = _seed_ledger()
    task = ledger.operation_task('o1')
    assert TaskScheduler().choose(ledger, automatic_operation_selection=False) is None
    assert task.status == 'pending'
    chosen = TaskScheduler().select_visible_operation(ledger, 'co1', 'chosen for this goal')
    assert TaskScheduler().choose(ledger, automatic_operation_selection=False) is chosen


def test_current_region_exposes_missing_function_identity_without_old_owner_binding():
    from dataclasses import replace
    from gui_rewalk.src.core.explore.models import PageState
    from gui_rewalk.src.core.explore.status import current_page_record
    ledger = _seed_ledger()
    ledger.states['s2'] = PageState('s2', 'p1', 'Other view', '', 'other.png', ['ro2'])
    ledger.pages['p1'].state_ids.append('s2')
    ledger.occurrences['ro2'] = replace(ledger.occurrences['ro1'], occurrence_id='ro2', state_id='s2', variant_id='rv2')
    ledger.region_variants['rv2'] = replace(ledger.region_variants['rv1'], variant_id='rv2',
        occurrence_ids=['ro2'], operation_ids=[], element_ids=[])
    record = current_page_record(ledger, state_id='s2')['regions'][0]
    assert record['elements'] == []
    assert record['unbound_known_operations'][0]['operation_ref'] == 'co1'
    assert 'el1' not in json.dumps(record['unbound_known_operations'])


def click():
    return {'kind': 'click', 'owner_ref': 'el1', 'target': 'Control',
            'point_1000': [500, 500], 'text': '', 'direction': '', 'amount': 650}


def receipt():
    return {'attempt_ref': 'a1', 'element_actions': [
        {'element_ref': 'el1', 'action': 'click', 'completed': True}],
        'region_actions': [], 'function_info': [], 'region_effects': [],
        'parameter_info': None, 'representative_same_kind': None,
        'reason': 'The control visibly changed.'}


def test_scoped_agent_action_selects_its_own_pending_operation(tmp_path):
    agent = _Agent([
        (_turn(screen=_known_screen(), action=click()), False),
        (_turn(screen=_known_screen(), previous=receipt()), True),
    ])
    env = _Env(_png('white'), _png('black'))
    runtime = ExplorationRuntime(env=env, app_name='fixture', platform='desktop',
        output_root=str(tmp_path), agent=agent, max_actions=1, exploration_goal='Investigate this control')
    runtime.ledger = _seed_ledger()
    result = runtime.run(env._get_obs())
    assert 'task_ref' not in agent.contexts[0]['当前任务精确卡']
    assert runtime.ledger.operations['o1'].status == 'verified'
    assert runtime.ledger.attempts['a1'].task_id
    assert result.actions_used == 1


def test_scoped_recorded_control_can_restore_without_an_open_task(tmp_path):
    agent = _Agent([
        (_turn(screen=_known_screen(), action=click()), False),
        (_turn(screen=_known_screen(), previous=receipt()), True),
        (_turn(screen=_known_screen()), False),
    ])
    env = _Env(_png('white'), _png('black'))
    runtime = ExplorationRuntime(env=env, app_name='fixture', platform='desktop',
        output_root=str(tmp_path), agent=agent, max_actions=3, exploration_goal='Restore the original view')
    runtime.ledger = _seed_ledger()
    runtime.ledger.tasks.pop(runtime.ledger.operation_task('o1').task_id)
    runtime.ledger.operations['o1'].status = 'recorded'
    result = runtime.run(env._get_obs())
    assert runtime.actions_used == 1
    assert runtime.ledger.attempts['a1'].task_id == ''
    assert runtime.ledger.attempts['a1'].outcome == 'success'
    assert result.stop_reason == 'scope_idle'
    assert result.status == 'partial'


def test_scoped_idle_does_not_complete_or_erase_unselected_tasks(tmp_path):
    agent = _Agent([(_turn(screen=_known_screen()), False)])
    env = _Env(_png('white'), _png('white'))
    runtime = ExplorationRuntime(env=env, app_name='fixture', platform='desktop',
        output_root=str(tmp_path), agent=agent, max_actions=1, exploration_goal='Observe only')
    runtime.ledger = _seed_ledger()
    runtime.max_turns = 1
    result = runtime.run(env._get_obs())
    assert result.stop_reason == 'scope_idle'
    assert result.status == 'partial'
    assert runtime.ledger.operation_task('o1').status == 'pending'
    assert not env.actions
    assert json.loads((tmp_path / 'modular_completion.json').read_text())['exploration_goal'] == 'Observe only'


@pytest.mark.parametrize('outcome,allowed', [('no_effect', False), ('uncertain', False), ('success', True)])
def test_scoped_taskless_binding_keeps_repeat_protection(tmp_path, outcome, allowed):
    from gui_rewalk.src.core.explore.contracts import parse_turn
    from gui_rewalk.src.core.explore.actions import action_dict
    from gui_rewalk.src.core.explore.models import ActionAttempt
    runtime = ExplorationRuntime(env=_Env(_png('white'), _png('black')),
        app_name='fixture', platform='desktop', output_root=str(tmp_path),
        agent=_Agent([]), max_actions=2, exploration_goal='Restore')
    runtime.ledger = _seed_ledger()
    runtime.ledger.operations['o1'].status = 'recorded'
    action = runtime._bind_action(None, parse_turn(
        _turn(screen=_known_screen(), action=click()), has_pending_action=False).action)
    runtime.ledger.attempts['a1'] = ActionAttempt('a1', '', 's1', 'execute',
        action_dict(action), 'before.png', outcome=outcome)
    assert (runtime._validate_action(None, action) == '') is allowed


def test_repeating_the_same_observation_on_a_new_frame_does_not_keep_scope_running(tmp_path):
    from .test_explore_control_actions import report
    raw = _turn(screen=_known_screen(), page_report=report('el1'))
    agent = _Agent([(raw, False), (raw, False)])
    env = _Env(_png('white'), _png('white'))
    runtime = ExplorationRuntime(env=env, app_name='fixture', platform='desktop',
        output_root=str(tmp_path), agent=agent, max_actions=1, exploration_goal='Observe the current value')
    runtime.ledger = _seed_ledger()
    runtime.max_turns = 2
    result = runtime.run(env._get_obs())
    assert result.stop_reason == 'scope_idle'
    assert len(runtime.ledger.elements['el1'].observations) == 2
    assert not env.actions
