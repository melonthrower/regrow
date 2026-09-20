"""One bounded Region task round: inventory if needed, action, update, then pause."""
import argparse
import json
from pathlib import Path
import shutil

from recover_external import RecoveryRun
from register_update import read,write_json,commit_update
from stepwise_flow import StepwiseFlow,assemble_current_context,bind_action_target
from region_tasks import commit_plan
from update_step import build_update_request
import discovery_step
import jsonschema
from action_commands import commands,execute as execute_action,validate as validate_action
import region_functions
import recover_loop
import progress
import task_correction


@progress.tracked
def run_step(root,run,out):
    root,run,out=Path(root).resolve(),Path(run).resolve(),Path(out).resolve()
    out.mkdir(parents=True,exist_ok=False)
    transport=RecoveryRun.__new__(RecoveryRun)
    transport.root=root;transport.run=run;transport.ledger=out/'budget.json'
    manifest=read(run/'run_manifest.json');transport.device=manifest['device'];transport.package=manifest['app']
    transport.account={'max_http':6,'max_gui_commands':6,'http_started':0,'gui_started':0,'status':'running'};transport.save()
    write_json(out/'knowledge_before.json',read(run/'knowledge_current.json'))
    transport.screenshot(out/'current.png')
    calls=[]
    def call(q):
        ref,reply=transport.call(q);calls.append(ref);return ref,reply
    def current():
        q=assemble_current_context(root,run)
        if q['stage']!='function_registration':q.update(screenshots=[str(out/'current.png')],image_refs=[str(out/'current.png')])
        return q
    if discovery_step.load(run)[2].get('next_action_mode') in ('recover','recover_scope','review_result'):
        result=recover_loop.run(root,transport,out,call)
        write_json(out/'result.json',{**result,'calls':calls})
        transport.account['status']=result['status'];transport.save();return
    if discovery_step.load(run)[2].get('next_action_mode')=='discover':
        discovery_step.run_stage(root,run,call)
    q=current()
    if q['stage']=='task_proposal':
        status=task_correction.run(root,run,q,call,out/'correction.json')
        if status=='correction_blocked':
            write_json(out/'result.json',{'status':status,'calls':calls,'gui_actions':0})
            transport.account['status']=status;transport.save();return
        if discovery_step.load(run)[2].get('next_action_mode')=='discover':
            discovery_step.run_stage(root,run,call)
        q=current()
        if q['stage']=='task_proposal':
            write_json(out/'result.json',{'status':'task_proposal','calls':calls,'gui_actions':0})
            transport.account['status']='paused_after_rediscovery';transport.save();return
    if q.get('needs_task_inspection'):
        if task_correction.rediscover(run,q,'待执行任务的已登记控件缺少当前定位；核对控件是否可见。'):
            discovery_step.run_stage(root,run,call)
            q=current()
    if q['stage']=='function_registration':
        ref,reply=call(q);region_functions.commit(root,run,ref);q=current()
    write_json(out/'action_request.json',q)
    if not q['action_ready']:
        write_json(out/'result.json',{'status':q['stage'],'calls':calls,'gui_actions':0})
        transport.account['status']='paused_'+q['stage'];transport.save();return
    if transport.account['max_http']-transport.account['http_started']<2:
        write_json(out/'result.json',{'status':'ready_next_round','calls':calls,'gui_actions':0})
        transport.account['status']='ready_next_round';transport.save();return
    q['role']='action_selection'
    ref,proposal=call(q);validate_action(proposal)
    binding=bind_action_target(q,proposal);write_json(out/'binding.json',binding)
    if binding['status']!='matched':
        write_json(out/'result.json',{'status':binding['status'],'calls':calls,'gui_actions':0})
        transport.account['status']='paused_'+binding['status'];transport.save();return
    _,records,state=discovery_step.load(run)
    attempt='a'+str(max([int(p.name[1:]) for p in (run/'action_attempts').iterdir() if p.name[1:].isdigit()]+[0])+1).zfill(4)
    folder=run/'action_attempts'/attempt;folder.mkdir()
    shutil.copy2(out/'current.png',folder/'before.png')
    write_json(folder/'proposal.json',proposal);write_json(folder/'binding.json',binding)
    transport.screenshot(folder/'pre_dispatch.png')
    if proposal['action'] in ('tap','click','double_click','long_press','scroll','input_text'):
        fresh={**q,'image_refs':[str(folder/'pre_dispatch.png')]}
        check=bind_action_target(fresh,proposal);write_json(folder/'pre_dispatch_binding.json',check)
        if check['status']!='matched' or check['control_ref']!=binding['control_ref']:raise ValueError('target moved before delivery')
    else:
        # System back has no control crop; reject a changed frame before delivery.
        from PIL import Image,ImageChops
        with Image.open(folder/'before.png') as before,Image.open(folder/'pre_dispatch.png') as after:
            if before.size!=after.size or ImageChops.difference(before.convert('RGB'),after.convert('RGB')).getbbox():
                raise ValueError('return foreground changed before delivery; observe again')
    try:command_list=commands(proposal)  # Validate platform support before charging or tapping.
    except ValueError as error:
        write_json(out/'result.json',{'status':'unsupported_action','reason':str(error),'calls':calls,'gui_actions':0})
        transport.account['status']='paused_unsupported_action';transport.save();return
    def deliver(p):
        if transport.account['gui_started']:raise ValueError('single action already dispatched')
        write_json(folder/'dispatch.json',{'source_call':ref,'source_region':binding['region_ref'],'source_control':binding['control_ref'],
                    'working_region':binding['working_region'],'action':p,'status':'dispatching'})
        result=execute_action(transport,p,folder/'execution')
        write_json(folder/'receipt.json',result)
        manifest=read(run/'run_manifest.json');manifest['actual_gui_actions']=manifest.get('actual_gui_actions',0)+1;write_json(run/'run_manifest.json',manifest)
        return result
    flow=StepwiseFlow(lambda role,q:call(q)[1],deliver,lambda role,value:write_json(out/(role+'.json'),value))
    flow.proposal=proposal;flow.phase='execute'
    receipt=flow.execute(lambda p:True)  # Includes the shared 2-second settling wait.
    if receipt['exit_code']!=0:raise ValueError('delivery not confirmed; do not retry')
    transport.screenshot(folder/'after.png')
    owner=records[binding['region_ref']];work=records[binding['working_region']]
    dynamic={'目标应用':transport.package,'工作区块':work['name'],'实际来源区块':owner['name'],
        '实际入口':'系统返回' if proposal['action']=='back' else owner['name'] if proposal['action'] in ('scroll','wait') else owner['controls'][binding['control_ref']]['name'],
        '实际动作':proposal,'回执':receipt,
        '已知区块':[{'name':r['name'],'description':r['description'],'controls':[{'name':c['name']} for c in r['controls'].values()]} for r in records.values()],
        '登记说明':'保留工作区块，按实际前后图登记落点；系统返回属于来源区块，无控件，不为它新建控件。'}
    if binding.get('task_name'):
        dynamic['本轮探索任务']=binding['task_name']
        task=records[binding.get('task_region',binding['region_ref'])]['tasks'][binding['task_name']]
        dynamic['任务目标']={'type':task.get('task_type'),'reason':task['reason'],'已有参数发现':task.get('findings',{})}
    u=build_update_request(root,dynamic,[str((folder/n).relative_to(run)) for n in ['before.png','after.png']])
    flow.settle(u);pointer=commit_update(root,run,None,calls[-1],attempt)
    write_json(folder/'commit.json',pointer)
    nextq=assemble_current_context(root,run);write_json(out/'next_request.json',nextq)
    write_json(out/'result.json',{'status':'updated','calls':calls,'attempt':attempt,'gui_actions':1,'pointer':pointer,'next_stage':nextq['stage']})
    transport.account['status']='paused_after_update';transport.save()


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('run',type=Path);p.add_argument('output',type=Path);a=p.parse_args()
    run_step(Path(__file__).resolve().parent,a.run,a.output)
