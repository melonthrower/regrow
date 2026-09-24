"""Shared discovery/update Region identity matching; screen placement is not identity."""
from copy import deepcopy
from pathlib import Path
import importlib.util
import hashlib
import numpy as np
from PIL import Image

import identity_templates as image_policy


def matcher():
    spec=importlib.util.spec_from_file_location('update_image_match',Path(__file__).with_name('image_match.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def templates(records,snapshot,skip=()):
    for rid,region in records.items():
        seen=set();seen_pixels=set()
        for observation in reversed(region.get('observations',[])):
            if rid in skip:break
            if not image_policy.usable(observation):continue
            path=observation['image']
            path=(Path(snapshot)/'regions'/rid/path).resolve()
            if path in seen or not path.is_file():continue
            seen.add(path)
            with Image.open(path) as image:pixels=np.asarray(image.convert('RGB'))
            signature=(pixels.shape,hashlib.sha256(pixels.tobytes()).digest())
            if signature in seen_pixels:continue
            seen_pixels.add(signature)
            yield rid,region,path,pixels


def candidates(records,snapshot,frame):
    """Existing visual matcher recalls crops anywhere in the new screenshot."""
    match=matcher().SceneMatcher(frame);hits={}
    for rid,region,path,pixels in templates(records,snapshot,skip=hits):
        result=match.locate_pixels(pixels)
        if result.get('accepted'):
            hits[rid]={'region_ref':rid,'name':region['name'],'bbox':result['box'],'score':result['score']}
    return list(hits.values())


def normalize(records,snapshot,frame,reply):
    """Resolve unique identity from pixels or complete, corroborated inventories.

    Approximate crops alone remain model evidence, not identity decisions.
    Raw model output is never edited. Crop positions are used only to extract
    the currently observed region, not compared with historical coordinates.
    """
    normalized=deepcopy(reply);audit=[]
    if not frame or not Path(frame).is_file() or not reply.get('regions'):return normalized,audit
    # Once behavior disproved sharing, pixels cannot decide these identities.
    known=[item for item in templates(records,snapshot) if not item[1].get('distinct_regions')]
    if not known:return normalized,audit
    with Image.open(frame) as image:scene=image.convert('RGB')
    for index,proposal in enumerate(normalized['regions']):
        if proposal.get('name')==(normalized.get('source_region_split') or {}).get('name'):continue
        if proposal.get('previous_name') or not isinstance(image_policy.admitted_box(proposal),dict):continue
        box=proposal['bbox']
        if not all(k in box for k in ('left','top','right','bottom')):continue
        crop=np.asarray(scene.crop(tuple(box[k] for k in ('left','top','right','bottom'))))
        matches={rid for rid,_,_,pixels in known if np.array_equal(pixels,crop)}
        evidence='identical_region_pixels'
        if not matches and proposal.get('controls_complete') is True:
            matches=control_matches(records,snapshot,known,crop,proposal,normalized.get('controls',[]),index)
            evidence='complete_controls_and_region_appearance'
        if not matches:continue
        if len(matches)!=1:
            audit.append({'proposal':index,'status':'ambiguous','regions':sorted(matches)});continue
        rid=matches.pop();region=records[rid]
        # The public schema remains names-only. Duplicate names need the existing
        # correction path, rather than inventing an ambiguous previous_name.
        if sum(r['name']==region['name'] for r in records.values())!=1:continue
        proposal['previous_name']=region['name'];proposal['name']=region['name']
        if 'identity' in proposal:
            proposal.update(identity='same',identity_evidence=evidence)
        for control in normalized.get('controls',[]):
            if control.get('region_index')!=index or control.get('previous_name'):continue
            same=[c for c in region['controls'].values() if c['name']==control.get('name')]
            if len(same)==1:
                control['previous_name']=same[0]['name']
                if 'identity' in control:control.update(identity='same',identity_evidence=evidence)
        audit.append({'proposal':index,'status':'reused','region':rid,'evidence':evidence})
    return normalized,audit


def for_request(run,request,reply):
    spec=importlib.util.spec_from_file_location('update_discovery',Path(__file__).with_name('discovery_step.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    snapshot,records,_=module.load(run)
    images=request.get('screenshots',[])
    normalized,audit=normalize(records,snapshot,Path(run)/images[-1] if images else None,reply)
    audit.extend(reuse_list_roles(records,normalized))
    return normalized,audit


def extend_schema(schema,required=False):
    schema['properties']['regions']['description']='按功能区而非整窗输出。标签栏控制职责不同的可替换内容时，分别列公共导航/操作区和当前内容区，即使本轮只识别区块。'
    schema['properties']['regions']['items']['properties']['previous_name']['description']='仅范围和职责均对应旧区块时复用；从旧整窗拆出的公共区或内容区按本轮schema填写空值，不能冒用整窗身份。'

    schema['properties']['regions']['items']['properties']['task_review_reason']={'type':'string','description':'仅出现已有任务未覆盖且有信息价值的功能、参数范围、精度或适用约束问题时说明变化；新动作方式本身不构成补查理由；本轮任务对象重新可见、尚未执行或尚待反馈不需要重提任务，填空字符串'}
    if required:
        item=schema['properties']['regions']['items']
        item['required']=list(dict.fromkeys(item['required']+['task_review_reason','controls_complete']))
    schema['properties']['regions']['items']['properties']['controls_complete']={
        'type':'boolean','description':'本次已列出该区块全部可见控件，非增量、非局部批次；未确认时false'}
    return schema


def signature(control,observation=None):
    observation=observation or control
    return (control.get('name',''),observation.get('text',''),
            observation.get('icon_appearance',observation.get('icon_description','')))


def control_matches(records,snapshot,known,crop,proposal,controls,index):
    """Complete control sets plus regional appearance; no absolute positions.

    Completeness is explicit, never inferred from an empty/partial model list.
    Region appearance is supporting evidence so shared OK/Cancel labels alone
    do not equate unrelated dialogs. Approximate identity remains conservative.
    """
    current=[c for c in controls if c.get('region_index')==index]
    if not current or any(c.get('list_group') for c in current):return set()
    signatures=[signature(c) for c in current]
    if len(set(signatures))!=len(signatures):return set()
    match=matcher();hits=set()
    for rid,region,path,pixels in known:
        observations=[o for o in region.get('observations',[]) if o.get('controls_complete') is True
                      and (Path(snapshot)/'regions'/rid/o.get('image','')).resolve()==path]
        if not observations:continue
        call=observations[-1].get('evidence',{}).get('source_call')
        old=[]
        for c in region.get('controls',{}).values():
            obs=next((o for o in reversed(c.get('observations',[])) if o.get('evidence',{}).get('source_call')==call),None)
            if obs is not None:old.append((c,obs))
        if sorted(signature(c,o) for c,o in old)!=sorted(signatures):continue
        # Same region proportions and structure, allowing rendering/state changes.
        if pixels.shape!=crop.shape:continue
        result=match._search(pixels,crop)
        if not result.get('accepted'):continue
        # Verify the relative arrangement of corresponding controls using saved
        # crops, so an unordered bag of shared labels does not establish identity.
        consistent=True
        box=proposal['bbox'];height,width=crop.shape[:2]
        for control in current:
            c,obs=next((c,o) for c,o in old if signature(c,o)==signature(control))
            old_path=Path(snapshot)/'regions'/rid/obs.get('image','')
            current_box=image_policy.admitted_box(control)
            if not image_policy.usable(obs) or not old_path.is_file() or not current_box:consistent=False;break
            with Image.open(old_path) as image:template=np.asarray(image.convert('RGB'))
            position=match._search(template,pixels)
            if not position.get('accepted'):consistent=False;break
            l,t,r,b=position['box']
            cx=(current_box['left']+current_box['right'])/2-box['left']
            cy=(current_box['top']+current_box['bottom'])/2-box['top']
            if abs(cx-(l+r)/2)>width*.05 or abs(cy-(t+b)/2)>height*.05:consistent=False;break
        if consistent:hits.add(rid)
    return hits


def prepare(run,request,reply):
    """Return derived input/candidate plus audit; never mutate the saved reply."""
    request=deepcopy(request)
    normalized,audit=for_request(run,request,reply)
    ctx=request.get('discovery_context')
    if ctx is not None:
        spec=importlib.util.spec_from_file_location('identity_discovery',Path(__file__).with_name('discovery_step.py'))
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        _,records,_=module.load(run)
        for hit in audit:
            if hit['status']!='reused':continue
            rid=hit['region'];region=records[rid]
            ctx['region_names'][region['name']]=rid
            for control in normalized.get('controls',[]):
                if control.get('region_index')!=hit['proposal'] or not control.get('previous_name'):continue
                ids=[cid for cid,c in region['controls'].items() if c['name']==control['previous_name']]
                if len(ids)==1:ctx['control_names'][control['previous_name']]=ids[0]
    return request,normalized,audit


def reuse_list_roles(records,reply):
    """A named representative is a list role, not the current row's data value."""
    audit=[]
    for c in reply.get('controls',[]):
        if c.get('previous_name') or not c.get('list_group') or 'identity' in c:continue
        i=c.get('region_index')
        if not isinstance(i,int) or not 0<=i<len(reply.get('regions',[])):continue
        p=reply['regions'][i]
        owners=[(rid,r) for rid,r in records.items() if p.get('previous_name')==r['name']]
        if len(owners)!=1:continue
        rid,r=owners[0];matches=[(cid,old) for cid,old in r['controls'].items() if old['name']==c.get('name')]
        if len(matches)!=1:continue
        cid,old=matches[0];c['previous_name']=old['name']
        audit.append({'proposal':i,'status':'list_role_reused','region':rid,'control':cid,'evidence':'same_named_list_role_in_confirmed_region'})
    return audit
