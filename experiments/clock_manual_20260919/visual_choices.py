"""Disclose image-match alternatives for one model choice; never persist Region boxes."""
from copy import deepcopy
from pathlib import Path
import importlib.util


def matcher():
    spec=importlib.util.spec_from_file_location('choice_match',Path(__file__).with_name('image_match.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def prepare(request):
    q=deepcopy(request);q.pop('visual_choices',None)
    frames=q.get('image_refs',[]);choices={}
    if len(frames)!=1 or not frames[0] or not Path(frames[0]).is_file():return q
    for c in q.get('backend_candidates',[]):
        if not c.get('image') or not Path(c['image']).is_file():continue
        hit=matcher().locate(c['image'],frames[0])
        if not hit['accepted'] and len(hit.get('candidates',[]))>1:choices[c['id']]=hit['candidates']
    if choices:q['visual_choices']=choices
    return q


def describe(request):
    return [{'控件':c['name'],'视觉描述':c.get('icon_description',''),'目标观察':c.get('target_observation',{}),'候选位置':[v['box'] for v in request.get('visual_choices',{}).get(c['id'],[])]}
            for c in request.get('backend_candidates',[]) if c['id'] in request.get('visual_choices',{})]
