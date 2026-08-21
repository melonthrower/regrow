"""Cross-page canonical Region identity and reviewed operation reuse."""

from __future__ import annotations

from typing import Dict, Iterable, List, Sequence

from .ledger import ExplorationLedger


def _key(value: str) -> str:
    return " ".join(str(value or "").casefold().replace("_", " ").split())


def neighboring_region_candidates(
    ledger: ExplorationLedger,
    state_id: str,
) -> List[str]:
    """Return nearby, same-Page, then remaining canonical Regions."""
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
    current_state = ledger.states.get(state_id)
    if current_state is not None:
        for candidate_state in ledger.states.values():
            if (candidate_state.state_id == state_id
                    or candidate_state.page_id != current_state.page_id):
                continue
            for occurrence in ledger.state_occurrences(candidate_state.state_id):
                if (occurrence.region_id not in current_ids
                        and occurrence.region_id not in result):
                    result.append(occurrence.region_id)
    for region_id in ledger.regions:
        if region_id not in current_ids and region_id not in result:
            result.append(region_id)
    return result


def merge_region_identity(
    ledger: ExplorationLedger,
    *,
    current_region_ids: Sequence[str],
    known_region_id: str,
    shared_operations: Dict[str, str],
    reason: str,
) -> ExplorationLedger:
    """Apply a VLM-confirmed many-current-to-one-known Region mapping.

    Region identity does not imply operation identity.  Only explicitly paired
    current and known Operations are reused.  Their executable action must still
    match; the reviewed pair may use occurrence-specific target wording.
    """
    staged = ledger.clone()
    if known_region_id not in staged.regions:
        raise ValueError(f"unknown known Region: {known_region_id}")
    known = staged.regions[known_region_id]
    current_operation_ids = {
        operation_id
        for region_id in current_region_ids
        if region_id in staged.regions
        for operation_id in staged.regions[region_id].operation_ids
    }
    known_operation_ids = set(known.operation_ids)
    if not set(shared_operations).issubset(current_operation_ids):
        raise ValueError("shared operation references an unknown current Operation")
    if not set(shared_operations.values()).issubset(known_operation_ids):
        raise ValueError("shared operation references an unknown known Operation")
    for current_id, known_id in shared_operations.items():
        current_operation = staged.operations[current_id]
        known_operation = staged.operations[known_id]
        if _key(current_operation.action) != _key(known_operation.action):
            raise ValueError("shared Operations must have exact action")
    for current_region_id in current_region_ids:
        if current_region_id == known_region_id:
            continue
        current = staged.regions.get(current_region_id)
        if current is None:
            raise ValueError(f"unknown current Region: {current_region_id}")
        for operation_id in list(current.operation_ids):
            current_operation = staged.operations[operation_id]
            representative_id = shared_operations.get(operation_id)
            representative = (
                staged.operations.get(representative_id)
                if representative_id else None
            )
            if representative is None:
                current_operation.region_id = known_region_id
                known.operation_ids.append(operation_id)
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


def merge_operation_identity(
    ledger: ExplorationLedger,
    *,
    current_operation_id: str,
    known_operation_id: str,
    reason: str,
) -> ExplorationLedger:
    """Merge two already verified Operations inside one canonical Region."""
    staged = ledger.clone()
    current = staged.operations.get(current_operation_id)
    known = staged.operations.get(known_operation_id)
    if current is None or known is None or current is known:
        raise ValueError("operation reuse references an unknown Operation")
    if current.region_id != known.region_id:
        raise ValueError("verified Operations must share one canonical Region")
    if _key(current.action) != _key(known.action):
        raise ValueError("verified Operations must have exact action")
    if current.status != "verified" or known.status != "verified":
        raise ValueError("both Operations must be verified before reuse")
    for occurrence_id in current.source_occurrence_ids:
        if occurrence_id not in known.source_occurrence_ids:
            known.source_occurrence_ids.append(occurrence_id)
    current_task = staged.operation_task(current_operation_id)
    known_task = staged.operation_task(known_operation_id)
    if current_task is not None:
        if known_task is None:
            current_task.operation_id = known_operation_id
            current_task.status = "done"
        else:
            staged.tasks.pop(current_task.task_id, None)
            known_task.status = "done"
    region = staged.regions[known.region_id]
    region.operation_ids = [
        item for item in region.operation_ids if item != current_operation_id]
    staged.operations.pop(current_operation_id)
    staged.event(
        "verified_operations_reused",
        current_operation_id=current_operation_id,
        known_operation_id=known_operation_id,
        reason=reason,
    )
    return staged


__all__ = [
    "merge_operation_identity",
    "merge_region_identity",
    "neighboring_region_candidates",
]
