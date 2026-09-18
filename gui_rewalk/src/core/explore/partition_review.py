"""Check a new visual inventory's partition before its IDs are committed."""
import hashlib
import json
from copy import deepcopy

from .contracts import ACTIVE_SURFACE_GUIDANCE, CONTROL_ACTION_GUIDANCE, ReportCorrections
from .settlement import SettlementContractError
from dataclasses import asdict, replace

PROTOCOL = 'partition_qualification.v1'
SCHEMA = {'type': 'object', 'properties': {
    'protocol': {'type': 'string', 'enum': [PROTOCOL]},
    'decision': {'type': 'string', 'enum': ['same', 'different', 'uncertain']},
    'reason': {'type': 'string'},
    **{key: {'type': 'boolean'} for key in ('foreground_confirmed', 'partition_confirmed', 'controls_confirmed')},
    'blocking_issues': {'type': 'array', 'items': {'type': 'string'}},
    'operation_checks': {'type': 'array', 'items': {'type': 'object', 'properties': {
        'path': {'type': 'string'}, 'action': {'type': 'string'},
        'field': {'type': 'string', 'enum': ['handling']}, 'eligible': {'type': 'boolean'},
        'evidence': {'type': 'string'},
        'affected_paths': {'type': 'array', 'items': {'type': 'string'}},
    }, 'required': ['path', 'action', 'field', 'eligible', 'evidence', 'affected_paths'], 'additionalProperties': False}},
}, 'required': ['protocol', 'decision', 'reason', 'foreground_confirmed', 'partition_confirmed',
    'controls_confirmed', 'blocking_issues', 'operation_checks'], 'additionalProperties': False}

PROMPT = ACTIVE_SURFACE_GUIDANCE + "\n" + CONTROL_ACTION_GUIDANCE + "\n" + """你是既有界面审核角色，检查主Agent新清单是否准确表达当前截图；不执行GUI、不判断历史身份。
编号由框架管理：新region_ref/element_ref留空是正确的，不能要求补编号或编造引用。parent_ref整数为本报告0起始父行，字符串为已有Region引用；不要把父行序号当全局ID。
只检查影响分区/物理控件识别的明确错误，不争论同义名称或要求唯一分区数量：
1. 只清点当前接管输入的前景。被接管的后方窗口仅为图像上下文，不能登记Region/Element/Operation，即使标为defer也不允许。
2. 明确可见容器内部被拆成多个独立功能组时保留父容器和parent_ref；不虚构容器，不把父子合成同一身份。
3. 同一列表中仅数据不同、结构和基础操作同构的成员不按数据值各建Region类型；归列表Region，可选一个明确可见成员作代表。展开产生独立编辑任务上下文时须增结果Region；内联时属于可见来源容器的子区，触发控件保持来源职责。不同功能入口不能因外观同为列表项就省略。
4. 明确纯说明的静态标签/读数/对象标识归区块说明；不能编造操作。文字、数值或没有按钮边框本身不证明不可交互，可编辑内容和导航也可呈文字样式；交互语义不确定时保留为待探查候选，不把猜测当已证实错误。每个Element对应具体物理控件，不能把多个独立按钮概括成一个集合控件；代表法仅用于同质数据条目；独立配置选项、导航入口和同一对象内部的独立控件仍分别登记，不用一个代表替掉。
5. 当前图清晰可见的独立功能入口不能漏掉；截断内容可以保留未完成，不要求穷举滚动数据或进行GUI验证。
先检查完以上各项，一次列出所有能明确确认的相关错误，不只报告第一项。清单满足要求用same；有明确错误用different并在reason逐项用给出的path点名报告行/控件及最小修改；看不清用uncertain。不为补不确定功能编造按钮，不因界面未探索就拒绝正确可见清单。
若有repair_review，它只提供同一Attempt/截图的历史候选、意见和实际编辑事实，不是正确答案或新的动作授权。历史路径仅属于随附的原候选，不能直接当当前路径。对照当前图与page_report，在reason逐项说明此前问题已修、仍缺或证据不足；没有再提到不表示已修。继续检查当前全图和新增错误，特别核对replace/remove是否丢掉原本正确的独立控件。缺其他入口时应保留已正确对应的条目并新增缺项；一条确实混写多个按钮才需拆分；原条目错误才替换/移除，不能一概禁止replace。给主Agent的修改路径只使用当前page_report路径；登记不等于执行，不要求新增合同不支持的动作。
"""

PROMPT += """\n使用partition_qualification.v1。分别确认当前前景、分区、全部已报告控件对应；其余身份/来源/动作结果由原检查处理。
任何遗漏、归属、遮挡、身份或落点依赖不确定放入blocking_issues，不能归为可隔离问题。
只有独立控件当前操作资格/handling争议可以operation_checks列出：精确到operations数组项的path、action、field=handling、eligible=false、当前可见依据evidence、完整影响范围affected_paths。影响其他操作/定位时必须阻断。
有独立争议仍输出different，不改为same。没有争议输出same；operation_checks可为空。
如qualification_gaps附带待复查操作，逐一根据当前图核对；只有新证据确实解除原资格争议才对其当前候选路径写eligible=true，并具体说明证据。不因重启、新截图或新路线假定资格恢复。
"""


def operation_paths(report):
    return {f'/regions/{region_index}/elements/{element_index}/operations/{operation_index}': operation
        for region_index, region in enumerate(report.regions)
        for element_index, element in enumerate(region.elements)
        for operation_index, operation in enumerate(element.operations)}


def qualification_gaps(ledger):
    gaps = {}
    for event in ledger.events:
        payload = event['payload']
        if event['kind'] == 'operation_qualification_isolated':
            gaps[payload['operation_id']] = payload
        elif event['kind'] == 'operation_qualification_resolved':
            gaps.pop(payload['operation_id'], None)
    return {ref: gap for ref, gap in gaps.items() if ref in ledger.operations}


def route_links(ledger):
    return sorted({(edge.source_state_id, edge.target_state_id, str(edge.action.get('operation_ref', '')))
        for edge in ledger.transitions if ledger.attempts.get(edge.attempt_id)
        and ledger.attempts[edge.attempt_id].outcome == 'success'})


def active_revisits(ledger):
    active = set()
    for event in ledger.events:
        if event['kind'] == 'qualification_revisit_requested':
            active.add(event['payload']['operation_id'])
        elif event['kind'] in {'qualification_revisit_finished', 'operation_qualification_resolved'}:
            active.discard(event['payload']['operation_id'])
    return active & qualification_gaps(ledger).keys()


def wake_qualification_revisits(ledger):
    from .region_routes import plan_region_route
    for operation_id, gap in qualification_gaps(ledger).items():
        operation = ledger.operations[operation_id]
        task = ledger.operation_task(operation_id)
        if task is None or operation.attempt_count or task.status != 'deferred':
            continue
        seen = gap.get('route_links', [])
        for event in ledger.events:
            if event['kind'] == 'qualification_revisit_requested' and event['payload']['operation_id'] == operation_id:
                seen = event['payload']['route_links']
        route = plan_region_route(ledger, current_state_id=ledger.current_state_id, target_region_id=operation.region_id)
        known = {tuple(link) for link in seen}
        edges = {edge.transition_id: edge for edge in ledger.transitions}
        new_route = any((edges[step['evidence_transition_ref']].source_state_id,
            step['expected_target_state_ref'], step['operation_ref']) not in known for step in route['steps'])
        if route['status'] != 'ready' or not new_route:
            continue
        task.status = 'pending'
        ledger.event('qualification_revisit_requested', operation_id=operation_id, route=route,
            route_links=route_links(ledger), reason='New verified route permits observation, not execution')


def qualification_report(report, review):
    checks = {item['path']: item for item in (review or {}).get('operation_checks', [])}
    return replace(report, regions=[replace(region, elements=[replace(element, operations=[
        replace(operation, handling='defer', reason=checks[path]['evidence'])
        if path in checks and not checks[path]['eligible'] else operation
        for operation_index, operation in enumerate(element.operations)
        for path in [f'/regions/{region_index}/elements/{element_index}/operations/{operation_index}']])
        for element_index, element in enumerate(region.elements)])
        for region_index, region in enumerate(report.regions)])


def validate_qualification_dependencies(report, review, ledger, previous_action):
    for item in (review or {}).get('operation_checks', []):
        if item['eligible']:
            continue
        parts = item['path'].split('/')
        element = report.regions[int(parts[2])].elements[int(parts[4])]
        operation = element.operations[int(parts[6])]
        completed = previous_action and any(action.completed and action.element_ref == element.element_ref
            for action in previous_action.element_actions)
        attempt = ledger.attempts.get(previous_action.attempt_ref) if previous_action else None
        bound = ledger.operations.get(attempt.action.get('operation_ref', '')) if attempt else None
        if (completed or attempt and bound is None or bound and (
                bound.element_id == element.element_ref or operation.operation_ref in
                {bound.operation_id, bound.canonical_operation_id})):
            raise SettlementContractError(code='PARTITION_RESULT_DEPENDENCY', field_path=item['path'],
                expected='qualification dispute independent of the pending result', received=item['evidence'],
                message='争议操作参与当前动作结果，不能局部放行。')


def verify_partition(agent, *, report, screenshot, cache, force=False, attempt_ref='', edit_trace=None, gaps=None):
    cache.pop('qualification', None)
    scope = (attempt_ref, hashlib.sha256(screenshot).hexdigest())
    if cache.get('scope') != scope:
        cache.clear()
        cache['scope'] = scope
    if report is None or (not force and not any(
            not r.region_ref or any(not e.element_ref for e in r.elements)
            for r in report.regions)):
        return None
    reviewer = getattr(agent, 'review_partition', None)
    if not callable(reviewer):
        return None
    proposal = {'regions': [
        {'report_index': i, 'path': f'/regions/{i}', 'region_ref': r.region_ref, 'parent_ref': r.parent_ref,
         'name': r.name, 'summary': r.summary,
         'elements': [{'path': f'/regions/{i}/elements/{j}', 'element_ref': e.element_ref, 'name': e.name,
                       'observation': e.observation,
                       'operations': [{'action': op.action, 'target': op.target, 'handling': op.handling}
                                      for op in e.operations]} for j, e in enumerate(r.elements)],
         'region_operations': [{'action': op.action, 'direction': op.direction,
                                'target': op.target} for op in r.region_operations]}
        for i, r in enumerate(report.regions)]}
    key = (json.dumps(proposal, ensure_ascii=False, sort_keys=True),
           json.dumps(edit_trace or [], ensure_ascii=False, sort_keys=True),
           PROTOCOL, json.dumps(gaps or {}, ensure_ascii=False, sort_keys=True))
    if cache.get('key') == key:
        result = cache['result']
    else:
        payload = {'page_report': proposal}
        payload['qualification_gaps'] = gaps or {}
        previous = cache.get('reviews', [])
        if previous or edit_trace:
            payload['repair_review'] = {'attempt_ref': attempt_ref, 'image_sha256': scope[1],
                'previous_reviews': deepcopy(previous), 'edits': deepcopy(edit_trace or [])}
        result = reviewer(payload=payload, screenshots=[screenshot])
        # Only actual reviews enter the same-observation history; a cached
        # rejection neither adds a round nor drops an earlier unmentioned issue.
        cache['reviews'] = [*previous, {'candidate': deepcopy(proposal),
            'decision': result.get('decision') if isinstance(result, dict) else None,
            'reason': str(result.get('reason') or '') if isinstance(result, dict) else ''}][-ReportCorrections().limit:]
        cache.update(key=key, result=result)
    decision = result.get('decision') if isinstance(result, dict) else None
    reason = str(result.get('reason') or '').strip() if isinstance(result, dict) else ''
    qualification = None
    if isinstance(result, dict) and result.get('protocol') == PROTOCOL:
        paths = operation_paths(report)
        checks = result.get('operation_checks')
        valid = (all(result.get(key) is True for key in (
            'foreground_confirmed', 'partition_confirmed', 'controls_confirmed'))
            and result.get('blocking_issues') == [] and isinstance(checks, list))
        seen = set()
        for item in checks if isinstance(checks, list) else []:
            path = item.get('path') if isinstance(item, dict) else None
            if (not isinstance(path, str) or path not in paths or path in seen or item.get('action') != paths[path].action
                    or item.get('field') != 'handling' or type(item.get('eligible')) is not bool
                    or not str(item.get('evidence') or '').strip() or item.get('affected_paths') != [path]):
                valid = False
            if isinstance(path, str):
                seen.add(path)
        disputed = any(item.get('eligible') is False for item in checks or [] if isinstance(item, dict))
        if valid and reason and ((decision == 'different' and disputed) or (decision == 'same' and not disputed)):
            qualification = {**deepcopy(result), 'candidate': asdict(report), 'image_sha256': scope[1]}
            cache['qualification'] = qualification
        else:
            decision = 'invalid qualification evidence'
    if (decision != 'same' and qualification is None) or not reason:
        raise SettlementContractError(code='PARTITION_VISUAL_UNCONFIRMED',
            field_path='page_report', expected='visible functional containers and concrete controls',
            received=str(decision),
            message=f'新清单分区未通过视觉核对：{reason or "审核回复无有效判定"}。'
                    '只修正指出的边界/控件与必要父引用，保留无关正确内容，不执行GUI或编造动作。')
    return reason
