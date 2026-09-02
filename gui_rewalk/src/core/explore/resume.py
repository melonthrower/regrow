"""Resume a modular ledger from an exact State or fresh Region discovery."""

from __future__ import annotations

from dataclasses import dataclass

from .artifacts import ArtifactStore
from .ledger import ExplorationLedger
from .tasks import TaskScheduler


@dataclass(frozen=True)
class ResumeLocation:
    ok: bool
    page_id: str = ""
    state_id: str = ""
    reason: str = ""
    rediscover_regions: bool = False


def locate_resume_position(
    *,
    ledger: ExplorationLedger,
    artifacts: ArtifactStore,
    live_screenshot: bytes,
) -> ResumeLocation:
    """Reuse an exact State; otherwise let the main Agent rediscover Regions."""
    try:
        state_frames = [
            (state, artifacts.read(state.screenshot_ref))
            for state in ledger.states.values()
        ]
    except (KeyError, OSError) as exc:
        return ResumeLocation(False, reason=(
            f"resume candidate evidence unavailable: {type(exc).__name__}"))
    exact = [
        state for state, screenshot in state_frames
        if screenshot == live_screenshot
    ]
    if len(exact) == 1:
        state = exact[0]
        return ResumeLocation(
            True, state.page_id, state.state_id,
            "unique byte-identical known State")
    if len(exact) > 1:
        return ResumeLocation(False, reason=(
            "multiple byte-identical known States"))
    return ResumeLocation(
        True,
        reason=(
            "live frame is not byte-identical to a known State; "
            "rediscover visible Regions from the fresh screenshot"),
        rediscover_regions=True,
    )


def apply_resume_location(
    ledger: ExplorationLedger,
    *,
    page_id: str,
    state_id: str,
    rediscover_regions: bool = False,
) -> None:
    """Bind a verified live State and normalize interrupted task state."""
    if (not rediscover_regions and (
            state_id not in ledger.states
            or ledger.states[state_id].page_id != page_id)):
        raise ValueError("resume location does not identify a known Page State")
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
    ledger.current_page_id = "" if rediscover_regions else page_id
    ledger.current_state_id = "" if rediscover_regions else state_id
    ledger.current_task_id = ""
    ledger.event(
        ("resume_region_rediscovery_required"
         if rediscover_regions else "resume_location_resolved"),
        page_id=ledger.current_page_id,
        state_id=ledger.current_state_id,
    )


__all__ = [
    "ResumeLocation",
    "apply_resume_location",
    "locate_resume_position",
]
