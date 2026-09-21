"""Reuse Region appearance in action updates; screen placement is not identity."""
from copy import deepcopy
from pathlib import Path
import importlib.util
import numpy as np
from PIL import Image


def matcher():
    spec=importlib.util.spec_from_file_location('update_image_match',Path(__file__).with_name('image_match.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def templates(records,snapshot):
    for rid,region in records.items():
        seen=set()
        for observation in reversed(region.get('observations',[])):
            path=observation.get('image')
            if not path:continue
            path=(Path(snapshot)/'regions'/rid/path).resolve()
            if path in seen or not path.is_file():continue
            seen.add(path)
            with Image.open(path) as image:pixels=np.asarray(image.convert('RGB'))
            yield rid,region,path,pixels


def candidates(records,snapshot,frame):
    """Existing visual matcher recalls crops anywhere in the new screenshot."""
    match=matcher();hits={}
    for rid,region,path,_ in templates(records,snapshot):
        if rid in hits:continue
        result=match.locate(path,frame)
        if result.get('accepted'):
            hits[rid]={'name':region['name'],'bbox':result['box'],'score':result['score']}
    return list(hits.values())


def normalize(records,snapshot,frame,reply):
    """Only pixel-identical, unique crops automatically resolve a new identity.

    Approximate matches remain model evidence, not automatic identity decisions.
    Raw model output is never edited. Crop positions are used only to extract
    the currently observed region, not compared with historical coordinates.
    """
    normalized=deepcopy(reply);audit=[]
    if not frame or not Path(frame).is_file() or not reply.get('regions'):return normalized,audit
    known=list(templates(records,snapshot))
    if not known:return normalized,audit
    with Image.open(frame) as image:scene=image.convert('RGB')
    for index,proposal in enumerate(normalized['regions']):
        if proposal.get('previous_name') or not isinstance(proposal.get('bbox'),dict):continue
        box=proposal['bbox']
        if not all(k in box for k in ('left','top','right','bottom')):continue
        crop=np.asarray(scene.crop(tuple(box[k] for k in ('left','top','right','bottom'))))
        matches={rid for rid,_,_,pixels in known if np.array_equal(pixels,crop)}
        if not matches:continue
        if len(matches)!=1:
            audit.append({'proposal':index,'status':'ambiguous','regions':sorted(matches)});continue
        rid=matches.pop();region=records[rid]
        # The public schema remains names-only. Duplicate names need the existing
        # correction path, rather than inventing an ambiguous previous_name.
        if sum(r['name']==region['name'] for r in records.values())!=1:continue
        proposal['previous_name']=region['name'];proposal['name']=region['name']
        for control in normalized.get('controls',[]):
            if control.get('region_index')!=index or control.get('previous_name'):continue
            same=[c for c in region['controls'].values() if c['name']==control.get('name')]
            if len(same)==1:control['previous_name']=same[0]['name']
        audit.append({'proposal':index,'status':'reused','region':rid,'evidence':'identical_region_pixels'})
    return normalized,audit


def for_request(run,request,reply):
    spec=importlib.util.spec_from_file_location('update_discovery',Path(__file__).with_name('discovery_step.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    snapshot,records,_=module.load(run)
    images=request.get('screenshots',[])
    return normalize(records,snapshot,Path(run)/images[-1] if images else None,reply)
