"""Model-led screenshot exploration without the guided traversal pipeline."""

from __future__ import annotations

import io
import json
import logging
import os
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence

from PIL import Image, ImageDraw

from ...app_lifecycle import restart_app_preserving_data
from ...graph.mobile_ops import is_app_foreground
from ..action_space import (
    is_android as platform_is_android,
    normalize_native_action,
)
from .autonomous_protocol import (
    ENTRY_REVIEW_SPECIALIST_PROMPT,
    NaturalExplorationMap,
    PAGE_IDENTITY_RESPONSE_SCHEMA,
    PROTOCOL_PROMPT,
    ToolEvidence,
    TOOL_NAMES,
    available_tool_catalog,
    protocol_prompt_for,
)
from .autonomous_action_tools import (
    ActionValidationError,
    CLICK_REVIEW_PROMPT,
    CLICK_REVIEW_SCHEMA,
    INTERRUPTION_REVIEW_PROMPT,
    INTERRUPTION_REVIEW_SCHEMA,
    action_tool_catalog,
    build_action_result,
    validate_action_tool_call,
)
from .autonomous_entry_tools import AutonomousEntryLedger
from .autonomous_region_tools import (
    AutonomousRegionRegistry,
    AutonomousRegionState,
    REGION_REVIEW_PROMPT,
    REGION_REVIEW_SCHEMA,
    RegionProtocolError,
    screenshot_frame_id,
)


logger = logging.getLogger(__name__)

TASK_REJECTION_LIMIT = 5
RUN_REJECTION_LIMIT = 10
INTERRUPTION_ROUND_LIMIT = 3
REGION_REVIEW_ATTEMPT_LIMIT = 3
VALID_ACTIONS = {"CALL_TOOL"}
VALID_OUTCOMES = {
    "not_applicable", "changed", "no_visible_change", "uncertain",
}
VALID_SAFETY = {"safe", "unsafe", "uncertain"}
VALID_TEMPORARY_STATE_STATUSES = {
    "not_applicable", "restored", "still_changed", "uncertain",
}


AUTONOMOUS_PROMPT = """\
你是 GUI 应用的全遍历探索主 Agent。目标是在安全边界内发现目标应用所有可到达的页面、前景功能表面、Region 和
独立功能入口，并维护可复核的页面关系与动作证据。你理解界面、选择工具、规划路线、处理干扰和循环；框架执行动作、
保存证据、维护账本并返回事实缺口。框架记录可以被你质疑，但你的观察在复核和真实动作证据落账前不是认证事实。
""" + PROTOCOL_PROMPT


SURVEY_TASK_TOOL_NAMES = set(TOOL_NAMES) - {"reuse_entry_result"}
EXPLORE_TASK_TOOL_NAMES = {
    "page_identity", "report_record_error",
    "finish_exploration", "reuse_entry_result",
    "handle_interruption", "click", "hover", "scroll", "navigate",
    "gesture",
}


_POINT_SCHEMA = {"anyOf": [{"type": "array", "items": {"type": "number"},
                             "minItems": 2, "maxItems": 2}, {"type": "null"}]}
_DIRECTION_SCHEMA = {"anyOf": [{"type": "string", "enum": [
    "up", "down", "left", "right"]}, {"type": "null"}]}
_BBOX_SCHEMA = {"anyOf": [{"type": "array", "items": {"type": "number"},
                            "minItems": 4, "maxItems": 4}, {"type": "null"}]}
_ENTRY_OCCURRENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "target": {"type": "string"},
        "bbox_1000": _BBOX_SCHEMA,
    },
    "required": ["target"],
    "additionalProperties": False,
}
_NEW_ENTRY_SCHEMA = {
    "type": "object",
    "properties": {
        "target": {
            "type": "string",
            "description": (
                "Name the actual visible, pointable interactive target. Do not "
                "name inferred functions, static content, or disabled controls."
            ),
        },
        "bbox_1000": _BBOX_SCHEMA,
        "equivalent_occurrences": {
            "type": "array", "items": _ENTRY_OCCURRENCE_SCHEMA,
        },
        "equivalent_to_entry_id": {
            "type": "string",
            "description": (
                "Optional exact verified entry ID exposed on this Region "
                "candidate. Use it only when the visible control has stable "
                "equivalent semantics; otherwise leave it empty."
            ),
        },
    },
    "required": ["target"],
    "additionalProperties": False,
}
_PAGE_REGION_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": (
                "Stable natural-language Region name that distinguishes its "
                "main function from nearby Regions; do not name it from a "
                "generic layout slot, position, sequence, or changing value."
            ),
        },
        "summary": {"type": "string"},
        "survey_memory": {"type": "string"},
        "bbox_1000": _BBOX_SCHEMA,
        "equivalent_to_region_ref": {
            "type": "string",
            "description": (
                "Use a provided Region ref only when the main visible "
                "inner components and entry semantics correspond. A shared "
                "outer content container or layout slot is not enough; "
                "otherwise leave it empty."
            ),
        },
        "equivalence_reason": {
            "type": "string",
            "description": (
                "Briefly name the corresponding components, or explain the "
                "key conflict when keeping a new Region separate."
            ),
        },
        "coverage_complete": {"type": "boolean"},
        "entries": {
            "type": "array",
            "items": _NEW_ENTRY_SCHEMA,
            "description": (
                "Visible independent function entries owned by this Region. "
                "The framework binds them to this Region automatically."
            ),
        },
    },
    "required": ["name", "coverage_complete"],
    "additionalProperties": False,
}
_PAGE_UPDATE_SCHEMA = {
    "type": "object",
    "properties": {
        "page_name": {"type": "string"},
        "regions": {
            "type": "array", "items": _PAGE_REGION_SCHEMA,
        },
    },
    "required": ["page_name"],
    "additionalProperties": False,
}
_ENTRY_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "independent_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "region_name": {"type": "string"},
                    "target": {"type": "string"},
                },
                "required": ["region_name", "target"],
                "additionalProperties": False,
            },
            "description": (
                "Exact Region and target pairs from pending_entry_review that "
                "open or switch to an independent primary-function Page, "
                "dialog, menu, panel, or hidden functional Region. Review every "
                "visible interactive titlebar or toolbar control except "
                "minimize, maximize/restore, and close, but retain it only when "
                "it serves the application's primary functionality."
            ),
        },
        "missed_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "region_name": {"type": "string"},
                    "target": {"type": "string"},
                },
                "required": ["region_name", "target"],
                "additionalProperties": False,
            },
            "description": (
                "Visible primary-function entries omitted from the "
                "candidate list and clearly distinct from every candidate "
                "already exposed for the same Region. Do not add aliases, "
                "position-only names, or partially obscured views of an "
                "existing candidate. Review titlebar/toolbar controls rather "
                "than automatically retaining them. Use an exact Region name exposed in "
                "pending_entry_review.regions; otherwise leave them out."
            ),
        },
        "deferred_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "region_name": {"type": "string"},
                    "target": {"type": "string"},
                },
                "required": ["region_name", "target"],
                "additionalProperties": False,
            },
            "description": (
                "Exact pending candidate pairs that cannot be judged from the "
                "current screenshot because the actual control is obscured, "
                "cropped, or visually unclear. Do not defer candidates that "
                "are visibly auxiliary, internal, or window-management controls."
            ),
        },
        "deferred_regions": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Exact names from pending_entry_review.regions whose entry "
                "coverage cannot be checked reliably because that Region is "
                "obscured, cropped, or visually unclear, including when a "
                "covered part of a continuous interactive layout could contain "
                "peer entries. Region coverage is not candidate visibility: "
                "if a foreground surface covers a continuous Region area large "
                "enough to hide a normal control, defer it even when all named "
                "candidates remain visible. Do not defer when the obstruction "
                "is outside the Region or too small to hide a control."
            ),
        },
    },
    "required": [
        "independent_entries", "missed_entries", "deferred_entries",
        "deferred_regions",
    ],
    "additionalProperties": False,
}
ENTRY_REVIEW_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        **deepcopy(_ENTRY_REVIEW_SCHEMA["properties"]),
        "reason_consistent": {
            "type": "boolean",
            "description": (
                "Whether the main Agent's stated reason agrees with the latest "
                "screenshot and the reviewer's keep/drop/defer decisions. Return "
                "false when the reason calls a dropped candidate explorable or "
                "calls a retained candidate non-explorable, or claims complete "
                "coverage for a deferred Region."
            ),
        },
        "reason": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Brief visual and functional justification for the retained, "
                "added, dropped, and deferred entries or Regions."
            ),
        },
    },
    "required": [
        "independent_entries", "missed_entries", "deferred_entries",
        "deferred_regions",
        "reason_consistent", "reason",
    ],
    "additionalProperties": False,
}
RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "screen": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "Canonical Page-node name for the current functional "
                        "surface, not the most prominent header, app-shell, "
                        "parent-container, or Region label."
                    ),
                },
                "identity": {"type": "string", "enum": [
                    "new", "known", "uncertain"]},
            },
            "required": ["name", "identity"],
            "additionalProperties": False,
        },
        "reason": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Concise natural-language reason for the current Page judgment, "
                "stage conclusion, and chosen tool or lack of action."
            ),
        },
        "previous_action": {
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": sorted(VALID_OUTCOMES)},
                "reason": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Natural-language explanation of the observed result. "
                        "When it differs from the expected result, state the "
                        "most likely contextual cause and visible evidence."
                    ),
                },
                "matches_intent": {
                    "type": "boolean",
                    "description": (
                        "The Reviewer-bound target is fixed. True only when "
                        "the visible result satisfies that pending entry or "
                        "action. During discovery, a coherent immediate "
                        "transition is that target's observed result even when "
                        "the destination was not known or another entry shares "
                        "it. task.page is the before-action source, not a "
                        "required landing Page; do not predict a destination "
                        "from the target name."
                    ),
                },
                "failure_kind": {
                    "anyOf": [
                        {"type": "string", "enum": [
                            "temporarily_unavailable", "not_interactive",
                        ]},
                        {"type": "null"},
                    ],
                    "description": (
                        "Set a non-null value only when the main Agent explicitly "
                        "decides that a Reviewer-confirmed exact entry attempt "
                        "should stop: the real control is temporarily unavailable "
                        "or the target is not interactive. Use null while the "
                        "entry should remain retryable or for other outcomes."
                    ),
                },
            },
            "required": [
                "outcome", "reason", "matches_intent", "failure_kind",
            ],
            "additionalProperties": False,
        },
        "previous_tool_review": {"anyOf": [{
                "type": "object",
                "properties": {
                    "decision": {"type": "string", "enum": [
                        "accept", "reject", "uncertain"]},
                    "reason": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "Natural-language reason for accepting, rejecting, "
                            "or leaving the specialist proposal uncertain."
                        ),
                    },
                },
                "required": ["decision", "reason"],
                "additionalProperties": False,
            }, {"type": "null"}]},
        "page_update": {"anyOf": [_PAGE_UPDATE_SCHEMA, {"type": "null"}]},
        "entry_review": {"anyOf": [_ENTRY_REVIEW_SCHEMA, {"type": "null"}]},
        "action": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string"},
                "tool_arguments": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
            "required": ["tool_name", "tool_arguments"],
            "additionalProperties": False,
        },
    },
    "required": ["screen", "reason", "action"],
    "additionalProperties": False,
}


def response_schema_for_tools(
    tool_catalog: Sequence[Dict[str, Any]],
    *,
    has_previous: bool = False,
    requires_tool_review: bool = False,
    requires_entry_review: bool = False,
) -> Dict[str, Any]:
    """Build the smallest state-specific response schema for this turn."""
    variants: List[Dict[str, Any]] = []
    base_action = RESPONSE_SCHEMA["properties"]["action"]
    for item in tool_catalog:
        name = str(item.get("name") or "").strip()
        arguments = item.get("input_schema")
        if not name or not isinstance(arguments, dict):
            continue
        variant = deepcopy(base_action)
        variant["properties"]["tool_name"] = {
            "type": "string", "enum": [name],
        }
        variant["properties"]["tool_arguments"] = deepcopy(arguments)
        variants.append(variant)
    if not variants:
        raise ValueError("at least one strict tool schema must be exposed")
    schema = deepcopy(RESPONSE_SCHEMA)
    schema["properties"]["action"] = {"anyOf": [*variants, {"type": "null"}]}
    if not has_previous:
        schema["properties"].pop("previous_action", None)
    if not requires_tool_review:
        schema["properties"].pop("previous_tool_review", None)
    if requires_entry_review:
        schema["properties"].pop("page_update", None)
        schema["properties"]["action"] = {"type": "null"}
    else:
        schema["properties"].pop("entry_review", None)
    schema["required"] = ["screen", "reason", "action"]
    if has_previous:
        schema["required"].append("previous_action")
    if requires_tool_review:
        schema["required"].append("previous_tool_review")
    if requires_entry_review:
        schema["required"].append("entry_review")
    return schema


def _require_model_reason(
    payload: Dict[str, Any],
    *,
    role: str,
) -> Dict[str, Any]:
    """Reject a model judgment that gives no human-readable rationale."""
    if not str(payload.get("reason") or "").strip():
        raise RuntimeError(f"{role} returned no non-empty reason")
    return payload


@dataclass(frozen=True)
class TemporaryStateReport:
    status: str = "not_applicable"
    page_name: str = ""
    control: str = ""
    before_value: str = ""
    current_value: str = ""


@dataclass(frozen=True)
class PreviousAssessment:
    outcome: str
    reason: str
    matches_intent: bool = True
    failure_kind: str = ""
    temporary_state: TemporaryStateReport = field(
        default_factory=TemporaryStateReport)


@dataclass(frozen=True)
class PreviousToolReview:
    decision: str
    reason: str
    correction: str


@dataclass(frozen=True)
class AutonomousDecision:
    action: str
    target: str
    point_1000: Optional[List[float]]
    direction: str
    reason: str
    expected_result: str
    safety: str
    tool_name: str = ""
    tool_arguments: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SurfaceRegistration:
    identity: str = "uncertain"
    matched_page_name: str = ""
    surface_kind: str = "other"
    regions: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ExplorationTask:
    task_type: str = "explore_entry"
    task_id: str = ""
    entry_id: str = ""
    page_name: str = ""
    region_name: str = ""
    target: str = ""
    goal: str = "explore_function"
    phase: str = ""
    reason: str = ""
    route_hint: List[Dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class TaskProgress:
    status: str = "working"
    summary: str = ""


@dataclass(frozen=True)
class PageUpdate:
    page_name: str
    regions: List[Any] = field(default_factory=list)
    new_entries: List[Any] = field(default_factory=list)


@dataclass(frozen=True)
class EntryReview:
    independent_entries: List[Dict[str, str]] = field(default_factory=list)
    missed_entries: List[Dict[str, str]] = field(default_factory=list)
    deferred_entries: List[Dict[str, str]] = field(default_factory=list)
    deferred_regions: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class LoopAssessment:
    status: str = "progress"
    summary: str = ""


@dataclass(frozen=True)
class AutonomousTurn:
    screen_name: str
    screen_summary: str
    previous: PreviousAssessment
    decision: AutonomousDecision
    registration: SurfaceRegistration = field(default_factory=SurfaceRegistration)
    task_progress: TaskProgress = field(default_factory=TaskProgress)
    loop_assessment: LoopAssessment = field(default_factory=LoopAssessment)
    previous_tool_review: Optional[PreviousToolReview] = None
    page_update: Optional[PageUpdate] = None
    entry_review: Optional[EntryReview] = None


@dataclass(frozen=True)
class ObservedScene:
    state_id: str
    screenshot: bytes
    page_name: str
    summary: str
    is_new: bool


@dataclass
class PendingAction:
    source: ObservedScene
    event_index: int
    primitive: Dict[str, Any]
    target: str
    reason: str
    expected_result: str
    history_index: int
    before_path: str
    evidence: Dict[str, Any]
    entry_action_id: str = ""
    before_frame_id: str = ""
    validated_action: Any = None
    assessment: Optional[PreviousAssessment] = None


def _reviewed_pending_target(pending: PendingAction) -> str:
    review = pending.evidence.get("click_review")
    if not isinstance(review, dict):
        return ""
    if (str(review.get("decision") or "").casefold() != "approve"
            or review.get("point_matches_target") is not True
            or review.get("target_matches_request") is not True
            or str(review.get("risk") or "").casefold() != "safe"):
        return ""
    return str(review.get("observed_target") or "").strip()[:160]


@dataclass(frozen=True)
class PendingPageIdentity:
    status: str
    data: Dict[str, Any]
    arguments: Dict[str, Any]


def _point(value: Any) -> tuple[Optional[List[float]], str]:
    if value is None:
        return None, ""
    if not isinstance(value, list) or len(value) != 2:
        return None, "point_1000 must be [x,y] or null"
    try:
        point = [float(value[0]), float(value[1])]
    except (TypeError, ValueError):
        return None, "point_1000 values must be numbers"
    if not all(0.0 <= coordinate <= 1000.0 for coordinate in point):
        return None, "point_1000 is outside the full-screen 0..1000 range"
    return point, ""


def _optional_bbox(value: Any, field_name: str) -> tuple[Optional[List[float]], str]:
    if value is None:
        return None, ""
    if not isinstance(value, list) or len(value) != 4:
        return None, f"{field_name} must be [x1,y1,x2,y2] or null"
    try:
        bbox = [float(item) for item in value]
    except (TypeError, ValueError):
        return None, f"{field_name} values must be numbers"
    if not (0 <= bbox[0] < bbox[2] <= 1000
            and 0 <= bbox[1] < bbox[3] <= 1000):
        return None, f"{field_name} is outside the full-screen 0..1000 range"
    return bbox, ""


def _parse_page_update(value: Any) -> tuple[Optional[PageUpdate], str]:
    if value is None:
        return None, ""
    if not isinstance(value, dict):
        return None, "page_update must be an object or null"
    unknown = sorted(set(value) - {"page_name", "regions"})
    if unknown:
        return None, f"page_update has unsupported fields: {unknown}"
    page_name_value = value.get("page_name")
    if not isinstance(page_name_value, str) or not page_name_value.strip():
        return None, "page_update.page_name must be a non-empty string"
    page_name = page_name_value.strip()
    raw_regions = value.get("regions", [])
    if not isinstance(raw_regions, list):
        return None, "page_update.regions must be an array"
    parsed_regions: List[Any] = []
    raw_entries: List[Any] = []
    for region_index, raw_region in enumerate(raw_regions):
        if not isinstance(raw_region, dict):
            parsed_regions.append(deepcopy(raw_region))
            continue
        region = deepcopy(raw_region)
        entries = region.pop("entries", [])
        if not isinstance(entries, list):
            return None, (
                f"page_update.regions[{region_index}].entries must be an array")
        region_name = region.get("name")
        for entry_index, raw_entry in enumerate(entries):
            if isinstance(raw_entry, dict):
                if "region_name" in raw_entry:
                    return None, (
                        "page_update Region entries inherit their owner and must "
                        f"not repeat region_name at regions[{region_index}]."
                        f"entries[{entry_index}]")
                entry = deepcopy(raw_entry)
                entry["region_name"] = region_name
                raw_entries.append(entry)
            else:
                raw_entries.append(deepcopy(raw_entry))
        parsed_regions.append(region)
    return PageUpdate(
        page_name=page_name[:160],
        regions=parsed_regions,
        new_entries=raw_entries,
    ), ""


def _parse_entry_review(value: Any) -> tuple[Optional[EntryReview], str]:
    if value is None:
        return None, ""
    if not isinstance(value, dict):
        return None, "entry_review must be an object or null"
    fields = ("independent_entries", "missed_entries", "deferred_entries")
    unknown = sorted(set(value) - {*fields, "deferred_regions"})
    if unknown:
        return None, f"entry_review has unsupported fields: {unknown}"
    parsed: Dict[str, List[Dict[str, str]]] = {}
    for field_name in fields:
        raw_entries = value.get(field_name)
        if not isinstance(raw_entries, list):
            return None, f"entry_review.{field_name} must be an array"
        entries: List[Dict[str, str]] = []
        for index, raw in enumerate(raw_entries):
            if not isinstance(raw, dict):
                return None, (
                    f"entry_review.{field_name}[{index}] must be an object")
            unknown_item = sorted(set(raw) - {"region_name", "target"})
            if unknown_item:
                return None, (
                    f"entry_review.{field_name}[{index}] has unsupported "
                    f"fields: {unknown_item}")
            region_name = str(raw.get("region_name") or "").strip()
            target = str(raw.get("target") or "").strip()
            if not region_name or not target:
                return None, (
                    "entry_review entries require non-empty region_name and "
                    "target")
            entries.append({
                "region_name": region_name[:160],
                "target": target[:160],
            })
        parsed[field_name] = entries
    raw_deferred_regions = value.get("deferred_regions")
    if not isinstance(raw_deferred_regions, list):
        return None, "entry_review.deferred_regions must be an array"
    deferred_regions: List[str] = []
    for index, raw in enumerate(raw_deferred_regions):
        if not isinstance(raw, str) or not raw.strip():
            return None, (
                f"entry_review.deferred_regions[{index}] must be a non-empty string")
        deferred_regions.append(raw.strip()[:160])
    return EntryReview(
        independent_entries=parsed["independent_entries"],
        missed_entries=parsed["missed_entries"],
        deferred_entries=parsed["deferred_entries"],
        deferred_regions=deferred_regions,
    ), ""


def parse_turn(
    payload: Any,
    *,
    has_previous: bool,
    requires_tool_review: bool = False,
    requires_entry_review: bool = False,
    available_tools: Optional[Sequence[str]] = None,
) -> tuple[
        Optional[AutonomousTurn], str]:
    if not isinstance(payload, dict):
        return None, "response must be a JSON object"
    screen = payload.get("screen")
    previous = payload.get("previous_action")
    previous_tool_review = payload.get("previous_tool_review")
    page_update_value = payload.get("page_update")
    entry_review_value = payload.get("entry_review")
    action = payload.get("action")
    if not isinstance(screen, dict):
        return None, "screen must be an object"
    response_reason = str(payload.get("reason") or "").strip()
    if not response_reason:
        return None, (
            "reason is required and must explain the current Page judgment, "
            "stage conclusion, and chosen tool or lack of action"
        )
    if has_previous and not isinstance(previous, dict):
        return None, "a pending GUI action requires previous_action"
    if not isinstance(previous, dict):
        previous = {
            "outcome": "not_applicable",
            "reason": "",
            "matches_intent": True,
        }
    if "action" not in payload:
        return None, "action must be present (object or null)"
    if action is not None and not isinstance(action, dict):
        return None, "action must be an object or null"
    page_update, page_update_error = _parse_page_update(page_update_value)
    if page_update_error:
        return None, page_update_error
    entry_review, entry_review_error = _parse_entry_review(entry_review_value)
    if entry_review_error:
        return None, entry_review_error
    if requires_entry_review and entry_review is None:
        return None, "pending entry candidates require entry_review"
    if requires_entry_review and page_update is not None:
        return None, "page_update is not valid during entry review"
    if requires_entry_review and action is not None:
        return None, "action must be null during entry review"
    if not requires_entry_review and entry_review is not None:
        return None, "entry_review is only valid while candidate review is pending"
    if previous_tool_review is not None and not isinstance(
            previous_tool_review, dict):
        return None, "previous_tool_review must be an object"
    if requires_tool_review and not isinstance(previous_tool_review, dict):
        return None, "pending analysis proposal requires previous_tool_review"

    screen_name = str(screen.get("name") or "").strip()
    if not screen_name:
        return None, "screen name is required"
    identity = str(screen.get("identity") or "").strip().lower()
    if identity not in {"new", "known", "uncertain"}:
        return None, "invalid screen identity"
    matched_page_name = str(
        screen.get("matched_page_name") or (
            screen_name if identity == "known" else "")
    ).strip()
    surface_kind = str(screen.get("surface_kind") or "").strip().lower()
    if surface_kind not in {"page", "dialog", "menu", "drawer", "other"}:
        surface_kind = "other"
    regions: List[Dict[str, Any]] = []

    outcome = str(previous.get("outcome") or "").strip()
    if outcome not in VALID_OUTCOMES:
        return None, "invalid previous_action outcome"
    if has_previous and outcome == "not_applicable":
        # Preserve the executed action and continue with an unresolved result.
        # Whether the visual outcome matched the intent belongs to the VLM; an
        # omitted assessment must not invalidate the whole turn.
        outcome = "uncertain"
    if not has_previous and outcome != "not_applicable":
        outcome = "not_applicable"
    raw_matches_intent = previous.get("matches_intent", True)
    if not isinstance(raw_matches_intent, bool):
        return None, "previous_action.matches_intent must be a boolean"
    matches_intent = bool(raw_matches_intent) if has_previous else True
    previous_reason = str(previous.get("reason") or "").strip()
    if has_previous and not previous_reason:
        return None, (
            "previous_action.reason is required and must explain the result "
            "from the attached before/after screenshots"
        )
    raw_failure_kind = previous.get("failure_kind")
    failure_kind = (
        str(raw_failure_kind or "").strip().casefold()
        if raw_failure_kind is not None else ""
    )
    if failure_kind not in {
        "", "temporarily_unavailable", "not_interactive",
    }:
        return None, "invalid previous_action.failure_kind"
    temporary_state = previous.get("temporary_state") or {}
    if not isinstance(temporary_state, dict):
        temporary_state = {}
    temporary_status = str(
        temporary_state.get("status") or "not_applicable").strip().casefold()
    if temporary_status not in VALID_TEMPORARY_STATE_STATUSES:
        temporary_status = "uncertain"
    temporary_page = str(
        temporary_state.get("page_name") or "").strip()
    temporary_control = str(
        temporary_state.get("control") or "").strip()
    temporary_before = str(
        temporary_state.get("before_value") or "").strip()
    temporary_value = str(
        temporary_state.get("current_value") or "").strip()
    if temporary_status in {"restored", "still_changed"} and (
            not temporary_page or not temporary_control):
        return None, (
            "restored/still_changed temporary_state requires page_name and control"
        )
    if not has_previous:
        temporary_status = "not_applicable"
        temporary_page = ""
        temporary_control = ""
        temporary_before = ""
        temporary_value = ""

    action_name = "NONE"
    target = ""
    point: Optional[List[float]] = None
    direction = ""
    safety = "safe"
    expected = ""
    tool_name = ""
    tool_arguments: Dict[str, Any] = {}
    if isinstance(action, dict):
        action_name = "CALL_TOOL"
        tool_name = str(action.get("tool_name") or "").strip()
        raw_tool_arguments = action.get("tool_arguments")
        if not isinstance(raw_tool_arguments, dict):
            return None, "action.tool_arguments must be an object"
        tool_arguments = dict(raw_tool_arguments)
        target = str(
            tool_arguments.get("target")
            or tool_arguments.get("container_hint")
            or tool_arguments.get("region_name")
            or tool_arguments.get("operation")
            or tool_arguments.get("target_page")
            or tool_arguments.get("proposed_new_name")
            or tool_arguments.get("subject")
            or ("exploration" if tool_name == "finish_exploration" else "")
        ).strip()
        point, point_error = _point(tool_arguments.get("point_1000"))
        if point_error:
            return None, point_error
        direction = str(
            tool_arguments.get("direction") or "").strip().lower()
        allowed_tools = set(
            TOOL_NAMES if available_tools is None else available_tools)
        if tool_name not in allowed_tools:
            return None, "CALL_TOOL requires a tool exposed in the current turn"
    if action_name == "CALL_TOOL" and tool_name == "page_identity":
        suspected = tool_arguments.get("suspected_pages")
        proposed_name = tool_arguments.get("proposed_new_name")
        if not isinstance(suspected, list) or not all(
                isinstance(item, str) for item in suspected):
            return None, "page_identity requires suspected_pages"
        if not isinstance(proposed_name, str):
            return None, "page_identity requires proposed_new_name"
    review = None
    if isinstance(previous_tool_review, dict):
        review_decision = str(
            previous_tool_review.get("decision") or ""
        ).strip().casefold()
        if review_decision not in {"accept", "reject", "uncertain"}:
            return None, "invalid previous_tool_review decision"
        review_reason = str(
            previous_tool_review.get("reason") or ""
        ).strip()
        if not review_reason:
            return None, (
                "previous_tool_review.reason is required and must explain "
                "the review decision"
            )
        review_correction = str(
            previous_tool_review.get("correction") or ""
        ).strip()
        review = PreviousToolReview(
            review_decision,
            review_reason[:500],
            review_correction[:500],
        )

    return AutonomousTurn(
        screen_name=screen_name[:160],
        screen_summary=str(screen.get("summary") or screen_name).strip()[:500],
        previous=PreviousAssessment(
            outcome=outcome,
            reason=str(
                previous_reason
                or outcome
            ).strip()[:500],
            matches_intent=matches_intent,
            failure_kind=failure_kind,
            temporary_state=TemporaryStateReport(
                status=temporary_status,
                page_name=temporary_page[:160],
                control=temporary_control[:160],
                before_value=temporary_before[:200],
                current_value=temporary_value[:200],
            ),
        ),
        decision=AutonomousDecision(
            action=action_name,
            target=target[:160],
            point_1000=point,
            direction=direction,
            reason=response_reason[:500],
            expected_result=expected[:500],
            safety=safety,
            tool_name=tool_name,
            tool_arguments=dict(tool_arguments),
        ),
        registration=SurfaceRegistration(
            identity=identity,
            matched_page_name=matched_page_name[:160],
            surface_kind=surface_kind,
            regions=regions,
        ),
        previous_tool_review=review,
        page_update=page_update,
        entry_review=entry_review,
    ), ""


def _history_summary(
    history: Sequence[Dict[str, Any]],
    *,
    current_task_id: str = "",
) -> Dict[str, Any]:
    def page_update_feedback(record: Dict[str, Any]) -> str:
        page_name = str(record.get("screen") or "current page").strip()
        problems: List[str] = []
        for item in list(record.get("rejected_items") or [])[:6]:
            if not isinstance(item, dict):
                continue
            subject = str(
                item.get("target")
                or item.get("region_name")
                or item.get("field")
                or item.get("kind")
                or "page information"
            ).strip()
            reason = str(
                item.get("reason")
                or "the framework could not safely place this information in the current page ledger"
            ).strip()
            problems.append(f"{subject}: {reason}")
        if not problems:
            problems.append(
                "the framework could not safely place the submitted information "
                "in the current page ledger"
            )
        return (
            f"The following information was not written to page {page_name}: "
            f"{' | '.join(problems)}. Correct only these items; already accepted "
            "page facts are available in the latest page ledger."
        )[:1000]

    def entry_review_feedback(record: Dict[str, Any]) -> str:
        def pairs(field_name: str) -> str:
            rendered = []
            for item in record.get(field_name) or []:
                if not isinstance(item, dict):
                    continue
                region_name = str(item.get("region_name") or "").strip()
                target = str(item.get("target") or "").strip()
                if region_name and target:
                    rendered.append(f"{region_name} / {target}")
            return "；".join(rendered) if rendered else "无"

        deferred_regions = [
            str(name).strip() for name in record.get("deferred_regions") or []
            if str(name).strip()
        ]
        reason_consistent = record.get("reason_consistent")
        consistency = (
            "一致" if reason_consistent is True
            else "不一致" if reason_consistent is False
            else "未说明"
        )
        reviewer_reason = str(
            record.get("reviewer_reason") or "未提供理由"
        ).strip()
        return "\n".join([
            "Entry Reviewer 的完整结构化裁决与原始理由如下；请结合当前截图和最新账本继续判断：",
            f"- 保留为独立入口：{pairs('kept')}",
            f"- 补充的漏报入口：{pairs('added')}",
            f"- 丢弃：{pairs('dropped')}",
            f"- 延后：{pairs('deferred')}",
            "- 延后的 Region："
            + ("；".join(deferred_regions) if deferred_regions else "无"),
            f"- Reviewer 对主 Agent 理由的一致性判断：{consistency}",
            f"- Reviewer 原始理由：{reviewer_reason}",
        ])

    def compact(record: Dict[str, Any]) -> Dict[str, Any]:
        if (
            record.get("kind") == "entry_review_result"
            and record.get("status") == "accepted"
        ):
            return {"entry_review_feedback": entry_review_feedback(record)}
        if (
            record.get("kind") == "tool"
            and record.get("tool_name") == "review_entry_record"
            and isinstance(record.get("tool_result"), dict)
            and isinstance(record["tool_result"].get("data"), dict)
            and record["tool_result"]["data"].get("feedback")
        ):
            return {
                "entry_review_feedback": str(
                    record["tool_result"]["data"]["feedback"])
            }
        if (
            record.get("kind") == "page_update_result"
            and record.get("rejected_items")
        ):
            return {"feedback": page_update_feedback(record)}
        view = {
            key: record.get(key) for key in (
                "kind", "screen", "action", "target", "outcome", "status",
                "landed_screen", "accepted_regions", "created_entries",
                "matched_entries", "rejected_items", "remaining", "feedback",
            ) if record.get(key) not in (None, "", [], {})
        }
        if record.get("tool_name"):
            view["tool"] = record["tool_name"]
        tool_result = record.get("tool_result")
        if isinstance(tool_result, dict):
            data = tool_result.get("data")
            if isinstance(data, dict) and data.get("feedback"):
                return {"feedback": str(data["feedback"])[:1000]}
            else:
                result_view: Dict[str, Any] = {
                    "status": tool_result.get("status"),
                }
                if isinstance(data, dict):
                    kept = {
                        key: data.get(key) for key in (
                            "from", "to", "steps", "reported_current_page",
                            "framework_current_page", "reason",
                        ) if data.get(key) not in (None, "", [], {})
                    }
                    if kept:
                        result_view["data"] = kept
                view["result"] = result_view
        rejection = record.get("rejection")
        if isinstance(rejection, dict):
            rejection_text = str(
                rejection.get("feedback")
                or rejection.get("message")
                or rejection.get("reason")
                or "The requested operation was not executed."
            )[:1000]
            if not rejection.get("feedback"):
                if rejection.get("correction"):
                    rejection_text += (
                        f" Correction: {str(rejection['correction'])[:500]}"
                    )
                elif rejection.get("retry_after"):
                    rejection_text += (
                        f" Retry only after: "
                        f"{str(rejection['retry_after'])[:300]}"
                    )
            subject = str(
                record.get("target") or record.get("screen") or ""
            ).strip()
            if subject and subject.casefold() not in rejection_text.casefold():
                rejection_text = f"{subject}: {rejection_text}"
            rejected_view: Dict[str, Any] = {
                "feedback": rejection_text[:1000],
            }
            for key in ("remaining", "rejected_items"):
                if record.get(key) not in (None, "", [], {}):
                    rejected_view[key] = record[key]
            return rejected_view
        elif record.get("detail"):
            view["detail"] = str(record.get("detail"))[:300]
        return view

    scoped_history = list(history)
    task_id = str(current_task_id or "").strip()
    if task_id:
        scoped_history = [
            record for record in scoped_history
            if str(record.get("exploration_task_id") or "").strip()
            == task_id
        ]

    # Once a later pointer action passed review and was dispatched, an older
    # click-review rejection in the same task is settled. Keep it in the trace
    # for audit, but do not present it as a correction for the newer action.
    last_pointer_action = -1
    for index, record in enumerate(scoped_history):
        if (
            record.get("kind") == "action"
            and str(record.get("action") or "").upper()
            in {"CLICK", "DOUBLE_TAP", "LONG_PRESS"}
            and str(record.get("outcome") or "").strip()
            not in {"", "not_executed"}
        ):
            last_pointer_action = index

    useful = [
        record for index, record in enumerate(scoped_history)
        if record.get("kind") not in {
            "observation", "observation_unregistered", "stage_transition",
        }
        and not (
            record.get("kind") == "click_review"
            and index < last_pointer_action
        )
        and not (
            record.get("kind") == "action"
            and record.get("outcome") == "awaiting_observation"
        )
        and not (
            record.get("kind") == "page_update_result"
            and not record.get("rejected_items")
            and not record.get("feedback")
        )
    ]
    recent = list(useful[-5:])
    active_rejection: Optional[Dict[str, Any]] = None
    for record in reversed(recent):
        if record.get("rejected_items"):
            active_rejection = record
            break
    if active_rejection is None:
        for record in reversed(recent):
            if record.get("rejection"):
                active_rejection = record
                break
    if active_rejection is not None:
        recent.remove(active_rejection)
    summary: Dict[str, Any] = {
        "recent_results": [compact(record) for record in recent],
    }
    if active_rejection is not None:
        summary["active_rejection"] = compact(active_rejection)
    recent_tools = [
        record for record in list(history)[-8:]
        if record.get("kind") == "tool"
    ]
    if recent_tools:
        latest = recent_tools[-1]
        signature = (
            latest.get("tool_name"),
            latest.get("outcome"),
            json.dumps(latest.get("tool_result") or {}, sort_keys=True),
        )
        repeated = 0
        for record in reversed(recent_tools):
            candidate = (
                record.get("tool_name"),
                record.get("outcome"),
                json.dumps(record.get("tool_result") or {}, sort_keys=True),
            )
            if candidate != signature:
                break
            repeated += 1
        if repeated >= 2:
            summary["repeat_warning"] = (
                f"刚才的 {latest.get('tool_name') or '工具'} 连续得到相同结果；"
                "不要原样重试。"
            )
    return summary


def _history_memory_text(records: Sequence[Dict[str, Any]]) -> str:
    """Render compact model-facing memory without ledger-shaped JSON."""
    lines: List[str] = []
    for record in list(records)[-4:]:
        entry_review_feedback = str(
            record.get("entry_review_feedback") or ""
        ).strip()
        if entry_review_feedback:
            lines.append(entry_review_feedback)
            continue
        feedback = str(record.get("feedback") or "").strip()
        if feedback:
            lines.append(f"- {feedback[:260]}")
            continue
        subject = str(
            record.get("target")
            or record.get("action")
            or record.get("tool")
            or record.get("screen")
            or record.get("kind")
            or "上一事项"
        ).strip()
        outcome = str(
            record.get("outcome") or record.get("status") or ""
        ).strip()
        detail = str(record.get("detail") or "").strip()
        landed = str(record.get("landed_screen") or "").strip()
        parts = [subject]
        if outcome:
            parts.append(outcome)
        if landed:
            parts.append(f"到达 {landed}")
        if detail:
            parts.append(detail[:160])
        lines.append("- " + "：".join(parts))
    return "\n".join(lines) if lines else "- 暂无与当前任务相关的新结果。"


def _rejection_memory_text(record: Dict[str, Any]) -> str:
    feedback = str(record.get("feedback") or "").strip()
    lines = [feedback[:500] if feedback else "当前请求未被执行，请按反馈修正。"]
    remaining = [
        str(item).strip() for item in record.get("remaining") or []
        if str(item).strip()
    ][:4]
    if remaining:
        lines.append("仍缺：" + "；".join(remaining))
    return "\n".join(lines)


def _rejection_feedback(
    reason_code: str,
    reason: str,
    *,
    suggested_next_tool: str = "",
    retry_after: str = "",
    correction: str = "",
) -> Dict[str, str]:
    """Return only the factual rejection needed for the next correction."""
    message = str(
        reason or "The requested operation was not executed.")[:500]
    feedback = message
    if correction:
        feedback += f" Correction: {str(correction)[:500]}"
    elif retry_after:
        feedback += f" Retry only after: {str(retry_after)[:300]}"
    if suggested_next_tool:
        feedback += f" Suggested tool: {str(suggested_next_tool)[:120]}"
    return {
        "status": "rejected",
        "code": str(reason_code or "framework_rejected")[:120],
        "message": message,
        "feedback": feedback[:1000],
    }


def _stage_incomplete_no_action_detail(
    host: "AutonomousTraversalRuntime",
    *,
    stage_name: str,
    current_page: str,
) -> str:
    task = host.exploration_task
    if (
        stage_name in {"route_to_source", "route_to_page"}
        and task is not None
        and task.route_hint
    ):
        first_step = task.route_hint[0]
        route_from = str(first_step.get("from") or current_page).strip()
        route_via = str(first_step.get("via") or "visible route control").strip()
        route_to = str(first_step.get("to") or task.page_name).strip()
        return (
            f"{stage_name} stalled: current Page '{current_page}', target Page "
            f"'{task.page_name}', first known step '{route_from}' --"
            f"{route_via}--> '{route_to}'; no action was requested. If this "
            "step is visible, execute it; otherwise locate it from the current "
            "screenshot or use report_record_error if the route fact is wrong."
        )
    return (
        f"{stage_name} did not advance: no GUI action or new stable Page, "
        "Region, Entry, settlement, or restore fact was accepted."
    )


def _invalid_turn_correction(
    *, model_error: str,
) -> str:
    return (
        "Return one valid turn using a declared tool and its argument schema, "
        "or action=null when only reporting a page_update or observation. "
        "If the previous call was rejected, use its factual reason and retry "
        "condition instead of repeating the same request."
    )


def _tool_prompt_view(
    tool_catalog: Sequence[Dict[str, Any]],
    *,
    include_input_schemas: bool,
) -> List[Dict[str, Any]]:
    """Keep execution metadata out of the model-facing tool explanation."""
    keys = ["name", "description"]
    if include_input_schemas:
        keys.insert(2, "input_schema")
    return [{key: item[key] for key in keys if key in item}
            for item in tool_catalog]


def _requires_entry_review(
    exploration_map: Optional[Dict[str, Any]],
) -> bool:
    task = (
        (exploration_map or {}).get("task")
        or (exploration_map or {}).get("exploration_task")
        or {}
    )
    return str(task.get("phase") or "").strip() == "review_entries"


def build_prompt(
    history: Sequence[Dict[str, Any]],
    *,
    app_name: str,
    platform: str,
    actions_used: int = 0,
    max_actions: int = 0,
    correction: str = "",
    exploration_map: Optional[Dict[str, Any]] = None,
    image_labels: Sequence[str] = (),
    continuation: bool = False,
    pending_identity: Optional[Dict[str, Any]] = None,
    tool_catalog: Optional[Sequence[Dict[str, Any]]] = None,
    include_tool_input_schemas: bool = True,
) -> str:
    task = (
        (exploration_map or {}).get("task")
        or (exploration_map or {}).get("exploration_task")
        or {}
    )
    task_type = str(
        task.get("type") or task.get("task_type") or "survey_page")
    phase = str(task.get("phase") or "")
    task_instructions = protocol_prompt_for(
        task_type,
        "review_identity" if pending_identity else phase,
        has_pending_action=bool(
            (exploration_map or {}).get("pending_action")),
    )
    instructions = (
        "继续遵守本会话首轮的自主探索、事实归属和安全协议。先读取本轮任务、事实记录与图片顺序，"
        "不要依赖猜测补写页面身份或动作结果。\n" + task_instructions
        if continuation else AUTONOMOUS_PROMPT + task_instructions
    )
    current_task_id = str(task.get("task_id") or "").strip()
    history_view = _history_summary(
        history, current_task_id=current_task_id)
    active_rejection = history_view.pop("active_rejection", None)
    model_map = deepcopy(exploration_map or {})
    model_task = model_map.get("task")
    page_history = ""
    if isinstance(model_task, dict):
        page_history = str(model_task.pop("page_history", "") or "").strip()
        for redundant_key in (
                "type", "phase", "resume_phase", "task_id"):
            model_task.pop(redundant_key, None)
    prompt = (
        instructions
        + f"\n当前应用：{app_name or 'unknown'}\n运行平台：{platform or 'unknown'}"
        + "\n\n自然语言全局地图（页面和页面联系，不含内部 ID）：\n"
        + json.dumps(model_map, ensure_ascii=False)
        + "\n\n当前任务的简短执行记忆：\n"
        + _history_memory_text(history_view.get("recent_results") or [])
        + "\n\n本轮动态可用工具目录：\n"
        + json.dumps(
            _tool_prompt_view(
                list(tool_catalog) if tool_catalog is not None
                else available_tool_catalog(pending_identity=False),
                include_input_schemas=include_tool_input_schemas,
            ),
            ensure_ascii=False,
        )
    )
    if page_history:
        prompt += "\n\n当前 Page 的既有探索：\n" + page_history
    if active_rejection:
        prompt += (
            "\n\n本轮必须先处理的最新拒绝（对应操作未执行或事实未写账；"
            "不要原样重交）：\n"
            + _rejection_memory_text(active_rejection)
        )
    if image_labels:
        prompt += "\n\n本轮所附图片按顺序为：\n" + json.dumps(
            list(image_labels), ensure_ascii=False)
    if correction:
        prompt += f"\n\n上一次回复无法执行：{correction}\n请根据同一截图重新判断。"
    if pending_identity:
        prompt += (
            "\n\n待复核 Page Identity（尚未登记）：\n"
            + json.dumps(pending_identity, ensure_ascii=False)
            + "\n本轮用 previous_tool_review.decision 接受、拒绝或保留不确定；"
              "框架先处理复核，再执行本轮工具。"
        )
    return prompt


class CodexAutonomousAgent:
    """Call one Codex multimodal model for observation and action together."""

    def __init__(self, model: str, output_root: str, *, timeout: int = 300):
        self.model = str(model or "").strip()
        self.output_root = os.path.abspath(output_root)
        self.timeout = int(timeout)
        self.debug_path = os.path.join(
            self.output_root, "_autonomous_debug.jsonl")
        self.temp_root = os.path.join(self.output_root, "_autonomous_tmp")
        self.backend_runs: List[Dict[str, Any]] = []
        self.thread_id = ""
        self.last_error = ""
        self._response_schema = deepcopy(RESPONSE_SCHEMA)

    @staticmethod
    def _command() -> List[str]:
        executable = shutil.which("codex")
        if not executable:
            raise RuntimeError("codex CLI was not found")
        if os.name == "nt" and executable.lower().endswith((".cmd", ".ps1")):
            node = shutil.which("node")
            script = Path(executable).parent / "node_modules" / \
                "@openai" / "codex" / "bin" / "codex.js"
            if not node or not script.is_file():
                raise RuntimeError("codex CLI Node.js entry point was not found")
            return [node, str(script)]
        return [executable]

    def _record_debug(self, payload: Dict[str, Any]) -> None:
        os.makedirs(self.output_root, exist_ok=True)
        with open(self.debug_path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _invoke(
        self,
        prompt: str,
        screenshots: Sequence[bytes],
    ) -> tuple[Any, str, Dict[str, Any]]:
        if not self.model:
            raise RuntimeError("autonomous model is empty")
        os.makedirs(self.temp_root, exist_ok=True)
        with tempfile.TemporaryDirectory(
                prefix="codex_autonomous_", dir=self.temp_root) as temporary:
            image_paths = []
            for index, screenshot in enumerate(screenshots, 1):
                path = os.path.join(temporary, f"image_{index}.png")
                with open(path, "wb") as stream:
                    stream.write(screenshot)
                image_paths.append(path)
            schema_path = os.path.join(temporary, "response.schema.json")
            output_path = os.path.join(temporary, "response.json")
            with open(schema_path, "w", encoding="utf-8") as stream:
                json.dump(self._response_schema, stream, ensure_ascii=False)
            if self.thread_id:
                command = self._command() + [
                    "exec", "resume", "--all", "-m", self.model,
                    "--skip-git-repo-check", "--json",
                    "--output-schema", schema_path,
                ]
                for image_path in image_paths:
                    command.extend(["-i", image_path])
                command.extend([
                    "-o", output_path, self.thread_id, prompt,
                ])
            else:
                command = self._command() + [
                    "exec", "-m", self.model,
                    "--sandbox", "read-only",
                    "--skip-git-repo-check", "--json",
                    "--output-schema", schema_path,
                    "-i", *image_paths,
                    "-o", output_path,
                    prompt,
                ]
            completed = subprocess.run(
                command,
                cwd=temporary,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
            )
            thread_id = self.thread_id
            for line in str(completed.stdout or "").splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "thread.started":
                    thread_id = str(event.get("thread_id") or "")
                    break
            backend = {
                "backend": "codex_cli",
                "requested_model": self.model,
                "thread_id": thread_id,
                "resumed": bool(self.thread_id),
                "returncode": completed.returncode,
            }
            if completed.returncode != 0:
                detail = str(completed.stderr or completed.stdout or "").strip()
                raise RuntimeError(
                    f"codex CLI exited {completed.returncode}: {detail[:500]}")
            try:
                raw = Path(output_path).read_text(encoding="utf-8")
                payload = json.loads(raw)
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    f"codex CLI did not write valid final JSON: {exc}") from exc
            if thread_id:
                self.thread_id = thread_id
        return payload, raw, backend

    def invoke_specialist(
        self,
        *,
        tool_name: str,
        prompt: str,
        screenshots: Sequence[bytes],
        response_schema: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Run one stateless specialist call without altering the main thread."""
        if not self.model:
            raise RuntimeError("autonomous model is empty")
        os.makedirs(self.temp_root, exist_ok=True)
        with tempfile.TemporaryDirectory(
                prefix=f"codex_{tool_name}_", dir=self.temp_root) as temporary:
            image_paths: List[str] = []
            for index, screenshot in enumerate(screenshots, 1):
                path = os.path.join(temporary, f"image_{index}.png")
                with open(path, "wb") as stream:
                    stream.write(screenshot)
                image_paths.append(path)
            schema_path = os.path.join(temporary, "response.schema.json")
            output_path = os.path.join(temporary, "response.json")
            with open(schema_path, "w", encoding="utf-8") as stream:
                json.dump(response_schema, stream, ensure_ascii=False)
            command = self._command() + [
                "exec", "-m", self.model,
                "--sandbox", "read-only",
                "--skip-git-repo-check", "--json",
                "--output-schema", schema_path,
            ]
            for image_path in image_paths:
                command.extend(["-i", image_path])
            command.extend(["-o", output_path, prompt])
            completed = subprocess.run(
                command,
                cwd=temporary,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
            )
            thread_id = ""
            for line in str(completed.stdout or "").splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "thread.started":
                    thread_id = str(event.get("thread_id") or "")
                    break
            backend = {
                "backend": "codex_cli",
                "role": f"autonomous_{tool_name}_specialist",
                "requested_model": self.model,
                "thread_id": thread_id,
                "resumed": False,
                "returncode": completed.returncode,
            }
            self.backend_runs.append(dict(backend))
            if completed.returncode != 0:
                detail = str(completed.stderr or completed.stdout or "").strip()
                raise RuntimeError(
                    f"codex CLI exited {completed.returncode}: {detail[:500]}")
            try:
                raw = Path(output_path).read_text(encoding="utf-8")
                payload = json.loads(raw)
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    f"codex CLI did not write valid final JSON: {exc}") from exc
            self._record_debug({
                "role": f"autonomous_{tool_name}_specialist",
                "prompt": prompt,
                "backend": backend,
                "raw_response": raw,
                "error": "",
            })
            return _require_model_reason(
                payload, role=f"autonomous_{tool_name}_specialist")

    def resolve_page_identity(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Adapt the Page Identity request to a stateless model call."""
        current = request.get("current_screenshot")
        if not isinstance(current, (bytes, bytearray)) or not current:
            raise RuntimeError("page_identity current screenshot is unavailable")
        screenshots: List[bytes] = [bytes(current)]
        image_labels = ["图1：当前最新完整截图"]
        candidates: List[Dict[str, Any]] = []
        for candidate in request.get("registered_pages") or []:
            if not isinstance(candidate, dict):
                continue
            representative = candidate.get("representative_screenshot")
            summary = {
                key: value for key, value in candidate.items()
                if key != "representative_screenshot"
            }
            if isinstance(representative, (bytes, bytearray)) and representative:
                screenshots.append(bytes(representative))
                image_labels.append(
                    f"图{len(screenshots)}：候选页面“{summary.get('page_name', '')}”代表截图")
                summary["image_number"] = len(screenshots)
            candidates.append(summary)
        prompt = (
            str(request.get("specialist_prompt") or "")
            + "\n\n图片顺序：\n"
            + json.dumps(image_labels, ensure_ascii=False)
            + "\n\n本次身份问题：\n"
            + json.dumps({
                "suspected_pages": request.get("suspected_pages") or [],
                "proposed_new_name": request.get("proposed_new_name") or "",
                "reason": request.get("reason") or "",
                "registered_page_count": int(
                    request.get("registered_page_count") or 0),
                "arrival_context": request.get("arrival_context") or {},
                "registered_candidates": candidates,
                "previous_tool_feedback": (
                    request.get("previous_tool_feedback") or {}
                ),
            }, ensure_ascii=False)
        )
        return self.invoke_specialist(
            tool_name="page_identity",
            prompt=prompt,
            screenshots=screenshots,
            response_schema=PAGE_IDENTITY_RESPONSE_SCHEMA,
        )

    def review_click(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Independently veto a chosen pointer action without relocating it."""
        current = request.get("current_screenshot")
        point = request.get("point_1000")
        if not isinstance(current, (bytes, bytearray)) or not current:
            raise RuntimeError("click reviewer screenshot is unavailable")
        if not isinstance(point, list) or len(point) != 2:
            raise RuntimeError("click reviewer point_1000 is invalid")
        image = Image.open(io.BytesIO(current)).convert("RGB")
        width, height = image.size
        x = round(float(point[0]) * max(0, width - 1) / 1000.0)
        y = round(float(point[1]) * max(0, height - 1) / 1000.0)
        half = max(64, round(min(width, height) * 0.12))
        crop_size = half * 2
        left = max(0, x - half)
        top = max(0, y - half)
        right = min(width, x + half)
        bottom = min(height, y + half)
        zoom = Image.new("RGB", (crop_size, crop_size), (32, 32, 32))
        zoom.paste(
            image.crop((left, top, right, bottom)),
            (half - (x - left), half - (y - top)),
        )
        zoom = zoom.resize(
            (crop_size * 2, crop_size * 2), Image.Resampling.LANCZOS)
        center = crop_size
        radius = 18
        length = 8
        marker = ImageDraw.Draw(zoom)
        color = (255, 0, 255)
        width_px = 3
        for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            corner_x = center + sx * radius
            corner_y = center + sy * radius
            marker.line(
                (corner_x, corner_y,
                 corner_x - sx * length, corner_y),
                fill=color, width=width_px,
            )
            marker.line(
                (corner_x, corner_y,
                 corner_x, corner_y - sy * length),
                fill=color, width=width_px,
            )
        stream = io.BytesIO()
        zoom.save(stream, format="PNG")
        prompt = (
            CLICK_REVIEW_PROMPT
            + "\n\n本次审核：\n"
            + json.dumps({
                "target": request.get("target") or "",
                "requested_entry": request.get("requested_entry") or {},
                "tool_name": request.get("tool_name") or "click",
                "operation": request.get("operation") or "click",
                "image_order": [
                    "图1：最新完整截图，用于判断实际控件的直接视觉归属",
                    "图2：同帧局部放大图；四个洋红角标包围的精确中心像素是唯一拟点击点，中心未被标记覆盖",
                ],
            }, ensure_ascii=False)
        )
        return self.invoke_specialist(
            tool_name="click_reviewer",
            prompt=prompt,
            screenshots=[bytes(current), stream.getvalue()],
            response_schema=CLICK_REVIEW_SCHEMA,
        )

    def review_interruption(
        self, request: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Choose one bounded recovery strategy for a visible interruption."""
        current = request.get("current_screenshot")
        if not isinstance(current, (bytes, bytearray)) or not current:
            raise RuntimeError("interruption reviewer screenshot is unavailable")
        prompt = (
            INTERRUPTION_REVIEW_PROMPT
            + "\n\n本次干扰判断：\n"
            + json.dumps({
                "platform": request.get("platform") or "",
                "current_page": request.get("current_page") or "",
                "current_task": request.get("current_task") or {},
                "main_agent_observation": (
                    request.get("main_agent_observation") or {}
                ),
                "handling_round": request.get("handling_round") or 1,
                "handling_round_limit": (
                    request.get("handling_round_limit")
                    or INTERRUPTION_ROUND_LIMIT
                ),
                "image_order": ["图1：当前最新完整截图"],
            }, ensure_ascii=False)
        )
        return self.invoke_specialist(
            tool_name="interruption_handler",
            prompt=prompt,
            screenshots=[bytes(current)],
            response_schema=INTERRUPTION_REVIEW_SCHEMA,
        )

    def review_region_proposal(
        self, request: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Review one new Region partition before it changes the ledger."""
        current = request.get("current_screenshot")
        if not isinstance(current, (bytes, bytearray)) or not current:
            raise RuntimeError("region reviewer screenshot is unavailable")
        prompt = (
            REGION_REVIEW_PROMPT
            + "\n\n本次 Region 提案：\n"
            + json.dumps({
                "page_name": request.get("page_name") or "",
                "main_agent_reason": request.get("main_agent_reason") or "",
                "existing_regions": request.get("existing_regions") or [],
                "proposed_regions": request.get("proposed_regions") or [],
                "proposed_entries": request.get("proposed_entries") or [],
                "equivalence_candidates": (
                    request.get("equivalence_candidates") or []
                ),
                "review_attempt": request.get("review_attempt") or 1,
                "review_attempt_limit": (
                    request.get("review_attempt_limit")
                    or REGION_REVIEW_ATTEMPT_LIMIT
                ),
                "previous_review": request.get("previous_review") or {},
                "image_order": ["图1：当前最新完整截图"],
            }, ensure_ascii=False)
        )
        return self.invoke_specialist(
            tool_name="region_reviewer",
            prompt=prompt,
            screenshots=[bytes(current)],
            response_schema=REGION_REVIEW_SCHEMA,
        )

    def review_entry_candidates(
        self, request: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Independently filter and complete one page's proposed entries."""
        current = request.get("current_screenshot")
        if not isinstance(current, (bytes, bytearray)) or not current:
            raise RuntimeError("entry reviewer screenshot is unavailable")
        prompt = (
            ENTRY_REVIEW_SPECIALIST_PROMPT
            + "\n\n本次入口提案：\n"
            + json.dumps({
                "page_name": request.get("page_name") or "",
                "main_agent_reason": request.get("main_agent_reason") or "",
                "regions": request.get("regions") or [],
                "candidates": request.get("candidates") or [],
                "known_entries": request.get("known_entries") or [],
                "image_order": ["图1：当前最新完整截图"],
            }, ensure_ascii=False)
        )
        return self.invoke_specialist(
            tool_name="entry_reviewer",
            prompt=prompt,
            screenshots=[bytes(current)],
            response_schema=ENTRY_REVIEW_RESPONSE_SCHEMA,
        )

    def decide(
        self,
        current_screenshot: bytes,
        history: Sequence[Dict[str, Any]],
        *,
        app_name: str,
        platform: str,
        actions_used: int = 0,
        max_actions: int = 0,
        previous_screenshot: Optional[bytes] = None,
        exploration_map: Optional[Dict[str, Any]] = None,
        tool_images: Sequence[bytes] = (),
        tool_image_labels: Sequence[str] = (),
        pending_identity: Optional[Dict[str, Any]] = None,
        tool_catalog: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Optional[AutonomousTurn]:
        self.last_error = ""
        correction = ""
        requires_entry_review = _requires_entry_review(exploration_map)
        screenshots = (
            [previous_screenshot, current_screenshot]
            if previous_screenshot else [current_screenshot]
        )
        image_labels = (
            ["上一动作前完整截图", "当前最新完整截图"]
            if previous_screenshot else ["当前最新完整截图"]
        )
        screenshots.extend(tool_images)
        image_labels.extend(tool_image_labels)
        for attempt in range(2):
            prompt = build_prompt(
                history,
                app_name=app_name,
                platform=platform,
                actions_used=actions_used,
                max_actions=max_actions,
                correction=correction,
                exploration_map=exploration_map,
                image_labels=image_labels,
                continuation=bool(self.thread_id),
                pending_identity=pending_identity,
                tool_catalog=tool_catalog,
            )
            raw = ""
            backend: Dict[str, Any] = {
                "backend": "codex_cli", "requested_model": self.model,
            }
            try:
                self._response_schema = response_schema_for_tools(
                    list(tool_catalog) if tool_catalog is not None
                    else available_tool_catalog(pending_identity=False),
                    has_previous=previous_screenshot is not None,
                    requires_tool_review=bool(pending_identity),
                    requires_entry_review=requires_entry_review,
                )
                payload, raw, backend = self._invoke(prompt, screenshots)
                turn, error = parse_turn(
                    payload,
                    has_previous=previous_screenshot is not None,
                    requires_tool_review=bool(pending_identity),
                    requires_entry_review=requires_entry_review,
                    available_tools=[
                        str(item.get("name") or "")
                        for item in (tool_catalog or [])
                    ],
                )
            except Exception as exc:
                turn, error = None, str(exc)[:500]
            record = {
                "role": "autonomous_explorer",
                "attempt": attempt + 1,
                "prompt": prompt,
                "raw_response": raw,
                "backend": backend,
                "error": error,
            }
            self._record_debug(record)
            self.backend_runs.append(dict(backend))
            if turn is not None:
                return turn
            correction = error or "invalid response"
        self.last_error = correction
        return None


class QwenAutonomousAgent(CodexAutonomousAgent):
    """Use the repository's DashScope-compatible Qwen screenshot transport."""

    def __init__(
        self,
        model: str,
        output_root: str,
        transport: Any,
        *,
        timeout: int = 120,
    ):
        super().__init__(model, output_root, timeout=timeout)
        self.transport = transport
        if hasattr(self.transport, "model_version"):
            self.transport.model_version = self.model
        if (getattr(self.transport, "model_client", None) is not None
                and not str(os.environ.get("DASHSCOPE_API_KEY") or "").strip()):
            raise RuntimeError("DASHSCOPE_API_KEY is not configured")

    @staticmethod
    def _schema_instruction(schema: Dict[str, Any]) -> str:
        return (
            "\n\n只输出一个 JSON 对象，不要 Markdown、代码围栏或额外说明。"
            "所有 required 字段都必须出现；无内容时使用 schema 允许的空字符串、空数组或 null。"
            "本轮 JSON Schema：\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
        )

    def _call_qwen(
        self,
        prompt: str,
        screenshots: Sequence[bytes],
        *,
        role: str,
    ) -> tuple[Dict[str, Any], str, Dict[str, Any]]:
        response, prompt_tokens, completion_tokens, attempts = (
            self.transport.predict_mm_with_policy(
                prompt,
                list(screenshots),
                max_attempts=1,
                timeout_seconds=float(self.timeout),
            )
        )
        raw = str(response or "")
        payload = self.transport.parse_json(raw)
        backend = {
            "backend": "qwen_api",
            "role": role,
            "requested_model": self.model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "transport_attempts": attempts,
        }
        if not isinstance(payload, dict):
            raise RuntimeError("Qwen API did not return a JSON object")
        return payload, raw, backend

    def invoke_specialist(
        self,
        *,
        tool_name: str,
        prompt: str,
        screenshots: Sequence[bytes],
        response_schema: Dict[str, Any],
    ) -> Dict[str, Any]:
        role = f"autonomous_{tool_name}_specialist"
        raw = ""
        backend: Dict[str, Any] = {
            "backend": "qwen_api", "role": role,
            "requested_model": self.model,
        }
        error = ""
        try:
            payload, raw, backend = self._call_qwen(
                prompt + self._schema_instruction(response_schema),
                screenshots,
                role=role,
            )
            return _require_model_reason(payload, role=role)
        except Exception as exc:
            error = str(exc)[:500]
            raise
        finally:
            self.backend_runs.append(dict(backend))
            self._record_debug({
                "role": role,
                "prompt": prompt,
                "backend": backend,
                "raw_response": raw,
                "error": error,
            })

    def decide(
        self,
        current_screenshot: bytes,
        history: Sequence[Dict[str, Any]],
        *,
        app_name: str,
        platform: str,
        actions_used: int = 0,
        max_actions: int = 0,
        previous_screenshot: Optional[bytes] = None,
        exploration_map: Optional[Dict[str, Any]] = None,
        tool_images: Sequence[bytes] = (),
        tool_image_labels: Sequence[str] = (),
        pending_identity: Optional[Dict[str, Any]] = None,
        tool_catalog: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Optional[AutonomousTurn]:
        self.last_error = ""
        correction = ""
        requires_entry_review = _requires_entry_review(exploration_map)
        screenshots = (
            [previous_screenshot, current_screenshot]
            if previous_screenshot else [current_screenshot]
        )
        image_labels = (
            ["上一动作前完整截图", "当前最新完整截图"]
            if previous_screenshot else ["当前最新完整截图"]
        )
        screenshots.extend(tool_images)
        image_labels.extend(tool_image_labels)
        catalog = list(
            tool_catalog if tool_catalog is not None
            else available_tool_catalog(pending_identity=False)
        )
        schema = response_schema_for_tools(
            catalog,
            has_previous=previous_screenshot is not None,
            requires_tool_review=bool(pending_identity),
            requires_entry_review=requires_entry_review,
        )
        for attempt in range(2):
            prompt = build_prompt(
                history,
                app_name=app_name,
                platform=platform,
                actions_used=actions_used,
                max_actions=max_actions,
                correction=correction,
                exploration_map=exploration_map,
                image_labels=image_labels,
                continuation=False,
                pending_identity=pending_identity,
                tool_catalog=catalog,
                include_tool_input_schemas=False,
            ) + self._schema_instruction(schema)
            raw = ""
            backend: Dict[str, Any] = {
                "backend": "qwen_api",
                "role": "autonomous_explorer",
                "requested_model": self.model,
            }
            try:
                payload, raw, backend = self._call_qwen(
                    prompt, screenshots, role="autonomous_explorer")
                turn, error = parse_turn(
                    payload,
                    has_previous=previous_screenshot is not None,
                    requires_tool_review=bool(pending_identity),
                    requires_entry_review=requires_entry_review,
                    available_tools=[str(item.get("name") or "")
                                     for item in catalog],
                )
            except Exception as exc:
                turn, error = None, str(exc)[:500]
            self._record_debug({
                "role": "autonomous_explorer",
                "attempt": attempt + 1,
                "prompt": prompt,
                "raw_response": raw,
                "backend": backend,
                "error": error,
            })
            self.backend_runs.append(dict(backend))
            if turn is not None:
                return turn
            correction = error or "invalid response"
        self.last_error = correction
        return None


class AutonomousTraversalRuntime:
    """Small host that captures, executes and records the model's decisions."""

    def __init__(
        self,
        env: Any,
        decision_agent: CodexAutonomousAgent,
        app_name: str,
        output_root: str,
        *,
        max_states: int,
        max_actions: int,
        fixture_audit: Any = None,
        identity_resolver: Any = None,
        target_edge_scope: Optional[Dict[str, str]] = None,
    ) -> None:
        from gui_rewalk.src.core.graph.state_graph import StateGraph
        from ..artifacts import ArtifactWriter

        self.env = env
        self.decision_agent = decision_agent
        self.app_name = app_name
        self.output_root = os.path.abspath(output_root)
        self.max_states = int(max_states)
        self.max_actions = int(max_actions)
        self.action_count = 0
        self.fixture_audit = fixture_audit
        self.target_edge_scope = (
            {
                "source_page": str(target_edge_scope.get("source_page") or "").strip(),
                "target": str(target_edge_scope.get("target") or "").strip(),
                "expected_destination": str(
                    target_edge_scope.get("expected_destination") or ""
                ).strip(),
            }
            if target_edge_scope else None
        )
        if self.target_edge_scope and not all(self.target_edge_scope.values()):
            raise ValueError("target edge scope requires source_page and target")
        self.target_edge_excluded_ids: set[str] = set()
        self.identity_resolver = (
            identity_resolver
            if identity_resolver is not None
            else getattr(decision_agent, "resolve_page_identity", None)
        )
        self.region_reviewer = getattr(
            decision_agent, "review_region_proposal", None)
        self.entry_reviewer = getattr(
            decision_agent, "review_entry_candidates", None)
        self.click_reviewer = getattr(decision_agent, "review_click", None)
        self.interruption_reviewer = getattr(
            decision_agent, "review_interruption", None)
        self.fixture_audit_records: List[Dict[str, Any]] = []
        self.protocol_map = NaturalExplorationMap()
        self.tool_images: List[bytes] = []
        self.tool_image_labels: List[str] = []
        self.exploration_task: Optional[ExplorationTask] = None
        self.task_rejection_streak = 0
        self.run_rejection_streak = 0
        self.rejection_task_key = ""
        self.suspended_task_keys: set[str] = set()
        self.interruption_task_key = ""
        self.interruption_rounds = 0
        self.resume_history: List[Dict[str, Any]] = []
        self.pending_connection: Optional[Dict[str, str]] = None
        self.pending_page_identity: Optional[PendingPageIdentity] = None
        self.identity_feedback: Optional[Dict[str, str]] = None
        self.region_states: Dict[str, AutonomousRegionState] = {}
        self.region_registry = AutonomousRegionRegistry()
        self.page_update_corrections: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.pending_page_resurveys: Dict[str, Dict[str, str]] = {}
        self.pending_entry_review: Optional[Dict[str, Any]] = None
        self.entry_review_deferred_frames: Dict[
            str, Dict[str, str]
        ] = {}
        self.entry_ledger = AutonomousEntryLedger()
        self.temporary_states: Dict[str, Dict[str, Any]] = {}
        self.graph = StateGraph(app_name)
        self.writer = ArtifactWriter(self.output_root)
        self.graph_path = os.path.join(self.output_root, "graph.json")
        self.platform = str(
            getattr(env, "vm_platform", "")
            or getattr(getattr(env, "controller", None), "vm_platform", "")
            or "desktop"
        )

    def restore(self, resume_path: str) -> None:
        """Restore one autonomous run from its own persisted ledgers."""
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        graph_path = os.path.abspath(resume_path)
        if os.path.normcase(os.path.dirname(graph_path)) != os.path.normcase(
                self.output_root):
            raise ValueError("autonomous resume graph must live in output_root")
        graph = StateGraph.load(graph_path)
        if (self.app_name and graph.app_name not in {self.app_name, "unknown"}):
            raise ValueError(
                f"resume app mismatch: graph={graph.app_name!r}, "
                f"requested={self.app_name!r}"
            )
        previous_stop = str(graph.stop_reason or "incomplete")
        graph.stop_reason = "incomplete"
        self.graph = graph
        self.graph_path = graph_path
        self.protocol_map = NaturalExplorationMap.from_output(
            self.output_root, graph)

        regions_path = os.path.join(
            self.output_root, "autonomous_regions.json")
        if os.path.isfile(regions_path):
            with open(regions_path, "r", encoding="utf-8") as stream:
                region_payload = json.load(stream)
            pages = (
                region_payload.get("pages")
                if isinstance(region_payload, dict) else None)
            if isinstance(pages, dict):
                self.region_states = {
                    str(page_key): AutonomousRegionState.from_snapshot(snapshot)
                    for page_key, snapshot in pages.items()
                    if isinstance(snapshot, dict)
                }
            groups = (
                region_payload.get("region_groups")
                if isinstance(region_payload, dict) else None
            )
            self.region_registry = AutonomousRegionRegistry.from_snapshot(
                groups if isinstance(groups, dict) else {},
                page_states=self.region_states,
            )
            corrections = (
                region_payload.get("pending_corrections")
                if isinstance(region_payload, dict) else None
            )
            if isinstance(corrections, dict):
                self.page_update_corrections = {
                    str(page_key): {
                        str(item_key): dict(item)
                        for item_key, item in items.items()
                        if isinstance(item, dict)
                    }
                    for page_key, items in corrections.items()
                    if isinstance(items, dict)
                }
            pending_resurveys = (
                region_payload.get("pending_resurveys")
                if isinstance(region_payload, dict) else None
            )
            if isinstance(pending_resurveys, dict):
                self.pending_page_resurveys = {
                    str(page_key): {
                        str(key): str(value)
                        for key, value in record.items()
                        if value not in (None, "")
                    }
                    for page_key, record in pending_resurveys.items()
                    if isinstance(record, dict)
                }
            pending_entry_review = (
                region_payload.get("pending_entry_review")
                if isinstance(region_payload, dict) else None
            )
            if isinstance(pending_entry_review, dict):
                candidates = pending_entry_review.get("candidates")
                regions = pending_entry_review.get("regions")
                if isinstance(candidates, list) and isinstance(regions, list):
                    self.pending_entry_review = deepcopy(pending_entry_review)
            deferred_frames = (
                region_payload.get("entry_review_deferred_frames")
                if isinstance(region_payload, dict) else None
            )
            if isinstance(deferred_frames, dict):
                self.entry_review_deferred_frames = {
                    str(page_key): {
                        str(region_key): str(frame_id)
                        for region_key, frame_id in regions.items()
                        if str(region_key) and str(frame_id)
                    }
                    for page_key, regions in deferred_frames.items()
                    if isinstance(regions, dict)
                }

        entries_path = os.path.join(
            self.output_root, "autonomous_entries.json")
        if os.path.isfile(entries_path):
            with open(entries_path, "r", encoding="utf-8") as stream:
                entry_payload = json.load(stream)
            if isinstance(entry_payload, dict):
                prior_entry_action_ids = [
                    str((attempt.get("evidence") or {}).get(
                        "entry_action_id") or "")
                    for edge in self.graph.action_edges
                    if isinstance(edge, dict)
                    for attempt in edge.get("attempts") or []
                    if isinstance(attempt, dict)
                ]
                self.entry_ledger = AutonomousEntryLedger.from_snapshot(
                    entry_payload,
                    prior_action_ids=prior_entry_action_ids,
                )

        temporary_path = os.path.join(
            self.output_root, "autonomous_temporary_states.json")
        if os.path.isfile(temporary_path):
            with open(temporary_path, "r", encoding="utf-8") as stream:
                temporary_payload = json.load(stream)
            for raw in (
                    temporary_payload.get("states")
                    if isinstance(temporary_payload, dict) else []) or []:
                if not isinstance(raw, dict):
                    continue
                page_name = str(raw.get("page_name") or "").strip()
                control = str(raw.get("control") or "").strip()
                if page_name and control:
                    self.temporary_states[
                        _temporary_state_key(page_name, control)] = dict(raw)

        trace_path = os.path.join(self.output_root, "autonomous_trace.json")
        if os.path.isfile(trace_path):
            with open(trace_path, "r", encoding="utf-8") as stream:
                trace_payload = json.load(stream)
            if isinstance(trace_payload, dict):
                self.resume_history = [
                    dict(item) for item in trace_payload.get("history") or []
                    if isinstance(item, dict)
                ][-8:]
        self.resume_history.append({
            "kind": "resume",
            "outcome": "restored_autonomous_ledgers",
            "detail": f"continued after previous stop={previous_stop}",
        })
        self.action_count = 0
        self.exploration_task = None
        _record_agent_inferred_edges(self)

    def audit_fixture(
        self, action: Optional[Dict[str, Any]], phase: str,
        event_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not callable(self.fixture_audit):
            return {}
        try:
            payload = dict(self.fixture_audit(action) or {})
        except Exception as exc:
            payload = {"error": str(exc)[:300]}
        record = {"phase": phase, "event_index": event_index, **payload}
        self.fixture_audit_records.append(record)
        return record

    def fresh_observation(self, fallback: Dict[str, Any]) -> Dict[str, Any]:
        try:
            observation = self.env._get_obs()
            if (observation or {}).get("screenshot"):
                return observation
        except Exception:
            pass
        return fallback


def _page_state_id(
    host: "AutonomousTraversalRuntime", page_name: str,
) -> str:
    """Return one private graph State per Agent-registered natural Page."""
    page_id = host.protocol_map.page_id(page_name)
    if not page_id:
        raise ValueError(f"registered Page has no internal id: {page_name}")
    preferred = f"auto_state_{page_id}"
    if preferred in host.graph.graph:
        return preferred
    legacy_matches = [
        str(state_id)
        for state_id, node in host.graph.graph.nodes(data=True)
        if str(node.get("page_id") or "") == page_id
    ]
    return legacy_matches[-1] if legacy_matches else preferred


def _page_key(page_name: str) -> str:
    return " ".join(str(page_name or "").strip().casefold().split())


def _temporary_state_key(page_name: str, control: str) -> str:
    return f"{_page_key(page_name)}::{_page_key(control)}"


def _temporary_value_key(value: str) -> str:
    """Normalize a stable state label without its parenthesized live detail."""
    value_key = _page_key(value)
    if value_key.endswith(")") and " (" in value_key:
        value_key = value_key.rsplit(" (", 1)[0].strip()
    return value_key


def _continuing_temporary_state_key(
    host: AutonomousTraversalRuntime,
    page_name: str,
    before_value: str,
) -> str:
    before_key = _temporary_value_key(before_value)
    if not before_key:
        return ""
    matches = [
        state_key
        for state_key, state in host.temporary_states.items()
        if (state.get("status") == "needs_restore"
            and _page_key(state.get("page_name")) == _page_key(page_name)
            and _temporary_value_key(state.get("current")) == before_key)
    ]
    return matches[0] if len(matches) == 1 else ""


def _inverse_temporary_state_key(
    host: AutonomousTraversalRuntime,
    page_name: str,
    before_value: str,
    current_value: str,
) -> str:
    before_key = _temporary_value_key(before_value)
    current_key = _temporary_value_key(current_value)
    if not before_key or not current_key:
        return ""
    for state_key, state in host.temporary_states.items():
        if (state.get("status") == "needs_restore"
                and _page_key(state.get("page_name")) == _page_key(page_name)
                and _temporary_value_key(state.get("before")) == current_key
                and _temporary_value_key(state.get("current")) == before_key):
            return state_key
    return ""


def _covered_entry_click_issue(
    host: AutonomousTraversalRuntime,
    page_name: str,
    decision: AutonomousDecision,
) -> str:
    if decision.tool_name not in {"click", "gesture"}:
        return ""
    if host.exploration_task is not None:
        try:
            task_record = host.entry_ledger.get(
                host.exploration_task.entry_id)
        except KeyError:
            task_record = None
        if (task_record is not None
                and task_record.status.value not in {"verified", "inferred"}):
            return ""
    entry_id = str(decision.tool_arguments.get("entry_id") or "").strip()
    if not entry_id:
        return ""
    try:
        record = host.entry_ledger.get(entry_id)
    except KeyError:
        return ""
    if record.status.value not in {"verified", "inferred"}:
        return ""
    current_value = str(
        decision.tool_arguments.get("current_value") or "").strip()
    expected_value = str(
        decision.tool_arguments.get("expected_new_value") or "").strip()
    is_restore = bool(decision.tool_arguments.get("restore_required")) and bool(
        _inverse_temporary_state_key(
            host, page_name, current_value, expected_value))
    if is_restore:
        return ""
    return (
        f"entry {entry_id} is already {record.status.value}; no exploration_task "
        "requires another functional probe"
    )


def _survey_entry_click_issue(
    host: AutonomousTraversalRuntime,
    decision: AutonomousDecision,
) -> str:
    """Keep page survey from consuming an entry task it only registered."""
    if (decision.tool_name not in {"click", "gesture"}
            or host.exploration_task is None
            or host.exploration_task.task_type != "survey_page"):
        return ""
    entry_id = str(decision.tool_arguments.get("entry_id") or "").strip()
    if not entry_id:
        return ""
    return (
        f"survey_page only registers entry {entry_id}; its functional probe "
        "must wait for a later explore_entry task"
    )


def _apply_temporary_state_report(
    host: AutonomousTraversalRuntime,
    report: TemporaryStateReport,
    history: List[Dict[str, Any]],
    *,
    preferred_state_key: str = "",
) -> None:
    if report.status in {"not_applicable", "uncertain"}:
        return
    state_key = _temporary_state_key(report.page_name, report.control)
    if preferred_state_key and preferred_state_key in host.temporary_states:
        state_key = preferred_state_key
    state_record = host.temporary_states.get(state_key)
    if state_record is None and report.status == "still_changed":
        continuing_key = _continuing_temporary_state_key(
            host, report.page_name, report.before_value)
        if continuing_key:
            state_key = continuing_key
            state_record = host.temporary_states[state_key]
    if state_record is None and report.status == "restored":
        inverse_key = _inverse_temporary_state_key(
            host, report.page_name, report.before_value, report.current_value)
        if inverse_key:
            state_key = inverse_key
            state_record = host.temporary_states[state_key]
    if state_record is None:
        if (report.status == "still_changed" and report.before_value
                and report.current_value
                and _page_key(report.before_value) != _page_key(
                    report.current_value)):
            host.temporary_states[state_key] = {
                "page_name": report.page_name,
                "control": report.control,
                "before": report.before_value,
                "current": report.current_value,
                "status": "needs_restore",
            }
            return
        history.append({
            "kind": "temporary_state_feedback",
            "outcome": "unmatched_report",
            "detail": (
                f"No temporary-state record matches {report.control!r} "
                f"on {report.page_name!r}; keep the GUI action result and "
                "correct only the state report next turn if needed."
            ),
            "temporary_state": asdict(report),
        })
        return
    if report.current_value:
        state_record["current"] = report.current_value
    if (report.status == "restored"
            and _temporary_value_key(state_record.get("current"))
            != _temporary_value_key(state_record.get("before"))):
        state_record["status"] = "needs_restore"
        history.append({
            "kind": "temporary_state_feedback",
            "outcome": "restore_did_not_reach_original_value",
            "detail": (
                f"The reported current value {state_record.get('current')!r} "
                f"does not match the original value "
                f"{state_record.get('before')!r}; the temporary state remains "
                "needs_restore. Restore the original value before leaving or "
                "finishing."
            ),
            "temporary_state": asdict(report),
        })
        return
    state_record["status"] = (
        "restored" if report.status == "restored" else "needs_restore"
    )


def _region_state(
    host: AutonomousTraversalRuntime,
    page_name: str,
) -> AutonomousRegionState:
    key = _page_key(page_name) or "__unbound__"
    state = host.region_states.get(key)
    if state is None:
        state = AutonomousRegionState()
        host.region_states[key] = state
    return state


def _arrival_context_view(
    host: AutonomousTraversalRuntime,
    pending: Optional[PendingAction],
    history: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    bound_page = host.protocol_map.current_page
    source_page = pending.source.page_name if pending is not None else bound_page
    context = {
        "source_page": source_page,
        "via_action": (
            str(pending.primitive.get("action_type") or "")
            if pending is not None else ""
        ),
        "via_control": pending.target if pending is not None else "",
        "source_neighbors": [{
            key: edge.get(key) for key in ("from", "via", "to")
        } for edge in host.protocol_map.neighboring_connections(source_page)],
    }
    if pending is None:
        recent_action = _latest_gui_action_context(history)
        if recent_action:
            context["recent_action"] = recent_action
    return context


def _page_survey_need(
    host: AutonomousTraversalRuntime,
    page_name: str,
) -> tuple[str, str, str]:
    """Return reason, target Region and phase for one incomplete page survey."""
    for temporary in host.temporary_states.values():
        if (temporary.get("status") != "restored"
                and _page_key(temporary.get("page_name")) == _page_key(page_name)):
            return "temporary_state_needs_restore", "", "restore_state"
    pending_entry_review = host.pending_entry_review
    if (
        isinstance(pending_entry_review, dict)
        and _page_key(pending_entry_review.get("page_name"))
        == _page_key(page_name)
    ):
        return "entry_review_pending", "", "review_entries"
    pending_corrections = host.page_update_corrections.get(
        _page_key(page_name)) or {}
    if pending_corrections:
        if any(
            item.get("error_code") == "region_equivalence_review_required"
            for item in pending_corrections.values()
        ):
            return (
                "region_equivalence_review_pending",
                "",
                "review_region_equivalence",
            )
        first = next(iter(pending_corrections.values()))
        region_name = str(first.get("region_name") or "").strip()
        state = host.region_states.get(_page_key(page_name))
        known_region = (
            state.region(region_name) if state is not None and region_name
            else None
        )
        return (
            "page_update_correction_pending",
            region_name if known_region is not None else "",
            "survey_region" if known_region is not None else "record_regions",
        )
    if _page_key(page_name) in host.pending_page_resurveys:
        return "same_page_functional_surface_changed", "", "record_regions"
    state = host.region_states.get(_page_key(page_name))
    if state is None:
        return "page_has_no_region_map", "", "record_regions"
    snapshot = state.snapshot()
    regions = list(snapshot.get("regions") or [])
    if not regions:
        return "page_has_no_region_map", "", "record_regions"
    for region in regions:
        if not region.get("coverage_complete"):
            return (
                "region_has_not_been_fully_inspected",
                str(region.get("name") or ""),
                "survey_region",
            )
    return "", "", ""


def _survey_task(
    host: AutonomousTraversalRuntime,
    page_name: str,
    *,
    reason: str,
    region_name: str,
    phase: str,
) -> ExplorationTask:
    return ExplorationTask(
        task_type="survey_page",
        task_id=f"survey:{page_name or 'current_visible_page'}",
        page_name=page_name,
        region_name=region_name,
        target=region_name or page_name or "current visible page",
        goal="discover_page_entries",
        phase=phase,
        reason=reason,
        route_hint=(host.protocol_map.route_hint(page_name) if page_name else []),
    )


def _exploration_task_key(task: Optional[ExplorationTask]) -> str:
    if task is None:
        return ""
    if task.task_id:
        return task.task_id
    if task.task_type == "explore_entry":
        return f"explore:{task.entry_id}"
    return f"survey:{task.page_name or 'current_visible_page'}"


def _sync_exploration_task(host: AutonomousTraversalRuntime) -> None:
    """Keep exactly one survey_page or explore_entry task while running."""
    current = host.exploration_task
    if _exploration_task_key(current) in host.suspended_task_keys:
        host.exploration_task = None
        current = None
    if current is not None and current.task_type == "explore_entry":
        try:
            record = host.entry_ledger.get(current.entry_id)
        except KeyError:
            host.exploration_task = None
        else:
            if (not record.task_eligible
                    or record.representative_entry_id
                    or record.status.value in {"verified", "inferred"}):
                needs_restore = any(
                    state.get("status") != "restored"
                    for state in host.temporary_states.values()
                )
                if needs_restore:
                    host.exploration_task = ExplorationTask(
                        task_type="explore_entry",
                        task_id=current.task_id,
                        entry_id=current.entry_id,
                        page_name=current.page_name,
                        region_name=current.region_name,
                        target=current.target,
                        goal=current.goal,
                        phase="restore_state",
                        reason="task_created_a_temporary_state",
                        route_hint=host.protocol_map.route_hint(current.page_name),
                    )
                    return
                host.exploration_task = None
            else:
                phase = (
                    "locate_entry"
                    if _page_key(host.protocol_map.current_page)
                    == _page_key(current.page_name)
                    else "route_to_source"
                )
                route_hint = host.protocol_map.route_hint(current.page_name)
                if phase != current.phase or route_hint != current.route_hint:
                    host.exploration_task = ExplorationTask(
                        task_type="explore_entry",
                        task_id=current.task_id,
                        entry_id=current.entry_id,
                        page_name=current.page_name,
                        region_name=current.region_name,
                        target=current.target,
                        goal=current.goal,
                        phase=phase,
                        reason=current.reason,
                        route_hint=route_hint,
                    )
                return
    elif current is not None and current.task_type == "survey_page":
        target_page = current.page_name or host.protocol_map.current_page
        if target_page:
            reason, region_name, phase = _page_survey_need(host, target_page)
            if reason:
                host.exploration_task = _survey_task(
                    host,
                    target_page,
                    reason=reason,
                    region_name=region_name,
                    phase=(
                        phase
                        if _page_key(host.protocol_map.current_page)
                        == _page_key(target_page)
                        else "route_to_page"
                    ),
                )
                return
        host.exploration_task = None

    pages = list(host.protocol_map.pages)
    if not pages:
        initial_task = _survey_task(
            host,
            "",
            reason="initial_page_identity_and_structure_are_unknown",
            region_name="",
            phase="identify_page",
        )
        if _exploration_task_key(initial_task) in host.suspended_task_keys:
            host.exploration_task = None
            host.graph.stop_reason = "all_remaining_work_suspended"
        else:
            host.exploration_task = initial_task
        return

    bound = _page_key(host.protocol_map.current_page)
    survey_candidates: List[Dict[str, Any]] = []
    for order, page_name in enumerate(pages):
        reason, region_name, phase = _page_survey_need(host, page_name)
        if not reason:
            continue
        if f"survey:{page_name}" in host.suspended_task_keys:
            continue
        survey_candidates.append({
            "local": 0 if _page_key(page_name) == bound else 1,
            "distance": len(host.protocol_map.route_hint(page_name)) or 10**6,
            "order": order,
            "page_name": page_name,
            "reason": reason,
            "region_name": region_name,
            "phase": phase,
        })
    if survey_candidates:
        selected = min(
            survey_candidates,
            key=lambda item: (
                item["local"], item["distance"], item["order"],
            ),
        )
        page_name = str(selected["page_name"])
        host.exploration_task = _survey_task(
            host,
            page_name,
            reason=str(selected["reason"]),
            region_name=str(selected["region_name"]),
            phase=(
                str(selected["phase"])
                if _page_key(page_name) == bound else "route_to_page"
            ),
        )
        return

    all_entry_candidates = list(host.entry_ledger.task_candidates())
    candidates = [
        item for item in all_entry_candidates
        if f"explore:{item.entry_id}" not in host.suspended_task_keys
    ]
    if candidates:
        candidates.sort(key=lambda item: (
            0 if _page_key(item.page_name) == bound else 1,
            len(host.protocol_map.route_hint(item.page_name)) or 10**6,
            int(item.entry_id[2:]) if item.entry_id.startswith("ae")
            and item.entry_id[2:].isdigit() else 10**9,
        ))
        entry = candidates[0]
        host.exploration_task = ExplorationTask(
            task_type="explore_entry",
            task_id=f"explore:{entry.entry_id}",
            entry_id=entry.entry_id,
            page_name=entry.page_name,
            region_name=entry.region_name,
            target=entry.target,
            goal="explore_function",
            phase=(
                "locate_entry" if _page_key(entry.page_name) == bound
                else "route_to_source"
            ),
            reason="registered_entry_awaits_real_function_probe",
            route_hint=host.protocol_map.route_hint(entry.page_name),
        )
        return

    suspended_survey_work = any(
        _page_survey_need(host, page_name)[0]
        and f"survey:{page_name}" in host.suspended_task_keys
        for page_name in pages
    )
    suspended_entry_work = any(
        f"explore:{item.entry_id}" in host.suspended_task_keys
        for item in all_entry_candidates
    )
    if suspended_survey_work or suspended_entry_work:
        host.exploration_task = None
        host.graph.stop_reason = "all_remaining_work_suspended"
        return
    current_page = host.protocol_map.current_page or pages[0]
    host.exploration_task = _survey_task(
        host,
        current_page,
        reason="all_known_survey_and_entry_queues_are_complete",
        region_name="",
        phase="completion_ready",
    )


def _state_for_page(host: AutonomousTraversalRuntime, page_name: str) -> str:
    matches = [
        str(state_id) for state_id, node in host.graph.graph.nodes(data=True)
        if _page_key(node.get("page_name")) == _page_key(page_name)
    ]
    return matches[-1] if matches else ""


def _record_agent_inferred_edges(host: AutonomousTraversalRuntime) -> None:
    """Materialize only explicit Agent equivalence as non-verified infer edges."""
    for occurrence in host.entry_ledger.entries:
        if (not occurrence.representative_entry_id
                or occurrence.inferred_edge_recorded):
            continue
        try:
            representative_id = host.entry_ledger.canonical_entry_id(
                occurrence.representative_entry_id)
            representative = host.entry_ledger.get(representative_id)
        except (KeyError, ValueError):
            continue
        if representative.status.value != "verified":
            continue
        destination_page = (
            occurrence.destination_page or representative.destination_page)
        if not destination_page:
            continue
        source_state = (
            occurrence.source_state_id
            if occurrence.source_state_id in host.graph.graph
            else _state_for_page(host, occurrence.page_name)
        )
        destination_state = (
            _state_for_page(host, destination_page)
            if occurrence.destination_page
            else representative.destination_state_id
            if representative.destination_state_id in host.graph.graph
            else _state_for_page(host, destination_page)
        )
        if not source_state or not destination_state:
            continue
        host.protocol_map.connect_inferred(
            occurrence.page_name,
            destination_page,
            occurrence.target,
            entry_id=occurrence.entry_id,
            equivalent_to_entry_id=representative.entry_id,
            reason=occurrence.equivalence_reason,
        )
        host.graph.record_action_event(
            source=source_state,
            target=destination_state,
            action={"action_type": "INFERRED"},
            element_label=occurrence.target,
            semantic_description=occurrence.equivalence_reason,
            region=occurrence.region_name,
            outcome="inferred_from_agent_equivalence",
            detail=(
                f"Agent declared {occurrence.entry_id} equivalent to "
                f"{representative.entry_id}"
            ),
            landing_verified=False,
            target_page_name=destination_page,
            committed=False,
            evidence={
                "provenance": "agent_inferred_equivalence",
                "entry_id": occurrence.entry_id,
                "equivalent_to_entry_id": representative.entry_id,
                "equivalence_reason": occurrence.equivalence_reason,
                "no_gui_action": True,
            },
        )
        occurrence.inferred_edge_recorded = True


def _current_stage_name(host: AutonomousTraversalRuntime) -> str:
    if host.pending_page_identity is not None:
        return "review_identity"
    task = host.exploration_task
    if task is None:
        return "identify_page"
    if task.phase:
        return task.phase
    return "record_regions" if task.task_type == "survey_page" else "locate_entry"


def _stage_signature(host: AutonomousTraversalRuntime) -> tuple[str, ...]:
    task = host.exploration_task
    return (
        _current_stage_name(host),
        str(task.task_type if task is not None else ""),
        str(task.task_id if task is not None else ""),
        str(task.page_name if task is not None else ""),
        str(task.region_name if task is not None else ""),
        str(task.entry_id if task is not None else ""),
    )


def _region_group_candidates(
    host: AutonomousTraversalRuntime,
) -> List[Dict[str, Any]]:
    """Return only the semantic facts needed to cite a Region group."""
    result: List[Dict[str, Any]] = []
    for group in host.region_registry.candidates():
        region_ref = str(group.get("region_ref") or "").strip()
        representative = group.get("representative") or {}
        if not region_ref or not isinstance(representative, dict):
            continue
        representative_page = str(
            representative.get("page_name") or "").strip()
        canonical_name = str(
            representative.get("region_name") or "").strip()
        representative_key = (
            _page_key(representative_page), _page_key(canonical_name))
        entry_targets = list(dict.fromkeys(
            entry.target for entry in host.entry_ledger.entries
            if (_page_key(entry.page_name), _page_key(entry.region_name))
            == representative_key
        ))
        candidate: Dict[str, Any] = {
            "region_ref": region_ref,
            "canonical_name": canonical_name,
            "representative_page": representative_page,
        }
        signature_parts: List[str] = []
        if group.get("summary"):
            signature_parts.append(
                "主要内容/组件：" + _memory_clip(group.get("summary"), 220))
        if entry_targets:
            signature_parts.append(
                "主要入口：" + "、".join(
                    str(target)[:100] for target in entry_targets[:6]))
        if signature_parts:
            candidate["component_signature"] = "；".join(signature_parts)
        occurrence_keys = {
            (_page_key(item.get("page_name")), _page_key(item.get("region_name")))
            for item in group.get("occurrences") or []
            if isinstance(item, dict)
        }
        verified_entries: List[Dict[str, Any]] = []
        seen_entry_ids: set[str] = set()
        for entry in host.entry_ledger.entries:
            if (_page_key(entry.page_name), _page_key(entry.region_name)) \
                    not in occurrence_keys:
                continue
            try:
                representative_id = host.entry_ledger.canonical_entry_id(
                    entry.entry_id)
                representative = host.entry_ledger.get(representative_id)
            except (KeyError, ValueError):
                continue
            if (representative.entry_id in seen_entry_ids
                    or representative.status.value != "verified"):
                continue
            seen_entry_ids.add(representative.entry_id)
            item: Dict[str, Any] = {
                "entry_id": representative.entry_id,
                "target": representative.target,
                "source_page": representative.page_name,
                "last_result": _entry_memory_line(representative),
            }
            if representative.destination_page:
                item["destination"] = representative.destination_page
            verified_entries.append(item)
        if verified_entries:
            candidate["verified_entries"] = verified_entries
        result.append(candidate)
    return result


def _entry_equivalence_candidates(
    host: AutonomousTraversalRuntime,
    current: Any,
) -> List[Dict[str, Any]]:
    """Expose peer outcomes only for the currently dispatched exact entry."""
    region_ref = host.region_registry.region_ref(
        current.page_name, current.region_name)
    if not region_ref:
        return []
    group = next((
        item for item in host.region_registry.candidates()
        if item.get("region_ref") == region_ref
    ), None)
    if group is None:
        return []
    occurrence_keys = {
        (_page_key(item.get("page_name")), _page_key(item.get("region_name")))
        for item in group.get("occurrences") or []
        if isinstance(item, dict)
    }
    result: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for entry in host.entry_ledger.entries:
        if entry.entry_id == current.entry_id:
            continue
        if (_page_key(entry.page_name), _page_key(entry.region_name)) \
                not in occurrence_keys:
            continue
        try:
            representative_id = host.entry_ledger.canonical_entry_id(
                entry.entry_id)
            representative = host.entry_ledger.get(representative_id)
        except (KeyError, ValueError):
            continue
        if (representative.entry_id == current.entry_id
                or representative.entry_id in seen
                or representative.status.value != "verified"):
            continue
        seen.add(representative.entry_id)
        candidate: Dict[str, Any] = {
            "entry_id": representative.entry_id,
            "page": representative.page_name,
            "region": representative.region_name,
            "target": representative.target,
            "last_result": _entry_memory_line(representative),
        }
        if representative.destination_page:
            candidate["destination"] = representative.destination_page
        result.append(candidate)
    return result


def _memory_clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)].rstrip() + "…"


def _entry_memory_line(entry: Any) -> str:
    latest = (
        entry.recent_results[-1]
        if getattr(entry, "recent_results", None) else {}
    )
    outcome = str(
        latest.get("classification")
        or latest.get("outcome")
        or getattr(getattr(entry, "status", None), "value", "")
        or ""
    ).strip()
    destination = str(
        latest.get("destination_page")
        or getattr(entry, "destination_page", "")
        or ""
    ).strip()
    result = _memory_clip(latest.get("result") or "", 100)
    parts = [str(getattr(entry, "target", "") or "入口").strip()]
    if outcome:
        parts.append(outcome)
    if destination:
        parts.append(f"到达 {destination}")
    if result:
        parts.append(result)
    return "：".join(parts)


def _page_memory_summary(
    host: AutonomousTraversalRuntime,
    page_name: str,
) -> str:
    """Return a few durable outgoing Page routes."""
    page_key = _page_key(page_name)
    if not page_key:
        return ""
    lines: List[str] = []
    seen: set[tuple[str, str]] = set()
    for edge in host.protocol_map.connections:
        if _page_key(edge.get("from")) != page_key:
            continue
        via = str(edge.get("via") or "").strip()
        target = str(edge.get("to") or "").strip()
        signature = (_page_key(via), _page_key(target))
        if not via or not target or signature in seen:
            continue
        seen.add(signature)
        lines.append(_memory_clip(f"通过“{via}”到“{target}”", 120))
        if len(lines) >= 4:
            break
    return _memory_clip("；".join(lines), 520)


def _page_entry_history(
    host: AutonomousTraversalRuntime,
    page_name: str,
) -> str:
    """Describe every registered Entry on one Page in natural language."""
    page_key = _page_key(page_name)
    if not page_key:
        return ""
    status_labels = {
        "discovered": "已登记、尚未验证",
        "attempted": "正在尝试",
        "verified": "已验证",
        "unresolved": "尚未解决",
        "inferred": "已推断",
    }
    lines: List[str] = []
    for entry in host.entry_ledger.entries:
        if (
            _page_key(entry.page_name) != page_key
            or entry.discovery_source == "direct_action_backfill"
        ):
            continue
        status = str(getattr(entry.status, "value", entry.status) or "")
        line = (
            f"{entry.entry_id} 是 {entry.region_name or '未绑定 Region'} 中的"
            f"“{entry.target}”，{status_labels.get(status, status or '状态未知')}"
        )
        if entry.representative_entry_id:
            line += f"，等价代表为 {entry.representative_entry_id}"
        if entry.destination_page:
            line += f"，已知结果到达 {entry.destination_page}"
        if entry.last_result:
            line += f"；最近结果：{_memory_clip(entry.last_result, 140)}"
        lines.append(line + "。")
    if not lines:
        return ""
    return (
        f"当前 Page“{page_name}”之前已登记的入口如下：\n"
        + "\n".join(lines)
    )


def _region_memory_summary(
    host: AutonomousTraversalRuntime,
    page_name: str,
    region_name: str,
    *,
    current_entry_id: str = "",
) -> str:
    """Summarize one Region's survey and entry outcomes for task reuse."""
    page_key = _page_key(page_name)
    region_key = _page_key(region_name)
    if not page_key or not region_key:
        return ""
    lines: List[str] = []
    state = host.region_states.get(page_key)
    if state is not None:
        snapshot = state.snapshot()
        region = next((
            item for item in snapshot.get("regions") or []
            if _page_key(item.get("name")) == region_key
        ), None)
        if region is not None:
            lines.append(
                "主要范围已观察" if region.get("coverage_complete")
                else "主要范围仍在观察"
            )
            survey_memory = _memory_clip(region.get("survey_memory") or "", 140)
            if survey_memory:
                lines.append(survey_memory)
    current_canonical = ""
    if current_entry_id:
        try:
            current_canonical = host.entry_ledger.canonical_entry_id(
                current_entry_id)
        except (KeyError, ValueError):
            current_canonical = ""
    ranked: List[tuple[int, int, Any]] = []
    for index, entry in enumerate(host.entry_ledger.entries):
        if (
            _page_key(entry.page_name) != page_key
            or _page_key(entry.region_name) != region_key
            or entry.entry_id == current_entry_id
        ):
            continue
        if not entry.recent_results:
            continue
        try:
            entry_canonical = host.entry_ledger.canonical_entry_id(
                entry.entry_id)
        except (KeyError, ValueError):
            entry_canonical = ""
        latest = entry.recent_results[-1]
        outcome = str(latest.get("outcome") or "").strip().casefold()
        classification = str(
            latest.get("classification") or "").strip().casefold()
        if current_canonical and entry_canonical == current_canonical:
            priority = 0
        elif classification in {
                "not_interactive", "temporarily_unavailable"} or outcome in {
                "no_visible_change", "unresolved", "unsafe", "unreachable"}:
            priority = 1
        else:
            priority = 2
        ranked.append((priority, -index, entry))
    for _priority, _neg_index, entry in sorted(ranked)[:4]:
        lines.append(_memory_clip(_entry_memory_line(entry), 150))
    return _memory_clip("；".join(lines), 760)


def _exploration_map_view(
    host: AutonomousTraversalRuntime,
    pending: Optional[PendingAction],
    current_screenshot: bytes = b"",
) -> Dict[str, Any]:
    """Project only the graph or local ledger needed by the current stage."""
    bound_page = host.protocol_map.current_page
    task = host.exploration_task
    task_type = task.task_type if task is not None else "survey_page"
    phase = _current_stage_name(host)
    # While an action is pending, the bound Page is its source rather than the
    # identity of the latest screenshot. Calling it current_page anchors the
    # model to the before-action frame and can corrupt landing settlement.
    view: Dict[str, Any] = (
        {} if pending is not None else {"current_page": bound_page}
    )

    if phase in {"identify_page", "review_identity"}:
        view["pages"] = list(host.protocol_map.pages)
        view["connections"] = [{
            key: edge.get(key) for key in ("from", "via", "to")
        } for edge in host.protocol_map.connections]
    if phase in {
        "identify_page", "review_identity", "route_to_page",
        "route_to_source",
    } or pending is not None:
        view["arrival_context"] = _arrival_context_view(host, pending)

    if pending is not None:
        validated = pending.validated_action
        view["pending_action"] = {
            "operation": (
                str(validated.operation)
                if validated is not None
                else str(pending.primitive.get("action_type") or "")
            ),
            "target": pending.target,
        }
        reviewed_target = _reviewed_pending_target(pending)
        if reviewed_target:
            view["pending_action"]["reviewed_target"] = reviewed_target
    validated_action = pending.validated_action if pending is not None else None
    if (
        validated_action is not None
        and validated_action.operation == "scroll"
        and current_screenshot
    ):
        arguments = validated_action.arguments
        view["last_scroll_result"] = {
            "container_hint": arguments.get("container_hint") or "",
            "direction": arguments.get("direction") or "",
            "point_1000": arguments.get("point_1000"),
            "frame_changed": pending.source.screenshot != current_screenshot,
        }
    if phase in {"restore_state", "completion_ready"}:
        temporary_states = [
            {
                key: state.get(key) for key in (
                    "page_name", "control", "before", "current",
                ) if state.get(key) not in (None, "")
            }
            for state in host.temporary_states.values()
            if state.get("status") == "needs_restore"
        ]
        if temporary_states:
            view["temporary_states"] = temporary_states
    if task_type == "explore_entry" and task is not None and task.entry_id:
        task_view: Dict[str, Any] = {
            "task_id": task.task_id,
            "type": task.task_type,
            "entry_id": task.entry_id,
            "page": task.page_name,
            "region": task.region_name,
            "target": task.target,
            "phase": phase,
        }
        if phase == "review_identity":
            task_view["resume_phase"] = task.phase
        if task.route_hint and phase == "route_to_source":
            task_view["route"] = [{
                key: edge.get(key) for key in ("from", "via", "to")
            } for edge in task.route_hint]
        try:
            entry = host.entry_ledger.get(task.entry_id)
        except KeyError:
            pass
        else:
            task_view["attempt_count"] = entry.attempt_count
            if entry.recent_results:
                task_view["last_result"] = _entry_memory_line(entry)
            equivalent_candidates = _entry_equivalence_candidates(host, entry)
            if equivalent_candidates:
                task_view["equivalent_entry_candidates"] = (
                    equivalent_candidates)
        page_memory = _page_memory_summary(host, task.page_name)
        if page_memory:
            task_view["page_memory"] = page_memory
        page_history = _page_entry_history(
            host, bound_page or task.page_name)
        if page_history:
            task_view["page_history"] = page_history
        region_memory = _region_memory_summary(
            host,
            task.page_name,
            task.region_name,
            current_entry_id=task.entry_id,
        )
        if region_memory:
            task_view["region_memory"] = region_memory
        view["task"] = task_view
        return view

    if task is not None:
        task_view = {
            "task_id": task.task_id,
            "type": task.task_type,
            "page": task.page_name,
            "phase": phase,
        }
        if task.reason == "same_page_functional_surface_changed":
            task_view["reason"] = task.reason
        if phase == "review_identity":
            task_view["resume_phase"] = task.phase
        if task.region_name:
            task_view["region"] = task.region_name
        if task.route_hint and phase == "route_to_page":
            task_view["route"] = [{
                key: edge.get(key) for key in ("from", "via", "to")
            } for edge in task.route_hint]
        page_memory = _page_memory_summary(host, task.page_name)
        if page_memory:
            task_view["page_memory"] = page_memory
        if task.region_name:
            region_memory = _region_memory_summary(
                host, task.page_name, task.region_name)
            if region_memory:
                task_view["region_memory"] = region_memory
        view["task"] = task_view

    if phase == "review_entries":
        pending_review = host.pending_entry_review
        if isinstance(pending_review, dict):
            view["pending_entry_review"] = {
                "page_name": pending_review.get("page_name"),
                "regions": [
                    {
                        "name": item.get("name"),
                        **({"summary": _memory_clip(
                            item.get("summary"), 180)}
                           if item.get("summary") else {}),
                    }
                    for item in pending_review.get("regions") or []
                    if isinstance(item, dict) and item.get("name")
                ],
                "candidates": [
                    {
                        "region_name": item.get("region_name"),
                        "target": item.get("target"),
                    }
                    for item in pending_review.get("candidates") or []
                    if isinstance(item, dict)
                ],
            }
        return view

    if phase not in {
        "record_regions", "review_region_equivalence", "survey_region",
        "completion_ready",
    }:
        return view

    page_name = (
        task.page_name if task is not None and task.page_name else bound_page)
    if not page_name:
        return view
    state = _region_state(host, page_name)
    snapshot = state.snapshot()
    regions = []
    for region in snapshot.get("regions") or []:
        if (phase == "survey_region" and task is not None
                and task.region_name
                and _page_key(region.get("name")) != _page_key(task.region_name)):
            continue
        item = {
            "name": region.get("name"),
            "complete": bool(region.get("coverage_complete")),
        }
        if region.get("summary"):
            item["summary"] = _memory_clip(region.get("summary"), 180)
        if region.get("survey_memory"):
            item["survey_memory"] = _memory_clip(
                region.get("survey_memory"), 240)
        if phase == "survey_region" and not item["complete"]:
            last_frame_id = str(
                region.get("last_incomplete_frame_id") or "")
            item["distinct_frame_since_incomplete"] = bool(
                last_frame_id
                and last_frame_id != str(snapshot.get("current_frame_id") or "")
            )
        regions.append(item)
    page_entries = [
        entry for entry in host.entry_ledger.entries
        if _page_key(entry.page_name) == _page_key(page_name)
    ]
    view["survey_page_fact"] = {
        "regions": regions,
    }
    pending_corrections = list(
        (host.page_update_corrections.get(_page_key(page_name)) or {}).values())
    if pending_corrections:
        view["survey_page_fact"]["pending_corrections"] = deepcopy(
            pending_corrections)
    known_entries = []
    for record in page_entries:
        item = {
            "target": record.target,
        }
        if record.region_name:
            item["region"] = record.region_name
        if record.destination_page:
            item["destination"] = record.destination_page
        known_entries.append(item)
    if known_entries:
        view["survey_page_fact"]["known_entries"] = known_entries
    region_candidates = _region_group_candidates(host)
    if region_candidates:
        view["survey_page_fact"]["known_region_candidates"] = (
            region_candidates)
    return view


def _dynamic_tool_catalog(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    history: Sequence[Dict[str, Any]] = (),
) -> List[Dict[str, Any]]:
    task_type = (
        host.exploration_task.task_type
        if host.exploration_task is not None else "survey_page"
    )
    allowed_names = (
        SURVEY_TASK_TOOL_NAMES
        if task_type == "survey_page" else EXPLORE_TASK_TOOL_NAMES
    )
    catalog = [
        item for item in available_tool_catalog(pending_identity=False)
        if item.get("name") in allowed_names
    ]
    if _current_entry_review_record(
        history,
        page_name=host.protocol_map.current_page,
        frame_id=screenshot_frame_id(screenshot),
    ) is None:
        catalog = [
            item for item in catalog
            if item.get("name") != "review_entry_record"
        ]
    catalog.extend(
        item for item in action_tool_catalog(
            screenshot_frame_id(screenshot), platform=host.platform)
        if item.get("name") in allowed_names)
    task_key = _exploration_task_key(host.exploration_task) or "unassigned"
    if (
        host.interruption_task_key == task_key
        and host.interruption_rounds >= INTERRUPTION_ROUND_LIMIT
    ):
        catalog = [
            item for item in catalog
            if item.get("name") != "handle_interruption"
        ]
    return catalog


def _repeat_no_change_scroll_issue(
    history: Sequence[Dict[str, Any]],
    validated_action: Any,
    current_frame_id: str,
) -> str:
    """Reject only an exact scroll repeat on its unchanged result frame."""
    if (validated_action is None
            or validated_action.operation != "scroll"):
        return ""
    previous: Optional[Dict[str, Any]] = None
    for record in reversed(history):
        if (record.get("kind") == "action"
                and isinstance(record.get("action_tool_result"), dict)):
            previous = record
            break
    if previous is None:
        return ""
    result = previous["action_tool_result"]
    if (result.get("status") != "observed"
            or result.get("operation") != "scroll"
            or result.get("moved") is not False
            or result.get("before_frame_id") != result.get("after_frame_id")
            or result.get("after_frame_id") != current_frame_id):
        return ""
    previous_action = previous.get("validated_action")
    if not isinstance(previous_action, dict):
        return ""
    previous_arguments = previous_action.get("arguments")
    if (previous_action.get("operation") != "scroll"
            or not isinstance(previous_arguments, dict)):
        return ""
    current_arguments = validated_action.arguments
    fields = ("container_hint", "point_1000", "direction", "amount")
    if any(previous_arguments.get(field) != current_arguments.get(field)
           for field in fields):
        return ""
    return (
        "The identical normalized scroll was already executed on this "
        "byte-identical frame and produced no frame change. Change "
        "container_hint, point_1000, direction, or amount; choose another "
        "action; or report a concrete blocker."
    )


def _repeat_task_frame_action_issue(
    history: Sequence[Dict[str, Any]],
    validated_action: Any,
    task_id: str,
    task_phase: str,
) -> str:
    """Reject a real GUI state-action pair already visited in this phase."""
    if (validated_action is None
            or not validated_action.env_action
            or not task_id
            or not task_phase):
        return ""
    current = validated_action.to_dict()
    for record in reversed(history):
        if (record.get("kind") != "action"
                or record.get("exploration_task_id") != task_id
                or record.get("exploration_task_phase") != task_phase):
            continue
        result = record.get("action_tool_result")
        if (not isinstance(result, dict)
                or result.get("status") != "observed"
                or not result.get("env_action")):
            continue
        previous = record.get("validated_action")
        if not isinstance(previous, dict):
            continue
        if all(previous.get(field) == current.get(field) for field in (
                "tool_name", "operation", "frame_id", "arguments")):
            return (
                "This exact normalized GUI action was already executed from "
                "this byte-identical frame during the current exploration "
                "phase. Choose a different action or point, wait for genuinely "
                "new state, or report a concrete blocker."
            )
    return ""


def _repeat_task_frame_record_error_issue(
    history: Sequence[Dict[str, Any]],
    *,
    task_id: str,
    frame_id: str,
    error_kind: str,
) -> str:
    """Reject rewording the same diagnostic without new task/frame evidence."""
    if not task_id or not frame_id or not error_kind:
        return ""
    for record in reversed(history):
        if (record.get("kind") != "tool"
                or record.get("tool_name") != "report_record_error"
                or record.get("outcome") != "reported"):
            continue
        arguments = record.get("tool_arguments")
        if not isinstance(arguments, dict):
            continue
        if (
            record.get("exploration_task_id") == task_id
            and record.get("frame_id") == frame_id
            and str(arguments.get("kind") or "").strip().casefold()
            == error_kind
        ):
            return (
                f"A {error_kind} record error was already saved for task "
                f"{task_id!r} on this byte-identical frame. Changing its "
                "subject or wording is not new evidence. Choose another "
                "available action or tool, or report again after the frame, "
                "task, or error kind changes."
            )
    return ""


def _latest_gui_action_context(
    history: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Return compact semantic context for the latest settled GUI action."""
    for record in reversed(history):
        if record.get("kind") != "action":
            continue
        result = record.get("action_tool_result")
        if not isinstance(result, dict):
            continue
        before_frame = str(result.get("before_frame_id") or "")
        after_frame = str(result.get("after_frame_id") or "")
        if not before_frame or not after_frame:
            continue
        validated = record.get("validated_action")
        arguments = (
            validated.get("arguments")
            if isinstance(validated, dict)
            and isinstance(validated.get("arguments"), dict)
            else {}
        )
        return {
            "source_page": str(record.get("screen") or ""),
            "operation": str(
                result.get("operation")
                or (validated or {}).get("operation")
                or record.get("action")
                or ""
            ).casefold(),
            "target": str(
                record.get("target")
                or arguments.get("container_hint")
                or arguments.get("target")
                or ""
            ),
            "landed_page": str(record.get("landed_screen") or ""),
            "frame_changed": before_frame != after_frame,
            "result_reason": str(record.get("detail") or "")[:500],
        }
    return None


def _convert_action_tool(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    page_name: str,
    decision: AutonomousDecision,
    review: Optional[PreviousToolReview],
) -> tuple[Optional[AutonomousDecision], str]:
    if (decision.action == "CALL_TOOL"
            and decision.tool_name == "finish_exploration"):
        return AutonomousDecision(
            action="FINISH",
            target="exploration",
            point_1000=None,
            direction="",
            reason="finish proposed",
            expected_result="Framework returns accepted or factual gaps",
            safety=decision.safety,
            tool_name="finish_exploration",
            tool_arguments=dict(decision.tool_arguments),
        ), ""
    if decision.action != "CALL_TOOL" or decision.tool_name not in {
            "click", "hover", "scroll", "navigate", "gesture"}:
        return decision, ""
    arguments = dict(decision.tool_arguments)
    try:
        validated = validate_action_tool_call(
            decision.tool_name,
            arguments,
            latest_frame_id=screenshot_frame_id(screenshot),
            previous_tool_review=(asdict(review) if review else None),
            platform=host.platform,
        )
    except ActionValidationError as exc:
        return None, f"{exc.code}: {str(exc)}"
    if validated.tool_name == "click":
        return AutonomousDecision(
            action="CLICK",
            target=str(validated.arguments["target"]),
            point_1000=list(validated.arguments["point_1000"]),
            direction="",
            reason=f"click visible target {validated.arguments['target']}",
            expected_result="observe the actual effect",
            safety=decision.safety,
            tool_name="click",
            tool_arguments=dict(decision.tool_arguments),
        ), ""
    if validated.tool_name == "hover":
        return AutonomousDecision(
            action="HOVER",
            target=str(validated.arguments["target"]),
            point_1000=list(validated.arguments["point_1000"]),
            direction="",
            reason=f"hover visible surface {validated.arguments['target']}",
            expected_result="capture hover-revealed visual evidence",
            safety=decision.safety,
            tool_name="hover",
            tool_arguments=dict(decision.tool_arguments),
        ), ""
    if validated.tool_name == "scroll":
        container_hint = str(validated.arguments["container_hint"])
        point = list(validated.arguments["point_1000"])
        return AutonomousDecision(
            action="SCROLL",
            target=container_hint,
            point_1000=point,
            direction=str(validated.arguments["direction"]),
            reason="inspect more content in the described scroll container",
            expected_result="observe newly visible content",
            safety=decision.safety,
            tool_name="scroll",
            tool_arguments=dict(decision.tool_arguments),
        ), ""
    if validated.tool_name == "gesture":
        if validated.operation in {"double_tap", "long_press"}:
            return AutonomousDecision(
                action=validated.operation.upper(),
                target=str(validated.arguments["target"]),
                point_1000=list(validated.arguments["point_1000"]),
                direction="",
                reason=(
                    f"{validated.operation} visible target "
                    f"{validated.arguments['target']}"
                ),
                expected_result="observe the actual effect",
                safety=decision.safety,
                tool_name="gesture",
                tool_arguments=dict(decision.tool_arguments),
            ), ""
        return AutonomousDecision(
            action="SWIPE",
            target=f"swipe {validated.arguments['direction']}",
            point_1000=None,
            direction=str(validated.arguments["direction"]),
            reason="perform the requested Android directional gesture",
            expected_result="observe the actual effect",
            safety=decision.safety,
            tool_name="gesture",
            tool_arguments=dict(decision.tool_arguments),
        ), ""
    action = "BACK" if validated.operation == "back" else "WAIT"
    return AutonomousDecision(
        action=action,
        target=validated.operation,
        point_1000=None,
        direction="",
        reason="navigate within the assigned traversal task",
        expected_result="observe the resulting screen",
        safety=decision.safety,
        tool_name="navigate",
        tool_arguments=dict(decision.tool_arguments),
    ), ""


def _region_for_point(
    state: AutonomousRegionState,
    point_1000: Optional[Sequence[float]],
) -> str:
    if point_1000 is None:
        return "full_screen"
    x, y = float(point_1000[0]), float(point_1000[1])
    snapshot = state.snapshot()
    names = {
        _page_key(region.get("name")): str(region.get("name") or "")
        for region in snapshot.get("regions") or []
    }
    matches = []
    for key, bound in (snapshot.get("current_bboxes") or {}).items():
        if bound.get("frame_id") != state.current_frame_id:
            continue
        bbox = bound.get("bbox_1000") or []
        if len(bbox) != 4 or not (
                bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]):
            continue
        matches.append(((bbox[2] - bbox[0]) * (bbox[3] - bbox[1]), key))
    if not matches:
        return "full_screen"
    _area, key = min(matches)
    return names.get(key) or "full_screen"


def _register_scene(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    turn: AutonomousTurn,
    page_name: str,
) -> ObservedScene:
    page_id = host.protocol_map.page_id(page_name)
    state_id = _page_state_id(host, page_name)
    fingerprint: Dict[str, Any] = {}
    screenshot_path = host.writer.save_screenshot(state_id, screenshot)
    is_new = host.graph.add_state(
        state_id,
        elements=[],
        screenshot_path=screenshot_path,
        app_name=host.app_name,
        visual_fingerprint=fingerprint,
        page_name=page_name,
        page_id=page_id,
        variant_id=state_id,
        observed_facts={"summary": turn.screen_summary},
        visible_capabilities=[],
        semantic_blocks=[],
        perception_mode="luna_autonomous",
        geometry_mode="full_screenshot_1000",
    )
    if is_new:
        host.writer.save_node(
            state_id,
            screenshot,
            [],
            fingerprint,
            page_name=page_name,
            app_id=host.app_name,
            page_id=page_id,
            variant_id=state_id,
            observed_facts={"summary": turn.screen_summary},
            visible_capabilities=[],
            semantic_blocks=[],
            perception_mode="luna_autonomous",
            geometry_mode="full_screenshot_1000",
        )
    return ObservedScene(
        state_id=state_id,
        screenshot=screenshot,
        page_name=page_name,
        summary=turn.screen_summary,
        is_new=bool(is_new),
    )


def _pending_identity_view(
    pending: Optional[PendingPageIdentity],
) -> Optional[Dict[str, Any]]:
    if pending is None:
        return None
    return {"feedback": _page_identity_feedback(
        pending.status, pending.data, pending_review=True)}


def _page_identity_feedback(
    status: str,
    data: Dict[str, Any],
    *,
    pending_review: bool,
) -> str:
    """Translate a specialist result into one readable message for the Agent."""
    page_name = str(
        data.get("matched_page_name") or data.get("page_name") or ""
    ).strip()
    if status == "known":
        verdict = f"当前界面与已登记页面“{page_name}”相同"
    elif status == "new":
        verdict = f"当前界面是尚未登记的新页面“{page_name}”"
    else:
        verdict = "目前无法可靠确定当前页面身份"
    parts = [f"Page Identity specialist 判断：{verdict}。"]
    reason = str(data.get("reason") or "").strip()
    if reason:
        parts.append(f"理由：{reason}")
    supporting = [
        str(item).strip() for item in data.get("supporting_evidence") or []
        if str(item).strip()
    ][:3]
    conflicting = [
        str(item).strip() for item in data.get("conflicting_evidence") or []
        if str(item).strip()
    ][:3]
    if supporting:
        parts.append("支持证据：" + "；".join(supporting))
    if conflicting:
        parts.append("冲突证据：" + "；".join(conflicting))
    if pending_review:
        parts.append(
            "该判断尚未写入页面地图；请结合当前截图接受、拒绝或保留不确定。"
        )
    else:
        parts.append("页面地图未作更改。")
    return " ".join(parts)


def _pending_tool_view(
    host: AutonomousTraversalRuntime,
) -> Optional[Dict[str, Any]]:
    return _pending_identity_view(host.pending_page_identity)


def _review_page_identity(
    host: AutonomousTraversalRuntime,
    turn: AutonomousTurn,
    screenshot: bytes,
    history: List[Dict[str, Any]],
) -> tuple[Optional[ObservedScene], str, bool]:
    pending = host.pending_page_identity
    if pending is None:
        return None, "", False
    review = turn.previous_tool_review
    if review is None:
        return None, "pending page_identity requires previous_tool_review", True
    record = {
        "kind": "tool_review",
        "screen": turn.screen_name,
        "tool_name": "page_identity",
        "identity_review": asdict(review),
        "reviewed_result": {
            "status": pending.status,
            "data": dict(pending.data),
        },
    }
    history.append(record)
    if review.decision == "reject":
        host.identity_feedback = {
            "decision": "reject",
            "reason": review.reason,
            "correction": review.correction,
        }
        host.pending_page_identity = None
        record["outcome"] = "rejected"
        return None, "", True
    if review.decision == "uncertain":
        record["outcome"] = "unresolved"
        return None, "", True

    data = pending.data
    page_name = str(data.get("page_name") or "").strip()
    canonical_page, issue = host.protocol_map.observe(
        name=page_name,
        summary=str(data.get("summary") or turn.screen_summary),
        identity=pending.status,
        matched_page_name=str(data.get("matched_page_name") or ""),
        surface_kind=str(data.get("surface_kind") or "other"),
        regions=turn.registration.regions,
        screenshot=screenshot,
        commit_regions=False,
    )
    host.pending_page_identity = None
    if issue:
        host.identity_feedback = {
            "decision": "reject",
            "reason": "accepted proposal could not be committed",
            "correction": issue,
        }
        record.update({"outcome": "commit_rejected", "detail": issue})
        return None, issue, True
    record["outcome"] = "accepted"
    return _register_scene(host, screenshot, turn, canonical_page), "", True


def _page_update_item_rejection(
    kind: str,
    index: int,
    raw: Any,
    *,
    error_code: str,
    field_name: str,
    reason: str,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "kind": kind,
        "index": index,
        "error_code": error_code,
        "field": field_name,
        "reason": reason[:300],
    }
    if isinstance(raw, dict):
        region_name = raw.get("name") if kind == "region" else raw.get(
            "region_name")
        target = raw.get("target") if kind == "new_entry" else None
        if isinstance(region_name, str) and region_name.strip():
            result["region_name"] = region_name.strip()[:160]
        if isinstance(target, str) and target.strip():
            result["target"] = target.strip()[:160]
    return result


def _normalize_page_region_item(
    raw: Any,
    index: int,
) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if not isinstance(raw, dict):
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_item", field_name="",
            reason="Region item must be an object")
    allowed = {
        "name", "summary", "survey_memory", "bbox_1000",
        "coverage_complete", "equivalent_to_region_ref",
        "equivalence_reason",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="unsupported_field",
            field_name=unknown[0],
            reason=f"unsupported field(s): {', '.join(unknown)}")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="missing_required",
            field_name="name", reason="name must be a non-empty string")
    summary = raw.get("summary", "")
    if not isinstance(summary, str):
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_type",
            field_name="summary", reason="summary must be a string")
    survey_memory = raw.get("survey_memory", "")
    if not isinstance(survey_memory, str):
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_type",
            field_name="survey_memory",
            reason="survey_memory must be a string")
    equivalent_to_region_ref = raw.get("equivalent_to_region_ref", "")
    if not isinstance(equivalent_to_region_ref, str):
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_type",
            field_name="equivalent_to_region_ref",
            reason="equivalent_to_region_ref must be a string")
    equivalence_reason = raw.get("equivalence_reason", "")
    if not isinstance(equivalence_reason, str):
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_type",
            field_name="equivalence_reason",
            reason="equivalence_reason must be a string")
    bbox, error = _optional_bbox(raw.get("bbox_1000"), "bbox_1000")
    if error:
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_bbox",
            field_name="bbox_1000", reason=error)
    complete = raw.get("coverage_complete")
    if not isinstance(complete, bool):
        return None, _page_update_item_rejection(
            "region", index, raw, error_code="invalid_type",
            field_name="coverage_complete",
            reason="coverage_complete must be a boolean")
    return {
        "name": name.strip()[:160],
        "summary": summary.strip()[:500],
        "survey_memory": survey_memory.strip()[:1200],
        "equivalent_to_region_ref": (
            equivalent_to_region_ref.strip()[:80]),
        "equivalence_reason": equivalence_reason.strip()[:500],
        "bbox_1000": bbox,
        "coverage_complete": complete,
    }, None


def _normalize_new_entry_item(
    raw: Any,
    index: int,
) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if not isinstance(raw, dict):
        return None, _page_update_item_rejection(
            "new_entry", index, raw, error_code="invalid_item", field_name="",
            reason="new_entry item must be an object")
    allowed = {
        "region_name", "target", "bbox_1000", "equivalent_occurrences",
        "equivalent_to_entry_id",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        return None, _page_update_item_rejection(
            "new_entry", index, raw, error_code="unsupported_field",
            field_name=unknown[0],
            reason=f"unsupported field(s): {', '.join(unknown)}")
    region_name = raw.get("region_name")
    target = raw.get("target")
    for field_name, value in (("region_name", region_name), ("target", target)):
        if not isinstance(value, str) or not value.strip():
            return None, _page_update_item_rejection(
                "new_entry", index, raw, error_code="missing_required",
                field_name=field_name,
                reason=f"{field_name} must be a non-empty string")
    bbox, error = _optional_bbox(raw.get("bbox_1000"), "bbox_1000")
    if error:
        return None, _page_update_item_rejection(
            "new_entry", index, raw, error_code="invalid_bbox",
            field_name="bbox_1000", reason=error)
    occurrences = raw.get("equivalent_occurrences", [])
    if not isinstance(occurrences, list):
        return None, _page_update_item_rejection(
            "new_entry", index, raw, error_code="invalid_type",
            field_name="equivalent_occurrences",
            reason="equivalent_occurrences must be an array")
    normalized_occurrences: List[Dict[str, Any]] = []
    for occurrence_index, occurrence in enumerate(occurrences):
        field_prefix = f"equivalent_occurrences[{occurrence_index}]"
        if not isinstance(occurrence, dict):
            return None, _page_update_item_rejection(
                "new_entry", index, raw, error_code="invalid_item",
                field_name=field_prefix, reason="occurrence must be an object")
        unknown = sorted(set(occurrence) - {"target", "bbox_1000"})
        if unknown:
            return None, _page_update_item_rejection(
                "new_entry", index, raw, error_code="unsupported_field",
                field_name=f"{field_prefix}.{unknown[0]}",
                reason=f"unsupported occurrence field(s): {', '.join(unknown)}")
        occurrence_target = occurrence.get("target")
        if not isinstance(occurrence_target, str) or not occurrence_target.strip():
            return None, _page_update_item_rejection(
                "new_entry", index, raw, error_code="missing_required",
                field_name=f"{field_prefix}.target",
                reason="occurrence target must be a non-empty string")
        occurrence_bbox, error = _optional_bbox(
            occurrence.get("bbox_1000"), f"{field_prefix}.bbox_1000")
        if error:
            return None, _page_update_item_rejection(
                "new_entry", index, raw, error_code="invalid_bbox",
                field_name=f"{field_prefix}.bbox_1000", reason=error)
        normalized_occurrences.append({
            "target": occurrence_target.strip()[:160],
            "bbox_1000": occurrence_bbox,
        })
    equivalent_to_entry_id = raw.get("equivalent_to_entry_id", "")
    if not isinstance(equivalent_to_entry_id, str):
        return None, _page_update_item_rejection(
            "new_entry", index, raw, error_code="invalid_type",
            field_name="equivalent_to_entry_id",
            reason="equivalent_to_entry_id must be a string")
    return {
        "region_name": region_name.strip()[:160],
        "target": target.strip()[:160],
        "bbox_1000": bbox,
        "equivalent_occurrences": normalized_occurrences,
        "equivalent_to_entry_id": equivalent_to_entry_id.strip()[:80],
    }, None


def _page_update_item_key(item: Dict[str, Any]) -> str:
    kind = str(item.get("kind") or "").strip()
    region_key = _page_key(item.get("region_name"))
    if kind == "region" and region_key:
        return f"region:{region_key}"
    target_key = _page_key(item.get("target"))
    if kind == "new_entry" and region_key and target_key:
        return f"entry:{region_key}:{target_key}"
    if kind == "page_update":
        return "page_update"
    return ""


def _update_page_corrections(
    host: AutonomousTraversalRuntime,
    page_name: str,
    *,
    accepted_keys: Sequence[str],
    rejected_items: Sequence[Dict[str, Any]],
) -> None:
    page_key = _page_key(page_name)
    pending = dict(host.page_update_corrections.get(page_key) or {})
    for item_key in accepted_keys:
        pending.pop(str(item_key), None)
    accepted_entry_targets = {
        str(item_key).split(":", 2)[2]
        for item_key in accepted_keys
        if str(item_key).startswith("entry:")
        and len(str(item_key).split(":", 2)) == 3
    }
    for item_key, item in list(pending.items()):
        if (
            item.get("kind") == "new_entry"
            and item.get("field") == "region_name"
            and _page_key(item.get("target")) in accepted_entry_targets
        ):
            # A valid replacement for the same entry target closes a rejected
            # Region binding even though the corrected Region changes its key.
            pending.pop(item_key, None)
    for item in rejected_items:
        item_key = _page_update_item_key(item)
        if item_key:
            pending[item_key] = {
                key: item.get(key) for key in (
                    "kind", "region_name", "target", "field",
                    "error_code", "reason", "region_ref", "canonical_name",
                    "proposed_regions", "proposed_entries",
                    "review", "frame_id", "review_attempt",
                    "review_exhausted",
                ) if item.get(key) not in (None, "")
            }
    if pending:
        host.page_update_corrections[page_key] = pending
    else:
        host.page_update_corrections.pop(page_key, None)


def _region_review_required(
    host: AutonomousTraversalRuntime,
    update: PageUpdate,
) -> bool:
    """Review only new Region partitions or new shared-Region bindings."""
    state = host.region_states.get(_page_key(update.page_name))
    existing = {
        _page_key(item.get("name")): item
        for item in (state.snapshot().get("regions") if state else []) or []
        if isinstance(item, dict) and item.get("name")
    }
    for index, raw in enumerate(update.regions):
        normalized, rejection = _normalize_page_region_item(raw, index)
        if rejection is not None or normalized is None:
            continue
        current = existing.get(_page_key(normalized.get("name"))) or {}
        requested_ref = str(
            normalized.get("equivalent_to_region_ref") or "").strip()
        if not current:
            return True
        if requested_ref and requested_ref != str(
                current.get("region_ref") or "").strip():
            return True
    return False


def _region_review_rejection(
    host: AutonomousTraversalRuntime,
    update: PageUpdate,
    scene: Optional[ObservedScene],
    history: List[Dict[str, Any]],
    *,
    reason: str,
    review: Optional[Dict[str, Any]] = None,
    review_attempt: int,
) -> str:
    page_name = scene.page_name if scene is not None else update.page_name
    exhausted = review_attempt >= REGION_REVIEW_ATTEMPT_LIMIT
    rejected = {
        "kind": "page_update",
        "index": -1,
        "error_code": (
            "region_review_exhausted" if exhausted
            else "region_review_rejected"
        ),
        "field": "regions",
        "reason": str(reason or "Region review rejected the proposal")[:800],
        "proposed_regions": deepcopy(update.regions),
        "proposed_entries": deepcopy(update.new_entries),
        "review": deepcopy(review) if isinstance(review, dict) else {},
        "frame_id": (
            screenshot_frame_id(scene.screenshot) if scene is not None else ""
        ),
        "review_attempt": review_attempt,
        "review_exhausted": exhausted,
    }
    _update_page_corrections(
        host, page_name, accepted_keys=(), rejected_items=[rejected])
    history.append({
        "kind": "region_review_result",
        "screen": page_name,
        "status": "final_rejected" if exhausted else "rejected",
        "review_attempt": review_attempt,
        "review_attempt_limit": REGION_REVIEW_ATTEMPT_LIMIT,
        "detail": rejected["reason"],
        **({"review": deepcopy(review)} if review else {}),
        "rejection": _rejection_feedback(
            rejected["error_code"],
            rejected["reason"],
            retry_after=(
                "none_region_review_final_rejection" if exhausted
                else "main_agent_resubmits_region_partition"
            ),
            correction=(
                "The Region discussion reached its third Reviewer decision, so "
                "this proposal is finally rejected and cannot be committed."
                if exhausted else
                "Compare the complete Reviewer verdict with the latest screenshot, "
                "then resubmit a complete revised Region partition and explain "
                "which Reviewer points were accepted or disputed."
            ),
        ),
    })
    return rejected["reason"]


def _review_region_proposal(
    host: AutonomousTraversalRuntime,
    update: PageUpdate,
    scene: Optional[ObservedScene],
    screenshot: bytes,
    history: List[Dict[str, Any]],
    *,
    main_agent_reason: str,
) -> tuple[Optional[PageUpdate], str]:
    """Run at most three independent Region reviews for one discussion."""
    if not _region_review_required(host, update):
        return update, ""
    pending_record = (
        (
            host.page_update_corrections.get(
                _page_key(update.page_name), {}) or {}
        ).get("page_update") or {}
    )
    previous_attempt = int(pending_record.get("review_attempt") or 0)
    if pending_record.get("review_exhausted") is True:
        return None, str(
            pending_record.get("reason")
            or "Region review discussion is finally rejected"
        )
    review_attempt = previous_attempt + 1
    previous_review = (
        deepcopy(pending_record.get("review") or {})
        if previous_attempt else {}
    )
    if scene is None:
        return update, ""
    canonical_page = host.protocol_map.canonical_page_name(update.page_name)
    if not canonical_page or _page_key(canonical_page) != _page_key(
            scene.page_name):
        return update, ""
    if not callable(host.region_reviewer):
        reason = "independent Region Reviewer is unavailable"
        return None, _region_review_rejection(
            host, update, scene, history, reason=reason,
            review_attempt=review_attempt,
        )

    referenced_pairs: Dict[tuple[str, str], Dict[str, Any]] = {}
    requested_refs: set[str] = set()
    for raw in update.regions:
        if not isinstance(raw, dict):
            continue
        region_name = str(raw.get("name") or "").strip()
        region_ref = str(
            raw.get("equivalent_to_region_ref") or "").strip()
        if not region_name or not region_ref:
            continue
        key = (_page_key(region_name), region_ref)
        referenced_pairs[key] = {
            "region_name": region_name,
            "region_ref": region_ref,
        }
        requested_refs.add(region_ref)

    all_candidates = _region_group_candidates(host)
    candidates = [
        deepcopy(item) for item in all_candidates
        if str(item.get("region_ref") or "").strip() in requested_refs
    ]
    state = host.region_states.get(_page_key(canonical_page))
    existing_regions = (
        deepcopy(state.snapshot().get("regions") or []) if state else []
    )
    request = {
        "current_screenshot": screenshot,
        "page_name": canonical_page,
        "main_agent_reason": str(main_agent_reason or "").strip(),
        "existing_regions": existing_regions,
        "proposed_regions": deepcopy(update.regions),
        "proposed_entries": deepcopy(update.new_entries),
        "equivalence_candidates": candidates,
        "review_attempt": review_attempt,
        "review_attempt_limit": REGION_REVIEW_ATTEMPT_LIMIT,
        "previous_review": previous_review,
    }
    try:
        result = host.region_reviewer(request)
    except Exception as exc:
        reason = f"Region Reviewer failed: {str(exc)[:500]}"
        return None, _region_review_rejection(
            host, update, scene, history, reason=reason,
            review_attempt=review_attempt,
        )
    if not isinstance(result, dict):
        reason = "Region Reviewer returned a non-object result"
        return None, _region_review_rejection(
            host, update, scene, history, reason=reason,
            review_attempt=review_attempt,
        )

    decision = str(result.get("decision") or "").strip().casefold()
    review_reason = str(result.get("reason") or "").strip()
    partition_issues = result.get("partition_issues")
    checks = result.get("equivalence_checks")
    invalid_review_shape = (
        decision not in {"approve", "reject", "uncertain"}
        or not isinstance(partition_issues, list)
        or not isinstance(checks, list)
        or not review_reason
    )
    if not isinstance(partition_issues, list):
        partition_issues = []
    if not isinstance(checks, list):
        checks = []
    normalized_partition_issues: List[str] = []
    for item in partition_issues:
        issue = str(item).strip() if isinstance(item, str) else ""
        if not issue:
            invalid_review_shape = True
            continue
        normalized_partition_issues.append(issue[:800])

    checked_pairs: Dict[tuple[str, str], Dict[str, Any]] = {}
    invalid_check = False
    for raw in checks:
        if not isinstance(raw, dict):
            invalid_check = True
            continue
        region_name = str(raw.get("region_name") or "").strip()
        region_ref = str(raw.get("region_ref") or "").strip()
        verdict = str(raw.get("verdict") or "").strip().casefold()
        reason = str(raw.get("reason") or "").strip()
        key = (_page_key(region_name), region_ref)
        if (not region_name or not region_ref
                or verdict not in {"same", "different", "uncertain"}
                or not reason or key in checked_pairs):
            invalid_check = True
            continue
        checked_pairs[key] = {
            "region_name": region_name,
            "region_ref": region_ref,
            "verdict": verdict,
            "reason": reason[:800],
        }
    pair_mismatch = set(checked_pairs) != set(referenced_pairs)
    uncertain_equivalence = any(
        item["verdict"] == "uncertain" for item in checked_pairs.values())
    approved = (
        decision == "approve"
        and not normalized_partition_issues
        and not invalid_review_shape
        and not invalid_check
        and not pair_mismatch
        and not uncertain_equivalence
        and bool(review_reason)
    )
    if not approved:
        details: List[str] = []
        details.extend(
            f"partition issue: {item}"
            for item in normalized_partition_issues[:4]
        )
        if invalid_review_shape:
            details.append("Region Reviewer returned an invalid result shape")
        if invalid_check or pair_mismatch:
            details.append("equivalence checks do not match the proposal")
        if uncertain_equivalence:
            details.append("Region equivalence remains uncertain")
        if review_reason:
            details.append(f"Reviewer: {review_reason}")
        reason = "; ".join(details) or "Region Reviewer did not approve"
        return None, _region_review_rejection(
            host, update, scene, history, reason=reason, review=result,
            review_attempt=review_attempt,
        )

    # Approval covers the current complete Region partition, so it supersedes
    # older Region-item corrections even when the Agent renamed a Region.
    # Entry corrections remain independent, and later runtime validation can
    # add fresh Region corrections using the current proposal names.
    resolved_correction_keys = ["page_update"]
    resolved_correction_keys.extend(
        key for key, item in (
            host.page_update_corrections.get(
                _page_key(canonical_page), {}) or {}
        ).items()
        if item.get("kind") == "region"
    )
    _update_page_corrections(
        host, canonical_page,
        accepted_keys=resolved_correction_keys, rejected_items=(),
    )
    reviewed_regions: List[Any] = []
    for raw in update.regions:
        if not isinstance(raw, dict):
            reviewed_regions.append(deepcopy(raw))
            continue
        reviewed = deepcopy(raw)
        region_name = str(reviewed.get("name") or "").strip()
        region_ref = str(
            reviewed.get("equivalent_to_region_ref") or "").strip()
        check = checked_pairs.get((_page_key(region_name), region_ref))
        if check is not None:
            if check["verdict"] == "different":
                reviewed["equivalent_to_region_ref"] = ""
            reviewed["equivalence_reason"] = check["reason"]
        reviewed_regions.append(reviewed)
    reviewed_update = PageUpdate(
        page_name=update.page_name,
        regions=reviewed_regions,
        new_entries=deepcopy(update.new_entries),
    )
    history.append({
        "kind": "region_review_result",
        "screen": canonical_page,
        "status": "accepted",
        "review_attempt": review_attempt,
        "review_attempt_limit": REGION_REVIEW_ATTEMPT_LIMIT,
        "detail": review_reason[:800],
        "review": deepcopy(result),
    })
    return reviewed_update, ""


def _apply_main_agent_page_update(
    host: AutonomousTraversalRuntime,
    update: Optional[PageUpdate],
    scene: Optional[ObservedScene],
    screenshot: bytes,
    history: List[Dict[str, Any]],
    *,
    allow_same_frame_completion: bool = False,
    region_reviewed: bool = False,
) -> str:
    if update is None:
        return ""
    rejected_items: List[Dict[str, Any]] = []
    accepted_regions: List[str] = []
    created_entries: List[Dict[str, str]] = []
    matched_entries: List[Dict[str, str]] = []
    region_equivalence_feedback: List[str] = []
    accepted_correction_keys: set[str] = set()

    def reject_page(error_code: str, reason: str) -> str:
        rejected = {
            "kind": "page_update",
            "index": -1,
            "error_code": error_code,
            "field": "page_name",
            "reason": reason[:300],
        }
        _update_page_corrections(
            host,
            scene.page_name if scene is not None else update.page_name,
            accepted_keys=(),
            rejected_items=[rejected],
        )
        history.append({
            "kind": "page_update_result",
            "screen": scene.page_name if scene is not None else update.page_name,
            "status": "rejected",
            "accepted_regions": [],
            "created_entries": [],
            "rejected_items": [rejected],
        })
        return reason

    if scene is None:
        return reject_page(
            "unregistered_current_page",
            "page_update requires a registered current page",
        )
    canonical_page = host.protocol_map.canonical_page_name(update.page_name)
    if not canonical_page:
        return reject_page(
            "invalid_page_owner",
            f"page_update references an unregistered page: {update.page_name}",
        )
    if _page_key(canonical_page) != _page_key(scene.page_name):
        return reject_page("invalid_page_owner", (
            f"page_update belongs to {canonical_page!r}, but the latest screenshot "
            f"is registered as {scene.page_name!r}"
        ))

    state = _region_state(host, canonical_page)
    frame_id = screenshot_frame_id(screenshot)
    state.observe_frame(frame_id)
    existing_regions = {
        _page_key(region.get("name")): str(region.get("name") or "")
        for region in state.snapshot().get("regions") or []
    }
    existing_region_records = {
        _page_key(region.get("name")): region
        for region in state.snapshot().get("regions") or []
    }
    accepted_region_keys: Dict[str, str] = {}
    rejected_region_keys = set()
    completion_candidates: List[Dict[str, Any]] = []
    raw_entry_region_keys = {
        _page_key(raw.get("region_name"))
        for raw in update.new_entries
        if isinstance(raw, dict) and isinstance(raw.get("region_name"), str)
    }
    preexisting_region_refs = set(host.region_registry.refs)
    preexisting_entry_ids = {
        entry.entry_id for entry in host.entry_ledger.entries
    }
    preexisting_region_names = {
        str(group.get("region_ref") or "").strip(): str(
            (group.get("representative") or {}).get("region_name") or ""
        ).strip()
        for group in host.region_registry.candidates()
        if isinstance(group, dict)
        and isinstance(group.get("representative"), dict)
    }

    for index, raw in enumerate(update.regions):
        normalized, rejection = _normalize_page_region_item(raw, index)
        if rejection is not None:
            rejected_items.append(rejection)
            region_name = rejection.get("region_name")
            if region_name:
                rejected_region_keys.add(_page_key(region_name))
            continue
        assert normalized is not None
        requested_complete = bool(normalized["coverage_complete"])
        region_key = _page_key(normalized["name"])
        existing_region = existing_region_records.get(region_key) or {}
        last_observation_frame = str(
            existing_region.get("last_incomplete_frame_id") or "")
        if (
            requested_complete
            and existing_region
            and not bool(existing_region.get("coverage_complete"))
            and last_observation_frame == frame_id
            and not allow_same_frame_completion
        ):
            rejected_items.append(_page_update_item_rejection(
                "region", index, raw,
                error_code="coverage_same_frame_without_new_evidence",
                field_name="coverage_complete",
                reason=(
                    "This Region was already left incomplete on the same "
                    "byte-identical frame. No distinct visual frame has been "
                    "observed since then, so coverage_complete=true was not "
                    "accepted. Obtain a new visual observation and reassess."
                ),
            ))
            rejected_region_keys.add(region_key)
            continue
        requested_region_ref = str(
            normalized.get("equivalent_to_region_ref") or "").strip()
        if (requested_region_ref
                and requested_region_ref not in preexisting_region_refs):
            rejected_items.append(_page_update_item_rejection(
                "region", index, raw,
                error_code="invalid_region_ref",
                field_name="equivalent_to_region_ref",
                reason=(
                    "equivalent_to_region_ref must cite a Region candidate "
                    "that existed before this page_update"
                ),
            ))
            rejected_region_keys.add(region_key)
            continue
        canonical_region_name = preexisting_region_names.get(
            requested_region_ref, "")
        existing_region_ref = str(
            existing_region.get("region_ref") or "").strip()
        all_pending_region_reviews = {
            key: item
            for key, item in (
                host.page_update_corrections.get(
                    _page_key(canonical_page), {}) or {}
            ).items()
            if item.get("error_code") == "region_equivalence_review_required"
        }
        pending_reviews_for_ref = {
            key: item for key, item in all_pending_region_reviews.items()
            if requested_region_ref
            and str(item.get("region_ref") or "").strip()
            == requested_region_ref
        }
        pending_reviews_for_name = {
            key: item for key, item in all_pending_region_reviews.items()
            if _page_key(item.get("region_name")) == region_key
        }
        is_new_region_binding = (
            bool(requested_region_ref)
            and existing_region_ref != requested_region_ref
        )
        if (
            is_new_region_binding
            and not region_reviewed
            and not pending_reviews_for_ref
        ):
            rejected = _page_update_item_rejection(
                "region", index, raw,
                error_code="region_equivalence_review_required",
                field_name="equivalent_to_region_ref",
                reason=(
                    f"The proposed binding to {requested_region_ref} "
                    f"({canonical_region_name!r}) is a new shared Region "
                    "relationship and has not been committed. Reassess the "
                    "current visible components against that candidate in the "
                    "focused Region-equivalence review; screen position or "
                    "container role is not equivalence evidence."
                ),
            )
            rejected["region_ref"] = requested_region_ref
            if canonical_region_name:
                rejected["canonical_name"] = canonical_region_name
            rejected_items.append(rejected)
            rejected_region_keys.add(region_key)
            continue
        if (
            requested_region_ref
            and canonical_region_name
            and region_key != _page_key(canonical_region_name)
            and not region_reviewed
        ):
            rejected = _page_update_item_rejection(
                "region", index, raw,
                error_code=(
                    "region_equivalence_review_required"
                    if pending_reviews_for_ref
                    else "region_canonical_name_conflict"
                ),
                field_name="name",
                reason=(
                    f"Region {normalized['name']!r} cites "
                    f"{requested_region_ref}, whose canonical name is "
                    f"{canonical_region_name!r}. This is an unresolved "
                    "Region-identity decision, not a request to rename merely "
                    "to satisfy the schema. Reuse the canonical name only when "
                    "the focused component comparison says they are the same; "
                    "otherwise keep the distinct name and leave "
                    "equivalent_to_region_ref empty."
                ),
            )
            if pending_reviews_for_ref:
                rejected["region_ref"] = requested_region_ref
                rejected["canonical_name"] = canonical_region_name
            rejected_items.append(rejected)
            rejected_region_keys.add(region_key)
            continue
        applied = dict(normalized)
        applied.pop("equivalent_to_region_ref", None)
        applied["region_ref"] = (
            requested_region_ref
            or str(existing_region.get("region_ref") or "")
        )
        if requested_complete and region_key in raw_entry_region_keys:
            applied["coverage_complete"] = False
        try:
            updated_name = state.apply_agent_update(
                [applied], frame_id=frame_id)[0]
        except (RegionProtocolError, ValueError) as exc:
            rejected_items.append(_page_update_item_rejection(
                "region", index, raw, error_code="region_update_rejected",
                field_name="", reason=str(exc)))
            rejected_region_keys.add(region_key)
            continue
        deferred_frames = host.entry_review_deferred_frames.get(
            _page_key(canonical_page), {})
        if (requested_complete
                and deferred_frames.get(region_key)
                and deferred_frames.get(region_key) != frame_id):
            deferred_frames.pop(region_key, None)
            if not deferred_frames:
                host.entry_review_deferred_frames.pop(
                    _page_key(canonical_page), None)
        accepted_regions.append(updated_name)
        accepted_region_keys[region_key] = updated_name
        try:
            region_ref, merged_old_ref = host.region_registry.bind(
                page_name=canonical_page,
                region_name=updated_name,
                summary=str(normalized.get("summary") or ""),
                equivalent_to_region_ref=requested_region_ref,
                reason=str(normalized.get("equivalence_reason") or ""),
            )
            state.set_region_ref(
                updated_name,
                region_ref,
                reason=str(normalized.get("equivalence_reason") or ""),
            )
            if merged_old_ref:
                for region_state in host.region_states.values():
                    region_state.remap_region_ref(
                        merged_old_ref, region_ref)
        except (RegionProtocolError, ValueError) as exc:
            rejected_items.append(_page_update_item_rejection(
                "region", index, raw,
                error_code="region_group_binding_rejected",
                field_name="equivalent_to_region_ref",
                reason=str(exc),
            ))
            rejected_region_keys.add(region_key)
            continue
        accepted_correction_keys.add(f"region:{region_key}")
        resolved_region_reviews = (
            pending_reviews_for_ref if requested_region_ref
            else pending_reviews_for_name
        )
        for correction_key in resolved_region_reviews:
            accepted_correction_keys.add(correction_key)
        if resolved_region_reviews:
            review = next(iter(resolved_region_reviews.values()))
            candidate_ref = str(review.get("region_ref") or "").strip()
            candidate_name = str(review.get("canonical_name") or "").strip()
            reason = str(normalized.get("equivalence_reason") or "").strip()
            if requested_region_ref:
                message = (
                    f"Region comparison resolved: {updated_name!r} was confirmed "
                    f"equivalent to {candidate_ref} ({candidate_name!r}) and the "
                    "shared Region relationship was committed."
                )
            else:
                message = (
                    f"Region comparison resolved: {updated_name!r} remains "
                    f"distinct from {candidate_ref} ({candidate_name!r}) and was "
                    "recorded as an independent Region."
                )
            if reason:
                message += f" Agent reason: {reason}"
            region_equivalence_feedback.append(message[:800])
        if requested_complete and region_key in raw_entry_region_keys:
            completion_candidates.append({
                "index": index, "name": updated_name, "key": region_key,
            })

    snapshot = state.snapshot()
    updated_regions = [
        region for region in snapshot.get("regions") or []
        if _page_key(region.get("name")) in accepted_region_keys
    ]
    if updated_regions:
        host.protocol_map.upsert_regions(canonical_page, updated_regions)

    source_state_id = _page_state_id(host, canonical_page)
    regions_with_rejected_entries = set()
    for index, raw in enumerate(update.new_entries):
        normalized, rejection = _normalize_new_entry_item(raw, index)
        if rejection is not None:
            rejected_items.append(rejection)
            region_name = rejection.get("region_name")
            if region_name:
                regions_with_rejected_entries.add(_page_key(region_name))
            continue
        assert normalized is not None
        region_name = str(normalized["region_name"])
        region_key = _page_key(region_name)
        equivalent_to_entry_id = str(
            normalized.get("equivalent_to_entry_id") or "").strip()
        if (equivalent_to_entry_id
                and equivalent_to_entry_id not in preexisting_entry_ids):
            rejected_items.append(_page_update_item_rejection(
                "new_entry", index, raw,
                error_code="invalid_entry_ref",
                field_name="equivalent_to_entry_id",
                reason=(
                    "equivalent_to_entry_id must cite a verified entry candidate "
                    "that existed before this page_update"),
            ))
            regions_with_rejected_entries.add(region_key)
            continue
        region_is_available = (
            region_key in accepted_region_keys
            or (
                region_key in existing_regions
                and region_key not in rejected_region_keys
            )
        )
        if not region_is_available:
            rejected_items.append(_page_update_item_rejection(
                "new_entry", index, raw,
                error_code="unknown_region_reference",
                field_name="region_name",
                reason="region_name must reference an existing or accepted Region",
            ))
            regions_with_rejected_entries.add(region_key)
            continue
        canonical_region_name = (
            accepted_region_keys.get(region_key)
            or existing_regions.get(region_key)
            or region_name
        )
        try:
            delta = host.entry_ledger.record_agent_update(
                page_name=canonical_page,
                region_name=canonical_region_name,
                frame_id=frame_id,
                observations=[normalized],
                source_state_id=source_state_id,
            )
        except (KeyError, ValueError) as exc:
            rejected_items.append(_page_update_item_rejection(
                "new_entry", index, raw, error_code="entry_update_rejected",
                field_name="", reason=str(exc)))
            regions_with_rejected_entries.add(region_key)
            continue
        for entry_id in delta.added:
            entry = host.entry_ledger.get(entry_id)
            created_entries.append({
                "entry_id": entry.entry_id,
                "target": entry.target,
                "region_name": entry.region_name,
            })
        for entry_id in delta.matched:
            if any(item["entry_id"] == entry_id for item in matched_entries):
                continue
            entry = host.entry_ledger.get(entry_id)
            matched_entries.append({
                "entry_id": entry.entry_id,
                "target": entry.target,
                "region_name": entry.region_name,
                "match": "duplicate_entry_exact",
            })
        accepted_correction_keys.add(
            f"entry:{region_key}:{_page_key(normalized['target'])}")

    for candidate in completion_candidates:
        if candidate["key"] in regions_with_rejected_entries:
            rejected_items.append({
                "kind": "region",
                "index": candidate["index"],
                "region_name": candidate["name"],
                "error_code": "coverage_completion_deferred",
                "field": "coverage_complete",
                "reason": (
                    "coverage_complete deferred because an entry for this "
                    "Region was rejected"
                ),
            })
        else:
            state.set_coverage_complete(candidate["name"], True)

    if accepted_region_keys:
        snapshot = state.snapshot()
        host.protocol_map.upsert_regions(canonical_page, [
            region for region in snapshot.get("regions") or []
            if _page_key(region.get("name")) in accepted_region_keys
        ])
    if created_entries:
        _record_agent_inferred_edges(host)
    scope_delta = _apply_target_edge_scope(host)

    accepted_regions = list(dict.fromkeys(accepted_regions))
    if rejected_items:
        status = "partial" if accepted_regions or created_entries else "rejected"
    else:
        status = "accepted"
    completed_resurvey = None
    if accepted_regions:
        completed_resurvey = host.pending_page_resurveys.pop(
            _page_key(canonical_page), None)
    _update_page_corrections(
        host,
        canonical_page,
        accepted_keys=accepted_correction_keys,
        rejected_items=rejected_items,
    )
    history.append({
        "kind": "page_update_result",
        "screen": canonical_page,
        "status": status,
        "accepted_regions": accepted_regions,
        "created_entries": created_entries,
        **({"matched_entries": matched_entries} if matched_entries else {}),
        "rejected_items": rejected_items,
        **({"feedback": " ".join(region_equivalence_feedback)}
           if region_equivalence_feedback else {}),
        **({"completed_resurvey": completed_resurvey}
           if completed_resurvey else {}),
        **({"target_edge_scope": scope_delta} if scope_delta else {}),
    })
    return ""


def _entry_review_key(item: Dict[str, Any]) -> tuple[str, str]:
    return (
        _page_key(item.get("region_name")),
        _page_key(item.get("target")),
    )


def _current_entry_review_record(
    history: Sequence[Dict[str, Any]],
    *,
    page_name: str,
    frame_id: str,
) -> Optional[Dict[str, Any]]:
    """Return the latest same-frame review with unresolved deferred entries."""
    review_index = -1
    review: Optional[Dict[str, Any]] = None
    for index in range(len(history) - 1, -1, -1):
        record = history[index]
        if (
            record.get("kind") == "entry_review_result"
            and record.get("status") == "accepted"
            and _page_key(record.get("screen")) == _page_key(page_name)
            and str(record.get("frame_id") or "") == str(frame_id or "")
            and record.get("deferred")
        ):
            review_index = index
            review = record
            break
    if review is None:
        return None
    resolved_keys = set()
    for record in history[review_index + 1:]:
        if (
            record.get("kind") != "tool"
            or record.get("tool_name") != "review_entry_record"
        ):
            continue
        result = record.get("tool_result")
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict):
            continue
        if (
            str(data.get("review_frame_id") or "") != str(frame_id or "")
            or _page_key(data.get("page_name")) != _page_key(page_name)
        ):
            continue
        resolved_keys.update(
            _entry_review_key(item)
            for item in data.get("dropped_deferred_entries") or []
            if isinstance(item, dict)
        )
    pending = [
        deepcopy(item) for item in review.get("deferred") or []
        if isinstance(item, dict)
        and _entry_review_key(item) not in resolved_keys
    ]
    if not pending:
        return None
    current = deepcopy(review)
    current["deferred"] = pending
    return current


def _review_entry_record(
    host: AutonomousTraversalRuntime,
    arguments: Dict[str, Any],
    screenshot: bytes,
    history: Sequence[Dict[str, Any]],
) -> ToolEvidence:
    page_name = host.protocol_map.current_page
    frame_id = screenshot_frame_id(screenshot)
    review = _current_entry_review_record(
        history, page_name=page_name, frame_id=frame_id)
    if review is None:
        return ToolEvidence("unavailable", {
            "feedback": (
                "当前 Page 和截图没有可检查或纠正的 Entry Reviewer 临时延期记录；"
                "正式入口和图账本未修改。"
            ),
        })
    operation = str(arguments.get("operation") or "").strip().casefold()
    reason = str(arguments.get("reason") or "").strip()
    requested = arguments.get("drop_deferred_entries")
    if operation not in {"inspect", "correct"} or not reason:
        return ToolEvidence("invalid_arguments", {
            "feedback": "operation 必须为 inspect/correct，且 reason 不能为空。",
        })
    if not isinstance(requested, list) or not all(
            isinstance(item, dict) for item in requested):
        return ToolEvidence("invalid_arguments", {
            "feedback": "drop_deferred_entries 必须是精确 Region/target 对的数组。",
        })
    normalized_requested = []
    for item in requested:
        region_name = str(item.get("region_name") or "").strip()
        target = str(item.get("target") or "").strip()
        if not region_name or not target:
            return ToolEvidence("invalid_arguments", {
                "feedback": "每个待丢弃项都必须提供非空 region_name 和 target。",
            })
        normalized_requested.append({
            "region_name": region_name,
            "target": target,
        })
    if operation == "inspect" and normalized_requested:
        return ToolEvidence("invalid_arguments", {
            "feedback": "inspect 不修改记录，drop_deferred_entries 必须为空。",
        })
    if operation == "correct" and not normalized_requested:
        return ToolEvidence("invalid_arguments", {
            "feedback": "correct 至少需要一个精确的 deferred entry。",
        })
    pending_by_key = {
        _entry_review_key(item): deepcopy(item)
        for item in review.get("deferred") or []
        if isinstance(item, dict)
    }
    requested_keys = [_entry_review_key(item) for item in normalized_requested]
    if len(set(requested_keys)) != len(requested_keys):
        return ToolEvidence("invalid_arguments", {
            "feedback": "drop_deferred_entries 不能重复引用同一候选。",
        })
    unknown = [
        item for item, key in zip(normalized_requested, requested_keys)
        if key not in pending_by_key
    ]
    if unknown:
        return ToolEvidence("invalid_arguments", {
            "feedback": (
                "只能纠正当前同截图 Reviewer 记录中的精确 deferred entry；"
                f"以下项不在该记录中：{unknown}"
            ),
        })
    dropped = (
        [pending_by_key[key] for key in requested_keys]
        if operation == "correct" else []
    )
    dropped_keys = set(requested_keys) if operation == "correct" else set()
    remaining = [
        deepcopy(item) for key, item in pending_by_key.items()
        if key not in dropped_keys
    ]
    if operation == "correct":
        explicit_deferred_regions = {
            _page_key(name) for name in review.get("deferred_regions") or []
        }
        page_frames = host.entry_review_deferred_frames.get(
            _page_key(page_name), {})
        affected_region_keys = {
            _page_key(item.get("region_name")) for item in dropped
        }
        remaining_region_keys = {
            _page_key(item.get("region_name")) for item in remaining
        }
        for region_key in affected_region_keys:
            if (
                region_key not in remaining_region_keys
                and region_key not in explicit_deferred_regions
                and page_frames.get(region_key) == frame_id
            ):
                page_frames.pop(region_key, None)
        if not page_frames:
            host.entry_review_deferred_frames.pop(
                _page_key(page_name), None)
    def render(items: Sequence[Dict[str, Any]]) -> str:
        return "；".join(
            f"{item.get('region_name')} / {item.get('target')}"
            for item in items
        ) or "无"
    feedback = (
        "已读取最近一次同截图 Entry Reviewer 临时记录。"
        if operation == "inspect" else
        "已从临时 Reviewer 延期记录中丢弃主 Agent 明确纠正的候选；"
        "正式 Entry、Page、Region 和图边均未删除或改写。"
    )
    feedback += (
        f" 已丢弃：{render(dropped)}。仍延期：{render(remaining)}。"
        f" Reviewer 原始理由：{str(review.get('reviewer_reason') or '').strip()}"
    )
    return ToolEvidence(
        "inspected" if operation == "inspect" else "corrected",
        {
            "page_name": page_name,
            "review_frame_id": frame_id,
            "deferred_entries": deepcopy(review.get("deferred") or []),
            "deferred_regions": deepcopy(
                review.get("deferred_regions") or []),
            "reason_consistent": review.get("reason_consistent"),
            "reviewer_reason": str(
                review.get("reviewer_reason") or "").strip(),
            "dropped_deferred_entries": dropped,
            "remaining_deferred_entries": remaining,
            "formal_graph_unchanged": True,
            "reason": reason,
            "feedback": feedback,
        },
    )


def _stage_main_agent_page_update(
    host: AutonomousTraversalRuntime,
    update: PageUpdate,
    scene: Optional[ObservedScene],
    screenshot: bytes,
    history: List[Dict[str, Any]],
    *,
    allow_same_frame_completion: bool = False,
    region_reviewed: bool = False,
    main_agent_reason: str = "",
) -> str:
    """Write Region facts now but hold proposed entries for one focused review."""
    candidate_region_keys = {
        _page_key(item.get("region_name"))
        for item in update.new_entries
        if isinstance(item, dict)
        and str(item.get("region_name") or "").strip()
        and str(item.get("target") or "").strip()
    }
    staged_regions: List[Any] = []
    for raw in update.regions:
        if not isinstance(raw, dict):
            staged_regions.append(deepcopy(raw))
            continue
        staged = deepcopy(raw)
        if _page_key(staged.get("name")) in candidate_region_keys:
            staged["coverage_complete"] = False
        staged_regions.append(staged)
    issue = _apply_main_agent_page_update(
        host,
        PageUpdate(
            page_name=update.page_name,
            regions=staged_regions,
            new_entries=[],
        ),
        scene,
        screenshot,
        history,
        allow_same_frame_completion=allow_same_frame_completion,
        region_reviewed=region_reviewed,
    )
    if issue or scene is None:
        return issue
    candidates = [
        deepcopy(item) for item in update.new_entries
        if isinstance(item, dict)
        and str(item.get("target") or "").strip()
        and str(item.get("region_name") or "").strip()
    ]
    if not candidates:
        return ""
    host.pending_entry_review = {
        "page_name": scene.page_name,
        "frame_id": screenshot_frame_id(screenshot),
        "regions": deepcopy(update.regions),
        "candidates": candidates,
        "main_agent_reason": str(main_agent_reason or "").strip(),
    }
    history.append({
        "kind": "entry_review_pending",
        "screen": scene.page_name,
        "outcome": "candidates_not_registered",
        "candidates": [{
            "region_name": item.get("region_name"),
            "target": item.get("target"),
        } for item in candidates],
        "detail": (
            "Region facts were recorded, but proposed entries await one "
            "independent Entry Reviewer call before IDs or tasks are created."
        ),
    })
    return ""


def _apply_entry_review(
    host: AutonomousTraversalRuntime,
    review: Optional[EntryReview],
    scene: Optional[ObservedScene],
    screenshot: bytes,
    history: List[Dict[str, Any]],
    *,
    reviewer_reason: str = "",
    reason_consistent: Optional[bool] = None,
) -> str:
    pending = host.pending_entry_review
    if not isinstance(pending, dict):
        return ""

    def reject(reason: str) -> str:
        history.append({
            "kind": "entry_review_result",
            "screen": scene.page_name if scene is not None else "",
            "status": "rejected",
            "detail": reason,
            "rejection": _rejection_feedback(
                "entry_review_invalid",
                reason,
                retry_after="candidate_selection_uses_exact_region_and_target",
                correction=(
                    "Select only exact Region and target pairs from "
                    "pending_entry_review.candidates for retained or deferred "
                    "items; return empty arrays when neither applies."
                ),
            ),
        })
        return reason

    if review is None:
        return reject("entry_review is required for the pending candidates")
    if scene is None:
        return reject("entry review requires a registered current Page")
    pending_page = str(pending.get("page_name") or "").strip()
    if _page_key(scene.page_name) != _page_key(pending_page):
        return reject(
            f"entry candidates belong to {pending_page!r}, but the current "
            f"Page is {scene.page_name!r}"
        )
    candidates = [
        item for item in pending.get("candidates") or []
        if isinstance(item, dict)
    ]
    candidate_keys = {_entry_review_key(item) for item in candidates}
    selected_keys = {
        _entry_review_key(item) for item in review.independent_entries
    }
    selected_keys.update(
        _entry_review_key(item) for item in review.missed_entries
        if _entry_review_key(item) in candidate_keys
    )
    deferred_keys = {
        _entry_review_key(item) for item in review.deferred_entries
    }
    unknown = sorted((selected_keys | deferred_keys) - candidate_keys)
    if unknown:
        return reject(
            "entry_review selected Region/target pairs that were not in the "
            f"pending candidates: {unknown[:4]}"
        )
    overlap = sorted(selected_keys & deferred_keys)
    if overlap:
        return reject(
            "entry_review cannot both retain and defer the same candidates: "
            f"{overlap[:4]}"
        )
    selected = [
        deepcopy(item) for item in candidates
        if _entry_review_key(item) in selected_keys
    ]
    known_region_keys = {
        _page_key(item.get("name"))
        for item in pending.get("regions") or []
        if isinstance(item, dict) and item.get("name")
    }
    deferred_region_names = [
        str(name).strip() for name in review.deferred_regions
        if str(name).strip()
    ]
    unknown_deferred_regions = sorted({
        name for name in deferred_region_names
        if _page_key(name) not in known_region_keys
    })
    if unknown_deferred_regions:
        return reject(
            "entry_review deferred Regions that were not exposed for this "
            f"review: {unknown_deferred_regions[:4]}"
        )
    missed_by_key = {
        _entry_review_key(item): deepcopy(item)
        for item in review.missed_entries
        if _entry_review_key(item) not in candidate_keys
    }
    unknown_regions = sorted({
        str(item.get("region_name") or "")
        for item in missed_by_key.values()
        if _page_key(item.get("region_name")) not in known_region_keys
    })
    if unknown_regions:
        return reject(
            "entry_review added entries under Regions that were not exposed "
            f"for this review: {unknown_regions[:4]}"
        )
    missed = list(missed_by_key.values())
    deferred = [
        {
            "region_name": item.get("region_name"),
            "target": item.get("target"),
        }
        for item in candidates
        if _entry_review_key(item) in deferred_keys
    ]
    dropped = [
        {
            "region_name": item.get("region_name"),
            "target": item.get("target"),
        }
        for item in candidates
        if (_entry_review_key(item) not in selected_keys
            and _entry_review_key(item) not in deferred_keys)
    ]
    deferred_region_keys = {
        _page_key(item.get("region_name")) for item in deferred
    }
    deferred_region_keys.update(
        _page_key(name) for name in deferred_region_names
    )
    frame_id = screenshot_frame_id(screenshot)
    deferred_frames = host.entry_review_deferred_frames.setdefault(
        _page_key(pending_page), {})
    for region_key in deferred_region_keys:
        deferred_frames[region_key] = frame_id
    same_frame_deferred_keys = {
        region_key for region_key, deferred_frame_id
        in deferred_frames.items()
        if deferred_frame_id == frame_id
    }
    reviewed_regions: List[Any] = []
    for raw in pending.get("regions") or []:
        if not isinstance(raw, dict):
            reviewed_regions.append(deepcopy(raw))
            continue
        region = deepcopy(raw)
        if _page_key(region.get("name")) in same_frame_deferred_keys:
            region["coverage_complete"] = False
        reviewed_regions.append(region)
    update = PageUpdate(
        page_name=pending_page,
        regions=reviewed_regions,
        new_entries=[*selected, *missed],
    )
    issue = _apply_main_agent_page_update(
        host,
        update,
        scene,
        screenshot,
        history,
        allow_same_frame_completion=True,
    )
    if issue:
        return issue
    for raw in reviewed_regions:
        if not isinstance(raw, dict):
            continue
        region_key = _page_key(raw.get("name"))
        if (region_key not in deferred_region_keys
                and deferred_frames.get(region_key) != frame_id):
            deferred_frames.pop(region_key, None)
    if not deferred_frames:
        host.entry_review_deferred_frames.pop(
            _page_key(pending_page), None)
    host.pending_entry_review = None
    review_detail = (
        f"Entry Reviewer kept {len(selected)} independent function entr"
        f"{'y' if len(selected) == 1 else 'ies'} and dropped "
        f"{len(dropped)} internal or non-expanding controls, deferred "
        f"{len(deferred)} visually unresolved candidates and "
        f"{len(deferred_region_names)} visually unresolved Regions, and "
        f"added {len(missed)} visible entries omitted by the survey."
    )
    if str(reviewer_reason or "").strip():
        review_detail += f" Reviewer reason: {str(reviewer_reason).strip()}"
    history.append({
        "kind": "entry_review_result",
        "screen": scene.page_name,
        "frame_id": frame_id,
        "status": "accepted",
        "kept": [{
            "region_name": item.get("region_name"),
            "target": item.get("target"),
        } for item in selected],
        "added": [{
            "region_name": item.get("region_name"),
            "target": item.get("target"),
        } for item in missed],
        "dropped": dropped,
        "deferred": deferred,
        "deferred_regions": deferred_region_names,
        "detail": review_detail,
        "reason_consistent": reason_consistent,
        "reviewer_reason": str(reviewer_reason or "").strip(),
    })
    return ""


def _review_pending_entries(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    history: List[Dict[str, Any]],
) -> str:
    """Replace the main review turn with one stateless Entry Reviewer call."""
    pending = host.pending_entry_review
    if not isinstance(pending, dict):
        return ""
    reviewer = host.entry_reviewer
    if not callable(reviewer):
        reason = "independent Entry Reviewer is unavailable"
        history.append({
            "kind": "entry_review_result",
            "screen": str(pending.get("page_name") or ""),
            "status": "rejected",
            "detail": reason,
            "rejection": _rejection_feedback(
                "entry_reviewer_unavailable",
                reason,
                retry_after="entry_reviewer_is_available",
            ),
        })
        return reason
    request = {
        "current_screenshot": screenshot,
        "page_name": pending.get("page_name") or "",
        "main_agent_reason": pending.get("main_agent_reason") or "",
        "regions": deepcopy(list(pending.get("regions") or [])),
        "candidates": deepcopy(list(pending.get("candidates") or [])),
        "known_entries": [
            {
                "entry_id": entry.entry_id,
                "region_name": entry.region_name,
                "target": entry.target,
            }
            for entry in host.entry_ledger.entries
            if _page_key(entry.page_name) == _page_key(pending.get("page_name"))
        ],
    }
    try:
        payload = reviewer(request)
    except Exception as exc:
        reason = f"independent Entry Reviewer failed: {str(exc)[:400]}"
        history.append({
            "kind": "entry_review_result",
            "screen": str(pending.get("page_name") or ""),
            "status": "rejected",
            "detail": reason,
            "rejection": _rejection_feedback(
                "entry_reviewer_failed",
                reason,
                retry_after="entry_reviewer_returns_valid_output",
            ),
        })
        return reason
    review, parse_issue = _parse_entry_review({
        "independent_entries": payload.get("independent_entries"),
        "missed_entries": payload.get("missed_entries"),
        "deferred_entries": payload.get("deferred_entries"),
        "deferred_regions": payload.get("deferred_regions"),
    } if isinstance(payload, dict) else payload)
    if parse_issue:
        return _apply_entry_review(host, None, None, screenshot, history)
    page_name = str(pending.get("page_name") or "").strip()
    scene = ObservedScene(
        state_id=_page_state_id(host, page_name),
        screenshot=screenshot,
        page_name=page_name,
        summary="",
        is_new=False,
    )
    return _apply_entry_review(
        host,
        review,
        scene,
        screenshot,
        history,
        reviewer_reason=str(payload.get("reason") or ""),
        reason_consistent=bool(payload.get("reason_consistent")),
    )


def _dispatch_tool_call(
    host: AutonomousTraversalRuntime,
    turn: AutonomousTurn,
    screenshot: bytes,
    screen_name: str,
    history: List[Dict[str, Any]],
    *,
    page_identity_context: Optional[Dict[str, Any]] = None,
) -> None:
    decision = turn.decision
    feedback = (
        host.identity_feedback if decision.tool_name == "page_identity" else None
    )
    if decision.tool_name == "reuse_entry_result":
        evidence = _reuse_entry_result(host, decision.tool_arguments)
    elif decision.tool_name == "review_entry_record":
        evidence = _review_entry_record(
            host,
            decision.tool_arguments,
            screenshot,
            history,
        )
    else:
        evidence = host.protocol_map.call_tool(
            decision.tool_name,
            decision.tool_arguments,
            screenshot,
            page_identity_resolver=host.identity_resolver,
            identity_feedback=feedback,
            page_identity_context=page_identity_context,
        )
    pending_review = evidence.status in {"known", "new"}
    if decision.tool_name == "report_record_error":
        current_page = host.protocol_map.current_page or screen_name
        evidence.data["current_page_unchanged"] = current_page
        if (
            str(decision.tool_arguments.get("kind") or "")
            .strip().casefold() == "page_identity"
        ):
            challenge_context = dict(page_identity_context or {})
            challenge_context["page_identity_dispute"] = {
                "framework_current_page": current_page,
                "observed_problem": str(
                    decision.tool_arguments.get("observed_problem") or ""),
            }
            recent_action = _latest_gui_action_context(history)
            if recent_action:
                challenge_context["recent_action"] = recent_action
            identity_arguments = {
                "suspected_pages": list(host.protocol_map.pages),
                "proposed_new_name": (
                    turn.screen_name
                    if _page_key(turn.screen_name) != _page_key(current_page)
                    else ""
                ),
                "reason": str(
                    decision.tool_arguments.get("observed_problem") or ""
                ),
            }
            identity_evidence = host.protocol_map.call_tool(
                "page_identity",
                identity_arguments,
                screenshot,
                page_identity_resolver=host.identity_resolver,
                page_identity_context=challenge_context,
            )
            identity_pending = identity_evidence.status in {"known", "new"}
            evidence.data["identity_review"] = {
                "status": identity_evidence.status,
                "data": dict(identity_evidence.data),
                "pending_review": identity_pending,
            }
            specialist_feedback = _page_identity_feedback(
                identity_evidence.status,
                identity_evidence.data,
                pending_review=identity_pending,
            )
            evidence.data["feedback"] = (
                str(evidence.data.get("feedback") or "").strip()
                + " " + specialist_feedback
            ).strip()
            pending_review = identity_pending
            if identity_pending:
                host.pending_page_identity = PendingPageIdentity(
                    status=identity_evidence.status,
                    data=dict(identity_evidence.data),
                    arguments=identity_arguments,
                )
    if decision.tool_name == "page_identity":
        host.identity_feedback = None
        evidence.data["feedback"] = _page_identity_feedback(
            evidence.status,
            evidence.data,
            pending_review=evidence.status in {"known", "new"},
        )
        if evidence.status in {"known", "new"}:
            host.pending_page_identity = PendingPageIdentity(
                status=evidence.status,
                data=dict(evidence.data),
                arguments=dict(decision.tool_arguments),
            )
    host.tool_images = list(evidence.images)
    host.tool_image_labels = list(evidence.image_labels)
    history.append({
        "kind": "tool",
        "screen": screen_name,
        "frame_id": screenshot_frame_id(screenshot),
        "tool_name": decision.tool_name,
        "tool_arguments": dict(decision.tool_arguments),
        "tool_result": {
            "status": evidence.status,
            "data": evidence.data,
            "attached_images": list(evidence.image_labels),
            "pending_review": pending_review,
        },
        "exploration_task": (
            asdict(host.exploration_task) if host.exploration_task else None),
        "exploration_task_id": (
            host.exploration_task.task_id if host.exploration_task else ""),
        "task_progress": asdict(turn.task_progress),
        "loop_assessment": asdict(turn.loop_assessment),
        "outcome": evidence.status,
    })


def _reuse_entry_result(
    host: AutonomousTraversalRuntime,
    arguments: Dict[str, Any],
) -> ToolEvidence:
    """Apply one exact, Agent-authored entry-equivalence proposal."""
    entry_id = str(arguments.get("entry_id") or "").strip()
    representative_id = str(
        arguments.get("representative_entry_id") or "").strip()
    reason = str(arguments.get("reason") or "").strip()
    task = host.exploration_task
    if (task is None or task.task_type != "explore_entry"
            or not task.entry_id):
        return ToolEvidence("rejected", {
            "feedback": (
                "No exact explore_entry task is active, so no entry result was "
                "reused. Continue the current task."
            ),
        })
    if entry_id != task.entry_id:
        return ToolEvidence("rejected", {
            "feedback": (
                f"The active task is {task.entry_id}, not {entry_id or '<empty>'}. "
                "Reuse can update only the exact dispatched entry."
            ),
        })
    try:
        current = host.entry_ledger.get(entry_id)
    except KeyError as exc:
        return ToolEvidence("rejected", {"feedback": str(exc)})
    candidate_ids = {
        str(item.get("entry_id") or "")
        for item in _entry_equivalence_candidates(host, current)
    }
    if representative_id not in candidate_ids:
        return ToolEvidence("rejected", {
            "feedback": (
                f"{representative_id or '<empty>'} is not one of the current "
                "shared-Region candidates. Directly explore this entry or cite "
                "one candidate shown in the task."
            ),
        })
    if not reason:
        return ToolEvidence("rejected", {
            "feedback": (
                "No semantic-equivalence reason was supplied. Compare the visible "
                "control and the candidate's recent real results, then explain "
                "why the outcome is stable or explore it directly."
            ),
        })
    try:
        record = host.entry_ledger.declare_equivalence(
            entry_id,
            representative_entry_id=representative_id,
            reason=reason,
        )
    except (KeyError, ValueError) as exc:
        return ToolEvidence("rejected", {
            "feedback": f"Entry result was not reused: {str(exc)[:500]}",
        })
    _record_agent_inferred_edges(host)
    destination = record.destination_page or "the representative result"
    return ToolEvidence("accepted", {
        "feedback": (
            f"The current entry was linked to the cited verified entry because "
            f"the Agent judged its semantics stable. Its inferred destination is "
            f"{destination}. No GUI action was executed."
        ),
    })


def _pixel_point(screenshot: bytes, point_1000: Sequence[float]) -> List[int]:
    width, height = Image.open(io.BytesIO(screenshot)).size
    return [
        round(float(point_1000[0]) * max(0, width - 1) / 1000.0),
        round(float(point_1000[1]) * max(0, height - 1) / 1000.0),
    ]


def _is_android(host: AutonomousTraversalRuntime) -> bool:
    return platform_is_android(host.platform)


def _handle_outside_target_app(
    host: AutonomousTraversalRuntime,
    pending: Optional[PendingAction],
    history: List[Dict[str, Any]],
) -> tuple[str, Optional[Dict[str, Any]]]:
    """Keep external Android frames out of the map and recover an executed entry."""
    if not _is_android(host):
        return "inside", None
    verdicts: List[Optional[bool]] = []
    for _attempt in range(2):
        try:
            verdicts.append(is_app_foreground(host.env, host.app_name))
        except Exception:
            verdicts.append(None)
        if verdicts[-1] is True:
            return "inside", None
    stop_reason = (
        "left_target_app" if any(item is False for item in verdicts)
        else "focus_unknown"
    )
    detail = (
        f"Android foreground ownership is outside target app {host.app_name!r}; "
        "the visible system/other-app frame was not registered."
        if stop_reason == "left_target_app"
        else (
            "Android foreground ownership was unavailable after two system "
            "queries; the visible frame was not registered."
        )
    )
    if pending is not None:
        evidence = dict(pending.evidence)
        evidence["app_scope_violation"] = {
            "status": stop_reason,
            "foreground_verdicts": verdicts,
        }
        semantic_terminal = stop_reason == "left_target_app"
        if semantic_terminal:
            evidence["semantic_only_terminal"] = True
        host.graph.update_action_event(
            pending.event_index,
            target="",
            outcome=stop_reason,
            detail=detail,
            landing_verified=semantic_terminal,
            target_page_name="",
            committed=semantic_terminal,
            evidence=evidence,
        )
        if 0 <= pending.history_index < len(history):
            history[pending.history_index].update({
                "outcome": stop_reason,
                "detail": detail,
                "landing_verified": semantic_terminal,
                "committed": semantic_terminal,
                "semantic_only_terminal": semantic_terminal,
            })
        if pending.entry_action_id:
            host.entry_ledger.finish_action(
                pending.entry_action_id,
                action_executed=True,
                outcome_verified=semantic_terminal,
                result=detail,
            )
    history.append({
        "kind": "app_scope_violation",
        "outcome": stop_reason,
        "detail": detail,
        "app_name": host.app_name,
        "foreground_verdicts": verdicts,
        "event_index": pending.event_index if pending is not None else None,
    })
    host.protocol_map.current_page = ""
    host.pending_connection = None
    host.pending_page_identity = None
    if stop_reason == "left_target_app" and pending is not None:
        try:
            restarted = restart_app_preserving_data(host.env, host.app_name)
        except Exception as exc:
            restarted = False
            detail = f"{detail} Data-preserving app restart failed: {str(exc)[:300]}"
        recovered_observation = host.fresh_observation({}) if restarted else {}
        if (recovered_observation or {}).get("screenshot"):
            history.append({
                "kind": "app_scope_recovery",
                "outcome": "restarted_target_app",
                "detail": (
                    "The external destination was kept as a semantic-only "
                    "terminal result; the target app was reopened without "
                    "registering the external frame."
                ),
                "event_index": pending.event_index,
            })
            host.graph.stop_reason = "incomplete"
            return "recovered", recovered_observation
        stop_reason = "app_restart_failed"
        history.append({
            "kind": "app_scope_recovery",
            "outcome": stop_reason,
            "detail": detail,
            "event_index": pending.event_index,
        })
    host.graph.stop_reason = stop_reason
    return "stopped", None


def _review_click(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    decision: AutonomousDecision,
) -> tuple[bool, Dict[str, Any]]:
    if not callable(host.click_reviewer):
        return True, {"status": "not_configured", "offline_only": True}
    request = {
        "current_screenshot": screenshot,
        "target": decision.target,
        "point_1000": list(decision.point_1000 or []),
        "tool_name": decision.tool_name or "click",
        "operation": str(
            decision.tool_arguments.get("operation")
            or decision.action
            or "click"
        ).strip().casefold(),
    }
    entry_id = str(decision.tool_arguments.get("entry_id") or "").strip()
    if entry_id:
        try:
            entry = host.entry_ledger.get(entry_id)
        except KeyError:
            pass
        else:
            request["requested_entry"] = {
                "page_name": entry.page_name,
                "region_name": entry.region_name,
                "target": entry.target,
                "control_type": entry.control_type,
                "current_value": entry.current_value,
            }
    try:
        result = host.click_reviewer(request)
    except Exception as exc:
        return False, {
            "decision": "uncertain",
            "risk": "uncertain",
            "reason": f"click reviewer failed: {str(exc)[:300]}",
        }
    if not isinstance(result, dict):
        return False, {
            "decision": "uncertain", "risk": "uncertain",
            "reason": "click reviewer returned a non-object result",
        }
    if not str(result.get("reason") or "").strip():
        return False, {
            "decision": "uncertain", "risk": "uncertain",
            "reason": "click reviewer returned no non-empty reason",
        }
    decision_name = str(result.get("decision") or "").strip().casefold()
    risk = str(result.get("risk") or "").strip().casefold()
    approved = (
        decision_name == "approve"
        and result.get("point_matches_target") is True
        and result.get("target_matches_request") is True
        and risk == "safe"
    )
    return approved, dict(result)


def _interruption_plan(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    screen_name: str,
    arguments: Dict[str, Any],
    history: List[Dict[str, Any]],
) -> Optional[AutonomousDecision]:
    """Ask one specialist for a bounded strategy and bind its exact action."""
    task_key = _exploration_task_key(host.exploration_task) or "unassigned"
    if host.interruption_task_key != task_key:
        host.interruption_task_key = task_key
        host.interruption_rounds = 0
    if host.interruption_rounds >= INTERRUPTION_ROUND_LIMIT:
        history.append({
            "kind": "tool",
            "screen": screen_name,
            "frame_id": screenshot_frame_id(screenshot),
            "tool_name": "handle_interruption",
            "tool_arguments": dict(arguments),
            "tool_result": {
                "status": "round_limit",
                "data": {
                    "feedback": (
                        "Interruption handling already used its three bounded "
                        "rounds for this task. Continue by another visible route, "
                        "wait as an ordinary observation when justified, or leave "
                        "the exact task unresolved; do not guess another close."
                    ),
                },
                "attached_images": [],
                "pending_review": False,
            },
            "exploration_task_id": (
                host.exploration_task.task_id
                if host.exploration_task else ""
            ),
            "outcome": "round_limit",
        })
        return None

    host.interruption_rounds += 1
    round_number = host.interruption_rounds
    raw: Any = None
    error = ""
    if not callable(host.interruption_reviewer):
        error = "interruption specialist is unavailable"
    else:
        try:
            raw = host.interruption_reviewer({
                "current_screenshot": screenshot,
                "platform": host.platform,
                "current_page": screen_name,
                "current_task": (
                    asdict(host.exploration_task)
                    if host.exploration_task else {}
                ),
                "main_agent_observation": dict(arguments),
                "handling_round": round_number,
                "handling_round_limit": INTERRUPTION_ROUND_LIMIT,
            })
        except Exception as exc:
            error = f"interruption specialist failed: {str(exc)[:300]}"

    result = dict(raw) if isinstance(raw, dict) else {}
    reason = str(result.get("reason") or error).strip()
    strategy = str(result.get("strategy") or "unresolved").strip().casefold()
    allowed = {"ignore", "wait", "hover", "click", "back", "unresolved"}
    if not reason:
        reason = "interruption specialist returned no non-empty reason"
        strategy = "unresolved"
    if strategy not in allowed:
        reason = f"interruption specialist returned invalid strategy: {strategy}"
        strategy = "unresolved"

    surface_is_temporary = result.get("surface_is_temporary") is True
    blocks_current_target = result.get("blocks_current_target") is True
    target_is_close_control = result.get("target_is_close_control") is True
    target = str(result.get("target") or "").strip()
    suspected_surface = str(
        arguments.get("suspected_surface") or ""
    ).strip()
    raw_point = result.get("point_1000")
    point: Optional[List[float]] = None
    if isinstance(raw_point, (list, tuple)) and len(raw_point) == 2:
        values: List[float] = []
        for value in raw_point:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                values = []
                break
            number = float(value)
            if not 0 <= number <= 1000:
                values = []
                break
            values.append(number)
        if len(values) == 2:
            point = values

    action_strategy = strategy in {"wait", "hover", "click", "back"}
    if action_strategy and not (
            surface_is_temporary and blocks_current_target):
        reason = (
            "The specialist did not strictly confirm both a temporary surface "
            "and current-target obstruction; no recovery action is authorized. "
            + reason
        )[:800]
        strategy = "unresolved"
    if strategy == "hover" and platform_is_android(host.platform):
        reason = "Hover is unavailable on Android; no action was executed."
        strategy = "unresolved"
    if strategy in {"hover", "click"} and (not target or point is None):
        reason = (
            f"The {strategy} strategy did not bind a visible target and valid "
            "point; no action was executed."
        )
        strategy = "unresolved"
    if strategy == "click" and not target_is_close_control:
        reason = (
            "The specialist did not strictly confirm that the visible target "
            "is a close control owned by the interruption; no click was authorized."
        )
        strategy = "unresolved"
    if (strategy == "click" and suspected_surface
            and " ".join(target.casefold().split())
            == " ".join(suspected_surface.casefold().split())):
        reason = (
            "The specialist named the whole suspected interference surface as "
            "its close control; no click was authorized."
        )
        strategy = "unresolved"

    planned = strategy in {"wait", "hover", "click", "back"}
    feedback = (
        f"Interruption specialist selected {strategy}"
        + (f" on {target}" if target else "")
        + f" (round {round_number}/{INTERRUPTION_ROUND_LIMIT}): {reason}"
    )[:1000]
    history.append({
        "kind": "tool",
        "screen": screen_name,
        "frame_id": screenshot_frame_id(screenshot),
        "tool_name": "handle_interruption",
        "tool_arguments": dict(arguments),
        "tool_result": {
            "status": "planned" if planned else strategy,
            "data": {
                "surface_is_temporary": surface_is_temporary,
                "blocks_current_target": blocks_current_target,
                "strategy": strategy,
                "target": target if strategy in {"hover", "click"} else "",
                "point_1000": point if strategy in {"hover", "click"} else None,
                "target_is_close_control": (
                    target_is_close_control if strategy == "click" else False
                ),
                "reason": reason,
                "handling_round": round_number,
                "feedback": feedback,
            },
            "attached_images": [],
            "pending_review": False,
        },
        "exploration_task": (
            asdict(host.exploration_task) if host.exploration_task else None
        ),
        "exploration_task_id": (
            host.exploration_task.task_id if host.exploration_task else ""
        ),
        "outcome": "planned" if planned else strategy,
    })

    common = {
        "direction": "",
        "reason": reason,
        "expected_result": "observe the interruption recovery result",
        "safety": "safe",
    }
    if strategy == "hover":
        return AutonomousDecision(
            action="HOVER",
            target=target,
            point_1000=point,
            tool_name="hover",
            tool_arguments={"target": target, "point_1000": point},
            **common,
        )
    if strategy == "click":
        return AutonomousDecision(
            action="CLICK",
            target=target,
            point_1000=point,
            tool_name="click",
            tool_arguments={
                "target": target, "entry_id": "", "point_1000": point,
            },
            **common,
        )
    if strategy in {"wait", "back"}:
        return AutonomousDecision(
            action=strategy.upper() if strategy == "back" else "WAIT",
            target=strategy,
            point_1000=None,
            tool_name="navigate",
            tool_arguments={"operation": strategy},
            **common,
        )
    return None


def _primitive(
    host: AutonomousTraversalRuntime,
    screenshot: bytes,
    decision: AutonomousDecision,
) -> Optional[Dict[str, Any]]:
    if decision.action == "CLICK" and decision.point_1000 is not None:
        x, y = _pixel_point(screenshot, decision.point_1000)
        if _is_android(host):
            return {"action_type": "click", "x": x, "y": y}
        return {
            "action_type": "CLICK",
            "parameters": {"x": x, "y": y, "button": "left"},
        }
    if decision.action == "HOVER" and decision.point_1000 is not None:
        x, y = _pixel_point(screenshot, decision.point_1000)
        return {
            "action_type": "HOVER",
            "parameters": {"x": x, "y": y, "dwell_ms": 700},
        }
    if (decision.action in {"DOUBLE_TAP", "LONG_PRESS"}
            and decision.point_1000 is not None
            and _is_android(host)):
        x, y = _pixel_point(screenshot, decision.point_1000)
        action, _error = normalize_native_action({
            "action_type": decision.action.casefold(), "x": x, "y": y,
        }, platform=host.platform)
        return action
    if decision.action == "SWIPE" and _is_android(host):
        action, _error = normalize_native_action({
            "action_type": "swipe", "direction": decision.direction,
        }, platform=host.platform)
        return action
    if decision.action == "SCROLL":
        direction = decision.direction
        requested_amount = decision.tool_arguments.get("amount", 670)
        try:
            normalized_amount = max(1, min(1000, int(requested_amount)))
        except (TypeError, ValueError):
            normalized_amount = 670
        if _is_android(host):
            action: Dict[str, Any] = {
                "action_type": "scroll", "direction": direction,
            }
            if decision.point_1000 is not None:
                action["x"], action["y"] = _pixel_point(
                    screenshot, decision.point_1000)
            return action
        wheel_amount = max(1, round(normalized_amount / 125))
        dx, dy = {
            "up": (0, wheel_amount), "down": (0, -wheel_amount),
            "left": (-wheel_amount, 0), "right": (wheel_amount, 0),
        }[direction]
        parameters: Dict[str, Any] = {
            "dx": dx, "dy": dy, "direction": direction,
            "amount": 1, "frac": normalized_amount / 1000.0,
        }
        if decision.point_1000 is not None:
            parameters["x"], parameters["y"] = _pixel_point(
                screenshot, decision.point_1000)
        return {"action_type": "SCROLL", "parameters": parameters}
    if decision.action == "BACK":
        if _is_android(host):
            return {"action_type": "navigate_back"}
        return {"action_type": "PRESS", "parameters": {"key": "esc"}}
    return None


def _save_attempt_frame(
    host: AutonomousTraversalRuntime,
    pending: PendingAction,
    phase: str,
    screenshot: bytes,
) -> str:
    phase = str(phase or "").strip().casefold()
    if phase not in {"before", "after"} or not screenshot:
        return ""
    directory = os.path.join(
        host.output_root, "action_attempts", f"{pending.event_index:06d}")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{phase}.png")
    with open(path, "wb") as stream:
        stream.write(screenshot)
    return os.path.relpath(path, host.output_root).replace(os.sep, "/")


def _commit_pending(
    host: AutonomousTraversalRuntime,
    pending: PendingAction,
    scene: ObservedScene,
    assessment: PreviousAssessment,
    history: List[Dict[str, Any]],
    *,
    actual_target: str,
    record_transition: bool = True,
) -> None:
    corrected_target = actual_target or pending.target
    if corrected_target != pending.target:
        host.graph.correct_action_event_semantics(
            pending.event_index,
            action=pending.primitive,
            element_label=corrected_target,
            semantic_description=pending.reason,
            region="full_screen",
        )
    after_path = _save_attempt_frame(host, pending, "after", scene.screenshot)
    pixel_changed = pending.source.screenshot != scene.screenshot
    outcome = {
        "changed": "observed_change",
        "no_visible_change": "no_visible_change",
        "uncertain": "uncertain",
    }[assessment.outcome]
    evidence = dict(pending.evidence)
    evidence.update({
        "after_screenshot": after_path,
        "pixel_changed": pixel_changed,
        "model_assessment": asdict(assessment),
        "initial_target": pending.target,
        "corrected_target": corrected_target,
    })
    if not record_transition:
        host.graph.update_action_event(
            pending.event_index,
            target=scene.state_id,
            outcome=outcome,
            detail=assessment.reason,
            landing_verified=True,
            target_page_name=scene.page_name,
            committed=True,
            evidence=evidence,
        )
    elif assessment.outcome == "uncertain":
        host.graph.update_action_event(
            pending.event_index,
            target=scene.state_id,
            outcome=outcome,
            detail=assessment.reason,
            landing_verified=False,
            target_page_name=scene.page_name,
            committed=False,
            evidence=evidence,
        )
    else:
        host.graph.update_action_event(pending.event_index, evidence=evidence)
        host.graph.add_transition(
            pending.source.state_id,
            scene.state_id,
            pending.primitive,
            element_label=corrected_target,
            semantic_description=pending.reason,
            region="full_screen",
            effect_verdict=outcome,
            effect_note=assessment.reason,
            landing_verified=True,
            target_page_name=scene.page_name,
            event_index=pending.event_index,
            transition_kind="autonomous_observed",
            effect_kind=(
                "transition" if assessment.outcome == "changed"
                else "no_effect"
            ),
        )
    history[pending.history_index].update({
        "target": corrected_target,
        "outcome": outcome,
        "detail": assessment.reason,
        "landed_screen": scene.page_name,
        "pixel_changed": pixel_changed,
        "after_screenshot": after_path,
    })


def _checkpoint(
    host: AutonomousTraversalRuntime,
    history: Sequence[Dict[str, Any]],
) -> None:
    host.graph.save(host.graph_path)
    host.protocol_map.save(host.output_root)
    host.writer._write_json_atomic(
        os.path.join(host.output_root, "autonomous_regions.json"),
        {
            "schema": "gui_rewalk.autonomous_regions_by_page.v2",
            "pages": {
                page_key: state.snapshot()
                for page_key, state in host.region_states.items()
            },
            "region_groups": host.region_registry.snapshot(),
            "pending_corrections": deepcopy(
                host.page_update_corrections),
            "pending_resurveys": deepcopy(host.pending_page_resurveys),
            "pending_entry_review": deepcopy(host.pending_entry_review),
            "entry_review_deferred_frames": deepcopy(
                host.entry_review_deferred_frames),
        },
    )
    host.writer._write_json_atomic(
        os.path.join(host.output_root, "autonomous_entries.json"),
        host.entry_ledger.snapshot(),
    )
    host.writer._write_json_atomic(
        os.path.join(host.output_root, "autonomous_temporary_states.json"),
        {
            "schema": "gui_rewalk.autonomous_temporary_states.v1",
            "states": list(host.temporary_states.values()),
        },
    )
    host.writer._write_json_atomic(
        os.path.join(host.output_root, "autonomous_trace.json"),
        {
            "schema": "gui_rewalk.autonomous_trace.v2",
            "app_name": host.app_name,
            "model": host.decision_agent.model,
            "stop_reason": host.graph.stop_reason,
            "actions": host.action_count,
            "history": list(history),
            "backend_runs": list(host.decision_agent.backend_runs),
            "fixture_audit": list(host.fixture_audit_records),
            "target_edge_test": (
                {
                    **host.target_edge_scope,
                    "excluded_entry_ids": sorted(
                        host.target_edge_excluded_ids),
                    "matched_entries": [
                        entry.serializable()
                        for entry in _target_edge_matches(host)
                    ],
                }
                if host.target_edge_scope else None
            ),
        },
    )


def _request_same_page_resurvey(
    host: AutonomousTraversalRuntime,
    history: List[Dict[str, Any]],
    *,
    page_name: str,
    entry_id: str,
    target: str,
    reason: str,
) -> None:
    """Request one delta survey after an entry reveals content on the same Page."""
    page_key = _page_key(page_name)
    if not page_key or page_key in host.pending_page_resurveys:
        return
    record = {
        "page_name": page_name,
        "entry_id": entry_id,
        "target": target,
        "reason": reason,
    }
    host.pending_page_resurveys[page_key] = record
    history.append({
        "kind": "page_resurvey_requested",
        "screen": page_name,
        "entry_id": entry_id,
        "target": target,
        "outcome": "same_page_surface_changed",
        "detail": (
            "The verified entry changed the visible surface without changing "
            "Page identity. Keep completed Regions and survey the current "
            "frame once for newly revealed functional Regions or entries."
        ),
    })


def _completion_gaps(
    host: AutonomousTraversalRuntime,
) -> List[str]:
    gaps: List[str] = []
    if host.pending_page_identity is not None:
        gaps.append("Page Identity proposal still awaits review")
    if host.pending_entry_review is not None:
        gaps.append("Page entry candidates still await main-Agent review")
    for page_key, corrections in host.page_update_corrections.items():
        if corrections:
            gaps.append(
                f"{page_key}: {len(corrections)} page-update correction(s) remain")
    for resurvey in host.pending_page_resurveys.values():
        gaps.append(
            f"{resurvey.get('page_name')}: newly revealed functional surface "
            "still needs one page survey")
    for page_name in host.protocol_map.pages:
        page_key = _page_key(page_name)
        state = host.region_states.get(page_key)
        if state is None or not state.snapshot().get("regions"):
            gaps.append(f"{page_name}: page survey has no Regions")
    for page_key, state in host.region_states.items():
        snapshot = state.snapshot()
        for region in snapshot.get("regions") or []:
            if not region.get("coverage_complete"):
                gaps.append(
                    f"{page_key}: Region {region.get('name')} has coverage_complete=false")
    for entry in host.entry_ledger.entries:
        if not entry.task_eligible:
            continue
        if entry.status.value not in {"verified", "inferred"}:
            gaps.append(
                f"{entry.page_name}: entry {entry.target} is {entry.status.value}")
    for state in host.temporary_states.values():
        if state.get("status") != "restored":
            gaps.append(
                f"{state.get('page_name')}: {state.get('control')} needs restore")
    return list(dict.fromkeys(str(item)[:300] for item in gaps if str(item)))


def _target_edge_matches(
    host: AutonomousTraversalRuntime,
) -> List[Any]:
    scope = host.target_edge_scope
    if not scope:
        return []
    return [
        entry for entry in host.entry_ledger.entries
        if _page_key(entry.page_name) == _page_key(scope["source_page"])
        and _page_key(entry.target) == _page_key(scope["target"])
    ]


def _apply_target_edge_scope(
    host: AutonomousTraversalRuntime,
) -> Dict[str, Any]:
    """Exclude non-target tasks without fabricating coverage or action evidence."""
    scope = host.target_edge_scope
    if not scope:
        return {}
    newly_excluded: List[str] = []
    matched_ids = {entry.entry_id for entry in _target_edge_matches(host)}
    for entry in host.entry_ledger.entries:
        if entry.entry_id in matched_ids:
            continue
        if entry.status.value not in {"discovered", "unresolved"}:
            continue
        entry.task_eligible = False
        if entry.entry_id not in host.target_edge_excluded_ids:
            host.target_edge_excluded_ids.add(entry.entry_id)
            newly_excluded.append(entry.entry_id)
    return {
        "source_page": scope["source_page"],
        "target": scope["target"],
        "matched_entry_ids": sorted(matched_ids),
        "newly_excluded_entry_ids": newly_excluded,
    }


def _target_edge_terminal_result(
    host: AutonomousTraversalRuntime,
) -> Optional[Dict[str, Any]]:
    scope = host.target_edge_scope
    if not scope:
        return None
    matches = _target_edge_matches(host)
    verified = [entry for entry in matches if entry.status.value == "verified"]
    if verified:
        entry = verified[0]
        if (_page_key(entry.destination_page)
                != _page_key(scope["expected_destination"])):
            return {
                "status": "failed",
                "stop_reason": "target_edge_wrong_destination",
                "source_page": scope["source_page"],
                "target": scope["target"],
                "entry_id": entry.entry_id,
                "destination_page": entry.destination_page,
                "expected_destination": scope["expected_destination"],
                "attempt_count": entry.attempt_count,
            }
        return {
            "status": "passed",
            "stop_reason": "target_edge_verified",
            "source_page": scope["source_page"],
            "target": scope["target"],
            "entry_id": entry.entry_id,
            "destination_page": entry.destination_page,
            "expected_destination": scope["expected_destination"],
            "attempt_count": entry.attempt_count,
        }

    source_state = host.region_states.get(_page_key(scope["source_page"]))
    source_regions = (
        source_state.snapshot().get("regions") or []
        if source_state is not None else []
    )
    source_survey_complete = bool(source_regions) and all(
        bool(region.get("coverage_complete")) for region in source_regions)
    if source_survey_complete and not matches:
        return {
            "status": "failed",
            "stop_reason": "target_edge_not_discovered",
            "source_page": scope["source_page"],
            "target": scope["target"],
            "entry_id": "",
            "destination_page": "",
            "expected_destination": scope["expected_destination"],
            "attempt_count": 0,
        }
    if matches and all(
            entry.status.value == "inferred" or not entry.task_eligible
            for entry in matches):
        entry = matches[0]
        return {
            "status": "failed",
            "stop_reason": "target_edge_not_directly_verified",
            "source_page": scope["source_page"],
            "target": scope["target"],
            "entry_id": entry.entry_id,
            "destination_page": entry.destination_page,
            "expected_destination": scope["expected_destination"],
            "attempt_count": entry.attempt_count,
        }
    return None


def _finish_rejection_record(
    host: AutonomousTraversalRuntime,
    *,
    screen_name: str,
    gaps: Sequence[str],
) -> Dict[str, Any]:
    return {
        "kind": "finish_gap",
        "screen": screen_name,
        "outcome": "finish_rejected",
        "detail": "framework evidence gaps remain",
        "remaining": list(gaps),
        "rejection": _rejection_feedback(
            "completion_evidence_missing",
            "framework evidence gaps remain",
            retry_after="listed_gaps_resolved_or_proven_unreachable",
            correction=(
                "The supplied evidence did not clear the returned remaining "
                "gaps. Do not resubmit evidence for an entry absent from "
                "remaining. Take a non-finish GUI or page_update ledger step "
                "toward one listed gap."
            ),
        ),
    }


def _rejection_progress_token(host: AutonomousTraversalRuntime) -> str:
    """Serialize stable facts; attempts and changing descriptions are not progress."""
    regions = {}
    for page_key, state in sorted(host.region_states.items()):
        snapshot = state.snapshot()
        regions[page_key] = {
            "regions": sorted((
                _page_key(region.get("name")),
                bool(region.get("coverage_complete")),
                str(region.get("region_ref") or ""),
            ) for region in snapshot.get("regions") or []),
        }
    entries = []
    for entry in host.entry_ledger.entries:
        status = entry.status.value
        if entry.task_eligible and status in {
                "discovered", "attempted", "unresolved"}:
            status = "pending"
        entries.append((
            entry.entry_id,
            status,
            entry.representative_entry_id,
            entry.destination_page if status in {"verified", "inferred"} else "",
            bool(entry.task_eligible),
        ))
    payload = {
        "pages": sorted(host.protocol_map.pages),
        "connections": sorted((
            str(edge.get("from") or ""), str(edge.get("via") or ""),
            str(edge.get("action") or ""), str(edge.get("to") or ""),
            str(edge.get("provenance") or ""),
            str(edge.get("entry_id") or ""),
            str(edge.get("equivalent_to_entry_id") or ""),
        ) for edge in host.protocol_map.connections),
        "regions": regions,
        "entries": sorted(entries),
        "temporary_states": {
            key: {
                field: value.get(field) for field in (
                    "status", "before", "current",
                )
            }
            for key, value in sorted(host.temporary_states.items())
        },
        "page_update_corrections": {
            page_key: sorted(items)
            for page_key, items in sorted(
                host.page_update_corrections.items())
        },
        "pending_page_resurveys": deepcopy(host.pending_page_resurveys),
        "pending_entry_review": deepcopy(host.pending_entry_review),
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def _record_is_framework_rejection(record: Dict[str, Any]) -> bool:
    rejection = record.get("rejection")
    if isinstance(rejection, dict) and rejection.get("status") == "rejected":
        return True
    if (record.get("kind") == "page_update_result"
            and record.get("status") == "rejected"):
        return True
    if record.get("kind") != "tool":
        return False
    result = record.get("tool_result")
    status = result.get("status") if isinstance(result, dict) else ""
    return status in {
        "current_page_not_registered", "current_page_mismatch",
        "invalid_arguments", "no_route", "not_found", "unknown_tool",
    }


def _bind_history_records_to_task(
    records: Sequence[Dict[str, Any]],
    task: Optional[ExplorationTask],
) -> None:
    """Bind one turn's trace records without exposing the task ID to the model."""
    if task is None or not task.task_id:
        return
    for record in records:
        if not isinstance(record, dict):
            continue
        record.setdefault("exploration_task_id", task.task_id)
        if task.page_name:
            record.setdefault("exploration_task_page", task.page_name)
        if task.phase:
            record.setdefault("exploration_task_phase", task.phase)


def _update_rejection_boundary(
    host: AutonomousTraversalRuntime,
    history: List[Dict[str, Any]],
    turn_records: Sequence[Dict[str, Any]],
    *,
    progress_made: bool,
) -> bool:
    """Apply one shared 5-per-task / 10-per-run rejection boundary."""
    rejected = any(_record_is_framework_rejection(item) for item in turn_records)
    if progress_made:
        host.task_rejection_streak = 0
        host.run_rejection_streak = 0
        host.rejection_task_key = ""
        return False
    if not rejected:
        return False

    task_key = _exploration_task_key(host.exploration_task) or "unassigned"
    if host.rejection_task_key != task_key:
        host.task_rejection_streak = 0
        host.rejection_task_key = task_key
    host.task_rejection_streak += 1
    host.run_rejection_streak += 1
    counts = {
        "task": host.task_rejection_streak,
        "task_limit": TASK_REJECTION_LIMIT,
        "run": host.run_rejection_streak,
        "run_limit": RUN_REJECTION_LIMIT,
    }
    for record in reversed(turn_records):
        if _record_is_framework_rejection(record):
            record["rejection_streak"] = dict(counts)
            break

    if host.run_rejection_streak >= RUN_REJECTION_LIMIT:
        history.append({
            "kind": "traversal_stopped",
            "outcome": "framework_rejection_limit",
            "detail": (
                f"{RUN_REJECTION_LIMIT} consecutive Agent turns were rejected "
                "without a real GUI action or committed Page/Region/Entry fact"
            ),
            "rejection_streak": counts,
        })
        host.graph.stop_reason = "framework_rejection_limit"
        return True

    if host.task_rejection_streak >= TASK_REJECTION_LIMIT:
        if task_key != "unassigned":
            host.suspended_task_keys.add(task_key)
        history.append({
            "kind": "task_suspended",
            "outcome": "framework_rejection_limit",
            "task": (
                asdict(host.exploration_task)
                if host.exploration_task is not None else None
            ),
            "detail": (
                f"current task was suspended after {TASK_REJECTION_LIMIT} "
                "consecutive rejected turns without progress"
            ),
            "rejection_streak": counts,
        })
        host.exploration_task = None
        host.task_rejection_streak = 0
        host.rejection_task_key = ""
    return False


def run_autonomous_traversal(
    host: AutonomousTraversalRuntime,
    initial_obs: Dict[str, Any],
):
    """Let the model observe, assess and choose from full screenshots."""
    observation = initial_obs
    history: List[Dict[str, Any]] = list(host.resume_history)
    pending: Optional[PendingAction] = None
    decisions = 0
    rejection_history_cursor = len(history)
    rejection_progress_token = _rejection_progress_token(host)
    host.audit_fixture(None, "initial")

    while True:
        screenshot = (observation or {}).get("screenshot")
        if not screenshot:
            host.graph.stop_reason = "observation_unavailable"
            break
        turn_records = history[rejection_history_cursor:]
        _bind_history_records_to_task(
            turn_records, host.exploration_task)
        current_progress_token = _rejection_progress_token(host)
        should_stop = _update_rejection_boundary(
            host,
            history,
            turn_records,
            progress_made=(current_progress_token != rejection_progress_token),
        )
        rejection_history_cursor = len(history)
        rejection_progress_token = current_progress_token
        if should_stop:
            if pending is not None:
                host.graph.update_action_event(
                    pending.event_index,
                    outcome="assessment_unavailable",
                    detail="Traversal stopped after repeated rejected Agent turns",
                    landing_verified=False,
                    committed=False,
                )
            break
        app_scope_status, recovered_observation = _handle_outside_target_app(
            host, pending, history)
        if app_scope_status == "stopped":
            break
        if app_scope_status == "recovered":
            observation = recovered_observation or observation
            pending = None
            _checkpoint(host, history)
            continue
        current_frame_id = screenshot_frame_id(screenshot)
        current_region_key = _page_key(host.protocol_map.current_page) or "__unbound__"
        for page_key, state in list(host.region_states.items()):
            if page_key != current_region_key:
                continue
            state.observe_frame(current_frame_id)
        if (host.max_actions > 0
                and pending is None
                and host.pending_entry_review is None
                and host.action_count >= host.max_actions):
            host.graph.stop_reason = "max_actions"
            break
        _sync_exploration_task(host)
        if host.graph.stop_reason == "all_remaining_work_suspended":
            history.append({
                "kind": "traversal_stopped",
                "outcome": "all_remaining_work_suspended",
                "detail": (
                    "every remaining survey or entry task reached the shared "
                    "per-task rejection limit"
                ),
            })
            break
        stage_before_turn = _stage_signature(host)
        if stage_before_turn[0] == "review_entries":
            decisions += 1
            _review_pending_entries(host, screenshot, history)
            _sync_exploration_task(host)
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        tool_catalog = _dynamic_tool_catalog(
            host,
            screenshot,
            history,
        )

        turn = host.decision_agent.decide(
            screenshot,
            history,
            app_name=host.app_name,
            platform=host.platform,
            actions_used=host.action_count,
            max_actions=host.max_actions,
            previous_screenshot=(pending.source.screenshot if pending else None),
            exploration_map=_exploration_map_view(
                host, pending, current_screenshot=screenshot),
            tool_images=host.tool_images,
            tool_image_labels=host.tool_image_labels,
            pending_identity=_pending_tool_view(host),
            tool_catalog=tool_catalog,
        )
        if turn is not None:
            host.tool_images = []
            host.tool_image_labels = []
        decisions += 1
        if turn is None:
            model_error = str(
                getattr(host.decision_agent, "last_error", "")
                or "The model did not return a valid Agent turn."
            )[:500]
            correction = _invalid_turn_correction(
                model_error=model_error,
            )
            history.append({
                "kind": "model_error",
                "decision": decisions,
                "outcome": "invalid_agent_turn",
                "detail": model_error,
                "rejection": _rejection_feedback(
                    "invalid_agent_turn",
                    model_error,
                    retry_after="response_matches_current_tool_catalog",
                    correction=correction,
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        if (pending is not None
                and pending.assessment is None
                and pending.source.screenshot == screenshot
                and turn.previous.outcome == "changed"):
            detail = (
                "The latest screenshot is byte-identical to the pending action's "
                f"before frame, but previous_action reports changed for "
                f"{pending.target!r}."
            )
            history.append({
                "kind": "previous_action_feedback",
                "screen": turn.screen_name,
                "target": pending.target,
                "outcome": "assessment_rejected",
                "detail": detail,
                "rejection": _rejection_feedback(
                    "previous_action_frame_conflict",
                    detail,
                    retry_after="previous_action_reassessed_from_attached_frames",
                    correction=(
                        f"Reassess only the pending action {pending.target!r}. "
                        "The before and latest frames are identical, so report "
                        "no_visible_change and do not reuse an earlier action's "
                        "target or result. The next proposed GUI action from this "
                        "turn was not executed."
                    ),
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        if pending is not None and pending.assessment is None:
            # The first main-Agent observation after a real GUI action is the
            # assessment that belongs to that action. Page Identity analysis
            # and its later review turn must not overwrite
            # this slot while landing registration is still pending.
            pending.assessment = turn.previous
            pending.evidence["first_model_assessment"] = asdict(turn.previous)

        decision = turn.decision
        reported_page = host.protocol_map.canonical_page_name(
            turn.registration.matched_page_name)
        settlement_page = (
            reported_page
            or (
                turn.screen_name
                if turn.registration.identity in {"known", "new"} else ""
            )
        )
        if (
            pending is not None
            and pending.assessment is not None
            and pending.assessment.outcome == "no_visible_change"
            and settlement_page
            and _page_key(settlement_page) != _page_key(
                pending.source.page_name)
        ):
            detail = (
                "previous_action reports no_visible_change, but the same turn "
                f"places the current screenshot on a different Page: source="
                f"{pending.source.page_name!r}, reported={settlement_page!r}."
            )
            history.append({
                "kind": "previous_action_feedback",
                "screen": turn.screen_name,
                "target": pending.target,
                "outcome": "assessment_rejected",
                "detail": detail,
                "rejection": _rejection_feedback(
                    "previous_action_page_conflict",
                    detail,
                    retry_after="previous_action_and_page_reassessed",
                    correction=(
                        f"Keep screen.name={pending.source.page_name!r} when the "
                        "pending action produced no visible Page change. If the "
                        "source binding itself is disputed, report uncertain "
                        "and call page_identity or report the Page-ledger error; "
                        "do not bind a different known/new Page."
                    ),
                ),
            })
            pending.assessment = None
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        identity_tool_call = (
            decision.action == "CALL_TOOL"
            and decision.tool_name == "page_identity"
        )
        identity_dispute_call = (
            decision.action == "CALL_TOOL"
            and decision.tool_name == "report_record_error"
            and str(decision.tool_arguments.get("kind") or "")
            .strip().casefold() == "page_identity"
        )
        identity_resolution_call = identity_tool_call or identity_dispute_call
        current_page = host.protocol_map.current_page
        semantic_identity_conflict = bool(
            pending is None
            and host.pending_page_identity is None
            and current_page
            and not identity_resolution_call
            and (
                turn.registration.identity != "known"
                or reported_page != current_page
            )
        )
        scene, identity_issue, page_review_handled = _review_page_identity(
            host, turn, screenshot, history)
        if semantic_identity_conflict:
            detail = (
                f"No GUI action changed the current Page after the framework "
                f"last knew it as {current_page!r}, but this turn reports "
                f"{turn.screen_name!r} ({turn.registration.identity}). The "
                "framework did not change Page ownership or execute the proposed "
                "action. If this is the same Page, report the registered name; "
                "if it is genuinely different, call page_identity or report a "
                "page_identity record error and include the visual reason."
            )
            history.append({
                "kind": "page_identity_feedback",
                "screen": current_page,
                "outcome": "not_executed",
                "detail": detail,
                "rejection": _rejection_feedback(
                    "page_identity_conflict",
                    detail,
                    retry_after="page_identity_reassessed_from_visual_context",
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        if (scene is None and not page_review_handled
                and not identity_resolution_call):
            canonical_page, identity_issue = host.protocol_map.observe(
                name=turn.screen_name,
                summary=turn.screen_summary,
                identity=turn.registration.identity,
                matched_page_name=turn.registration.matched_page_name,
                surface_kind=turn.registration.surface_kind,
                regions=(),
                screenshot=screenshot,
                commit_regions=False,
            )
            if not identity_issue:
                scene = _register_scene(host, screenshot, turn, canonical_page)
        if (scene is not None and not identity_issue
                and host.pending_connection):
            host.protocol_map.connect(
                host.pending_connection["source"], scene.page_name,
                host.pending_connection["action"],
                host.pending_connection["control"],
            )
            host.pending_connection = None
        history.append({
            "kind": (
                "observation" if scene is not None
                else "observation_unregistered"
            ),
            "decision": decisions,
            "screen": scene.page_name if scene is not None else turn.screen_name,
            "summary": turn.screen_summary,
            "reason": turn.decision.reason,
            "state_id": scene.state_id if scene is not None else "",
            "registration": asdict(turn.registration),
            "exploration_task": (
                asdict(host.exploration_task) if host.exploration_task else None),
            "task_progress": asdict(turn.task_progress),
            "loop_assessment": asdict(turn.loop_assessment),
            "identity_issue": identity_issue,
            "identity_review": (
                asdict(turn.previous_tool_review)
                if turn.previous_tool_review else None
            ),
        })
        settled_no_change_scroll = False
        if pending is not None and scene is not None:
            assessment = pending.assessment or turn.previous
            source_page = pending.source.page_name
            action_name = str(pending.primitive.get("action_type") or "")
            reviewed_target = _reviewed_pending_target(pending)
            action_target = reviewed_target or pending.target
            exact_no_effect_probe = bool(
                pending.entry_action_id
                and reviewed_target
                and assessment.outcome == "no_visible_change"
                and not assessment.matches_intent
                and assessment.failure_kind in {
                    "temporarily_unavailable", "not_interactive",
                }
            )
            settled_no_change_scroll = bool(
                pending.validated_action is not None
                and pending.validated_action.operation == "scroll"
                and assessment.outcome == "no_visible_change"
                and pending.source.screenshot == scene.screenshot
            )
            _commit_pending(
                host, pending, scene, assessment, history,
                actual_target=action_target,
                record_transition=not exact_no_effect_probe,
            )
            preferred_state_key = ""
            if pending.validated_action is not None:
                moved = pending.source.screenshot != scene.screenshot
                result = build_action_result(
                    pending.validated_action,
                    before_frame_id=(
                        pending.before_frame_id
                        or screenshot_frame_id(pending.source.screenshot)
                    ),
                    after_frame_id=screenshot_frame_id(scene.screenshot),
                    moved=(moved if pending.validated_action.operation == "scroll"
                           else None),
                    position_hint=(
                        "frame_changed" if moved else "no_frame_change"
                    ) if pending.validated_action.operation == "scroll" else "",
                )
                history[pending.history_index]["action_tool_result"] = (
                    result.to_dict())
                action = pending.validated_action
                changed = assessment.outcome == "changed" and moved
                if (action.tool_name == "click"
                        and action.arguments.get("restore_required")
                        and changed):
                    state_key = _inverse_temporary_state_key(
                        host,
                        source_page,
                        action.arguments.get("current_value"),
                        action.arguments.get("expected_new_value"),
                    ) or _continuing_temporary_state_key(
                        host,
                        source_page,
                        action.arguments.get("current_value"),
                    ) or _temporary_state_key(
                        source_page, action.arguments.get("target"))
                    preferred_state_key = state_key
                    state_record = host.temporary_states.get(state_key)
                    if (state_record is None
                            or state_record.get("status") == "restored"):
                        host.temporary_states[state_key] = {
                            "page_name": source_page,
                            "control": action.arguments.get("target"),
                            "before": action.arguments.get("current_value"),
                            "current": action.arguments.get(
                                "expected_new_value"),
                            "status": "needs_restore",
                        }
                    else:
                        state_record["current"] = action.arguments.get(
                            "expected_new_value")
            _apply_temporary_state_report(
                host, assessment.temporary_state, history,
                preferred_state_key=preferred_state_key,
            )
            if pending.entry_action_id:
                entry_record = host.entry_ledger.finish_action(
                    pending.entry_action_id,
                    action_executed=True,
                    outcome_verified=(
                        assessment.matches_intent
                        and not exact_no_effect_probe
                        and assessment.outcome in {
                            "changed", "no_visible_change",
                        }
                    ),
                    result=assessment.reason,
                    destination_page=scene.page_name,
                    destination_state_id=scene.state_id,
                )
                if exact_no_effect_probe:
                    entry_record = host.entry_ledger.mark_no_effect_probe(
                        entry_record.entry_id,
                        result=(
                            assessment.reason
                            or "The requested target was activated, but the "
                               "visible interface did not change."
                        ),
                        classification=assessment.failure_kind,
                    )
                    history.append({
                        "kind": "entry_probe",
                        "screen": scene.page_name,
                        "entry_id": entry_record.entry_id,
                        "target": action_target,
                        "outcome": "no_effect_observed",
                        "classification": assessment.failure_kind,
                        "detail": entry_record.last_result,
                    })
                elif not assessment.matches_intent:
                    detail = (
                        f"Reviewer-confirmed target {action_target!r} was "
                        f"executed for entry {entry_record.entry_id}, but the "
                        "main Agent judged that the visible result did not "
                        "satisfy the entry. The real action evidence was kept, "
                        "but this entry remains unresolved."
                    )
                    history.append({
                        "kind": "previous_action_feedback",
                        "screen": scene.page_name,
                        "target": entry_record.target,
                        "entry_id": entry_record.entry_id,
                        "outcome": "entry_not_verified",
                        "detail": detail,
                        "rejection": _rejection_feedback(
                            "action_did_not_match_entry",
                            detail,
                            retry_after=(
                                "the entry description or visible target has "
                                "been corrected"
                            ),
                            correction=(
                                "Keep the Reviewer-bound target fixed. Reassess "
                                "whether the visible result was caused by and "
                                "satisfies that target. During discovery, an "
                                "unknown or shared destination is not a mismatch; "
                                "do not predict a destination from the target "
                                "name or infer another activated control from "
                                "the landing Page."
                            ),
                        ),
                    })
                elif (
                    assessment.outcome == "changed"
                    and pending.source.screenshot != scene.screenshot
                    and pending.evidence.get("explicit_entry_task") is True
                    and _page_key(source_page) == _page_key(scene.page_name)
                ):
                    _request_same_page_resurvey(
                        host,
                        history,
                        page_name=scene.page_name,
                        entry_id=entry_record.entry_id,
                        target=action_target,
                        reason=assessment.reason,
                    )
                _record_agent_inferred_edges(host)
            if (assessment.outcome == "changed"
                    and source_page != scene.page_name):
                if identity_issue:
                    host.pending_connection = {
                        "source": source_page,
                        "action": action_name,
                        "control": action_target,
                    }
                else:
                    host.protocol_map.connect(
                        source_page, scene.page_name, action_name, action_target)
            pending = None

        page_update_issue = ""
        stage_name_before = stage_before_turn[0]
        if (turn.page_update is not None
                and stage_name_before not in {
                    "record_regions", "review_region_equivalence",
                    "survey_region", "completion_ready",
                }):
            page_update_issue = (
                f"page_update is deferred during {stage_name_before}; "
                "finish the current stage and submit it after the framework "
                "provides the Region stage context"
            )
            history.append({
                "kind": "stage_context_feedback",
                "outcome": "page_update_deferred",
                "detail": page_update_issue,
                "rejection": _rejection_feedback(
                    "page_update_outside_stage",
                    page_update_issue,
                    retry_after="current_stage_advances_to_region_work",
                    correction=(
                        "Keep the current page identity or route result only. "
                        "The next Region-stage prompt will include the local "
                        "ledger needed for page_update."
                    ),
                ),
            })
        elif turn.page_update is not None:
            region_reviewed = _region_review_required(
                host, turn.page_update)
            reviewed_update, page_update_issue = _review_region_proposal(
                host,
                turn.page_update,
                scene,
                screenshot,
                history,
                main_agent_reason=turn.decision.reason,
            )
            if not page_update_issue and reviewed_update is not None:
                if reviewed_update.new_entries:
                    page_update_issue = _stage_main_agent_page_update(
                        host, reviewed_update, scene, screenshot, history,
                        allow_same_frame_completion=settled_no_change_scroll,
                        region_reviewed=region_reviewed,
                        main_agent_reason=turn.decision.reason,
                    )
                else:
                    page_update_issue = _apply_main_agent_page_update(
                        host, reviewed_update, scene, screenshot, history,
                        allow_same_frame_completion=settled_no_change_scroll,
                        region_reviewed=region_reviewed,
                    )
        if page_update_issue:
            logger.debug("page_update rejected: %s", page_update_issue)

        task_before_sync = host.exploration_task

        _apply_target_edge_scope(host)
        target_edge_result = _target_edge_terminal_result(host)
        if target_edge_result is not None:
            history.append({
                "kind": "target_edge_test_result",
                **target_edge_result,
            })
            host.graph.stop_reason = str(target_edge_result["stop_reason"])
            break

        _sync_exploration_task(host)
        stage_after_observation = _stage_signature(host)
        if stage_after_observation != stage_before_turn:
            requested_tool = (
                decision.tool_name if decision.action == "CALL_TOOL" else ""
            )
            history.append({
                "kind": "stage_transition",
                "outcome": "stage_advanced",
                "from_stage": stage_before_turn[0],
                "to_stage": stage_after_observation[0],
                "deferred_tool": requested_tool,
                "deferred_status": (
                    "not_executed" if requested_tool else ""
                ),
                "deferred_entry_attempt_created": (
                    False
                    if requested_tool
                    and task_before_sync is not None
                    and task_before_sync.task_type == "explore_entry"
                    else None
                ),
                "detail": (
                    "The current observation completed or changed the stage; "
                    "the requested tool in this response was not executed and "
                    "created no new entry attempt. The next stage will receive "
                    "a fresh prompt before any new tool executes."
                    if requested_tool else
                    "The current observation completed or changed the stage; "
                    "the next stage will receive a fresh prompt before any "
                    "new tool executes."
                ),
            })
            decision = AutonomousDecision(
                action="NONE",
                target="",
                point_1000=None,
                direction="",
                reason="stage changed after accepted evidence",
                expected_result="next stage receives fresh context",
                safety="safe",
            )

        if (host.max_states > 0
                and scene is not None
                and scene.is_new
                and len(host.protocol_map.pages) > host.max_states):
            host.graph.stop_reason = "max_states"
            break
        if (host.max_actions > 0
                and pending is None
                and host.pending_entry_review is None
                and host.action_count >= host.max_actions):
            host.graph.stop_reason = "max_actions"
            break

        converted, action_tool_issue = _convert_action_tool(
            host,
            screenshot,
            scene.page_name if scene is not None else turn.screen_name,
            decision,
            turn.previous_tool_review,
        )
        if converted is None:
            issue_prefix = str(action_tool_issue).partition(":")[0].strip()
            issue_code = (
                issue_prefix
                if issue_prefix.replace("_", "").isalnum()
                else "invalid_tool_call"
            )
            history.append({
                "kind": "protocol_feedback",
                "screen": scene.page_name if scene is not None else turn.screen_name,
                "outcome": "not_executed",
                "detail": action_tool_issue,
                "tool_name": decision.tool_name,
                "rejection": _rejection_feedback(
                    issue_code,
                    action_tool_issue,
                    retry_after="tool_arguments_corrected",
                    correction=(
                        "Use the returned fact mismatch and latest screenshot "
                        "to decide whether to correct this call or choose a "
                        "different tool."
                    ),
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        decision = converted

        if decision.action == "NONE":
            no_stage_progress = (
                _stage_signature(host) == stage_before_turn
                and _rejection_progress_token(host) == current_progress_token
            )
            record = {
                "kind": "agent_observation_only",
                "screen": scene.page_name if scene is not None else turn.screen_name,
                "outcome": (
                    "entry_review_recorded" if turn.entry_review is not None
                    else "page_update_recorded" if turn.page_update is not None
                    else "no_gui_action_requested"
                ),
                "exploration_task": (
                    asdict(host.exploration_task)
                    if host.exploration_task else None
                ),
                "task_progress": asdict(turn.task_progress),
            }
            if no_stage_progress:
                stage_name = stage_before_turn[0] or "current_stage"
                detail = _stage_incomplete_no_action_detail(
                    host,
                    stage_name=stage_name,
                    current_page=(
                        scene.page_name if scene is not None
                        else turn.screen_name
                    ),
                )
                record.update({
                    "outcome": "stage_incomplete_no_action",
                    "detail": detail,
                    "rejection": _rejection_feedback(
                        "stage_incomplete_no_action", detail),
                })
            history.append(record)
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        if decision.action == "CALL_TOOL":
            exposed_names = {str(item.get("name") or "")
                             for item in tool_catalog}
            if decision.tool_name not in exposed_names:
                history.append({
                    "kind": "protocol_feedback",
                    "screen": (
                        scene.page_name if scene is not None
                        else turn.screen_name
                    ),
                    "outcome": "not_executed",
                    "detail": "tool is not exposed in the current turn",
                    "tool_name": decision.tool_name,
                    "rejection": _rejection_feedback(
                        "tool_not_available",
                        "tool is not exposed in the current turn",
                        correction=(
                            "Choose one tool from the current dynamic catalog: "
                            + ", ".join(sorted(exposed_names))
                        ),
                    ),
                })
                observation = host.fresh_observation(observation)
                _checkpoint(host, history)
                continue
            task_id = (
                host.exploration_task.task_id
                if host.exploration_task is not None else ""
            )
            frame_id = screenshot_frame_id(screenshot)
            if decision.tool_name == "report_record_error":
                repeat_report_issue = _repeat_task_frame_record_error_issue(
                    history,
                    task_id=task_id,
                    frame_id=frame_id,
                    error_kind=str(
                        decision.tool_arguments.get("kind") or ""
                    ).strip().casefold(),
                )
                if repeat_report_issue:
                    history.append({
                        "kind": "protocol_feedback",
                        "screen": (
                            scene.page_name if scene is not None
                            else turn.screen_name
                        ),
                        "outcome": "not_executed",
                        "detail": repeat_report_issue,
                        "tool_name": decision.tool_name,
                        "exploration_task_id": task_id,
                        "rejection": _rejection_feedback(
                            "duplicate_record_error_same_frame",
                            repeat_report_issue,
                        ),
                    })
                    observation = host.fresh_observation(observation)
                    _checkpoint(host, history)
                    continue
            if decision.tool_name == "handle_interruption":
                planned_action = _interruption_plan(
                    host,
                    screenshot,
                    (
                        scene.page_name if scene is not None
                        else host.protocol_map.current_page or turn.screen_name
                    ),
                    decision.tool_arguments,
                    history,
                )
                if planned_action is None:
                    observation = host.fresh_observation(observation)
                    _checkpoint(host, history)
                    continue
                decision = planned_action
            else:
                page_identity_context = _arrival_context_view(
                    host, pending, history)
                _dispatch_tool_call(
                    host,
                    turn,
                    screenshot,
                    (
                        scene.page_name if scene is not None
                        else host.protocol_map.current_page or turn.screen_name
                    ),
                    history,
                    page_identity_context=page_identity_context,
                )
                observation = host.fresh_observation(observation)
                _checkpoint(host, history)
                continue
        if scene is None:
            unresolved_reason = (
                identity_issue
                or "page identity is unresolved"
            )
            history.append({
                "kind": "action",
                "screen": turn.screen_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": (
                    "reobserve" if decision.action == "WAIT"
                    else "not_executed"
                ),
                "detail": (
                    decision.reason if decision.action == "WAIT"
                    else unresolved_reason
                ),
                **({} if decision.action == "WAIT" else {
                    "rejection": _rejection_feedback(
                        "page_context_missing",
                        unresolved_reason,
                        retry_after="current_page_reported",
                        correction=(
                            "Report the current screenshot as a registered known "
                            "page or a clearly named new page. If identity is "
                            "genuinely uncertain, you may use page_identity."
                        ),
                    ),
                }),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        if decision.action == "FINISH":
            raw_unreachable = decision.tool_arguments.get(
                "unreachable_evidence") or []
            unreachable_records = [
                dict(item) for item in raw_unreachable
                if isinstance(item, dict)
            ]
            evidence_issues = host.protocol_map.record_unreachable_evidence(
                unreachable_records)
            entry_dispositions: List[Dict[str, Any]] = []
            for record in unreachable_records:
                entry_id = str(record.get("entry_id") or "").strip()
                if not entry_id:
                    continue
                try:
                    entry = host.entry_ledger.get(entry_id)
                except KeyError:
                    evidence_issues.append(
                        f"unreachable evidence references unknown entry: {entry_id}")
                    continue
                evidence_page = host.protocol_map.canonical_page_name(
                    str(record.get("page_name") or ""))
                if evidence_page != entry.page_name:
                    evidence_issues.append(
                        "unreachable evidence page does not own entry "
                        f"{entry_id}: expected {entry.page_name}")
                    continue
                if entry.status.value in {"verified", "inferred"}:
                    evidence_issues.append(
                        f"unreachable evidence conflicts with covered entry: {entry_id}")
                    continue
                retired = host.entry_ledger.mark_unreachable(
                    entry_id, evidence=str(record.get("evidence") or ""))
                entry_dispositions.append({
                    "entry_id": retired.entry_id,
                    "status": retired.status.value,
                    "task_eligible": retired.task_eligible,
                    "reason": retired.last_result,
                })
            if unreachable_records or evidence_issues:
                history.append({
                    "kind": "unreachable_evidence",
                    "screen": scene.page_name,
                    "records": unreachable_records,
                    "issues": evidence_issues,
                    "entry_dispositions": entry_dispositions,
                })
            gaps = _completion_gaps(host) + evidence_issues
            gaps = list(dict.fromkeys(gaps))
            if gaps:
                history.append(_finish_rejection_record(
                    host, screen_name=scene.page_name, gaps=gaps))
                observation = host.fresh_observation(observation)
                _checkpoint(host, history)
                continue
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": "FINISH",
                "target": decision.target,
                "outcome": "model_finished",
                "detail": decision.reason,
            })
            host.graph.stop_reason = "model_finished"
            break
        if decision.action == "WAIT":
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": "WAIT",
                "target": decision.target,
                "outcome": "reobserve",
                "detail": decision.reason,
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        if decision.safety != "safe":
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": "not_executed",
                "detail": f"model safety={decision.safety}: {decision.reason}",
                "rejection": _rejection_feedback(
                    "action_not_marked_safe",
                    f"model safety={decision.safety}: {decision.reason}",
                    correction="Choose a clearly safe alternative action or leave the item unresolved.",
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        survey_click_issue = _survey_entry_click_issue(host, decision)
        if survey_click_issue:
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": "not_executed",
                "detail": survey_click_issue,
                "rejection": _rejection_feedback(
                    "survey_does_not_execute_entry",
                    survey_click_issue,
                    retry_after="the_framework_dispatches_explore_entry",
                    correction=(
                        "Continue the assigned page survey. Use entry_id empty "
                        "only for necessary navigation, return, or interference "
                        "handling; do not probe a registered function now."
                    ),
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        covered_issue = _covered_entry_click_issue(
            host, scene.page_name, decision)
        if covered_issue:
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": "not_executed",
                "detail": covered_issue,
                "rejection": _rejection_feedback(
                    "entry_already_covered",
                    covered_issue,
                    retry_after="a_new_task_or_uncovered_entry_is_selected",
                    correction=(
                        "Do not probe this verified/inferred function again. "
                        "If it is needed only as navigation, leave entry_id "
                        "empty; a real restore remains allowed when its "
                        "current/expected values reverse a pending temporary "
                        "state."
                    ),
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        click_review: Dict[str, Any] = {}
        if decision.action in {"CLICK", "DOUBLE_TAP", "LONG_PRESS"}:
            approved, click_review = _review_click(
                host, screenshot, decision)
            if not approved:
                entry_disposition: Dict[str, Any] = {}
                entry_id = str(
                    decision.tool_arguments.get("entry_id") or "").strip()
                exact_entry = (
                    entry_id
                    and str(click_review.get("decision") or "").casefold()
                    == "reject"
                    and click_review.get("point_matches_target") is True
                    and click_review.get("target_matches_request") is True
                )
                risk = str(click_review.get("risk") or "").casefold()
                if exact_entry and risk == "unsafe":
                    try:
                        record = host.entry_ledger.mark_unsafe_to_execute(
                            entry_id,
                            reason=str(
                                click_review.get("reason")
                                or "independent click review rejected the target"
                            ),
                        )
                    except KeyError:
                        pass
                    else:
                        entry_disposition = {
                            "entry_id": record.entry_id,
                            "status": record.status.value,
                            "task_eligible": record.task_eligible,
                            "reason": record.last_result,
                        }
                history.append({
                    "kind": "click_review",
                    "screen": scene.page_name,
                    "action": decision.action,
                    "target": decision.target,
                    "outcome": "not_executed",
                    "detail": str(
                        click_review.get("reason")
                        or "independent click review rejected the point"
                    ),
                    "review": click_review,
                    "entry_disposition": entry_disposition,
                    "rejection": _rejection_feedback(
                        "click_review_rejected",
                        str(
                            click_review.get("reason")
                            or "independent click review rejected the point"
                        ),
                        retry_after="review_reason_addressed",
                        correction=(
                            "Use the latest screenshot, reviewer evidence, and "
                            "current tool catalog to choose a corrected safe "
                            "action. Retry the pointer action only when its "
                            "target, point, or operation was the actual problem."
                        ),
                    ),
                })
                observation = host.fresh_observation(observation)
                _checkpoint(host, history)
                continue

        primitive = _primitive(host, screenshot, decision)
        if primitive is None:
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": "not_executed",
                "detail": "the model action could not be converted",
                "rejection": _rejection_feedback(
                    "action_conversion_failed",
                    "the model action could not be converted",
                    suggested_next_tool=decision.tool_name,
                    retry_after="action_arguments_corrected",
                    correction="Correct the operation and arguments using the current tool descriptor.",
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue

        validated_action = None
        if decision.tool_name in {
                "click", "hover", "scroll", "navigate", "gesture"}:
            action_arguments = dict(decision.tool_arguments)
            validated_action = validate_action_tool_call(
                decision.tool_name,
                action_arguments,
                latest_frame_id=screenshot_frame_id(screenshot),
                previous_tool_review=(
                    asdict(turn.previous_tool_review)
                    if turn.previous_tool_review else None
                ),
                platform=host.platform,
            )
        repeat_scroll_issue = _repeat_no_change_scroll_issue(
            history, validated_action, screenshot_frame_id(screenshot))
        if repeat_scroll_issue:
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": "not_executed",
                "detail": repeat_scroll_issue,
                "rejection": _rejection_feedback(
                    "repeat_no_change_action", repeat_scroll_issue),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        task_id = (
            host.exploration_task.task_id
            if host.exploration_task is not None else ""
        )
        task_phase = (
            host.exploration_task.phase
            if host.exploration_task is not None else ""
        )
        repeat_task_action_issue = _repeat_task_frame_action_issue(
            history, validated_action, task_id, task_phase)
        if repeat_task_action_issue:
            history.append({
                "kind": "action",
                "screen": scene.page_name,
                "action": decision.action,
                "target": decision.target,
                "outcome": "not_executed",
                "detail": repeat_task_action_issue,
                "exploration_task_id": task_id,
                "exploration_task_phase": task_phase,
                "rejection": _rejection_feedback(
                    "repeat_task_action_on_same_frame",
                    repeat_task_action_issue,
                ),
            })
            observation = host.fresh_observation(observation)
            _checkpoint(host, history)
            continue
        evidence = {
            "autonomous": True,
            "model": host.decision_agent.model,
            "decision": asdict(decision),
            "click_review": click_review,
        }
        entry_action_id = ""
        if decision.action in {"CLICK", "DOUBLE_TAP", "LONG_PRESS"}:
            explicit_entry_id = str(
                decision.tool_arguments.get("entry_id") or "").strip()
            region_state = _region_state(host, scene.page_name)
            region_name = _region_for_point(
                region_state, decision.point_1000)
            temporary_bbox = decision.tool_arguments.get(
                "temporary_bbox_1000")
            try:
                entry_attempt = host.entry_ledger.begin_direct_action(
                    page_name=scene.page_name,
                    region_name=region_name,
                    target=decision.target,
                    frame_id=screenshot_frame_id(screenshot),
                    current_value=str(
                        decision.tool_arguments.get("current_value") or ""),
                    temporary_bbox_1000=temporary_bbox,
                    entry_id=explicit_entry_id,
                    source_state_id=scene.state_id,
                )
            except (KeyError, ValueError) as exc:
                detail = str(exc)[:500]
                history.append({
                    "kind": "action",
                    "screen": scene.page_name,
                    "action": decision.action,
                    "target": decision.target,
                    "outcome": "not_executed",
                    "detail": detail,
                    "rejection": _rejection_feedback(
                        "entry_binding_rejected",
                        detail,
                        retry_after="entry_id_corrected_or_cleared",
                        correction=(
                            "Use the exploration_task or current page-memory "
                            "entry_id only when this pointer action directly "
                            "attempts it; "
                            "otherwise leave entry_id empty."
                        ),
                    ),
                })
                observation = host.fresh_observation(observation)
                _checkpoint(host, history)
                continue
            entry_action_id = entry_attempt.action_id
            evidence["entry_action_id"] = entry_action_id
            evidence["entry_id"] = entry_attempt.entry_id
            evidence["explicit_entry_task"] = bool(explicit_entry_id)
            evidence["source_region"] = region_name
        evidence.update({
            "before_frame_id": screenshot_frame_id(screenshot),
            "validated_action": (
                validated_action.to_dict() if validated_action else None
            ),
        })
        event_index = host.graph.record_action_event(
            source=scene.state_id,
            action=primitive,
            element_label=decision.target,
            semantic_description=decision.reason,
            region="full_screen",
            outcome="attempted",
            committed=False,
            evidence=evidence,
        )
        fixture_before = host.audit_fixture(
            primitive, "before", event_index=event_index)
        if fixture_before:
            evidence["fixture_audit_before"] = fixture_before
        provisional = PendingAction(
            source=scene,
            event_index=event_index,
            primitive=primitive,
            target=decision.target,
            reason=decision.reason,
            expected_result=decision.expected_result,
            history_index=-1,
            before_path="",
            evidence=evidence,
        )
        before_path = _save_attempt_frame(
            host, provisional, "before", screenshot)
        evidence["before_screenshot"] = before_path
        host.graph.update_action_event(event_index, evidence=evidence)
        history.append({
            "kind": "action",
            "screen": scene.page_name,
            "action": decision.action,
            "target": decision.target,
            "reason": decision.reason,
            "expected_result": decision.expected_result,
            "outcome": "awaiting_observation",
            "before_screenshot": before_path,
            "exploration_task_id": task_id,
            "exploration_task_phase": task_phase,
            "validated_action": (
                validated_action.to_dict() if validated_action else None),
        })
        history_index = len(history) - 1
        try:
            observation = host.env.step(primitive, pause=2.0)
            if not (observation or {}).get("screenshot"):
                observation = host.fresh_observation(observation or {})
            host.graph.update_action_event(event_index, outcome="executed")
            fixture_after = host.audit_fixture(
                None, "after", event_index=event_index)
            if fixture_after:
                evidence["fixture_audit_after"] = fixture_after
                history[history_index]["fixture_audit"] = {
                    "before": fixture_before, "after": fixture_after,
                }
                host.graph.update_action_event(event_index, evidence=evidence)
            host.action_count += 1
            pending = PendingAction(
                source=scene,
                event_index=event_index,
                primitive=primitive,
                target=decision.target,
                reason=decision.reason,
                expected_result=decision.expected_result,
                history_index=history_index,
                before_path=before_path,
                evidence=evidence,
                entry_action_id=entry_action_id,
                before_frame_id=screenshot_frame_id(screenshot),
                validated_action=validated_action,
            )
        except Exception as exc:
            detail = str(exc)[:500]
            host.graph.update_action_event(
                event_index,
                outcome="execution_error",
                detail=detail,
                landing_verified=False,
                committed=False,
                evidence=evidence,
            )
            history[history_index].update({
                "outcome": "execution_error", "detail": detail,
            })
            if entry_action_id:
                host.entry_ledger.finish_action(
                    entry_action_id,
                    action_executed=False,
                    outcome_verified=False,
                    result=detail,
                )
            observation = host.fresh_observation(observation)
        _checkpoint(host, history)
    _bind_history_records_to_task(
        history[rejection_history_cursor:], host.exploration_task)
    host.audit_fixture(None, "final")
    _checkpoint(host, history)
    return host.graph


def run(
    env: Any,
    app_name: str,
    output_root: str,
    initial_obs: Dict[str, Any],
    *,
    model: str = "qwen3.7-plus",
    backend: str = "qwen_api",
    transport_agent: Any = None,
    max_states: int = 50,
    max_actions: int = 200,
    fixture_audit: Any = None,
    identity_resolver: Any = None,
    target_edge_scope: Optional[Dict[str, str]] = None,
    resume_path: str = "",
):
    backend_name = str(backend or "").strip().casefold()
    if backend_name == "qwen_api":
        if transport_agent is None:
            from gui_rewalk.env.gui_gen_agent import GUIGenAgent
            transport_agent = GUIGenAgent(
                model="Qwen", model_version=model,
                enable_thinking=False,
            )
        decision_agent = QwenAutonomousAgent(
            model, output_root, transport_agent)
    elif backend_name == "codex_cli":
        decision_agent = CodexAutonomousAgent(model, output_root)
    else:
        raise ValueError(f"unknown autonomous backend: {backend}")
    runtime = AutonomousTraversalRuntime(
        env=env, decision_agent=decision_agent, app_name=app_name,
        output_root=output_root, max_states=max_states, max_actions=max_actions,
        fixture_audit=fixture_audit,
        identity_resolver=identity_resolver,
        target_edge_scope=target_edge_scope,
    )
    if str(resume_path or "").strip():
        runtime.restore(str(resume_path))
    return run_autonomous_traversal(runtime, initial_obs)
