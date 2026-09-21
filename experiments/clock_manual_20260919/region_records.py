"""Explicit duplicate-Region consolidation, preserving evidence and graph links."""
from copy import deepcopy

REGION_KEYS={'region','region_ref','source_region','target_region','working_region','task_region',
             'parent_region','deferred_routing_target','inspection_region','return_to','destination_region'}
REGION_LISTS={'interactive_regions','before_regions','region_refs','region_path','visited_regions'}


def rewrite(value,aliases,key=None):
    if isinstance(value,dict):
        return {(aliases.get(k,k) if key in ('control_scan',) else k):rewrite(v,aliases,k) for k,v in value.items()}
    if isinstance(value,list):
        items=[rewrite(v,aliases,key) for v in value]
        return list(dict.fromkeys(items)) if key in REGION_LISTS else items
    if isinstance(value,str) and key in REGION_KEYS|REGION_LISTS:return aliases.get(value,value)
    return value


def merge(records,state,sources,target,*,snapshot,rebase,evidence):
    """Caller establishes identity from evidence; this function never guesses it."""
    sources=[s for s in dict.fromkeys(sources) if s!=target]
    if not sources:return
    # Work privately so a conflicting task/function cannot leave a partial merge.
    rs,st=deepcopy(records),deepcopy(state);dst=rs[target]
    aliases={s:target for s in sources}
    for source in sources:
        src=rebase(rs[source],snapshot/'regions'/source,snapshot/'regions'/target)
        for field in ('controls','actions','tasks','functions'):
            values=dst.setdefault(field,{})
            for name,item in src.get(field,{}).items():
                if name in values and values[name]!=item:
                    raise ValueError(f'区块合并存在不同的{field}记录：{name}；保留原记录，需先核对')
                values[name]=item
        for field in ('observations','transitions','reached_by'):
            values=dst.setdefault(field,[])
            for item in src.get(field,[]):
                if item not in values:values.append(item)
        dst.setdefault('merged_records',[]).extend(src.get('merged_records',[]))
        dst['merged_records'].append({'id':source,'name':src['name'],'evidence':evidence,
            'task_inventory':src.get('task_inventory'),'external_entry_policy':src.get('external_entry_policy')})
        del rs[source]
    rs=rewrite(rs,aliases);st=rewrite(st,aliases)
    # Inventory coverage must be checked again when source and target differ.
    dst=rs[target]
    if 'task_inventory' in dst and set(dst['task_inventory'].get('controls',[]))!=set(dst['controls']):
        dst['task_inventory']['inventory']='partial'
    st.pop('visual_navigation',None)
    records.clear();records.update(rs);state.clear();state.update(st)
