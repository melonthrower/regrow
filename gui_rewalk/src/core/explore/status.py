"""Code-derived exploration status bar and compact Agent context."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .ledger import ExplorationLedger
from .models import OPEN_OPERATION_STATES, Operation, Task
from .tasks import directed_state_distances, task_source_states


def operation_identity_ref(
    ledger: ExplorationLedger,
    operation_id: str,
) -> str:
    """Return the Region-owned identity exposed to the main Agent."""
    operation = ledger.operations.get(operation_id)
    if operation is None:
        return operation_id
    return operation.canonical_operation_id or operation.operation_id


def current_operation_binding(
    ledger: ExplorationLedger,
    operation_id: str,
    *,
    state_id: str = "",
) -> Optional[Operation]:
    """Resolve one stable Region Operation to its current local owner."""
    source = ledger.operations.get(operation_id)
    current_state_id = state_id or ledger.current_state_id
    if source is None or not current_state_id:
        return None
    stable_ref = operation_identity_ref(ledger, source.operation_id)
    matches: List[Operation] = []
    seen: set[str] = set()
    for occurrence in ledger.state_occurrences(current_state_id):
        if occurrence.region_id != source.region_id:
            continue
        for candidate in ledger.occurrence_operations(
                occurrence.occurrence_id):
            if (candidate.operation_id in seen
                    or operation_identity_ref(
                        ledger, candidate.operation_id) != stable_ref
                    or candidate.action != source.action
                    or candidate.scope != source.scope
                    or candidate.direction != source.direction
                    or candidate.status not in OPEN_OPERATION_STATES):
                continue
            seen.add(candidate.operation_id)
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def _task_text(ledger: ExplorationLedger, task: Optional[Task]) -> str:
    if task is None:
        if not ledger.current_state_id:
            return "首次识别并完整清点当前页面"
        return "暂无可运行任务"
    if task.kind == "survey_page":
        state = ledger.states.get(task.state_id)
        page = ledger.pages.get(state.page_id) if state else None
        if ledger.current_state_id != task.state_id:
            return (
                f"先导航回待清点状态 {page.name if page else task.state_id} / "
                f"{state.name if state else task.state_id}，再完成页面清点"
            )
        return f"清点页面 {page.name if page else task.state_id} / {state.name if state else ''}"
    source_operation = ledger.operations.get(task.operation_id)
    if source_operation is None:
        return f"探索未知操作 {task.operation_id}"
    current_binding = current_operation_binding(ledger, task.operation_id)
    operation = current_binding or source_operation
    region = ledger.regions.get(operation.region_id)
    element = ledger.elements.get(operation.element_id)
    owner = (
        f"Element“{element.name}”" if element is not None
        else "Region 整体"
    )
    direction = f" direction={operation.direction}" if operation.direction else ""
    if (current_binding is None
            and ledger.current_state_id not in task_source_states(ledger, task)):
        return (
            f"先导航到操作来源，再探索 {region.name if region else operation.region_id} "
            f"的 {owner} 中“{operation.action}{direction} {operation.target}”"
        )
    verb = "确认参数" if operation.parameter_status == "unknown" else "探索"
    return (
        f"{verb} {region.name if region else operation.region_id} 的 {owner} 中“"
        f"{operation.action}{direction} {operation.target}”"
    )


def render_status_bar(
    ledger: ExplorationLedger,
    task: Optional[Task],
    *,
    system_scope: str,
    pending_attempt_id: str = "",
    correction: str = "",
    rejection_count: int = 0,
    rejection_limit: int = 0,
) -> str:
    page = ledger.pages.get(ledger.current_page_id)
    state = ledger.states.get(ledger.current_state_id)
    lines = ["探索状态栏："]
    lines.append(
        "- 当前位置：" + (
            f"{page.page_id}（{page.name}） / {state.state_id}（{state.name}）"
            if page and state else "尚未登记"
        )
    )
    lines.append(f"- 系统前景判断：{system_scope}")
    lines.append(f"- 当前探索焦点：{_task_text(ledger, task)}")
    lines.append(
        "- 本轮回填合同：app_scope=target_app 时 screen 必须非空并描述最新截图；"
        + (
            f"previous_action 必须结算 {pending_attempt_id}"
            if pending_attempt_id else "没有待结算动作，previous_action 必须为 null"
        )
    )
    if task and task.strategy:
        lines.append(f"- 当前思路：{task.strategy}")
    if pending_attempt_id:
        lines.append(
            f"- 待结算动作：{pending_attempt_id} 已由框架真实执行；"
            f"previous_action.attempt_ref 必须原样填 {pending_attempt_id}；"
            "比较图1/图2，无可见变化也填 no_effect"
        )
    if task and task.attempt_count:
        lines.append(f"- 当前任务已执行尝试：{task.attempt_count} 次")
    if (task is not None
            and task.kind == "explore_operation"
            and not pending_attempt_id
            and task.status == "active"):
        last_attempt = next((
            item for item in reversed(list(ledger.attempts.values()))
            if item.task_id == task.task_id
        ), None)
        if last_attempt is not None and last_attempt.outcome == "no_effect":
            actual_owner = str(
                last_attempt.action.get("owner_ref") or "").strip()
            actual_owner_note = (
                f"上次实际 owner_ref={actual_owner}；"
                if actual_owner else "上次动作没有绑定 owner_ref；"
            )
            lines.append(
                f"- 当前决策约束：{last_attempt.attempt_id} 已结算为 no_effect；"
                "没有待结算动作，previous_action 必须为 null。"
                f"{actual_owner_note}当前操作任务仍未结束；不要原样重复。"
                "若最新截图仍显示该 owner，可显著改变可靠点位重试一次；"
                "否则用空 owner_ref 的恢复动作；"
                "达到确定性上限后框架会保留 failed gap。"
            )
    if correction:
        lines.append(f"- 必须修正：{correction}")
    if rejection_count and rejection_limit:
        lines.append(
            f"- 当前任务动作拒绝：{rejection_count}/{rejection_limit} 次；"
            "达到上限会如实记为失败并继续其他任务"
        )
    return "\n".join(lines)


def current_page_record(
    ledger: ExplorationLedger,
    *,
    state_id: str = "",
) -> Dict[str, Any]:
    state = ledger.states.get(state_id or ledger.current_state_id)
    page = ledger.pages.get(state.page_id if state else "")
    if page is None or state is None:
        return {}
    regions: List[Dict[str, Any]] = []
    for occurrence in ledger.state_occurrences(state.state_id):
        region = ledger.regions[occurrence.region_id]
        variant = ledger.ensure_occurrence_variant(occurrence.occurrence_id)
        elements = []
        for element in ledger.variant_elements(variant.variant_id):
            elements.append({
                "element_ref": element.element_id,
                "name": element.name,
                "operations": [{
                    "operation_ref": operation_identity_ref(
                        ledger, operation.operation_id),
                    "action": operation.action,
                    "target": operation.target,
                    "status": operation.status,
                    "reason": operation.reason,
                    "result": operation.result,
                    "parameter_status": operation.parameter_status,
                    "parameter_summary": operation.parameter_summary,
                    "parameter_evidence_refs": list(
                        operation.parameter_evidence_refs),
                } for operation in ledger.element_operations(
                    element.element_id)],
            })
        regions.append({
            "region_ref": region.region_id,
            "variant_ref": occurrence.variant_id,
            "name": occurrence.name,
            "summary": occurrence.summary,
            "memory": region.memory or occurrence.summary,
            "elements": elements,
            "region_operations": [{
                "operation_ref": operation_identity_ref(
                    ledger, operation.operation_id),
                "action": operation.action,
                "target": operation.target,
                "direction": operation.direction,
                "status": operation.status,
                "reason": operation.reason,
                "result": operation.result,
                "parameter_status": operation.parameter_status,
                "parameter_summary": operation.parameter_summary,
                "parameter_evidence_refs": list(
                    operation.parameter_evidence_refs),
            } for operation in ledger.variant_operations(variant.variant_id)
              if operation.scope == "region"],
        })
    return {
        "page_ref": page.page_id,
        "page_name": page.name,
        "page_summary": page.summary,
        "state_ref": state.state_id,
        "state_name": state.name,
        "state_summary": state.summary,
        "survey_complete": state.survey_complete,
        "regions": regions,
    }


def semantic_exploration_focus(
    ledger: ExplorationLedger,
    task: Optional[Task],
) -> Dict[str, Any]:
    """Project a compact semantic focus from the one persistent graph."""
    operation = (
        ledger.operations.get(task.operation_id)
        if task is not None and task.kind == "explore_operation" else None
    )
    source_state = ledger.states.get(task.state_id if task is not None else "")
    page = ledger.pages.get(
        source_state.page_id if source_state is not None
        else ledger.current_page_id
    )
    region = ledger.regions.get(operation.region_id if operation else "")
    identity = (
        ledger.representative_probe_identity(operation.operation_id)
        if operation is not None else None
    ) or ledger.canonical_operations.get(
        operation.canonical_operation_id if operation else "")
    path = [item for item in (
        page.name if page else "",
        region.name if region else "",
        operation.target if operation else "",
    ) if item]
    region_memories: List[Dict[str, str]] = []
    seen: set[str] = set()
    if page is not None:
        for state_id in page.state_ids:
            for occurrence in ledger.state_occurrences(state_id):
                if occurrence.region_id in seen:
                    continue
                seen.add(occurrence.region_id)
                item = ledger.regions[occurrence.region_id]
                region_memories.append({
                    "region_ref": item.region_id,
                    "name": item.name,
                    "memory": item.memory or item.summary,
                })
    representative_probe = None
    if identity is not None and identity.representative_operation_ids:
        representative_probe = {
            "operation_ref": identity.canonical_operation_id,
            "goal": identity.representative_goal,
            "member_owner_refs": [
                ledger.operations[item].element_id
                for item in (
                    identity.representative_member_operation_ids
                    or identity.representative_operation_ids)
            ],
            "representative_owner_refs": [
                ledger.operations[item].element_id
                for item in identity.representative_operation_ids
            ],
            "completed_owner_refs": [
                ledger.operations[item].element_id
                for item in identity.representative_operation_ids
                if ledger.operations[item].status == "verified"
            ],
        }
    result = {
        "path": path,
        "goal": (
            f"探索 {operation.action} {operation.target} 及其显露的功能表面"
            if operation is not None else
            f"清点 {page.name} 的功能表面" if page is not None else
            "识别并清点当前应用"
        ),
        "region_memories": region_memories,
        "representative_probe": representative_probe,
    }
    return result


def pending_action_record(
    ledger: ExplorationLedger,
    attempt_ref: str,
) -> Dict[str, Any]:
    """Echo the exact model-facing owner facts for one pending Attempt."""
    attempt = ledger.attempts.get(attempt_ref)
    if attempt is None:
        return {}
    action = attempt.action
    operation = ledger.operations.get(str(action.get("operation_ref") or ""))
    identity = (
        ledger.representative_probe_identity(operation.operation_id)
        if operation is not None else None
    ) or ledger.canonical_operations.get(
        operation.canonical_operation_id if operation else "")
    representative_same_kind_required = bool(
        operation is not None
        and identity is not None
        and operation.operation_id in identity.representative_operation_ids
        and all(
            item == operation.operation_id
            or ledger.operations[item].status == "verified"
            for item in identity.representative_operation_ids
        )
    )
    result = {
        "attempt_ref": attempt.attempt_id,
        "kind": str(action.get("kind") or ""),
        "owner_ref": str(action.get("owner_ref") or ""),
        "target": str(action.get("target") or ""),
        "direction": str(action.get("direction") or ""),
        "parameter_confirmation_required": bool(
            operation is not None
            and operation.parameter_status == "unknown"),
        "parameter_status": (
            operation.parameter_status if operation is not None else ""),
        "parameter_summary": (
            operation.parameter_summary if operation is not None else ""),
        "allowed_function_region_refs": [
            occurrence.region_id
            for occurrence in ledger.state_occurrences(
                attempt.source_state_id)
        ],
    }
    if representative_same_kind_required:
        result["representative_same_kind_required"] = True
    return result


def known_graph(ledger: ExplorationLedger) -> Dict[str, Any]:
    distances = directed_state_distances(ledger, ledger.current_state_id)
    states = []
    for state in ledger.states.values():
        page = ledger.pages[state.page_id]
        states.append({
            "page_ref": page.page_id,
            "page_name": page.name,
            "state_ref": state.state_id,
            "state_name": state.name,
            "distance": distances.get(state.state_id),
        })
    connections = [{
        "from": item.source_state_id,
        "to": item.target_state_id,
        "action": item.action.get("target") or item.action.get("kind"),
    } for item in ledger.transitions]
    return {"states": states, "connections": connections}


def recent_actions(
    ledger: ExplorationLedger,
    *,
    task_id: str,
    limit: int = 6,
) -> List[Dict[str, Any]]:
    task = ledger.tasks.get(task_id)
    focus_operation_ref = (
        operation_identity_ref(ledger, task.operation_id)
        if task is not None and task.kind == "explore_operation" else ""
    )
    relevant = [
        item for item in ledger.attempts.values()
        if item.task_id == task_id
    ]
    result = []
    for item in relevant[-limit:]:
        actual_local_ref = str(item.action.get("operation_ref") or "")
        actual_operation_ref = operation_identity_ref(
            ledger, actual_local_ref)
        result.append({
            "attempt_ref": item.attempt_id,
            "focus_operation_ref": focus_operation_ref,
            "actual_operation_ref": actual_operation_ref,
            "actual_region_ref": (
                ledger.operations[actual_local_ref].region_id
                if actual_local_ref in ledger.operations else ""
            ),
            "actual_element_ref": (
                ledger.operations[actual_local_ref].element_id
                if actual_local_ref in ledger.operations else ""
            ),
            "source_state_ref": item.source_state_id,
            "target_state_ref": item.target_state_id,
            "outcome": item.outcome,
            "visible_result": item.visible_result,
            "completed_focus": bool(
                focus_operation_ref
                and actual_operation_ref == focus_operation_ref
                and item.outcome == "success"),
        })
    return result


__all__ = [
    "current_operation_binding", "current_page_record", "known_graph",
    "operation_identity_ref", "pending_action_record", "recent_actions",
    "render_status_bar", "semantic_exploration_focus",
]
