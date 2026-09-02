"""Prepare a modular ledger for fresh Region discovery after resume."""

from __future__ import annotations

from .ledger import ExplorationLedger
from .tasks import TaskScheduler


def prepare_resume_region_rediscovery(ledger: ExplorationLedger) -> None:
    """Normalize interrupted work and clear stale live-position bindings."""
    scheduler = TaskScheduler()
    pending_task_ids = set()
    for attempt in ledger.attempts.values():
        if attempt.outcome != "pending":
            continue
        auxiliary_attempt = bool(
            attempt.purpose in {"route", "recover", "survey"}
            and not str(attempt.action.get("operation_ref") or "").strip()
        )
        attempt.outcome = "uncertain"
        attempt.visible_result = (
            "运行在辅助动作落地结算前中断；resume 无法证明该动作是否生效，"
            "但该动作没有执行绑定 Operation，原任务继续保持 pending。"
            if auxiliary_attempt else
            "运行在动作落地结算前中断；resume 无法证明该动作是否生效。")
        attempt.target_state_id = ""
        task = ledger.tasks.get(attempt.task_id)
        if task is not None and not auxiliary_attempt:
            pending_task_ids.add(task.task_id)
            scheduler.settle(
                ledger,
                task,
                result="failed",
                reason=(
                    "中断时仍有未结算 ActionAttempt；为避免重复执行可能已生效的"
                    "动作，保留 uncertain evidence 和 failed gap。"),
            )
        ledger.event(
            "resume_pending_attempt_abandoned",
            attempt_id=attempt.attempt_id,
            task_id=attempt.task_id,
            reason=attempt.visible_result,
        )
    for task in ledger.tasks.values():
        if task.status != "active" or task.task_id in pending_task_ids:
            continue
        task.status = "pending"
        if task.operation_id in ledger.operations:
            operation = ledger.operations[task.operation_id]
            if operation.status == "active":
                operation.status = "pending"
    ledger.current_page_id = ""
    ledger.current_state_id = ""
    ledger.current_task_id = ""
    ledger.event(
        "resume_region_rediscovery_required",
        page_id="",
        state_id="",
    )


__all__ = ["prepare_resume_region_rediscovery"]
