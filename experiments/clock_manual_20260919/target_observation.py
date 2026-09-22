"""Shared read-only target observations for action selection and correction."""
import json
from pathlib import Path
import importlib.util


def describe(control, observation):
    rows=control.get('observations',[])
    matching=[v for v in rows if observation and v.get('evidence',{}).get('observation')==observation]
    row=(matching or rows or [{}])[-1]
    prior=rows[:rows.index(row)] if row in rows else []
    old=next((v.get('icon_description') for v in reversed(prior) if v.get('icon_description')),'')
    return {'观察来源':('本轮仅图片匹配定位；以下文字、状态和作用对象沿用历史，未重新识别' if row.get('visual_only') else '本轮输入所对应的登记观察') if matching else '历史观察，当前是否仍成立需核对',
            '文字':row.get('text',''),'本次外观':row.get('icon_description',''),
            '可见状态':row.get('state',''),'功能推测（未验证）':row.get('possible_operation',''),
            '功能疑问':row.get('uncertainty',''),'历史外观参考':old}


def attach(request,records):
    if not request.get('action_ready'):return request
    spec=importlib.util.spec_from_file_location('target_choices',Path(__file__).with_name('visual_choices.py'))
    choices=importlib.util.module_from_spec(spec);spec.loader.exec_module(choices)
    request=choices.prepare(request)
    source=request.get('source',{});region=records.get(source.get('region'),{})
    targets=[]
    for candidate in request.get('backend_candidates',[]):
        owner=records.get(candidate.get('region_ref',source.get('region')),region)
        control=owner.get('controls',{}).get(candidate['id'])
        if control is None:continue
        card=describe(control,source.get('observation'))
        candidate['target_observation']=card
        item={'控件':candidate['name'],'目标观察':card}
        frames=request.get('image_refs',[])
        if candidate.get('image') and Path(candidate['image']).is_file() and len(frames)==1 and frames[0] and Path(frames[0]).is_file():
            boxes=[v['box'] for v in request.get('visual_choices',{}).get(candidate['id'],[])]
            item['整屏候选位置']=boxes
            item['位置说明']='与后台核对共用的视觉候选；已定位所属区块时仅保留区块内位置，仍需结合截图核对目标'
        targets.append(item)
    if not targets:return request
    request['target_observations']=targets
    text=request['user_prompt']+'\n\n本轮目标观察（沿用已登记对象，不按同名文字另换目标）：\n'+json.dumps(targets,ensure_ascii=False,indent=2)
    request['user_prompt']=request['dynamic_prompt']=text
    return request
