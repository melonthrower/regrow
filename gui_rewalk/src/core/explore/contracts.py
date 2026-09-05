"""Small model-facing response contract and parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence


APP_SCOPES = frozenset({"target_app", "external_app", "uncertain"})
SCREEN_IDENTITIES = frozenset({
    "new_page", "new_state", "known", "uncertain",
})
OPERATION_HANDLING = frozenset({"explore", "record", "defer"})
PARAMETER_STATUSES = frozenset({"unknown", "none", "observed"})
ACTION_KINDS = frozenset({
    "click", "double_click", "right_click", "long_press", "input_text",
    "hover", "scroll", "back", "wait",
})
ACTION_PURPOSES = frozenset({"survey", "execute", "route", "recover"})
ACTION_OUTCOMES = frozenset({"success", "no_effect", "failed", "uncertain"})
TASK_RESULTS = frozenset({"completed", "retry", "deferred", "failed", "unchanged"})
CURRENT_TASK_RESULTS = frozenset({"deferred", "failed"})


def _text(value: Any, *, required: bool = False, limit: int = 600) -> str:
    text = " ".join(str(value or "").split()).strip()
    if required and not text:
        raise ValueError("required text is empty")
    return text[:limit]


def _array(value: Any, name: str) -> List[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    return value


@dataclass(frozen=True)
class ScreenReport:
    identity: str
    page_ref: str
    page_name: str
    page_summary: str
    state_ref: str
    state_name: str
    state_summary: str


@dataclass(frozen=True)
class OperationReport:
    action: str
    target: str
    handling: str
    reason: str
    direction: str = ""
    parameter_status: str = "unknown"
    parameter_summary: str = ""
    operation_ref: str = ""


@dataclass(frozen=True)
class ElementReport:
    name: str
    operations: Sequence[OperationReport]
    element_ref: str = ""


@dataclass(frozen=True)
class RegionReport:
    name: str
    summary: str
    elements: Sequence[ElementReport]
    region_operations: Sequence[OperationReport]
    memory: str = ""
    region_ref: str = ""


@dataclass(frozen=True)
class PageReport:
    regions: Sequence[RegionReport]
    survey_complete: bool
    coverage_note: str


@dataclass(frozen=True)
class RepresentativeProbe:
    operation_ref: str
    goal: str
    member_owner_refs: Sequence[str]
    representative_owner_refs: Sequence[str]


@dataclass(frozen=True)
class CompletedElementAction:
    element_ref: str
    action: str
    completed: bool


@dataclass(frozen=True)
class CompletedRegionAction:
    region_ref: str
    action: str
    completed: bool
    direction: str = ""


@dataclass(frozen=True)
class FunctionInfoUpdate:
    region_ref: str
    memory: str


@dataclass(frozen=True)
class ParameterInfoUpdate:
    status: str
    summary: str


@dataclass(frozen=True)
class PreviousActionReport:
    attempt_ref: str
    reason: str
    element_actions: Sequence[CompletedElementAction] = ()
    region_actions: Sequence[CompletedRegionAction] = ()
    function_info: Sequence[FunctionInfoUpdate] = ()
    parameter_info: Optional[ParameterInfoUpdate] = None
    outcome: str = ""
    task_result: str = ""
    visible_result: str = ""
    corrected_target: str = ""
    satisfied_operation_refs: Sequence[str] = ()
    representative_same_kind: Optional[bool] = None
    region_effects: Optional[Sequence[Mapping[str, Any]]] = None


@dataclass(frozen=True)
class ActionRequest:
    kind: str
    purpose: str
    target: str
    point_1000: Optional[Sequence[float]]
    text: str
    direction: str
    amount: int
    operation_ref: str
    owner_ref: str = ""


@dataclass(frozen=True)
class AgentTurn:
    app_scope: str
    strategy: str
    screen: Optional[ScreenReport]
    previous_action: Optional[PreviousActionReport]
    page_report: Optional[PageReport]
    action: Optional[ActionRequest]
    current_task_result: str
    finish: bool
    reason: str
    representative_probe: Optional[RepresentativeProbe] = None
    next_operation_ref: str = ""


def _parse_screen(raw: Any) -> Optional[ScreenReport]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("screen must be an object or null")
    identity = _text(raw.get("identity"), required=True, limit=30).casefold()
    if identity not in SCREEN_IDENTITIES:
        raise ValueError("screen.identity is invalid")
    report = ScreenReport(
        identity=identity,
        page_ref=_text(raw.get("page_ref"), limit=40),
        page_name=_text(raw.get("page_name"), required=True, limit=160),
        page_summary=_text(raw.get("page_summary"), required=True),
        state_ref=_text(raw.get("state_ref"), limit=40),
        state_name=_text(raw.get("state_name"), required=True, limit=160),
        state_summary=_text(raw.get("state_summary"), required=True),
    )
    if identity == "known" and (not report.page_ref or not report.state_ref):
        raise ValueError("known screen requires page_ref and state_ref")
    if identity == "new_state" and not report.page_ref:
        raise ValueError("new_state requires page_ref")
    return report


def _parse_page_report(raw: Any) -> Optional[PageReport]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("page_report must be an object or null")
    regions: List[RegionReport] = []
    for region_raw in _array(raw.get("regions"), "page_report.regions"):
        if not isinstance(region_raw, Mapping):
            raise ValueError("each Region must be an object")
        if "region_ref" not in region_raw:
            raise ValueError("Region.region_ref is required")
        def parse_operation(
            operation_raw: Any,
            *,
            owner: str,
        ) -> OperationReport:
            if not isinstance(operation_raw, Mapping):
                raise ValueError("each operation must be an object")
            if "operation_ref" not in operation_raw:
                raise ValueError("operation.operation_ref is required")
            action = _text(
                operation_raw.get("action"), required=True, limit=30,
            ).casefold()
            direction = _text(
                operation_raw.get("direction"), limit=20,
            ).casefold()
            handling = _text(
                operation_raw.get("handling"), required=True, limit=30,
            ).casefold()
            if (owner == "region"
                    and action == "scroll"
                    and direction in {"up", "down"}
                    and handling == "survey"):
                handling = "record"
            if handling not in OPERATION_HANDLING:
                raise ValueError("operation.handling is invalid")
            if not _text(operation_raw.get("parameter_status")):
                raise ValueError("operation.parameter_status is required")
            if not _text(operation_raw.get("parameter_summary")):
                raise ValueError("operation.parameter_summary is required")
            parameter_status = _text(
                operation_raw.get("parameter_status"), limit=30,
            ).casefold()
            if parameter_status not in PARAMETER_STATUSES:
                raise ValueError("operation.parameter_status is invalid")
            if action not in ACTION_KINDS:
                raise ValueError("operation.action is invalid")
            if owner == "element" and action in {"scroll", "back", "wait"}:
                raise ValueError(
                    "Element operation must start from the Element; "
                    "scroll/back/wait are not Element operations")
            if owner == "region":
                if action != "scroll":
                    raise ValueError(
                        "Region operation currently supports only scroll")
                if direction not in {"up", "down", "left", "right"}:
                    raise ValueError(
                        "Region scroll operation requires a valid direction")
            return OperationReport(
                action=action,
                target=_text(operation_raw.get("target"), required=True, limit=200),
                handling=handling,
                reason=_text(operation_raw.get("reason"), required=True),
                direction=direction,
                parameter_status=parameter_status,
                parameter_summary=_text(
                    operation_raw.get("parameter_summary"),
                    required=True,
                ),
                operation_ref=_text(
                    operation_raw.get("operation_ref"), limit=40),
            )

        elements: List[ElementReport] = []
        for element_raw in _array(
                region_raw.get("elements"), "Region.elements"):
            if not isinstance(element_raw, Mapping):
                raise ValueError("each Element must be an object")
            if "element_ref" not in element_raw:
                raise ValueError("Element.element_ref is required")
            element_operations = [
                parse_operation(item, owner="element")
                for item in _array(
                    element_raw.get("operations"), "Element.operations")
            ]
            elements.append(ElementReport(
                name=_text(
                    element_raw.get("name"), required=True, limit=200),
                operations=element_operations,
                element_ref=_text(element_raw.get("element_ref"), limit=40),
            ))
        region_operations = [
            parse_operation(item, owner="region")
            for item in _array(
                region_raw.get("region_operations"),
                "Region.region_operations",
            )
        ]
        regions.append(RegionReport(
            name=_text(region_raw.get("name"), required=True, limit=160),
            summary=_text(region_raw.get("summary"), required=True),
            elements=elements,
            region_operations=region_operations,
            memory=_text(region_raw.get("memory")),
            region_ref=_text(region_raw.get("region_ref"), limit=40),
        ))
    survey_complete = raw.get("survey_complete")
    if not isinstance(survey_complete, bool):
        raise ValueError("page_report.survey_complete must be boolean")
    return PageReport(
        regions=regions,
        survey_complete=survey_complete,
        coverage_note=_text(raw.get("coverage_note"), required=True),
    )


def _parse_previous(raw: Any) -> Optional[PreviousActionReport]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("previous_action must be an object or null")
    if any(key in raw for key in (
            "element_actions", "region_actions", "function_info")):
        element_actions: List[CompletedElementAction] = []
        for item in _array(
                raw.get("element_actions", []),
                "previous_action.element_actions"):
            if not isinstance(item, Mapping):
                raise ValueError("each completed Element action must be an object")
            action = _text(item.get("action"), required=True, limit=30).casefold()
            if action not in ACTION_KINDS - {"scroll", "back", "wait"}:
                raise ValueError("completed Element action is invalid")
            completed = item.get("completed")
            if not isinstance(completed, bool):
                raise ValueError("completed Element action requires boolean completed")
            element_actions.append(CompletedElementAction(
                element_ref=_text(
                    item.get("element_ref"), required=True, limit=40),
                action=action,
                completed=completed,
            ))
        region_actions: List[CompletedRegionAction] = []
        for item in _array(
                raw.get("region_actions", []),
                "previous_action.region_actions"):
            if not isinstance(item, Mapping):
                raise ValueError("each completed Region action must be an object")
            action = _text(item.get("action"), required=True, limit=30).casefold()
            direction = _text(item.get("direction"), limit=20).casefold()
            if action != "scroll" or direction not in {
                    "up", "down", "left", "right"}:
                raise ValueError("completed Region action must be a directed scroll")
            completed = item.get("completed")
            if not isinstance(completed, bool):
                raise ValueError("completed Region action requires boolean completed")
            region_actions.append(CompletedRegionAction(
                region_ref=_text(
                    item.get("region_ref"), required=True, limit=40),
                action=action,
                completed=completed,
                direction=direction,
            ))
        function_info: List[FunctionInfoUpdate] = []
        for item in _array(
                raw.get("function_info", []),
                "previous_action.function_info"):
            if not isinstance(item, Mapping):
                raise ValueError("each function_info item must be an object")
            function_info.append(FunctionInfoUpdate(
                region_ref=_text(
                    item.get("region_ref"), required=True, limit=40),
                memory=_text(item.get("memory"), required=True),
            ))
        parameter_info_raw = raw.get("parameter_info")
        parameter_info = None
        if parameter_info_raw is not None:
            if not isinstance(parameter_info_raw, Mapping):
                raise ValueError(
                    "previous_action.parameter_info must be an object or null")
            status = _text(
                parameter_info_raw.get("status"), required=True, limit=30,
            ).casefold()
            if status not in {"none", "observed"}:
                raise ValueError(
                    "previous_action.parameter_info.status is invalid")
            parameter_info = ParameterInfoUpdate(
                status=status,
                summary=_text(
                    parameter_info_raw.get("summary"), required=True),
            )
        if "region_effects" in raw and any(not isinstance(item, Mapping) for item in
                _array(raw["region_effects"], "previous_action.region_effects")):
            raise ValueError("previous_action.region_effects must contain objects")
        representative_same_kind = raw.get("representative_same_kind")
        if (representative_same_kind is not None
                and not isinstance(representative_same_kind, bool)):
            raise ValueError(
                "previous_action.representative_same_kind must be boolean "
                "or null")
        return PreviousActionReport(
            attempt_ref=_text(raw.get("attempt_ref"), required=True, limit=40),
            reason=_text(raw.get("reason"), required=True),
            element_actions=tuple(element_actions),
            region_actions=tuple(region_actions),
            function_info=tuple(function_info),
            parameter_info=parameter_info,
            representative_same_kind=representative_same_kind,
            region_effects=(tuple(_array(raw["region_effects"], "previous_action.region_effects"))
                            if "region_effects" in raw else None),
        )

    # Legacy parser support for saved fixtures. The live schema no longer
    # exposes these task-centric fields to the model.
    outcome = _text(raw.get("outcome"), required=True, limit=30).casefold()
    task_result = _text(
        raw.get("task_result"), required=True, limit=30,
    ).casefold()
    if outcome not in ACTION_OUTCOMES:
        raise ValueError("previous_action.outcome is invalid")
    if task_result not in TASK_RESULTS:
        raise ValueError("previous_action.task_result is invalid")
    if (task_result == "completed"
            and outcome not in {"success", "no_effect"}):
        raise ValueError(
            "previous_action.task_result=completed requires outcome=success "
            "or conclusive no_effect evidence"
        )
    satisfied_operation_refs = [
        _text(item, required=True, limit=40)
        for item in _array(
            raw.get("satisfied_operation_refs", []),
            "previous_action.satisfied_operation_refs",
        )
    ]
    if len(satisfied_operation_refs) > 3:
        raise ValueError(
            "previous_action.satisfied_operation_refs accepts at most 3 refs")
    if len(set(satisfied_operation_refs)) != len(satisfied_operation_refs):
        raise ValueError(
            "previous_action.satisfied_operation_refs contains duplicates")
    return PreviousActionReport(
        attempt_ref=_text(raw.get("attempt_ref"), required=True, limit=40),
        outcome=outcome,
        task_result=task_result,
        visible_result=_text(raw.get("visible_result"), required=True),
        corrected_target=_text(raw.get("corrected_target"), limit=200),
        reason=_text(raw.get("reason"), required=True),
        satisfied_operation_refs=tuple(satisfied_operation_refs),
    )


def _parse_representative_probe(raw: Any) -> Optional[RepresentativeProbe]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("representative_probe must be an object or null")
    member_refs = [
        _text(item, required=True, limit=40)
        for item in _array(
            raw.get("member_owner_refs"),
            "representative_probe.member_owner_refs",
        )
    ]
    if (not 2 <= len(member_refs) <= 32
            or len(set(member_refs)) != len(member_refs)):
        raise ValueError(
            "representative_probe requires 2..32 distinct member refs")
    owner_refs = [
        _text(item, required=True, limit=40)
        for item in _array(
            raw.get("representative_owner_refs"),
            "representative_probe.representative_owner_refs",
        )
    ]
    if len(owner_refs) != 2 or len(set(owner_refs)) != 2:
        raise ValueError(
            "representative_probe requires exactly two distinct owner refs")
    if not set(owner_refs).issubset(member_refs):
        raise ValueError(
            "representative owners must belong to member_owner_refs")
    return RepresentativeProbe(
        operation_ref=_text(
            raw.get("operation_ref"), required=True, limit=40),
        goal=_text(raw.get("goal"), required=True),
        member_owner_refs=tuple(member_refs),
        representative_owner_refs=tuple(owner_refs),
    )


def _parse_action(raw: Any) -> Optional[ActionRequest]:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("action must be an object or null")
    kind = _text(raw.get("kind"), required=True, limit=30).casefold()
    purpose = _text(raw.get("purpose"), limit=30).casefold()
    if kind not in ACTION_KINDS:
        raise ValueError("action.kind is invalid")
    if purpose and purpose not in ACTION_PURPOSES:
        raise ValueError("action.purpose is invalid")
    point = raw.get("point_1000")
    if point is not None:
        if (not isinstance(point, list) or len(point) != 2
                or not all(isinstance(value, (int, float))
                           and 0 <= float(value) <= 1000 for value in point)):
            raise ValueError("action.point_1000 must be [x,y] in 0..1000 or null")
        point = [float(point[0]), float(point[1])]
        if (max(point) <= 1.0
                and any(value not in {0.0, 1.0} for value in point)):
            raise ValueError(
                "action.point_1000 uses an ambiguous 0..1 coordinate scale")
    targeted = kind in {
        "click", "double_click", "right_click", "long_press", "input_text",
        "hover", "scroll",
    }
    if targeted and point is None:
        raise ValueError(f"{kind} requires point_1000")
    direction = _text(raw.get("direction"), limit=20).casefold()
    if kind == "scroll" and direction not in {"up", "down", "left", "right"}:
        raise ValueError("scroll requires a valid direction")
    amount_raw = raw.get("amount")
    if amount_raw is None:
        amount_raw = 650
    if not isinstance(amount_raw, int) or not 1 <= amount_raw <= 1000:
        raise ValueError("action.amount must be an integer in 1..1000")
    return ActionRequest(
        kind=kind,
        purpose=purpose,
        target=_text(raw.get("target"), limit=200),
        point_1000=point,
        text=str(raw.get("text") or "")[:200],
        direction=direction,
        amount=amount_raw,
        operation_ref=_text(raw.get("operation_ref"), limit=40),
        owner_ref=_text(raw.get("owner_ref"), limit=40),
    )


def parse_turn(
    raw: Mapping[str, Any],
    *,
    has_pending_action: bool,
    pending_attempt_id: str = "",
) -> AgentTurn:
    if not isinstance(raw, Mapping):
        raise ValueError("response must be one JSON object")
    app_scope = _text(raw.get("app_scope"), required=True, limit=30).casefold()
    if app_scope not in APP_SCOPES:
        raise ValueError("app_scope is invalid")
    current_task_result = _text(
        raw.get("current_task_result"), limit=30,
    ).casefold()
    if current_task_result and current_task_result not in CURRENT_TASK_RESULTS:
        if current_task_result == "completed":
            raise ValueError(
                "current_task_result 只允许 deferred/failed，不能事后无动作"
                "结算成功；若先前 route 动作碰巧完成了目标，请用当前 "
                "operation_ref 再以 purpose=execute 执行一次并由前后图结算，"
                "若已无法执行则使用 failed"
            )
        raise ValueError("current_task_result 只允许 deferred/failed")
    previous_action = _parse_previous(raw.get("previous_action"))
    action = _parse_action(raw.get("action"))
    finish = bool(raw.get("finish"))
    if (has_pending_action
            and current_task_result
            and previous_action is not None
            and current_task_result == previous_action.task_result
            and action is None
            and not finish):
        current_task_result = ""
    turn = AgentTurn(
        app_scope=app_scope,
        strategy=_text(raw.get("strategy"), required=True, limit=240),
        screen=_parse_screen(raw.get("screen")),
        previous_action=previous_action,
        page_report=_parse_page_report(raw.get("page_report")),
        action=action,
        current_task_result=current_task_result,
        finish=finish,
        reason=_text(raw.get("reason"), required=True),
        next_operation_ref=_text(raw.get("next_operation_ref"), limit=40),
        representative_probe=_parse_representative_probe(
            raw.get("representative_probe")),
    )
    if has_pending_action != (turn.previous_action is not None):
        expected = "an object" if has_pending_action else "null"
        raise ValueError(f"previous_action must be {expected} this round")
    if (turn.previous_action is not None
            and pending_attempt_id
            and turn.previous_action.attempt_ref != pending_attempt_id):
        raise ValueError(
            "previous_action.attempt_ref must equal pending "
            f"{pending_attempt_id}, got {turn.previous_action.attempt_ref}"
        )
    if turn.current_task_result and has_pending_action:
        raise ValueError(
            "current_task_result requires no pending action; settle "
            "previous_action first"
        )
    if turn.current_task_result and turn.action is not None:
        raise ValueError("current_task_result requires action=null")
    if turn.current_task_result and turn.finish:
        raise ValueError(
            "current_task_result settles only the current task; finish must be false"
        )
    if turn.app_scope == "target_app" and turn.screen is None:
        raise ValueError("target_app requires a screen report")
    if turn.app_scope != "target_app" and turn.page_report is not None:
        raise ValueError("non-target screen cannot submit page_report")
    return turn


__all__ = [
    "ACTION_KINDS", "ACTION_PURPOSES", "CURRENT_TASK_RESULTS", "AgentTurn", "ActionRequest",
    "CompletedElementAction", "CompletedRegionAction", "FunctionInfoUpdate",
    "ParameterInfoUpdate",
    "ElementReport", "OperationReport", "PageReport", "PreviousActionReport", "RegionReport",
    "ScreenReport", "parse_turn",
]
