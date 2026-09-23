"""OSWorld HTTP adapter for the existing stepwise pipeline, without action retries."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import time
import requests
from recover_external import RecoveryRun
from desktop_capture import display_capture,publish_frame


def receipt(body):
    return subprocess.CompletedProcess([],body.get('returncode',-1),str(body.get('output','')).encode(),str(body.get('error','')).encode())


def commands(p):
    from action_commands import normalize,commands as android_validate
    p=normalize(p);android_validate(p)  # The current shared subset has the same fields and ASCII limit.
    k=p['action'];x,y=p.get('x'),p.get('y')
    if k in ('none','wait'):return []
    if k=='back':return ["pyautogui.press('esc')"]
    if k=='click':return [f'pyautogui.click({x},{y})']
    if k=='double_click':return [f'pyautogui.doubleClick({x},{y},interval=0.1)']
    if k=='long_press':return [f'pyautogui.moveTo({x},{y}); pyautogui.mouseDown(); time.sleep(0.8); pyautogui.mouseUp()']
    if k=='input_text':return [f'pyautogui.click({x},{y})',"pyautogui.hotkey('ctrl','a')",f'pyautogui.write({p["text"]!r},interval=0.03)' if p['text'] else "pyautogui.press('backspace')"]
    dx,dy=p['end_x']-x,p['end_y']-y
    delta=dy if abs(dy)>=abs(dx) else dx
    ticks=(1 if delta>0 else -1)*max(1,min(8,round(abs(delta)/100)))
    method='scroll' if abs(dy)>=abs(dx) else 'hscroll'
    return [f'pyautogui.moveTo({x},{y}); pyautogui.{method}({ticks})']


def prepare_request(root,request):
    q=deepcopy(request);path='平台/桌面执行.prompt';text=(Path(root)/'遍历prompt'/path).read_text()
    q['fixed_parts'].append({'path':path,'text':text});q['system_prompt']+='\n\n'+text
    try:
        d=json.loads(q['user_prompt']);d['平台']='OSWorld Linux桌面';q['user_prompt']=json.dumps(d,ensure_ascii=False,indent=2)
    except (ValueError,TypeError):q['user_prompt']='本轮平台：OSWorld Linux桌面。\n'+q['user_prompt']
    return q


class DesktopRun(RecoveryRun):
    platform='desktop'

    def configure(self,manifest):
        self.manifest=manifest
        self.endpoint=manifest['desktop']['controller'];self.launch_command=manifest['desktop']['launch_command']
        self.window_class=manifest['desktop']['window_class']

    def command(self,argv,timeout=90):
        r=requests.post(self.endpoint+'/execute',json={'command':argv,'shell':False},timeout=timeout);r.raise_for_status();return receipt(r.json())

    def send_command(self,code):
        return self.command(['python','-c','import pyautogui,time; '+code])

    def screenshot(self,path):
        from io import BytesIO
        from PIL import Image
        import progress
        path=Path(path);started=time.monotonic();attempt=0
        container=getattr(self,'manifest',{}).get('desktop',{}).get('container')
        source='guest_http'
        preferred=Path(self.run)/'capture_backend.json' if getattr(self,'run',None) else None
        if preferred and preferred.exists():
            source=json.loads(preferred.read_text()).get('source','guest_http') if container else 'guest_http'
        def report(status,error_type=None):
            row={'status':status,'failures':attempt,'elapsed_seconds':round(time.monotonic()-started,1)}
            if error_type:row['error_type']=error_type
            path.with_name(path.name+'.capture.json').write_text(json.dumps(row,indent=2))
            with path.with_name(path.name+'.capture.jsonl').open('a') as log:log.write(json.dumps(row)+'\n')
            progress.detail(('等待虚拟机截图恢复' if status=='waiting' else '截图已恢复' if status=='recovered' else '截图等待已暂停')+
                            f' · 已重试 {attempt} 次 · 等待 {row["elapsed_seconds"]} 秒')
        while True:
            try:progress.check_capture_pause()
            except progress.CapturePaused:
                report('paused');raise
            error_type=None
            if container and (source=='qemu_display' or attempt>=3):
                try:
                    content=display_capture(container)
                    path.write_bytes(content)
                    path.with_name(path.name+'.source.json').write_text(json.dumps({'source':'qemu_display'}))
                    publish_frame(getattr(self,'run',None),path,'qemu_display')
                    if preferred:preferred.write_text(json.dumps({'source':'qemu_display','reason':'guest screenshot service failed'}))
                    if attempt:report('recovered')
                    return
                except (subprocess.SubprocessError,OSError,ValueError) as error:
                    error_type='display_'+type(error).__name__
            try:
                if error_type:raise requests.exceptions.ConnectionError(error_type)
                r=requests.get(self.endpoint+'/screenshot',timeout=15);r.raise_for_status()
            except requests.exceptions.SSLError:raise
            except (requests.exceptions.ChunkedEncodingError,requests.exceptions.ConnectionError,requests.exceptions.Timeout) as error:
                error_type=type(error).__name__
            except requests.exceptions.HTTPError as error:
                if error.response is None or error.response.status_code not in (500,502,503,504):raise
                error_type='HTTP'+str(error.response.status_code)
            if error_type is None:
                try:
                    with Image.open(BytesIO(r.content)) as image:
                        if image.format!='PNG':raise ValueError('OSWorld screenshot is not PNG')
                        image.verify()
                except (OSError,ValueError,SyntaxError) as error:
                    error_type=type(error).__name__
                    # Keep one raw example; repeated failures get small append-only records.
                    evidence=path.with_name(path.name+'.invalid.bin')
                    if not evidence.exists():evidence.write_bytes(r.content)
            if error_type is None:
                path.write_bytes(r.content)
                path.with_name(path.name+'.source.json').write_text(json.dumps({'source':'guest_http'}))
                publish_frame(getattr(self,'run',None),path,'guest_http')
                if attempt:report('recovered')
                return
            attempt+=1;report('waiting',error_type)
            # Back off to five seconds, while checking the existing pause request.
            for _ in range(min(attempt,5)*4):
                try:progress.check_capture_pause()
                except progress.CapturePaused:
                    report('paused');raise
                time.sleep(.25)

    def foreground_window(self):
        code="import subprocess,re; root=subprocess.check_output(['xprop','-root','_NET_ACTIVE_WINDOW'],text=True); window=re.search(r'0x[0-9a-fA-F]+',root).group(); print(subprocess.check_output(['xprop','-id',window,'WM_CLASS','_NET_WM_NAME'],text=True))"
        try:
            result=self.command(['python','-c',code],timeout=5)
        except requests.exceptions.SSLError:raise
        except (requests.exceptions.ConnectionError,requests.exceptions.Timeout,requests.exceptions.ChunkedEncodingError) as error:
            return {'目标应用':self.package,'与目标应用一致':None,'窗口记录':'',
                    '读取错误':type(error).__name__+'：前景辅助信息暂不可用，以当前截图核验','来源':'OSWorld X11 read failed'}
        raw=result.stdout.decode();return {'目标应用':self.package,'与目标应用一致':self.window_class.casefold() in raw.casefold() if result.returncode==0 else None,'窗口记录':raw,'读取错误':result.stderr.decode() if result.returncode else '', '来源':'OSWorld X11 active window WM_CLASS/title'}

    def restart_commands(self):
        # Close only this application process, then launch its configured entry.
        return [f'import subprocess; subprocess.run(["pkill","-x",{self.launch_command[0][:15]!r}],check=False)',
                f'import subprocess,tempfile,time,json; log=tempfile.TemporaryFile(); child=subprocess.Popen({self.launch_command!r},stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True); time.sleep(2); code=child.poll(); log.seek(0,2); size=log.tell(); log.seek(max(0,size-2000)); print(json.dumps(dict(pid=child.pid,exit_code=code,startup_log=log.read().decode(errors="replace")))); raise SystemExit(code if code else 0)']

    def call(self,request):
        return super().call(prepare_request(self.root,request))
