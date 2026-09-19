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
