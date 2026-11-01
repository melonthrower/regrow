from copy import deepcopy

from regrow.records.object_store import Records, owned_controls, owned_tasks, region_work
from regrow.records.region_evidence import new_region
from regrow.records.tasks import coverage


def case():
    records = Records({'r1': new_region('r1', '导航区')})
    region = records['r1']
    owned_controls(region)['c1'] = {'name': '入口'}
    owned_tasks(region)['入口用途'] = {'control': 'c1', 'task_type': 'function', 'status': 'done'}
    region_work(region)['task_inventory'] = {'inventory': 'complete', 'controls': ['c1'], 'source_call': '0300'}
    return records, region


def test_independent_registration_gaps_remain_without_reopening_answered_tasks():
    records, region = case()
    gaps = {'discovery': {'pending': [{'name': '另一区块', 'source_call': '0262'}]},
            'suspended_branch': {'attempt': 'a0062', 'status': 'unresolved'}}
    region_work(region)['registration_gaps'] = deepcopy(gaps)
    assert coverage(region, records)['complete']
    assert region_work(region)['registration_gaps'] == gaps
    task = owned_tasks(region)['入口用途']
    for status, key in [('pending', 'pending'), ('blocked', 'blocked')]:
        task['status'] = status
        task['blocker'] = {'condition': 'result_registration_pending'}
        result = coverage(region, records)
        assert result['inventory_complete'] and not result['complete']
        assert result[key] == ['入口用途']


def test_first_inventory_and_direct_inventory_obligations_still_required():
    records, region = case()
    work = region_work(region)
    plan = work.pop('task_inventory')
    assert not coverage(region, records)['complete']
    work['task_inventory'] = plan
    owned_controls(region)['c2'] = {'name': '新入口'}
    assert not coverage(region, records)['inventory_complete']
    plan['controls'].append('c2')
    plan['review'] = {'kind': 'parameter_facts', 'task': '入口用途'}
    assert not coverage(region, records)['inventory_complete']
    plan.pop('review')
    work['registration_gaps'] = {'task_proposal': {'reason': '本次任务提出尚未接受'}}
    assert not coverage(region, records)['inventory_complete']
