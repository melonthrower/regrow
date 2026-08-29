"""Framework-owned mapping from completed owner actions to Operations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .contracts import PreviousActionReport
from .ledger import ExplorationLedger
from .models import ActionAttempt


@dataclass(frozen=True)
class SettlementResult:
    operation_refs: tuple[str, ...]
    task_refs: tuple[str, ...]


def _source_variants(
    ledger: ExplorationLedger,
    state_id: str,
) -> set[str]:
    return {
        occurrence.variant_id
        for occurrence in ledger.state_occurrences(state_id)
        if occurrence.variant_id
    }


def _element_operation(
    ledger: ExplorationLedger,
    *,
    state_id: str,
    element_ref: str,
    action: str,
) -> str:
    element = ledger.elements.get(element_ref)
    if element is None or element.variant_id not in _source_variants(
            ledger, state_id):
        raise ValueError(
            f"Element {element_ref} is not in the Attempt source Variant")
    matches = [
        operation.operation_id
        for operation in ledger.element_operations(element_ref)
        if operation.action == action and operation.variant_id == element.variant_id
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Element {element_ref} action {action} is not unique in source Variant")
    return matches[0]


def _region_operation(
    ledger: ExplorationLedger,
    *,
    state_id: str,
    region_ref: str,
    action: str,
    direction: str,
) -> str:
    variants = _source_variants(ledger, state_id)
    matches = [
        operation.operation_id
        for operation in ledger.operations.values()
        if operation.region_id == region_ref
        and operation.variant_id in variants
        and operation.scope == "region"
        and operation.action == action
        and operation.direction == direction
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Region {region_ref} action {action}/{direction} is not unique "
            "in source Variant")
    return matches[0]


def resolve_action_operation(
    ledger: ExplorationLedger,
    *,
    state_id: str,
    owner_ref: str,
    action: str,
    direction: str = "",
) -> str:
    """Resolve one model-facing owner action to a local Operation binding."""
    if owner_ref in ledger.elements:
        if direction:
            raise ValueError("Element action cannot carry a Region direction")
        return _element_operation(
            ledger,
            state_id=state_id,
            element_ref=owner_ref,
            action=action,
        )
    if owner_ref in ledger.regions:
        return _region_operation(
            ledger,
            state_id=state_id,
            region_ref=owner_ref,
            action=action,
            direction=direction,
        )
    raise ValueError(f"unknown owner {owner_ref} in current source Variant")


def _mark_done(
    ledger: ExplorationLedger,
    operation_refs: Iterable[str],
    *,
    reason: str,
) -> tuple[str, ...]:
    task_refs: list[str] = []
    canonical_refs: set[str] = set()
    for operation_ref in operation_refs:
        operation = ledger.operations[operation_ref]
        operation.status = "verified"
        operation.result = reason
        if operation.canonical_operation_id:
            canonical_refs.add(operation.canonical_operation_id)
        for task in ledger.tasks.values():
            if task.kind == "explore_operation" and task.operation_id == operation_ref:
                task.status = "done"
                task.reason = reason
                task_refs.append(task.task_id)
                if ledger.current_task_id == task.task_id:
                    ledger.current_task_id = ""
    for operation in ledger.operations.values():
        if (operation.canonical_operation_id not in canonical_refs
                or operation.status not in {"pending", "active", "deferred", "failed"}):
            continue
        operation.status = "recorded"
        operation.reason = "同一 CanonicalOperation 已有真实完成证据。"
        for task in ledger.tasks.values():
            if task.kind == "explore_operation" and task.operation_id == operation.operation_id:
                task.status = "done"
                task.reason = operation.reason
                task_refs.append(task.task_id)
    return tuple(dict.fromkeys(task_refs))


def settle_completed_actions(
    ledger: ExplorationLedger,
    attempt: ActionAttempt,
    report: PreviousActionReport,
) -> SettlementResult:
    operation_refs: list[str] = []
    for item in report.element_actions:
        if item.completed:
            if item.action != str(attempt.action.get("kind") or ""):
                raise ValueError(
                    "completed Element action does not match the dispatched primitive")
            operation_refs.append(resolve_action_operation(
                ledger,
                state_id=attempt.source_state_id,
                owner_ref=item.element_ref,
                action=item.action,
            ))
    for item in report.region_actions:
        if item.completed:
            if (item.action != str(attempt.action.get("kind") or "")
                    or item.direction != str(
                        attempt.action.get("direction") or "")):
                raise ValueError(
                    "completed Region action does not match the dispatched primitive")
            operation_refs.append(resolve_action_operation(
                ledger,
                state_id=attempt.source_state_id,
                owner_ref=item.region_ref,
                action=item.action,
                direction=item.direction,
            ))
    memory_updates = []
    source_region_refs = {
        occurrence.region_id
        for occurrence in ledger.state_occurrences(attempt.source_state_id)
    }
    for item in report.function_info:
        region = ledger.regions.get(item.region_ref)
        if region is None or item.region_ref not in source_region_refs:
            raise ValueError(
                f"function_info Region {item.region_ref} is not in the source State")
        memory_updates.append((region, item.memory))
    unique_refs = tuple(dict.fromkeys(operation_refs))
    if report.parameter_info is not None and len(unique_refs) != 1:
        raise ValueError(
            "parameter confirmation requires exactly one completed owner")
    if len(unique_refs) == 1:
        operation = ledger.operations[unique_refs[0]]
        info = report.parameter_info
        if operation.parameter_status == "unknown" and info is None:
            raise ValueError(
                "parameter confirmation is required before settling this Operation")
        if info is not None:
            if (operation.parameter_status not in {"unknown", info.status}):
                raise ValueError(
                    "parameter confirmation conflicts with saved evidence")
            operation.parameter_status = info.status
            operation.parameter_summary = info.summary
            if (attempt.after_ref
                    and attempt.after_ref not in operation.parameter_evidence_refs):
                operation.parameter_evidence_refs.append(attempt.after_ref)
    for region, memory in memory_updates:
        region.memory = memory
    task_refs = _mark_done(ledger, unique_refs, reason=report.reason)
    return SettlementResult(unique_refs, task_refs)


__all__ = [
    "SettlementResult", "resolve_action_operation", "settle_completed_actions",
]
