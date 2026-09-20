"""Update requests and validation; register_update publishes accepted records."""
import json
from pathlib import Path
import jsonschema


def build_update_request(root, dynamic, screenshots):
    """Keep model inputs separate from internal evidence metadata and routing."""
    pr = Path(root) / '遍历prompt'
    stage = json.loads((pr / '流程/03_结果核对.json').read_text())
    parts = [{'path':p, 'text':(pr / p).read_text()} for p in stage['parts']]
    return {'role':'observation_update', 'stage':stage['stage'],
            'system_prompt':'\n\n'.join(p['text'] for p in parts),
            'user_prompt':json.dumps(dynamic, ensure_ascii=False, indent=2),
            'screenshots':list(screenshots),
            'response_schema':json.loads((pr / stage['schema']).read_text()),
            'fixed_parts':parts}


def route_update(root, reply, receipt):
    """Validate a candidate, then propose a branch. Caller must commit before use.

    This does not establish visual truth, resolve region identities, overwrite
    execution receipts or make a failed delivery into a semantic exception.
    """
    schema = json.loads((Path(root) / '遍历prompt/输出格式/动作后更新.schema').read_text())
    try:
        jsonschema.validate(reply, schema)
    except jsonschema.ValidationError as exc:
        raise ValueError('invalid update: ' + exc.message) from exc
    if receipt.get('exit_code') != 0:
        return {'status':'execution_unconfirmed', 'next_action_mode':'review_execution',
                'reason':'delivery receipt does not confirm execution'}
    if reply['exploration_update']['attempt_status'] != 'executed':
        raise ValueError('update contradicts the confirmed execution receipt')
    if reply['exploration_update']['remaining_entries'] and reply['exploration_update']['region_completion'] == 'complete':
        raise ValueError('remaining entries contradict region completion')
    exception = reply['action_result']['exception']
    if exception == 'external_app' and (reply['regions'] or reply['controls']):
        raise ValueError('external-only foreground contradicts target-app interactive inventory')
    mode = {'external_app':'recover_scope', 'uncertain':'review_result', 'none':'explore'}[exception]
    reason = exception
    if exception == 'none' and not reply['regions']:
        mode, reason = 'review_result', 'no usable target-app Region; empty inventory is not completion'
    return {'status':'validated_candidate', 'next_action_mode':mode, 'reason':reason}
