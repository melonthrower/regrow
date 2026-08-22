"""Cross-page canonical Region identity and reviewed operation reuse."""

from __future__ import annotations

from typing import Dict, List, Mapping, Sequence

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


def _merge_variant_operation(
    ledger: ExplorationLedger,
    *,
    region_id: str,
    variant_id: str,
    representative_id: str,
    duplicate_id: str,
    reason: str,
) -> None:
    representative = ledger.operations[representative_id]
    duplicate = ledger.operations[duplicate_id]
    if any(
            str(item.action.get("operation_ref") or "") == duplicate_id
            for item in ledger.attempts.values()):
        raise ValueError(
            "cannot merge a same-Variant Operation after it has action evidence")
    for occurrence_id in duplicate.source_occurrence_ids:
        if occurrence_id not in representative.source_occurrence_ids:
            representative.source_occurrence_ids.append(occurrence_id)
    status_rank = {
        "failed": 0,
        "recorded": 1,
        "deferred": 2,
        "pending": 3,
        "active": 4,
        "verified": 5,
    }
    if status_rank.get(duplicate.status, -1) > status_rank.get(
            representative.status, -1):
        representative.status = duplicate.status
        representative.result = duplicate.result
        representative.reason = duplicate.reason
    representative.attempt_count = max(
        representative.attempt_count, duplicate.attempt_count)
    if (not representative.reuse_candidate_operation_id
            and duplicate.reuse_candidate_operation_id):
        representative.reuse_candidate_operation_id = (
            duplicate.reuse_candidate_operation_id)

    operation_tasks = [
        item for item in ledger.tasks.values()
        if item.kind == "explore_operation"
        and item.operation_id in {representative_id, duplicate_id}
    ]
    if operation_tasks:
        owner_task = min(
            operation_tasks,
            key=lambda item: (item.created_seq, item.task_id),
        )
        owner_task.operation_id = representative_id
        for task in operation_tasks:
            if task.task_id == owner_task.task_id:
                continue
            if ledger.current_task_id == task.task_id:
                ledger.current_task_id = owner_task.task_id
            ledger.tasks.pop(task.task_id, None)

    variant = ledger.region_variants[variant_id]
    variant.operation_ids = [
        item for item in variant.operation_ids if item != duplicate_id]
    if duplicate.element_id in ledger.elements:
        element = ledger.elements[duplicate.element_id]
        element.operation_ids = [
            item for item in element.operation_ids if item != duplicate_id]
    region = ledger.regions[region_id]
    region.operation_ids = [
        item for item in region.operation_ids if item != duplicate_id]
    identity = ledger.canonical_operations.get(
        duplicate.canonical_operation_id)
    if identity is not None:
        identity.operation_ids = [
            item for item in identity.operation_ids if item != duplicate_id]
    ledger.operations.pop(duplicate_id, None)
    ledger.event(
        "variant_operations_merged",
        region_id=region_id,
        variant_id=variant_id,
        representative_operation_id=representative_id,
        merged_operation_id=duplicate_id,
        canonical_operation_id=representative.canonical_operation_id,
        reason=reason,
    )


def _coalesce_region_variants_by_state(
    ledger: ExplorationLedger,
    *,
    region_id: str,
    reason: str,
) -> None:
    region = ledger.regions[region_id]
    owner_by_state: Dict[str, str] = {}
    for variant_id in list(region.variant_ids):
        variant = ledger.region_variants[variant_id]
        state_ids = {
            ledger.occurrences[occurrence_id].state_id
            for occurrence_id in variant.occurrence_ids
        }
        if len(state_ids) != 1:
            raise ValueError(
                "a RegionVariant must belong to exactly one Page State")
        state_id = next(iter(state_ids))
        owner_id = owner_by_state.get(state_id)
        if owner_id is None:
            owner_by_state[state_id] = variant_id
            continue
        owner = ledger.region_variants[owner_id]
        for occurrence_id in variant.occurrence_ids:
            occurrence = ledger.occurrences[occurrence_id]
            occurrence.variant_id = owner_id
            if occurrence_id not in owner.occurrence_ids:
                owner.occurrence_ids.append(occurrence_id)
        for operation_id in variant.operation_ids:
            operation = ledger.operations[operation_id]
            operation.variant_id = owner_id
            if operation_id not in owner.operation_ids:
                owner.operation_ids.append(operation_id)
        for element_id in variant.element_ids:
            element = ledger.elements[element_id]
            element.variant_id = owner_id
            if element_id not in owner.element_ids:
                owner.element_ids.append(element_id)
        region.variant_ids = [
            item for item in region.variant_ids if item != variant_id]
        ledger.region_variants.pop(variant_id, None)
        ledger.event(
            "region_variants_coalesced",
            region_id=region_id,
            state_id=state_id,
            variant_id=owner_id,
            merged_variant_id=variant_id,
            reason=reason,
        )

    for variant_id in list(region.variant_ids):
        variant = ledger.region_variants[variant_id]
        representative_by_canonical: Dict[str, str] = {}
        for operation_id in list(variant.operation_ids):
            operation = ledger.operations[operation_id]
            canonical_id = operation.canonical_operation_id or operation_id
            representative_id = representative_by_canonical.get(canonical_id)
            if representative_id is None:
                representative_by_canonical[canonical_id] = operation_id
                continue
            _merge_variant_operation(
                ledger,
                region_id=region_id,
                variant_id=variant_id,
                representative_id=representative_id,
                duplicate_id=operation_id,
                reason=reason,
            )


def merge_region_identity(
    ledger: ExplorationLedger,
    *,
    current_region_ids: Sequence[str],
    known_region_id: str,
    shared_operations: Dict[str, str],
    shared_operation_levels: Mapping[str, str] | None = None,
    shared_result_texts: Mapping[str, str] | None = None,
    reason: str,
) -> ExplorationLedger:
    """Apply a VLM-confirmed many-current-to-one-known Region mapping.

    Region identity does not imply operation identity.  Explicitly paired local
    Operations share one Region-level canonical Operation.  ``identity`` keeps
    each Variant's task and result local; ``result`` additionally reuses a
    verified known result when full screenshot context makes divergence
    impossible.
    """
    staged = ledger.clone()
    if known_region_id not in staged.regions:
        raise ValueError(f"unknown known Region: {known_region_id}")
    known = staged.regions[known_region_id]
    levels = dict(shared_operation_levels or {})
    result_texts = dict(shared_result_texts or {})
    for region_id in [known_region_id, *current_region_ids]:
        region = staged.regions.get(region_id)
        if region is None:
            continue
        for occurrence_id in list(region.occurrence_ids):
            staged.ensure_occurrence_variant(occurrence_id)
        for operation_id in list(region.operation_ids):
            staged.ensure_operation_identity(operation_id)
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
        if current_operation.scope != known_operation.scope:
            raise ValueError("shared Operations must have exact owner scope")
        if _key(current_operation.direction) != _key(known_operation.direction):
            raise ValueError("shared RegionOperations must have exact direction")
        if levels.get(current_id, "identity") not in {"identity", "result"}:
            raise ValueError("shared Operation level must be identity or result")
    for current_region_id in current_region_ids:
        if current_region_id == known_region_id:
            continue
        current = staged.regions.get(current_region_id)
        if current is None:
            raise ValueError(f"unknown current Region: {current_region_id}")
        for operation_id in list(current.operation_ids):
            current_operation = staged.operations[operation_id]
            current_operation.region_id = known_region_id
            representative_id = shared_operations.get(operation_id)
            representative = (
                staged.operations.get(representative_id)
                if representative_id else None
            )
            if representative is None:
                if operation_id not in known.operation_ids:
                    known.operation_ids.append(operation_id)
                continue
            current_identity = staged.ensure_operation_identity(operation_id)
            known_identity = staged.ensure_operation_identity(
                representative.operation_id)
            if current_identity is not known_identity:
                current_identity.operation_ids = [
                    item for item in current_identity.operation_ids
                    if item != operation_id
                ]
                current_operation.canonical_operation_id = (
                    known_identity.canonical_operation_id)
                if operation_id not in known_identity.operation_ids:
                    known_identity.operation_ids.append(operation_id)
                if not current_identity.operation_ids:
                    owner = staged.regions.get(current_identity.region_id)
                    if owner is not None:
                        owner.canonical_operation_ids = [
                            item for item in owner.canonical_operation_ids
                            if item != current_identity.canonical_operation_id
                        ]
                    staged.canonical_operations.pop(
                        current_identity.canonical_operation_id, None)
            if levels.get(operation_id, "identity") == "result":
                if (representative.status != "verified"
                        or not result_texts.get(operation_id, "").strip()):
                    raise ValueError(
                        "result reuse requires verified result text")
                current_operation.status = "verified"
                current_operation.result = result_texts[operation_id].strip()
                current_operation.reason = (
                    "完整截图上下文确认该 Variant 的直接结果可复用：" + reason)
                current_task = staged.operation_task(operation_id)
                if current_task is not None:
                    current_task.status = "done"
                    current_task.reason = current_operation.reason
                    if staged.current_task_id == current_task.task_id:
                        staged.current_task_id = ""
                staged.event(
                    "variant_operation_result_reused",
                    current_operation_id=operation_id,
                    known_operation_id=representative.operation_id,
                    canonical_operation_id=(
                        current_operation.canonical_operation_id),
                    reason=reason,
                )
            if operation_id not in known.operation_ids:
                known.operation_ids.append(operation_id)
        for canonical_operation_id in list(current.canonical_operation_ids):
            identity = staged.canonical_operations.get(
                canonical_operation_id)
            if identity is None:
                continue
            identity.region_id = known_region_id
            if canonical_operation_id not in known.canonical_operation_ids:
                known.canonical_operation_ids.append(canonical_operation_id)
        for element_id in list(current.element_ids):
            element = staged.elements[element_id]
            element.region_id = known_region_id
            if element_id not in known.element_ids:
                known.element_ids.append(element_id)
        for variant_id in list(current.variant_ids):
            variant = staged.region_variants[variant_id]
            variant.region_id = known_region_id
            if variant_id not in known.variant_ids:
                known.variant_ids.append(variant_id)
        for occurrence_id in list(current.occurrence_ids):
            occurrence = staged.occurrences[occurrence_id]
            occurrence.region_id = known_region_id
            if occurrence_id not in known.occurrence_ids:
                known.occurrence_ids.append(occurrence_id)
        staged.regions.pop(current_region_id, None)
    _coalesce_region_variants_by_state(
        staged,
        region_id=known_region_id,
        reason=reason,
    )
    staged.event(
        "regions_reused",
        current_region_ids=list(current_region_ids),
        known_region_id=known_region_id,
        shared_operations=dict(shared_operations),
        shared_operation_levels={
            operation_id: levels.get(operation_id, "identity")
            for operation_id in shared_operations
        },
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
    """Share canonical identity after two local Operations are verified."""
    staged = ledger.clone()
    current = staged.operations.get(current_operation_id)
    known = staged.operations.get(known_operation_id)
    if current is None or known is None or current is known:
        raise ValueError("operation reuse references an unknown Operation")
    if current.region_id != known.region_id:
        raise ValueError("verified Operations must share one canonical Region")
    if _key(current.action) != _key(known.action):
        raise ValueError("verified Operations must have exact action")
    if current.scope != known.scope:
        raise ValueError("verified Operations must have exact owner scope")
    if _key(current.direction) != _key(known.direction):
        raise ValueError("verified RegionOperations must have exact direction")
    if current.status != "verified" or known.status != "verified":
        raise ValueError("both Operations must be verified before reuse")
    for occurrence_id in list(
            staged.regions[current.region_id].occurrence_ids):
        staged.ensure_occurrence_variant(occurrence_id)
    current_identity = staged.ensure_operation_identity(current_operation_id)
    known_identity = staged.ensure_operation_identity(known_operation_id)
    if current_identity is not known_identity:
        current_identity.operation_ids = [
            item for item in current_identity.operation_ids
            if item != current_operation_id
        ]
        current.canonical_operation_id = known_identity.canonical_operation_id
        if current_operation_id not in known_identity.operation_ids:
            known_identity.operation_ids.append(current_operation_id)
        if not current_identity.operation_ids:
            region = staged.regions[current.region_id]
            region.canonical_operation_ids = [
                item for item in region.canonical_operation_ids
                if item != current_identity.canonical_operation_id
            ]
            staged.canonical_operations.pop(
                current_identity.canonical_operation_id, None)
    staged.event(
        "verified_operations_reused",
        current_operation_id=current_operation_id,
        known_operation_id=known_operation_id,
        canonical_operation_id=current.canonical_operation_id,
        reason=reason,
    )
    return staged


__all__ = [
    "merge_operation_identity",
    "merge_region_identity",
    "neighboring_region_candidates",
]
