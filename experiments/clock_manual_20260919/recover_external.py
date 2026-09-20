"""Run only the current external recovery episode, then pause. Android adapter."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import time

from register_update import read, write_json, commit_update
from recovery import build_request, commands, next_mode, select
from update_step import build_update_request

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
            ref=state['last_action_result'];episode={'trigger_attempt':ref['action'],'working_region':ref['region'],'actions':[]}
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
        while True:
            episode,records=self.state();mode=next_mode(episode)
            if mode not in ('agent','automatic_restart'):
                self.account['status']=mode;self.save();return
            number=max([int(p.name[1:]) for p in (self.run/'action_attempts').iterdir() if p.name.startswith('a') and p.name[1:].isdigit()]+[0])+1
            attempt=f'a{number:04d}';folder=self.run/'action_attempts'/attempt;folder.mkdir()
            self.screenshot(folder/'before.png')
            region=records[episode['working_region']]
            trigger=region['actions'][episode['trigger_attempt']]['result']['description']
            choice_call=None
            if mode=='agent':
                request=build_request(self.root,episode,self.package,region['name'],trigger,str((folder/'before.png').relative_to(self.run)))
                choice_call,proposal=self.call(request)
                decision=select(episode,proposal)
            else:decision=select(episode,None)
            write_json(folder/'proposal.json',decision)
            if decision['action']=='none':
                self.account.update(status='paused',reason=decision['reason']);self.save();return
            # Before is the frame Luna just saw; do not execute after a changed screen.
            self.screenshot(folder/'pre_dispatch.png')
            from PIL import Image, ImageChops
            with Image.open(folder/'before.png') as before, Image.open(folder/'pre_dispatch.png') as fresh:
                box=(0,round(before.height*.06),before.width,round(before.height*.98))
                changed=before.size!=fresh.size or ImageChops.difference(before.crop(box),fresh.crop(box)).getbbox() is not None
            if changed:
                self.account.update(status='paused',reason='screen changed after decision');self.save();return
            receipt=self.execute(folder,decision,episode,choice_call)
            self.account['attempts'].append(attempt);self.save()
            if receipt['exit_code']!=0:
                self.account['status']='review_execution';self.save();return
            time.sleep(2);self.screenshot(folder/'after.png')
            dynamic={'目标应用':self.package,'任务':'核对刚完成的异常恢复动作；仍使用正常更新规则，不建议下一动作。',
                '工作区块':region['name'],'已有区块':[{'name':r['name'],'description':r['description'],
                    'controls':[{'name':c['name']} for c in r['controls'].values()]} for r in records.values()],
                '本次恢复历史':[{'动作':a['operation'],'结果':a['result']} for a in episode['actions']],
                '实际动作':{'action':decision['action'],'target':self.package,'reason':decision['reason']},'回执':receipt,
                '登记说明':'这是系统级恢复动作，没有来源控件。exploration_update.entry_name填写本次恢复动作名称；working_context保留原工作区块。根据截图列出当前可交互区块，已知名称用previous_name关联。'}
            request=build_update_request(self.root,dynamic,[str((folder/name).relative_to(self.run)) for name in ('before.png','after.png')])
            update_call,reply=self.call(request)
            pointer=commit_update(self.root,self.run,'graph_snapshots/0003.json',update_call,attempt)
            write_json(folder/'commit.json',pointer)
            manifest=read(self.run/'run_manifest.json');state=read(self.run/pointer['snapshot']/'runtime_state.json')
            manifest.update(status='paused_after_recovery_update',next_action_mode=state['next_action_mode'],last_observation=state['observation']['id'])
            write_json(self.run/'run_manifest.json',manifest)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('run',type=Path);args=parser.parse_args()
    runner=RecoveryRun(Path(__file__).resolve().parent,args.run)
    try:runner.run_episode()
    except BaseException:
        runner.account['status']='interrupted_inspect_pending';runner.save();raise
    print(json.dumps(runner.account,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
