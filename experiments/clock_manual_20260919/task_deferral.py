"""Isolate local repair gaps using existing blocked tasks and observed routes."""
from copy import deepcopy
from pathlib import Path
import importlib.util


def helper(name):
    spec=importlib.util.spec_from_file_location(name,Path(__file__).with_name(name+'.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def pending_tasks(region):
    blocked={t.get('control') for t in region.get('tasks',{}).values() if t.get('status')=='blocked' and t.get('control')}
    return [(n,t) for n,t in region.get('tasks',{}).items()
            if t.get('status')=='pending' and t.get('handling')=='explore' and t.get('control') not in blocked]


def choose(records,state):
    """Prefer other observed local entries, then shortest verified outbound route."""
    if state.get('next_action_mode')!='explore' or not state.get('observation'):return None
    refs=state['interactive_regions'];visible=set(state['observation']['control_refs'])
    ordered=sorted(refs,key=lambda r:r!=state.get('working_region'))
    for rid in ordered:
        names=[n for n,t in pending_tasks(records[rid]) if t.get('control') is None or t['control'] in visible]
        if names:return {'region':rid,'task':names[0],'route':[]}
    choices=[];flow=helper('stepwise_flow')
    for rid,r in records.items():
        if rid in refs or not pending_tasks(r):continue
        path=flow.shortest_known_path(records,state,rid)
        if path:choices.append({'region':rid,'task':pending_tasks(r)[0][0],'route':path})
    return min(choices,key=lambda c:len(c['route'])) if choices else None


def defer(run,job,reason):
    """Return None when the failure cannot be isolated without trusting new facts."""
    if job.get('attempt') or job.get('requires_observation') or (Path(run)/'execution_pending.json').exists():return None
    stage=job['stage']
    if stage not in ('action','task_proposal','function_registration'):return None
    discovery=helper('discovery_step');_,records,state=discovery.load(run)
    q=job['request'];source=q.get('source',{});rid=source.get('task_region') or source.get('region')
    obs=state.get('observation') or {}
    if (rid not in records or state.get('next_action_mode')!='explore' or rid not in state.get('interactive_regions',[])
            or source.get('observation')!=obs.get('id') or state.get('exception','none')!='none'
            or obs.get('foreground',{}).get('exception','none')!='none'):return None
    name=source.get('task_name')
    if stage=='action' and (name not in records[rid].get('tasks',{}) or records[rid]['tasks'][name].get('status')!='pending'):return None
    episode=job['path'];decision={}
    def mutate(records,state,snapshot,temp):
        region=records[rid]
        evidence={'reason':reason,'episode':episode,'observation':obs['id'],'source_call':job.get('call')}
        if stage=='action':
            task=region['tasks'][name]
            task.update(status='blocked',deferral={**evidence,'retry_when':'new_localized_control_observation'})
            if state.get('active_task')=={'region':rid,'name':name}:state.pop('active_task',None)
        else:
            region.setdefault('registration_gaps',{})[stage]=evidence
        selection=choose(records,state)
        if selection:
            state['working_region']=selection['region'];state.pop('active_task',None)
            if selection['route']:state['deferred_routing_target']=selection['region']
            else:state.pop('deferred_routing_target',None)
        decision.update(region=rid,task=name,stage=stage,next=selection,reason=reason)
    discovery.publish(run,'defer-'+Path(episode).parent.name,mutate)
    return decision


def resume_localized(records,refs,call):
    """Only a newly accepted control crop can release a repair-deferred task."""
    for rid in refs:
        region=records[rid]
        for task in region.get('tasks',{}).values():
            if task.get('status')!='blocked' or task.get('handling')!='explore' or not task.get('deferral'):continue
            control=region['controls'].get(task.get('control'),{});observations=control.get('observations',[])
            if not observations:continue
            latest=observations[-1]
            if latest.get('image') and latest.get('evidence',{}).get('source_call')==call:
                task['status']='pending';task['deferral']['resumed_by']=call
        # New localized knowledge can reopen a failed inventory; repeating the same job cannot.
        if any(c.get('observations') and c['observations'][-1].get('image') and
               c['observations'][-1].get('evidence',{}).get('source_call')==call for c in region['controls'].values()):
            gap=region.get('registration_gaps',{}).get('task_proposal')
            if gap:gap['recheck_after']=call
