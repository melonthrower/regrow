"""Cross-page canonical Region identity and exact operation reuse."""

from __future__ import annotations

from typing import Dict, Iterable, List, Sequence, Tuple

from .ledger import ExplorationLedger


def _key(value: str) -> str:
    return " ".join(str(value or "").casefold().replace("_", " ").split())


def _operation_key(action: str, target: str) -> Tuple[str, str]:
    return _key(action), _key(target)


def neighboring_region_candidates(
    ledger: ExplorationLedger,
    state_id: str,
) -> List[str]:
    """Return canonical Regions from graph-neighbor States, in graph order."""
    neighbor_ids: List[str] = []
    for edge in ledger.transitions:
        if edge.source_state_id == state_id:
            neighbor_ids.append(edge.target_state_id)
        elif edge.target_state_id == state_id:
            neighbor_ids.append(edge.source_state_id)
    result: List[str] = []
    current_ids = {item.region_id for item in ledger.state_occurrences(state_id)}
    for neighbor_id in neighbor_ids:
        for occurrence in ledger.state_occurrences(neighbor_id):
            if occurrence.region_id not in current_ids and occurrence.region_id not in result:
                result.append(occurrence.region_id)
    if result:
        return result
    for region_id in ledger.regions:
        if region_id not in current_ids:
            result.append(region_id)
    return result


def merge_region_identity(
    ledger: ExplorationLedger,
    *,
    current_region_ids: Sequence[str],
    known_region_id: str,
    reason: str,
) -> ExplorationLedger:
    """Apply a VLM-confirmed many-current-to-one-known Region mapping.

    Operation reuse is deliberately exact on ``action + target``.  The model,
    not this function, decides whether the Regions are semantically identical.
    """
    staged = ledger.clone()
    if known_region_id not in staged.regions:
        raise ValueError(f"unknown known Region: {known_region_id}")
    known = staged.regions[known_region_id]
    for current_region_id in current_region_ids:
        if current_region_id == known_region_id:
            continue
        current = staged.regions.get(current_region_id)
        if current is None:
            raise ValueError(f"unknown current Region: {current_region_id}")
        known_operations = {
            _operation_key(item.action, item.target): item
            for item in staged.region_operations(known_region_id)
        }
        for operation_id in list(current.operation_ids):
            current_operation = staged.operations[operation_id]
            signature = _operation_key(
                current_operation.action, current_operation.target)
            representative = known_operations.get(signature)
            if representative is None:
                current_operation.region_id = known_region_id
                known.operation_ids.append(operation_id)
                known_operations[signature] = current_operation
                continue
            for occurrence_id in current_operation.source_occurrence_ids:
                if occurrence_id not in representative.source_occurrence_ids:
                    representative.source_occurrence_ids.append(occurrence_id)
            rank = {
                "verified": 7, "active": 6, "pending": 5,
                "deferred": 4, "recorded": 3, "failed": 2, "cancelled": 1,
            }
            if rank.get(current_operation.status, 0) > rank.get(
                    representative.status, 0):
                representative.status = current_operation.status
                representative.reason = current_operation.reason
                representative.result = current_operation.result
            duplicate_task = staged.operation_task(operation_id)
            kept_task = staged.operation_task(representative.operation_id)
            if duplicate_task is not None:
                if kept_task is None:
                    duplicate_task.operation_id = representative.operation_id
                    kept_task = duplicate_task
                else:
                    if duplicate_task.status == "active":
                        kept_task.status = "active"
                    staged.tasks.pop(duplicate_task.task_id, None)
                    if staged.current_task_id == duplicate_task.task_id:
                        staged.current_task_id = kept_task.task_id
            if kept_task is not None:
                if representative.status in {"recorded", "verified"}:
                    kept_task.status = "done"
                elif representative.status in {"failed", "cancelled"}:
                    kept_task.status = representative.status
                else:
                    kept_task.status = representative.status
            staged.operations.pop(operation_id, None)
        for occurrence_id in list(current.occurrence_ids):
            occurrence = staged.occurrences[occurrence_id]
            occurrence.region_id = known_region_id
            if occurrence_id not in known.occurrence_ids:
                known.occurrence_ids.append(occurrence_id)
        staged.regions.pop(current_region_id, None)
    staged.event(
        "regions_reused",
        current_region_ids=list(current_region_ids),
        known_region_id=known_region_id,
        reason=reason,
    )
    return staged


__all__ = ["merge_region_identity", "neighboring_region_candidates"]
