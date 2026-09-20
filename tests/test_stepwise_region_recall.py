from pathlib import Path
import importlib.util
ROOT=Path(__file__).resolve().parents[1]/'experiments/clock_manual_20260919'
def mod(name):
 s=importlib.util.spec_from_file_location(name,ROOT/(name+'.py'));m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m

def record(name,labels):
 return {'name':name,'description':'工具菜单','parent_region':None,'transitions':[], 'observations':[], 'controls':{str(i):{'name':n,'observations':[{'text':n,'icon_description':''}]} for i,n in enumerate(labels)}}
def observed(labels):
 return {'regions':[{'name':'工具菜单','description':'工具菜单','parent_index':None}], 'controls':[{'region_index':0,'text':n,'icon_appearance':''} for n in labels]}
def test_original_control_anchors_and_bounded_candidates():
 m=mod('region_recall');records={str(i):record('工具菜单',[f'无关{i}',f'功能{i}']) for i in range(100)}
 records['right']=record('另一个称呼',['Settings','Help','Privacy policy'])
 records['same_name']=record('工具菜单',['Open','Close','Share'])
 result=m.shortlist(records,observed(['Settings','Help','Privacy policy']),[])
 assert 'right' in result[0] and 'same_name' not in result[0] and len(result[0])<=2

def test_discovery_first_request_has_no_history_gallery():
 m=mod('discovery_step');q=m.build_request(ROOT,{'x':record('menu',['Settings'])},'Menu','current.png')
 assert q['screenshots']==['current.png']
 assert '已知区块' not in q['user_prompt']
 assert 'identity' not in q['response_schema']['properties']['regions']['items']['properties']

def test_scoring_functions_are_exact_copied_framework_implementation():
 import ast
 original=ROOT/'framework_copies/region_stepwise_20260919_01/gui_rewalk/src/core/explore/regions.py'
 copied=ROOT/'original_region_recall.py'
 functions=lambda p:{n.name:ast.dump(n) for n in ast.parse(p.read_text()).body if isinstance(n,ast.FunctionDef)}
 before=functions(original);after=functions(copied)
 assert all(before[name]==body for name,body in after.items())

def test_neighbors_prioritized_before_top_two_and_no_name_only_reuse():
 m=mod('region_recall');r={str(i):record('工具菜单',['A','B','C']) for i in range(5)}
 assert m.shortlist(r,observed(['A','B','C']),['4'])[0][0]=='4'
 assert len(m.shortlist(r,observed(['A','B','C']),['4'])[0])==2
 assert m.shortlist(r,observed(['A','X','Y']),[])[0]==[]

def test_identity_cannot_reference_region_outside_its_shortlist():
 import pytest
 m=mod('discovery_step');records={'a':record('A',['X']),'b':record('B',['Y'])}
 obs={'regions':[{'name':'now','description':'current','parent_index':None}],'controls':[]}
 q={'identity_context':{'region_names':{'A':'a','B':'b'},'control_names':{},'candidates':{'0':['a']}}}
 reply={'regions':[{'region_index':0,'identity':'same','previous_name':'B','identity_evidence':'looks like B'}],'controls':[]}
 with pytest.raises(ValueError,match='outside shortlisted'):m.validate_review(q,reply,records,obs)
