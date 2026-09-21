"""Shared Android action contract for exploration and recovery.

Names follow the original traversal contract; ADB performs platform translation.
Old tap evidence is readable, but new requests advertise click.
"""
import json
from pathlib import Path
import shlex
import time

ACTIONS=('click','double_click','long_press','input_text','scroll','back','wait','none')


def schema():
    return json.loads((Path(__file__).parent/'遍历prompt/输出格式/选择探索入口.schema').read_text())


def normalize(proposal):
    return {**proposal,'action':{'tap':'click'}.get(proposal['action'],proposal['action'])}


def validate(proposal):
    import jsonschema
    jsonschema.validate(proposal,schema())
    kind=proposal['action']
    if kind in ('none','wait','back') and (proposal['x'] is not None or proposal['y'] is not None):raise ValueError('non-point action coordinates must be null')
    if kind!='input_text' and proposal['text'] is not None:raise ValueError('text belongs only to input_text')
    if kind!='scroll' and (proposal['end_x'] is not None or proposal['end_y'] is not None):raise ValueError('endpoints belong only to scroll')
    commands(proposal)


def commands(proposal):
    p=normalize(proposal);kind=p['action']
    if kind not in ACTIONS:raise ValueError('unsupported Android action: '+kind)
    if kind=='back':return [['shell','input','keyevent','4']]
    if kind in ('wait','none'):return []
    x,y=p.get('x'),p.get('y')
    if type(x) is not int or type(y) is not int or min(x,y)<0:raise ValueError('action needs valid coordinates')
    tap=['shell','input','tap',str(x),str(y)]
    if kind=='click':return [tap]
    if kind=='double_click':return [tap,tap]
    if kind=='long_press':return [['shell','input','swipe',str(x),str(y),str(x),str(y),'800']]
    if kind=='scroll':
        ex,ey=p.get('end_x'),p.get('end_y')
        if type(ex) is not int or type(ey) is not int or min(ex,ey)<0 or (x,y)==(ex,ey):raise ValueError('invalid scroll endpoints')
        return [['shell','input','swipe',str(x),str(y),str(ex),str(ey),'500']]
    text=p.get('text')
    if not isinstance(text,str) or not text or any(ord(c)>127 or ord(c)<32 for c in text):
        raise ValueError('Android adapter supports printable ASCII input only; do not deliver partial text')
    return [tap,['shell','input','text',shlex.quote(text.replace(' ','%s'))]]


def execute(transport,proposal,folder):
    """Shared receipts and command accounting; delivery is never semantic success."""
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    argv=commands(proposal)
    if transport.account['gui_started']+len(argv)>transport.account['max_gui_commands']:raise ValueError('GUI command budget exhausted')
    def save(name,data):(folder/name).write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
    save('dispatch.json',{'action':proposal,'commands':argv,'status':'dispatching'})
    receipts=[]
    if proposal['action']=='input_text':transport.screenshot(folder/'before_focus.png')
    if proposal['action']=='wait':time.sleep(2)
    for command in argv:
        transport.account['gui_started']+=1;transport.save()
        try:
            result=transport.adb(command)
            receipt={'exit_code':result.returncode,'stdout':result.stdout.decode(),'stderr':result.stderr.decode()}
        except BaseException:
            save('receipt.json',{'exit_code':None,'semantic_result':'unverified'});raise
        receipts.append(receipt);save('command_receipts.json',receipts)
        if receipt['exit_code']!=0:break
        if proposal['action']=='input_text' and len(receipts)==1:
            time.sleep(2)
            transport.screenshot(folder/'after_focus.png')
            from visual_backtrack import same_surface
            if not same_surface(folder/'before_focus.png',folder/'after_focus.png'):
                result={**receipt,'semantic_result':'focus_changed_surface','text_delivered':False,
                        'description':'点击后界面发生变化，尚未发送文本；先在新界面定位实际输入对象'}
                save('receipt.json',result);return result
    receipt={**(receipts[-1] if receipts else {'exit_code':0}),'semantic_result':'unverified'}
    if proposal['action']=='input_text':receipt['text_delivered']=len(receipts)==2 and receipt['exit_code']==0
    save('receipt.json',receipt);return receipt
