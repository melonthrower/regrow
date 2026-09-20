from copy import deepcopy
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'experiments/clock_manual_20260919'

def load():
    spec = importlib.util.spec_from_file_location('resume_flow', ROOT/'stepwise_flow.py')
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m

def fixture():
    m=load(); records={r:m.new_region(r,n) for r,n in [('main','主体'),('middle','中间区'),('menu','菜单')]}
    for r in records.values():
        r['controls']['open']={'name':'打开'+r['name'],'observations':[{'image':'crop.png','icon_description':'三个圆点','evidence':{'observation':'now'}}], 'action_refs':[]}
    def edge(source,target,attempt):
        records[source]['actions'][attempt]={'control':'open','operation':'tap','delivery':'executed_receipt_zero','result':{'exception':'none'},'evidence':{}}
        records[source]['transitions'].append({'source_control':'open','target_region':target,'attempt':attempt})
    edge('main','middle','a1');edge('middle','menu','a2');edge('main','menu','a3')
    state={'working_region':'menu','interactive_regions':['main'],'next_action_mode':'explore','observation':{'id':'now','control_refs':['open'],'image':'frame.png'}}
    return m,records,state

def test_shortest_directed_route_preserves_work_and_first_step_owner():
    m,r,s=fixture();before=deepcopy((r,s))
    q=m.assemble_context(ROOT,r,s,'menu')
    assert q['action_ready']
    assert len(q['navigation_path'])==1 and q['navigation_path'][0]['attempt']=='a3'
    assert q['source']['region']=='main' and q['source']['working_region']=='menu'
    assert q['backend_candidates'][0]['name']=='打开主体'
    assert '最短已知路径（1 步）' in q['dynamic_prompt']
    assert '主体 → 点击「打开主体」 → 菜单' in q['dynamic_prompt']
    assert '待继续探索区块：菜单' in q['dynamic_prompt']
    assert (r,s)==before

def test_multihop_and_no_invented_reverse_or_failed_edge():
    m,r,s=fixture();r['main']['actions']['a3']['result']['exception']='external_app'
    q=m.assemble_context(ROOT,r,s,'menu')
    assert len(q['navigation_path'])==2
    r['main']['actions']['a1']['delivery']='delivery_exception'
    q=m.assemble_context(ROOT,r,s,'menu')
    assert not q['action_ready'] and '没有已验证的到达路径' in q['dynamic_prompt']
    # Incoming indexes cannot create executable reverse paths.
    s['interactive_regions']=['menu'];s['working_region']='main'
    assert not m.assemble_context(ROOT,r,s,'main')['action_ready']

def test_already_here_and_pending_exception_do_not_navigate():
    m,r,s=fixture();s['interactive_regions']=['menu']
    q=m.assemble_context(ROOT,r,s,'menu')
    assert q['action_ready'] and not q.get('navigation_path')
    s['interactive_regions']=['main'];s['next_action_mode']='recover_external'
    assert not m.assemble_context(ROOT,r,s,'menu')['action_ready']

def test_unavailable_first_control_blocks_route_and_cycles_terminate():
    m,r,s=fixture();r['middle']['transitions'].append({'source_control':'open','target_region':'main','attempt':'a2'})
    s['observation']['control_refs']=[]
    assert not m.assemble_context(ROOT,r,s,'menu')['action_ready']
