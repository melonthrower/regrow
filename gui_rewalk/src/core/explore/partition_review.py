"""Check a new visual inventory's partition before its IDs are committed."""
import hashlib
import json
from copy import deepcopy

from .contracts import ACTIVE_SURFACE_GUIDANCE, CONTROL_ACTION_GUIDANCE, ReportCorrections
from .settlement import SettlementContractError
from .state_review import SCHEMA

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


def verify_partition(agent, *, report, screenshot, cache, force=False, attempt_ref='', edit_trace=None):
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
           json.dumps(edit_trace or [], ensure_ascii=False, sort_keys=True))
    if cache.get('key') == key:
        result = cache['result']
    else:
        payload = {'page_report': proposal}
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
    if decision != 'same' or not reason:
        raise SettlementContractError(code='PARTITION_VISUAL_UNCONFIRMED',
            field_path='page_report', expected='visible functional containers and concrete controls',
            received=str(decision),
            message=f'新清单分区未通过视觉核对：{reason or "审核回复无有效判定"}。'
                    '只修正指出的边界/控件与必要父引用，保留无关正确内容，不执行GUI或编造动作。')
    return reason
