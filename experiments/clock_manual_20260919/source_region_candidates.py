"""Read-only source-action recall and one labelled historical Region crop."""
from copy import deepcopy
from pathlib import Path
import importlib.util
import json

import identity_templates as templates


def sibling(name):
    spec=importlib.util.spec_from_file_location(name,Path(__file__).with_name(name+'.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def recall(records,binding,operation,attempt):
    owner=records.get(binding.get('region_ref'),{})
    control=binding.get('control_ref')
    confirmed=control in owner.get('controls',{}) and binding.get('association',{}).get('status')!='unconfirmed'
    rows=[]
    if confirmed:
        for ref,action in sorted(owner.get('actions',{}).items()):
            if ref>=attempt or action.get('control')!=control or action.get('operation')!=operation:
                continue
            if action.get('delivery')!='executed_receipt_zero':continue
            targets=[r for r in action.get('interactive_regions',[]) if r in records and r!=binding['region_ref']]
            changed={r['region'] for r in action.get('region_changes',[]) if r.get('state')=='changed_interactive'}
            targets.sort(key=lambda r:r not in changed)
            rows.append({'attempt':ref,'description':action.get('result',{}).get('description',''),
                         'destinations':targets,'changed':[r for r in targets if r in changed],
                         'result_call':action.get('evidence',{}).get('result_call'),
                         'after_observation':action.get('evidence',{}).get('after_observation')})
    rows=rows[-3:]
    destinations=list(dict.fromkeys(r for a in reversed(rows) for r in a['destinations']))
    return {'confirmed':confirmed,'actions':rows,'destinations':destinations}


def reference(records,snapshot,recalled,visual_hits,frame):
    # Same-entry changed surfaces first. Cross-entry visual matches remain valid
    # candidates even when this control has never visited their Region.
    changed=list(dict.fromkeys(r for a in reversed(recalled['actions']) for r in a['changed']))
    ordered=list(dict.fromkeys([*changed,*recalled['destinations'],
                               *(h['region_ref'] for h in visual_hits if h.get('region_ref') in records)]))
    if not ordered:return None
    identity=sibling('region_identity');matcher=identity.matcher().SceneMatcher(frame)
    options=[]
    for rid in ordered:
        region=records[rid]
        source_actions=[a for a in reversed(recalled['actions']) if rid in a['destinations']]
        observations=[]
        for action in source_actions:
            if not action['result_call'] or not action['after_observation']:continue
            observations.extend(o for o in reversed(region.get('observations',[]))
                                if o.get('evidence',{}).get('source_call')==action['result_call']
                                and o.get('evidence',{}).get('observation')==action['after_observation'])
        # Non-source candidates are independent visual history, not a claimed
        # picture of a particular earlier action.
        if not source_actions:observations=list(reversed(region.get('observations',[])))
        for obs in observations:
            if not templates.usable(obs):continue
            path=(Path(snapshot)/'regions'/rid/obs['image']).resolve()
            if not path.is_file():continue
            # Use the existing matcher. A rejected match is still a historical
            # source candidate, not a reason to prevent the model from checking.
            from PIL import Image
            import numpy as np
            with Image.open(path) as im:match=matcher.locate_pixels(np.asarray(im.convert('RGB')))
            options.append({'region_ref':rid,'image':str(path),'description':obs.get('description',''),
                            'source_call':obs.get('evidence',{}).get('source_call'),
                            'score':match.get('score',0),'matched':bool(match.get('accepted'))})
            if source_actions or match.get('accepted'):break
    if not options:return None
    preferred=[o for o in options if o['region_ref'] in (changed or recalled['destinations'])]
    matching_source=[o for o in preferred if o['matched']]
    matching_any=[o for o in options if o['matched']]
    return max(matching_source or matching_any or preferred or options,key=lambda o:o['score'])


def describe(recalled,labels):
    return {'来源关联':'已确认同一控件与动作' if recalled['confirmed'] else '来源控件未确认；不按同入口推断落点',
            '历史结果':[{'动作':a['attempt'],'观察结果':a['description'],
                        '当时可交互区块':[labels[r] for r in a['destinations'] if r in labels]}
                       for a in recalled['actions']],
            '边界':'历史落点只是优先候选；不同入口也可到达同一区块，候选缺失不等于新区块。'}


def attach(request,reference,labels):
    if reference is None:return request
    label=labels.get(reference['region_ref'])
    if label is None:return request
    result=deepcopy(request)
    result['screenshots'].append(reference['image'])
    dynamic=json.loads(result['user_prompt'])
    dynamic['区块历史裁图对照']={'图号':len(result['screenshots']),'候选':label,
                            '当时描述':reference['description'],'历史观察':reference['source_call'],
                            '用途':'历史区块身份参考，不是当前画面，也不证明动作或任务完成。'}
    result['user_prompt']=json.dumps(dynamic,ensure_ascii=False,indent=2)
    return result
