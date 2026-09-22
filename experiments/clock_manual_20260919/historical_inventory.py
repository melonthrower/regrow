"""Inventory already visited surfaces before navigating back just to inspect them."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path


def digest(region):
    return hashlib.sha256(json.dumps(region,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def request(root,snapshot,records,state):
    import importlib.util
    spec=importlib.util.spec_from_file_location('region_tasks',Path(root)/'region_tasks.py')
    tasks=importlib.util.module_from_spec(spec);spec.loader.exec_module(tasks)
    functions=tasks.helper('region_functions')
    # Knowledge-only finishing work must not depend on returning to its surface.
    # Keep the active GUI task and current observation untouched.
    for candidate in sorted(records.values(),key=lambda r:r['id']!=state.get('working_region')):
        if (tasks.coverage(candidate)['complete'] and functions.supported_tasks(candidate)
                and not candidate.get('registration_gaps',{}).get('function_registration')
                and not functions.review_current(candidate,records)):
            return functions.request(root,candidate,state,records)
    rid=state.get('working_region');region=records.get(rid,{})
    if rid in state.get('interactive_regions',[]) or not region:return None
    if (region.get('task_inventory') and not region['task_inventory'].get('review')) or region.get('registration_gaps'):return None
    observations=region.get('observations',[])
    if not observations or not observations[-1].get('controls_complete'):return None
    observed=observations[-1];source=observed.get('source_image')
    if not source:return None
    frame=(Path(snapshot)/'regions'/rid/source).resolve()
    if not frame.is_file():return None
    saved=deepcopy(state)
    saved['observation']={'id':observed['evidence']['observation'],'image':str(frame),'control_refs':[]}
    q=tasks.plan_request(root,records,saved,rid)
    dynamic=json.loads(q['user_prompt'])
    dynamic['材料来源']='这是该区块最后一次登记的历史截图，不是当前设备画面。结合已登记动作补充任务清单；已有结果和仅记录入口不需要回访。只有确实未完成的探索才留待后续到达区块执行；缺少依据时用partial，不假装当前可见。'
    q['user_prompt']=q['dynamic_prompt']=json.dumps(dynamic,ensure_ascii=False,indent=2)
    q['historical_inventory']={'evidence_digest':digest(region)}
    return q


def validate(region,request):
    if digest(region)!=request['historical_inventory']['evidence_digest']:
        raise ValueError('历史区块记录已变化，请重新生成任务清点请求')
