"""Source-local candidate ledger for VLM-directed exploration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, MutableSet, Protocol, Sequence, Tuple

logger = logging.getLogger(__name__)


class RegionCoverageLedger(Protocol):
    def shared_button_names(self): ...
    def mark_clicked(self, region_id: str, name: str) -> None: ...
    def is_clicked(self, region_id: str, name: str) -> bool: ...


class ExplorationLedger(Protocol):
    def is_explored(self, name: str) -> bool: ...
    def is_explored_in_state(self, state_id: str, name: str) -> bool: ...


class FrontierDebugSink(Protocol):
    enabled: bool

    def record_candidate_breakdown(
        self, state_id: str, *, kept: Sequence[str],
        dropped: Sequence[Tuple[str, str]],
    ) -> None: ...


@dataclass(frozen=True)
class FrontierContext:
    state_data: Mapping[str, Mapping[str, Any]]
    region_registry: RegionCoverageLedger | None
    memory: ExplorationLedger
    explored_groups: MutableSet[Tuple[str, str]]
    debug_sink: FrontierDebugSink
    stateful_discover_only: bool
    record_abnormal_button: Callable[..., Any]
    is_abnormal_button: Callable[[str, Any], bool]
    stateful_scope_candidates: Callable[[str, List[Any]], List[Any]]
    is_generic_name: Callable[[str], bool]
    is_chrome_name: Callable[[str], bool]
    has_direct_edge: Callable[[str, str, str], bool] = (
        lambda _state_id, _name, _region_id: False)


def is_data_control(elem: Any) -> bool:
    """Legacy helper retained for stateful return-probe safety only."""
    category = " ".join((getattr(elem, "category", "") or "").casefold().split())
    if category in {"navigation", "nav"}:
        return False
    if elem.is_safe_stateful_surface():
        return False
    typ = " ".join((getattr(elem, "el_type", "") or "").lower().split())
    return typ in {
        "input", "textbox", "text field", "text_field", "checkbox",
        "radio", "radio button", "switch", "toggle", "slider",
        "combobox", "combo box", "select", "dropdown",
    }


def is_navigation_frontier_candidate(elem: Any) -> bool:
    """Legacy semantic helper; Explorer scheduling no longer calls it."""
    category = " ".join((getattr(elem, "category", "") or "").casefold().split())
    return category in {"navigation", "nav"}


def unvisited_candidates(state_id: str, context: FrontierContext) -> List[Any]:
    """Return source-local work without making Explorer's semantic decision.

    Inventory already asks the VLM for operable targets. This boundary removes
    only occurrences that the framework can prove are finished: an explicit
    terminal result, an already committed edge from this source, or the narrow
    irreversible/session-destructive safety veto. Attribute guesses such as
    category, type, enabled, selected, or group never hide a target.
    """
    data = context.state_data.get(state_id)
    if not data:
        return []
    if data.get("is_system_dialog"):
        return []
    debug = context.debug_sink.enabled
    dropped = []
    out = []

    def drop(element, reason):
        if debug:
            dropped.append((str(getattr(element, "name", "") or ""), reason))

    for element in data.get("elements", []):
        if element.visited:
            drop(element, "visited")
            continue
        if context.is_abnormal_button(state_id, element):
            element.visited = True
            element.abnormal_reason = (
                element.abnormal_reason or "terminal_observed_outcome")
            drop(element, "terminal_observed_outcome")
            continue
        region_id = str(getattr(element, "region_id", "") or "")
        if context.has_direct_edge(state_id, element.name, region_id):
            element.visited = True
            drop(element, "verified_source_edge")
            continue
        if element.is_dangerous():
            context.record_abnormal_button(
                state_id, element, "blocked",
                "safety policy forbids executing an irreversible or "
                "session-destructive control during exploration",
                action=None,
            )
            drop(element, "safety_veto")
            continue
        out.append(element)

    if debug:
        context.debug_sink.record_candidate_breakdown(
            state_id, kept=[item.name for item in out], dropped=dropped)
    return out
