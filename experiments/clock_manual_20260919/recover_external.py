"""Run only the current external recovery episode, then pause. Android adapter."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import shutil
import sys
import time

from register_update import read, write_json
from recovery import build_request, commands, next_mode, select
import discovery_step
import jsonschema
from recovery import SCHEMA

ADB='/data/shenghonghui/android-sdk/platform-tools/adb'


class RecoveryRun:
    def __init__(self, root, run):
        self.root,self.run=Path(root),Path(run).resolve()
        self.manifest=read(self.run/'run_manifest.json')
        self.device=self.manifest['device'];self.package=self.manifest['app']
        self.ledger=self.run/'recovery_execution.json'
        if self.ledger.exists():raise ValueError('recovery execution already exists; inspect pending evidence before resuming')
        self.account={'max_http':6,'max_gui_commands':4,'http_started':0,'gui_started':0,'status':'running','attempts':[]}
        self.save()

    def save(self):write_json(self.ledger,self.account)

    def adb(self, argv):
        return subprocess.run([ADB,'-s',self.device,*argv],capture_output=True,timeout=30)

    def screenshot(self,path):
        result=self.adb(['exec-out','screencap','-p'])
        result.check_returncode();path.write_bytes(result.stdout)

    def state(self):
        snapshot=self.run/read(self.run/'knowledge_current.json')['snapshot']
        state=read(snapshot/'runtime_state.json')
        if (snapshot/'recovery.json').exists():episode=read(snapshot/'recovery.json')
        else:
            if state['next_action_mode']!='recover_scope':raise ValueError('no committed external-app recovery')
            ref=state['last_action_result'];episode={'trigger_attempt':ref['action'],'trigger_region':ref['region'],'working_region':state['working_region'],'actions':[]}
        records={p.parent.name:read(p) for p in (snapshot/'regions').glob('*/region.json')}
        return episode,records

    def call(self,request):
        if self.account['http_started']>=self.account['max_http']:raise ValueError('HTTP budget exhausted')
        number=max([int(p.name) for p in (self.run/'calls').iterdir() if p.name.isdigit()]+[0])+1
        call=f'{number:04d}';folder=self.run/'calls'/call;folder.mkdir()
        write_json(folder/'request.json',request);write_json(folder/'response.schema.json',request['response_schema'])
        (folder/'system.prompt').write_text(request['system_prompt']);(folder/'user.prompt').write_text(request['user_prompt'])
        for part in request['fixed_parts']:
            path=folder/'fixed'/part['path'];path.parent.mkdir(parents=True,exist_ok=True);path.write_text(part['text'])
        self.account['http_started']+=1;self.save()
        manifest=read(self.run/'run_manifest.json');manifest['actual_model_calls']+=1;manifest['last_call']=call
        write_json(self.run/'run_manifest.json',manifest)
        result=subprocess.run([sys.executable,str(self.run/'call_once.py'),call],capture_output=True,timeout=210)
        (folder/'transport.log').write_bytes(result.stdout+result.stderr)
        result.check_returncode()
        return call,read(folder/'response.json')

    def execute(self,folder,decision,episode,call):
        component=None
        if decision['action']=='restart_app':
            resolved=self.adb(['shell','cmd','package','resolve-activity','--brief',self.package])
            (folder/'resolve_activity.log').write_bytes(resolved.stdout+resolved.stderr)
            resolved.check_returncode();component=resolved.stdout.decode().strip().splitlines()[-1]
        argv=commands(decision['action'],self.package,component)
        if self.account['gui_started']+len(argv)>self.account['max_gui_commands']:raise ValueError('GUI budget exhausted')
        write_json(folder/'dispatch.json',{'source_call':call,'action':decision,
            'recovery':{'trigger_attempt':episode['trigger_attempt'],'working_region':episode['working_region']},
            'commands':argv,'status':'dispatching'})
        receipts=[]
        for command in argv:
            self.account['gui_started']+=1;self.save()  # Charge before delivery; never replay unknown delivery.
            try:
                result=self.adb(command)
                receipt={'exit_code':result.returncode,'stdout':result.stdout.decode(),'stderr':result.stderr.decode()}
                if command[:3]==['shell','am','start'] and 'Error:' in receipt['stdout']+receipt['stderr']:
                    receipt['exit_code']=1
            except subprocess.TimeoutExpired:
                receipt={'exit_code':None,'error':'delivery_timeout'}
            receipts.append(receipt);write_json(folder/'command_receipts.json',receipts)
            if receipt['exit_code']!=0:break
        receipt={'exit_code':receipts[-1]['exit_code'],'semantic_result':'unverified'}
        write_json(folder/'receipt.json',receipt)
        manifest=read(self.run/'run_manifest.json')
        manifest['actual_recovery_actions']=manifest.get('actual_recovery_actions',0)+1
        write_json(self.run/'run_manifest.json',manifest)
        return receipt

    def run_episode(self):
        episode,records=self.state()
        region=records[episode['working_region']]
        trigger_region=records[episode.get('trigger_region',episode['working_region'])]
        trigger=trigger_region['actions'][episode['trigger_attempt']]['result']['description']
        while True:
            frames=self.run/'recovery_frames';frames.mkdir(exist_ok=True)
            number=max([int(p.name) for p in frames.iterdir() if p.name.isdigit()]+[0])+1
            folder=frames/f'{number:04d}';folder.mkdir()
            self.screenshot(folder/'before.png')
            request=build_request(self.root,episode,self.package,region['name'],trigger,str((folder/'before.png').relative_to(self.run)))
            choice_call,proposal=self.call(request)
            jsonschema.validate(proposal,SCHEMA)
            exception={'target_app':'none','external_app':'external_app','uncertain':'uncertain'}[proposal['foreground']]
            if episode['actions']:
                episode['actions'][-1]['result']={'exception':exception,'description':proposal['reason']}
            self.account['episode']=deepcopy(episode);self.save()
            if proposal['foreground']=='target_app':
                if proposal['action']!='none':raise ValueError('returned target must hand off without another recovery action')
                frame=str((folder/'before.png').relative_to(self.run))
                discovery_step.await_discovery(self.run,frame,choice_call)
                self.account['status']='awaiting_discovery';self.save()
                # Same first-stage discovery and registration, not an action update.
                request=discovery_step.request_from_run(self.root,self.run)
                call,reply=self.call(request)
                request=discovery_step.build_identity_request(self.root,self.run,call)
                call,reply=self.call(request)
                pointer=discovery_step.commit(self.root,self.run,call)
                state=read(self.run/pointer['snapshot']/'runtime_state.json')
                self.account['status']='discovery_complete' if state['next_action_mode']=='explore' else 'review_discovery'
                self.save()
                manifest=read(self.run/'run_manifest.json')
                manifest.update(status='paused_after_discovery',next_action_mode=state['next_action_mode'],last_observation=state['observation']['id'])
                write_json(self.run/'run_manifest.json',manifest)
                return
            if proposal['foreground']=='uncertain':
                self.account.update(status='review_result',reason=proposal['reason']);self.save();return
            mode=next_mode(episode)
            if mode not in ('agent','automatic_restart'):
                self.account['status']=mode;self.save();return
            decision=select(episode,proposal)
            write_json(folder/'proposal.json',decision)
            if decision['action']=='none':
                self.account.update(status='paused',reason=decision['reason']);self.save();return
            observed=folder/'before.png'
            number=max([int(p.name[1:]) for p in (self.run/'action_attempts').iterdir() if p.name.startswith('a') and p.name[1:].isdigit()]+[0])+1
            attempt=f'a{number:04d}';folder=self.run/'action_attempts'/attempt;folder.mkdir()
            shutil.copy2(observed,folder/'before.png')
            write_json(folder/'proposal.json',decision)
            self.screenshot(folder/'pre_dispatch.png')
            from PIL import Image, ImageChops
            with Image.open(folder/'before.png') as before, Image.open(folder/'pre_dispatch.png') as fresh:
                box=(0,round(before.height*.06),before.width,round(before.height*.98))
                changed=before.size!=fresh.size or ImageChops.difference(before.crop(box),fresh.crop(box)).getbbox() is not None
            if changed:
                self.account.update(status='paused',reason='screen changed after decision');self.save();return
            receipt=self.execute(folder,decision,episode,choice_call)
            self.account['attempts'].append(attempt)
            episode['actions'].append({'attempt':attempt,'operation':decision['action'],'issuer':decision['issuer'],
                'delivery':'executed_receipt_zero' if receipt['exit_code']==0 else 'delivery_exception',
                'result':{'exception':'uncertain','description':'已投递，等待下一次前景观察'}})
            self.account['episode']=deepcopy(episode);self.save()
            if receipt['exit_code']!=0:
                self.account['status']='review_execution';self.save();return
            time.sleep(2)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('run',type=Path);args=parser.parse_args()
    runner=RecoveryRun(Path(__file__).resolve().parent,args.run)
    try:runner.run_episode()
    except BaseException:
        runner.account['status']='interrupted_inspect_pending';runner.save();raise
    print(json.dumps(runner.account,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
