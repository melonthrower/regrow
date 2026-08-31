"""Graph-distance task selection and task lifecycle."""

from __future__ import annotations

from collections import deque
from typing import Dict, List, Optional, Set, Tuple

from .ledger import ExplorationLedger
from .models import Task


def _operation_task_groups(
    ledger: ExplorationLedger,
) -> Dict[Tuple[str, str], List[Task]]:
    groups: Dict[Tuple[str, str], List[Task]] = {}
    for task in ledger.tasks.values():
        if task.kind != "explore_operation" or not task.operation_id:
            continue
        operation = ledger.operations.get(task.operation_id)
        if operation is None or not operation.canonical_operation_id:
            key = ("", task.operation_id)
        else:
            key = (operation.region_id, operation.canonical_operation_id)
        groups.setdefault(key, []).append(task)
    return groups


def logical_task_count(ledger: ExplorationLedger) -> int:
    non_operation_tasks = sum(
        task.kind != "explore_operation" for task in ledger.tasks.values())
    return non_operation_tasks + len(_operation_task_groups(ledger))


def _suppress_verified_canonical_siblings(
    ledger: ExplorationLedger,
) -> None:
    for task in ledger.tasks.values():
        if (task.kind != "explore_operation"
                or task.status not in {"pending", "active", "deferred"}
                or not task.operation_id):
            continue
        operation = ledger.operations.get(task.operation_id)
        identity = ledger.canonical_operations.get(
            operation.canonical_operation_id if operation else "")
        if operation is None or identity is None:
            continue
        verified_id = next((
            operation_id
            for operation_id in identity.operation_ids
            if operation_id != operation.operation_id
            and operation_id in ledger.operations
            and ledger.operations[operation_id].status == "verified"
        ), "")
        if not verified_id:
            continue
        reason = (
            "同一 CanonicalOperation 已由另一局部入口完成真实验证；"
            "保留当前绑定但不重复执行，也不复用该 Variant 的结果。"
        )
        operation.status = "recorded"
        operation.reason = reason
        task.status = "done"
        task.reason = reason
        if ledger.current_task_id == task.task_id:
            ledger.current_task_id = ""
        ledger.event(
            "canonical_operation_task_suppressed",
            canonical_operation_id=identity.canonical_operation_id,
            operation_id=operation.operation_id,
            verified_operation_id=verified_id,
        )


def _reconcile_terminal_operation_tasks(
    ledger: ExplorationLedger,
) -> None:
    terminal_task_status = {
        "verified": "done",
        "recorded": "done",
        "failed": "failed",
        "cancelled": "cancelled",
    }
    for task in ledger.tasks.values():
        if (task.kind != "explore_operation"
                or task.status not in {"pending", "active", "deferred"}):
            continue
        operation = ledger.operations.get(task.operation_id)
        target_status = terminal_task_status.get(
            operation.status if operation is not None else "")
        if operation is None or target_status is None:
            continue
        old_status = task.status
        task.status = target_status
        task.reason = operation.result or operation.reason
        if ledger.current_task_id == task.task_id:
            ledger.current_task_id = ""
        ledger.event(
            "operation_task_terminal_reconciled",
            task_id=task.task_id,
            operation_id=operation.operation_id,
            old_task_status=old_status,
            operation_status=operation.status,
            task_status=target_status,
        )


def directed_state_distances(
    ledger: ExplorationLedger,
    source_state_id: str,
) -> Dict[str, int]:
    distances = {source_state_id: 0} if source_state_id else {}
    queue = deque([source_state_id] if source_state_id else [])
    adjacency: Dict[str, list[str]] = {}
    for transition in ledger.transitions:
        adjacency.setdefault(transition.source_state_id, []).append(
            transition.target_state_id)
    while queue:
        current = queue.popleft()
        for target in adjacency.get(current, []):
            if target in distances:
                continue
            distances[target] = distances[current] + 1
            queue.append(target)
    return distances


def ancestor_state_distances(
    ledger: ExplorationLedger,
    current_state_id: str,
) -> Dict[str, int]:
    """Return current/ancestor States by reversing verified Transitions."""
    distances = {current_state_id: 0} if current_state_id else {}
    queue = deque([current_state_id] if current_state_id else [])
    reverse: Dict[str, list[str]] = {}
    for transition in ledger.transitions:
        reverse.setdefault(transition.target_state_id, []).append(
            transition.source_state_id)
    while queue:
        current = queue.popleft()
        for source in reverse.get(current, []):
            if source in distances:
                continue
            distances[source] = distances[current] + 1
            queue.append(source)
    return distances


def task_source_states(ledger: ExplorationLedger, task: Task) -> Set[str]:
    if task.kind != "explore_operation" or not task.operation_id:
        return {task.state_id} if task.state_id else set()
    operation = ledger.operations.get(task.operation_id)
    states = {
        ledger.occurrences[item].state_id
        for item in (operation.source_occurrence_ids if operation else [])
        if item in ledger.occurrences
    }
    return states or ({task.state_id} if task.state_id else set())


def task_required_region_ids(
    ledger: ExplorationLedger,
    task: Task,
) -> List[str]:
    """Return the complete foreground Region precondition of Task.state_id."""
    return [
        occurrence.region_id
        for occurrence in ledger.state_occurrences(task.state_id)
    ]


def exploration_predecessor_tasks(
    ledger: ExplorationLedger,
    task: Task,
) -> List[Task]:
    """Derive open same-State/ancestor tasks that must precede *task*."""
    ancestors = ancestor_state_distances(ledger, task.state_id)
    result = []
    for candidate in ledger.tasks.values():
        if (candidate.task_id == task.task_id
                or candidate.status not in {"pending", "active", "deferred"}
                or not candidate.state_id):
            continue
        same_state_predecessor = (
            candidate.state_id == task.state_id
            and candidate.created_seq < task.created_seq)
        ancestor_predecessor = (
            candidate.state_id != task.state_id
            and candidate.state_id in ancestors)
        if same_state_predecessor or ancestor_predecessor:
            result.append(candidate)
    return sorted(result, key=lambda item: (item.created_seq, item.task_id))


class TaskScheduler:
    """Choose work only from persisted task state and verified transitions."""

    def choose(self, ledger: ExplorationLedger) -> Optional[Task]:
        _reconcile_terminal_operation_tasks(ledger)
        _suppress_verified_canonical_siblings(ledger)
        held = ledger.current_task()
        if (held is not None and held.status == "active"
                and exploration_predecessor_tasks(ledger, held)):
            held.status = "pending"
            operation = ledger.operations.get(held.operation_id)
            if operation is not None and operation.status == "active":
                operation.status = "pending"
            ledger.current_task_id = ""
            held = None
        if (held is not None and held.status == "active"
                and held.kind == "explore_operation"
                and held.operation_id
                and ledger.current_state_id not in task_source_states(
                    ledger, held)):
            operation = ledger.operations.get(held.operation_id)
            identity = ledger.canonical_operations.get(
                operation.canonical_operation_id if operation else "")
            for operation_id in (identity.operation_ids if identity else []):
                candidate = ledger.operations.get(operation_id)
                candidate_task = ledger.operation_task(operation_id)
                candidate_states = {
                    ledger.occurrences[item].state_id
                    for item in (candidate.source_occurrence_ids
                                 if candidate else [])
                    if item in ledger.occurrences
                }
                if (candidate is None
                        or operation is None
                        or operation_id == operation.operation_id
                        or candidate.region_id != operation.region_id
                        or identity.region_id != operation.region_id
                        or candidate.action != operation.action
                        or candidate.scope != operation.scope
                        or candidate.direction != operation.direction
                        or candidate.status != "pending"
                        or candidate_task is None
                        or candidate_task.status != "pending"
                        or ledger.current_state_id not in candidate_states):
                    continue
                held.status = "pending"
                if operation.status == "active":
                    operation.status = "pending"
                candidate_task.status = "active"
                ledger.current_task_id = candidate_task.task_id
                held = candidate_task
                break
        if held is not None and held.status == "active":
            return held
        current_survey = ledger.survey_task(ledger.current_state_id)
        if current_survey is not None and current_survey.status in {"pending", "active"}:
            current_survey.status = "active"
            ledger.current_task_id = current_survey.task_id
            return current_survey
        candidates = [
            task for task in ledger.tasks.values()
            if task.status == "pending"
        ]
        if not candidates:
            candidates = [
                task for task in ledger.tasks.values()
                if task.status == "deferred"
            ]
        if not candidates:
            ledger.current_task_id = ""
            return None
        ancestors = ancestor_state_distances(
            ledger, ledger.current_state_id)
        ancestor_candidates = [
            task for task in candidates
            if task.state_id in ancestors
        ]
        if ancestor_candidates:
            task = min(
                ancestor_candidates,
                key=lambda item: (item.created_seq, ancestors[item.state_id]),
            )
            task.status = "active"
            ledger.current_task_id = task.task_id
            return task
        distances = directed_state_distances(ledger, ledger.current_state_id)
        current_occurrences = ledger.state_occurrences(ledger.current_state_id)
        current_region_order = {
            occurrence.region_id: index
            for index, occurrence in enumerate(current_occurrences)
        }

        def distance(task: Task) -> Optional[int]:
            values = [
                distances[state_id]
                for state_id in task_source_states(ledger, task)
                if state_id in distances
            ]
            return min(values) if values else None

        def current_region_priority(task: Task) -> tuple[int, int]:
            operation = (
                ledger.operations.get(task.operation_id)
                if task.kind == "explore_operation" else None
            )
            if operation is None or operation.region_id not in current_region_order:
                return 1, len(current_region_order)
            region = ledger.regions.get(operation.region_id)
            occurrence_states = {
                ledger.occurrences[item].state_id
                for item in (region.occurrence_ids if region else [])
                if item in ledger.occurrences
            }
            newly_revealed = occurrence_states == {ledger.current_state_id}
            return (
                0 if newly_revealed else 1,
                current_region_order[operation.region_id],
            )

        def scheduling_key(task: Task) -> tuple[bool, int, int, int, int]:
            hops = distance(task)
            region_priority, region_order = current_region_priority(task)
            return (
                hops is None, hops or 0, region_priority, region_order,
                task.created_seq,
            )

        task = min(
            candidates,
            key=scheduling_key,
        )
        task.status = "active"
        ledger.current_task_id = task.task_id
        return task

    @staticmethod
    def settle(
        ledger: ExplorationLedger,
        task: Task,
        *,
        result: str,
        reason: str,
    ) -> None:
        if result == "completed":
            task.status = "done"
        elif result == "deferred":
            task.status = "deferred"
        elif result == "failed":
            task.status = "failed"
        elif result == "retry":
            task.status = "active"
        task.reason = reason
        if task.kind == "explore_operation" and task.operation_id:
            operation = ledger.operations.get(task.operation_id)
            if operation is not None:
                operation.result = reason
                if result == "completed":
                    operation.status = "verified"
                elif result == "deferred":
                    operation.status = "deferred"
                elif result == "failed":
                    operation.status = "failed"
                elif result == "retry":
                    operation.status = "active"
        if task.status in {"done", "deferred", "failed", "cancelled"}:
            ledger.current_task_id = ""

    @staticmethod
    def gaps(ledger: ExplorationLedger) -> list[str]:
        gaps = []
        for task in ledger.tasks.values():
            if (task.kind != "explore_operation"
                    and task.status in {
                        "pending", "active", "deferred", "failed"
                    }):
                label = task.state_id
                gaps.append(f"{task.task_id} {task.kind} {label}: {task.status}")
        for (_region_id, canonical_id), tasks in _operation_task_groups(
                ledger).items():
            operations = [
                ledger.operations[task.operation_id]
                for task in tasks
                if task.operation_id in ledger.operations
            ]
            identity = ledger.canonical_operations.get(canonical_id)
            canonical_operations = [
                ledger.operations[operation_id]
                for operation_id in (identity.operation_ids if identity else [])
                if operation_id in ledger.operations
            ]
            if any(
                    operation.status == "verified"
                    for operation in (canonical_operations or operations)):
                continue
            open_tasks = [
                task for task in tasks
                if task.status in {"pending", "active", "deferred", "failed"}
            ]
            if not open_tasks:
                continue
            status = next(
                item for item in ("active", "pending", "deferred", "failed")
                if any(task.status == item for task in open_tasks)
            )
            if len(tasks) == 1:
                task = tasks[0]
                gaps.append(
                    f"{task.task_id} explore_operation "
                    f"{task.operation_id}: {status}")
                continue
            binding_ids = ",".join(task.operation_id for task in tasks)
            gaps.append(
                f"{canonical_id} explore_operation "
                f"bindings={binding_ids}: {status}")
        if ledger.schema == "modular_exploration.v5":
            for identity in ledger.canonical_operations.values():
                bindings = [
                    ledger.operations[operation_id]
                    for operation_id in identity.operation_ids
                    if operation_id in ledger.operations
                ]
                parameter_statuses = {
                    operation.parameter_status for operation in bindings
                }
                settled_statuses = parameter_statuses & {"none", "observed"}
                if len(settled_statuses) > 1:
                    gaps.append(
                        f"{identity.canonical_operation_id} "
                        "parameter_conflict: none,observed")
                    continue
                if not bindings or settled_statuses:
                    continue
                summary = next((
                    operation.parameter_summary for operation in bindings
                    if operation.parameter_summary
                ), "参数尚未确认")
                gaps.append(
                    f"{identity.canonical_operation_id} parameter_unknown: "
                    f"{summary}")
        return gaps


__all__ = [
    "TaskScheduler", "ancestor_state_distances", "directed_state_distances",
    "exploration_predecessor_tasks", "logical_task_count",
    "task_required_region_ids", "task_source_states",
]
