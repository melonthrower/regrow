"""Bounded work-Region matching; wider lookup uses Region images and few anchors."""
from pathlib import Path
import importlib.util

ANCHORS=3
CONTROL_BATCH=8
CANDIDATES=8

def matcher():
 s=importlib.util.spec_from_file_location('local_image_match',Path(__file__).with_name('image_match.py'))
 m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
 def locate(template,scene):
  if not isinstance(scene,tuple):return m.locate(template,scene)
  from PIL import Image
  import numpy as np
  path,box=scene
  with Image.open(template) as im:reference=np.asarray(im.convert('RGB'))
  with Image.open(path) as im:surface=np.asarray(im.convert('RGB').crop(box))
  result=m._search(reference,surface)
  # One boundary: every outward box uses the full screenshot, including alternatives.
  for item in [result,*result.get('candidates',[])]:
   if item.get('box'):item['box']=[v+box[i%2] for i,v in enumerate(item['box'])]
  return result
 return locate

def image(item):
 return next((v['image'] for v in reversed(item['observations']) if v.get('image')),None)

def plan(records,focus,frame,*,force_relocate=False,required_control=None,offset=0,locate=None):
 locate=locate or matcher();cache={};attempts=[]
 def match(path,scene=frame):
  if not path:return {'accepted':False,'reason':'missing_image'}
  key=(str(path),str(scene))
  if key not in cache:
   try:cache[key]=locate(path,scene)
   except (FileNotFoundError,OSError):cache[key]={'accepted':False,'reason':'missing_image'}
   attempts.append({'image':str(path),'scene':str(scene),'result':cache[key]})
  return cache[key]
 def region(rid):
  r=records[rid];representative=image(r);whole=match(representative);hits=[]
  if not whole['accepted']:
   seen=set()
   for cid,c in r['controls'].items():
    path=image(c)
    if not path or path in seen:continue
    seen.add(path)
    hit=match(path)
    if hit['accepted']:
     box=hit['box'];x,y=(box[0]+box[2])/2,(box[1]+box[3])/2
     # Several templates matching the same button are only one anchor.
     if not any(abs(x-(h['box'][0]+h['box'][2])/2)<8 and abs(y-(h['box'][1]+h['box'][3])/2)<8 for h in hits):
      hits.append({'control':cid,**hit})
    if len(seen)>=ANCHORS:break
  # Multiple distinct matches support recall; only a consistent displacement
  # relative to the old Region image supports the local shortcut.
  consistent=False
  if len(hits)>=2 and representative:
   shifts=[];boxes=[]
   for hit in hits:
    old=match(image(r['controls'][hit['control']]),representative)
    if not old['accepted']:continue
    a,b=hit['box'],old['box'];center=lambda x:((x[0]+x[2])/2,(x[1]+x[3])/2)
    x,y=center(a);u,v=center(b)
    if any(abs(x-p)<8 and abs(y-q)<8 for p,q in boxes):continue
    boxes.append((x,y));shifts.append((x-u,y-v))
   consistent=len(shifts)>=2 and max(x for x,y in shifts)-min(x for x,y in shifts)<=20 and max(y for x,y in shifts)-min(y for x,y in shifts)<=20
  bounds=whole.get('box') if whole['accepted'] else None
  if consistent:
   from PIL import Image
   try:
    with Image.open(representative) as im:w,h=im.size
    with Image.open(frame) as im:fw,fh=im.size
    x=round(sum(a for a,b in shifts)/len(shifts));y=round(sum(b for a,b in shifts)/len(shifts))
    bounds=[max(0,x),max(0,y),min(fw,x+w),min(fh,y+h)]
   except OSError:consistent=False
  return {'region':rid,'whole':whole,'anchors':hits,'bounds':bounds,'strong':whole['accepted'] or consistent}
 local=region(focus) if focus in records and not force_relocate else None
 foreground_check=None
 if local and local['strong'] and local.get('bounds'):
  # Only inspect known outgoing Region crops, not the app-wide control library.
  destinations=list(dict.fromkeys(e.get('target_region') for e in records[focus].get('transitions',[])))
  a=local['bounds']
  for rid in destinations[:4]:
   if rid not in records or rid==focus:continue
   hit=match(image(records[rid]));b=hit.get('box')
   if hit.get('accepted') and b and a[0]<=b[0]<b[2]<=a[2] and a[1]<=b[1]<b[3]<=a[3] and (b[2]-b[0])*(b[3]-b[1])<.85*(a[2]-a[0])*(a[3]-a[1]):
    foreground_check={'region':rid,'box':b,'reason':'已知独立目的区块出现在目标范围内，需先核对前景，不能直接把其控件归入目标'}
    break
 if local and local['strong'] and not foreground_check:
  ids=list(records[focus]['controls'])
  chosen=[required_control] if required_control in ids else ids[offset:offset+CONTROL_BATCH]
  surface=(frame,tuple(local['bounds']))
  controls=[{'control':cid,'match':match(image(records[focus]['controls'][cid]),surface)} for cid in chosen]
  return {'mode':'local','focus':focus,'focus_status':'candidate','regions':[local],'controls':controls,'next_offset':offset+len(chosen),
          'unchecked_controls':max(0,len(ids)-offset-len(chosen)),'attempts':attempts}
 candidates=[];weak=[];focus_candidate=None
 for rid in records:
  candidate=local if local and rid==focus else region(rid)
  if rid==focus:focus_candidate=candidate
  if candidate['strong'] or candidate['anchors']:candidates.append(candidate)
  elif 'score' in candidate['whole']:weak.append(candidate)
 # A just-partitioned Region can have reliable control crops but no whole crop.
 # Rank that evidence for recall without claiming a Region boundary/locality.
 candidates.sort(key=lambda c:(not c['strong'],-len(c['anchors']),
     -max([h.get('score',0) for h in c['anchors']]+[c['whole'].get('score',0)])))
 # Failed exact positioning is not evidence of a new identity. Recall a small
 # ranked set for model verification, without promoting it to a visual match.
 weak.sort(key=lambda c:-c['whole'].get('score',0))
 if focus_candidate:
  candidates=[c for c in candidates if c['region']!=focus]
  candidates.insert(0,focus_candidate)
 weak=[c for c in weak if c['region']!=focus]
 candidates.extend(weak[:min(3,max(0,CANDIDATES-len(candidates)))])
 return {'foreground_check':foreground_check,'mode':'relocate','focus':focus,'focus_status':'unconfirmed','regions':candidates[:CANDIDATES],
         'controls':[],'omitted_candidates':max(0,len(candidates)-CANDIDATES),'attempts':attempts}
