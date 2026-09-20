"""Adapt Region records to the existing framework's control-anchor recall."""
import importlib.util
from pathlib import Path

def scoring():
 spec=importlib.util.spec_from_file_location('original_recall',Path(__file__).with_name('original_region_recall.py'))
 m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def anchors(names):
 return [{'action':'','scope':'','direction':'','target':name,'element':name} for name in names if name]

def shortlist(records, observed, neighbors):
 score=scoring()._candidate_recall_score;result={}
 for i,current in enumerate(observed['regions']):
  controls=[c['text'] or c['icon_appearance'] for c in observed['controls'] if c['region_index']==i]
  parent=current.get('parent_index');summary=current['description']
  if parent is not None:summary=observed['regions'][parent]['description']+' '+summary
  candidates=[]
  for rid,known in records.items():
   parent=records.get(known.get('parent_region'),{})
   similarity=score(left_name=current['name'],left_summary=summary,left_operations=anchors(controls),
       right_name=known['name'],right_summary=(parent.get('description','')+' '+known['description']).strip(),
       right_operations=anchors([c['name'] for c in known['controls'].values()]))
   if similarity>=.32:candidates.append((rid,similarity))
  candidates.sort(key=lambda x:(x[0] not in neighbors,-x[1],x[0]))
  result[i]=[rid for rid,_ in candidates[:2]]
 return result
