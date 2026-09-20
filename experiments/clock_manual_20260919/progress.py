"""Read-only traversal view plus small, optional execution-status hooks."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import importlib.util
import json
import os
from pathlib import Path
import uuid

_ACTIVE=ContextVar('traversal_progress',default=None)
PHASES={'discovery':'发现与登记','action':'动作选择与执行','update':'结果核对与更新','recovery':'异常恢复'}
DETAILS={'task_proposal':'清点区块探索任务','function_registration':'整理区块功能','recovery_action':'判断恢复动作'}


def read(path):
    return json.loads(Path(path).read_text())


def _write(session):
    # Monitoring failure must not turn a delivered GUI action into a failed task.
    try:
        run=Path(session['run']);run.mkdir(parents=True,exist_ok=True)
        session['updated_at']=datetime.now(timezone.utc).isoformat()
        data=json.dumps(session,ensure_ascii=False,indent=2)+'\n'
        target=run/'progress_current.json';temp=target.with_suffix('.tmp')
        temp.write_text(data);temp.replace(target)
        history=run/'progress_events';history.mkdir(exist_ok=True)
        with (history/(session['round']+'.jsonl')).open('a') as f:f.write(json.dumps(session,ensure_ascii=False)+'\n')
    except OSError:
        pass


@contextmanager
def round_status(run,out):
    session={'run':str(Path(run).resolve()),'output':str(Path(out).resolve()),'round':uuid.uuid4().hex,
             'pid':os.getpid(),'status':'running','phase':None,'detail':'准备本轮观察','task':None}
    token=_ACTIVE.set(session);_write(session)
    try:
        yield
    except BaseException:
        session.update(status='interrupted',detail='执行中断，请检查本轮日志');_write(session);raise
    else:
        session.update(status='paused',detail='本轮已停止，等待下一步');_write(session)
    finally:
        _ACTIVE.reset(token)


def tracked(fn):
    @wraps(fn)
    def wrapped(root,run,out):
        with round_status(run,out):return fn(root,run,out)
    return wrapped


def request(q):
    session=_ACTIVE.get()
    if session is None:return
    phase='recovery' if q.get('role')=='recovery' else q.get('pipeline_step')
    session.update(phase=phase,detail=DETAILS.get(q.get('stage'),'等待模型回复'),
                   task=q.get('source',{}).get('task_name') or (session.get('task') if phase in ('update','recovery') else None))
    _write(session)


def detail(text):
    session=_ACTIVE.get()
    if session is not None:
        session['detail']=text;_write(session)


def snapshot(run):
    run=Path(run);pointer=read(run/'knowledge_current.json');base=run/pointer['snapshot']
    state=read(base/'runtime_state.json')
    regions={p.parent.name:read(p) for p in (base/'regions').glob('*/region.json')}
    work=regions.get(state.get('working_region'),{})
    spec=importlib.util.spec_from_file_location('progress_tasks',Path(__file__).with_name('region_tasks.py'))
    tasks=importlib.util.module_from_spec(spec);spec.loader.exec_module(tasks)
    cov=tasks.coverage({**work,'controls':work.get('controls',{})})
    total=sum(len(cov[k]) for k in ('done','pending','blocked'))
    cov['total']=total;cov['percent']=round(100*len(cov['done'])/total) if cov['inventory_complete'] and total else None
    runtime=read(run/'progress_current.json') if (run/'progress_current.json').exists() else {'status':'idle','phase':None,'detail':'当前没有运行中的遍历回合'}
    if runtime['status']=='running':
        try:
            if runtime.get('pid',0)<=0:raise ProcessLookupError()
            os.kill(runtime['pid'],0)
        except (ProcessLookupError,PermissionError):
            runtime={**runtime,'status':'interrupted','detail':'执行进程已退出；保留最后阶段供检查'}
    controls=work.get('controls',{});actions=work.get('actions',{})
    observed=sum(any(actions.get(a,{}).get('result') for a in c.get('action_refs',[])) for c in controls.values())
    active=state.get('active_task') or {}
    current=runtime.get('task') or active.get('name')
    return {'status':runtime['status'],'phase':runtime.get('phase'),'phase_label':PHASES.get(runtime.get('phase')),
        'detail':runtime.get('detail'),'updated_at':runtime.get('updated_at'),'source_call':state.get('source_call'),
        'work_region':{'name':work.get('name','尚未定位'),'description':work.get('description','')},
        'visible_regions':[regions[r]['name'] for r in state.get('interactive_regions',[]) if r in regions],
        'current_task':current if runtime['status']=='running' else None,'unfinished_task':active.get('name'),
        'progress':cov,'observed_controls':observed,'total_controls':len(controls),
        'exception':state.get('exception') or (state.get('observation') or {}).get('foreground',{}).get('exception','none'),
        'action_results':[{'control':controls.get(a.get('control'),{}).get('name',work.get('name','区块动作')),
            'action':a.get('operation','未知动作'),'delivery':a.get('delivery'),
            'description':a.get('result',{}).get('description','具体结果尚未观察'),
            'exception':a.get('result',{}).get('exception','none'),'evidence':a.get('result',{}).get('evidence','')}
            for a in actions.values()],
        'tasks':[{'name':name,'status':(work.get('tasks',{}).get(t.get('equivalent_to'),{}).get('status','pending') if t.get('handling')=='equivalent' else t.get('status')),'handling':t.get('handling')} for name,t in work.get('tasks',{}).items()],
        'next_mode':state.get('next_action_mode'),'snapshot':pointer['snapshot']}
