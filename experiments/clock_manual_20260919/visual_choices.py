"""Disclose image-match alternatives for one model choice; never persist Region boxes."""
from copy import deepcopy
from pathlib import Path
import importlib.util


def matcher():
    spec=importlib.util.spec_from_file_location('choice_match',Path(__file__).with_name('image_match.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def match_control(control, frame):
    """Match a control inside its visually confirmed owning Region when available."""
    m=matcher();hit=m.locate(control['image'],frame)
    region=Path(control['image']).with_name('region.png')
    if region.is_file():
        owner=m.locate(str(region),frame)
        if owner.get('accepted'):
            left,top,right,bottom=owner['box']
            candidates=[v for v in ([hit] if hit.get('accepted') else hit.get('candidates',[]))
                        if left<=v['box'][0] and top<=v['box'][1] and v['box'][2]<=right and v['box'][3]<=bottom]
            if not candidates:return {**hit,'accepted':False,'box':None,'candidates':[], 'reason':'outside confirmed owner Region'}
            hit={**hit,**candidates[0],'candidates':candidates}
    return hit


def prepare(request):
    q=deepcopy(request);q.pop('visual_choices',None)
    frames=q.get('image_refs',[]);choices={}
    if len(frames)!=1 or not frames[0] or not Path(frames[0]).is_file():return q
    for c in q.get('backend_candidates',[]):
        if not c.get('image') or not Path(c['image']).is_file():continue
        hit=match_control(c,frames[0])
        choices[c['id']]=[hit] if hit.get('accepted') else hit.get('candidates',[])
    q['visual_choices']=choices
    return q


def describe(request):
    return [{'控件':c['name'],'视觉描述':c.get('icon_description',''),'目标观察':c.get('target_observation',{}),'候选位置':[v['box'] for v in request.get('visual_choices',{}).get(c['id'],[])]}
            for c in request.get('backend_candidates',[]) if c['id'] in request.get('visual_choices',{})]
