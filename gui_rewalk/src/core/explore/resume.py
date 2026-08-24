"""Fail-closed modular-ledger resume and live Page/State location."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Dict, List

from ..scenario.live_state_locator import KnownPageStateLocator
from .artifacts import ArtifactStore
from .ledger import ExplorationLedger
from .tasks import TaskScheduler


@dataclass(frozen=True)
class ResumeLocation:
    ok: bool
    page_id: str = ""
    state_id: str = ""
    reason: str = ""
    new_page: bool = False


class _StateVLM:
    def __init__(self, agent: Any):
        self.agent = agent

    def predict_mm(self, prompt: str, images: List[bytes]):
        return self.agent.locate_resume_state(prompt, images)


def _state_candidate(
    ledger: ExplorationLedger,
    artifacts: ArtifactStore,
    state_id: str,
) -> Dict[str, Any]:
    state = ledger.states[state_id]
    regions = []
    for occurrence in ledger.state_occurrences(state_id):
        regions.append({
            "name": occurrence.name,
            "summary": occurrence.summary,
            "operations": [
                item.target for item in ledger.occurrence_operations(
                    occurrence.occurrence_id)
            ],
        })
    return {
        "state_ref": state.state_id,
        "page_ref": state.page_id,
        "state_name": state.name,
        "state_summary": state.summary,
        "regions": regions,
        "screenshot": artifacts.read(state.screenshot_ref),
    }


def locate_resume_position(
    *,
    ledger: ExplorationLedger,
    artifacts: ArtifactStore,
    live_screenshot: bytes,
    agent: Any,
) -> ResumeLocation:
    """Locate the live frame in the immutable known ledger, or fail closed."""
    try:
        state_candidates = [
            _state_candidate(ledger, artifacts, state_id)
            for state_id in ledger.states
        ]
    except (KeyError, OSError) as exc:
        return ResumeLocation(False, reason=(
            f"resume candidate evidence unavailable: {type(exc).__name__}"))
    exact = [
        item for item in state_candidates
        if item["screenshot"] == live_screenshot
    ]
    if len(exact) == 1:
        item = exact[0]
        return ResumeLocation(
            True, item["page_ref"], item["state_ref"],
            "unique byte-identical known State")
    if len(exact) > 1:
        return ResumeLocation(False, reason=(
            "multiple byte-identical known States"))

    page_candidates = []
    for page in ledger.pages.values():
        if not page.state_ids:
            continue
        representative_id = (
            ledger.current_state_id
            if ledger.current_state_id in page.state_ids
            else page.state_ids[0]
        )
        state = next(
            item for item in state_candidates
            if item["state_ref"] == representative_id)
        page_candidates.append({
            "page_ref": page.page_id,
            "page_name": page.name,
            "page_summary": page.summary,
            "regions": state["regions"],
            "screenshot": state["screenshot"],
        })
    page_names = {
        item["page_name"]: item["page_ref"] for item in page_candidates
    }
    if len(page_names) != len(page_candidates):
        return ResumeLocation(False, reason="resume Page names are ambiguous")
    page_cards = [{
        "page_ref": item["page_ref"],
        "page_name": item["page_name"],
        "page_summary": item["page_summary"],
        "regions": item["regions"],
    } for item in page_candidates]
    try:
        page_shortlist = agent.shortlist_resume_pages(
            "Current image is the live resume frame. Select one or two registered "
            "Pages that Page Identity must compare. Always shortlist the closest "
            "known candidates even if the frame may be a new Page. Do not decide "
            "Page identity. Candidate Page cards: "
            + json.dumps(page_cards, ensure_ascii=False, separators=(",", ":")),
            live_screenshot,
        )
        selected_page_refs = page_shortlist.get("candidate_page_refs")
        if (
            not isinstance(selected_page_refs, list)
            or not 1 <= len(selected_page_refs) <= 2
            or len(selected_page_refs) != len(set(selected_page_refs))
            or any(item not in {row["page_ref"] for row in page_candidates}
                   for item in selected_page_refs)
        ):
            return ResumeLocation(False, reason="invalid resume Page shortlist")
        selected_pages = [
            next(row for row in page_candidates if row["page_ref"] == page_ref)
            for page_ref in selected_page_refs
        ]
        page_result = agent.resolve_resume_page({
            "identity_stage": "page",
            "current_screenshot": live_screenshot,
            "suspected_pages": [item["page_name"] for item in selected_pages],
            "proposed_new_name": "",
            "reason": "Resume must bind the live frame to one registered Page.",
            "registered_page_count": len(page_candidates),
            "registered_pages": [{
                "page_name": item["page_name"],
                "page_summary": item["page_summary"],
                "regions": item["regions"],
                "representative_screenshot": item["screenshot"],
            } for item in selected_pages],
        })
    except Exception as exc:
        return ResumeLocation(False, reason=(
            f"resume Page identity unavailable: {type(exc).__name__}"))
    matched_name = str(page_result.get("matched_page_name") or "")
    page_reason = str(page_result.get("reason") or "").strip()
    if page_result.get("status") == "new" and page_reason:
        return ResumeLocation(
            True, reason=page_reason, new_page=True)
    page_id = (
        page_names.get(matched_name, "")
        if page_result.get("status") == "known" and page_reason else ""
    )
    if not page_id:
        return ResumeLocation(False, reason=(
            page_reason or "resume Page unresolved"))
    page_states = [
        item for item in state_candidates if item["page_ref"] == page_id
    ]
    state_cards = [{
        "state_ref": item["state_ref"],
        "state_name": item["state_name"],
        "state_summary": item["state_summary"],
        "regions": item["regions"],
    } for item in page_states]
    try:
        state_shortlist = agent.shortlist_resume_states(
            "Current image is the live resume frame on the already selected Page. "
            "Select one or two registered States that State Identity must compare. "
            "Do not decide State identity. Candidate State cards: "
            + json.dumps(state_cards, ensure_ascii=False, separators=(",", ":")),
            live_screenshot,
        )
    except Exception as exc:
        return ResumeLocation(False, reason=(
            f"resume State shortlist unavailable: {type(exc).__name__}"))
    selected_state_refs = state_shortlist.get("candidate_state_refs")
    allowed_states = {item["state_ref"] for item in page_states}
    if (
        not isinstance(selected_state_refs, list)
        or not 1 <= len(selected_state_refs) <= 2
        or len(selected_state_refs) != len(set(selected_state_refs))
        or any(item not in allowed_states for item in selected_state_refs)
    ):
        return ResumeLocation(False, reason="invalid resume State shortlist")
    selected_states = [
        next(item for item in page_states if item["state_ref"] == state_ref)
        for state_ref in selected_state_refs
    ]
    state_locator = KnownPageStateLocator(_StateVLM(agent))
    state_id = state_locator.locate(
        live_screenshot, selected_states, page_ref=page_id)
    if not state_id:
        return ResumeLocation(False, reason=(
            state_locator.last_reason or "resume State unresolved"))
    return ResumeLocation(
        True, page_id, state_id,
        f"{page_reason}; {state_locator.last_reason}")


def apply_resume_location(
    ledger: ExplorationLedger,
    *,
    page_id: str,
    state_id: str,
    new_page: bool = False,
) -> None:
    """Bind a verified live State and normalize interrupted task state."""
    if (not new_page and (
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
    ledger.current_page_id = "" if new_page else page_id
    ledger.current_state_id = "" if new_page else state_id
    ledger.current_task_id = ""
    ledger.event(
        "resume_location_new_page" if new_page else "resume_location_resolved",
        page_id=ledger.current_page_id,
        state_id=ledger.current_state_id,
    )


__all__ = [
    "ResumeLocation",
    "apply_resume_location",
    "locate_resume_position",
]
