"""OSWorld HTTP adapter for the existing stepwise pipeline, without action retries."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import time
import requests
from recover_external import RecoveryRun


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
    if k=='input_text':return [f'pyautogui.click({x},{y})',"pyautogui.hotkey('ctrl','a')",f'pyautogui.write({p["text"]!r},interval=0.03)']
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
        self.endpoint=manifest['desktop']['controller'];self.launch_command=manifest['desktop']['launch_command']
        self.window_class=manifest['desktop']['window_class']

    def command(self,argv):
        r=requests.post(self.endpoint+'/execute',json={'command':argv,'shell':False},timeout=90);r.raise_for_status();return receipt(r.json())

    def send_command(self,code):
        return self.command(['python','-c','import pyautogui,time; '+code])

    def screenshot(self,path):
        from io import BytesIO
        from PIL import Image
        path=Path(path);failures=[]
        for attempt in range(3):
            try:
                r=requests.get(self.endpoint+'/screenshot',timeout=15);r.raise_for_status()
            except (requests.exceptions.ChunkedEncodingError,requests.exceptions.ConnectionError,requests.exceptions.Timeout) as error:
                failures.append({'attempt':attempt+1,'error_type':type(error).__name__,'error':'screenshot transfer incomplete'})
                path.with_name(path.name+'.capture.json').write_text(json.dumps({'failures':failures},indent=2))
                if attempt==2:raise
                time.sleep(.3);continue
            try:
                with Image.open(BytesIO(r.content)) as image:
                    if image.format!='PNG':raise ValueError('OSWorld screenshot is not PNG')
                    image.verify()
            except (OSError,ValueError,SyntaxError) as error:
                evidence=path.with_name(path.name+f'.invalid-{attempt+1}.bin')
                evidence.write_bytes(r.content)
                failures.append({'attempt':attempt+1,'bytes':len(r.content),'error':str(error),'response':evidence.name})
                path.with_name(path.name+'.capture.json').write_text(json.dumps({'failures':failures},indent=2))
                if attempt==2:raise ValueError('OSWorld returned invalid screenshots on three read attempts') from error
                time.sleep(.3);continue
            path.write_bytes(r.content);return

    def foreground_window(self):
        code="import subprocess,re; root=subprocess.check_output(['xprop','-root','_NET_ACTIVE_WINDOW'],text=True); window=re.search(r'0x[0-9a-fA-F]+',root).group(); print(subprocess.check_output(['xprop','-id',window,'WM_CLASS','_NET_WM_NAME'],text=True))"
        result=self.command(['python','-c',code])
        raw=result.stdout.decode();return {'目标应用':self.package,'与目标应用一致':self.window_class.casefold() in raw.casefold() if result.returncode==0 else None,'窗口记录':raw,'读取错误':result.stderr.decode() if result.returncode else '', '来源':'OSWorld X11 active window WM_CLASS/title'}

    def restart_commands(self):
        # Close only this application process, then launch its configured entry.
        return [f'import subprocess; subprocess.run(["pkill","-x",{self.launch_command[0][:15]!r}],check=False)',
                f'import subprocess; subprocess.Popen({self.launch_command!r},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)']

    def call(self,request):
        return super().call(prepare_request(self.root,request))
