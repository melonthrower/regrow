from tests.test_recovery_discovery import mod, ROOT


def test_binding_repair_does_not_load_registration_and_parse_instructions():
    job={'stage':'action','blocked_by':'binding_conflict','request':{},'error':'target unavailable'}
    names=mod('correction_prompts').select(job,{})
    assert '定位绑定' in names
    assert '任务归属' not in names and '回复解析' not in names and '结果证据' not in names


def test_all_structured_diagnostics_select_their_modules():
    job={'stage':'update','request':{},'error':{'errors':[{'code':'duplicate_binding'},{'code':'control_owner_surface'}]}}
    names=mod('correction_prompts').select(job,{})
    assert {'登记修订','区块归属','结果证据'}<=set(names)


def test_parse_failure_is_not_a_record_error():
    job={'stage':'task_proposal','request':{},'parse_failure':{'reason':'incomplete'},'blocked_by':'model_response_parse_error'}
    names=mod('correction_prompts').select(job,{})
    assert names==['回复解析']


def test_unknown_diagnostic_keeps_general_record_guidance():
    names=mod('correction_prompts').select({'stage':'task_proposal','request':{},'error':'older untyped error'}, {})
    assert '登记修订' in names and '任务归属' in names


def test_old_parse_failure_does_not_hide_later_semantic_rejection():
    job={'stage':'update','request':{},'blocked_by':'model_response_parse_error','parse_failure':{'reason':'old truncation'},
         'candidate':{'action_result':{}},'error':'current source and destination disagree'}
    names=mod('correction_prompts').select(job,{})
    assert '回复解析' not in names
    assert {'结果证据','登记修订','区块归属'}<=set(names)
