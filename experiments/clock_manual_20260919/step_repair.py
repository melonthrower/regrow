"""Persistent, bounded repair at stage acceptance boundaries. No GUI dispatch."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import uuid
import subprocess
import jsonschema
import importlib.util


def helper(name):
    spec=importlib.util.spec_from_file_location(name,Path(__file__).with_name(name+'.py'))
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def read(path):return json.loads(Path(path).read_text())

def diagnostic(error):
    if hasattr(error,'report'):return error.report
    if isinstance(error,jsonschema.ValidationError):return '/'.join(map(str,error.absolute_path))+': '+error.message
    return str(error)


def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n');os.replace(tmp,path)


class Paused(Exception):
    def __init__(self,status,reason):self.status=status;self.reason=reason;super().__init__(reason)


def submission(run,ref):
    """Resolve a corrected candidate without modifying the actual model artifacts."""
    folder=Path(run)/'calls'/ref;q=read(folder/'request.json');reply=read(folder/'response.json')
    if q.get('role')=='step_correction':
        jsonschema.validate(reply,q['response_schema'])
        normalized=folder/'effective_candidate.json'
        if reply['resolution']=='edit_record' and normalized.exists():
            return read(folder/'effective_request.json'),read(normalized)
        if reply['resolution']!='revise' or reply['proposal'] is None:raise ValueError('not a revised candidate')
        effective=folder/'effective_request.json'
        return (read(effective) if effective.exists() else deepcopy(q['original_request'])),deepcopy(reply['proposal'])
    return q,reply


def pending(run,pointer_name='pending_step.json'):
    pointer=Path(run)/pointer_name
    if not pointer.exists():return None
    job=read(Path(run)/read(pointer)['episode'])
    return job


def reopen_blocked(run,frame):
    """A new run may reobserve an unexecuted blocked proposal, keeping its audit."""
    job=pending(run)
    if not job or job['status']!='blocked' or job.get('attempt'):return False
    if job['stage'] not in ('action','discovery','task_proposal','function_registration'):return False
    if any((Path(run)/p).exists() for p in ('execution_pending.json','visual_navigation_pending.json')):return False
    helper('discovery_step').await_discovery(run,str(Path(frame).resolve()),'blocked-'+Path(job['path']).parent.name)
    job.update(status='superseded_by_observation',resume_frame=str(Path(frame).resolve()))
    atomic(Path(run)/job['path'],job)
    (Path(run)/'pending_step.json').unlink()
    return True


def request(root,job,context):
    original=deepcopy(job['request'])
    if job['stage']=='action' and not original.get('needs_task_inspection'):original=helper('visual_choices').prepare(original)
    prompt=Path(root)/'遍历prompt/纠错/步骤纠正.prompt'
    edit={'type':'object','properties':{n:{'type':'string'} for n in ('region','control','field','before','after','evidence')},
          'required':['region','control','field','before','after','evidence'],'additionalProperties':False}
    fields={'blocked_by':{'type':'string','enum':['none','blocking_popup','unexpected_exit','external_app','control_not_visible','binding_conflict','model_response_parse_error','review_required']},'reason':{'type':'string'},'resolution':{'type':'string','enum':['revise','observe','edit_record','defer','blocked']},
            'proposal':{'anyOf':[deepcopy(original['response_schema']),{'type':'null'}]},
            'record_edit':{'anyOf':[edit,{'type':'array','items':edit},{'type':'null'}]}}
    if job['stage']=='task_proposal':fields['proposal']['anyOf'][0]['properties']['operations']['items']['properties']['control'].pop('enum',None)
    schema={'type':'object','properties':fields,'required':list(fields),'additionalProperties':False}
    dynamic={'失败步骤':job['stage'],'原任务要求':original['system_prompt'],'原动态上下文':original['user_prompt'],
             '相关记录与可用能力':context,'被拒绝回复':job.get('candidate'),'具体校验错误':job.get('error'),'框架错误分类':job.get('blocked_by','none'),
             '执行状态':'动作已执行，只能修复登记，禁止重做动作' if job.get('attempt') else '本步骤未执行动作',
             '本次修复历史':job['history'],'补充观察':job.get('supplements',[]),
             '模型回复解析错误':job.get('parse_failure'),
             '图片说明':'前面的图片仍为原请求证据；追加图片仅用于稍后的补充观察，不能代替原动作后图。'}
    if context.get('失败对象') and context.get('失败对象',{}).get('控件')==context.get('任务目标',{}).get('控件') and original.get('source',{}).get('region')==original.get('source',{}).get('task_region',original.get('source',{}).get('region')):
        dynamic['原动态上下文']='继续下方失败对象对应的原任务；遵守所列任务目的、动作类型和本轮约束。无关任务历史已省略。'
    if original.get('needs_task_inspection'):
        dynamic['当前前置缺口']='原任务控件缺少已登记的当前定位，点击坐标或改写名称不能补齐登记。请选择observe定向观察原任务控件，或defer保留缺口；补定位成功后回正常动作选择。'
        dynamic['原任务']=original.get('source',{}).get('task_name')
    if original.get('visual_choices'):
        dynamic['待消歧控件']=helper('visual_choices').describe(original)

    principle=Path(root)/'遍历prompt/通用/探索验证原则.prompt'
    parts=[{'path':'纠错/步骤纠正.prompt','text':prompt.read_text()},
           {'path':'通用/探索验证原则.prompt','text':principle.read_text()}]
    if job['stage']=='action':
        target_prompt=Path(root)/'遍历prompt/动作/目标观察阅读.prompt'
        parts.append({'path':'动作/目标观察阅读.prompt','text':target_prompt.read_text()})
    if original.get('visual_choices'):
        choice_prompt=Path(root)/'遍历prompt/纠错/控件候选消歧.prompt'
        parts.append({'path':'纠错/控件候选消歧.prompt','text':choice_prompt.read_text()})
    text=json.dumps(dynamic,ensure_ascii=False,indent=2)
    frames=list(original.get('screenshots',[]))+[s['image'] for s in job.get('supplements',[])]
    image_roles=[{'图片':i+1,'用途':'原请求或补充观察'} for i in range(len(frames))]
    for item in context.get('最近尝试原始证据',[]):
        for key in ('动作前图','动作后图'):
            if item.get(key) and item[key] not in frames:
                frames.append(item[key]);image_roles.append({'图片':len(frames),'用途':'历史尝试 '+item['尝试']+' '+key+'，不是当前状态'})
    dynamic['图片顺序']=image_roles
    dynamic['图片说明']='依图片顺序逐张核对用途；历史尝试前后图仅解释过去的投递与效果，不代表当前状态。补充观察也不能替代原动作后图。'
    text=json.dumps(dynamic,ensure_ascii=False,indent=2)
    return {**original,'role':'step_correction','stage':'step_correction','original_request':deepcopy(original),
            'system_prompt':'\n\n'.join(p['text'] for p in parts),'user_prompt':text,'dynamic_prompt':text,
            'screenshots':frames,'image_refs':frames,'response_schema':schema,
            'fixed_parts':parts}


class Runner:
    def __init__(self,root,run,call,screenshot,available,pointer_name='pending_step.json'):
        self.root=Path(root);self.run=Path(run);self.call=call;self.screenshot=screenshot;self.available=available
        self.adapters=helper('repair_stages')
        self.pointer_name=pointer_name

    def save(self,job):atomic(self.run/job['path'],job)

    def repair_parse_failure(self,job):
        manifest=self.run/'run_manifest.json'
        failed=read(manifest).get('last_call') if manifest.exists() else None
        path=self.run/'calls'/str(failed)/'parse_error.json'
        if not path.exists():return False
        detail=read(path)
        job.update(status='repair',candidate=None,blocked_by='model_response_parse_error',
                   parse_failure={'call':failed,**detail},error='模型回复解析错误：'+detail['reason'])
        job['history'].append({'call':failed,'error':job['error']})
        self.save(job)
        return True

    def stop(self,job,reason):
        if not isinstance(reason,str):reason=json.dumps(reason,ensure_ascii=False)
        decision=self.adapters.helper('task_deferral').defer(self.run,job,reason)
        if decision is not None:
            job.update(status='deferred',deferral=decision,error=reason);self.save(job)
            (self.run/self.pointer_name).unlink(missing_ok=True)
            raise Paused('task_deferred' if decision['next'] else 'task_blocked',reason)
        job.update(status='blocked',error=reason);self.save(job);raise Paused('correction_blocked',reason)

    def repair_unlocated(self,q,reason):
        if pending(self.run,self.pointer_name):raise Paused('correction_blocked','先处理已有待修复步骤')
        key=uuid.uuid4().hex
        job={'path':f'repair_episodes/{key}/episode.json','stage':'action','request':deepcopy(q),'attempt':None,
             'status':'repair','repairs':0,'observations':0,'history':[{'framework':reason}],
             'seen':[],'supplements':[],'error':reason}
        self.save(job);atomic(self.run/self.pointer_name,{'episode':job['path']})
        return self.perform('action')

    def reject_action(self,q,candidate,ref,reason):
        if pending(self.run,self.pointer_name):raise Paused('correction_blocked','已有步骤待修复')
        key=uuid.uuid4().hex
        job={'path':f'repair_episodes/{key}/episode.json','stage':'action','request':deepcopy(q),'attempt':None,
             'status':'repair','repairs':0,'observations':0,'history':[{'call':ref,'error':reason}],
             'seen':[],'supplements':[],'candidate':candidate,'call':ref,'error':reason,'requires_observation':True}
        self.save(job);atomic(self.run/self.pointer_name,{'episode':job['path']})
        raise Paused('repair_pending',reason)

    def switch_branch(self,job):
        if self.available()<1:
            raise Paused('repair_pending','本轮调用额度已用完；下一轮继续原纠错请求')
        decision=helper('branch_switch').correct(self,job)
        if decision:
            raise Paused('task_deferred','纠错已暂挂当前分支；重新发现后继续独立区块')
        raise Paused('correction_blocked','当前分支未切换；保留未完成记录')

    def perform(self,stage,q=None,attempt=None):
        job=pending(self.run,self.pointer_name)
        if job is None:
            key=uuid.uuid4().hex
            job={'path':f'repair_episodes/{key}/episode.json','stage':stage,'request':deepcopy(q),'attempt':attempt,
                 'status':'initial','repairs':0,'observations':0,'history':[],'seen':[],'supplements':[]}
            self.save(job);atomic(self.run/self.pointer_name,{'episode':job['path']})
        elif stage!=job['stage']:raise Paused('correction_blocked','必须先处理尚未完成的步骤：'+job['stage'])
        if job.get('service_failure') or job.get('switch_trigger'):
            self.switch_branch(job)
        if job['status']=='blocked':
            last=read(self.run/'calls'/job['call']/'response.json') if job.get('call') else {}
            if last.get('resolution')=='edit_record' and self.adapters.edit_proposal(self.run,job,last.get('record_edit')):
                self.save(job)
            else:self.stop(job,job['error'])
        if job['status']=='deferred':
            (self.run/self.pointer_name).unlink(missing_ok=True)
            raise Paused('task_deferred' if job['deferral']['next'] else 'task_blocked',job['error'])
        while True:
            if job['status']=='complete':
                (self.run/self.pointer_name).unlink(missing_ok=True)
                return job
            if job['status']=='observe':
                if self.available()<1:raise Paused('repair_pending','等待下一轮额度补观察')
                try:
                    self.adapters.observe(self,job)
                    if job['stage']=='action' and job['request'].get('action_ready'):
                        job['status']='initial';self.save(job);continue
                except subprocess.CalledProcessError:
                    if not self.repair_parse_failure(job):raise
                except (ValueError,jsonschema.ValidationError) as error:
                    job['error']=diagnostic(error);job['history'].append({'observation_error':diagnostic(error)})
                job['status']='repair';self.save(job);continue
            if job['status']=='accept':
                try:
                    result=self.adapters.accept(self.root,self.run,job)
                except (ValueError,jsonschema.ValidationError) as error:
                    if getattr(error,'defer_task',False):self.stop(job,str(error))
                    if getattr(error,'blocked_by',None):job['blocked_by']=error.blocked_by
                    job['error']=diagnostic(error);job['status']='repair'
                    job['history'].append({'call':job['call'],'error':diagnostic(error)})
                    self.save(job);continue
                job.update(status='complete',result=result);self.save(job);continue
            if self.available()<1:raise Paused('repair_pending','等待下一轮额度继续原步骤')
            repairing=job['status']=='repair'
            if repairing:
                if job['repairs']>=2:self.stop(job,'纠错次数已用完；保留原任务和未解决记录')
                q=request(self.root,job,self.adapters.context(self.run,job))
                job['repairs']+=1;self.save(job)
            else:q=job['request']
            try:
                ref,reply=self.call(q)
            except subprocess.CalledProcessError:
                manifest=Path(self.run)/'run_manifest.json'
                failed=read(manifest).get('last_call') if manifest.exists() else None
                folder=Path(self.run)/'calls'/str(failed)
                if self.repair_parse_failure(job):continue
                evidence=folder/'http_error.json'
                if not evidence.exists():raise
                job['service_failure']={'call':failed,'error':read(evidence)};self.save(job)
                self.switch_branch(job)
            job['call']=ref;job['history'].append({'call':ref,'role':q.get('role')})
            try:
                if repairing:
                    repeated=reply.get('proposal') if isinstance(reply,dict) else None
                    if repeated is not None:
                        check=hashlib.sha256(json.dumps([repeated,job['request'],job.get('supplements'),reply.get('record_edit')],sort_keys=True).encode()).hexdigest()
                        if check in job['seen']:self.stop(job,'重复提交同一证据下已拒绝的提案')
                    helper('registration_diagnostics').check('correction',{'response_schema':q['response_schema']},reply,{})
                    resolution=reply['resolution']
                    job['blocked_by']=reply['blocked_by']
                    if not reply['reason'].strip():raise ValueError('需要说明修复依据')
                    if (resolution=='revise')!=(reply['proposal'] is not None) or (resolution=='edit_record' and reply['record_edit'] is None) or (resolution not in ('revise','edit_record') and reply['record_edit'] is not None):
                        raise ValueError('修复方式与内容不一致')
                    if resolution in ('blocked','defer'):
                        job['blocked_by']=reply['blocked_by']
                        self.stop(job,reply['reason'])
                    if resolution=='observe':
                        if job['observations']>=1:self.stop(job,'本次纠错已补观察，仍缺少依据')
                        job.update(status='observe',observation_question=reply['reason']);self.save(job);continue
                    if resolution=='edit_record':
                        if self.adapters.edit_proposal(self.run,job,reply['record_edit']):
                            self.save(job);continue
                        self.adapters.edit_record(self.root,self.run,job,reply['record_edit'])
                        job['request']=self.adapters.refresh(self.root,self.run,job)
                        job['error']='记录修订已保存；请依据新记录修正原步骤提案'
                        job['status']='repair';self.save(job);continue
                    job['record_edit']=reply['record_edit']
                    candidate=reply['proposal']
                else:candidate=reply
                fingerprint=hashlib.sha256(json.dumps([candidate,job['request'],job.get('supplements'),job.get('record_edit')],sort_keys=True).encode()).hexdigest()
                if fingerprint in job['seen']:self.stop(job,'重复提交同一证据下已拒绝的提案')
                job['seen'].append(fingerprint);job.update(candidate=candidate,status='accept');self.save(job)
            except (ValueError,jsonschema.ValidationError) as error:
                job.update(error=diagnostic(error),status='repair');self.save(job)
