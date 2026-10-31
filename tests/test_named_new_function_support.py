"""Newly accepted controls can support a same-call function by their name."""
from copy import deepcopy
import pytest
from regrow.records.function_updates import support_rows


def region():
    return {'id': 'r1', 'name': 'Identity', 'controls': {
        'c1': {'id': 'c1', 'name': 'Name 输入框',
               'knowledge': [{'description': '设置连接名称'}],
               'observations': [{'knowledge': [{'description': '设置连接名称'}],
                                 'evidence': {'source_call': '0110'}}]}}}


def test_same_call_name_uses_allocated_id_without_changing_control():
    row = region(); before = deepcopy(row)
    result = support_rows(row, ['Name 输入框'], {'source_call': '0110'})
    assert result[0]['control'] == 'c1' and result[0]['region'] == 'r1'
    assert row == before
    assert support_rows(row, ['c1'])[0]['control'] == 'c1'


def test_names_outside_this_call_or_ambiguous_names_are_not_guessed():
    row = region()
    for name, call in [('Name 输入框', '0111'), ('其他区块控件', '0110')]:
        with pytest.raises(ValueError, match='功能支持引用'):
            support_rows(row, [name], {'source_call': call})
    row['controls']['c2'] = deepcopy(row['controls']['c1'])
    row['controls']['c2']['id'] = 'c2'
    with pytest.raises(ValueError, match='功能支持引用'):
        support_rows(row, ['Name 输入框'], {'source_call': '0110'})
