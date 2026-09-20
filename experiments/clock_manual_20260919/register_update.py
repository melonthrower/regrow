"""Register an observed action update without model/GUI calls.

Reads an existing evidence graph and action receipt. Publishes immutable Region
snapshots, then atomically replaces the small current-snapshot pointer. This is
registration, not a device runner or cross-application identity resolver.
"""
import argparse
from copy import deepcopy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile


def sibling(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name+'.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    return json.loads(path.read_text())


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')


def unique(items, name, get_name):
    matches = [item for item in items if get_name(item) == name]
    if len(matches) != 1:
        raise ValueError(f'unknown or ambiguous name: {name}')
    return matches[0]


def label(control):
    p = control['proposal']
    return p.get('text') or p.get('icon_appearance') or ''


def rebase(value, old_base, new_base):
    """Only path-bearing evidence fields; never rewrite descriptive text."""
    keys = {'crop','control_crop','icon_crop','before_image','after_image','evidence_dir','image','source_image'}
    if isinstance(value, list):
        return [rebase(v, old_base, new_base) for v in value]
    if not isinstance(value, dict):
        return value
    return {k:os.path.relpath(old_base/v, new_base) if k in keys and isinstance(v,str) and v
            else rebase(v, old_base, new_base) for k,v in value.items()}


def commit_update(root, run, graph_ref, call_ref, attempt_ref):
    root, run = Path(root), Path(run).resolve()
    graph = read(run/graph_ref)
    reply = read(run/f'calls/{call_ref}/response.json')
    receipt = read(run/f'action_attempts/{attempt_ref}/receipt.json')
    branch = sibling('update_step').route_update(root, reply, receipt)
    if branch['status'] != 'validated_candidate':
        raise ValueError('execution is not confirmed; no exploration update committed')
    edges = [e for e in graph['action_edges'] if e['attempt']==attempt_ref]
    if len(edges)>1:
        raise ValueError('duplicate action identities in source graph')
    if edges:
        edge = deepcopy(edges[0])
    else:
        # A new action needs no pre-created graph edge or prior model result.
        binding=read(run/f'action_attempts/{attempt_ref}/binding.json')
        dispatch=read(run/f'action_attempts/{attempt_ref}/dispatch.json')
        images=read(run/f'calls/{call_ref}/request.json')['screenshots']
        if (binding.get('status')!='matched' or len(images)!=2
                or dispatch.get('source_region')!=binding['region_ref']
                or dispatch.get('source_control')!=binding['control_ref']):
            raise ValueError('action binding, dispatch and update images do not agree')
        if not all((run/p).is_file() for p in images):
            raise ValueError('missing action evidence image')
        edge={'attempt':attempt_ref,'source_region':binding['region_ref'],'source_control':binding['control_ref'],
              'before_observation':binding['observation_ref'],'after_observation':f'update:{call_ref}',
              'before_image':images[0],'after_image':images[1],'selection_call':dispatch['source_call'],
              'result_call':call_ref,'delivery':'executed_receipt_zero'}
    source, control = edge['source_region'], edge['source_control']
    if not any(o['id']==edge['before_observation'] for o in graph['observations']):
        raise ValueError('source observation is missing')
    payload = {'graph':graph,'reply':reply,'receipt':receipt,'call':call_ref,'attempt':attempt_ref}
    if not edges:
        payload['edge']=edge
    digest = hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    snapshot_ref = f'knowledge_snapshots/{attempt_ref}-{call_ref}-{digest[:12]}'
    snapshot = run/snapshot_ref
    pointer = {'snapshot':snapshot_ref,'update_call':call_ref,'attempt':attempt_ref,'sha256':digest}
    current = run/'knowledge_current.json'
    parent_snapshot = read(current)['snapshot'] if current.exists() else None
    if snapshot.exists():
        if read(snapshot/'runtime_state.json')['update_digest'] != digest:
            raise ValueError('snapshot collision')
        saved_parent = read(snapshot/'source.json').get('parent_snapshot')
        if parent_snapshot == saved_parent:
            tmp_pointer=run/'knowledge_current.pending.json'
            write_json(tmp_pointer,pointer)
            os.replace(tmp_pointer,current)
        return pointer  # Never roll back a newer current pointer on old replays.

    if current.exists():
        prior = run/read(current)['snapshot']
        records = {}
        for p in (prior/'regions').glob('*/region.json'):
            r = read(p);ref = r['id']
            records[ref] = rebase(r,p.parent,snapshot/f'regions/{ref}')
    else:
        records = {}
        for ref, view in sibling('stepwise_flow').region_records(graph).items():
            raw = view['region']
            r = {'id':ref,'description':raw['proposal'].get('description',''),
                 'recognition':raw,'controls':{c['id']:c for c in view['controls']},
                 'functions':{},'actions':{},'transitions':view['transitions'],
                 'reached_by':view['reached_by'],
                 'history':{'observations':view['observations'],'region_changes':view['background_observations'],'updates':[]},
                 'exploration':{'entries':{},'remaining_controls':[], 'completion':'not_assessed'}}
            for e in graph['action_edges']:
                if e['source_region']==ref:
                    a=deepcopy(e);a['result']=a.pop('model_result',{})
                    a['evidence_dir']=f"action_attempts/{e['attempt']}/"
                    r['actions'][e['attempt']]=a
            records[ref]=rebase(r,run,snapshot/f'regions/{ref}')

    if source not in records or control not in records[source]['controls']:
        raise ValueError('action source control is missing from its Region')
    owner = records[source]
    source_name = owner['recognition']['proposal']['name']
    working = unique(records.values(),reply['working_context']['region_name'],lambda r:r['recognition']['proposal']['name'])
    if working['id']!=source or not reply['working_context']['preserve_record']:
        raise ValueError('working Region changed or was discarded without an accepted mapping')
    selected = unique(owner['controls'].values(),reply['exploration_update']['entry_name'],label)
    if selected['id']!=control:
        raise ValueError('entry update does not match the actual action source')
    remaining = [unique(owner['controls'].values(),n,label)['id'] for n in reply['exploration_update']['remaining_entries']]
    if len(remaining)!=len(set(remaining)):
        raise ValueError('duplicate remaining entries')
    for item in reply['previous_regions']:
        r = unique(records.values(),item['name'],lambda r:r['recognition']['proposal']['name'])
        r['history']['region_changes'].append({'update_call':call_ref,'state':item['state'],'evidence':item['evidence']})

    # Materialize new/changed model candidates; exact previous names only.
    # Unknown or ambiguous identities stop publication instead of guessing.
    next_r=max([int(k[1:]) for k in records]+[0])+1
    next_c=max([int(k[1:]) for r in records.values() for k in r['controls']]+[0])+1
    region_refs=[]
    for i,p in enumerate(reply['regions']):
        if p['parent_index'] is not None and not (0<=p['parent_index']<len(reply['regions']) and p['parent_index']!=i):
            raise ValueError('invalid parent Region index')
        if p['previous_name']:
            r=unique(records.values(),p['previous_name'],lambda r:r['recognition']['proposal']['name'])
            ref=r['id']
        else:
            ref=f'r{next_r:04d}';next_r+=1
            r={'id':ref,'controls':{},'functions':{},'actions':{},'transitions':[],'reached_by':[],
               'history':{'observations':[],'region_changes':[],'updates':[]},
               'exploration':{'entries':{},'remaining_controls':[],'completion':'not_assessed'}}
            records[ref]=r
        r['description']=p['description']
        r['recognition']={'id':ref,'proposal':deepcopy(p),'source_call':call_ref,'identity_verified':False}
        region_refs.append(ref)
    if len(set(region_refs))!=len(region_refs):
        raise ValueError('same Region reported twice')
    for i,p in enumerate(reply['regions']):
        records[region_refs[i]]['parent_region'] = region_refs[p['parent_index']] if p['parent_index'] is not None else None
    for i,p in enumerate(reply['controls']):
        if not 0<=p['region_index']<len(region_refs):raise ValueError('invalid control owner index')
        r=records[region_refs[p['region_index']]]
        if p['previous_name']:
            c=unique(r['controls'].values(),p['previous_name'],label);ref=c['id']
        else:
            ref=f'c{next_c:04d}';next_c+=1
        r['controls'][ref]={'id':ref,'owner_ref':r['id'],'proposal':deepcopy(p),'source_call':call_ref,'status':'model_proposal'}

    a=rebase(edge,run,snapshot/f'regions/{source}')
    a.pop('model_result',None)
    a.update(result=deepcopy(reply['action_result']),result_call=call_ref,
             evidence_dir=os.path.relpath(run/f'action_attempts/{attempt_ref}',snapshot/f'regions/{source}'),
             after_interactive_region_proposals=region_refs)
    owner['actions'][attempt_ref]=a
    # Re-evaluation replaces the derived edges for this attempt, not its evidence.
    for r in records.values():
        r['transitions']=[e for e in r['transitions'] if e['attempt']!=attempt_ref]
        r['reached_by']=[e for e in r['reached_by'] if e['attempt']!=attempt_ref]
    before=next(o for o in graph['observations'] if o['id']==edge['before_observation'])
    changed={p['name'] for p in reply['previous_regions'] if p['state']=='changed_interactive'}
    if reply['action_result']['exception']=='none':
        for target in region_refs:
            name=records[target]['recognition']['proposal']['name']
            if target not in before['region_refs'] or name in changed:
                relation={'source_region':source,'source_control':control,'target_region':target,'attempt':attempt_ref,
                          'relation':'observed_interactive_candidate','result_call':call_ref,'identity_verified':False}
                owner['transitions'].append(relation)
                records[target]['reached_by'].append({'source_region':source,'source_control':control,'attempt':attempt_ref})
    owner['history']['updates'].append({'call':call_ref,'attempt':attempt_ref,'digest':digest})
    owner['exploration'].update(remaining_controls=remaining,completion=reply['exploration_update']['region_completion'],
                                source_call=call_ref,summary=reply['exploration_update']['outcome'])
    for r in records.values():
        for ref,c in r['controls'].items():
            attempts=[k for k,a in r['actions'].items() if a['source_control']==ref]
            c['action_refs']=attempts
            entry=r['exploration']['entries'].setdefault(ref,{})
            entry.update(status='attempted' if attempts else 'no_record',attempts=attempts)
            if r['id']==source and ref==control:
                entry.update(latest_result=attempt_ref,description=reply['exploration_update']['outcome'])
    state={'update_status':'committed','update_digest':digest,'source_call':call_ref,'attempt':attempt_ref,
           'working_region':source,'interactive_regions':region_refs,'last_action_result':{'region':source,'action':attempt_ref},
           'next_action_mode':branch['next_action_mode'],'reason':branch['reason'],
           'handoff_summary':reply['handoff_summary'],'phase':'ready_for_next_action',
           'execution_status':'not_started'}

    snapshot.parent.mkdir(parents=True,exist_ok=True)
    temp=Path(tempfile.mkdtemp(prefix='.pending-',dir=snapshot.parent))
    try:
        # Existing images remain referenced. New reliable boxes are saved below
        # their Region, with source metadata in that same Region JSON.
        def crop(r, name, box):
            if box is None:return None
            from PIL import Image
            source_image=run/edge['after_image']
            with Image.open(source_image) as image:
                xy=[box[k] for k in ('left','top','right','bottom')]
                if not (0<=xy[0]<xy[2]<=image.width and 0<=xy[1]<xy[3]<=image.height):
                    raise ValueError('crop box outside source frame')
                relative=f'images/{call_ref}/{name}.png';dest=temp/f"regions/{r['id']}"/relative
                dest.parent.mkdir(parents=True,exist_ok=True);image.crop(xy).save(dest)
            return {'image':relative,'bbox':box,'source_image':os.path.relpath(source_image,snapshot/f"regions/{r['id']}"),'source_call':call_ref}
        for ref in region_refs:
            r=records[ref];r['recognition']['visual']=crop(r,'region',r['recognition']['proposal']['bbox'])
            for cid,c in r['controls'].items():
                if c.get('source_call')==call_ref:
                    c['visual']=crop(r,cid,c['proposal']['bbox'])
                    c['icon_visual']=crop(r,cid+'_icon',c['proposal']['icon_bbox'])
        for ref,r in records.items():write_json(temp/f'regions/{ref}/region.json',r)
        write_json(temp/'runtime_state.json',state)
        write_json(temp/'source.json',{'graph':graph_ref,'call':call_ref,'attempt':attempt_ref,'digest':digest,'parent_snapshot':parent_snapshot})
        os.replace(temp,snapshot)
        tmp_pointer=run/'knowledge_current.pending.json'
        write_json(tmp_pointer,pointer)
        os.replace(tmp_pointer,current)
    except BaseException:
        if temp.exists():shutil.rmtree(temp)  # Only this invocation's unpublished staging directory.
        raise
    return pointer


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('run',type=Path);p.add_argument('graph');p.add_argument('call');p.add_argument('attempt')
    a=p.parse_args()
    print(json.dumps(commit_update(Path(__file__).parent,a.run,a.graph,a.call,a.attempt),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
