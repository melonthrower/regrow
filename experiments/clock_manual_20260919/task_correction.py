"""Bounded correction of uncommitted task proposals; no GUI or history editing."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import jsonschema

# Use sibling loader to keep direct CLI and isolated experiment imports aligned.
import importlib.util
_spec=importlib.util.spec_from_file_location('correction_tasks',Path(__file__).with_name('region_tasks.py'))
_tasks=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(_tasks)
commit_plan=_tasks.commit_plan


def request(root, original, rejected, error, history):
    path=Path(root)/'遍历prompt/纠错/任务登记纠正.prompt'
    fields={'reason':{'type':'string'},'resolution':{'type':'string','enum':['revise','rediscover','blocked']},
            'proposal':{'anyOf':[deepcopy(original['response_schema']),{'type':'null'}]}}
    schema={'type':'object','properties':fields,'required':list(fields),'additionalProperties':False}
    dynamic={'原任务要求':original['system_prompt'],'相关区块与任务':json.loads(original['user_prompt']),
             '被拒绝回复':rejected,'校验错误':error,'本次修复历史':history,'动作情况':'本轮尚未执行动作'}
    text=json.dumps(dynamic,ensure_ascii=False,indent=2)
    return {**original,'role':'task_correction','stage':'task_correction','system_prompt':path.read_text(),
            'user_prompt':text,'dynamic_prompt':text,'response_schema':schema,
            'fixed_parts':[{'path':'纠错/任务登记纠正.prompt','text':path.read_text()}]}


def rediscover(run, q, reason):
    """One inspection per unchanged frame/Region/action; guard survives resume."""
    discovery=_tasks.helper('discovery_step');_,_,state=discovery.load(run)
    frame=str((Path(run)/q['screenshots'][0]).resolve());rid=q['source']['region']
    key=hashlib.sha256(Path(frame).read_bytes()+json.dumps([rid,state.get('last_action_result')],sort_keys=True).encode()).hexdigest()
    if key in state.get('task_reinspection',[]):return False
    def mutate(records,state,snapshot,temp):
        state.setdefault('task_reinspection',[]).append(key)
        state.update(next_action_mode='discover',phase='awaiting_discovery',pending_frame=frame,
                     inspection_region=rid,reason='task_registration_needs_observation',
                     correction_context=reason)
        state.pop('required_control',None);state.pop('discovery_mode',None)
    discovery.publish(run,'task-inspection-'+key[:12],mutate)
    return True


def run(root,run,q,call,audit):
    """At most two repair calls within the caller's existing HTTP allowance."""
    reg=_tasks.helper('register_update');history=[];seen=set();original=deepcopy(q)
    def save(status):reg.write_json(audit,{'status':status,'stage':'task_proposal','history':history})
    for turn in range(3):
        ref,reply=call(q)  # Transport errors are not semantic registration errors.
        candidate=reply
        try:
            if turn:
                repeated=reply.get('proposal') if isinstance(reply,dict) else None
                if repeated is not None and json.dumps(repeated,sort_keys=True,ensure_ascii=False) in seen:
                    history.append({'call':ref,'error':'unchanged rejected proposal'});save('correction_blocked');return 'correction_blocked'
                jsonschema.validate(reply,q['response_schema'])
                if not reply['reason'].strip():raise ValueError('correction reason is empty')
                resolution=reply['resolution'];candidate=reply['proposal']
                if (resolution=='revise')!=(candidate is not None):raise ValueError('only revise carries a proposal')
                if resolution!='revise':
                    history.append({'call':ref,'resolution':resolution,'reason':reply['reason']})
                    status='rediscover' if resolution=='rediscover' and rediscover(run,original,reply['reason']) else 'correction_blocked'
                    save(status);return status
            fingerprint=json.dumps(candidate,sort_keys=True,ensure_ascii=False)
            if fingerprint in seen:
                history.append({'call':ref,'error':'unchanged rejected proposal'});save('correction_blocked');return 'correction_blocked'
            seen.add(fingerprint)
            commit_plan(root,run,ref)
            history.append({'call':ref,'result':'registered'});save('registered');return 'registered'
        except (ValueError,jsonschema.ValidationError) as error:
            message=(str(list(error.absolute_path))+': '+error.message) if isinstance(error,jsonschema.ValidationError) else str(error)
            # A stale observation is not repairable from the same snapshot.
            history.append({'call':ref,'error':message})
            save('correcting')
            if message=='task inventory belongs to an old observation':break
            q=request(root,original,candidate,message,history)
    save('correction_blocked');return 'correction_blocked'
