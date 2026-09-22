from tests.test_recovery_discovery import ROOT,mod
from tests.test_stepwise_deferral import setup


def test_update_assembled_prompt_and_time_values(tmp_path):
 import jsonschema
 m=mod('update_step');q=m.build_update_request(ROOT,{'本轮探索任务':'时间'},[])
 assert '省略也按 false' not in q['system_prompt']
 assert '非枚举values填[]' not in q['system_prompt']
 assert '实际观察到的值' in q['system_prompt']
 schema=q['response_schema']['properties']['task_result']['properties']['findings']['items']
 jsonschema.validate({'name':'时间','description':'编辑器显示','domain':{'type':'time','values':['08:15 PM'],'min':None,'max':None},'conditions':[],'evidence':'截图'},schema)


def test_task_inventory_uses_same_value_rules(tmp_path):
 run,q,d=setup(tmp_path);_,records,state=d.load(run)
 q=mod('region_tasks').plan_request(ROOT,records,state,'r1')
 assert '共享/参数观察值.prompt' in [p['path'] for p in q['fixed_parts']]


def test_group_diagnostic_reuses_group_manual():
 m=mod('registration_diagnostics')
 report=m.collect('discovery',{}, {'regions':[{'name':'Menu','identity':'new','previous_name':None,'parent_index':None}], 'controls':[{'region_index':0,'name':n,'identity':'new','previous_name':None,'list_group':'period'} for n in ['AM','PM']]},{})
 row=next(e for e in report['errors'] if e['code']=='list_representative')
 assert 'bbox覆盖同组' in row['repair']
 assert '其余写excluded' not in row['repair']
