"""Prepare a modular ledger for fresh Region discovery after resume."""

from __future__ import annotations

from .contracts import PageReport, ScreenReport
from .ledger import ExplorationLedger
from .models import Task
from .settlement import SettlementContractError
from .tasks import TaskScheduler


def validate_resume_state_composition(
    ledger: ExplorationLedger, screen: ScreenReport, report: PageReport | None,
) -> None:
    """A partial Region observation does not establish a complete State identity."""
    state = ledger.states.get(screen.state_ref)
    if (state is None or not state.survey_complete
            or state.page_id != screen.page_ref or screen.identity == "uncertain"):
        return
    expected = {item.region_id for item in ledger.state_occurrences(state.state_id)}
    reported = {item.region_ref for item in report.regions} if report else set()
    if expected and reported == expected:
        return
    raise SettlementContractError(
        code="RESUME_STATE_COMPOSITION_UNCONFIRMED", field_path="screen",
        expected=f"fresh确认完整Region组合 {sorted(expected)}，或用new_state记录局部观察",
        received=f"State {state.state_id}，本轮Region refs {sorted(reported)}",
        message=("局部Region恢复不能证明整个已完成State相同。若最新图确为该State，"
                 "在page_report列出其全部可见Region引用，已知控件/操作列表可空；"
                 "组合不同或只确认局部时用new_state并将state_ref留空，保留局部恢复，"
                 "不要为凑旧State而复制实际不可见的Region。"),
    )


def prepare_resume_region_rediscovery(ledger: ExplorationLedger) -> None:
    """Normalize interrupted work and clear stale live-position bindings."""
    scheduler = TaskScheduler()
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
        actual_operation_id = str(attempt.action.get("operation_ref") or "")
        operation = ledger.operations.get(actual_operation_id)
        if operation is not None and operation.status not in {"verified", "failed", "cancelled"}:
            task = ledger.operation_task(actual_operation_id)
            if task is None:
                task_id = ledger.mint("task")
                task = Task(task_id, "explore_operation", "pending", attempt.source_state_id,
                            actual_operation_id, created_seq=len(ledger.tasks) + 1)
                ledger.tasks[task_id] = task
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
            actual_operation_id=actual_operation_id,
            reason=attempt.visible_result,
        )
    for task in ledger.tasks.values():
        if task.status != "active":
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


__all__ = ["prepare_resume_region_rediscovery", "validate_resume_state_composition"]
