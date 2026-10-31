"""Current object knowledge supplements, rather than rewrites, task history."""
from copy import deepcopy
from regrow.records.history_context import task_goal


def case():
    current = [{'description': '候选有1 hour与30 days'}]
    region = {'id': 'r1', 'name': '周期页面', 'controls': {
        'c1': {'name': '周期', 'knowledge': current,
               'observations': [{'knowledge': current,
                                 'evidence': {'source_call': '0082', 'attempt': 'a2'}}]},
        'c2': {'name': '无关控件', 'knowledge': [{'description': '不应附带'}]}},
        'actions': {'a1': {'control': 'c1', 'operation': 'click',
                           'delivery': 'executed_receipt_zero',
                           'result': {'description': '仅关闭旧菜单，未看到候选'}}}}
    return {'task_type': 'function', 'attempts': ['a1'], 'status': 'pending'}, {'r1': region}


def test_later_object_knowledge_retains_own_source_and_original_action_result():
    task, records = case(); before = deepcopy((task, records))
    result = task_goal(task, records)
    objects = result['已操作对象的当前知识']['对象']
    assert [row['ref'] for row in objects] == ['c1']
    assert objects[0]['来源']['attempt'] == 'a2'
    assert result['相关动作'][0]['观察'] == '仅关闭旧菜单，未看到候选'
    assert (task, records) == before and task['status'] == 'pending'


def test_invalidated_or_undelivered_action_does_not_select_object_knowledge():
    task, records = case()
    task['ownership_history'] = [{'invalidated_attempt': 'a1'}]
    assert '已操作对象的当前知识' not in task_goal(task, records)
    task.pop('ownership_history'); records['r1']['actions']['a1']['delivery'] = 'failed'
    assert '已操作对象的当前知识' not in task_goal(task, records)
