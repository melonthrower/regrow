"""Reuse observed entry effects across task names without replaying the GUI."""


def known_entries(region,control,operation):
    if operation not in ('tap','click'):return []
    hits=[]
    for aid,action in region.get('actions',{}).items():
        if (action.get('control')!=control or action.get('operation') not in ('tap','click')
                or action.get('delivery')!='executed_receipt_zero'
                or action.get('text_delivered') is False
                or action.get('result',{}).get('exception')!='none'
                or action.get('result',{}).get('returns_to_previous') is True):continue
        targets=list(dict.fromkeys(action.get('interactive_regions',[])))
        if len(targets)!=1 or targets[0]==region['id']:continue
        hits.append({'attempt':aid,'destination_region':targets[0],
                     'description':action['result'].get('description','')})
    return hits


def reuse(region):
    """Single-action navigation is already known; target exploration stays separate."""
    reused=[]
    for name,task in region.get('tasks',{}).items():
        if task.get('task_type')!='single_action' or task.get('handling')!='explore' or task.get('status')=='done':continue
        hits=known_entries(region,task.get('control'),task.get('action'))
        if not hits or len({h['destination_region'] for h in hits})!=1:continue
        task['status']='done'
        task['result_evidence']='入口直接结果已有记录：'+hits[-1]['description']+'；目的区块内部探索另行登记，不重复验证入口。'
        task['completion_basis']={'rule':'reuse_observed_entry','evidence':hits}
        task['attempts']=list(dict.fromkeys(task.get('attempts',[])+[h['attempt'] for h in hits]))
        reused.append(name)
    return reused


def disclose(region,control,records):
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('shared_controls',Path(__file__).with_name('shared_controls.py'))
    shared=importlib.util.module_from_spec(spec);spec.loader.exec_module(shared)
    hits=known_entries(region,control,'click')
    return [{'已观察结果':h['description'],'已知目的区块':records.get(h['destination_region'],{}).get('name',h['destination_region']),
             '用途':'此入口无需重新验证；如需进入目的区块，应作为已知导航。'} for h in hits[-2:]]+shared.disclose(records,region['id'],control)


def related(region,control,records):
    """Recall same-name entry evidence for interpretation, never transfer status."""
    name=region['controls'][control]['name'].strip().casefold()
    if not name:return []
    rows=[]
    for other in records.values():
        if other.get('id')==region['id']:continue
        for cid,c in other.get('controls',{}).items():
            if c['name'].strip().casefold()!=name:continue
            for hit in known_entries(other,cid,'click'):
                row={'来源区块':other['name'],'来源区块描述':other.get('description',''),
                     '入口':c['name'],'已观察结果':hit['description'],
                     '已知目的区块':records.get(hit['destination_region'],{}).get('name',hit['destination_region']),
                     '适用性':'同名召回，不是同一控件的证明；结合当前截图和用途判断，不转移执行记录。'}
                if row not in rows:rows.append(row)
    return rows
