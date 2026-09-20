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


def region_records(graph):
    """Region-owned working view; raw observations/attempts remain the evidence source."""
    records = {}
    for region in graph['regions']:
        ref = region['id']
        records[ref] = {
            'id':ref,
            'region':deepcopy(region),
            'controls':[deepcopy(c) for c in graph['controls'] if c['owner_ref']==ref],
            'observations':[o['id'] for o in graph['observations'] if ref in o['region_refs']],
            'background_observations':[
                {'observation_ref':o['id'], 'model_proposal':deepcopy(p)}
                for o in graph['observations']
                for p in o.get('previous_region_proposals', []) if p['region_ref']==ref],
            'transitions':[],
            'reached_by':[],
            'record_origin':'program_projection_of_model_proposals_and_actual_attempts',
        }
    for transition in region_transitions(graph):
        records[transition['source_region']]['transitions'].append(transition)
        records[transition['target_region']]['reached_by'].append({
            'source_region':transition['source_region'],
            'source_control':transition['source_control'],
            'attempt':transition['attempt'],
        })
    return records


def assemble_region_choice(root, graph, observation_ref, region_ref):
    """Build a saved-graph choice request, not a claim about the live device.

    Counts describe represented control entries, not operations/function coverage.
    Missing action_edges is unknown; an empty list is only the supplied scope.
    Observation list order is the chronology of this experiment's graph contract.
    """
    import json
    from pathlib import Path

    regions = {r['id']: r for r in graph['regions']}
    controls = {c['id']: c for c in graph['controls']}
    observations = graph['observations']
    positions = {o['id']: i for i, o in enumerate(observations)}
    obs = observations[positions[observation_ref]]
    if region_ref not in obs['region_refs']:
        raise ValueError('working Region is not a current observation candidate')
    region = regions[region_ref]
    visible = set(obs['control_refs'])
    local = [c for c in graph['controls'] if c['owner_ref'] == region_ref and c['id'] in visible]
    supplied = graph.get('action_edges') is not None
    edges = []
    for edge in graph.get('action_edges') or []:
        control = controls.get(edge['source_control'])
        if control is None or control['owner_ref'] != edge['source_region']:
            raise ValueError('action references unknown control or inconsistent Region owner')
        if edge['source_region'] not in regions:
            raise ValueError('unknown source Region')
        if any(t not in regions for t in edge.get('after_interactive_region_proposals', [])):
            raise ValueError('unknown target Region')
        before, after = edge.get('before_observation'), edge.get('after_observation')
        if before not in positions or (after is not None and after not in positions):
            raise ValueError('action references unknown observation')
        # The after observation certifies which snapshot includes the outcome.
        # An unsettled attempt belongs after its before frame, never before it.
        if ((after is not None and positions[after] <= positions[observation_ref])
                or (after is None and positions[before] < positions[observation_ref])):
            edges.append(edge)

    def label(c):
        p = c['proposal']
        return p.get('text') or p.get('icon_appearance') or '未命名控件'

    progress = {'registered_controls':len(local), 'controls_with_delivery':0,
                'controls_with_observed_effect':0, 'controls_with_unresolved_attempts':0,
                'controls_without_record':0 if supplied else None,
                'completion':'not_assessed', 'scope':'supplied_graph_current_region_controls'}
    lines = [f"当前探索区块：{region['proposal']['name']}（模型候选）",
             '历史范围：所提供图中截至本次观察的记录；截图为保存帧，不证明设备当前状态。',
             '', '本区块入口进度：']
    backend_candidates = deepcopy(local)
    status_by_control = {}
    for control in local:
        attempts = [e for e in edges if e['source_control'] == control['id']]
        delivered = [e for e in attempts if e.get('delivery') == 'executed_receipt_zero']
        observed = [e for e in delivered if e.get('model_result', {}).get('status') == 'observed_effect']
        unresolved = [e for e in attempts if e.get('delivery') != 'executed_receipt_zero'
                      or e.get('model_result', {}).get('status') != 'observed_effect']
        progress['controls_with_delivery'] += bool(delivered)
        progress['controls_with_observed_effect'] += bool(observed)
        progress['controls_with_unresolved_attempts'] += bool(unresolved)
        if supplied and not attempts:
            progress['controls_without_record'] += 1
        if not supplied:
            status = '未提供动作记录，进度未知'
        elif not attempts:
            status = '所提供图中无动作记录'
        else:
            status = ('有执行回执' if delivered else '有尝试记录，执行未确认')
            if observed:
                status += '；模型报告可见变化'
            if unresolved:
                status += '；存在未确认的尝试'
        lines.append(f'- {label(control)}：{status}')
        status_by_control[control['id']] = {'attempts':[e['attempt'] for e in attempts], 'summary':status}

    incoming = [e for e in edges if region_ref in e.get('after_interactive_region_proposals', [])
                and e.get('delivery') == 'executed_receipt_zero'
                and e.get('model_result', {}).get('status') == 'observed_effect']
    lines.extend(['', '已记录的进入路径：'])
    if incoming:
        e = incoming[-1]
        lines.append(f"{regions[e['source_region']]['proposal']['name']} → {label(controls[e['source_control']])} → {region['proposal']['name']}")
        lines.append('来源：实际执行回执与模型动作后观察；不代表已经验证返回路径。')
    else:
        lines.append('所提供记录中没有可用的进入路径。')
    # Only disclose the action that produced this observation, not an old action
    # falsely described as the latest action after a later observation.
    latest = [e for e in edges if e.get('after_observation') == observation_ref]
    lines.extend(['', '产生本次观察的动作：'])
    if latest:
        e = latest[-1]
        lines.append(f"目标：{label(controls[e['source_control']])}")
        lines.append('执行：' + ('回执确认已投递。' if e.get('delivery') == 'executed_receipt_zero' else '未确认。'))
        lines.append('模型结果原文：' + (e.get('model_result', {}).get('evidence') or '未提供结果描述。'))
    else:
        lines.append('未提供对应动作记录。')
    uncertainties = list(obs.get('uncertainties', []))
    if obs.get('foreground', {}).get('uncertainty'):
        uncertainties.append(obs['foreground']['uncertainty'])
    lines.extend(['', '本次观察的不确定事项（模型原文）：'])
    lines.extend('- ' + u for u in dict.fromkeys(uncertainties))
    if not uncertainties:
        lines.append('未提供；不表示没有不确定事项。')
    lines.extend(['', '区块完成情况：未评估。入口出现可见变化不等于功能完成，也不等于目标区块探索完成。'])
    dynamic = '\n'.join(lines)
    prompt_root = Path(root) / '遍历prompt'
    stage = json.loads((prompt_root / '流程/02_动作选择.json').read_text())
    fixed = [{'path':p, 'text':(prompt_root / p).read_text()} for p in stage['parts']]
    schema_path = stage['schema']
    schema = json.loads((prompt_root / schema_path).read_text())
    return {'stage':stage['stage'], 'system_prompt':'\n\n'.join(p['text'].strip() for p in fixed),
            'user_prompt':dynamic,
            'dynamic_prompt':dynamic, 'fixed_parts':fixed,
            'response_schema':schema, 'response_schema_path':schema_path,
            'image_refs':[obs['frame']], 'progress':progress, 'control_progress':status_by_control,
            'backend_candidates':backend_candidates, 'source':{'observation':observation_ref,'region':region_ref}}


def bind_action_target(request, proposal):
    """Conservative linkage to recorded candidates, not a live identity verifier.

    Never guess nearest controls or enlarge text boxes into unknown row bounds.
    Coordinates outside available evidence remain unresolved for later inspection.
    """
    base = {'region_ref':request['source']['region'],
            'observation_ref':request['source']['observation'], 'control_ref':None}
    if proposal.get('action') == 'none':
        return {**base, 'status':'no_action'}
    if proposal.get('action') != 'tap':
        return {**base, 'status':'unresolved', 'reason':'unsupported operation'}
    x, y = proposal.get('x'), proposal.get('y')
    if any(isinstance(v, bool) or not isinstance(v, (int,float)) for v in (x,y)):
        return {**base, 'status':'unresolved', 'reason':'missing position'}
    target = str(proposal.get('target','')).strip().casefold()
    hits = []
    for c in request['backend_candidates']:
        p = c['proposal']; box = p.get('bbox')
        if box and box['left'] <= x < box['right'] and box['top'] <= y < box['bottom']:
            hits.append(c)
    if len(hits) == 1:
        c = hits[0]; p = c['proposal']
        names = [str(p.get(k,'')).strip().casefold() for k in ('text','icon_appearance')]
        if target and target in names:
            return {**base, 'status':'matched', 'control_ref':c['id'],
                    'basis':'exact description and unique recorded box; live check still required'}
    return {**base, 'status':'unresolved', 'reason':'description and position do not uniquely agree with recorded candidates'}
