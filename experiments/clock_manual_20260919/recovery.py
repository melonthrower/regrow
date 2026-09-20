"""One external-app recovery policy and prompt; no model/device calls here."""
import json
from pathlib import Path
import jsonschema

SCHEMA={'type':'object','properties':{
    'action':{'type':'string','enum':['back','restart_app','none']},
    'foreground':{'type':'string','enum':['target_app','external_app','uncertain']},
    'reason':{'type':'string'},'expected_change':{'type':'string'},'uncertainty':{'type':'string'}},
    'required':['foreground','action','reason','expected_change','uncertainty'],'additionalProperties':False}


def next_mode(episode):
    actions=episode['actions']
    if not actions:return 'agent'
    last=actions[-1]
    if last.get('delivery')!='executed_receipt_zero':return 'review_execution'
    exception=last['result']['exception']
    if exception=='none':return 'discover'
    if exception!='external_app':return 'review_result'
    if any(a['operation']=='restart_app' for a in actions):return 'paused'
    if sum(a['operation']=='back' for a in actions)>=2:return 'automatic_restart'
    return 'agent'


def select(episode, proposal):
    mode=next_mode(episode)
    if mode=='automatic_restart':
        return {'action':'restart_app','reason':'两次返回后的更新均确认仍在应用外','expected_change':'恢复目标应用','uncertainty':'实际落点待更新确认','issuer':'framework'}
    if mode!='agent':raise ValueError('recovery is not ready for another action: '+mode)
    jsonschema.validate(proposal,SCHEMA)
    return {**proposal,'issuer':'agent'}


def build_request(root, episode, app, region_name, trigger_result, screenshot):
    text=(Path(root)/'遍历prompt/异常处理/返回目标应用.prompt').read_text()
    history=[{'动作':a['operation'],'发起方':a.get('issuer','agent'),
              '执行':a['delivery'],'观察结果':a['result']} for a in episode['actions']]
    dynamic={'目标应用':app,'中断的工作区块':region_name,'触发异常的结果':trigger_result,
             '本次恢复历史':history,'截图说明':'本次动作前重新获取的截图；历史图片不代表当前状态。'}
    return {'role':'external_recovery','stage':'recovery_action','system_prompt':text,
            'user_prompt':json.dumps(dynamic,ensure_ascii=False,indent=2),
            'screenshots':[screenshot],'response_schema':SCHEMA,
            'fixed_parts':[{'path':'异常处理/返回目标应用.prompt','text':text}]}


def commands(action, package, component):
    if action=='back':return [['shell','input','keyevent','4']]
    if action=='restart_app' and component and component.startswith(package+'/'):
        return [['shell','am','force-stop',package],['shell','am','start','-W','-n',component]]
    raise ValueError('invalid recovery action or target component')
