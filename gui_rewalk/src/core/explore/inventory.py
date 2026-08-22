"""Full foreground-page inventory acceptance and task creation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .contracts import OperationReport, PageReport, RegionReport
from .ledger import ExplorationLedger
from .models import (
    CanonicalOperation,
    Operation,
    Region,
    RegionOccurrence,
    RegionVariant,
    Task,
)


def _key(value: str) -> str:
    return " ".join(str(value or "").casefold().replace("_", " ").split())


def _operation_signature(action: str, target: str) -> Tuple[str, str]:
    return _key(action), _key(target)


@dataclass(frozen=True)
class InventoryResult:
    ok: bool
    ledger: ExplorationLedger
    issue: str = ""
    new_region_ids: Sequence[str] = ()


def _find_occurrence(
    ledger: ExplorationLedger,
    state_id: str,
    report: RegionReport,
) -> Optional[RegionOccurrence]:
    occurrences = ledger.state_occurrences(state_id)
    matches = [item for item in occurrences if _key(item.name) == _key(report.name)]
    return matches[0] if len(matches) == 1 else None


def _find_operation(
    ledger: ExplorationLedger,
    variant_id: str,
    report: OperationReport,
) -> Optional[Operation]:
    signature = _operation_signature(report.action, report.target)
    matches = [
        item for item in ledger.variant_operations(variant_id)
        if _operation_signature(item.action, item.target) == signature
    ]
    return matches[0] if len(matches) == 1 else None


def _status_for_handling(handling: str) -> str:
    return {"explore": "pending", "record": "recorded", "defer": "deferred"}[
        handling]


def _ensure_operation_task(
    ledger: ExplorationLedger,
    operation: Operation,
    *,
    state_id: str,
) -> None:
    task = ledger.operation_task(operation.operation_id)
    if operation.status in {"recorded", "verified", "failed", "cancelled"}:
        if task is not None and task.status not in {"done", "failed", "cancelled"}:
            task.status = "done"
        return
    if task is None:
        task_id = ledger.mint("task")
        ledger.tasks[task_id] = Task(
            task_id=task_id,
            kind="explore_operation",
            status=operation.status,
            state_id=state_id,
            operation_id=operation.operation_id,
            reason=operation.reason,
            created_seq=len(ledger.tasks) + 1,
        )
    else:
        task.state_id = task.state_id or state_id
        if task.status not in {"active", "done", "failed", "cancelled"}:
            task.status = operation.status
            task.reason = operation.reason


def apply_page_report(
    ledger: ExplorationLedger,
    *,
    state_id: str,
    report: PageReport,
) -> InventoryResult:
    """Accept one complete Page-State report transactionally.

    The model may add facts, but a report cannot silently erase facts already
    accepted for the same State.  A genuinely different structure should be
    reported as a new material State by the location module.
    """
    if state_id not in ledger.states:
        return InventoryResult(False, ledger, issue=f"未知页面状态 {state_id}。")
    staged = ledger.clone()
    state = staged.states[state_id]
    seen_occurrences: List[str] = []
    seen_operations: Dict[str, set[Tuple[str, str]]] = {}
    reported_operations: Dict[str, set[Tuple[str, str]]] = {}
    new_region_ids: List[str] = []

    for region_report in report.regions:
        occurrence = _find_occurrence(staged, state_id, region_report)
        if occurrence is None:
            region_id = staged.mint("region")
            region = Region(
                region_id=region_id,
                name=region_report.name,
                summary=region_report.summary,
            )
            staged.regions[region_id] = region
            new_region_ids.append(region_id)
            variant_id = staged.mint("region_variant")
            variant = RegionVariant(
                variant_id=variant_id,
                region_id=region_id,
            )
            staged.region_variants[variant_id] = variant
            region.variant_ids.append(variant_id)
            occurrence_id = staged.mint("occurrence")
            occurrence = RegionOccurrence(
                occurrence_id=occurrence_id,
                region_id=region_id,
                state_id=state_id,
                name=region_report.name,
                summary=region_report.summary,
                variant_id=variant_id,
            )
            staged.occurrences[occurrence_id] = occurrence
            state.region_occurrence_ids.append(occurrence_id)
            region.occurrence_ids.append(occurrence_id)
            variant.occurrence_ids.append(occurrence_id)
        else:
            occurrence.name = region_report.name
            occurrence.summary = region_report.summary
        variant = staged.ensure_occurrence_variant(occurrence.occurrence_id)
        seen_occurrences.append(occurrence.occurrence_id)
        seen_operations.setdefault(occurrence.region_id, set())
        reported_operations.setdefault(occurrence.region_id, set())
        action_counts: Dict[str, int] = {}
        for item in region_report.operations:
            action = _key(item.action)
            action_counts[action] = action_counts.get(action, 0) + 1
        existing_by_action: Dict[str, List[Operation]] = {}
        for item in staged.variant_operations(variant.variant_id):
            existing_by_action.setdefault(_key(item.action), []).append(item)

        for operation_report in region_report.operations:
            reported_signature = _operation_signature(
                operation_report.action, operation_report.target)
            if reported_signature in reported_operations[occurrence.region_id]:
                return InventoryResult(False, ledger, issue=(
                    f"区块 {region_report.name} 重复报告操作“"
                    f"{operation_report.action} {operation_report.target}”。"))
            reported_operations[occurrence.region_id].add(reported_signature)
            operation = _find_operation(
                staged, variant.variant_id, operation_report)
            if operation is None:
                same_action = existing_by_action.get(
                    _key(operation_report.action), [])
                if (action_counts.get(_key(operation_report.action)) == 1
                        and len(same_action) == 1):
                    operation = same_action[0]
                    operation.action = operation_report.action
                    operation.target = operation_report.target
            desired = _status_for_handling(operation_report.handling)
            if operation is None:
                operation_id = staged.mint("operation")
                operation = Operation(
                    operation_id=operation_id,
                    region_id=occurrence.region_id,
                    action=operation_report.action,
                    target=operation_report.target,
                    status=desired,
                    reason=operation_report.reason,
                    variant_id=variant.variant_id,
                )
                staged.operations[operation_id] = operation
                staged.regions[occurrence.region_id].operation_ids.append(
                    operation_id)
                variant.operation_ids.append(operation_id)
                canonical_operation_id = staged.mint(
                    "canonical_operation")
                identity = CanonicalOperation(
                    canonical_operation_id=canonical_operation_id,
                    region_id=occurrence.region_id,
                    action=operation.action,
                    target=operation.target,
                    operation_ids=[operation_id],
                )
                staged.canonical_operations[canonical_operation_id] = identity
                staged.regions[
                    occurrence.region_id].canonical_operation_ids.append(
                        canonical_operation_id)
                operation.canonical_operation_id = canonical_operation_id
                existing_by_action.setdefault(
                    _key(operation.action), []).append(operation)
            elif (state.inventory_passes == 0
                    and operation.status not in {"verified", "recorded"}):
                operation.status = desired
                operation.reason = operation_report.reason
            seen_operations[occurrence.region_id].add(
                _operation_signature(operation.action, operation.target))
            if occurrence.occurrence_id not in operation.source_occurrence_ids:
                operation.source_occurrence_ids.append(occurrence.occurrence_id)
            operation.variant_id = operation.variant_id or variant.variant_id
            identity = staged.ensure_operation_identity(
                operation.operation_id)
            if identity.operation_ids == [operation.operation_id]:
                identity.action = operation.action
                identity.target = operation.target
            if operation.operation_id not in variant.operation_ids:
                variant.operation_ids.append(operation.operation_id)
            _ensure_operation_task(staged, operation, state_id=state_id)

    omitted_regions = [
        item for item in staged.state_occurrences(state_id)
        if item.occurrence_id not in seen_occurrences
    ]
    if omitted_regions:
        details = "、".join(
            f"{item.region_id}（{item.name}）" for item in omitted_regions)
        return InventoryResult(False, ledger, issue=(
            "本轮完整页面清单遗漏了已登记区块：" + details
            + "。若结构确实变化，请先登记为新的页面状态；否则补回这些区块。"
        ))

    omitted_operations: List[str] = []
    for occurrence in staged.state_occurrences(state_id):
        signatures = seen_operations.get(occurrence.region_id, set())
        variant = staged.ensure_occurrence_variant(occurrence.occurrence_id)
        for operation in staged.variant_operations(variant.variant_id):
            if (_operation_signature(
                    operation.action, operation.target) not in signatures):
                omitted_operations.append(
                    f"{operation.operation_id}（{operation.action} {operation.target}）")
    if omitted_operations:
        return InventoryResult(False, ledger, issue=(
            "本轮完整页面清单遗漏了已登记操作："
            + "、".join(omitted_operations)
            + "。不需要执行的操作仍应以 handling=record 保留。"
        ))

    state.inventory_passes = 1 if report.survey_complete else 0
    state.survey_complete = bool(report.survey_complete)
    survey_task = staged.survey_task(state_id)
    if survey_task is not None:
        survey_task.status = "done" if state.survey_complete else "active"
        survey_task.reason = report.coverage_note
    staged.event(
        "page_inventory_recorded",
        state_id=state_id,
        survey_complete=state.survey_complete,
        inventory_passes=state.inventory_passes,
        region_ids=[item.region_id for item in staged.state_occurrences(state_id)],
    )
    return InventoryResult(
        True,
        staged,
        new_region_ids=tuple(new_region_ids),
    )


__all__ = ["InventoryResult", "apply_page_report"]
