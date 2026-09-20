"""One-step sequencing and a read-only Region-edge view of real evidence.

Adapters supply the request, model transport, GUI delivery and persistence.
No automatic loop, Page identity, extra reviewer or model retry is inserted.
"""
from copy import deepcopy


class StepwiseFlow:
    def __init__(self, model, deliver, record):
        self.model, self.deliver, self.record = model, deliver, record
        self.phase = 'observe'
        self.proposal = None
        self.receipt = None
        self.binding = None

    def _require(self, phase):
        if self.phase != phase:
            raise ValueError(f'expected {phase}, current phase is {self.phase}')

    def observe(self, request):
        self._require('observe')
        result = self.model('observe', request)
        self.record('observe', deepcopy(result))
        self.phase = 'choose'
        return result

    def choose(self, request):
        self._require('choose')
        result = self.model('choose', request)
        self.record('choose', deepcopy(result))
        self.proposal = deepcopy(result)
        self.phase = 'execute' if result.get('action') != 'none' else 'paused'
        return result

    def choose_from_graph(self, root, graph, observation_ref, region_ref):
        self._require('choose')
        request = assemble_region_choice(root, graph, observation_ref, region_ref)
        self.record('choose_request', deepcopy(request))
        public = {k:request[k] for k in ('stage','system_prompt','user_prompt','response_schema','image_refs')}
        result = self.choose(public)
        self.binding = bind_action_target(request, result)
        self.record('action_binding', deepcopy(self.binding))
        if self.binding['status'] != 'matched':
            self.phase = 'paused'
        return result

    def choose_from_run(self, root, run, region_ref):
        self._require('choose')
        request=assemble_current_context(root,run,region_ref)
        if not request['action_ready']:
            raise ValueError('current Region is not ready for an exploration action')
        self.record('choose_request',deepcopy(request))
        public={k:request[k] for k in ('stage','system_prompt','user_prompt','response_schema','image_refs')}
        result=self.choose(public)
        self.binding=bind_action_target(request,result)
        self.record('action_binding',deepcopy(self.binding))
        if self.binding['status']!='matched':self.phase='paused'
        return result

    def execute(self, check):
        self._require('execute')
        if not check(deepcopy(self.proposal)):
            raise ValueError('proposal not cleared by the same target/consequence check used in the manual run')
        # Mark pending before delivery. Failure cannot silently replay an action.
        self.phase = 'settle'
        try:
            self.receipt = self.deliver(deepcopy(self.proposal))
        except Exception as exc:
            self.receipt = {'status':'delivery_exception', 'error_type':type(exc).__name__}
            self.record('execution', deepcopy(self.receipt))
            raise
        self.record('execution', deepcopy(self.receipt))
        return self.receipt

    def settle(self, request):
        self._require('settle')
        result = self.model('settle', request)
        self.record('settle', deepcopy(result))
        self.phase = 'choose'
        return result


def region_transitions(graph):
    """Project observed endpoints; do not infer causal effects or reverse paths.

    One action may reach multiple current Region candidates. Background changes
    remain annotations, never extra transitions. Source evidence stays immutable.
    """
    regions = {r['id'] for r in graph['regions']}
    controls = {c['id']:c for c in graph['controls']}
    result = []
    for edge in graph['action_edges']:
        if (edge.get('delivery') != 'executed_receipt_zero'
                or edge.get('model_result', {}).get('status') != 'observed_effect'):
            continue
        source, control = edge['source_region'], edge['source_control']
        if source not in regions or controls.get(control, {}).get('owner_ref') != source:
            raise ValueError('transition source is not the recorded control owner')
        for target in dict.fromkeys(edge['after_interactive_region_proposals']):
            if target not in regions:
                raise ValueError('unknown target Region')
            result.append({
                'source_region':source, 'source_control':control,
                'target_region':target, 'attempt':edge['attempt'],
                'relation':'reaches_observed_interactive_candidate',
                'before_observation':edge['before_observation'],
                'after_observation':edge['after_observation'],
                'before_image':edge['before_image'], 'after_image':edge['after_image'],
                'selection_call':edge['selection_call'], 'result_call':edge['result_call'],
                'interaction_scope_verified':edge.get('interaction_scope_verified', False),
                'region_changes':deepcopy(edge.get('region_changes', [])),
                'status':'derived_from_executed_action_and_model_observation',
            })
    return result


def new_region(ref, name, description=''):
    return {'id':ref, 'name':name, 'description':description, 'parent_region':None,
            'observations':[], 'controls':{}, 'functions':{}, 'actions':{},
            'transitions':[], 'reached_by':[]}


def region_observation(proposal, evidence, image=None):
    return {'description':proposal.get('description',''), 'reason':proposal.get('reason',''),
            'image':image, 'evidence':deepcopy(evidence)}


def control_observation(proposal, evidence, image=None, icon_image=None):
    return {'text':proposal.get('text',''), 'icon_description':proposal.get('icon_appearance',''),
            'state':proposal.get('state',''), 'possible_operation':proposal.get('possible_operation',''),
            'uncertainty':proposal.get('uncertainty',''), 'image':image, 'icon_image':icon_image,
            'evidence':deepcopy(evidence)}


def control_name(proposal):
    return proposal.get('text') or proposal.get('icon_appearance') or '未命名控件'


def action_record(edge):
    # Preserve legacy assessments as reported; never invent exception=none.
    evidence = {k:deepcopy(edge[k]) for k in ('before_observation','after_observation',
                'before_image','after_image','selection_call','result_call') if k in edge}
    evidence['execution_dir'] = f"action_attempts/{edge['attempt']}"
    return {'control':edge['source_control'], 'delivery':edge.get('delivery','unconfirmed'),
            'result':deepcopy(edge.get('model_result',{})),
            'region_changes':[{'region':v['region_ref'], **{k:deepcopy(x) for k,x in v.items() if k!='region_ref'}}
                              for v in edge.get('region_changes',[])],
            'interactive_regions':deepcopy(edge.get('after_interactive_region_proposals',[])),
            'evidence':evidence}


def index_actions(records):
    for r in records.values():
        for cid,c in r['controls'].items():
            c['action_refs']=[aid for aid,a in r['actions'].items() if a['control']==cid]


def region_records(graph, observation_ref=None):
    """Import saved discovery evidence into the same records used by updates.

    A cutoff is for historical replay only; the maintained reader uses committed
    snapshots. No future action outcomes may leak into a replayed earlier frame.
    """
    observations=graph.get('observations',[])
    positions={o['id']:i for i,o in enumerate(observations)}
    limit=positions[observation_ref] if observation_ref else len(observations)-1
    included=observations[:limit+1]
    known={ref for o in included for ref in o.get('region_refs',[])}
    records={}
    for raw in graph['regions']:
        ref=raw['id']
        if observation_ref and ref not in known:continue
        prop=raw.get('proposal',{})
        r=new_region(ref,prop.get('name',ref),prop.get('description',''))
        evidence={k:raw[k] for k in ('observation','source_call','source_field') if k in raw}
        if 'observation' not in evidence:
            evidence['observation']=next((o['id'] for o in included if ref in o.get('region_refs',[])),None)
        r['observations'].append(region_observation(prop,evidence,raw.get('crop')))
        observed=next((o for o in included if o['id']==evidence['observation']),{})
        r['observations'][-1]['source_image']=observed.get('frame')
        records[ref]=r
    for raw in graph['regions']:
        if raw['id'] not in records:continue
        parent=raw.get('proposal',{}).get('parent_index')
        if parent is not None:
            siblings=[v for v in graph['regions'] if v.get('source_call')==raw.get('source_call')]
            if not 0<=parent<len(siblings):raise ValueError('invalid discovery parent index')
            records[raw['id']]['parent_region']=siblings[parent]['id']
    for raw in graph['controls']:
        owner=raw['owner_ref'];ref=raw['id']
        if owner not in records:continue
        if observation_ref and not any(ref in o.get('control_refs',[]) for o in included):continue
        evidence={k:raw[k] for k in ('observation','source_call','source_field') if k in raw}
        if 'observation' not in evidence:
            evidence['observation']=next((o['id'] for o in included if ref in o.get('control_refs',[])),None)
        prop=raw.get('proposal',{})
        records[owner]['controls'][ref]={'name':control_name(prop),
            'observations':[control_observation(prop,evidence,raw.get('control_crop'),raw.get('icon_crop'))], 'action_refs':[]}
        observed=next((o for o in included if o['id']==evidence['observation']),{})
        records[owner]['controls'][ref]['observations'][-1]['source_image']=observed.get('frame')
    for edge in graph.get('action_edges') or []:
        source,control=edge['source_region'],edge['source_control']
        before,after=edge.get('before_observation'),edge.get('after_observation')
        if before not in positions or (after is not None and after not in positions):
            raise ValueError('action references unknown observation')
        if (after is not None and positions[after]>limit) or (after is None and positions[before]>=limit):continue
        if source not in records or control not in records[source]['controls']:
            raise ValueError('action references unknown control or inconsistent Region owner')
        if any(t not in records for t in edge.get('after_interactive_region_proposals',[])):
            raise ValueError('unknown target Region')
        records[source]['actions'][edge['attempt']]=action_record(edge)
        if edge.get('delivery')=='executed_receipt_zero' and edge.get('model_result',{}).get('status')=='observed_effect':
            before_regions=observations[positions[before]].get('region_refs',[])
            changed={v['region_ref'] for v in edge.get('region_changes',[]) if v['state']=='changed_interactive'}
            for target in dict.fromkeys(edge.get('after_interactive_region_proposals',[])):
                if target in before_regions and target not in changed:continue
                records[source]['transitions'].append({'source_control':control,'target_region':target,
                    'attempt':edge['attempt'],'relation':'observed_interactive_candidate'})
                records[target]['reached_by'].append({'source_region':source,'source_control':control,'attempt':edge['attempt']})
    index_actions(records)
    return records


def graph_state(graph, observation_ref=None):
    observations=graph['observations']
    obs=next(o for o in observations if o['id']==observation_ref) if observation_ref else observations[-1]
    return {'interactive_regions':obs.get('region_refs',[]), 'next_action_mode':'explore',
            'observation':{'id':obs['id'],'image':obs.get('frame'),
                'control_refs':obs.get('control_refs',[]),'foreground':obs.get('foreground',{}),
                'uncertainties':obs.get('uncertainties',[])},
            'action_history_supplied':graph.get('action_edges') is not None}


def _assemble_local_context(root, records, state, region_ref):
    """Render names and recorded statements, never fabricate outcome summaries."""
    import json
    from pathlib import Path
    region=records[region_ref];obs=state['observation']
    interactive=region_ref in state['interactive_regions']
    visible=set(obs['control_refs']) if interactive else set()
    supplied=state.get('action_history_supplied',True)
    progress={'registered_controls':len(region['controls']), 'controls_with_delivery':0,
              'controls_with_observed_effect':0, 'controls_with_unresolved_attempts':0,
              'controls_without_record':0 if supplied else None,
              'scope':'registered_region_controls'}
    lines=[f"当前探索区块：{region['name']}（模型候选）",region['description'],
           '历史范围：该区块已登记的记录；截图为保存帧，不证明设备当前状态。',
           '当前观察：'+('区块在可交互清单中。' if interactive else '区块不在可交互清单中，以下控件为历史记录。'),
           '']
    backend=[];statuses={}
    for cid,c in region['controls'].items():
        attempts=[region['actions'][aid] for aid in c['action_refs']]
        delivered=any(a['delivery']=='executed_receipt_zero' for a in attempts)
        observed=any(a['delivery']=='executed_receipt_zero' and a['result'].get('status')=='observed_effect' for a in attempts)
        unresolved=any(a['delivery']!='executed_receipt_zero' or a['result'].get('exception') in ('external_app','uncertain')
                       or ('exception' not in a['result'] and a['result'].get('status')!='observed_effect') for a in attempts)
        progress['controls_with_delivery']+=delivered
        progress['controls_with_observed_effect']+=observed
        progress['controls_with_unresolved_attempts']+=unresolved
        if supplied and not attempts:progress['controls_without_record']+=1
        summary='未提供动作记录，进度未知' if not supplied else ('所提供图中无动作记录' if not attempts else ('有执行回执' if delivered else '执行未确认'))
        statuses[cid]={'attempts':c['action_refs'],'summary':summary}
        if cid in visible:
            matching=[v for v in c['observations'] if v['evidence'].get('observation')==obs['id']]
            # Only attach appearances belonging to the supplied observation.
            if matching:
                v=matching[-1]
                backend.append({'id':cid,'name':c['name'],'image':v['image'],
                                'icon_description':v['icon_description']})
    lines.extend(['','已记录的进入路径：'])
    if region['reached_by']:
        for edge in region['reached_by'][-1:]:
            origin=records[edge['source_region']]
            lines.append(f"{origin['name']} → {origin['controls'][edge['source_control']]['name']} → {region['name']}")
        lines.append('来源：实际执行回执与模型动作后观察；不代表已经验证返回路径。')
    else:lines.append('所提供记录中没有可用的进入路径。')
    lines.extend(['','产生本次观察的动作：'])
    latest=[(r,a) for r in records.values() for a in r['actions'].values() if a['evidence'].get('after_observation')==obs['id']]
    arrival=state.get('recovery_arrival')
    if arrival and arrival['evidence'].get('after_observation')==obs['id']:
        lines.append('恢复动作：'+arrival['operation'])
        lines.append('模型结果原文：'+arrival['result']['description'])
    elif latest:
        r,a=latest[-1];result=a['result']
        lines.append('目标：'+r['controls'][a['control']]['name'])
        lines.append('模型结果原文：'+(result.get('description') or result.get('evidence') or '未提供结果描述。'))
    else:lines.append('未提供对应动作记录。')
    uncertainties=list(obs.get('uncertainties',[]))
    if obs.get('foreground',{}).get('uncertainty'):uncertainties.append(obs['foreground']['uncertainty'])
    lines.extend(['','本次观察的不确定事项（模型原文）：'])
    lines.extend('- '+v for v in dict.fromkeys(uncertainties))
    if not uncertainties:lines.append('未提供；不表示没有不确定事项。')
    lines.append('以上仅统计已有尝试，不据此判断区块或功能已探索完成。')
    ready=interactive and state.get('next_action_mode')=='explore'
    if not ready:lines.append('当前不生成本区块点击请求；等待处理已登记的运行分支。')
    dynamic='\n'.join(lines)
    pr=Path(root)/'遍历prompt'
    stage=json.loads((pr/'流程/02_动作选择.json').read_text())
    fixed=[{'path':v,'text':(pr/v).read_text()} for v in stage['parts']] if ready else []
    schema=json.loads((pr/stage['schema']).read_text()) if ready else None
    return {'stage':stage['stage'] if ready else 'region_history','action_ready':ready,
            'system_prompt':'\n\n'.join(p['text'].strip() for p in fixed),
            'user_prompt':dynamic,'dynamic_prompt':dynamic,'fixed_parts':fixed,
            'response_schema':schema,'response_schema_path':stage['schema'] if ready else None,
            'image_refs':[obs['image']] if obs.get('image') else [],'progress':progress,
            'control_progress':statuses,'backend_candidates':backend if ready else [],
            'source':{'observation':obs['id'],'region':region_ref}}


def shortest_known_path(records, state, target, *, require_control=True):
    """Fewest recorded directed tap edges; first control must be observed now."""
    from collections import deque
    starts=[r for r in state['interactive_regions'] if r in records]
    queue=deque((r, []) for r in starts);seen=set(starts)
    obs=state['observation']
    while queue:
        source,path=queue.popleft()
        if source==target:return path
        region=records[source]
        for edge in region['transitions']:
            dest=edge['target_region'];cid=edge['source_control']
            action=region['actions'].get(edge['attempt'],{})
            result=action.get('result',{})
            if (dest not in records or dest in seen or cid not in region['controls']
                    or action.get('control')!=cid or action.get('operation')!='tap'
                    or action.get('delivery')!='executed_receipt_zero'
                    or result.get('exception', 'none')!='none'
                    or not (result.get('exception')=='none' or result.get('status')=='observed_effect')):
                continue
            if require_control and not path and (cid not in obs['control_refs'] or not any(
                    v['evidence'].get('observation')==obs['id'] and v.get('image')
                    for v in region['controls'][cid]['observations'])):
                continue
            step={'source_region':source, 'source_control':cid,
                  'target_region':dest, 'attempt':edge['attempt'], 'operation':'tap'}
            seen.add(dest);queue.append((dest,path+[step]))
    return None


def render_exploration_tree(records, state, region_ref, *, limit=8):
    """Task-relative view of existing evidence; no new graph or completion state.

    Adapts original region_work.environment_view's focus/collapse semantics to
    the experimental Region records. Navigation is not containment.
    """
    region = records[region_ref]
    visible_regions = state['interactive_regions']
    here = region_ref in visible_regions
    current_controls = set(state['observation']['control_refs']) if here else set()
    supplied = state.get('action_history_supplied', True)
    lines = ['探索树（已有记录的局部展开）',
             '当前位置（最近已确认观察）：' + ('、'.join(
                 records[r]['name'] for r in visible_regions if r in records) or '未确认'),
             region['name'] + ('【工作区块；当前可交互】' if here else '【工作区块；当前未确认可交互】')]
    controls = list(region['controls'].items())
    # Prefer actionable appearances and unexplored entries; do not enumerate
    # every other Region's controls to construct this bounded view.
    controls.sort(key=lambda item: (item[0] not in current_controls, bool(item[1]['action_refs'])))
    for cid, control in controls[:limit]:
        attempts = [(aid, region['actions'][aid]) for aid in control['action_refs']]
        if not attempts:
            status = '所提供图中无动作记录' if supplied else '未提供动作记录（未提供动作历史），进度未知'
        else:
            last = attempts[-1][1]
            result = last['result']
            if last['delivery'] != 'executed_receipt_zero':
                status = '投递未确认'
            elif result.get('exception') == 'external_app':
                status = '已执行；应用外跳转'
            elif result.get('exception') == 'uncertain' or result.get('status') == 'uncertain':
                status = '已执行；结果待确认'
            else:
                status = '已执行；详见已登记结果'
        appearance = '当前观察已定位' if cid in current_controls else '本轮未定位'
        lines.append(f"  ├─ {control['name']}：{status}；{appearance}")
        if attempts:
            result = attempts[-1][1]['result']
            description = result.get('description') or result.get('evidence')
            if description:
                lines.append('  │  最近结果：' + description)
        destinations = set()
        for edge in region['transitions']:
            if edge['source_control'] != cid:
                continue
            action = region['actions'].get(edge['attempt'], {})
            result = action.get('result', {})
            target = edge['target_region']
            if (target in records and target not in destinations
                    and action.get('control') == cid
                    and action.get('delivery') == 'executed_receipt_zero'
                    and result.get('exception', 'none') == 'none'
                    and (result.get('exception') == 'none' or result.get('status') == 'observed_effect')):
                destinations.add(target)
                lines.append('  │  已观察跳转 → ' + records[target]['name'] + '（详情折叠，不代表探索完成）')
    if len(controls) > limit:
        lines.append(f'  └─ 另有 {len(controls)-limit} 个已登记控件折叠，不代表探索完成。')
    children = [r['name'] for r in records.values() if r.get('parent_region') == region_ref and r is not region]
    if children:
        lines.append('已登记子区块（独立探索，详情折叠）：' + '、'.join(children[:limit]))
        if len(children) > limit:
            lines.append(f'另有 {len(children)-limit} 个子区块折叠。')
    lines.append(f'其余 {len(records)-1} 个已登记区块不展开控件；折叠不代表探索完成。')
    lines.append('树中无动作记录只描述已提供历史；已执行不代表功能或区块完成，未知控件数量不作推断。')
    return '\n'.join(lines)


def assemble_context(root, records, state, region_ref):
    request = _assemble_action_context(root, records, state, region_ref)
    tree = render_exploration_tree(records, state, region_ref)
    request['exploration_tree'] = tree
    request['user_prompt'] = request['dynamic_prompt'] = tree + '\n\n' + request['dynamic_prompt']
    return request


def _assemble_action_context(root, records, state, region_ref):
    """Keep unfinished work while navigating from the currently observed Regions."""
    request=_assemble_local_context(root,records,state,region_ref)
    if region_ref in state['interactive_regions'] or state.get('next_action_mode')!='explore':
        return request
    import json
    from pathlib import Path
    path=shortest_known_path(records,state,region_ref)
    target=records[region_ref]
    lines=[f"本轮任务：继续「{target['name']}」中尚未完成的探索。", '',
           '当前落点（最近一次更新的观察）：',
           '可交互区块：'+('、'.join(records[r]['name'] for r in state['interactive_regions'] if r in records) or '未确认'),
           f"「{target['name']}」当前不可交互；以下入口为历史记录，请按附图核对。",
           '附图为保存帧，不证明设备此刻状态；执行前仍需核对。', '',
           f"待继续探索区块：{target['name']}", target['description']]
    lines.extend(['', '前往待继续区块的路径：'])
    if path:
        lines.append(f'最短已知路径（{len(path)} 步）：')
        for i,edge in enumerate(path,1):
            owner=records[edge['source_region']];c=owner['controls'][edge['source_control']]
            lines.append(f"{i}. {owner['name']} → 点击「{c['name']}」 → {records[edge['target_region']]['name']}")
        lines.extend(['依据：已有动作执行回执和动作后的区块观察；最短仅指已记录路径的动作步数。',
                      '历史路径不保证此刻仍可执行。此次仅选择路径第一步，核对当前截图中的入口；执行后先更新落点，再继续任务。'])
        first=path[0]
        current=_assemble_local_context(root,records,state,first['source_region'])
        request['backend_candidates']=[c for c in current['backend_candidates'] if c['id']==first['source_control']]
        request['source']['region']=first['source_region']
        pr=Path(root)/'遍历prompt';stage=json.loads((pr/'流程/02_动作选择.json').read_text())
        fixed=[{'path':v,'text':(pr/v).read_text()} for v in stage['parts']]
        request.update(stage=stage['stage'],action_ready=True,fixed_parts=fixed,
                       system_prompt='\n\n'.join(p['text'].strip() for p in fixed),
                       response_schema=json.loads((pr/stage['schema']).read_text()),response_schema_path=stage['schema'])
    else:
        lines.append('从当前可交互区块出发，没有已验证的到达路径；不猜测返回边，不生成点击请求。')
    lines.append('无动作记录不等于功能未完成；已有尝试也不代表区块探索完成。')
    request['navigation_path']=path
    request['source']['working_region']=region_ref
    request['user_prompt']=request['dynamic_prompt']='\n'.join(lines)
    return request


def assemble_region_choice(root, graph, observation_ref, region_ref):
    """Saved-graph replay adapter; uses the same record schema and renderer."""
    state=graph_state(graph,observation_ref)
    if region_ref not in state['interactive_regions']:
        raise ValueError('working Region is not a current observation candidate')
    return assemble_context(root,region_records(graph,observation_ref),state,region_ref)


def resolve_action_operations(records, run):
    import json
    from pathlib import Path
    run=Path(run)
    # Early manual records omitted operation; recover only from matching delivery evidence.
    for rid,region in records.items():
        for aid,action in region['actions'].items():
            if action.get('operation'):continue
            dispatch_file=run/'action_attempts'/aid/'dispatch.json'
            if not dispatch_file.exists():continue
            dispatch=json.loads(dispatch_file.read_text())
            if dispatch.get('source_region')==rid and dispatch.get('source_control')==action['control']:
                action['operation']=dispatch.get('action',{}).get('kind')


def assemble_current_context(root, run, region_ref=None):
    import json
    from pathlib import Path
    run=Path(run);pointer=json.loads((run/'knowledge_current.json').read_text())
    snapshot=run/pointer['snapshot']
    source=json.loads((snapshot/'source.json').read_text())
    if source.get('record_format')!='region_image_knowledge':
        raise ValueError('historical record layout; rebuild saved evidence before reading current knowledge')
    records={p.parent.name:json.loads(p.read_text()) for p in (snapshot/'regions').glob('*/region.json')}
    state=json.loads((snapshot/'runtime_state.json').read_text())
    if state.get('next_action_mode')=='discover':raise ValueError('discovery required before action context')
    if region_ref is None:region_ref=state['working_region']
    if (snapshot/'recovery.json').exists():
        recovery=json.loads((snapshot/'recovery.json').read_text())
        if recovery['actions']:state['recovery_arrival']=recovery['actions'][-1]
    resolve_action_operations(records,run)
    # Resolve references only in this in-memory request, never rewrite knowledge.
    for ref,r in records.items():
        for c in r['controls'].values():
            for v in c['observations']:
                if v['image']:v['image']=str((snapshot/f'regions/{ref}'/v['image']).resolve())
    if state['observation'].get('image'):
        state['observation']['image']=str((run/state['observation']['image']).resolve())
    result=assemble_context(root,records,state,region_ref)
    result['source']['snapshot']=pointer['snapshot']
    return result


def bind_action_target(request, proposal):
    """Conservative linkage to recorded candidates, not a live identity verifier.

    Never guess nearest controls or enlarge text boxes into unknown row bounds.
    Positions must agree with a unique appearance match in the supplied screenshot.
    """
    base = {'region_ref':request['source']['region'],
            'observation_ref':request['source']['observation'], 'control_ref':None,
            'working_region':request['source'].get('working_region',request['source']['region'])}
    if proposal.get('action') == 'none':
        return {**base, 'status':'no_action'}
    if proposal.get('action') != 'tap':
        return {**base, 'status':'unresolved', 'reason':'unsupported operation'}
    x, y = proposal.get('x'), proposal.get('y')
    if any(isinstance(v, bool) or not isinstance(v, (int,float)) for v in (x,y)):
        return {**base, 'status':'unresolved', 'reason':'missing position'}
    target = str(proposal.get('target','')).strip().casefold()
    from pathlib import Path
    import importlib.util
    spec=importlib.util.spec_from_file_location('stepwise_image_match',Path(__file__).with_name('image_match.py'))
    matcher=importlib.util.module_from_spec(spec);spec.loader.exec_module(matcher)
    frames=request.get('image_refs',[])
    if len(frames)!=1 or not Path(frames[0]).is_file():
        return {**base,'status':'unresolved','reason':'current screenshot is missing'}
    hits=[]
    for c in request['backend_candidates']:
        names=[str(c.get(k,'')).strip().casefold() for k in ('name','icon_description')]
        if not target or target not in names:continue
        if not c.get('image') or not Path(c['image']).is_file():continue
        match=matcher.locate(c['image'],frames[0])
        if not match['accepted']:continue
        left,top,right,bottom=match['box']
        if left<=x<right and top<=y<bottom:hits.append(c)
    if len(hits)==1:
        return {**base,'status':'matched','control_ref':hits[0]['id'],
                'basis':'exact description and unique crop match in supplied frame; live check still required'}
    return {**base,'status':'unresolved','reason':'description, image and click position do not uniquely agree'}
