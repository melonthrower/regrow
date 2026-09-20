"""Observed entry ancestry and task continuation; ancestry is not a return edge."""


def entry_path(records, current):
    path=[];seen=set();rid=current
    while rid in records and rid not in seen:
        seen.add(rid);path.insert(0,rid)
        entries=records[rid].get('reached_by',[])
        if not entries:break
        source=None
        for e in reversed(entries):
            candidate=e['source_region'];action=records.get(candidate,{}).get('actions',{}).get(e['attempt'],{})
            if candidate!=rid and action.get('delivery')=='executed_receipt_zero' and action.get('operation')!='back':
                source=candidate;break
        if source is None:break
        rid=source
    return path


def path_for(records,state,current):
    path=state.get('region_path',[])
    return path[:path.index(current)+1] if current in path else entry_path(records,current)


def parent_region(records,state,current):
    path=path_for(records,state,current)
    return path[-2] if len(path)>1 else None


def advance(records,previous,state,source,binding,attempt):
    path=path_for(records,previous,source)
    refs=state['interactive_regions']
    if len(refs)==1:
        dest=refs[0]
        if dest in path:path=path[:path.index(dest)+1]
        else:path.append(dest)
    state['region_path']=path
    target=previous.get('deferred_routing_target')
    if target and target not in refs:state['deferred_routing_target']=target
    active=previous.get('active_task')
    if binding.get('task_name'):
        active={'region':binding.get('task_region',source),'name':binding['task_name']}
    if active:
        task=records[active['region']].get('tasks',{}).get(active['name'])
        if task and task['status']=='pending':state['active_task']=active
    # Finished task evidence belongs to its original owner even if it crossed Regions.
    if binding.get('task_name'):
        task=records[binding.get('task_region',source)]['tasks'][binding['task_name']]
        task.setdefault('visited_regions',[])
        for rid in refs:
            if rid not in task['visited_regions']:task['visited_regions'].append(rid)
